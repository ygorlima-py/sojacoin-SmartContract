"""Cancel local receipts that have not started a blockchain operation."""

from __future__ import annotations

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext as _

from companies.rules.role_access import require_receiving_access

from ..models import Receipt, ReceiptBlockchainOperation


def cancel_receipt_before_blockchain(
    *, user: AbstractBaseUser, company_id: int, receipt_id: int
) -> Receipt:
    """Mark a saved receipt as canceled while preserving its local history."""

    with transaction.atomic():
        receipt = (
            Receipt.objects.select_for_update()
            .filter(pk=receipt_id, company_id=company_id)
            .first()
        )
        if receipt is None:
            raise ValidationError(_("O recebimento não foi encontrado nesta empresa."))

        require_receiving_access(user, company_id, receipt.unit_id)

        if receipt.status != Receipt.Status.READY_FOR_BLOCKCHAIN:
            raise ValidationError(_("Somente um recebimento ainda não iniciado pode ser cancelado."))
        if ReceiptBlockchainOperation.objects.filter(receipt=receipt).exists():
            raise ValidationError(_("Este recebimento já possui uma operação blockchain."))

        receipt.status = Receipt.Status.CANCELLED
        receipt.save(update_fields=("status", "updated_at"))

    return receipt
