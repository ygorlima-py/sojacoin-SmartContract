"""Tests for agents HTTP, JSON API, IDOR isolation, inactive gates, and async SSE."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import AsyncClient, TestCase
from django.urls import reverse

from agents.models import AgentMessage, AgentRun, AgentThread
from agents.runtime.stream import (
    RunStreamPublisher,
    build_run_stream_key,
    create_sync_redis_client,
)
from agents.tasks import execute_chat_run_task
from companies.models import Company, CompanyMembership
from companies.navigation import ACTIVE_COMPANY_SESSION_KEY
from companies.services.workspaces import create_personal_workspace

UserModel = get_user_model()


def _redis_reachable() -> bool:
    try:
        client = create_sync_redis_client()
        try:
            return bool(client.ping())
        finally:
            client.close()
    except Exception:
        return False


class AgentViewsAndSSETests(TestCase):
    """Verify workspace access, IDOR 404 isolation, 202 submit, cancel, and SSE replay."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user_a = UserModel.objects.create_user(username="view_user_a", password="secret")
        cls.user_b = UserModel.objects.create_user(username="view_user_b", password="secret")
        cls.outsider = UserModel.objects.create_user(username="view_outsider", password="secret")

        cls.company_1 = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Views Agro S.A.",
            cnpj="11222333000181",
            active=True,
        )
        cls.company_2 = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Views Trading S.A.",
            cnpj="44555666000170",
            active=True,
        )
        cls.personal_ws, _ = create_personal_workspace(user=cls.user_a)

        cls.mem_a1 = CompanyMembership.objects.create(
            company=cls.company_1,
            user=cls.user_a,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )
        cls.mem_b1 = CompanyMembership.objects.create(
            company=cls.company_1,
            user=cls.user_b,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )
        cls.mem_a2 = CompanyMembership.objects.create(
            company=cls.company_2,
            user=cls.user_a,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )

    def test_unauthenticated_and_workspace_redirect_views(self) -> None:
        index_url = reverse("agents:index")
        chat_url = reverse("agents:chat", kwargs={"company_id": self.company_1.pk})
        submit_url = reverse("agents:chat_submit", kwargs={"company_id": self.company_1.pk})
        stream_url = reverse(
            "agents:run_stream",
            kwargs={"company_id": self.company_1.pk, "run_id": "00000000-0000-0000-0000-000000000001"},
        )

        self.assertEqual(self.client.get(index_url).status_code, 302)
        self.assertEqual(self.client.get(chat_url).status_code, 302)
        self.assertEqual(
            self.client.post(submit_url, {"content": "Oi"}).status_code,
            401,
        )
        self.assertEqual(self.client.get(stream_url).status_code, 401)

        # Authenticated user with multiple workspaces goes to companies:list when none selected
        self.client.force_login(self.user_a)
        resp_no_sel = self.client.get(index_url)
        self.assertRedirects(resp_no_sel, reverse("companies:list"))

        # Personal & business chat pages both render cleanly and remember selection
        personal_url = reverse("agents:chat", kwargs={"company_id": self.personal_ws.pk})
        self.assertEqual(self.client.get(personal_url).status_code, 200)
        self.assertEqual(
            self.client.session.get(ACTIVE_COMPANY_SESSION_KEY),
            self.personal_ws.pk,
        )
        self.assertRedirects(self.client.get(index_url), personal_url)

    def test_submit_concurrency_cancel_and_cross_actor_404_isolation(self) -> None:
        self.client.force_login(self.user_a)
        submit_url = reverse("agents:chat_submit", kwargs={"company_id": self.company_1.pk})
        dispatched: list[dict[str, Any]] = []

        with patch.object(
            execute_chat_run_task,
            "apply_async",
            side_effect=lambda **kw: dispatched.append(kw),
        ):
            resp = self.client.post(
                submit_url,
                data='{"content": "Qual o total de CPRs?"}',
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 202)
        payload = resp.json()
        thread_id = payload["thread"]["id"]
        run_id = payload["run"]["id"]
        self.assertEqual(payload["run"]["status"], AgentRun.Status.QUEUED)
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0]["queue"], "ai")

        # Duplicate active prompt on same thread returns 409 Conflict
        resp_dup = self.client.post(
            submit_url,
            data=f'{{"thread_id": "{thread_id}", "content": "Outra"}}',
            content_type="application/json",
        )
        self.assertEqual(resp_dup.status_code, 409)

        # User A sees thread + message in detail endpoint
        detail_url = reverse(
            "agents:thread_detail",
            kwargs={"company_id": self.company_1.pk, "thread_id": thread_id},
        )
        detail_resp = self.client.get(detail_url)
        self.assertEqual(detail_resp.status_code, 200)
        self.assertEqual(len(detail_resp.json()["messages"]), 1)

        # Cross-user (User B same company), cross-company (User A company_2), and outsider get 404
        foreign_clients: list[tuple[Any, int]] = [
            (self.user_b, self.company_1.pk),
            (self.user_a, self.company_2.pk),
            (self.outsider, self.company_1.pk),
        ]
        for foreign_user, target_company_id in foreign_clients:
            self.client.force_login(foreign_user)
            self.assertEqual(
                self.client.get(
                    reverse(
                        "agents:thread_page",
                        kwargs={"company_id": target_company_id, "thread_id": thread_id},
                    )
                ).status_code,
                404,
            )
            self.assertEqual(
                self.client.get(
                    reverse(
                        "agents:thread_detail",
                        kwargs={"company_id": target_company_id, "thread_id": thread_id},
                    )
                ).status_code,
                404,
            )
            self.assertEqual(
                self.client.post(
                    reverse(
                        "agents:thread_archive",
                        kwargs={"company_id": target_company_id, "thread_id": thread_id},
                    )
                ).status_code,
                404,
            )
            self.assertEqual(
                self.client.post(
                    reverse("agents:chat_submit", kwargs={"company_id": target_company_id}),
                    data=f'{{"thread_id": "{thread_id}", "content": "IDOR"}}',
                    content_type="application/json",
                ).status_code,
                404,
            )
            self.assertEqual(
                self.client.get(
                    reverse(
                        "agents:run_stream",
                        kwargs={"company_id": target_company_id, "run_id": run_id},
                    )
                ).status_code,
                404,
            )
            self.assertEqual(
                self.client.post(
                    reverse(
                        "agents:run_cancel",
                        kwargs={"company_id": target_company_id, "run_id": run_id},
                    )
                ).status_code,
                404,
            )

        # User A cancels and then archives cleanly
        self.client.force_login(self.user_a)
        cancel_url = reverse(
            "agents:run_cancel",
            kwargs={"company_id": self.company_1.pk, "run_id": run_id},
        )
        cancel_resp = self.client.post(cancel_url)
        self.assertEqual(cancel_resp.status_code, 200)
        self.assertEqual(cancel_resp.json()["run"]["status"], AgentRun.Status.CANCELLED)

        archive_url = reverse(
            "agents:thread_archive",
            kwargs={"company_id": self.company_1.pk, "thread_id": thread_id},
        )
        archive_resp = self.client.post(archive_url)
        self.assertEqual(archive_resp.status_code, 200)
        self.assertTrue(archive_resp.json()["thread"]["is_archived"])

    def test_inactive_profile_company_and_membership_are_blocked(self) -> None:
        self.client.force_login(self.user_a)
        submit_url = reverse("agents:chat_submit", kwargs={"company_id": self.company_1.pk})
        chat_url = reverse("agents:chat", kwargs={"company_id": self.company_1.pk})

        # Inactive company -> 403
        self.company_1.active = False
        self.company_1.save(update_fields=["active"])
        try:
            self.assertEqual(self.client.get(chat_url).status_code, 403)
            self.assertEqual(
                self.client.post(
                    submit_url,
                    data='{"content": "Oi"}',
                    content_type="application/json",
                ).status_code,
                403,
            )
        finally:
            self.company_1.active = True
            self.company_1.save(update_fields=["active"])

        # Inactive membership -> 404
        self.mem_a1.active = False
        self.mem_a1.save(update_fields=["active"])
        try:
            self.assertEqual(self.client.get(chat_url).status_code, 404)
            self.assertEqual(
                self.client.post(
                    submit_url,
                    data='{"content": "Oi"}',
                    content_type="application/json",
                ).status_code,
                404,
            )
        finally:
            self.mem_a1.active = True
            self.mem_a1.save(update_fields=["active"])

        # Inactive user profile -> 403 on JSON API, logout + redirect on HTML page
        self.user_a.profile.active = False
        self.user_a.profile.save(update_fields=["active"])
        try:
            self.assertEqual(
                self.client.post(
                    submit_url,
                    data='{"content": "Oi"}',
                    content_type="application/json",
                ).status_code,
                403,
            )
            self.assertEqual(self.client.get(chat_url).status_code, 302)
        finally:
            self.user_a.profile.active = True
            self.user_a.profile.save(update_fields=["active"])

    async def test_async_sse_endpoint_replays_events_with_last_event_id(self) -> None:
        if not _redis_reachable():
            self.skipTest("Redis server unavailable")

        from asgiref.sync import sync_to_async

        async_client = AsyncClient()
        await async_client.aforce_login(self.user_a)

        submit_url = reverse("agents:chat_submit", kwargs={"company_id": self.company_1.pk})
        with patch.object(execute_chat_run_task, "apply_async"):
            submit_resp = await async_client.post(
                submit_url,
                data='{"content": "Teste SSE replay"}',
                content_type="application/json",
            )
        self.assertEqual(submit_resp.status_code, 202)
        run_id = submit_resp.json()["run"]["id"]
        stream_url = submit_resp.json()["run"]["stream_url"]
        stream_key = build_run_stream_key(run_id)

        redis_client = create_sync_redis_client()
        try:
            with RunStreamPublisher(run_id, client=redis_client) as pub:
                id1 = pub.publish({"type": "token", "content": "Parte A "})
                id2 = pub.publish({"type": "token", "content": "Parte B"})
                id3 = pub.publish({"type": "done", "content": "Parte A Parte B"})

            await sync_to_async(
                lambda: AgentRun.objects.filter(pk=run_id).update(
                    status=AgentRun.Status.SUCCEEDED
                ),
                thread_sensitive=True,
            )()

            sse_resp = await async_client.get(
                stream_url,
                headers={"Last-Event-ID": id1},
            )
            self.assertEqual(sse_resp.status_code, 200)
            self.assertEqual(
                sse_resp["Content-Type"],
                "text/event-stream; charset=utf-8",
            )
            self.assertEqual(sse_resp["X-Accel-Buffering"], "no")

            chunks: list[str] = []
            async for chunk in sse_resp.streaming_content:
                chunks.append(
                    chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
                )
            joined = "".join(chunks)

            self.assertNotIn(f"id: {id1}\n", joined)
            self.assertIn(f"id: {id2}\n", joined)
            self.assertIn("Parte B", joined)
            self.assertIn(f"id: {id3}\n", joined)
            self.assertIn("event: done\n", joined)
        finally:
            redis_client.delete(stream_key)
            redis_client.close()

    def test_chat_ui_template_focus_drawer_sidebar_link_and_xss_safe_static_assets(self) -> None:
        from pathlib import Path
        from django.contrib.staticfiles import finders

        self.client.force_login(self.user_a)

        # Dashboard renders the AI Copilot sidebar link while preserving fixed desktop sidebar
        dash_url = reverse("dashboard:home", kwargs={"company_id": self.company_1.pk})
        dash_resp = self.client.get(dash_url)
        self.assertEqual(dash_resp.status_code, 200)
        chat_url = reverse("agents:chat", kwargs={"company_id": self.company_1.pk})
        self.assertContains(dash_resp, chat_url)
        self.assertContains(dash_resp, "AI Copilot")
        self.assertContains(dash_resp, "lg:sticky lg:top-0 lg:flex")

        # Chat page uses Focus Mode drawer, single-composer safe centering, and zero "ERP" or provider leaks
        chat_resp = self.client.get(chat_url)
        self.assertEqual(chat_resp.status_code, 200)
        html = chat_resp.content.decode("utf-8")
        self.assertIn('id="agents-initial-state"', html)
        self.assertIn('id="open-app-drawer-btn"', html)
        self.assertIn('id="close-app-drawer-btn"', html)
        self.assertIn('id="app-sidebar-backdrop"', html)
        self.assertIn("sojacoin-logo.png", html)
        self.assertNotIn('id="copilot-header-title"', html)
        self.assertIn('data-mode="empty"', html)
        self.assertIn("Como posso ajudar hoje?", html)
        self.assertIn("min-h-0 min-w-0 flex-1 flex-col", html)
        self.assertIn("data-starter-prompt=", html)
        self.assertIn("agents/js/chat.js", html)
        self.assertIn("agents/css/chat.css", html)
        self.assertNotIn("Menu ERP", html)
        self.assertNotIn("Voltar ao ERP", html)
        self.assertNotIn("OPENROUTER", html.upper())

        # Active run is serialized cleanly into initial_state for page-reload SSE reconnect
        submit_url = reverse("agents:chat_submit", kwargs={"company_id": self.company_1.pk})
        with patch.object(execute_chat_run_task, "apply_async"):
            submit_resp = self.client.post(
                submit_url,
                data='{"content": "Resumo das CPRs pendentes"}',
                content_type="application/json",
            )
        self.assertEqual(submit_resp.status_code, 202)
        run_id = submit_resp.json()["run"]["id"]
        thread_id = submit_resp.json()["thread"]["id"]

        # Opening the root chat URL with existing threads starts on a new empty conversation
        # without creating an extra DB row, while keeping past threads in the sidebar list.
        threads_before = AgentThread.objects.filter(
            company=self.company_1,
            user=self.user_a,
        ).count()
        new_chat_resp = self.client.get(chat_url)
        self.assertEqual(new_chat_resp.status_code, 200)
        self.assertIn('data-mode="empty"', new_chat_resp.content.decode("utf-8"))
        self.assertIsNone(new_chat_resp.context["active_thread"])
        self.assertIsNone(new_chat_resp.context["initial_state"]["thread"])
        self.assertEqual(len(new_chat_resp.context["threads"]), 1)
        self.assertEqual(
            AgentThread.objects.filter(
                company=self.company_1,
                user=self.user_a,
            ).count(),
            threads_before,
        )

        reload_resp = self.client.get(
            reverse(
                "agents:thread_page",
                kwargs={"company_id": self.company_1.pk, "thread_id": thread_id},
            )
        )
        self.assertEqual(reload_resp.status_code, 200)
        self.assertIn('data-mode="chat"', reload_resp.content.decode("utf-8"))
        self.assertEqual(reload_resp.context["initial_state"]["active_run"]["id"], run_id)
        self.assertTrue(reload_resp.context["initial_state"]["active_run"]["is_active"])
        self.assertContains(reload_resp, "sojacoin-logo.png")
        self.assertNotContains(reload_resp, 'id="copilot-header-title"')
        self.assertContains(reload_resp, "Resumo das CPRs pendentes")

        # Static assets exist and ALL split JS modules enforce zero-innerHTML rendering
        css_path = finders.find("agents/css/chat.css")
        self.assertIsNotNone(css_path)
        js_files = (
            "agents/js/chat_utils.js",
            "agents/js/chat_markdown.js",
            "agents/js/chat_approval.js",
            "agents/js/chat.js",
        )
        combined_js_parts: list[str] = []
        for rel_path in js_files:
            self.assertIn(rel_path, html)
            found = finders.find(rel_path)
            self.assertIsNotNone(found, f"Missing static asset: {rel_path}")
            source = Path(str(found)).read_text(encoding="utf-8")
            self.assertNotIn("innerHTML", source, rel_path)
            self.assertNotIn("outerHTML", source, rel_path)
            self.assertNotIn("insertAdjacentHTML", source, rel_path)
            self.assertNotIn("document.write", source, rel_path)
            combined_js_parts.append(source)
        js_source = "\n".join(combined_js_parts)
        self.assertIn("new EventSource", js_source)
        self.assertIn("last_event_id", js_source)
        self.assertIn("http:", js_source)
        self.assertIn("Tentar novamente", js_source)
        self.assertIn("fa-rotate-right", js_source)
        self.assertIn("Aprovar e salvar", js_source)
        self.assertIn("Confirmar cancelamento", js_source)
        self.assertIn("approve_url", js_source)
        self.assertIn("copilot-approval-card", js_source)

    def test_internal_provider_errors_never_leak_to_users(self) -> None:
        from django.test import override_settings

        from agents.exceptions import AgentContextError, sanitize_user_error_message
        from agents.runtime.llm import build_chat_model
        from agents.views import _terminal_fallback_for_run

        with override_settings(OPENROUTER_API_KEY="", OPENROUTER_CHAT_MODEL=""):
            with self.assertRaises(AgentContextError) as ctx_err:
                build_chat_model()
        self.assertNotIn("openrouter", str(ctx_err.exception).lower())
        self.assertNotIn("api_key", str(ctx_err.exception).lower())

        sanitized = sanitize_user_error_message(
            "Configuração de IA incompleta: OPENROUTER_API_KEY não está definida."
        )
        self.assertNotIn("openrouter", sanitized.lower())
        self.assertNotIn("api_key", sanitized.lower())

        # Even a pre-existing DB row holding a leaked provider string is sanitized on read
        self.client.force_login(self.user_a)
        submit_url = reverse("agents:chat_submit", kwargs={"company_id": self.company_1.pk})
        with patch.object(execute_chat_run_task, "apply_async"):
            resp = self.client.post(
                submit_url,
                data='{"content": "Oi"}',
                content_type="application/json",
            )
        run_id = resp.json()["run"]["id"]
        AgentRun.objects.filter(pk=run_id).update(
            status=AgentRun.Status.FAILED,
            error_code="context_error",
            error_message="Configuração de IA incompleta: OPENROUTER_API_KEY não está definida.",
        )
        run_obj = AgentRun.objects.get(pk=run_id)
        fallback = _terminal_fallback_for_run(run_obj)
        self.assertIsNotNone(fallback)
        self.assertNotIn("openrouter", str(fallback["message"]).lower())
        self.assertNotIn("api_key", str(fallback["message"]).lower())

    def test_archived_thread_page_redirects_to_new_chat(self) -> None:
        self.client.force_login(self.user_a)
        submit_url = reverse("agents:chat_submit", kwargs={"company_id": self.company_1.pk})
        with patch.object(execute_chat_run_task, "apply_async"):
            resp = self.client.post(
                submit_url,
                data='{"content": "Conversa para arquivar"}',
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 202)
        thread_id = resp.json()["thread"]["id"]
        run_id = resp.json()["run"]["id"]

        cancel_url = reverse(
            "agents:run_cancel",
            kwargs={"company_id": self.company_1.pk, "run_id": run_id},
        )
        self.assertEqual(self.client.post(cancel_url).status_code, 200)

        archive_url = reverse(
            "agents:thread_archive",
            kwargs={"company_id": self.company_1.pk, "thread_id": thread_id},
        )
        self.assertEqual(self.client.post(archive_url).status_code, 200)

        thread_page_url = reverse(
            "agents:thread_page",
            kwargs={"company_id": self.company_1.pk, "thread_id": thread_id},
        )
        chat_url = reverse("agents:chat", kwargs={"company_id": self.company_1.pk})
        self.assertRedirects(self.client.get(thread_page_url), chat_url)

        # Cross-actor access to an archived thread still returns 404 (anti-IDOR)
        self.client.force_login(self.user_b)
        self.assertEqual(self.client.get(thread_page_url).status_code, 404)
