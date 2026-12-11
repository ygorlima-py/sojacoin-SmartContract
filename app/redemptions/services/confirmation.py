"""Reconcile participant redemption request receipts and SojaCoin events."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from django.core.exceptions import ValidationError
from django.db import transaction as db_transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from web3 import Web3
from web3.contract import Contract

from blockchain.models import BlockchainTransaction
from blockchain.services.rpc import connect_to_rpc
from blockchain.services.transaction_confirmation import (
    DecodedContractEvent,
    confirm_transaction_from_chain,
)
from utils.identifiers import normalize_wallet_address

from ..models import Redemption, RedemptionAttempt, RedemptionParticipantLink
from .contracts import bind_redemption_contracts
from .links import get_participant_request_link


@dataclass(frozen=True)
class RedemptionTransactionResult:
    """Represent the local and on-chain status after polling a transaction receipt."""

    status: Literal["pending", "failed", "confirmed", "review"]
    attempt: RedemptionAttempt
    transaction: BlockchainTransaction
    redemption: Redemption


def _apply_redemption_requested_event(
    *,
    attempt: RedemptionAttempt,
    transaction_record: BlockchainTransaction,
    event: DecodedContractEvent,
    soja_coin_contract: Contract,
) -> None:
    """Validate RedemptionRequested event data against chain storage and save ID locally."""

    if event.event_name != "RedemptionRequested":
        return

    expected_tx_hash = (transaction_record.transaction_hash or "").lower()
    if event.transaction_hash.lower() != expected_tx_hash:
        raise ValidationError(_("O evento retornado pertence a outra transação."))

    redemption = Redemption.objects.select_for_update().get(pk=attempt.redemption_id)
    args = event.args
    chain_redemption_id = int(args.get("redemptionId", 0))
    event_holder = normalize_wallet_address(str(args.get("holder", "")))
    event_unit_id = int(args.get("unitId", 0))
    event_amount_sjc = int(args.get("amountSJC", 0))

    if (
        chain_redemption_id < 1
        or event_holder != redemption.holder_address
        or event_unit_id != redemption.unit_chain_id
        or event_amount_sjc != redemption.requested_amount_sjc
    ):
        raise ValidationError(
            _("O evento RedemptionRequested diverge dos parâmetros registrados neste resgate.")
        )

    on_chain_redemption = soja_coin_contract.functions.redemptions(chain_redemption_id).call()
    chain_holder = normalize_wallet_address(str(on_chain_redemption[0]))
    chain_amount_sjc = int(on_chain_redemption[2])
    chain_unit_id = int(on_chain_redemption[3])
    chain_status = int(on_chain_redemption[4])

    if (
        chain_holder != redemption.holder_address
        or chain_amount_sjc != redemption.requested_amount_sjc
        or chain_unit_id != redemption.unit_chain_id
        or chain_status < 1
    ):
        raise ValidationError(
            _("O estado gravado atualmente no contrato SojaCoin diverge deste resgate.")
        )

    if redemption.chain_redemption_id is not None and redemption.chain_redemption_id != chain_redemption_id:
        raise ValidationError(_("Este resgate já recebeu outro identificador na blockchain."))

    now = timezone.now()
    if redemption.chain_redemption_id is None:
        redemption.chain_redemption_id = chain_redemption_id
    if redemption.requested_at is None:
        redemption.requested_at = transaction_record.confirmed_at or now
    if redemption.status == Redemption.Status.REQUEST_SUBMITTED:
        redemption.status = Redemption.Status.REQUESTED
    redemption.save()

    open_links = RedemptionParticipantLink.objects.select_for_update().filter(
        redemption=redemption,
        purpose=RedemptionParticipantLink.Purpose.REQUEST_REDEMPTION,
        used_at__isnull=True,
        canceled_at__isnull=True,
    )
    for open_link in open_links:
        open_link.used_at = now
        open_link.save(update_fields=("used_at", "updated_at"))


def confirm_participant_request_attempt(
    *,
    token: str,
    attempt_id: int,
) -> RedemptionTransactionResult:
    """Check receipt and reconcile a submitted participant requestRedemption attempt."""

    link = get_participant_request_link(token, allow_submitted=True, allow_completed=True)
    attempt = (
        RedemptionAttempt.objects.select_related(
            "redemption__network",
            "redemption__soja_coin",
            "redemption__unit_registry",
            "transaction",
        )
        .filter(
            pk=attempt_id,
            redemption=link.redemption,
            kind=RedemptionAttempt.Kind.REQUEST,
        )
        .first()
    )
    if attempt is None:
        raise ValidationError(_("Tentativa de solicitação não encontrada para este link."))

    tx_record = attempt.transaction
    redemption = attempt.redemption

    if tx_record.status == BlockchainTransaction.Status.REORGED:
        return RedemptionTransactionResult(
            status="review",
            attempt=attempt,
            transaction=tx_record,
            redemption=redemption,
        )
    if tx_record.status == BlockchainTransaction.Status.FAILED:
        return RedemptionTransactionResult(
            status="failed",
            attempt=attempt,
            transaction=tx_record,
            redemption=redemption,
        )
    if (
        tx_record.status == BlockchainTransaction.Status.CONFIRMED
        and redemption.status != Redemption.Status.REQUEST_SUBMITTED
        and redemption.chain_redemption_id is not None
    ):
        return RedemptionTransactionResult(
            status="confirmed",
            attempt=attempt,
            transaction=tx_record,
            redemption=redemption,
        )

    web3 = connect_to_rpc(redemption.network)
    soja_coin_contract, _unit_registry = bind_redemption_contracts(web3, redemption)

    def _handle_event(
        locked_transaction: BlockchainTransaction,
        decoded_event: DecodedContractEvent,
    ) -> None:
        _apply_redemption_requested_event(
            attempt=attempt,
            transaction_record=locked_transaction,
            event=decoded_event,
            soja_coin_contract=soja_coin_contract,
        )

    confirmed_tx = confirm_transaction_from_chain(
        tx_record.pk,
        event_handler=_handle_event,
        required_event_names=("RedemptionRequested",),
    )

    attempt.refresh_from_db()
    redemption.refresh_from_db()
    if confirmed_tx is None:
        return RedemptionTransactionResult(
            status="pending",
            attempt=attempt,
            transaction=attempt.transaction,
            redemption=redemption,
        )
    if confirmed_tx.status == BlockchainTransaction.Status.FAILED:
        return RedemptionTransactionResult(
            status="failed",
            attempt=attempt,
            transaction=confirmed_tx,
            redemption=redemption,
        )
    if confirmed_tx.status == BlockchainTransaction.Status.REORGED:
        return RedemptionTransactionResult(
            status="review",
            attempt=attempt,
            transaction=confirmed_tx,
            redemption=redemption,
        )
    return RedemptionTransactionResult(
        status="confirmed",
        attempt=attempt,
        transaction=confirmed_tx,
        redemption=redemption,
    )
