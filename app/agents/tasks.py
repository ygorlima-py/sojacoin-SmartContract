"""Celery tasks executing conversational AI agent runs on the dedicated ``-Q ai`` queue."""

from __future__ import annotations

import logging
import time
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
from companies.rules.permissions import has_module_permission

logger = logging.getLogger(__name__)

_ACTION_REQUIRED_PERMISSIONS: dict[str, str] = {
    "create_producer": "can_manage_producers",
    "update_producer": "can_manage_producers",
    "create_farm": "can_manage_producers",
    "update_farm": "can_manage_producers",
    "cancel_barter_order": "can_manage_orders",
    "cancel_cpr": "can_manage_cprs",
    "cancel_trading_contract": "can_manage_contracts",
}

_TRUNCATED_NOTICE = (
    "\n\n_(Resposta interrompida por limite de tamanho. "
    "Peça para continuar se precisar do restante.)_"
)
_EMPTY_RESPONSE_MESSAGE = (
    "Não foi possível gerar uma resposta completa para esta solicitação. "
    "Tente reformular ou dividir a pergunta."
)


def _finalize_telemetry(
    sink: dict[str, Any],
    *,
    started_at: float,
    error_code: str = "",
) -> dict[str, Any]:
    sink["duration_ms"] = round((time.monotonic() - started_at) * 1000, 1)
    sink["error_code"] = error_code
    return dict(sink)


def _log_run_telemetry(run_id: Any, *, status: str, telemetry: dict[str, Any]) -> None:
    logger.info(
        "agent_run_telemetry run_id=%s status=%s model_req=%s model_served=%s "
        "provider=%s fallback=%s calls=%s prompt_tok=%s cached_tok=%s "
        "comp_tok=%s reason_tok=%s cost_usd=%s ttft_ms=%s duration_ms=%s "
        "finish=%s err=%s",
        run_id,
        status,
        telemetry.get("model_requested", ""),
        telemetry.get("model_served", ""),
        telemetry.get("provider_served", ""),
        telemetry.get("used_fallback", False),
        telemetry.get("model_calls", 0),
        telemetry.get("prompt_tokens", 0),
        telemetry.get("cached_tokens", 0),
        telemetry.get("completion_tokens", 0),
        telemetry.get("reasoning_tokens", 0),
        telemetry.get("estimated_cost_usd", 0.0),
        telemetry.get("ttft_ms"),
        telemetry.get("duration_ms"),
        telemetry.get("finish_reason", ""),
        telemetry.get("error_code", ""),
    )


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
    resume_approved: bool | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
    model: BaseChatModel | None = None,
    fallback_model: BaseChatModel | None = None,
    summary_model: BaseChatModel | None = None,
    stream_client: Any | None = None,
) -> dict[str, Any]:
    """Execute or resume one :class:`AgentRun` with fresh DB context, streaming, and cancel."""

    pending_action_before_resume = ""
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

        if resume_approved is not None:
            pending_action_before_resume = str(
                (run.pending_approval or {}).get("action") or ""
            )

        run.mark_running(celery_task_id=celery_task_id)

    user_message = None
    if resume_approved is None:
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

        # Critical HITL security rule: verify the actor still holds the module write
        # permission after pausing at interrupt() before resuming with approved=True.
        if resume_approved is True:
            required_perm = _ACTION_REQUIRED_PERMISSIONS.get(pending_action_before_resume)
            if required_perm and not has_module_permission(ctx.membership, required_perm):
                safe_msg = (
                    "Sua permissão para esta operação foi revogada antes da confirmação. "
                    "Nenhuma alteração foi realizada."
                )
                logger.warning(
                    "AgentRun %s resume blocked: revoked permission '%s' for action '%s'.",
                    run.pk,
                    required_perm,
                    pending_action_before_resume,
                )
                run.mark_failed(
                    error_code="permission_revoked",
                    error_message=safe_msg,
                )
                _emit_safe(
                    publisher,
                    {
                        "type": "error",
                        "error_code": "permission_revoked",
                        "message": safe_msg,
                    },
                )
                return {"status": AgentRun.Status.FAILED}

        tools_used: list[dict[str, str]] = []
        streamed_chunks: list[str] = []
        compacted = False
        has_thinking = False
        cancel_checks = 0
        telemetry_sink: dict[str, Any] = {}
        run_started_at = time.monotonic()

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
        stream_payload = user_message.content if user_message is not None else None
        resume_decision = (
            {"approved": bool(resume_approved)} if resume_approved is not None else None
        )
        try:
            if checkpointer is not None:
                result = agent.stream(
                    ctx,
                    run.thread.checkpoint_thread_id,
                    stream_payload,
                    emitter=_emitter,
                    checkpointer=checkpointer,
                    model=model,
                    fallback_model=fallback_model,
                    summary_model=summary_model,
                    reload_context=False,
                    stream_tokens=True,
                    should_cancel=_should_cancel,
                    emit_done=False,
                    emit_approval=False,
                    resume_decision=resume_decision,
                    telemetry=telemetry_sink,
                )
            else:
                with open_checkpointer(backend="postgres") as pg_checkpointer:
                    result = agent.stream(
                        ctx,
                        run.thread.checkpoint_thread_id,
                        stream_payload,
                        emitter=_emitter,
                        checkpointer=pg_checkpointer,
                        model=model,
                        fallback_model=fallback_model,
                        summary_model=summary_model,
                        reload_context=False,
                        stream_tokens=True,
                        should_cancel=_should_cancel,
                        emit_done=False,
                        emit_approval=False,
                        resume_decision=resume_decision,
                        telemetry=telemetry_sink,
                    )
        except AgentCancelledError:
            telemetry = _finalize_telemetry(
                telemetry_sink,
                started_at=run_started_at,
                error_code="cancelled",
            )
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
                locked_run.mark_cancelled(telemetry=telemetry)
            _log_run_telemetry(run.pk, status=AgentRun.Status.CANCELLED, telemetry=telemetry)
            _emit_safe(publisher, {"type": "status", "stage": "cancelled"})
            return {"status": AgentRun.Status.CANCELLED}
        except GraphRecursionError:
            safe_msg = (
                "A solicitação exigiu muitas etapas para ser concluída. "
                "Tente dividir em perguntas menores."
            )
            telemetry = _finalize_telemetry(
                telemetry_sink,
                started_at=run_started_at,
                error_code="recursion_limit",
            )
            logger.warning("AgentRun %s hit LangGraph recursion limit.", run.pk)
            run.mark_failed(
                error_code="recursion_limit",
                error_message=safe_msg,
                telemetry=telemetry,
            )
            _log_run_telemetry(run.pk, status=AgentRun.Status.FAILED, telemetry=telemetry)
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
            telemetry = _finalize_telemetry(
                telemetry_sink,
                started_at=run_started_at,
                error_code=error_code,
            )
            logger.warning(
                "AgentRun %s failed with domain error (%s): %s",
                run.pk,
                exc.error_code,
                raw_error,
            )
            partial_text = "".join(streamed_chunks).strip()
            with transaction.atomic():
                locked_run = AgentRun.objects.select_for_update().get(pk=run.pk)
                if partial_text:
                    _persist_assistant_message(
                        run=locked_run,
                        content=partial_text,
                        metadata={
                            "status": "error",
                            "tools": tools_used,
                            "compacted": compacted,
                            "has_thinking": has_thinking,
                        },
                    )
                locked_run.mark_failed(
                    error_code=error_code,
                    error_message=safe_msg,
                    telemetry=telemetry,
                )
            _log_run_telemetry(run.pk, status=AgentRun.Status.FAILED, telemetry=telemetry)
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
            telemetry = _finalize_telemetry(
                telemetry_sink,
                started_at=run_started_at,
                error_code="timeout",
            )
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
                locked_run.mark_failed(
                    error_code="timeout",
                    error_message=safe_msg,
                    telemetry=telemetry,
                )
            _log_run_telemetry(run.pk, status=AgentRun.Status.FAILED, telemetry=telemetry)
            _emit_safe(
                publisher,
                {"type": "error", "error_code": "timeout", "message": safe_msg},
            )
            return {"status": AgentRun.Status.FAILED}
        except (httpx.HTTPError, httpcore.NetworkError):
            safe_msg = "O AI Copilot está temporariamente indisponível. Tente novamente em alguns instantes."
            telemetry = _finalize_telemetry(
                telemetry_sink,
                started_at=run_started_at,
                error_code="service_unavailable",
            )
            logger.warning("AgentRun %s failed due to upstream HTTP error.", run.pk, exc_info=True)
            run.mark_failed(
                error_code="service_unavailable",
                error_message=safe_msg,
                telemetry=telemetry,
            )
            _log_run_telemetry(run.pk, status=AgentRun.Status.FAILED, telemetry=telemetry)
            _emit_safe(
                publisher,
                {"type": "error", "error_code": "service_unavailable", "message": safe_msg},
            )
            return {"status": AgentRun.Status.FAILED}
        except Exception:
            safe_msg = "Ocorreu um erro interno ao processar sua solicitação."
            telemetry = _finalize_telemetry(
                telemetry_sink,
                started_at=run_started_at,
                error_code="internal_error",
            )
            logger.exception("Unexpected failure executing AgentRun %s.", run.pk)
            run.mark_failed(
                error_code="internal_error",
                error_message=safe_msg,
                telemetry=telemetry,
            )
            _log_run_telemetry(run.pk, status=AgentRun.Status.FAILED, telemetry=telemetry)
            _emit_safe(
                publisher,
                {
                    "type": "error",
                    "error_code": "internal_error",
                    "message": safe_msg,
                },
            )
            return {"status": AgentRun.Status.FAILED}

        if result.get("interrupted"):
            interrupt_id = str(result.get("interrupt_id") or "")
            approval_data = dict(result.get("approval") or {})
            pending_approval = {"interrupt_id": interrupt_id, **approval_data}
            telemetry = _finalize_telemetry(
                telemetry_sink,
                started_at=run_started_at,
                error_code="",
            )
            with transaction.atomic():
                locked_run = AgentRun.objects.select_for_update().get(pk=run.pk)
                if locked_run.cancel_requested or is_run_cancellation_requested(
                    run.pk,
                    stream_client=stream_client,
                    check_db=False,
                ):
                    locked_run.mark_cancelled(telemetry=telemetry)
                    cancelled_while_pausing = True
                else:
                    locked_run.mark_waiting_approval(
                        pending_approval=pending_approval,
                        telemetry=telemetry,
                    )
                    cancelled_while_pausing = False

            if cancelled_while_pausing:
                _log_run_telemetry(run.pk, status=AgentRun.Status.CANCELLED, telemetry=telemetry)
                _emit_safe(publisher, {"type": "status", "stage": "cancelled"})
                return {"status": AgentRun.Status.CANCELLED}

            _log_run_telemetry(
                run.pk,
                status=AgentRun.Status.WAITING_APPROVAL,
                telemetry=telemetry,
            )
            _emit_safe(
                publisher,
                {
                    "type": "approval_required",
                    "run_id": str(run.pk),
                    "interrupt_id": interrupt_id,
                    "approval": pending_approval,
                },
            )
            return {
                "status": AgentRun.Status.WAITING_APPROVAL,
                "interrupt_id": interrupt_id,
                "approval": pending_approval,
            }

        raw_final_content = str(result.get("content") or "").strip() or "".join(
            streamed_chunks
        ).strip()
        is_truncated = bool(result.get("truncated"))
        is_empty = not raw_final_content
        if is_empty:
            logger.warning(
                "AgentRun %s finished without visible assistant content (finish_reason=%s).",
                run.pk,
                result.get("finish_reason", ""),
            )
            final_content = _EMPTY_RESPONSE_MESSAGE
            assistant_status = "empty"
        elif is_truncated:
            final_content = f"{raw_final_content}{_TRUNCATED_NOTICE}"
            assistant_status = "completed"
        else:
            final_content = raw_final_content
            assistant_status = "completed"

        assistant_metadata: dict[str, Any] = {
            "status": assistant_status,
            "tools": tools_used,
            "compacted": compacted,
            "has_thinking": has_thinking,
        }
        if is_truncated:
            assistant_metadata["truncated"] = True

        telemetry = _finalize_telemetry(
            telemetry_sink,
            started_at=run_started_at,
            error_code="empty_response" if is_empty else "",
        )

        with transaction.atomic():
            locked_run = AgentRun.objects.select_for_update().get(pk=run.pk)
            if locked_run.cancel_requested or is_run_cancellation_requested(
                run.pk,
                stream_client=stream_client,
                check_db=False,
            ):
                if raw_final_content:
                    _persist_assistant_message(
                        run=locked_run,
                        content=raw_final_content,
                        metadata={**assistant_metadata, "status": "cancelled"},
                    )
                locked_run.mark_cancelled(telemetry=telemetry)
                cancelled_final = True
                assistant_msg = None
            else:
                assistant_msg = _persist_assistant_message(
                    run=locked_run,
                    content=final_content,
                    metadata=assistant_metadata,
                )
                locked_run.mark_succeeded(telemetry=telemetry)
                cancelled_final = False

        if cancelled_final:
            _log_run_telemetry(run.pk, status=AgentRun.Status.CANCELLED, telemetry=telemetry)
            _emit_safe(publisher, {"type": "status", "stage": "cancelled"})
            return {"status": AgentRun.Status.CANCELLED}

        _log_run_telemetry(run.pk, status=AgentRun.Status.SUCCEEDED, telemetry=telemetry)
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


def run_chat_resume(
    *,
    run_id: str,
    approved: bool,
    celery_task_id: str = "",
    checkpointer: BaseCheckpointSaver | None = None,
    model: BaseChatModel | None = None,
    fallback_model: BaseChatModel | None = None,
    summary_model: BaseChatModel | None = None,
    stream_client: Any | None = None,
) -> dict[str, Any]:
    """Resume a paused HITL :class:`AgentRun` with fresh DB permission revalidation."""

    return run_chat_execution(
        run_id=run_id,
        celery_task_id=celery_task_id,
        resume_approved=bool(approved),
        checkpointer=checkpointer,
        model=model,
        fallback_model=fallback_model,
        summary_model=summary_model,
        stream_client=stream_client,
    )


@shared_task(
    bind=True,
    name="agents.tasks.execute_chat_resume_task",
    soft_time_limit=120,
    time_limit=150,
)
def execute_chat_resume_task(self, *, run_id: str, approved: bool) -> dict[str, Any]:
    """Celery task routed to ``-Q ai`` resuming an interrupted HITL execution."""

    celery_task_id = str(getattr(self.request, "id", "") or "")
    return run_chat_resume(
        run_id=run_id,
        approved=bool(approved),
        celery_task_id=celery_task_id,
    )
