"""Tests for AgentThread, AgentRun, AgentMessage models, migrations, and admin."""

from __future__ import annotations

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from agents.admin import AgentMessageAdmin, AgentRunAdmin, AgentThreadAdmin
from agents.models import AgentMessage, AgentRun, AgentThread
from companies.models import Company
from companies.services.workspaces import create_personal_workspace

UserModel = get_user_model()


class AgentPersistenceModelsTests(TestCase):
    """Verify thread isolation, run concurrency caps, lifecycle transitions, and messages."""

    def setUp(self) -> None:
        self.user_a = UserModel.objects.create_user(username="ag_user_a", password="secret")
        self.user_b = UserModel.objects.create_user(username="ag_user_b", password="secret")
        self.company_1 = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Agentes Agro Ltda",
            cnpj="11222333000181",
            active=True,
        )
        self.company_2 = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Agentes Trading S.A.",
            cnpj="44555666000170",
            active=True,
        )
        self.personal_ws, _ = create_personal_workspace(user=self.user_a)

    def test_thread_strictly_scoped_and_immutable_after_creation(self) -> None:
        t1 = AgentThread.objects.create(
            company=self.company_1,
            user=self.user_a,
            title="  Análise de Safra  ",
        )
        t_other_company = AgentThread.objects.create(
            company=self.company_2,
            user=self.user_a,
            title="Outro workspace",
        )
        t_other_user = AgentThread.objects.create(
            company=self.company_1,
            user=self.user_b,
            title="Outro usuário",
        )
        t_personal = AgentThread.objects.create(
            company=self.personal_ws,
            user=self.user_a,
        )

        self.assertEqual(t1.agent_key, AgentThread.AgentKey.CHAT)
        self.assertEqual(t1.title, "Análise de Safra")
        self.assertEqual(t1.display_title, "Análise de Safra")
        self.assertEqual(t_personal.display_title, "Nova conversa")
        self.assertEqual(
            t1.checkpoint_thread_id,
            f"chat:{self.company_1.pk}:{self.user_a.pk}:{t1.pk}",
        )

        scoped = list(
            AgentThread.objects.for_actor(
                company_id=self.company_1.pk,
                user_id=self.user_a.pk,
            )
        )
        self.assertEqual(scoped, [t1])
        self.assertNotIn(t_other_company, scoped)
        self.assertNotIn(t_other_user, scoped)
        self.assertNotIn(t_personal, scoped)

        # Archival toggles active/archived querysets
        t1.archive()
        self.assertTrue(t1.is_archived)
        self.assertIsNotNone(t1.archived_at)
        self.assertEqual(
            list(
                AgentThread.objects.for_actor(
                    company_id=self.company_1.pk,
                    user_id=self.user_a.pk,
                ).active()
            ),
            [],
        )
        self.assertEqual(
            list(
                AgentThread.objects.for_actor(
                    company_id=self.company_1.pk,
                    user_id=self.user_a.pk,
                ).archived()
            ),
            [t1],
        )
        t1.unarchive()
        self.assertFalse(t1.is_archived)
        self.assertIsNone(t1.archived_at)

        # Actor/company ownership cannot be reassigned
        t1.company = self.company_2
        with self.assertRaises(ValidationError):
            t1.save()

        t1.refresh_from_db()
        t1.user = self.user_b
        with self.assertRaises(ValidationError):
            t1.save()

    @override_settings(AGENTS_MAX_ACTIVE_RUNS_PER_USER=2)
    def test_run_enforces_per_thread_and_per_user_concurrency_caps(self) -> None:
        t1 = AgentThread.objects.create(company=self.company_1, user=self.user_a, title="T1")
        t2 = AgentThread.objects.create(company=self.company_1, user=self.user_a, title="T2")
        t3 = AgentThread.objects.create(company=self.company_2, user=self.user_a, title="T3")
        t_other_user = AgentThread.objects.create(
            company=self.company_1,
            user=self.user_b,
            title="Other User",
        )

        run1 = AgentRun.acquire_queued(thread=t1)
        self.assertEqual(run1.status, AgentRun.Status.QUEUED)
        self.assertEqual(run1.company_id, self.company_1.pk)
        self.assertEqual(run1.user_id, self.user_a.pk)
        self.assertEqual(run1.stream_key, f"agent:run:{run1.pk}")
        self.assertTrue(run1.is_active)
        self.assertFalse(run1.is_terminal)

        # Same thread cannot acquire a second active run
        with self.assertRaises(ValidationError) as ctx_thread:
            AgentRun.acquire_queued(thread=t1)
        self.assertEqual(ctx_thread.exception.code, "thread_concurrency_limit")

        # Waiting approval also keeps the per-thread lock held
        run1.mark_running(celery_task_id="celery-task-123")
        self.assertEqual(run1.status, AgentRun.Status.RUNNING)
        self.assertIsNotNone(run1.started_at)
        run1.mark_waiting_approval()
        with self.assertRaises(ValidationError) as ctx_waiting:
            AgentRun.acquire_queued(thread=t1)
        self.assertEqual(ctx_waiting.exception.code, "thread_concurrency_limit")

        # Second thread for same user succeeds within per-user cap (2)
        run2 = AgentRun.acquire_queued(thread=t2)
        self.assertEqual(run2.status, AgentRun.Status.QUEUED)

        # Third active run across threads hits per-user cap (2)
        with self.assertRaises(ValidationError) as ctx_user:
            AgentRun.acquire_queued(thread=t3)
        self.assertEqual(ctx_user.exception.code, "user_concurrency_limit")

        # Another user is unaffected by user_a's cap
        run_other = AgentRun.acquire_queued(thread=t_other_user)
        self.assertEqual(run_other.user_id, self.user_b.pk)

        # Direct model save cannot bypass concurrency caps or mismatched actors
        with self.assertRaises(ValidationError):
            AgentRun.objects.create(thread=t3)
        with self.assertRaises(ValidationError):
            AgentRun.objects.create(
                thread=t3,
                company=self.company_1,
                user=self.user_a,
            )

        # Completing run1 frees a per-user slot AND unlocks t1
        run1.mark_succeeded()
        self.assertTrue(run1.is_terminal)
        self.assertIsNotNone(run1.finished_at)

        run3 = AgentRun.acquire_queued(thread=t3)
        self.assertEqual(run3.status, AgentRun.Status.QUEUED)

        # Cancellation and failure lifecycle transitions
        run2.request_cancel()
        self.assertTrue(run2.cancel_requested)
        self.assertIsNotNone(run2.cancel_requested_at)
        run2.mark_cancelled()
        self.assertEqual(run2.status, AgentRun.Status.CANCELLED)
        self.assertTrue(run2.is_terminal)

        run3.mark_failed(
            error_code="llm_timeout",
            error_message="Tempo limite excedido.",
            error_metadata={"retryable": True},
        )
        self.assertEqual(run3.status, AgentRun.Status.FAILED)
        self.assertEqual(run3.error_code, "llm_timeout")
        self.assertEqual(run3.error_metadata, {"retryable": True})

        # Archived thread refuses new queued runs
        t1.archive()
        with self.assertRaises(ValidationError) as ctx_archived:
            AgentRun.acquire_queued(thread=t1)
        self.assertEqual(ctx_archived.exception.code, "thread_archived")

    def test_messages_assign_monotonic_sequence_and_enforce_same_thread(self) -> None:
        t1 = AgentThread.objects.create(company=self.company_1, user=self.user_a, title="Chat 1")
        t2 = AgentThread.objects.create(company=self.company_1, user=self.user_a, title="Chat 2")
        run1 = AgentRun.acquire_queued(thread=t1)

        m1 = AgentMessage.objects.create(
            thread=t1,
            run=run1,
            role=AgentMessage.Role.USER,
            content="Resumo da carteira",
        )
        m2 = AgentMessage.objects.create(
            thread=t1,
            run=run1,
            role=AgentMessage.Role.ASSISTANT,
            content="Aqui está o resumo...",
            metadata={
                "tools": [{"tool": "get_dashboard_summary", "status": "ok"}],
                "stage": "done",
            },
        )
        m_other = AgentMessage.objects.create(
            thread=t2,
            role=AgentMessage.Role.USER,
            content="Mensagem isolada",
        )

        self.assertEqual(m1.sequence, 1)
        self.assertEqual(m2.sequence, 2)
        self.assertEqual(m_other.sequence, 1)
        self.assertEqual(m2.metadata["tools"][0]["tool"], "get_dashboard_summary")

        t1.refresh_from_db()
        self.assertEqual(t1.last_message_at, m2.created_at)

        # Reject linking a run from t1 to a message in t2
        with self.assertRaises(ValidationError):
            AgentMessage.objects.create(
                thread=t2,
                run=run1,
                role=AgentMessage.Role.ASSISTANT,
                content="Cruzamento inválido",
            )


class AgentAdminTests(TestCase):
    """Verify Django admin registrations, readonly actor guards, and changelist views."""

    def setUp(self) -> None:
        self.superuser = UserModel.objects.create_superuser(
            username="ag_super",
            email="super@sojacoin.test",
            password="secret",
        )
        self.company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Admin Agro S.A.",
            cnpj="11222333000262",
            active=True,
        )
        self.thread = AgentThread.objects.create(
            company=self.company,
            user=self.superuser,
            title="Admin Thread",
        )
        self.run = AgentRun.acquire_queued(thread=self.thread)
        self.message = AgentMessage.objects.create(
            thread=self.thread,
            run=self.run,
            role=AgentMessage.Role.ASSISTANT,
            content="Linha longa " * 15,
        )
        self.factory = RequestFactory()

    def test_models_registered_and_immutable_fields_readonly_on_edit(self) -> None:
        self.assertIsInstance(admin.site._registry.get(AgentThread), AgentThreadAdmin)
        self.assertIsInstance(admin.site._registry.get(AgentRun), AgentRunAdmin)
        self.assertIsInstance(admin.site._registry.get(AgentMessage), AgentMessageAdmin)

        req = self.factory.get("/admin/")
        req.user = self.superuser

        thread_admin = admin.site._registry[AgentThread]
        self.assertNotIn("company", thread_admin.get_readonly_fields(req, None))
        self.assertIn("company", thread_admin.get_readonly_fields(req, self.thread))
        self.assertIn("user", thread_admin.get_readonly_fields(req, self.thread))

        run_admin = admin.site._registry[AgentRun]
        self.assertNotIn("thread", run_admin.get_readonly_fields(req, None))
        self.assertIn("thread", run_admin.get_readonly_fields(req, self.run))
        self.assertIn("company", run_admin.get_readonly_fields(req, self.run))

        msg_admin = admin.site._registry[AgentMessage]
        self.assertNotIn("thread", msg_admin.get_readonly_fields(req, None))
        self.assertIn("thread", msg_admin.get_readonly_fields(req, self.message))
        self.assertTrue(msg_admin.short_content(self.message).endswith("..."))

    def test_admin_changelists_render_for_superuser(self) -> None:
        self.client.force_login(self.superuser)
        for model_name in ("agentthread", "agentrun", "agentmessage"):
            url = reverse(f"admin:agents_{model_name}_changelist")
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
