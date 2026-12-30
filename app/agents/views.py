"""HTTP, JSON API, and async SSE views for conversational AI agents."""

from __future__ import annotations

import json
from typing import Any

from asgiref.sync import sync_to_async
from django.contrib.auth import logout
from django.core.exceptions import PermissionDenied
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    JsonResponse,
    StreamingHttpResponse,
)
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View
from django.views.decorators.http import require_GET
from django.views.generic.base import ContextMixin

from accounts.rules.account_access import ActiveAccountRequiredMixin, is_active_account
from agents.exceptions import (
    AgentConcurrencyError,
    AgentContextError,
    AgentNotFoundError,
    AgentQueueError,
    AgentValidationError,
    sanitize_user_error_message,
)
from agents.models import AgentMessage, AgentRun, AgentThread
from agents.runtime.context import ExecutionContext, load_execution_context
from agents.runtime.stream import async_stream_sse_events
from agents.services.chat import (
    archive_thread,
    create_thread,
    decide_run_approval,
    get_run_for_actor,
    get_thread_for_actor,
    list_thread_messages,
    list_threads,
    request_run_cancellation,
    submit_user_message,
)
from companies.navigation import (
    get_selected_company_membership,
    remember_company_selection,
)
from companies.rules.company_access import (
    ActiveCompanyRequiredMixin,
    get_membership_for_user,
    require_active_company,
)


def _serialize_thread(thread: AgentThread, *, company_id: int) -> dict[str, Any]:
    return {
        "id": str(thread.pk),
        "title": thread.display_title,
        "agent_key": thread.agent_key,
        "is_archived": thread.is_archived,
        "last_message_at": (
            thread.last_message_at.isoformat() if thread.last_message_at else None
        ),
        "created_at": thread.created_at.isoformat(),
        "url": reverse(
            "agents:thread_page",
            kwargs={"company_id": company_id, "thread_id": str(thread.pk)},
        ),
    }


def _serialize_message(message: AgentMessage) -> dict[str, Any]:
    return {
        "id": str(message.pk),
        "run_id": str(message.run_id) if message.run_id else None,
        "role": message.role,
        "content": message.content,
        "metadata": dict(message.metadata or {}),
        "sequence": message.sequence,
        "created_at": message.created_at.isoformat(),
    }


def _serialize_run(
    run: AgentRun,
    *,
    company_id: int,
    stream_after_id: str | None = None,
) -> dict[str, Any]:
    stream_url = reverse(
        "agents:run_stream",
        kwargs={"company_id": company_id, "run_id": str(run.pk)},
    )
    if stream_after_id and stream_after_id != "0-0":
        stream_url = f"{stream_url}?last_event_id={stream_after_id}"
    return {
        "id": str(run.pk),
        "thread_id": str(run.thread_id),
        "status": run.status,
        "is_active": run.is_active,
        "cancel_requested": run.cancel_requested,
        "error_code": run.error_code,
        "error_message": (
            sanitize_user_error_message(run.error_message) if run.error_message else ""
        ),
        "pending_approval": (
            dict(run.pending_approval or {})
            if run.status == AgentRun.Status.WAITING_APPROVAL and run.pending_approval
            else None
        ),
        "stream_url": stream_url,
        "cancel_url": reverse(
            "agents:run_cancel",
            kwargs={"company_id": company_id, "run_id": str(run.pk)},
        ),
        "approve_url": reverse(
            "agents:run_approve",
            kwargs={"company_id": company_id, "run_id": str(run.pk)},
        ),
        "created_at": run.created_at.isoformat(),
    }


def _parse_strict_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in {"true", "1"}:
            return True
        if cleaned in {"false", "0"}:
            return False
    raise AgentValidationError("Informe 'approved' como verdadeiro (true) ou falso (false).")


def _parse_request_payload(request: HttpRequest) -> dict[str, Any]:
    content_type = (request.content_type or "").lower()
    if "application/json" in content_type:
        if not request.body:
            return {}
        try:
            parsed = json.loads(request.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AgentValidationError("Corpo JSON inválido na requisição.") from exc
        if not isinstance(parsed, dict):
            raise AgentValidationError("O corpo JSON deve ser um objeto.")
        return parsed
    return dict(request.POST.items())


def _resolve_api_context(request: HttpRequest, company_id: int) -> ExecutionContext:
    """Validate session auth, active profile, active membership, and active company."""

    if not request.user.is_authenticated:
        raise _APIErrorResponse(
            JsonResponse({"error": "Autenticação necessária."}, status=401)
        )
    if not is_active_account(request.user):
        raise _APIErrorResponse(
            JsonResponse({"error": "Conta de usuário inativa ou indisponível."}, status=403)
        )

    membership = get_membership_for_user(request.user, company_id)
    try:
        require_active_company(membership)
    except PermissionDenied as exc:
        raise _APIErrorResponse(
            JsonResponse({"error": "Este workspace está inativo."}, status=403)
        ) from exc

    try:
        ctx = load_execution_context(
            user_id=request.user.pk,
            company_id=membership.company_id,
        )
    except AgentContextError as exc:
        raise _APIErrorResponse(JsonResponse({"error": str(exc)}, status=403)) from exc

    remember_company_selection(request, membership)
    return ctx


class _APIErrorResponse(Exception):
    """Internal control-flow wrapper carrying a prebuilt error ``JsonResponse``."""

    def __init__(self, response: HttpResponse) -> None:
        self.response = response
        super().__init__("API error response")


class AgentAPIActorMixin:
    """Enforce JSON auth, active workspace checks, and consistent IDOR ``404`` handling."""

    def dispatch(
        self,
        request: HttpRequest,
        *args: Any,
        **kwargs: Any,
    ) -> HttpResponse:
        company_id = kwargs.get("company_id")
        if company_id is None:
            return JsonResponse({"error": "Workspace inválido."}, status=404)

        try:
            self.agent_ctx = _resolve_api_context(request, int(company_id))
            return super().dispatch(request, *args, **kwargs)  # type: ignore[misc]
        except _APIErrorResponse as exc:
            return exc.response
        except Http404:
            return JsonResponse({"error": "Registro não encontrado."}, status=404)
        except AgentNotFoundError as exc:
            return JsonResponse({"error": str(exc)}, status=404)
        except AgentConcurrencyError as exc:
            return JsonResponse(
                {"error": str(exc), "error_code": exc.error_code},
                status=409,
            )
        except AgentValidationError as exc:
            return JsonResponse(
                {"error": str(exc), "error_code": exc.error_code},
                status=400,
            )
        except AgentQueueError as exc:
            return JsonResponse(
                {"error": str(exc), "error_code": exc.error_code},
                status=503,
            )
        except AgentContextError as exc:
            return JsonResponse(
                {"error": str(exc), "error_code": exc.error_code},
                status=403,
            )


class AgentWorkspaceRedirectView(ActiveAccountRequiredMixin, View):
    """Redirect ``/agents/`` cleanly to the user's selected active workspace chat."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest) -> HttpResponse:
        membership = get_selected_company_membership(request)
        if membership is None:
            return redirect("companies:list")
        if not membership.company.active:
            return redirect("companies:list")
        return redirect("agents:chat", company_id=membership.company_id)


class AgentChatPageView(ActiveCompanyRequiredMixin, ContextMixin, View):
    """Render the multi-tenant conversational assistant page for one workspace."""

    http_method_names = ["get"]
    template_name = "agents/chat.html"

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        thread_id: str | None = None,
    ) -> HttpResponse:
        del company_id
        try:
            ctx = load_execution_context(
                user_id=request.user.pk,
                company_id=self.company.pk,
            )
        except AgentContextError as exc:
            raise PermissionDenied(str(exc)) from exc

        threads = list_threads(ctx=ctx)
        active_thread: AgentThread | None = None
        messages: list[AgentMessage] = []
        active_run: AgentRun | None = None

        if thread_id is not None:
            try:
                active_thread, messages = list_thread_messages(
                    ctx=ctx,
                    thread_id=thread_id,
                )
            except AgentNotFoundError as exc:
                raise Http404(str(exc)) from exc
            if active_thread.is_archived:
                # Why: Archived threads are kept in PostgreSQL for audit, but the UI
                # has no archived view; redirecting prevents F5/bookmarks from reopening them.
                return redirect("agents:chat", company_id=self.company.pk)
        # Why: Opening /agents/<company_id>/ starts on a clean new conversation without
        # creating an empty DB row; past threads stay accessible in the sidebar rail and
        # explicit /threads/<thread_id>/ URLs continue loading that conversation.

        if active_thread is not None:
            active_run = (
                AgentRun.objects.active()
                .filter(thread_id=active_thread.pk)
                .order_by("-created_at")
                .first()
            )

        context = self.get_context_data()
        context.update(
            {
                "threads": threads,
                "active_thread": active_thread,
                "chat_messages": messages,
                "active_run": active_run,
                "initial_state": {
                    "company_id": self.company.pk,
                    "thread": (
                        _serialize_thread(active_thread, company_id=self.company.pk)
                        if active_thread is not None
                        else None
                    ),
                    "active_run": (
                        _serialize_run(active_run, company_id=self.company.pk)
                        if active_run is not None
                        else None
                    ),
                    "messages": [_serialize_message(msg) for msg in messages],
                    "threads": [
                        _serialize_thread(t, company_id=self.company.pk)
                        for t in threads
                    ],
                    "submit_url": reverse(
                        "agents:chat_submit",
                        kwargs={"company_id": self.company.pk},
                    ),
                    "threads_url": reverse(
                        "agents:thread_list",
                        kwargs={"company_id": self.company.pk},
                    ),
                },
            }
        )
        return render(request, self.template_name, context)

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Provide company navigation context compatible with ``base.html``."""

        # Build base context cleanly from CompanyContextMixin without TemplateView.
        return super().get_context_data(**kwargs)


class AgentThreadListCreateView(AgentAPIActorMixin, View):
    """List owned threads or create a new thread inside the active workspace."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest, company_id: int) -> JsonResponse:
        include_archived = request.GET.get("archived") == "1"
        threads = list_threads(ctx=self.agent_ctx, include_archived=include_archived)
        return JsonResponse(
            {
                "threads": [
                    _serialize_thread(t, company_id=company_id) for t in threads
                ]
            }
        )

    def post(self, request: HttpRequest, company_id: int) -> JsonResponse:
        payload = _parse_request_payload(request)
        thread = create_thread(
            ctx=self.agent_ctx,
            title=str(payload.get("title") or ""),
        )
        return JsonResponse(
            {"thread": _serialize_thread(thread, company_id=company_id)},
            status=201,
        )


class AgentThreadDetailView(AgentAPIActorMixin, View):
    """Return one owned thread, its durable transcript, and any active run."""

    http_method_names = ["get"]

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        thread_id: str,
    ) -> JsonResponse:
        del request
        thread, messages = list_thread_messages(ctx=self.agent_ctx, thread_id=thread_id)
        active_run = (
            AgentRun.objects.active()
            .filter(thread_id=thread.pk)
            .order_by("-created_at")
            .first()
        )
        return JsonResponse(
            {
                "thread": _serialize_thread(thread, company_id=company_id),
                "active_run": (
                    _serialize_run(active_run, company_id=company_id)
                    if active_run is not None
                    else None
                ),
                "messages": [_serialize_message(m) for m in messages],
            }
        )


class AgentThreadArchiveView(AgentAPIActorMixin, View):
    """Soft-archive an owned thread when no execution is currently running."""

    http_method_names = ["post"]

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        thread_id: str,
    ) -> JsonResponse:
        del request
        thread = archive_thread(ctx=self.agent_ctx, thread_id=thread_id)
        return JsonResponse(
            {"thread": _serialize_thread(thread, company_id=company_id)}
        )


class AgentChatSubmitView(AgentAPIActorMixin, View):
    """Enqueue an async Celery ``-Q ai`` run and return ``202 Accepted``."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, company_id: int) -> JsonResponse:
        payload = _parse_request_payload(request)
        raw_thread_id = payload.get("thread_id")
        thread_id = str(raw_thread_id).strip() if raw_thread_id else None
        create_if_missing = thread_id is None

        submission = submit_user_message(
            ctx=self.agent_ctx,
            content=str(payload.get("content") or ""),
            thread_id=thread_id,
            create_if_missing=create_if_missing,
        )
        return JsonResponse(
            {
                "thread": _serialize_thread(submission.thread, company_id=company_id),
                "run": _serialize_run(submission.run, company_id=company_id),
                "message": _serialize_message(submission.user_message),
            },
            status=202,
        )


class AgentRunCancelView(AgentAPIActorMixin, View):
    """Request cooperative cancellation for an owned active run."""

    http_method_names = ["post"]

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        run_id: str,
    ) -> JsonResponse:
        del request
        run = request_run_cancellation(ctx=self.agent_ctx, run_id=run_id)
        return JsonResponse(
            {"run": _serialize_run(run, company_id=company_id)}
        )


class AgentRunApproveView(AgentAPIActorMixin, View):
    """Approve or reject a paused HITL run and resume streaming via ``-Q ai``."""

    http_method_names = ["post"]

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        run_id: str,
    ) -> JsonResponse:
        payload = _parse_request_payload(request)
        if "approved" not in payload:
            raise AgentValidationError("Campo obrigatório ausente: 'approved'.")
        approved = _parse_strict_bool(payload.get("approved"))
        raw_interrupt_id = payload.get("interrupt_id")
        interrupt_id = str(raw_interrupt_id).strip() if raw_interrupt_id else None

        decision = decide_run_approval(
            ctx=self.agent_ctx,
            run_id=run_id,
            approved=approved,
            interrupt_id=interrupt_id,
        )
        return JsonResponse(
            {
                "run": _serialize_run(
                    decision.run,
                    company_id=company_id,
                    stream_after_id=decision.resume_stream_cursor,
                ),
                "approved": decision.approved,
            },
            status=202,
        )


@sync_to_async(thread_sensitive=True)
def _authorize_sse_run(
    request: HttpRequest,
    company_id: int,
    run_id: str,
) -> tuple[AgentRun | None, HttpResponse | None]:
    """Validate actor auth, workspace membership, and run ownership inside sync ORM."""

    try:
        ctx = _resolve_api_context(request, company_id)
        run = get_run_for_actor(ctx=ctx, run_id=run_id)
        return run, None
    except _APIErrorResponse as exc:
        if exc.response.status_code == 403 and not is_active_account(request.user):
            logout(request)
        return None, exc.response
    except (Http404, AgentNotFoundError):
        return None, JsonResponse({"error": "Execução não encontrada."}, status=404)
    except AgentContextError as exc:
        return None, JsonResponse({"error": str(exc)}, status=403)


def _terminal_fallback_for_run(run: AgentRun) -> dict[str, Any] | None:
    if run.status == AgentRun.Status.WAITING_APPROVAL:
        pending = dict(run.pending_approval or {})
        return {
            "type": "approval_required",
            "run_id": str(run.pk),
            "interrupt_id": str(pending.get("interrupt_id") or ""),
            "approval": pending,
        }
    if not run.is_terminal:
        return None
    if run.status == AgentRun.Status.CANCELLED:
        return {"type": "status", "stage": "cancelled"}
    if run.status == AgentRun.Status.FAILED:
        return {
            "type": "error",
            "error_code": run.error_code or "execution_error",
            "message": sanitize_user_error_message(
                run.error_message,
                default="Não foi possível concluir a solicitação.",
            ),
        }
    last_assistant = (
        AgentMessage.objects.filter(run=run, role=AgentMessage.Role.ASSISTANT)
        .order_by("-sequence")
        .first()
    )
    return {
        "type": "done",
        "content": last_assistant.content if last_assistant else "",
        "message_id": str(last_assistant.pk) if last_assistant else "",
    }


@require_GET
async def run_stream_view(
    request: HttpRequest,
    company_id: int,
    run_id: str,
) -> HttpResponse:
    """Async SSE endpoint streaming Redis Stream events with ``Last-Event-ID`` replay."""

    run, error_response = await _authorize_sse_run(request, company_id, run_id)
    if error_response is not None or run is None:
        return error_response or JsonResponse(
            {"error": "Execução não encontrada."},
            status=404,
        )

    last_event_id = (
        request.headers.get("Last-Event-ID")
        or request.GET.get("last_event_id")
        or None
    )

    @sync_to_async(thread_sensitive=True)
    def _check_terminal() -> bool | dict[str, Any]:
        latest = AgentRun.objects.filter(pk=run.pk).first()
        if latest is None:
            return {"type": "error", "error_code": "not_found", "message": "Execução indisponível."}
        fallback = _terminal_fallback_for_run(latest)
        return fallback if fallback is not None else False

    response = StreamingHttpResponse(
        async_stream_sse_events(
            run.pk,
            last_event_id=last_event_id,
            check_terminal=_check_terminal,
        ),
        content_type="text/event-stream; charset=utf-8",
    )
    response["Cache-Control"] = "no-cache, no-transform"
    response["X-Accel-Buffering"] = "no"
    return response
