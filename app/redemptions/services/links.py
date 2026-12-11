"""Manage single-use participant bearer links for SJC redemptions."""

from __future__ import annotations

import hashlib
import secrets

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.db import transaction as db_transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from companies.rules.company_access import get_membership_for_user, require_active_company

from ..models import Redemption, RedemptionParticipantLink
from .creation import LINK_LIFETIME


def hash_link_token(raw_token: str) -> str:
    """Return the canonical lowercase SHA-256 hex digest of a bearer token."""

    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def get_participant_request_link(
    raw_token: str,
    *,
    allow_submitted: bool = True,
    allow_completed: bool = True,
) -> RedemptionParticipantLink:
    """Resolve and validate a public participant redemption request bearer link."""

    candidate = (raw_token or "").strip()
    if not candidate:
        raise ValidationError(_("Este link de solicitação é inválido."))

    link = (
        RedemptionParticipantLink.objects.select_related(
            "redemption__company",
            "redemption__unit",
            "redemption__participant",
            "redemption__network",
            "redemption__soja_coin",
            "redemption__unit_registry",
        )
        .filter(
            token_hash=hash_link_token(candidate),
            purpose=RedemptionParticipantLink.Purpose.REQUEST_REDEMPTION,
        )
        .first()
    )
    if link is None:
        raise ValidationError(_("Este link de solicitação não foi encontrado."))
    if link.canceled_at is not None:
        raise ValidationError(_("Este link de solicitação foi revogado."))

    redemption = link.redemption
    post_request_statuses = {
        Redemption.Status.REQUESTED,
        Redemption.Status.AUTHORIZATION_SUBMITTED,
        Redemption.Status.AUTHORIZED,
        Redemption.Status.COMPLETION_SUBMITTED,
        Redemption.Status.COMPLETED,
        Redemption.Status.CANCEL_SUBMITTED,
    }
    if link.used_at is not None or redemption.status in post_request_statuses:
        if allow_completed:
            return link
        raise ValidationError(_("Este link já foi utilizado para solicitar o resgate."))

    if redemption.status == Redemption.Status.REQUEST_SUBMITTED:
        if allow_submitted:
            return link
        raise ValidationError(_("A solicitação deste resgate já está em andamento na rede."))

    if redemption.status != Redemption.Status.AWAITING_PARTICIPANT:
        raise ValidationError(_("Este resgate não está mais aguardando solicitação."))

    if link.expires_at <= timezone.now():
        raise ValidationError(_("Este link de solicitação expirou. Peça um novo link ao armazém."))

    return link


def get_active_participant_link(
    redemption: Redemption,
    *,
    purpose: str = RedemptionParticipantLink.Purpose.REQUEST_REDEMPTION,
) -> RedemptionParticipantLink | None:
    """Return the newest usable participant bearer link for the given purpose."""

    links = redemption.participant_links.filter(purpose=purpose).order_by("-created_at", "-pk")
    for link in links:
        if link.is_usable:
            return link
    return None


def get_latest_participant_link(
    redemption: Redemption,
    *,
    purpose: str = RedemptionParticipantLink.Purpose.REQUEST_REDEMPTION,
) -> RedemptionParticipantLink | None:
    """Return the most recent participant link for status/history presentation."""

    return (
        redemption.participant_links.filter(purpose=purpose)
        .order_by("-created_at", "-pk")
        .first()
    )


def regenerate_participant_request_link(
    *,
    user: AbstractBaseUser,
    company_id: int,
    redemption_id: int,
) -> tuple[RedemptionParticipantLink, str]:
    """Revoke any open request link and issue a fresh 7-day bearer token."""

    membership = get_membership_for_user(user, company_id)
    require_active_company(membership)

    now = timezone.now()
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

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
                _("Um novo link de solicitação só pode ser gerado enquanto o pedido aguarda o participante.")
            )

        open_links = RedemptionParticipantLink.objects.select_for_update().filter(
            redemption=redemption,
            purpose=RedemptionParticipantLink.Purpose.REQUEST_REDEMPTION,
            used_at__isnull=True,
            canceled_at__isnull=True,
        )
        for open_link in open_links:
            open_link.canceled_at = now
            open_link.save(update_fields=("canceled_at", "updated_at"))

        new_link = RedemptionParticipantLink(
            redemption=redemption,
            purpose=RedemptionParticipantLink.Purpose.REQUEST_REDEMPTION,
            token_hash=token_hash,
            expires_at=now + LINK_LIFETIME,
            created_by=user,
        )
        new_link.save()

    return new_link, raw_token
