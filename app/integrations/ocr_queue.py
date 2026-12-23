"""Reusable Claim-Check OCR queue orchestration for PDF and image documents.

Any Django app in the project (barter, receipts, redemptions, etc.) can enqueue
document OCR through :func:`enqueue_ocr_extraction` without coupling itself to
Redis/Celery internals or storing binary payloads inside broker messages.
"""

from __future__ import annotations

from base64 import b64encode
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
import logging
import re
from typing import Any
from uuid import uuid4

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from kombu.exceptions import KombuError

from integrations.ocr import (
    OCRDocumentType,
    extract_document_fields,
    extract_document_fields_from_image,
    get_ocr_result_model,
    validate_image_bytes,
    validate_pdf_bytes,
)

logger = logging.getLogger(__name__)

_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,8}$")


class OCRMediaKind(StrEnum):
    """Supported binary media channels dispatched to the dedicated OCR worker."""

    PDF = "pdf"
    IMAGE = "image"


class OCRQueueError(RuntimeError):
    """Raised when the OCR queue broker or temporary storage cannot accept a job."""


@dataclass(frozen=True, slots=True)
class OCRExtractionJob:
    """Reference to an asynchronous OCR extraction job returned to API callers."""

    task_id: str
    status_url: str


def build_ocr_task_owner_cache_key(task_id: str) -> str:
    """Return the Redis cache key storing ownership metadata for an OCR task."""

    return f"ocr:task:owner:{task_id}"


def _temp_storage_prefix() -> str:
    """Return the normalized storage prefix for temporary OCR Claim-Check files."""

    raw = str(getattr(settings, "OCR_TEMP_STORAGE_PREFIX", "tmp_ocr") or "tmp_ocr")
    return raw.strip("/") or "tmp_ocr"


def _build_temp_storage_key(extension: str) -> str:
    """Generate a traversal-safe temporary storage key for an uploaded OCR file."""

    clean_ext = extension.strip().lower()
    if not clean_ext.startswith("."):
        clean_ext = f".{clean_ext}" if clean_ext else ""
    if not _SAFE_EXT_RE.match(clean_ext):
        clean_ext = ".bin"
    return f"{_temp_storage_prefix()}/{uuid4().hex}{clean_ext}"


def is_safe_ocr_temp_storage_key(storage_key: str) -> bool:
    """Verify a storage key stays strictly inside the configured temporary OCR prefix."""

    if not storage_key or "\\" in storage_key:
        return False
    prefix = _temp_storage_prefix()
    parts = storage_key.split("/")
    if len(parts) != 2 or parts[0] != prefix:
        return False
    filename = parts[1]
    if not filename or filename in {".", ".."} or ".." in filename:
        return False
    return True


def validate_ocr_bytes(raw_bytes: bytes, media_kind: OCRMediaKind | str) -> OCRMediaKind:
    """Validate raw document bytes before storing or dispatching an OCR task.

    Raises:
        ValueError: When ``raw_bytes`` are empty, malformed for the declared
            ``media_kind``, or ``media_kind`` is unsupported.
    """

    if not raw_bytes:
        raise ValueError(_("O arquivo enviado está vazio."))

    try:
        resolved_kind = OCRMediaKind(media_kind)
    except ValueError as exc:
        raise ValueError("Unsupported OCR media kind.") from exc

    if resolved_kind == OCRMediaKind.PDF:
        validate_pdf_bytes(raw_bytes)
    elif resolved_kind == OCRMediaKind.IMAGE:
        validate_image_bytes(raw_bytes)
    return resolved_kind


def assert_ocr_configured() -> None:
    """Fail fast when OpenRouter credentials or OCR model settings are missing."""

    api_key = getattr(settings, "OPENROUTER_API_KEY", "")
    model = getattr(settings, "OPENROUTER_OCR_MODEL", "")
    if not api_key or not model:
        raise ImproperlyConfigured(
            "Set OPENROUTER_API_KEY and OPENROUTER_OCR_MODEL to use document OCR."
        )


def run_ocr_extraction(
    raw_bytes: bytes,
    *,
    document_type: OCRDocumentType | str,
    media_kind: OCRMediaKind | str,
) -> dict[str, Any]:
    """Execute synchronous OCR extraction for validated bytes and return JSON dict.

    This shared runner powers both synchronous callers and the asynchronous
    Celery OCR worker so schema selection and base64 encoding stay in one place.
    """

    get_ocr_result_model(document_type)
    resolved_kind = validate_ocr_bytes(raw_bytes, media_kind)
    encoded = b64encode(raw_bytes).decode("ascii")
    if resolved_kind == OCRMediaKind.PDF:
        result = extract_document_fields(encoded, document_type)
    else:
        result = extract_document_fields_from_image(encoded, document_type)
    return result.model_dump(mode="json")


def get_ocr_task_owner(task_id: str) -> dict[str, Any] | None:
    """Retrieve stored ownership metadata for ``task_id`` from the shared cache."""

    data = cache.get(build_ocr_task_owner_cache_key(task_id))
    return data if isinstance(data, dict) else None


def enqueue_ocr_extraction(
    raw_bytes: bytes,
    *,
    extension: str,
    document_type: OCRDocumentType | str,
    media_kind: OCRMediaKind | str,
    user_id: int | None,
    company_id: int | None = None,
) -> OCRExtractionJob:
    """Store document bytes in Django storage and enqueue an async OCR Celery job.

    Implements the Claim-Check pattern so large PDF/image uploads never pass
    through Redis broker memory. Ownership metadata is cached before dispatch
    so the polling endpoint can enforce user and company isolation.

    Args:
        raw_bytes: Binary file contents validated against size limits.
        extension: Original file extension (e.g. ``".pdf"``, ``".png"``).
        document_type: Target :class:`~integrations.ocr.OCRDocumentType` schema.
        media_kind: :class:`OCRMediaKind` selecting PDF or image extraction.
        user_id: Authenticated user ID allowed to poll task status.
        company_id: Optional active company ID bound to the polling check.

    Returns:
        :class:`OCRExtractionJob` containing ``task_id`` and ``status_url``.

    Raises:
        ImproperlyConfigured: If OpenRouter credentials/model are not set.
        ValueError: If ``raw_bytes``, ``document_type``, or ``media_kind`` is invalid.
        OCRQueueError: If saving to storage or publishing to Redis fails.
    """

    from integrations.tasks import extract_document_ocr_task

    assert_ocr_configured()
    resolved_doc_type = str(OCRDocumentType(document_type))
    resolved_kind = validate_ocr_bytes(raw_bytes, media_kind)

    temp_key = _build_temp_storage_key(extension)
    try:
        saved_key = default_storage.save(temp_key, ContentFile(raw_bytes))
    except OSError as exc:
        logger.exception("Failed to write temporary OCR payload to storage.")
        raise OCRQueueError("Não foi possível preparar o arquivo para leitura OCR.") from exc

    task_id = str(uuid4())
    owner_cache_key = build_ocr_task_owner_cache_key(task_id)
    ttl_seconds = int(getattr(settings, "OCR_TASK_OWNER_TTL_SECONDS", 3600))
    owner_payload = {
        "user_id": user_id,
        "company_id": company_id,
        "document_type": resolved_doc_type,
    }

    try:
        cache.set(owner_cache_key, owner_payload, timeout=ttl_seconds)
        queue_name = str(getattr(settings, "OCR_CELERY_QUEUE", "ocr") or "ocr")
        extract_document_ocr_task.apply_async(
            kwargs={
                "storage_key": saved_key,
                "document_type": resolved_doc_type,
                "media_kind": str(resolved_kind),
            },
            task_id=task_id,
            queue=queue_name,
        )
    except (KombuError, OSError, RuntimeError) as exc:
        cache.delete(owner_cache_key)
        try:
            default_storage.delete(saved_key)
        except OSError:
            logger.warning("Could not delete orphaned temp OCR key '%s'.", saved_key)
        logger.exception("Failed to dispatch OCR extraction task to Redis queue.")
        raise OCRQueueError("Não foi possível enviar o arquivo para a fila de leitura.") from exc

    status_url = reverse("integrations:ocr_task_status", kwargs={"task_id": task_id})
    return OCRExtractionJob(task_id=task_id, status_url=status_url)


def cleanup_stale_ocr_temp_files(*, max_age_hours: int | None = None) -> int:
    """Delete leftover temporary OCR files older than ``max_age_hours``.

    Safety net for ``celery-beat`` in case an OCR worker terminates abruptly
    before running its ``finally`` cleanup block.
    """

    prefix = _temp_storage_prefix()
    hours = (
        max_age_hours
        if max_age_hours is not None
        else int(getattr(settings, "OCR_TEMP_MAX_AGE_HOURS", 24))
    )
    cutoff = timezone.now() - timedelta(hours=max(1, hours))

    try:
        _dirs, filenames = default_storage.listdir(prefix)
    except (FileNotFoundError, NotImplementedError, OSError):
        return 0

    deleted = 0
    for name in filenames:
        full_key = f"{prefix}/{name}"
        if not is_safe_ocr_temp_storage_key(full_key):
            continue
        try:
            modified_at = default_storage.get_modified_time(full_key)
            if timezone.is_naive(modified_at):
                modified_at = timezone.make_aware(
                    modified_at, timezone.get_current_timezone()
                )
            if modified_at <= cutoff:
                default_storage.delete(full_key)
                deleted += 1
        except (FileNotFoundError, OSError):
            continue
    return deleted
