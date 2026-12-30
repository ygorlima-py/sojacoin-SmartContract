"""End-to-end backend tests for HITL interrupt(), approval endpoint, idempotency, and resume."""

from __future__ import annotations

import json
from unittest.mock import patch
import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from langchain_core.messages import AIMessage

from agents.exceptions import AgentConcurrencyError, AgentNotFoundError, AgentValidationError
from agents.models import AgentMessage, AgentRun, AgentThread
from agents.runtime import load_execution_context, open_checkpointer
from agents.services.chat import decide_run_approval, submit_user_message
from agents.tasks import run_chat_execution, run_chat_resume
from agents.tests.test_base_and_chat_agent import _ScriptedChatModel
from companies.models import Company, CompanyMembership, Unit, UnitAccess
from participants.models import Participant

User = get_user_model()


class _FakeRedisStream:
    """Minimal in-memory Redis Stream stub supporting xadd/xrevrange/expire/get."""

    def __init__(self) -> None:
        self.streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.events: list[dict[str, str]] = []
        self._seq = 0

    def xadd(self, name: str, fields: dict[str, str], maxlen=None, approximate=True) -> str:
        self._seq += 1
        entry_id = f"{1700000000000 + self._seq}-0"
        self.streams.setdefault(name, []).append((entry_id, dict(fields)))
        self.events.append(dict(fields))
        return entry_id

    def xrevrange(self, name: str, count: int = 1):
        entries = self.streams.get(name) or []
        return list(reversed(entries[-count:]))

    def expire(self, name: str, seconds: int) -> bool:
        return True

    def exists(self, name: str) -> int:
        return 0

    def get(self, name: str):
        return None

    def pipeline(self, transaction: bool = True):
        return _FakeRedisPipeline(self)


class _FakeRedisPipeline:
    def __init__(self, stream: _FakeRedisStream) -> None:
        self._stream = stream
        self._ops: list[tuple[str, tuple, dict]] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def xadd(self, *args, **kwargs):
        self._ops.append(("xadd", args, kwargs))
        return self

    def expire(self, *args, **kwargs):
        self._ops.append(("expire", args, kwargs))
        return self

    def execute(self):
        results = []
        for op, args, kwargs in self._ops:
            results.append(getattr(self._stream, op)(*args, **kwargs))
        self._ops.clear()
        return results


class HitlBackendFlowTests(TestCase):
    """Covers pause/WAITING_APPROVAL, approval API, idempotency, and permission revocation."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.writer = User.objects.create_user(username="hitl_writer", password="pw")
        cls.other_user = User.objects.create_user(username="hitl_other", password="pw")

        cls.company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Agro HITL Ltda",
            cnpj="11222333000181",
            active=True,
        )
        cls.unit = Unit.objects.create(
            company=cls.company,
            name="Filial Central",
            code="CNT",
            cnpj="11222333000262",
            active=True,
        )
        cls.writer_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.writer,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            can_manage_producers=True,
            active=True,
        )
        UnitAccess.objects.create(
            membership=cls.writer_membership,
            unit=cls.unit,
            can_view=True,
            active=True,
        )
        CompanyMembership.objects.create(
            company=cls.company,
            user=cls.other_user,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            can_manage_producers=True,
            active=True,
        )
        cls.producer = Participant.objects.create(
            company=cls.company,
            created_by=cls.writer,
            responsible_user=cls.writer,
            name="Marcos Macnamara",
            document="52998224725",
            postal_code="78890000",
            street_address="Rua A",
            address_number="1",
            neighborhood="Centro",
            city="Sorriso",
            state_uf="MT",
            active=True,
        )
        cls.producer.units.add(cls.unit)

    def _writer_ctx(self):
        return load_execution_context(user_id=self.writer.pk, company_id=self.company.pk)

    def _other_ctx(self):
        return load_execution_context(user_id=self.other_user.pk, company_id=self.company.pk)

    def _make_update_model(self, *, city: str, final_text: str) -> _ScriptedChatModel:
        return _ScriptedChatModel(
            scripted_responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": f"call_{uuid.uuid4().hex[:8]}",
                            "name": "update_producer",
                            "args": {"participant_id": self.producer.pk, "city": city},
                        }
                    ],
                ),
                AIMessage(content=final_text),
            ]
        )

    def test_interrupt_pauses_run_reject_skips_mutation_and_approve_executes(self) -> None:
        fake_redis = _FakeRedisStream()
        writer_ctx = self._writer_ctx()

        # 1) Reject flow
        sub_rej = submit_user_message(
            ctx=writer_ctx,
            content="Mude a cidade do Marcos para Sinop",
            create_if_missing=True,
            dispatch_async=False,
            stream_client=fake_redis,
        )
        rej_model = self._make_update_model(city="Sinop", final_text="Alteração rejeitada.")
        with open_checkpointer(backend="memory") as cp:
            paused = run_chat_execution(
                run_id=str(sub_rej.run.pk),
                checkpointer=cp,
                model=rej_model,
                stream_client=fake_redis,
            )
            self.assertEqual(paused["status"], AgentRun.Status.WAITING_APPROVAL)
            sub_rej.run.refresh_from_db()
            self.assertEqual(sub_rej.run.status, AgentRun.Status.WAITING_APPROVAL)
            self.assertEqual(sub_rej.run.pending_approval["action"], "update_producer")
            self.assertTrue(
                any(ev.get("event") == "approval_required" for ev in fake_redis.events)
            )
            self.producer.refresh_from_db()
            self.assertEqual(self.producer.city, "Sorriso")

            # Foreign actor cannot approve/reject.
            with self.assertRaises(AgentNotFoundError):
                decide_run_approval(
                    ctx=self._other_ctx(),
                    run_id=sub_rej.run.pk,
                    approved=True,
                    dispatch_async=False,
                    stream_client=fake_redis,
                )

            # Mismatched interrupt_id fails cleanly.
            with self.assertRaises(AgentValidationError):
                decide_run_approval(
                    ctx=writer_ctx,
                    run_id=sub_rej.run.pk,
                    approved=False,
                    interrupt_id="wrong-id",
                    dispatch_async=False,
                    stream_client=fake_redis,
                )

            decision = decide_run_approval(
                ctx=writer_ctx,
                run_id=sub_rej.run.pk,
                approved=False,
                interrupt_id=sub_rej.run.pending_approval["interrupt_id"],
                dispatch_async=False,
                stream_client=fake_redis,
            )
            self.assertNotEqual(decision.resume_stream_cursor, "0-0")

            # Duplicate click immediately gets concurrency error (409).
            with self.assertRaises(AgentConcurrencyError):
                decide_run_approval(
                    ctx=writer_ctx,
                    run_id=sub_rej.run.pk,
                    approved=False,
                    dispatch_async=False,
                    stream_client=fake_redis,
                )

            resumed = run_chat_resume(
                run_id=str(sub_rej.run.pk),
                approved=False,
                checkpointer=cp,
                model=rej_model,
                stream_client=fake_redis,
            )
            self.assertEqual(resumed["status"], AgentRun.Status.SUCCEEDED)
            sub_rej.run.refresh_from_db()
            self.assertEqual(sub_rej.run.pending_approval, {})
            self.producer.refresh_from_db()
            self.assertEqual(self.producer.city, "Sorriso")

        # 2) Approve flow
        fake_redis_2 = _FakeRedisStream()
        sub_app = submit_user_message(
            ctx=writer_ctx,
            content="Mude a cidade do Marcos para Sinop",
            thread_id=sub_rej.thread.pk,
            dispatch_async=False,
            stream_client=fake_redis_2,
        )
        app_model = self._make_update_model(city="Sinop", final_text="Atualizado para Sinop.")
        with open_checkpointer(backend="memory") as cp:
            paused = run_chat_execution(
                run_id=str(sub_app.run.pk),
                checkpointer=cp,
                model=app_model,
                stream_client=fake_redis_2,
            )
            self.assertEqual(paused["status"], AgentRun.Status.WAITING_APPROVAL)
            decide_run_approval(
                ctx=writer_ctx,
                run_id=sub_app.run.pk,
                approved=True,
                dispatch_async=False,
                stream_client=fake_redis_2,
            )
            resumed = run_chat_resume(
                run_id=str(sub_app.run.pk),
                approved=True,
                checkpointer=cp,
                model=app_model,
                stream_client=fake_redis_2,
            )
            self.assertEqual(resumed["status"], AgentRun.Status.SUCCEEDED)
            self.producer.refresh_from_db()
            self.assertEqual(self.producer.city, "Sinop")
            self.assertTrue(
                AgentMessage.objects.filter(
                    run=sub_app.run,
                    role=AgentMessage.Role.ASSISTANT,
                    content__icontains="Sinop",
                ).exists()
            )

    def test_permission_revoked_while_waiting_blocks_resume_mutation(self) -> None:
        fake_redis = _FakeRedisStream()
        writer_ctx = self._writer_ctx()
        sub = submit_user_message(
            ctx=writer_ctx,
            content="Mude a cidade do Marcos para Cuiabá",
            create_if_missing=True,
            dispatch_async=False,
            stream_client=fake_redis,
        )
        model = self._make_update_model(city="Cuiabá", final_text="Não deve rodar.")
        with open_checkpointer(backend="memory") as cp:
            paused = run_chat_execution(
                run_id=str(sub.run.pk),
                checkpointer=cp,
                model=model,
                stream_client=fake_redis,
            )
            self.assertEqual(paused["status"], AgentRun.Status.WAITING_APPROVAL)

            # Revoke write permission AFTER interrupt and BEFORE resume.
            CompanyMembership.objects.filter(pk=self.writer_membership.pk).update(
                can_manage_producers=False
            )

            decide_run_approval(
                ctx=self._writer_ctx(),
                run_id=sub.run.pk,
                approved=True,
                dispatch_async=False,
                stream_client=fake_redis,
            )
            resumed = run_chat_resume(
                run_id=str(sub.run.pk),
                approved=True,
                checkpointer=cp,
                model=model,
                stream_client=fake_redis,
            )
            self.assertEqual(resumed["status"], AgentRun.Status.FAILED)
            sub.run.refresh_from_db()
            self.assertEqual(sub.run.error_code, "permission_revoked")
            self.producer.refresh_from_db()
            self.assertEqual(self.producer.city, "Sorriso")

    def test_approve_http_endpoint_enforces_validation_ownership_and_returns_cursor(self) -> None:
        thread = AgentThread.objects.create(company=self.company, user=self.writer, title="HITL")
        run = AgentRun.objects.create(thread=thread, company=self.company, user=self.writer)
        run.mark_waiting_approval(
            pending_approval={
                "interrupt_id": "int-123",
                "action": "update_producer",
                "title": "Atualizar produtor",
                "fields": [{"label": "Cidade", "before": "Sorriso", "after": "Sinop"}],
            }
        )
        url = reverse(
            "agents:run_approve",
            kwargs={"company_id": self.company.pk, "run_id": str(run.pk)},
        )

        # Unauthenticated
        res = self.client.post(url, data=json.dumps({"approved": True}), content_type="application/json")
        self.assertEqual(res.status_code, 401)

        # Cross-user IDOR
        self.client.force_login(self.other_user)
        res = self.client.post(url, data=json.dumps({"approved": True}), content_type="application/json")
        self.assertEqual(res.status_code, 404)

        # Invalid payload
        self.client.force_login(self.writer)
        res = self.client.post(url, data=json.dumps({"approved": "maybe"}), content_type="application/json")
        self.assertEqual(res.status_code, 400)

        with patch("agents.tasks.execute_chat_resume_task.apply_async") as mock_dispatch:
            with patch(
                "agents.services.chat._latest_stream_entry_id",
                return_value="1700000000001-0",
            ):
                res = self.client.post(
                    url,
                    data=json.dumps({"approved": True, "interrupt_id": "int-123"}),
                    content_type="application/json",
                )
            self.assertEqual(res.status_code, 202)
            body = res.json()
            self.assertTrue(body["approved"])
            self.assertIn("last_event_id=1700000000001-0", body["run"]["stream_url"])
            mock_dispatch.assert_called_once()

            # Second click returns 409 Conflict
            res2 = self.client.post(
                url,
                data=json.dumps({"approved": True, "interrupt_id": "int-123"}),
                content_type="application/json",
            )
            self.assertEqual(res2.status_code, 409)
