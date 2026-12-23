"""Shared views for polling asynchronous OCR extraction jobs."""

from __future__ import annotations

from uuid import UUID

from celery.result import AsyncResult
from django.http import HttpRequest, JsonResponse
from django.utils.translation import gettext as _
from django.views.generic import View

from accounts.rules.account_access import ActiveAccountRequiredMixin
from companies.models import CompanyMembership
from config.celery import app as celery_app
from integrations.ocr_queue import get_ocr_task_owner

_IN_PROGRESS_STATES = frozenset({"PENDING", "RECEIVED", "STARTED", "RETRY"})


class OCRTaskStatusView(ActiveAccountRequiredMixin, View):
    """Polling endpoint returning normalized status/result JSON for any OCR job.

    Reused across every app that dispatches async OCR via
    :func:`~integrations.ocr_queue.enqueue_ocr_extraction`. Access is restricted
    to the user who triggered the job (and their active company membership when
    a ``company_id`` was bound at enqueue time).
    """

    http_method_names = ["get"]

    def get(self, request: HttpRequest, task_id: str) -> JsonResponse:
        """Return ``pending``, ``completed`` (with extracted fields), or ``failed``."""

        try:
            normalized_id = str(UUID(task_id))
        except ValueError:
            return JsonResponse(
                {"status": "failed", "error": _("Tarefa de leitura OCR não encontrada.")},
                status=404,
            )

        owner = get_ocr_task_owner(normalized_id)
        if not owner or owner.get("user_id") != request.user.pk:
            return JsonResponse(
                {"status": "failed", "error": _("Tarefa de leitura OCR não encontrada.")},
                status=404,
            )

        company_id = owner.get("company_id")
        if company_id is not None:
            has_access = CompanyMembership.objects.filter(
                user=request.user,
                company_id=company_id,
                active=True,
                company__active=True,
            ).exists()
            if not has_access:
                return JsonResponse(
                    {"status": "failed", "error": _("Tarefa de leitura OCR não encontrada.")},
                    status=404,
                )

        async_result = AsyncResult(normalized_id, app=celery_app)
        state = async_result.state

        if state in _IN_PROGRESS_STATES:
            return JsonResponse({"status": "pending", "task_id": normalized_id})

        if state == "SUCCESS":
            payload = async_result.result
            if isinstance(payload, dict) and payload.get("ok") is True:
                return JsonResponse(
                    {
                        "status": "completed",
                        "task_id": normalized_id,
                        "data": payload.get("data") or {},
                    }
                )
            if isinstance(payload, dict) and payload.get("ok") is False:
                raw_status = int(payload.get("status_code") or 502)
                status_code = raw_status if 400 <= raw_status < 600 else 502
                error_msg = str(
                    payload.get("error")
                    or _("Não foi possível extrair os dados do documento.")
                )
                return JsonResponse(
                    {"status": "failed", "task_id": normalized_id, "error": error_msg},
                    status=status_code,
                )
            return JsonResponse(
                {
                    "status": "failed",
                    "task_id": normalized_id,
                    "error": _("Resposta inválida da leitura OCR."),
                },
                status=502,
            )

        return JsonResponse(
            {
                "status": "failed",
                "task_id": normalized_id,
                "error": _("Não foi possível concluir a leitura do documento."),
            },
            status=502,
        )
