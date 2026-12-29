"""Tests for chat orchestration service, Celery ``-Q ai`` task, isolation, and cancel."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from kombu.exceptions import KombuError
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, AnyMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.tools import BaseTool
from langgraph.errors import GraphRecursionError

from agents.exceptions import (
    AgentConcurrencyError,
    AgentContextError,
    AgentNotFoundError,
    AgentQueueError,
    AgentValidationError,
)
from agents.models import AgentMessage, AgentRun, AgentThread
from agents.runtime.context import load_execution_context
from agents.runtime.llm import open_checkpointer
from agents.runtime.stream import build_run_stream_key, iter_run_stream_events
from agents.services.chat import (
    archive_thread,
    build_thread_title_from_prompt,
    get_run_for_actor,
    get_thread_for_actor,
    list_thread_messages,
    list_threads,
    request_run_cancellation,
    submit_user_message,
)
from agents.tasks import execute_chat_run_task, run_chat_execution
from agents.tests.test_runtime_stream import _FakeRedisBackend
from companies.models import Company, CompanyMembership
from companies.services.workspaces import create_personal_workspace
from participants.models import Participant

UserModel = get_user_model()


class _StreamingScriptedModel(BaseChatModel):
    """Scripted model emitting optional streaming chunks, reasoning, or tool calls."""

    responses: list[AIMessage]
    chunk_tokens: list[str] = []
    thinking_tokens: list[str] = []
    on_call_hook: Any = None
    call_index: int = 0
    raise_on_call: Exception | None = None

    @property
    def _llm_type(self) -> str:
        return "streaming-scripted-chat"

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Any | BaseTool],
        *,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> _StreamingScriptedModel:
        return self

    def _generate(
        self,
        messages: list[AnyMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        if self.raise_on_call is not None:
            raise self.raise_on_call
        if self.on_call_hook is not None:
            self.on_call_hook(self.call_index)
        idx = min(self.call_index, len(self.responses) - 1)
        self.call_index += 1
        return ChatResult(generations=[ChatGeneration(message=self.responses[idx])])

    def _stream(
        self,
        messages: list[AnyMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        if self.raise_on_call is not None:
            raise self.raise_on_call
        if self.on_call_hook is not None:
            self.on_call_hook(self.call_index)
        idx = min(self.call_index, len(self.responses) - 1)
        self.call_index += 1
        msg = self.responses[idx]

        if not msg.tool_calls and (self.chunk_tokens or self.thinking_tokens):
            for thought in self.thinking_tokens:
                yield ChatGenerationChunk(
                    message=AIMessageChunk(
                        content="",
                        additional_kwargs={"reasoning_content": thought},
                    )
                )
            for token in self.chunk_tokens:
                yield ChatGenerationChunk(message=AIMessageChunk(content=token))
            return

        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content=msg.content,
                tool_calls=list(msg.tool_calls or []),
            )
        )


class ChatServiceAndTasksTests(TestCase):
    """Verify multi-tenant isolation, queue dispatch, execution, and cancellation."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user_a = UserModel.objects.create_user(username="svc_user_a", password="secret")
        cls.user_b = UserModel.objects.create_user(username="svc_user_b", password="secret")
        cls.company_1 = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Service Agro Ltda",
            cnpj="11222333000181",
            active=True,
        )
        cls.company_2 = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Service Trading S.A.",
            cnpj="44555666000170",
            active=True,
        )
        cls.personal_company, _ = create_personal_workspace(user=cls.user_a)

        cls.membership_a1 = CompanyMembership.objects.create(
            company=cls.company_1,
            user=cls.user_a,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )
        cls.membership_b1 = CompanyMembership.objects.create(
            company=cls.company_1,
            user=cls.user_b,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )
        cls.membership_a2 = CompanyMembership.objects.create(
            company=cls.company_2,
            user=cls.user_a,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )

        cls.participant = Participant.objects.create(
            company=cls.company_1,
            created_by=cls.user_a,
            responsible_user=cls.user_a,
            person_type=Participant.PersonType.INDIVIDUAL,
            name="Produtor Horizonte",
            document="11144477735",
            state_uf="MT",
            city="Sorriso",
        )

    def test_thread_and_run_lookup_isolate_across_users_and_companies(self) -> None:
        ctx_a1 = load_execution_context(user_id=self.user_a.pk, company_id=self.company_1.pk)
        ctx_b1 = load_execution_context(user_id=self.user_b.pk, company_id=self.company_1.pk)
        ctx_a2 = load_execution_context(user_id=self.user_a.pk, company_id=self.company_2.pk)

        backend = _FakeRedisBackend()
        sub = submit_user_message(
            ctx=ctx_a1,
            content="  Me liste os produtores cadastrados hoje  ",
            create_if_missing=True,
            dispatch_async=False,
            stream_client=backend,
        )

        self.assertEqual(
            sub.thread.title,
            build_thread_title_from_prompt("Me liste os produtores cadastrados hoje"),
        )
        self.assertEqual(len(list_threads(ctx=ctx_a1)), 1)
        self.assertEqual(list_threads(ctx=ctx_b1), [])
        self.assertEqual(list_threads(ctx=ctx_a2), [])

        for foreign_ctx in (ctx_b1, ctx_a2):
            with self.assertRaises(AgentNotFoundError):
                get_thread_for_actor(ctx=foreign_ctx, thread_id=sub.thread.pk)
            with self.assertRaises(AgentNotFoundError):
                list_thread_messages(ctx=foreign_ctx, thread_id=sub.thread.pk)
            with self.assertRaises(AgentNotFoundError):
                get_run_for_actor(ctx=foreign_ctx, run_id=sub.run.pk)
            with self.assertRaises(AgentNotFoundError):
                submit_user_message(
                    ctx=foreign_ctx,
                    thread_id=sub.thread.pk,
                    content="Tentativa IDOR",
                    dispatch_async=False,
                )
            with self.assertRaises(AgentNotFoundError):
                request_run_cancellation(ctx=foreign_ctx, run_id=sub.run.pk)

        with self.assertRaises(AgentNotFoundError):
            get_thread_for_actor(ctx=ctx_a1, thread_id="not-a-valid-uuid")

        # Cannot archive while active run exists
        with self.assertRaises(AgentValidationError):
            archive_thread(ctx=ctx_a1, thread_id=sub.thread.pk)

    @override_settings(AGENTS_CELERY_QUEUE="ai", AGENTS_MAX_ACTIVE_RUNS_PER_USER=1)
    def test_submit_dispatches_to_ai_queue_and_handles_concurrency_or_broker_errors(self) -> None:
        ctx_a1 = load_execution_context(user_id=self.user_a.pk, company_id=self.company_1.pk)
        backend = _FakeRedisBackend()
        dispatched: list[dict[str, Any]] = []

        def _fake_apply_async(**kwargs: Any) -> None:
            dispatched.append(kwargs)

        with patch.object(execute_chat_run_task, "apply_async", side_effect=_fake_apply_async):
            sub = submit_user_message(
                ctx=ctx_a1,
                content="Resumo da carteira",
                create_if_missing=True,
                stream_client=backend,
            )

        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0]["queue"], "ai")
        self.assertEqual(dispatched[0]["kwargs"], {"run_id": str(sub.run.pk)})
        self.assertEqual(dispatched[0]["task_id"], sub.task_id)

        # Second active submission hits concurrency cap
        with self.assertRaises(AgentConcurrencyError) as exc_ctx:
            submit_user_message(
                ctx=ctx_a1,
                thread_id=sub.thread.pk,
                content="Outra pergunta concorrente",
                dispatch_async=False,
            )
        self.assertEqual(exc_ctx.exception.error_code, "thread_concurrency_limit")

        # Cancel queued run -> frees concurrency slot and emits cancelled status
        cancelled = request_run_cancellation(
            ctx=ctx_a1,
            run_id=sub.run.pk,
            stream_client=backend,
        )
        self.assertEqual(cancelled.status, AgentRun.Status.CANCELLED)

        # Worker picking up already-cancelled queued run stays an idempotent no-op
        noop_res = run_chat_execution(
            run_id=str(sub.run.pk),
            stream_client=backend,
        )
        self.assertEqual(noop_res["status"], AgentRun.Status.CANCELLED)

        # Broker failure marks run FAILED so user isn't locked out by concurrency cap
        with patch.object(
            execute_chat_run_task,
            "apply_async",
            side_effect=KombuError("redis unavailable"),
        ):
            with self.assertRaises(AgentQueueError):
                submit_user_message(
                    ctx=ctx_a1,
                    thread_id=sub.thread.pk,
                    content="Nova tentativa",
                    stream_client=backend,
                )

        failed_run = AgentRun.objects.filter(thread=sub.thread).order_by("-created_at").first()
        self.assertIsNotNone(failed_run)
        self.assertEqual(failed_run.status, AgentRun.Status.FAILED)
        self.assertEqual(failed_run.error_code, "queue_dispatch_failed")

    def test_run_chat_execution_streams_thinking_tools_tokens_and_persists_message(self) -> None:
        ctx_a1 = load_execution_context(user_id=self.user_a.pk, company_id=self.company_1.pk)
        backend = _FakeRedisBackend()

        sub = submit_user_message(
            ctx=ctx_a1,
            content="Busque o Produtor Horizonte",
            create_if_missing=True,
            dispatch_async=False,
            stream_client=backend,
        )

        scripted = _StreamingScriptedModel(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "list_producers",
                            "args": {"search": "Horizonte", "limit": 5},
                            "id": "call_prod_1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(content=""),
            ],
            thinking_tokens=["Verificando produtores..."],
            chunk_tokens=["Produtor ", "Horizonte ", "localizado."],
        )

        with open_checkpointer(backend="memory") as checkpointer:
            outcome = run_chat_execution(
                run_id=str(sub.run.pk),
                celery_task_id="worker-task-1",
                checkpointer=checkpointer,
                model=scripted,
                stream_client=backend,
            )

        self.assertEqual(outcome["status"], AgentRun.Status.SUCCEEDED)
        sub.run.refresh_from_db()
        self.assertEqual(sub.run.status, AgentRun.Status.SUCCEEDED)
        self.assertEqual(sub.run.celery_task_id, "worker-task-1")
        self.assertIsNotNone(sub.run.finished_at)

        _, messages = list_thread_messages(ctx=ctx_a1, thread_id=sub.thread.pk)
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0].role, AgentMessage.Role.USER)
        self.assertEqual(messages[1].role, AgentMessage.Role.ASSISTANT)
        self.assertEqual(messages[1].content, "Produtor Horizonte localizado.")
        self.assertTrue(messages[1].metadata["has_thinking"])
        self.assertEqual(
            messages[1].metadata["tools"],
            [{"tool": "list_producers", "call_id": "call_prod_1", "status": "completed"}],
        )

        stream_key = build_run_stream_key(sub.run.pk)
        events = [entry[1]["event"] for entry in backend.streams[stream_key]]
        # Verify full expected ordered lifecycle across queued -> running -> tools -> thinking -> tokens -> done
        self.assertEqual(events[0], "status")  # queued
        self.assertEqual(events[1], "status")  # running
        self.assertIn("tool_start", events)
        self.assertIn("tool_end", events)
        self.assertIn("thinking", events)
        self.assertEqual(events.count("token"), 3)
        self.assertEqual(events[-1], "done")

    def test_run_chat_execution_stops_when_actor_deactivated_after_queueing(self) -> None:
        ctx_a1 = load_execution_context(user_id=self.user_a.pk, company_id=self.company_1.pk)
        backend = _FakeRedisBackend()

        sub = submit_user_message(
            ctx=ctx_a1,
            content="Pergunta antes de desativar",
            create_if_missing=True,
            dispatch_async=False,
            stream_client=backend,
        )

        self.membership_a1.active = False
        self.membership_a1.save(update_fields=["active"])
        try:
            with open_checkpointer(backend="memory") as checkpointer:
                outcome = run_chat_execution(
                    run_id=str(sub.run.pk),
                    checkpointer=checkpointer,
                    model=_StreamingScriptedModel(responses=[AIMessage(content="Never")]),
                    stream_client=backend,
                )
        finally:
            self.membership_a1.active = True
            self.membership_a1.save(update_fields=["active"])

        self.assertEqual(outcome["status"], AgentRun.Status.FAILED)
        sub.run.refresh_from_db()
        self.assertEqual(sub.run.error_code, "context_unauthorized")

        import asyncio

        events = asyncio.run(
            self._collect_stream_events(sub.run.pk, backend)
        )
        self.assertEqual(events[-1].event, "error")
        self.assertEqual(events[-1].data["error_code"], "context_unauthorized")

    def test_run_chat_execution_supports_mid_run_cancellation_and_sanitizes_internal_errors(self) -> None:
        ctx_a1 = load_execution_context(user_id=self.user_a.pk, company_id=self.company_1.pk)
        backend = _FakeRedisBackend()

        sub_cancel = submit_user_message(
            ctx=ctx_a1,
            content="Cancelar no meio",
            create_if_missing=True,
            dispatch_async=False,
            stream_client=backend,
        )

        def _cancel_on_tool_turn(call_idx: int) -> None:
            if call_idx == 1:
                request_run_cancellation(
                    ctx=ctx_a1,
                    run_id=sub_cancel.run.pk,
                    stream_client=backend,
                )

        scripted_cancel = _StreamingScriptedModel(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "get_dashboard_summary",
                            "args": {},
                            "id": "call_dash",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(content="Nunca deveria finalizar"),
            ],
            on_call_hook=_cancel_on_tool_turn,
        )

        with open_checkpointer(backend="memory") as checkpointer:
            outcome = run_chat_execution(
                run_id=str(sub_cancel.run.pk),
                checkpointer=checkpointer,
                model=scripted_cancel,
                stream_client=backend,
            )

        self.assertEqual(outcome["status"], AgentRun.Status.CANCELLED)
        sub_cancel.run.refresh_from_db()
        self.assertEqual(sub_cancel.run.status, AgentRun.Status.CANCELLED)

        # Internal exception must NOT leak raw details to user-visible error message
        sub_err = submit_user_message(
            ctx=ctx_a1,
            thread_id=sub_cancel.thread.pk,
            content="Disparar erro interno",
            dispatch_async=False,
            stream_client=backend,
        )
        exploding_model = _StreamingScriptedModel(
            responses=[],
            raise_on_call=RuntimeError("SECRET_DB_DSN=postgres://secret"),
        )
        with open_checkpointer(backend="memory") as checkpointer:
            err_outcome = run_chat_execution(
                run_id=str(sub_err.run.pk),
                checkpointer=checkpointer,
                model=exploding_model,
                stream_client=backend,
            )

        self.assertEqual(err_outcome["status"], AgentRun.Status.FAILED)
        sub_err.run.refresh_from_db()
        self.assertEqual(sub_err.run.error_code, "internal_error")
        self.assertNotIn("SECRET_DB_DSN", sub_err.run.error_message)

        # Recursion limit maps to clear user-friendly message
        sub_rec = submit_user_message(
            ctx=ctx_a1,
            thread_id=sub_cancel.thread.pk,
            content="Disparar recursion",
            dispatch_async=False,
            stream_client=backend,
        )
        rec_model = _StreamingScriptedModel(
            responses=[],
            raise_on_call=GraphRecursionError("recursion cap"),
        )
        with open_checkpointer(backend="memory") as checkpointer:
            rec_outcome = run_chat_execution(
                run_id=str(sub_rec.run.pk),
                checkpointer=checkpointer,
                model=rec_model,
                stream_client=backend,
            )
        self.assertEqual(rec_outcome["status"], AgentRun.Status.FAILED)
        sub_rec.run.refresh_from_db()
        self.assertEqual(sub_rec.run.error_code, "recursion_limit")

        # Upstream httpx.ReadTimeout maps cleanly to error_code='timeout' (no generic internal error)
        import httpx

        sub_to = submit_user_message(
            ctx=ctx_a1,
            thread_id=sub_cancel.thread.pk,
            content="Disparar timeout",
            dispatch_async=False,
            stream_client=backend,
        )
        timeout_model = _StreamingScriptedModel(
            responses=[],
            raise_on_call=httpx.ReadTimeout("The read operation timed out"),
        )
        with open_checkpointer(backend="memory") as checkpointer:
            to_outcome = run_chat_execution(
                run_id=str(sub_to.run.pk),
                checkpointer=checkpointer,
                model=timeout_model,
                stream_client=backend,
            )
        self.assertEqual(to_outcome["status"], AgentRun.Status.FAILED)
        sub_to.run.refresh_from_db()
        self.assertEqual(sub_to.run.error_code, "timeout")
        self.assertIn("demorou", sub_to.run.error_message.lower())

        # When fallback_model is configured and primary times out before text tokens, recover transparently
        sub_fb = submit_user_message(
            ctx=ctx_a1,
            thread_id=sub_cancel.thread.pk,
            content="Acionar fallback",
            dispatch_async=False,
            stream_client=backend,
        )
        fallback_llm = _StreamingScriptedModel(
            responses=[AIMessage(content="Resposta via fallback.")]
        )
        with open_checkpointer(backend="memory") as checkpointer:
            fb_outcome = run_chat_execution(
                run_id=str(sub_fb.run.pk),
                checkpointer=checkpointer,
                model=timeout_model,
                fallback_model=fallback_llm,
                stream_client=backend,
            )
        self.assertEqual(fb_outcome["status"], AgentRun.Status.SUCCEEDED)
        sub_fb.run.refresh_from_db()
        self.assertEqual(sub_fb.run.status, AgentRun.Status.SUCCEEDED)
        fb_msg = AgentMessage.objects.get(pk=fb_outcome["message_id"])
        self.assertEqual(fb_msg.content, "Resposta via fallback.")

        # When primary times out AFTER emitting text tokens, fallback must NOT run
        # (prevents gluing two separate model responses into the same message).
        class _MidStreamTimeoutModel(_StreamingScriptedModel):
            def _stream(
                self,
                messages: list[AnyMessage],
                stop: list[str] | None = None,
                run_manager: Any = None,
                **kwargs: Any,
            ) -> Iterator[ChatGenerationChunk]:
                yield ChatGenerationChunk(message=AIMessageChunk(content="Parcial inicial "))
                raise httpx.ReadTimeout("Mid-stream read timeout")

        sub_mid = submit_user_message(
            ctx=ctx_a1,
            thread_id=sub_cancel.thread.pk,
            content="Timeout no meio do texto",
            dispatch_async=False,
            stream_client=backend,
        )
        unused_fallback = _StreamingScriptedModel(
            responses=[AIMessage(content="Texto colado proibido.")]
        )
        with open_checkpointer(backend="memory") as checkpointer:
            mid_outcome = run_chat_execution(
                run_id=str(sub_mid.run.pk),
                checkpointer=checkpointer,
                model=_MidStreamTimeoutModel(responses=[]),
                fallback_model=unused_fallback,
                stream_client=backend,
            )
        self.assertEqual(mid_outcome["status"], AgentRun.Status.FAILED)
        self.assertEqual(unused_fallback.call_index, 0)
        sub_mid.run.refresh_from_db()
        self.assertEqual(sub_mid.run.error_code, "timeout")
        mid_msgs = AgentMessage.objects.filter(
            run=sub_mid.run, role=AgentMessage.Role.ASSISTANT
        )
        self.assertEqual(mid_msgs.count(), 1)
        mid_msg = mid_msgs.first()
        self.assertEqual(mid_msg.content, "Parcial inicial")
        self.assertEqual(mid_msg.metadata["status"], "timeout")
        self.assertNotIn("Texto colado proibido", mid_msg.content)

    @staticmethod
    async def _collect_stream_events(run_id: Any, backend: _FakeRedisBackend) -> list[Any]:
        return [
            ev
            async for ev in iter_run_stream_events(
                run_id,
                client=backend,
                block_ms=1,
                max_idle_polls=2,
            )
        ]
