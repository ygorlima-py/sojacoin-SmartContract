"""Create, update and safely remove local receipt drafts."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from web3 import Web3

from companies.rules.permissions import (
    can_membership_see_participant,
    can_membership_see_record,
)
from companies.rules.role_access import require_receiving_access
from participants.models import Participant

from .document_storage import (
    ReceiptDocumentPayload,
    prepare_receipt_document,
    remove_uncommitted_receipt_files,
    store_receipt_document,
)
from .documents import ZERO_BYTES32, crop_year_to_bytes32
from ..models import (
    Receipt,
    ReceiptBlockchainOperation,
    ReceiptDocument,
    TaxInvoice,
    WeighingTicket,
)
from .receipt_creation import percentage_to_basis_points


INVOICE_ACCESS_KEY_RE = re.compile(r"[0-9]{44}\Z", re.ASCII)


@dataclass(frozen=True)
class DraftWeighingData:
    """Represent one complete weighing group supplied for a draft."""

    gross_weight_kg: int
    tare_weight_kg: int
    moisture_percent: Decimal
    moisture_deduction_kg: int
    impurities_percent: Decimal
    impurities_deduction_kg: int
    damaged_grain_percent: Decimal
    damaged_grain_deduction_kg: int
    other_deductions_kg: int
    weighed_at: datetime
    weighing_ticket_pdf: UploadedFile
    classification_report_pdf: UploadedFile | None = None


@dataclass(frozen=True)
class DraftInvoiceData:
    """Represent the NF-e key and its exact private PDF as one input group."""

    access_key: str
    pdf: UploadedFile


@dataclass(frozen=True)
class ReceiptDraftData:
    """Collect identity and optional, internally complete document groups."""

    participant_id: int
    unit_id: int
    crop_year: str
    weighing: DraftWeighingData | None = None
    invoice: DraftInvoiceData | None = None


def invoice_duplicate_warnings(
    *,
    company_id: int,
    access_key_hash: str,
    invoice_pdf_hash: str,
    exclude_receipt_id: int | None = None,
) -> list[str]:
    """Return non-blocking warnings when an invoice key or PDF already appears."""

    invoices = TaxInvoice.objects.filter(
        receipt__company_id=company_id,
        access_key_hash=access_key_hash,
    )
    documents = ReceiptDocument.objects.filter(
        receipt__company_id=company_id,
        kind=ReceiptDocument.Kind.TAX_INVOICE,
        file_hash=invoice_pdf_hash,
    )
    if exclude_receipt_id is not None:
        invoices = invoices.exclude(receipt_id=exclude_receipt_id)
        documents = documents.exclude(receipt_id=exclude_receipt_id)

    warnings: list[str] = []
    if invoices.exists():
        warnings.append(
            _("Esta chave de NF-e já aparece em outro recebimento da empresa. "
              "Uma mesma nota pode cobrir mais de uma entrega; confira os dados.")
        )
    if documents.exists():
        warnings.append(
            _("Este PDF de nota fiscal já aparece em outro recebimento da empresa. "
              "Confira se o arquivo foi associado à carga correta.")
        )
    return warnings


def _validate_invoice_data(invoice: DraftInvoiceData) -> tuple[str, str, ReceiptDocumentPayload]:
    """Validate and hash a complete NF-e input group before it is persisted."""

    access_key = invoice.access_key.strip()
    if not INVOICE_ACCESS_KEY_RE.fullmatch(access_key):
        raise ValidationError({"invoice_access_key": "A chave da NF-e deve conter 44 dígitos."})
    payload = prepare_receipt_document(
        kind=ReceiptDocument.Kind.TAX_INVOICE,
        upload=invoice.pdf,
        required=True,
    )
    if payload is None:
        raise ValidationError({"invoice_pdf": "Envie o PDF da nota fiscal."})
    return access_key, Web3.to_hex(Web3.keccak(text=access_key)).lower(), payload


def _validate_weighing_data(
    weighing: DraftWeighingData,
) -> tuple[dict[str, int], int, ReceiptDocumentPayload, ReceiptDocumentPayload | None]:
    """Validate contract-compatible weights and prepare weighing documents."""

    integer_values = (
        weighing.gross_weight_kg,
        weighing.tare_weight_kg,
        weighing.moisture_deduction_kg,
        weighing.impurities_deduction_kg,
        weighing.damaged_grain_deduction_kg,
        weighing.other_deductions_kg,
    )
    if any(value < 0 for value in integer_values):
        raise ValidationError("Pesos e descontos não podem ser negativos.")
    deductions = sum(integer_values[2:])
    if weighing.gross_weight_kg <= weighing.tare_weight_kg:
        raise ValidationError({"gross_weight_kg": "O peso bruto precisa ser maior que a tara."})
    if weighing.gross_weight_kg - weighing.tare_weight_kg <= deductions:
        raise ValidationError("A tara e os descontos precisam deixar peso líquido maior que zero.")
    if timezone.is_naive(weighing.weighed_at) or weighing.weighed_at > timezone.now():
        raise ValidationError({"weighed_at": "Informe uma data de pesagem válida e não futura."})

    percentages = {
        "moisture_bps": percentage_to_basis_points(weighing.moisture_percent),
        "impurities_bps": percentage_to_basis_points(weighing.impurities_percent),
        "damaged_grain_bps": percentage_to_basis_points(weighing.damaged_grain_percent),
    }
    ticket_payload = prepare_receipt_document(
        kind=ReceiptDocument.Kind.WEIGHING_TICKET,
        upload=weighing.weighing_ticket_pdf,
        required=True,
    )
    if ticket_payload is None:
        raise ValidationError({"weighing_ticket_pdf": "Envie o PDF do romaneio."})
    report_payload = prepare_receipt_document(
        kind=ReceiptDocument.Kind.CLASSIFICATION_REPORT,
        upload=weighing.classification_report_pdf,
        required=False,
    )
    return percentages, weighing.gross_weight_kg - weighing.tare_weight_kg - deductions, ticket_payload, report_payload


def _replace_draft_document(
    *,
    receipt: Receipt,
    payload: ReceiptDocumentPayload,
    user: AbstractBaseUser,
    stored_file_names: list[str],
) -> ReceiptDocument:
    """Replace one document only while its parent remains an unsent draft."""

    previous = receipt.documents.filter(kind=payload.kind).first()
    if previous is not None:
        previous.delete()
    return store_receipt_document(
        receipt=receipt,
        payload=payload,
        user=user,
        stored_file_names=stored_file_names,
    )


def save_receipt_draft(
    *,
    user: AbstractBaseUser,
    company_id: int,
    data: ReceiptDraftData,
    receipt_id: int | None = None,
) -> Receipt:
    """Create or update an incomplete receipt without preparing a blockchain call.

    Identity fields are always required. Weighing and invoice details are optional
    groups: a supplied group must be complete, while an omitted group preserves
    its existing draft data. A private file created during a failed database
    transaction is removed on a best-effort basis.
    """

    crop_year = data.crop_year.strip()
    crop_year_to_bytes32(crop_year)

    weighing_values: dict[str, int] | None = None
    net_weight_kg: int | None = None
    ticket_payload: ReceiptDocumentPayload | None = None
    report_payload: ReceiptDocumentPayload | None = None
    if data.weighing is not None:
        weighing_values, net_weight_kg, ticket_payload, report_payload = _validate_weighing_data(
            data.weighing
        )

    invoice_values: tuple[str, str, ReceiptDocumentPayload] | None = None
    if data.invoice is not None:
        invoice_values = _validate_invoice_data(data.invoice)

    stored_file_names: list[str] = []
    try:
        with transaction.atomic():
            _membership, unit, _unit_access = require_receiving_access(
                user,
                company_id,
                data.unit_id,
            )
            if not unit.is_warehouse:
                raise ValidationError(
                    {"unit": "Selecione uma unidade configurada como armazém próprio."}
                )

            participant = (
                Participant.objects.filter(
                    pk=data.participant_id,
                    company_id=company_id,
                )
                .first()
            )
            if participant is None:
                raise ValidationError(
                    {"participant": "Selecione um participante pertencente a esta empresa."}
                )
            if not can_membership_see_participant(_membership, participant):
                raise PermissionDenied("Você não tem acesso ao participante informado.")

            if receipt_id is None:
                receipt = Receipt(
                    company_id=company_id,
                    participant=participant,
                    unit=unit,
                    crop_year=crop_year,
                    status=Receipt.Status.DRAFT,
                    created_by=user,
                )
            else:
                receipt = (
                    Receipt.objects.select_for_update()
                    .filter(pk=receipt_id, company_id=company_id)
                    .first()
                )
                if receipt is None or receipt.status != Receipt.Status.DRAFT:
                    raise ValidationError("O rascunho não existe ou já saiu dessa etapa.")
                require_receiving_access(user, company_id, receipt.unit_id)
                if not can_membership_see_record(_membership, receipt):
                    raise PermissionDenied("Você não tem permissão para alterar este rascunho.")
                if ReceiptBlockchainOperation.objects.filter(receipt=receipt).exists():
                    raise ValidationError("Um recebimento com operação blockchain não pode ser alterado.")
                receipt.participant = participant
                receipt.unit = unit
                receipt.crop_year = crop_year

            receipt.status = Receipt.Status.DRAFT
            receipt.save()

            if data.weighing is not None and ticket_payload is not None:
                ticket_document = _replace_draft_document(
                    receipt=receipt,
                    payload=ticket_payload,
                    user=user,
                    stored_file_names=stored_file_names,
                )
                if report_payload is not None:
                    report_document = _replace_draft_document(
                        receipt=receipt,
                        payload=report_payload,
                        user=user,
                        stored_file_names=stored_file_names,
                    )
                else:
                    report_document = receipt.documents.filter(
                        kind=ReceiptDocument.Kind.CLASSIFICATION_REPORT
                    ).first()

                weighing = data.weighing
                if weighing_values is None or net_weight_kg is None:
                    raise RuntimeError("Validated weighing data was not available for persistence.")
                try:
                    ticket = receipt.weighing_ticket
                except WeighingTicket.DoesNotExist:
                    ticket = WeighingTicket(receipt=receipt)
                ticket.gross_weight_kg = weighing.gross_weight_kg
                ticket.tare_weight_kg = weighing.tare_weight_kg
                ticket.net_weight_kg = net_weight_kg
                ticket.moisture_bps = weighing_values["moisture_bps"]
                ticket.impurities_bps = weighing_values["impurities_bps"]
                ticket.damaged_grain_bps = weighing_values["damaged_grain_bps"]
                ticket.moisture_deduction_kg = weighing.moisture_deduction_kg
                ticket.impurities_deduction_kg = weighing.impurities_deduction_kg
                ticket.damaged_grain_deduction_kg = weighing.damaged_grain_deduction_kg
                ticket.other_deductions_kg = weighing.other_deductions_kg
                ticket.weighing_ticket_hash = ticket_document.file_hash
                ticket.report_hash = report_document.file_hash if report_document else ZERO_BYTES32
                ticket.weighed_at = weighing.weighed_at
                ticket.save()

            if invoice_values is not None:
                access_key, access_key_hash, invoice_payload = invoice_values
                previous_invoice = TaxInvoice.objects.filter(receipt=receipt).first()
                if previous_invoice is not None:
                    previous_invoice.delete()
                invoice_document = _replace_draft_document(
                    receipt=receipt,
                    payload=invoice_payload,
                    user=user,
                    stored_file_names=stored_file_names,
                )
                TaxInvoice.objects.create(
                    receipt=receipt,
                    access_key=access_key,
                    access_key_hash=access_key_hash,
                    document=invoice_document,
                )

            return receipt
    except Exception:
        remove_uncommitted_receipt_files(stored_file_names)
        raise


def delete_receipt_draft(
    *,
    user: AbstractBaseUser,
    company_id: int,
    receipt_id: int,
) -> None:
    """Delete a draft and its private files only before any blockchain attempt."""

    with transaction.atomic():
        receipt = (
            Receipt.objects.select_for_update()
            .filter(pk=receipt_id, company_id=company_id)
            .first()
        )
        if receipt is None:
            raise ValidationError("O rascunho não foi encontrado nesta empresa.")
        require_receiving_access(user, company_id, receipt.unit_id)
        if receipt.status != Receipt.Status.DRAFT:
            raise ValidationError("Somente um rascunho pode ser excluído.")
        if ReceiptBlockchainOperation.objects.filter(receipt=receipt).exists():
            raise ValidationError("Este recebimento já tem histórico blockchain e não pode ser excluído.")
        TaxInvoice.objects.filter(receipt=receipt).delete()
        WeighingTicket.objects.filter(receipt=receipt).delete()
        for document in receipt.documents.all():
            document.delete()
        receipt.delete()
