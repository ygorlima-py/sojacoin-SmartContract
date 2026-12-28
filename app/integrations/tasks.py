"""Celery tasks for asynchronous document OCR processing and temp file hygiene."""

from __future__ import annotations

import logging
from typing import Any

from celery import shared_task
from django.core.exceptions import ImproperlyConfigured
from django.core.files.storage import default_storage
from django.utils.translation import gettext as _
from httpx import RequestError
from openrouter.errors import OpenRouterError
from pydantic import ValidationError as OCRValidationError

from integrations.ocr_queue import (
    cleanup_stale_ocr_temp_files,
    is_safe_ocr_temp_storage_key,
    run_ocr_extraction,
)

logger = logging.getLogger(__name__)


@shared_task(name="integrations.tasks.extract_document_ocr_task")
def extract_document_ocr_task(
    *,
    storage_key: str,
    document_type: str,
    media_kind: str,
) -> dict[str, Any]:
    """Read a Claim-Check file from storage, run OpenRouter OCR, and clean up.

    Returns a JSON-serializable envelope (``{"ok": True, "data": ...}`` or
    ``{"ok": False, "status_code": ..., "error": ...}``) so upstream/schema
    failures map cleanly to HTTP status codes in :class:`~integrations.views.OCRTaskStatusView`
    without relying on exception pickling.
    """

    if not is_safe_ocr_temp_storage_key(storage_key):
        logger.warning("Rejected unsafe OCR temp storage key: %s", storage_key)
        return {
            "ok": False,
            "status_code": 400,
            "error": _("Referência de arquivo inválida para leitura OCR."),
        }

    try:
        try:
            with default_storage.open(storage_key, "rb") as stored_file:
                raw_bytes = stored_file.read()
        except FileNotFoundError:
            logger.warning("Temporary OCR file missing before task execution: %s", storage_key)
            return {
                "ok": False,
                "status_code": 400,
                "error": _("O arquivo temporário para leitura OCR expirou ou não foi encontrado."),
            }

        data = run_ocr_extraction(
            raw_bytes,
            document_type=document_type,
            media_kind=media_kind,
        )
        return {"ok": True, "data": data}
    except ImproperlyConfigured:
        logger.error("OCR worker is missing OPENROUTER_API_KEY or OPENROUTER_OCR_MODEL.")
        return {
            "ok": False,
            "status_code": 503,
            "error": _("O serviço de leitura por IA está indisponível."),
        }
    except ValueError as error:
        logger.warning("OCR worker rejected invalid file payload (%s): %s", type(error).__name__, error)
        return {
            "ok": False,
            "status_code": 400,
            "error": _("Arquivo inválido ou corrompido para leitura OCR."),
        }
    except (
        OpenRouterError,
        RequestError,
        OSError,
        RuntimeError,
        OCRValidationError,
    ) as error:
        logger.warning("OCR worker extraction failed (%s): %s", type(error).__name__, error)
        return {
            "ok": False,
            "status_code": 502,
            "error": _("Não foi possível extrair os dados da nota fiscal."),
        }
    finally:
        try:
            default_storage.delete(storage_key)
        except OSError:
            logger.warning("Failed to delete temporary OCR file '%s'.", storage_key)


@shared_task(
    name="integrations.tasks.cleanup_stale_ocr_temp_files_task",
    ignore_result=True,
)
def cleanup_stale_ocr_temp_files_task() -> int:
    """Periodic safety sweep deleting orphaned files under the temporary OCR prefix."""

    deleted = cleanup_stale_ocr_temp_files()
    if deleted:
        logger.info("Removed %d stale temporary OCR file(s).", deleted)
    return deleted
