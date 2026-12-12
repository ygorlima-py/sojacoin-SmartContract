"""Local pre-blockchain cancellation service for SJC redemption drafts."""

from __future__ import annotations

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.db import transaction as db_transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from companies.rules.company_access import get_membership_for_user, require_active_company

from ..models import Redemption, RedemptionAttempt, RedemptionParticipantLink


def cancel_redemption_before_blockchain(
    *,
    user: AbstractBaseUser,
    company_id: int,
    redemption_id: int,
    reason: str = "",
) -> Redemption:
    """Cancel a local redemption draft before any on-chain submission exists."""

    membership = get_membership_for_user(user, company_id)
    require_active_company(membership)

    now = timezone.now()
    cleaned_reason = (reason or "").strip()

    with db_transaction.atomic():
        redemption = (
            Redemption.objects.select_for_update()
            .filter(pk=redemption_id, company_id=company_id)
            .first()
        )
        if redemption is None:
            raise ValidationError(_("O pedido de resgate não foi encontrado nesta empresa."))
        if (
            redemption.status != Redemption.Status.AWAITING_PARTICIPANT
            or redemption.chain_redemption_id is not None
        ):
            raise ValidationError(
                _("Somente pedidos ainda não enviados à blockchain podem ser cancelados localmente.")
            )
        if RedemptionAttempt.objects.filter(redemption=redemption).exists():
            raise ValidationError(
                _("Este pedido já possui tentativa registrada para a blockchain.")
            )

        open_links = RedemptionParticipantLink.objects.select_for_update().filter(
            redemption=redemption,
            used_at__isnull=True,
            canceled_at__isnull=True,
        )
        for open_link in open_links:
            open_link.canceled_at = now
            open_link.save(update_fields=("canceled_at", "updated_at"))

        redemption.status = Redemption.Status.CANCELED
        redemption.canceled_by = user
        redemption.canceled_at = now
        if cleaned_reason:
            redemption.cancel_reason = cleaned_reason
        redemption.save()

    return redemption
