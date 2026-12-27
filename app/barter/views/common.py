"""Shared HTTP, HTMX, form error, and private document streaming helpers for barter views."""

from __future__ import annotations

from decimal import Decimal
import logging
import re
from pathlib import Path
from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.http import FileResponse, Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse

from companies.rules.company_access import ActiveCompanyRequiredMixin
from companies.rules.permissions import has_module_permission, require_module_permission

logger = logging.getLogger(__name__)


class BarterPermissionMixin(ActiveCompanyRequiredMixin):
    """Base mixin for barter views supporting read scoping and optional write gate."""

    barter_permission_flag: str = ""
    require_write_permission: bool = False

    def check_company_permissions(self, request: HttpRequest) -> None:
        if self.require_write_permission and self.barter_permission_flag:
            require_module_permission(
                request.user,
                self.company.pk,
                self.barter_permission_flag,
            )

    def has_barter_permission(self, flag_name: str | None = None) -> bool:
        target = flag_name or self.barter_permission_flag
        return bool(target and has_module_permission(self.membership, target))

ORDER_DOC_CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}

DELIVERY_DOC_CONTENT_TYPES = {
    **ORDER_DOC_CONTENT_TYPES,
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".csv": "text/csv",
    ".xml": "application/xml",
}

INLINE_DOC_EXTS = frozenset(ORDER_DOC_CONTENT_TYPES.keys())


def is_htmx_request(request: HttpRequest) -> bool:
    """Return whether the incoming request expects an HTMX partial swap."""

    return request.headers.get("HX-Request", "").lower() == "true"


def htmx_contract_redirect(
    request: HttpRequest, *, company_id: int, contract_id: int
) -> HttpResponse:
    """Redirect HTMX clients via HX-Redirect (204) or perform a standard redirect."""

    detail_url = reverse(
        "barter:contract_detail",
        kwargs={"company_id": company_id, "contract_id": contract_id},
    )
    if is_htmx_request(request):
        resp = HttpResponse(status=204)
        resp["HX-Redirect"] = detail_url
        return resp
    return redirect(detail_url)


def stream_private_document(
    file_field: Any,
    *,
    download_stem: str,
    content_types: dict[str, str],
    missing_message: str,
    unavailable_message: str,
) -> FileResponse:
    """Open a private FileField and stream it safely with private cache headers."""

    if not file_field:
        raise Http404(missing_message)

    try:
        doc_file = file_field.open("rb")
    except OSError as error:
        logger.exception("A private barter document is missing from storage.")
        raise Http404(unavailable_message) from error

    ext = Path(file_field.name).suffix.lower()
    content_type = content_types.get(ext, "application/octet-stream")
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "-", download_stem).strip("-") or "documento"
    response = FileResponse(
        doc_file,
        content_type=content_type,
        as_attachment=ext not in INLINE_DOC_EXTS,
        filename=f"{safe_stem}{ext}",
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Frame-Options"] = "SAMEORIGIN"
    response["Content-Security-Policy"] = "frame-ancestors 'self'"
    response["Referrer-Policy"] = "no-referrer"
    return response


def pct(part: int | Decimal, total: int | Decimal) -> int:
    """Return bounded 0..100 integer percentage for progress bars."""

    if not total or total <= 0:
        return 0
    return min(100, max(0, round((part * 100) / total)))


def attach_validation_errors(form: Any, exc: ValidationError) -> None:
    """Map Django ValidationError messages onto form fields or non-field errors."""

    if hasattr(exc, "message_dict"):
        for field, msgs in exc.message_dict.items():
            target = None if field == "__all__" or field not in form.fields else field
            for msg in msgs:
                form.add_error(target, msg)
    else:
        for msg in exc.messages:
            form.add_error(None, msg)
