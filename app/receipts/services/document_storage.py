"""Private storage helpers for receipt PDFs and their immutable metadata."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from uuid import uuid4

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import UploadedFile

from .documents import read_valid_receipt_pdf, receipt_pdf_hash
from ..models import Receipt, ReceiptDocument


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReceiptDocumentPayload:
    """Hold validated PDF bytes and metadata before private storage writes."""

    kind: str
    original_filename: str
    content: bytes
    content_hash: str


def prepare_receipt_document(
    *,
    kind: str,
    upload: UploadedFile | None,
    required: bool,
) -> ReceiptDocumentPayload | None:
    """Validate and hash an upload without writing it to storage."""

    if upload is None:
        if required:
            raise ValidationError("Envie todos os documentos obrigatórios em PDF.")
        return None
    content = read_valid_receipt_pdf(upload)
    filename = upload.name.replace("\\", "/").rsplit("/", maxsplit=1)[-1][:255]
    return ReceiptDocumentPayload(
        kind=kind,
        original_filename=filename,
        content=content,
        content_hash=receipt_pdf_hash(content),
    )


def store_receipt_document(
    *,
    receipt: Receipt,
    payload: ReceiptDocumentPayload,
    user: AbstractBaseUser,
    stored_file_names: list[str],
    existing_document: ReceiptDocument | None = None,
) -> ReceiptDocument:
    """Store a validated PDF and create or replace its receipt document."""

    document = existing_document or ReceiptDocument(receipt=receipt, kind=payload.kind)
    requested_name = (
        f"receipts/company_{receipt.company_id}/receipt_{receipt.pk}/{uuid4().hex}.pdf"
    )
    stored_name = default_storage.save(requested_name, ContentFile(payload.content))
    stored_file_names.append(stored_name)
    document.original_filename = payload.original_filename
    document.file_hash = payload.content_hash
    document.size_bytes = len(payload.content)
    document.uploaded_by = user
    document.pdf_file = stored_name
    if existing_document is None:
        document.save()
    else:
        document.replace_pdf_before_blockchain()
    return document


def remove_uncommitted_receipt_files(file_names: list[str]) -> None:
    """Best-effort cleanup for storage writes rolled back by a database error."""

    for file_name in file_names:
        try:
            default_storage.delete(file_name)
        except OSError:
            logger.exception("Could not remove a receipt PDF after database rollback.")
