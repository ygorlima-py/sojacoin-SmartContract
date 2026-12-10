"""Create, revoke, and resolve participant approval links.

Only token hashes are stored, and link validity is checked against the associated
batch and any transaction currently in progress."""

from __future__ import annotations

import hashlib
import secrets
from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.db import transaction as db_transaction
from django.utils import timezone
from blockchain.models import BlockchainTransaction
from companies.rules.role_access import require_issuance_access
from ..models import IssuanceBatch, IssuanceBatchApprovalLink, IssuanceBatchAttempt
from .common import (
    LINK_LIFETIME,
    _has_open_participant_attempt,
    _load_batch,
)


def create_approval_link(
    *, user: AbstractBaseUser, company_id: int, batch_id: int
) -> tuple[IssuanceBatchApprovalLink, str, str]:
    """Create a seven-day participant link after the batch is confirmed."""

    batch = _load_batch(company_id=company_id, batch_id=batch_id)
    require_issuance_access(user, company_id, batch.unit_id)

    if batch.status != IssuanceBatch.Status.AWAITING_APPROVAL:
        raise ValidationError("O link só pode ser criado enquanto o lote aguarda aprovação.")

    creation_confirmed = batch.attempts.filter(
        kind=IssuanceBatchAttempt.Kind.CREATE,
        transaction__status=BlockchainTransaction.Status.CONFIRMED,
    ).exists()

    if not creation_confirmed or batch.chain_batch_id is None:
        raise ValidationError("A criação do lote ainda não foi confirmada na rede.")

    now = timezone.now()
    # Link validity is independent of the contract deadline: after that deadline,
    # the participant can still inspect the batch and prepare its cancellation.
    expires_at = now + LINK_LIFETIME

    # Return the bearer secret exactly once; only its irreversible lookup digest
    # is stored, so the database cannot recreate a lost participant URL.
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    with db_transaction.atomic():
        locked_batch = IssuanceBatch.objects.select_for_update().get(pk=batch.pk)

        if locked_batch.status != IssuanceBatch.Status.AWAITING_APPROVAL:
            raise ValidationError("O lote já tem uma aprovação ou cancelamento em andamento.")

        if _has_open_participant_attempt(locked_batch):
            raise ValidationError("Resolva a tentativa aberta do participante antes de gerar outro link.")

        for previous_link in locked_batch.approval_links.filter(
            used_at__isnull=True,
            canceled_at__isnull=True,
        ):
            previous_link.canceled_at = now
            previous_link.save(update_fields=("canceled_at", "updated_at"))

        link = IssuanceBatchApprovalLink(
            batch=locked_batch,
            token_hash=token_hash,
            expires_at=expires_at,
            created_by=user,
        )
        link.save()

    return link, raw_token, batch.participant.email


def cancel_approval_link(
    *, user: AbstractBaseUser, company_id: int, batch_id: int, link_id: int
) -> IssuanceBatchApprovalLink:
    """Cancel an unused participant link while preserving its access record."""

    batch = _load_batch(company_id=company_id, batch_id=batch_id)
    require_issuance_access(user, company_id, batch.unit_id)

    with db_transaction.atomic():
        locked_batch = IssuanceBatch.objects.select_for_update().get(pk=batch.pk)

        if locked_batch.status != IssuanceBatch.Status.AWAITING_APPROVAL:
            raise ValidationError("O link só pode ser cancelado enquanto o lote aguarda aprovação.")

        if _has_open_participant_attempt(locked_batch):
            raise ValidationError("Não cancele o link enquanto uma transação do participante estiver sem resultado.")

        try:
            link = IssuanceBatchApprovalLink.objects.select_for_update().get(
                pk=link_id,
                batch=locked_batch,
            )

        except IssuanceBatchApprovalLink.DoesNotExist as error:
            raise ValidationError("O link não pertence a este lote.") from error

        if link.used_at is not None:
            raise ValidationError("Um link já usado não pode ser cancelado.")

        if link.canceled_at is None:
            link.canceled_at = timezone.now()
            link.save(update_fields=("canceled_at", "updated_at"))

    return link


def get_approval_link(
    token: str,
    *,
    allow_completed: bool = False,
    allow_in_progress: bool = False,
    allow_cancel: bool = False,
) -> IssuanceBatchApprovalLink:
    """Resolve a bearer code by its SHA-256 digest and return only its one batch."""

    if not isinstance(token, str) or len(token) < 32 or len(token) > 128:
        raise ValidationError("Este link de aprovação é inválido ou expirou.")

    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()

    try:
        link = IssuanceBatchApprovalLink.objects.select_related(
            "batch__company",
            "batch__participant",
            "batch__unit",
            "batch__network",
            "batch__soja_coin",
            "batch__unit_registry",
            "batch__batches_contract",
        ).prefetch_related("batch__receipt_rows__receipt__documents").get(token_hash=token_hash)

    except IssuanceBatchApprovalLink.DoesNotExist as error:
        raise ValidationError("Este link de aprovação é inválido ou expirou.") from error

    read_completed = (
        allow_completed
        and link.used_at is not None
        and link.batch.status in {
            IssuanceBatch.Status.COMPLETED,
            IssuanceBatch.Status.NEEDS_REVIEW,
        }
        and link.expires_at > timezone.now()
    )

    in_progress = (
        allow_in_progress
        and link.batch.status == IssuanceBatch.Status.APPROVAL_SUBMITTED
        and link.used_at is None
        and link.canceled_at is None
    )

    cancel_lifecycle = (
        allow_cancel
        and link.batch.status in {
            IssuanceBatch.Status.AWAITING_APPROVAL,
            IssuanceBatch.Status.CANCEL_SUBMITTED,
            IssuanceBatch.Status.CANCELED,
            IssuanceBatch.Status.NEEDS_REVIEW,
        }
        and link.used_at is None
        and link.expires_at > timezone.now()
        and (
            link.canceled_at is None
            or link.batch.status in {IssuanceBatch.Status.CANCELED, IssuanceBatch.Status.NEEDS_REVIEW}
        )
    )

    if not link.is_usable and not (read_completed or in_progress or cancel_lifecycle):
        raise ValidationError("Este link foi usado, cancelado ou expirou.")

    if link.batch.status == IssuanceBatch.Status.NEEDS_REVIEW and not allow_completed:
        raise ValidationError("Este lote precisa de conferência antes de qualquer aprovação.")

    return link
