"""Orchestration services for threads, concurrency-capped runs, Celery dispatch, and cancel."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
from typing import Any
from uuid import UUID, uuid4

from django.core.exceptions import ValidationError
from django.db import transaction
from kombu.exceptions import KombuError

from agents.conf import get_agent_runtime_config
from agents.exceptions import (
    AgentConcurrencyError,
    AgentNotFoundError,
    AgentQueueError,
    AgentValidationError,
)
from agents.models import AgentMessage, AgentRun, AgentThread
from agents.runtime.context import ExecutionContext
from agents.runtime.stream import (
    is_cancel_signaled,
    publish_cancel_signal,
    publish_run_event,
)

logger = logging.getLogger(__name__)

DEFAULT_MAX_PROMPT_CHARS = 20000
DEFAULT_THREAD_TITLE_CHARS = 72


@dataclass(frozen=True, slots=True)
class ChatSubmissionResult:
    """Result returned immediately after enqueueing an asynchronous agent run."""

    thread: AgentThread
    run: AgentRun
    user_message: AgentMessage
    task_id: str


def _parse_uuid_or_not_found(raw_id: UUID | str) -> UUID:
    if isinstance(raw_id, UUID):
        return raw_id
    try:
        return UUID(str(raw_id).strip())
    except (ValueError, TypeError, AttributeError) as exc:
        raise AgentNotFoundError() from exc


def build_thread_title_from_prompt(
    prompt: str,
    *,
    max_length: int = DEFAULT_THREAD_TITLE_CHARS,
) -> str:
    """Derive a concise, clean sidebar title from a user prompt."""

    normalized = " ".join((prompt or "").strip().split())
    if not normalized:
        return "Nova conversa"
    if len(normalized) <= max_length:
        return normalized
    truncated = normalized[: max(1, max_length - 3)].rstrip()
    if " " in truncated:
        truncated = truncated.rsplit(" ", 1)[0]
    return f"{truncated}..."


def list_threads(
    *,
    ctx: ExecutionContext,
    include_archived: bool = False,
    limit: int = 50,
) -> list[AgentThread]:
    """List threads owned strictly by ``(ctx.company_id, ctx.user_id)``."""

    ctx.validate_active()
    qs = AgentThread.objects.for_actor(
        company_id=ctx.company_id,
        user_id=ctx.user_id,
    )
    if not include_archived:
        qs = qs.active()
    safe_limit = max(1, min(int(limit), 200))
    return list(qs.order_by("-last_message_at", "-created_at")[:safe_limit])


def create_thread(
    *,
    ctx: ExecutionContext,
    title: str = "",
    agent_key: str = AgentThread.AgentKey.CHAT,
) -> AgentThread:
    """Create a new conversational thread bound to ``ctx``."""

    ctx.validate_active()
    try:
        return AgentThread.objects.create(
            company_id=ctx.company_id,
            user_id=ctx.user_id,
            agent_key=agent_key,
            title=title,
        )
    except ValidationError as exc:
        raise AgentValidationError("; ".join(exc.messages)) from exc


def get_thread_for_actor(
    *,
    ctx: ExecutionContext,
    thread_id: UUID | str,
    include_archived: bool = True,
) -> AgentThread:
    """Fetch a thread strictly scoped to ``(ctx.company_id, ctx.user_id)`` or raise 404."""

    ctx.validate_active()
    parsed_id = _parse_uuid_or_not_found(thread_id)
    qs = AgentThread.objects.for_actor(
        company_id=ctx.company_id,
        user_id=ctx.user_id,
    )
    if not include_archived:
        qs = qs.active()
    thread = qs.filter(pk=parsed_id).first()
    if thread is None:
        raise AgentNotFoundError()
    return thread


def list_thread_messages(
    *,
    ctx: ExecutionContext,
    thread_id: UUID | str,
) -> tuple[AgentThread, list[AgentMessage]]:
    """Return an owned thread and its full durable transcript ordered by sequence."""

    thread = get_thread_for_actor(ctx=ctx, thread_id=thread_id, include_archived=True)
    messages = list(
        AgentMessage.objects.filter(thread_id=thread.pk)
        .select_related("run")
        .order_by("sequence", "created_at", "id")
    )
    return thread, messages


def archive_thread(
    *,
    ctx: ExecutionContext,
    thread_id: UUID | str,
) -> AgentThread:
    """Soft-archive an owned thread if no execution is currently active."""

    thread = get_thread_for_actor(ctx=ctx, thread_id=thread_id, include_archived=True)
    if AgentRun.objects.active().filter(thread_id=thread.pk).exists():
        raise AgentValidationError(
            "Cancele ou aguarde a execução ativa antes de arquivar a conversa."
        )
    thread.archive()
    return thread


def get_run_for_actor(
    *,
    ctx: ExecutionContext,
    run_id: UUID | str,
) -> AgentRun:
    """Fetch an :class:`AgentRun` owned by ``(ctx.company_id, ctx.user_id)`` or raise 404."""

    ctx.validate_active()
    parsed_id = _parse_uuid_or_not_found(run_id)
    run = (
        AgentRun.objects.for_actor(company_id=ctx.company_id, user_id=ctx.user_id)
        .select_related("thread")
        .filter(pk=parsed_id)
        .first()
    )
    if run is None:
        raise AgentNotFoundError()
    return run


def submit_user_message(
    *,
    ctx: ExecutionContext,
    content: str,
    thread_id: UUID | str | None = None,
    create_if_missing: bool = False,
    dispatch_async: bool = True,
    stream_client: Any | None = None,
    task_dispatcher: Callable[..., Any] | None = None,
) -> ChatSubmissionResult:
    """Persist a user message, acquire a concurrency-capped run, and enqueue Celery ``-Q ai``."""

    ctx.validate_active()

    cleaned_content = (content or "").strip()
    if not cleaned_content:
        raise AgentValidationError("Digite uma mensagem antes de enviar.")
    if len(cleaned_content) > DEFAULT_MAX_PROMPT_CHARS:
        raise AgentValidationError(
            f"A mensagem excede o limite máximo de {DEFAULT_MAX_PROMPT_CHARS} caracteres."
        )

    cfg = get_agent_runtime_config()
    task_id = str(uuid4())

    with transaction.atomic():
        if thread_id is not None:
            thread = get_thread_for_actor(
                ctx=ctx,
                thread_id=thread_id,
                include_archived=True,
            )
            if not thread.title.strip():
                thread.title = build_thread_title_from_prompt(cleaned_content)
                thread.save(update_fields=["title", "updated_at"])
        elif create_if_missing:
            thread = create_thread(
                ctx=ctx,
                title=build_thread_title_from_prompt(cleaned_content),
            )
        else:
            raise AgentValidationError("Informe a conversa de destino.")

        try:
            run = AgentRun.acquire_queued(thread=thread)
        except ValidationError as exc:
            code = getattr(exc, "code", None) or "validation_error"
            msg = "; ".join(exc.messages)
            if code in {"thread_concurrency_limit", "user_concurrency_limit"}:
                raise AgentConcurrencyError(msg, error_code=code) from exc
            raise AgentValidationError(msg) from exc

        run.celery_task_id = task_id
        run.save(update_fields=["celery_task_id", "updated_at"])

        user_message = AgentMessage.objects.create(
            thread=thread,
            run=run,
            role=AgentMessage.Role.USER,
            content=cleaned_content,
        )

    # Publish queued status outside the DB transaction so SSE clients replaying from
    # 0-0 immediately see progress, without letting transient stream issues block Celery.
    try:
        publish_run_event(
            run.pk,
            {"type": "status", "stage": "queued"},
            client=stream_client,
        )
    except (KombuError, OSError, RuntimeError):
        logger.warning(
            "Could not emit initial queued SSE event for run %s.",
            run.pk,
            exc_info=True,
        )

    if dispatch_async:
        from agents.tasks import execute_chat_run_task

        dispatcher = (
            task_dispatcher
            if task_dispatcher is not None
            else execute_chat_run_task.apply_async
        )
        try:
            dispatcher(
                kwargs={"run_id": str(run.pk)},
                task_id=task_id,
                queue=cfg.celery_queue,
            )
        except (KombuError, OSError, RuntimeError) as exc:
            run.mark_failed(
                error_code="queue_dispatch_failed",
                error_message="Não foi possível iniciar sua solicitação no momento. Tente novamente em instantes.",
            )
            logger.exception(
                "Failed to dispatch agent run %s to queue '%s'.",
                run.pk,
                cfg.celery_queue,
            )
            raise AgentQueueError(
                "Não foi possível iniciar o assistente no momento. Tente novamente."
            ) from exc

    return ChatSubmissionResult(
        thread=thread,
        run=run,
        user_message=user_message,
        task_id=task_id,
    )


def request_run_cancellation(
    *,
    ctx: ExecutionContext,
    run_id: UUID | str,
    stream_client: Any | None = None,
) -> AgentRun:
    """Signal cooperative cancellation in PostgreSQL and Redis for an active run."""

    ctx.validate_active()
    parsed_id = _parse_uuid_or_not_found(run_id)

    with transaction.atomic():
        locked_run = (
            AgentRun.objects.select_for_update()
            .for_actor(company_id=ctx.company_id, user_id=ctx.user_id)
            .filter(pk=parsed_id)
            .first()
        )
        if locked_run is None:
            raise AgentNotFoundError()

        if locked_run.is_terminal:
            return locked_run

        was_queued = locked_run.status == AgentRun.Status.QUEUED
        locked_run.request_cancel()
        if was_queued:
            locked_run.mark_cancelled()

    try:
        publish_cancel_signal(locked_run.pk, client=stream_client)
        if was_queued:
            publish_run_event(
                locked_run.pk,
                {"type": "status", "stage": "cancelled"},
                client=stream_client,
            )
    except (KombuError, OSError, RuntimeError):
        logger.warning(
            "Failed to publish Redis cancel signal for run %s; DB flag remains set.",
            locked_run.pk,
            exc_info=True,
        )

    return locked_run


def is_run_cancellation_requested(
    run_id: UUID | str,
    *,
    stream_client: Any | None = None,
    check_db: bool = True,
) -> bool:
    """Check whether cooperative cancellation was requested in Redis or PostgreSQL."""

    try:
        if is_cancel_signaled(run_id, client=stream_client):
            return True
    except (KombuError, OSError, RuntimeError):
        # Fall back cleanly to PostgreSQL if Redis check is transiently unreachable.
        check_db = True

    if check_db:
        return AgentRun.objects.filter(pk=run_id).filter(
            cancel_requested=True
        ).exists() or AgentRun.objects.filter(
            pk=run_id,
            status=AgentRun.Status.CANCELLED,
        ).exists()
    return False
