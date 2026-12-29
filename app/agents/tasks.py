"""Celery tasks executing conversational AI agent runs on the dedicated ``-Q ai`` queue."""

from __future__ import annotations

import logging
from typing import Any

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.db import transaction
import httpcore
import httpx
from kombu.exceptions import KombuError
from langchain_core.language_models import BaseChatModel
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.errors import GraphRecursionError

from agents.chat import ChatAgent
from agents.exceptions import (
    AgentCancelledError,
    AgentContextError,
    AgentError,
    sanitize_user_error_message,
)
from agents.models import AgentMessage, AgentRun
from agents.runtime.context import load_execution_context
from agents.runtime.llm import open_checkpointer
from agents.runtime.stream import RunStreamPublisher
from agents.services.chat import is_run_cancellation_requested

logger = logging.getLogger(__name__)


def _emit_safe(publisher: RunStreamPublisher, event: dict[str, Any]) -> None:
    """Publish a stream event without letting transient Redis failures mask DB state."""

    try:
        publisher.publish(event)
    except (KombuError, OSError, RuntimeError):
        logger.warning(
            "Failed to publish stream event '%s' for run %s.",
            event.get("type"),
            publisher.run_id,
            exc_info=True,
        )


def _persist_assistant_message(
    *,
    run: AgentRun,
    content: str,
    metadata: dict[str, Any],
) -> AgentMessage:
    return AgentMessage.objects.create(
        thread_id=run.thread_id,
        run=run,
        role=AgentMessage.Role.ASSISTANT,
        content=content,
        metadata=metadata,
    )


def run_chat_execution(
    *,
    run_id: str,
    celery_task_id: str = "",
    checkpointer: BaseCheckpointSaver | None = None,
    model: BaseChatModel | None = None,
    fallback_model: BaseChatModel | None = None,
    summary_model: BaseChatModel | None = None,
    stream_client: Any | None = None,
) -> dict[str, Any]:
    """Execute one persisted :class:`AgentRun` with fresh DB context, streaming, and cancel."""

    with transaction.atomic():
        run = (
            AgentRun.objects.select_for_update()
            .select_related("thread")
            .filter(pk=run_id)
            .first()
        )
        if run is None:
            logger.warning("AgentRun %s not found before task execution.", run_id)
            return {"status": "missing"}

        if run.is_terminal:
            return {"status": run.status}

        if run.cancel_requested:
            run.mark_cancelled()
            with RunStreamPublisher(run.pk, client=stream_client) as publisher:
                _emit_safe(publisher, {"type": "status", "stage": "cancelled"})
            return {"status": AgentRun.Status.CANCELLED}

        run.mark_running(celery_task_id=celery_task_id)

    user_message = (
        AgentMessage.objects.filter(run=run, role=AgentMessage.Role.USER)
        .order_by("-sequence")
        .first()
    )
    if user_message is None:
        safe_msg = "Mensagem inicial da execução não encontrada."
        run.mark_failed(error_code="missing_user_message", error_message=safe_msg)
        with RunStreamPublisher(run.pk, client=stream_client) as publisher:
            _emit_safe(
                publisher,
                {"type": "error", "error_code": "missing_user_message", "message": safe_msg},
            )
        return {"status": AgentRun.Status.FAILED}

    with RunStreamPublisher(run.pk, client=stream_client) as publisher:
        try:
            # Reload fresh PostgreSQL user/company/membership gates before touching tools or LLM.
            ctx = load_execution_context(
                user_id=run.user_id,
                company_id=run.company_id,
            )
        except AgentContextError as exc:
            logger.warning("AgentRun %s context rejected: %s", run.pk, exc)
            safe_msg = sanitize_user_error_message(str(exc))
            run.mark_failed(
                error_code="context_unauthorized",
                error_message=safe_msg,
            )
            _emit_safe(
                publisher,
                {
                    "type": "error",
                    "error_code": "context_unauthorized",
                    "message": safe_msg,
                },
            )
            return {"status": AgentRun.Status.FAILED}

        tools_used: list[dict[str, str]] = []
        streamed_chunks: list[str] = []
        compacted = False
        has_thinking = False
        cancel_checks = 0

        def _should_cancel() -> bool:
            nonlocal cancel_checks
            cancel_checks += 1
            # Check Redis on every step and hit PostgreSQL periodically so cancellation
            # works even if Redis is briefly unreachable while minimizing DB load.
            return is_run_cancellation_requested(
                run.pk,
                stream_client=stream_client,
                check_db=(cancel_checks % 5 == 1),
            )

        def _emitter(event: dict[str, Any]) -> None:
            nonlocal compacted, has_thinking
            ev_type = str(event.get("type") or "")
            if ev_type == "status" and event.get("stage") == "compacted":
                compacted = True
            elif ev_type == "thinking":
                has_thinking = True
            elif ev_type == "token":
                chunk_text = str(event.get("content") or "")
                if chunk_text:
                    streamed_chunks.append(chunk_text)
            elif ev_type == "tool_start":
                tools_used.append(
                    {
                        "tool": str(event.get("tool") or ""),
                        "call_id": str(event.get("call_id") or ""),
                        "status": "running",
                    }
                )
            elif ev_type == "tool_end":
                call_id = str(event.get("call_id") or "")
                tool_name = str(event.get("tool") or "")
                for item in reversed(tools_used):
                    if (call_id and item["call_id"] == call_id) or (
                        not call_id and item["tool"] == tool_name
                    ):
                        item["status"] = "completed"
                        break

            _emit_safe(publisher, event)

        agent = ChatAgent()
        try:
            if checkpointer is not None:
                result = agent.stream(
                    ctx,
                    run.thread.checkpoint_thread_id,
                    user_message.content,
                    emitter=_emitter,
                    checkpointer=checkpointer,
                    model=model,
                    fallback_model=fallback_model,
                    summary_model=summary_model,
                    reload_context=False,
                    stream_tokens=True,
                    should_cancel=_should_cancel,
                    emit_done=False,
                )
            else:
                with open_checkpointer(backend="postgres") as pg_checkpointer:
                    result = agent.stream(
                        ctx,
                        run.thread.checkpoint_thread_id,
                        user_message.content,
                        emitter=_emitter,
                        checkpointer=pg_checkpointer,
                        model=model,
                        fallback_model=fallback_model,
                        summary_model=summary_model,
                        reload_context=False,
                        stream_tokens=True,
                        should_cancel=_should_cancel,
                        emit_done=False,
                    )
        except AgentCancelledError:
            partial_text = "".join(streamed_chunks).strip()
            with transaction.atomic():
                locked_run = AgentRun.objects.select_for_update().get(pk=run.pk)
                if partial_text:
                    _persist_assistant_message(
                        run=locked_run,
                        content=partial_text,
                        metadata={
                            "status": "cancelled",
                            "tools": tools_used,
                            "compacted": compacted,
                            "has_thinking": has_thinking,
                        },
                    )
                locked_run.mark_cancelled()
            _emit_safe(publisher, {"type": "status", "stage": "cancelled"})
            return {"status": AgentRun.Status.CANCELLED}
        except GraphRecursionError:
            safe_msg = (
                "A solicitação exigiu muitas etapas para ser concluída. "
                "Tente dividir em perguntas menores."
            )
            logger.warning("AgentRun %s hit LangGraph recursion limit.", run.pk)
            run.mark_failed(error_code="recursion_limit", error_message=safe_msg)
            _emit_safe(
                publisher,
                {
                    "type": "error",
                    "error_code": "recursion_limit",
                    "message": safe_msg,
                },
            )
            return {"status": AgentRun.Status.FAILED}
        except AgentError as exc:
            raw_error = str(exc)
            safe_msg = sanitize_user_error_message(raw_error)
            error_code = (
                "service_unavailable"
                if safe_msg != raw_error.strip() and raw_error.strip()
                else exc.error_code
            )
            logger.warning(
                "AgentRun %s failed with domain error (%s): %s",
                run.pk,
                exc.error_code,
                raw_error,
            )
            run.mark_failed(error_code=error_code, error_message=safe_msg)
            _emit_safe(
                publisher,
                {
                    "type": "error",
                    "error_code": error_code,
                    "message": safe_msg,
                },
            )
            return {"status": AgentRun.Status.FAILED}
        except (SoftTimeLimitExceeded, httpx.TimeoutException, httpcore.TimeoutException, TimeoutError):
            safe_msg = "A resposta demorou mais do que o esperado. Tente novamente."
            logger.warning("AgentRun %s timed out during execution.", run.pk)
            partial_text = "".join(streamed_chunks).strip()
            with transaction.atomic():
                locked_run = AgentRun.objects.select_for_update().get(pk=run.pk)
                if partial_text:
                    _persist_assistant_message(
                        run=locked_run,
                        content=partial_text,
                        metadata={
                            "status": "timeout",
                            "tools": tools_used,
                            "compacted": compacted,
                            "has_thinking": has_thinking,
                        },
                    )
                locked_run.mark_failed(error_code="timeout", error_message=safe_msg)
            _emit_safe(
                publisher,
                {"type": "error", "error_code": "timeout", "message": safe_msg},
            )
            return {"status": AgentRun.Status.FAILED}
        except (httpx.HTTPError, httpcore.NetworkError):
            safe_msg = "O AI Copilot está temporariamente indisponível. Tente novamente em alguns instantes."
            logger.warning("AgentRun %s failed due to upstream HTTP error.", run.pk, exc_info=True)
            run.mark_failed(error_code="service_unavailable", error_message=safe_msg)
            _emit_safe(
                publisher,
                {"type": "error", "error_code": "service_unavailable", "message": safe_msg},
            )
            return {"status": AgentRun.Status.FAILED}
        except Exception:
            safe_msg = "Ocorreu um erro interno ao processar sua solicitação."
            logger.exception("Unexpected failure executing AgentRun %s.", run.pk)
            run.mark_failed(error_code="internal_error", error_message=safe_msg)
            _emit_safe(
                publisher,
                {
                    "type": "error",
                    "error_code": "internal_error",
                    "message": safe_msg,
                },
            )
            return {"status": AgentRun.Status.FAILED}

        final_content = str(result.get("content") or "").strip() or "".join(
            streamed_chunks
        ).strip()
        assistant_metadata = {
            "status": "completed",
            "tools": tools_used,
            "compacted": compacted,
            "has_thinking": has_thinking,
        }

        with transaction.atomic():
            locked_run = AgentRun.objects.select_for_update().get(pk=run.pk)
            if locked_run.cancel_requested or is_run_cancellation_requested(
                run.pk,
                stream_client=stream_client,
                check_db=False,
            ):
                if final_content:
                    _persist_assistant_message(
                        run=locked_run,
                        content=final_content,
                        metadata={**assistant_metadata, "status": "cancelled"},
                    )
                locked_run.mark_cancelled()
                cancelled_final = True
                assistant_msg = None
            else:
                assistant_msg = _persist_assistant_message(
                    run=locked_run,
                    content=final_content,
                    metadata=assistant_metadata,
                )
                locked_run.mark_succeeded()
                cancelled_final = False

        if cancelled_final:
            _emit_safe(publisher, {"type": "status", "stage": "cancelled"})
            return {"status": AgentRun.Status.CANCELLED}

        _emit_safe(
            publisher,
            {
                "type": "done",
                "content": final_content,
                "message_id": str(assistant_msg.pk) if assistant_msg else "",
            },
        )
        return {
            "status": AgentRun.Status.SUCCEEDED,
            "message_id": str(assistant_msg.pk) if assistant_msg else "",
        }


@shared_task(
    bind=True,
    name="agents.tasks.execute_chat_run_task",
    soft_time_limit=120,
    time_limit=150,
)
def execute_chat_run_task(self, *, run_id: str) -> dict[str, Any]:
    """Celery task routed to ``-Q ai`` that runs one conversational :class:`AgentRun`."""

    celery_task_id = str(getattr(self.request, "id", "") or "")
    return run_chat_execution(
        run_id=run_id,
        celery_task_id=celery_task_id,
    )
