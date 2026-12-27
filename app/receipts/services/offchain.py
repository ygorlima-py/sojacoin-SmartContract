"""Off-chain confirmation service for warehouse load receipts."""

from __future__ import annotations

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext as _

from companies.rules.role_access import require_receiving_access

from ..models import Receipt


@transaction.atomic
def confirm_receipt_offchain(
    *,
    user: AbstractBaseUser,
    company_id: int,
    receipt_id: int,
) -> Receipt:
    """Confirm a saved warehouse receipt off-chain and sync linked Barter orders."""

    receipt = (
        Receipt.objects.select_for_update()
        .select_related("unit")
        .filter(pk=receipt_id, company_id=company_id)
        .first()
    )
    if receipt is None:
        raise ValidationError(_("O recebimento não foi encontrado nesta empresa."))

    require_receiving_access(user, company_id, receipt.unit_id)
    if not receipt.unit.is_warehouse:
        raise ValidationError(
            _("A unidade selecionada não está configurada como armazém próprio.")
        )

    from barter.services.own_unit import sync_confirmed_receipt_to_barter

    if receipt.is_confirmed:
        sync_confirmed_receipt_to_barter(receipt)
        return receipt

    if receipt.status != Receipt.Status.READY_FOR_BLOCKCHAIN:
        raise ValidationError(
            _("Somente um recebimento pendente pode ser confirmado.")
        )

    ticket = getattr(receipt, "weighing_ticket", None)
    invoice = getattr(receipt, "tax_invoice", None)
    if ticket is None or ticket.net_weight_kg <= 0:
        raise ValidationError(
            _("Informe e salve o romaneio de pesagem antes de confirmar o recebimento.")
        )
    if invoice is None or not invoice.access_key:
        raise ValidationError(
            _("Informe a nota fiscal antes de confirmar o recebimento.")
        )

    receipt.status = Receipt.Status.CONFIRMED
    receipt.save(update_fields=("status", "updated_at"))
    sync_confirmed_receipt_to_barter(receipt)
    return receipt
