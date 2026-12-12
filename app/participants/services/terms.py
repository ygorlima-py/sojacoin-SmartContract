"""Publish and query the company's versioned participant terms PDFs."""

from __future__ import annotations

from pathlib import Path

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction as db_transaction
from django.db.models import Max

from companies.models import Company
from companies.rules.role_access import require_administrator_access

from ..documents import participant_terms_pdf_hash, read_valid_participant_terms_pdf
from ..models import ParticipantTermsDocument


def get_current_participant_terms_document(
    company_id: int,
    *,
    lock: bool = False,
) -> ParticipantTermsDocument | None:
    """Return the published PDF version selected for new participants."""

    documents = ParticipantTermsDocument.objects.filter(
        company_id=company_id,
        is_current=True,
    )
    if lock:
        documents = documents.select_for_update()
    return documents.first()


def list_participant_terms_documents(
    company_id: int,
) -> list[ParticipantTermsDocument]:
    """Return every immutable terms version belonging to one company."""

    return list(
        ParticipantTermsDocument.objects.filter(company_id=company_id)
        .select_related("uploaded_by")
        .order_by("-version", "-pk")
    )


def publish_participant_terms_pdf(
    *,
    user: AbstractBaseUser,
    company_id: int,
    uploaded_file: UploadedFile,
    company_approval_confirmed: bool,
) -> ParticipantTermsDocument:
    """Publish an approved PDF as a new immutable version for the company."""

    membership = require_administrator_access(user, company_id)
    if not company_approval_confirmed:
        raise ValidationError(
            "Confirme que a empresa aprovou este PDF antes de publicá-lo."
        )
    pdf_bytes = read_valid_participant_terms_pdf(uploaded_file)
    terms_hash = participant_terms_pdf_hash(pdf_bytes)
    original_filename = Path(
        (uploaded_file.name or "termos.pdf").replace("\\", "/")
    ).name[:255]
    uploaded_file.seek(0)
    document: ParticipantTermsDocument | None = None

    try:
        with db_transaction.atomic():
            company = Company.objects.select_for_update().get(
                pk=membership.company_id,
                active=True,
            )
            current = ParticipantTermsDocument.objects.select_for_update().filter(
                company=company,
                is_current=True,
            ).first()
            if current and current.terms_hash == terms_hash:
                raise ValidationError(
                    f"Este mesmo PDF já está publicado como versão {current.version}."
                )

            last_version = ParticipantTermsDocument.objects.filter(
                company=company
            ).aggregate(version=Max("version"))["version"] or 0
            if current:
                current.is_current = False
                current.save(update_fields=("is_current", "updated_at"))

            document = ParticipantTermsDocument(
                company=company,
                version=last_version + 1,
                original_filename=original_filename,
                pdf_file=uploaded_file,
                terms_hash=terms_hash,
                uploaded_by=user,
                company_approval_confirmed=company_approval_confirmed,
                is_current=True,
            )
            document.save()
    except Exception:
        # File storage does not participate in the database transaction. Remove
        # an orphaned upload if the new version could not be committed.
        if document and document.pdf_file.name and document.pdf_file._committed:
            document.pdf_file.storage.delete(document.pdf_file.name)
        raise

    assert document is not None
    return document
