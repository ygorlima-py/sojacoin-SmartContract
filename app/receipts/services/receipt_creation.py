"""Domain services for recording complete local load receipts."""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from web3 import Web3

from companies.rules.permissions import can_membership_see_participant
from companies.rules.role_access import require_receiving_access
from participants.models import Participant

from .documents import ZERO_BYTES32, crop_year_to_bytes32
from .document_storage import (
    prepare_receipt_document,
    remove_uncommitted_receipt_files,
    store_receipt_document,
)
from ..models import Receipt, ReceiptDocument, TaxInvoice, WeighingTicket


INVOICE_ACCESS_KEY_RE = re.compile(r"[0-9]{44}\Z", re.ASCII)


def percentage_to_basis_points(value: Decimal) -> int:
    """Convert a decimal percentage to the contract's hundredths-of-percent unit.

    For example, ``Decimal('15.50')`` becomes ``1550``. Decimal arithmetic is
    used throughout so no binary floating-point rounding reaches contract data.
    """

    try:
        normalized = Decimal(value)
    except (InvalidOperation, TypeError, ValueError) as error:
        raise ValidationError("Informe um percentual decimal válido.") from error
    if not normalized.is_finite() or normalized < 0 or normalized > 100:
        raise ValidationError("O percentual precisa ficar entre 0% e 100%.")
    scaled = normalized * 100
    if scaled != scaled.to_integral_value():
        raise ValidationError("Use no máximo duas casas decimais no percentual.")
    return int(scaled)


def validate_whole_kg_values(*values: int) -> None:
    """Reject booleans, fractions, and negatives for contract whole-kilogram fields."""

    if any(isinstance(value, bool) or not isinstance(value, int) for value in values):
        raise ValidationError("Pesos e descontos devem ser números inteiros em quilogramas.")
    if any(value < 0 for value in values):
        raise ValidationError("Pesos e descontos não podem ser negativos.")


def save_complete_receipt(
    *,
    user: AbstractBaseUser,
    company_id: int,
    participant_id: int,
    unit_id: int,
    crop_year: str,
    gross_weight_kg: int,
    tare_weight_kg: int,
    moisture_percent: Decimal,
    moisture_deduction_kg: int,
    impurities_percent: Decimal,
    impurities_deduction_kg: int,
    damaged_grain_percent: Decimal,
    damaged_grain_deduction_kg: int,
    other_deductions_kg: int,
    weighed_at: datetime,
    invoice_access_key: str,
    weighing_ticket_pdf: UploadedFile | None,
    invoice_pdf: UploadedFile | None,
    classification_report_pdf: UploadedFile | None = None,
    receipt_id: int | None = None,
) -> Receipt:
    """Create or update a complete receipt without sending a blockchain transaction.

    Updates lock the existing receipt and check access to its current unit and
    the selected unit. Once an operation exists, the receipt cannot be edited.
    On update, an omitted upload retains the saved PDF. Receipt data and hashes
    are committed together, and new files are cleaned up if the write fails.

    Args:
        user: Authenticated operator saving the receipt.
        company_id: Company taken from the authorized URL context.
        participant_id: Company participant whose registered wallet received the load.
        unit_id: Active, registered unit accessible to the operator.
        crop_year: Human-readable crop year, such as ``2026/2027``.
        gross_weight_kg: Integer gross truck weight in kilograms.
        tare_weight_kg: Integer truck tare in kilograms.
        moisture_percent: Classification percentage with up to two decimal places.
        moisture_deduction_kg: Applied moisture deduction in whole kilograms.
        impurities_percent: Classification percentage with up to two decimal places.
        impurities_deduction_kg: Applied impurities deduction in whole kilograms.
        damaged_grain_percent: Classification percentage with up to two decimal places.
        damaged_grain_deduction_kg: Applied damaged-grain deduction in whole kilograms.
        other_deductions_kg: Other applied deductions in whole kilograms.
        weighed_at: Time shown on the weighing ticket; it must not be in the future.
        invoice_access_key: Brazilian NF-e's 44-digit access key.
        weighing_ticket_pdf: Source weighing-ticket PDF, required on creation.
        invoice_pdf: Source invoice PDF, required on creation.
        classification_report_pdf: Optional classification report PDF.
        receipt_id: Existing receipt ID on update, or None on creation.

    Returns:
        The saved ``Receipt`` with its ``WeighingTicket``, ``TaxInvoice`` and documents.

    Raises:
        PermissionDenied: If the user lacks the receiving role or unit grant.
        ValidationError: If the receipt is no longer editable or the data is invalid.
    """

    _membership, unit, _unit_access = require_receiving_access(user, company_id, unit_id)
    if not unit.is_warehouse:
        raise ValidationError({"unit": "Selecione uma unidade configurada como armazém próprio."})

    participant = (
        Participant.objects.filter(
            pk=participant_id,
            company_id=company_id,
        )
        .first()
    )
    if participant is None:
        raise ValidationError(
            {"participant": "Selecione um agricultor pertencente a esta empresa."}
        )
    if not can_membership_see_participant(_membership, participant):
        raise PermissionDenied("Você não tem acesso ao agricultor informado.")

    crop_year_to_bytes32(crop_year)
    if not INVOICE_ACCESS_KEY_RE.fullmatch(invoice_access_key.strip()):
        raise ValidationError({"invoice_access_key": "A chave da NF-e deve conter 44 dígitos."})
    if weighed_at.tzinfo is None or timezone.is_naive(weighed_at):
        raise ValidationError({"weighed_at": "A data e hora da pesagem precisam incluir o fuso local."})
    if weighed_at > timezone.now():
        raise ValidationError({"weighed_at": "A pesagem não pode estar no futuro."})

    percentages = {
        "moisture_bps": percentage_to_basis_points(moisture_percent),
        "impurities_bps": percentage_to_basis_points(impurities_percent),
        "damaged_grain_bps": percentage_to_basis_points(damaged_grain_percent),
    }
    integer_values = (
        gross_weight_kg,
        tare_weight_kg,
        moisture_deduction_kg,
        impurities_deduction_kg,
        damaged_grain_deduction_kg,
        other_deductions_kg,
    )
    validate_whole_kg_values(*integer_values)
    deductions = sum(integer_values[2:])
    if gross_weight_kg <= tare_weight_kg:
        raise ValidationError({"gross_weight_kg": "O peso bruto precisa ser maior que a tara."})
    if gross_weight_kg - tare_weight_kg <= deductions:
        raise ValidationError("A tara e os descontos precisam deixar peso líquido maior que zero.")

    document_payloads = [
        prepare_receipt_document(
            kind=ReceiptDocument.Kind.WEIGHING_TICKET,
            upload=weighing_ticket_pdf,
            required=receipt_id is None,
        ),
        prepare_receipt_document(
            kind=ReceiptDocument.Kind.CLASSIFICATION_REPORT,
            upload=classification_report_pdf,
            required=False,
        ),
        prepare_receipt_document(
            kind=ReceiptDocument.Kind.TAX_INVOICE,
            upload=invoice_pdf,
            required=receipt_id is None,
        ),
    ]
    prepared_documents = [payload for payload in document_payloads if payload is not None]

    stored_file_names: list[str] = []
    try:
        with transaction.atomic():
            if receipt_id is None:
                receipt = Receipt(
                    company_id=company_id,
                    status=Receipt.Status.READY_FOR_BLOCKCHAIN,
                    created_by=user,
                )
                document_rows = {}
            else:
                receipt = (
                    Receipt.objects.select_for_update()
                    .filter(company_id=company_id, pk=receipt_id)
                    .first()
                )
                if receipt is None or not receipt.can_edit_before_blockchain():
                    raise ValidationError(_("Este recebimento não está mais disponível para edição."))
                require_receiving_access(user, company_id, receipt.unit_id)
                document_rows = {document.kind: document for document in receipt.documents.all()}

            receipt.participant = participant
            receipt.unit = unit
            receipt.crop_year = crop_year
            receipt.save()

            for payload in prepared_documents:
                document_rows[payload.kind] = store_receipt_document(
                    receipt=receipt,
                    payload=payload,
                    user=user,
                    stored_file_names=stored_file_names,
                    existing_document=document_rows.get(payload.kind),
                )

            ticket_document = document_rows.get(ReceiptDocument.Kind.WEIGHING_TICKET)
            invoice_document = document_rows.get(ReceiptDocument.Kind.TAX_INVOICE)
            report_document = document_rows.get(ReceiptDocument.Kind.CLASSIFICATION_REPORT)
            if ticket_document is None or invoice_document is None:
                raise ValidationError("Envie todos os documentos obrigatórios em PDF.")

            WeighingTicket.objects.update_or_create(
                receipt=receipt,
                defaults={
                    "gross_weight_kg": gross_weight_kg,
                    "tare_weight_kg": tare_weight_kg,
                    "net_weight_kg": gross_weight_kg - tare_weight_kg - deductions,
                    **percentages,
                    "moisture_deduction_kg": moisture_deduction_kg,
                    "impurities_deduction_kg": impurities_deduction_kg,
                    "damaged_grain_deduction_kg": damaged_grain_deduction_kg,
                    "other_deductions_kg": other_deductions_kg,
                    "weighing_ticket_hash": ticket_document.file_hash,
                    "report_hash": report_document.file_hash if report_document else ZERO_BYTES32,
                    "weighed_at": weighed_at,
                },
            )
            access_key = invoice_access_key.strip()
            TaxInvoice.objects.update_or_create(
                receipt=receipt,
                defaults={
                    "access_key": access_key,
                    "access_key_hash": Web3.to_hex(Web3.keccak(text=access_key)).lower(),
                    "document": invoice_document,
                },
            )
            return receipt
    except Exception:
        remove_uncommitted_receipt_files(stored_file_names)
        raise
