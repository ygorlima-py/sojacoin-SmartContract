"""Create, resolve, and cancel public links for participant acceptance."""

from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.db import transaction as db_transaction
from django.utils import timezone

from blockchain.models import BlockchainTransaction
from companies.rules.role_access import require_registration_access

from ..models import (
    ParticipantAcceptanceLink,
    ParticipantRegistrationAttempt,
    ParticipantTerms,
)


LINK_LIFETIME = timedelta(days=7)


def _token_digest(token: str) -> str:
    """Return a deterministic digest for comparing a raw bearer token safely."""

    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def create_participant_acceptance_link(
    *,
    user: AbstractBaseUser,
    company_id: int,
    participant_id: int,
    terms_id: int,
    replace_existing: bool = True,
) -> tuple[ParticipantAcceptanceLink, str]:
    """Create a seven-day bearer link after the owner's proposal is confirmed."""

    require_registration_access(user, company_id)
    try:
        terms = ParticipantTerms.objects.select_related("participant").get(
            pk=terms_id,
            participant_id=participant_id,
            participant__company_id=company_id,
        )
    except ParticipantTerms.DoesNotExist as error:
        raise ValidationError("O termo deste participante não foi encontrado.") from error
    if terms.status != ParticipantTerms.Status.AWAITING_ACCEPTANCE:
        raise ValidationError("O link só pode ser criado depois da proposta confirmada.")
    proposal = terms.attempts.filter(
        kind=ParticipantRegistrationAttempt.Kind.PROPOSAL,
        transaction__status=BlockchainTransaction.Status.CONFIRMED,
    ).exists()
    if not proposal:
        raise ValidationError("A transação da proposta ainda não foi confirmada.")

    raw_token = secrets.token_urlsafe(32)
    token_hash = _token_digest(raw_token)
    now = timezone.now()
    with db_transaction.atomic():
        if replace_existing:
            for old_link in ParticipantAcceptanceLink.objects.select_for_update().filter(
                terms=terms,
                used_at__isnull=True,
                canceled_at__isnull=True,
            ):
                old_link.canceled_at = now
                old_link.save(update_fields=("canceled_at", "updated_at"))
        link = ParticipantAcceptanceLink.objects.create(
            terms=terms,
            token_hash=token_hash,
            expires_at=now + LINK_LIFETIME,
            created_by=user,
        )
    return link, raw_token


def cancel_participant_acceptance_link(
    *,
    user: AbstractBaseUser,
    company_id: int,
    participant_id: int,
    link_id: int,
) -> ParticipantAcceptanceLink:
    """Cancel an unused proposal link while preserving its access history."""

    require_registration_access(user, company_id)
    with db_transaction.atomic():
        try:
            link = ParticipantAcceptanceLink.objects.select_for_update().get(
                pk=link_id,
                terms__participant_id=participant_id,
                terms__participant__company_id=company_id,
            )
        except ParticipantAcceptanceLink.DoesNotExist as error:
            raise ValidationError("Este link não pertence ao participante e à empresa.") from error
        if link.used_at is not None:
            raise ValidationError("Um link já usado não pode ser cancelado.")
        if link.canceled_at is None:
            link.canceled_at = timezone.now()
            link.save(update_fields=("canceled_at", "updated_at"))
    return link


def get_participant_acceptance_link(
    token: str,
    *,
    allow_completed: bool = False,
    allow_in_progress: bool = False,
) -> ParticipantAcceptanceLink:
    """Resolve an active link without exposing the raw code in database queries."""

    if not isinstance(token, str) or len(token) < 32 or len(token) > 128:
        raise ValidationError("Este link de aceite é inválido ou expirou.")
    digest = _token_digest(token)
    try:
        link = ParticipantAcceptanceLink.objects.select_related(
            "terms__participant__company",
            "terms__network",
            "terms__contract",
            "terms__document",
        ).get(token_hash=digest)
    except ParticipantAcceptanceLink.DoesNotExist as error:
        raise ValidationError("Este link de aceite é inválido ou expirou.") from error
    completed_read_only = (
        allow_completed
        and link.used_at is not None
        and link.terms.status == ParticipantTerms.Status.CONFIRMED
    )
    reorg_review_read_only = (
        allow_completed
        and link.used_at is not None
        and link.terms.status == ParticipantTerms.Status.NEEDS_REVIEW
        and link.terms.attempts.filter(
            kind=ParticipantRegistrationAttempt.Kind.ACCEPTANCE,
            transaction__status=BlockchainTransaction.Status.REORGED,
        ).exists()
    )
    acceptance_in_progress = (
        allow_in_progress
        and link.terms.status
        in (
            ParticipantTerms.Status.ACCEPTANCE_PREPARED,
            ParticipantTerms.Status.ACCEPTANCE_SUBMITTED,
        )
    )
    if not link.is_usable and not (completed_read_only or reorg_review_read_only):
        raise ValidationError("Este link foi usado, cancelado ou expirou.")
    if (
        link.terms.status != ParticipantTerms.Status.AWAITING_ACCEPTANCE
        and not (
            completed_read_only
            or reorg_review_read_only
            or acceptance_in_progress
        )
    ):
        raise ValidationError("Esta proposta não está mais aguardando o aceite.")
    return link


def create_acceptance_link_url(
    token: str,
    *,
    base_url: str,
) -> str:
    """Build the absolute public page URL without persisting its bearer token."""

    return f"{base_url.rstrip('/')}/participants/accept/{token}/"


def current_acceptance_link(
    terms: ParticipantTerms,
) -> ParticipantAcceptanceLink | None:
    """Return the newest active public link, if one remains usable."""

    for link in terms.acceptance_links.order_by("-created_at", "-pk"):
        if link.is_usable:
            return link
    return None
