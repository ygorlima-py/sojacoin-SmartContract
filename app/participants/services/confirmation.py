"""Reconcile participant transaction receipts and SojaCoin events."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from django.core.exceptions import ValidationError
from django.db import transaction as db_transaction
from django.utils import timezone
from web3 import Web3
from web3.contract import Contract

from blockchain.models import BlockchainTransaction
from blockchain.services.rpc import connect_to_rpc
from blockchain.services.transaction_confirmation import (
    DecodedContractEvent,
    confirm_transaction_from_chain,
)
from utils.identifiers import normalize_wallet_address

from ..models import ParticipantRegistrationAttempt, ParticipantTerms
from .attempts import _authorize_attempt_token, _get_attempt
from .contracts import _get_contract


@dataclass(frozen=True)
class ParticipantTransactionResult:
    """Describe the database and chain result of a transaction lookup."""

    status: Literal["pending", "failed", "proposal_confirmed", "confirmed", "review"]
    attempt: ParticipantRegistrationAttempt
    transaction: BlockchainTransaction


def _mark_failed_attempt(attempt: ParticipantRegistrationAttempt) -> None:
    """Release a definitive failed attempt while preserving its transaction row."""

    if attempt.is_open:
        attempt.is_open = False
        attempt.save(update_fields=("is_open", "updated_at"))
    if attempt.kind == ParticipantRegistrationAttempt.Kind.PROPOSAL:
        terms = attempt.terms
        terms.status = ParticipantTerms.Status.FAILED
        terms.save(update_fields=("status", "updated_at"))
    else:
        terms = attempt.terms
        terms.status = ParticipantTerms.Status.AWAITING_ACCEPTANCE
        terms.save(update_fields=("status", "updated_at"))


def _handle_participant_event(
    attempt: ParticipantRegistrationAttempt,
    transaction_record: BlockchainTransaction,
    event: DecodedContractEvent,
    contract: Contract,
) -> None:
    """Validate this operation's event and matching live contract storage."""

    expected_wallet = attempt.terms.participant.wallet_address_normalized
    expected_hash = attempt.terms.terms_hash
    args = event.args
    if event.transaction_hash.lower() != (transaction_record.transaction_hash or "").lower():
        raise ValidationError("O evento veio de outra transação.")

    if attempt.kind == ParticipantRegistrationAttempt.Kind.PROPOSAL:
        if event.event_name != "ParticipantRegistrationProposed":
            return
        if (
            normalize_wallet_address(str(args.get("walletAddress", ""))) != expected_wallet
            or Web3.to_hex(args.get("participationTermsHash", b"")).lower() != expected_hash
            or normalize_wallet_address(str(args.get("proposedBy", "")))
            != attempt.sender_address
        ):
            raise ValidationError("O evento da proposta diverge do participante ou do termo salvo.")
        if not contract.functions.participantRegistrationPending(
            Web3.to_checksum_address(expected_wallet)
        ).call():
            raise ValidationError("A proposta não aparece pendente no estado atual do contrato.")
        stored_hash = Web3.to_hex(
            contract.functions.participationTermsHashByParticipant(
                Web3.to_checksum_address(expected_wallet)
            ).call()
        ).lower()
        if stored_hash != expected_hash:
            raise ValidationError("A hash de termo guardada no contrato é diferente da proposta.")
        terms = attempt.terms
        terms.status = ParticipantTerms.Status.AWAITING_ACCEPTANCE
        terms.proposal_confirmed_at = timezone.now()
        terms.save(update_fields=("status", "proposal_confirmed_at", "updated_at"))
        attempt.is_open = False
        attempt.save(update_fields=("is_open", "updated_at"))
        return

    if event.event_name == "ParticipantRegistered":
        if (
            normalize_wallet_address(str(args.get("walletAddress", ""))) != expected_wallet
            or Web3.to_hex(args.get("participationTermsHash", b"")).lower() != expected_hash
            or normalize_wallet_address(str(args.get("acceptedBy", ""))) != expected_wallet
        ):
            raise ValidationError("O evento de aceite diverge do participante ou do termo salvo.")
    elif event.event_name == "DepositAuthorizationChanged":
        if (
            normalize_wallet_address(str(args.get("producer", ""))) != expected_wallet
            or args.get("authorized") is not True
            or Web3.to_hex(args.get("participationTermsHash", b"")).lower() != expected_hash
            or normalize_wallet_address(str(args.get("changedBy", ""))) != expected_wallet
        ):
            raise ValidationError("O evento de autorização de depósito não corresponde ao aceite.")
    else:
        return

    wallet = Web3.to_checksum_address(expected_wallet)
    if not contract.functions.participantRegistered(wallet).call():
        raise ValidationError("O participante ainda não aparece cadastrado no contrato.")
    if not contract.functions.depositAuthorizationActive(wallet).call():
        raise ValidationError("A autorização de depósito ainda não está ativa no contrato.")
    stored_hash = Web3.to_hex(
        contract.functions.participationTermsHashByParticipant(wallet).call()
    ).lower()
    if stored_hash != expected_hash:
        raise ValidationError("O contrato não guarda a hash do termo assinado.")

    terms = attempt.terms
    if terms.status != ParticipantTerms.Status.CONFIRMED:
        terms.status = ParticipantTerms.Status.CONFIRMED
        terms.accepted_at = timezone.now()
        terms.save(update_fields=("status", "accepted_at", "updated_at"))
    if attempt.is_open:
        attempt.is_open = False
        attempt.save(update_fields=("is_open", "updated_at"))
    link = attempt.acceptance_link
    if link is not None and link.used_at is None:
        link.used_at = timezone.now()
        link.save(update_fields=("used_at", "updated_at"))


def confirm_participant_attempt(
    attempt_id: int,
    *,
    access_token: str | None = None,
) -> ParticipantTransactionResult:
    """Reconcile a participant transaction through receipt, events and storage."""

    attempt = _get_attempt(attempt_id)
    _authorize_attempt_token(attempt, access_token, allow_completed=True)
    record = attempt.transaction

    if record.status == BlockchainTransaction.Status.REORGED:
        return ParticipantTransactionResult("review", attempt, record)
    if record.status == BlockchainTransaction.Status.FAILED:
        return ParticipantTransactionResult("failed", attempt, record)
    if record.status not in {
        BlockchainTransaction.Status.SUBMITTED,
        BlockchainTransaction.Status.CONFIRMED,
    }:
        raise ValidationError("A transação ainda não foi enviada pela carteira.")

    network = record.network
    web3 = connect_to_rpc(network)
    contract = _get_contract(web3, record.contract)
    required_events = (
        ("ParticipantRegistrationProposed",)
        if attempt.kind == ParticipantRegistrationAttempt.Kind.PROPOSAL
        else ("ParticipantRegistered", "DepositAuthorizationChanged")
    )

    def handle_event(
        transaction_record: BlockchainTransaction,
        event: DecodedContractEvent,
    ) -> None:
        """Apply event changes only after matching the saved attempt."""

        _handle_participant_event(attempt, transaction_record, event, contract)

    checked = confirm_transaction_from_chain(
        record.pk,
        event_handler=handle_event,
        required_event_names=required_events,
    )
    attempt.refresh_from_db()
    record.refresh_from_db()
    if checked is None:
        return ParticipantTransactionResult("pending", attempt, record)
    if checked.status == BlockchainTransaction.Status.FAILED:
        with db_transaction.atomic():
            attempt = ParticipantRegistrationAttempt.objects.select_for_update().get(
                pk=attempt.pk
            )
            _mark_failed_attempt(attempt)
        return ParticipantTransactionResult("failed", attempt, checked)
    if checked.status == BlockchainTransaction.Status.REORGED:
        return ParticipantTransactionResult("review", attempt, checked)

    terms = attempt.terms
    if attempt.kind == ParticipantRegistrationAttempt.Kind.PROPOSAL:
        return ParticipantTransactionResult("proposal_confirmed", attempt, checked)
    if terms.status != ParticipantTerms.Status.CONFIRMED:
        # A successful receipt with missing or inconsistent event effects must
        # never be shown as a successful participant acceptance.
        terms.status = ParticipantTerms.Status.NEEDS_REVIEW
        terms.save(update_fields=("status", "updated_at"))
        return ParticipantTransactionResult("review", attempt, checked)
    return ParticipantTransactionResult("confirmed", attempt, checked)
