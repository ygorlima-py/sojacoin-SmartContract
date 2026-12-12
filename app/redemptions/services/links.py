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


def _get_participant_link_for_purpose(
    raw_token: str,
    *,
    purpose: str,
    allow_submitted: bool = True,
    allow_completed: bool = True,
    post_action_statuses: set[str],
    submitted_status: str,
    pending_status: str,
    missing_message: str,
    used_message: str,
    submitted_message: str,
    invalid_status_message: str,
    expired_message: str,
) -> RedemptionParticipantLink:
    """Resolve and validate a public participant bearer link for one purpose."""

    candidate = (raw_token or "").strip()
    if not candidate:
        raise ValidationError(_("Este link é inválido."))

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
            purpose=purpose,
        )
        .first()
    )
    if link is None:
        raise ValidationError(missing_message)
    if link.canceled_at is not None:
        raise ValidationError(_("Este link foi revogado."))

    redemption = link.redemption
    if link.used_at is not None or redemption.status in post_action_statuses:
        if allow_completed:
            return link
        raise ValidationError(used_message)

    if redemption.status == submitted_status:
        if allow_submitted:
            return link
        raise ValidationError(submitted_message)

    if redemption.status != pending_status:
        raise ValidationError(invalid_status_message)

    if link.expires_at <= timezone.now():
        raise ValidationError(expired_message)

    return link


def get_participant_request_link(
    raw_token: str,
    *,
    allow_submitted: bool = True,
    allow_completed: bool = True,
) -> RedemptionParticipantLink:
    """Resolve and validate a public participant redemption request bearer link."""

    return _get_participant_link_for_purpose(
        raw_token,
        purpose=RedemptionParticipantLink.Purpose.REQUEST_REDEMPTION,
        allow_submitted=allow_submitted,
        allow_completed=allow_completed,
        post_action_statuses={
            Redemption.Status.REQUESTED,
            Redemption.Status.AUTHORIZATION_SUBMITTED,
            Redemption.Status.AUTHORIZED,
            Redemption.Status.COMPLETION_SUBMITTED,
            Redemption.Status.COMPLETED,
            Redemption.Status.CANCEL_SUBMITTED,
        },
        submitted_status=Redemption.Status.REQUEST_SUBMITTED,
        pending_status=Redemption.Status.AWAITING_PARTICIPANT,
        missing_message=_("Este link de solicitação não foi encontrado."),
        used_message=_("Este link já foi utilizado para solicitar o resgate."),
        submitted_message=_("A solicitação deste resgate já está em andamento na rede."),
        invalid_status_message=_("Este resgate não está mais aguardando solicitação."),
        expired_message=_("Este link de solicitação expirou. Peça um novo link ao armazém."),
    )


def get_participant_cancel_link(
    raw_token: str,
    *,
    allow_submitted: bool = True,
    allow_completed: bool = True,
) -> RedemptionParticipantLink:
    """Resolve and validate a public participant request-cancellation bearer link."""

    return _get_participant_link_for_purpose(
        raw_token,
        purpose=RedemptionParticipantLink.Purpose.CANCEL_REQUEST,
        allow_submitted=allow_submitted,
        allow_completed=allow_completed,
        post_action_statuses={
            Redemption.Status.CANCELED,
            Redemption.Status.AUTHORIZATION_SUBMITTED,
            Redemption.Status.AUTHORIZED,
            Redemption.Status.COMPLETION_SUBMITTED,
            Redemption.Status.COMPLETED,
        },
        submitted_status=Redemption.Status.CANCEL_SUBMITTED,
        pending_status=Redemption.Status.REQUESTED,
        missing_message=_("Este link de cancelamento não foi encontrado."),
        used_message=_("Este link já foi utilizado ou o resgate já avançou de etapa."),
        submitted_message=_("O cancelamento deste resgate já está em andamento na rede."),
        invalid_status_message=_("Este resgate não está mais disponível para cancelamento da solicitação."),
        expired_message=_("Este link de cancelamento expirou. Peça um novo link ao armazém."),
    )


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
