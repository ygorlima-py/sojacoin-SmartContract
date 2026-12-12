"""Validate and store private outbound PDFs for redemption completion."""

from __future__ import annotations

from pathlib import Path

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.utils.translation import gettext as _

from ..models import Redemption, RedemptionReturnDocument


def _attach_single_document(
    *,
    user: AbstractBaseUser,
    redemption: Redemption,
    kind: str,
    uploaded_file: UploadedFile,
) -> RedemptionReturnDocument:
    """Validate and save one immutable outbound PDF document."""

    document = RedemptionReturnDocument(
        redemption=redemption,
        kind=kind,
        original_filename=Path((uploaded_file.name or "").replace("\\", "/")).name.strip(),
        pdf_file=uploaded_file,
        uploaded_by=user,
    )
    document.save()
    return document


def attach_outbound_redemption_documents(
    *,
    user: AbstractBaseUser,
    redemption: Redemption,
    return_tax_invoice_pdf: UploadedFile | None = None,
    outbound_weighing_ticket_pdf: UploadedFile | None = None,
) -> tuple[RedemptionReturnDocument, RedemptionReturnDocument | None]:
    """Ensure the required return NF-e PDF exists and store optional weighing ticket."""

    existing_docs = {
        doc.kind: doc
        for doc in RedemptionReturnDocument.objects.select_for_update().filter(redemption=redemption)
    }

    invoice_doc = existing_docs.get(RedemptionReturnDocument.Kind.RETURN_TAX_INVOICE)
    if return_tax_invoice_pdf is not None:
        if invoice_doc is not None:
            raise ValidationError(
                _("A NF-e de retorno em PDF já foi anexada e não pode ser substituída.")
            )
        invoice_doc = _attach_single_document(
            user=user,
            redemption=redemption,
            kind=RedemptionReturnDocument.Kind.RETURN_TAX_INVOICE,
            uploaded_file=return_tax_invoice_pdf,
        )
    elif invoice_doc is None:
        raise ValidationError(
            _("Envie o PDF da NF-e de retorno para concluir a retirada.")
        )

    ticket_doc = existing_docs.get(RedemptionReturnDocument.Kind.OUTBOUND_WEIGHING_TICKET)
    if outbound_weighing_ticket_pdf is not None:
        if ticket_doc is not None:
            raise ValidationError(
                _("O romaneio de saída em PDF já foi anexado e não pode ser substituído.")
            )
        ticket_doc = _attach_single_document(
            user=user,
            redemption=redemption,
            kind=RedemptionReturnDocument.Kind.OUTBOUND_WEIGHING_TICKET,
            uploaded_file=outbound_weighing_ticket_pdf,
        )

    return invoice_doc, ticket_doc
