"""Prepare issuance status and token amounts for application pages.

Amounts use integer token units and the on-chain decimals to avoid precision loss."""

from __future__ import annotations

from typing import Any
from web3 import Web3
from blockchain.models import BlockchainTransaction
from blockchain.services.contracts import bind_contract_to_web3
from blockchain.services.rpc import connect_to_rpc
from receipts.models import Receipt
from ..models import IssuanceBatch, IssuanceBatchAttempt
from .common import (
    _unresolved_batch_row,
    logger,
)


def get_receipt_issuance_context(receipt: Receipt) -> dict[str, Any]:
    """Build the receipt-page state for eligibility, active batch and prior history."""

    row = _unresolved_batch_row(receipt)
    batch = row.batch if row is not None else None

    local_eligibility = (
        receipt.status == Receipt.Status.BLOCKCHAIN_CONFIRMED
        and row is None
        and receipt.unit.active
        and receipt.weighing_ticket.net_weight_kg > 0
    )

    return {
        "issuance_batch": batch,
        "issuance_batch_eligible_locally": local_eligibility,
        "issuance_display": get_batch_issuance_display(batch) if batch is not None else None,
        "issuance_batch_history": receipt.issuance_batches.select_related(
            "network", "created_by"
        ).order_by("-created_at", "-pk"),
    }


def _format_token_units(amount: int, decimals: int) -> str:
    """Format integer ERC-20 units as a Portuguese decimal without float rounding."""

    if amount < 0 or not 0 <= decimals <= 77:
        raise ValueError("Token amount or decimal precision is outside the supported range.")

    divisor = 10**decimals
    whole, remainder = divmod(amount, divisor)

    if decimals == 0 or remainder == 0:
        return str(whole)

    fraction = str(remainder).zfill(decimals).rstrip("0")

    return f"{whole},{fraction}"


def get_batch_issuance_display(batch: IssuanceBatch) -> dict[str, Any] | None:
    """Return confirmed issuance evidence and a best-effort latest token balance."""

    if (
        batch.status != IssuanceBatch.Status.COMPLETED
        or batch.issued_amount_sjc is None
        or batch.participant_amount_sjc is None
        or batch.token_decimals is None
    ):
        return None

    confirmed_attempt = (
        batch.attempts.filter(
            kind=IssuanceBatchAttempt.Kind.APPROVE_AND_ISSUE,
            transaction__status=BlockchainTransaction.Status.CONFIRMED,
        )
        .select_related("transaction")
        .first()
    )

    if confirmed_attempt is None:
        return None

    transaction_record = confirmed_attempt.transaction

    display: dict[str, Any] = {
        "issued_amount": _format_token_units(batch.issued_amount_sjc, batch.token_decimals),
        "participant_amount": _format_token_units(
            batch.participant_amount_sjc, batch.token_decimals
        ),
        "token_decimals": batch.token_decimals,
        "token_address": batch.soja_coin.address_normalized,
        "transaction_hash": transaction_record.transaction_hash,
        "block_number": transaction_record.block_number,
        "balance": None,
        "balance_block_number": None,
    }

    try:
        web3 = connect_to_rpc(batch.network)
        token = bind_contract_to_web3(web3, batch.soja_coin)
        decimals = int(token.functions.decimals().call())

        if decimals != batch.token_decimals:
            return display

        balance_block = int(web3.eth.block_number)
        raw_balance = int(
            token.functions.balanceOf(
                Web3.to_checksum_address(batch.participant.wallet_address_normalized)
            ).call(block_identifier=balance_block)
        )

        display["balance"] = _format_token_units(raw_balance, decimals)
        display["balance_block_number"] = balance_block

    except Exception:
        # Issuance evidence stays visible when an RPC is temporarily unavailable.
        logger.warning(
            "Could not query the latest SJC balance for issuance batch %s.",
            batch.pk,
            exc_info=True,
        )

    return display


def get_batch_status_label(batch: IssuanceBatch) -> str:
    """Return a deadline-aware display label without mutating chain state."""

    if batch.approval_expired:
        return "Prazo expirado — a carga segue bloqueada até o cancelamento confirmado"

    return batch.get_status_display()
