"""Reconcile issuance-batch transaction receipts, events, and chain state.

Successful issuance requires matching events from both contracts and verified
state at the confirmed block. Divergences leave the batch under review."""

from __future__ import annotations

from collections.abc import Callable
from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.db import transaction as db_transaction
from django.utils import timezone
from web3 import Web3
from web3.contract import Contract
from web3.exceptions import TransactionNotFound
from blockchain.models import BlockchainTransaction
from blockchain.services.contracts import bind_contract_to_web3
from blockchain.services.rpc import connect_to_rpc
from blockchain.services.transaction_confirmation import DecodedContractEvent, confirm_transaction_from_chain
from utils.identifiers import normalize_bytes32_hash, normalize_wallet_address
from ..models import IssuanceBatch, IssuanceBatchAttempt
from .common import (
    BatchTransactionResult,
    _batch_deposit_ids,
    _read_chain_deposit,
    _restore_batch_after_revert,
)
from .transactions import (
    _attempt_authorization,
    _verify_transaction,
)


def _event_address(event: DecodedContractEvent, key: str) -> str:
    """Normalize one indexed or non-indexed event address."""

    try:
        return normalize_wallet_address(str(event.args[key]))
    except (KeyError, TypeError, ValueError) as error:
        raise ValidationError(f"O evento {event.event_name} não contém a carteira {key} esperada.") from error


def _event_hash(event: DecodedContractEvent, key: str) -> str:
    """Normalize one event bytes32 value."""

    try:
        return normalize_bytes32_hash(Web3.to_hex(event.args[key]))
    except (KeyError, TypeError, ValueError) as error:
        raise ValidationError(f"O evento {event.event_name} não contém a hash {key} esperada.") from error


def _event_integer(event: DecodedContractEvent, key: str) -> int:
    """Read one event integer while rejecting absent or malformed values."""

    try:
        return int(event.args[key])
    except (KeyError, TypeError, ValueError) as error:
        raise ValidationError(f"O evento {event.event_name} não contém o inteiro {key} esperado.") from error


def _validate_created_event_state(
    *,
    attempt: IssuanceBatchAttempt,
    event: DecodedContractEvent,
    batch_contract: Contract,
    soja_contract: Contract,
) -> None:
    """Validate BatchCreated fields and storage as they existed at its block."""

    batch = attempt.batch
    expected = attempt.expected_arguments
    batch_id = _event_integer(event, "batchId")
    deposit_ids = [int(value) for value in expected["deposit_ids"]]

    if batch_id < 1:
        raise ValidationError("O evento BatchCreated retornou um ID de lote inválido.")

    if (
        _event_address(event, "producer") != batch.participant.wallet_address_normalized
        or _event_address(event, "createdBy") != attempt.sender_address
        or _event_integer(event, "amountDeposits") != len(deposit_ids)
        or _event_integer(event, "totalNetWeightKg") != int(expected["total_net_weight_kg"])
        or _event_hash(event, "summaryHash") != expected["summary_hash"]
        or _event_integer(event, "deadline") != int(expected["deadline"])
    ):
        raise ValidationError("O evento BatchCreated diverge do lote preparado pela plataforma.")

    state = batch_contract.functions.batches(batch_id).call(block_identifier=event.block_number)
    chain_deposit_ids = [
        int(deposit_id)
        for deposit_id in batch_contract.functions.getBatchDepositIds(batch_id).call(
            block_identifier=event.block_number
        )
    ]

    row = batch.receipt_rows.get()
    deposit = _read_chain_deposit(
        soja_contract=soja_contract,
        deposit_id=row.deposit_id,
        block_identifier=event.block_number,
    )

    if (
        normalize_wallet_address(str(state[0])) != batch.participant.wallet_address_normalized
        or normalize_wallet_address(str(state[1])) != attempt.sender_address
        or int(state[2]) != batch.total_net_weight_kg
        or int(state[3]) != len(deposit_ids)
        or int(state[4]) != 0
        or int(state[5]) != batch.approval_deadline
        or normalize_bytes32_hash(Web3.to_hex(state[6])) != batch.summary_hash
        or int(state[7]) != 1
        or chain_deposit_ids != deposit_ids
        or int(batch_contract.functions.batchByDeposit(row.deposit_id).call(block_identifier=event.block_number))
        != batch_id
        or normalize_wallet_address(str(deposit[0])) != batch.participant.wallet_address_normalized
        or normalize_bytes32_hash(Web3.to_hex(deposit[1])) != row.invoice_key_hash
        or int(deposit[2]) != row.unit_chain_id
        or normalize_bytes32_hash(Web3.to_hex(deposit[3])) != row.crop_year_bytes32
        or not bool(deposit[6])
        or bool(deposit[7])
        or bool(deposit[8])
        or bool(deposit[9])
        or int(deposit[11]) != row.net_weight_kg
        or int(deposit[12]) != 0
        or normalize_bytes32_hash(Web3.to_hex(deposit[13])) != row.weighing_ticket_hash
    ):
        raise ValidationError("O evento BatchCreated não corresponde ao estado das cargas no bloco.")

    # The chain assigns this ID; it is intentionally read from the emitted event.
    batch.chain_batch_id = batch_id
    batch.status = IssuanceBatch.Status.AWAITING_APPROVAL
    batch.save(update_fields=("chain_batch_id", "status", "updated_at"))


def _validate_canceled_event_state(
    *,
    attempt: IssuanceBatchAttempt,
    event: DecodedContractEvent,
    batch_contract: Contract,
) -> None:
    """Require the canceling wallet, canceled status and released deposits to agree."""

    batch = attempt.batch
    if (
        _event_integer(event, "batchId") != batch.chain_batch_id
        or _event_address(event, "canceledBy") != attempt.sender_address
    ):

        raise ValidationError("O evento BatchCanceled não corresponde à carteira autorizada.")

    state = batch_contract.functions.batches(batch.chain_batch_id).call(
        block_identifier=event.block_number
    )

    deposit_ids = _batch_deposit_ids(batch)

    on_chain_ids = [
        int(value)
        for value in batch_contract.functions.getBatchDepositIds(batch.chain_batch_id).call(
            block_identifier=event.block_number
        )
    ]

    if (
        int(state[7]) != 4
        or on_chain_ids != deposit_ids
        or any(
            int(batch_contract.functions.batchByDeposit(deposit_id).call(
                block_identifier=event.block_number
            )) != 0
            for deposit_id in deposit_ids
        )
    ):
        raise ValidationError("O lote não foi cancelado ou suas cargas ainda não foram liberadas.")

    batch.status = IssuanceBatch.Status.CANCELED
    batch.save(update_fields=("status", "updated_at"))

    for row in batch.receipt_rows.filter(is_current=True):
        row.is_current = False
        row.save(update_fields=("is_current", "updated_at"))

    for link in batch.approval_links.filter(used_at__isnull=True, canceled_at__isnull=True):
        link.canceled_at = timezone.now()
        link.save(update_fields=("canceled_at", "updated_at"))


def _validate_automatic_issuance_events(
    *,
    attempt: IssuanceBatchAttempt,
    token_event: DecodedContractEvent,
    observed_events: list[DecodedContractEvent],
    batch_contract: Contract,
    soja_contract: Contract,
) -> None:
    """Match both contract event streams and final storage before marking issuance complete."""

    batch = attempt.batch
    expected = attempt.expected_arguments
    batch_address = batch.batches_contract.address_normalized
    token_address = batch.soja_coin.address_normalized
    batch_events = [
        event
        for event in observed_events
        if event.contract_instance is not None
        and event.contract_instance.address_normalized == batch_address
    ]
    token_events = [
        event
        for event in observed_events
        if event.contract_instance is not None
        and event.contract_instance.address_normalized == token_address
    ]

    def exactly_one(events: list[DecodedContractEvent], name: str) -> DecodedContractEvent:
        matches = [event for event in events if event.event_name == name]
        if len(matches) != 1:
            raise ValidationError(f"A transação precisa conter exatamente um evento {name}.")
        return matches[0]

    approved = exactly_one(batch_events, "BatchApproved")
    recorded = exactly_one(batch_events, "BatchIssuanceRecorded")
    completed = exactly_one(batch_events, "BatchCompleted")
    issued = exactly_one(token_events, "TokensIssued")

    if token_event.log_index != issued.log_index:
        raise ValidationError("O evento TokensIssued usado na confirmação não corresponde ao recebimento.")

    batch_id = int(expected["batch_id"])
    deposit_id = int(expected["deposit_id"])
    producer = batch.participant.wallet_address_normalized
    creator = batch.creator_address
    summary_hash = expected["summary_hash"]
    issued_amount = _event_integer(issued, "amount")

    if (
        _event_integer(approved, "batchId") != batch_id
        or _event_address(approved, "producer") != producer
        or _event_address(approved, "recordedBy") != producer
        or _event_hash(approved, "summaryHash") != summary_hash
        or _event_integer(recorded, "batchId") != batch_id
        or _event_integer(recorded, "depositId") != deposit_id
        or _event_integer(recorded, "amountIssued") != 1
        or _event_integer(recorded, "amountDeposits") != 1
        or _event_integer(completed, "batchId") != batch_id
        or _event_address(completed, "producer") != producer
        or _event_integer(completed, "amountDeposits") != 1
        or _event_integer(issued, "depositId") != deposit_id
        or _event_address(issued, "wallet") != producer
        or _event_address(issued, "issuedBy") != creator
        or issued_amount < 1
    ):
        raise ValidationError("Os eventos de aprovação e emissão divergem do lote salvo na plataforma.")

    minted_total = 0
    participant_amount = 0
    zero_address = "0x" + "00" * 20

    for event in token_events:
        if event.event_name != "Transfer":
            continue

        sender = _event_address(event, "from")
        if sender != zero_address:
            continue

        recipient = _event_address(event, "to")
        amount = _event_integer(event, "value")
        minted_total += amount

        if recipient == producer:
            participant_amount += amount

    if minted_total != issued_amount or participant_amount > issued_amount:
        raise ValidationError("Os eventos ERC-20 não correspondem à quantidade de TokensIssued.")

    state = batch_contract.functions.batches(batch_id).call(block_identifier=token_event.block_number)
    chain_deposit_ids = [
        int(value)
        for value in batch_contract.functions.getBatchDepositIds(batch_id).call(
            block_identifier=token_event.block_number
        )
    ]
    row = batch.receipt_rows.get()
    deposit = _read_chain_deposit(
        soja_contract=soja_contract,
        deposit_id=deposit_id,
        block_identifier=token_event.block_number,
    )
    if (
        normalize_wallet_address(str(state[0])) != producer
        or normalize_wallet_address(str(state[1])) != creator
        or int(state[2]) != int(expected["total_net_weight_kg"])
        or int(state[3]) != 1
        or int(state[4]) != 1
        or int(state[5]) != int(expected["deadline"])
        or normalize_bytes32_hash(Web3.to_hex(state[6])) != summary_hash
        or int(state[7]) != 3
        or chain_deposit_ids != [deposit_id]
        or int(batch_contract.functions.batchByDeposit(deposit_id).call(
            block_identifier=token_event.block_number
        )) != batch_id
        or not bool(batch_contract.functions.depositIssued(deposit_id).call(
            block_identifier=token_event.block_number
        ))
        or normalize_wallet_address(str(deposit[0])) != producer
        or int(deposit[5]) != issued_amount
        or not bool(deposit[6])
        or not bool(deposit[7])
        or bool(deposit[8])
        or bool(deposit[9])
        or int(deposit[11]) != row.net_weight_kg
        or int(deposit[12]) != 0
    ):
        raise ValidationError("O estado final do lote ou do recebimento diverge dos eventos confirmados.")

    decimals = int(soja_contract.functions.decimals().call(block_identifier=token_event.block_number))
    if decimals != 6:
        raise ValidationError("A precisão do token mudou; confira a emissão antes de apresentá-la.")
    batch.issued_amount_sjc = issued_amount
    batch.participant_amount_sjc = participant_amount
    batch.token_decimals = decimals
    batch.status = IssuanceBatch.Status.COMPLETED
    batch.save(
        update_fields=(
            "issued_amount_sjc",
            "participant_amount_sjc",
            "token_decimals",
            "status",
            "updated_at",
        )
    )
    from barter.services.own_unit import sync_completed_batch_to_barter

    sync_completed_batch_to_barter(batch)
    if attempt.link_id is not None and attempt.link.used_at is None:
        attempt.link.used_at = timezone.now()
        attempt.link.save(update_fields=("used_at", "updated_at"))


def _make_batch_event_handler(
    *, attempt: IssuanceBatchAttempt, web3: Web3
) -> Callable[[BlockchainTransaction, DecodedContractEvent], None]:
    """Create an event handler that checks one operation and its historical chain state."""

    observed_events: list[DecodedContractEvent] = []

    def handle(_transaction: BlockchainTransaction, event: DecodedContractEvent) -> None:
        """Apply only the action's expected event; unrelated contract events are ignored."""

        observed_events.append(event)
        batch_contract = bind_contract_to_web3(web3, attempt.batch.batches_contract)
        soja_contract = bind_contract_to_web3(web3, attempt.batch.soja_coin)
        expected_event = {
            IssuanceBatchAttempt.Kind.CREATE: "BatchCreated",
            IssuanceBatchAttempt.Kind.APPROVE_AND_ISSUE: "TokensIssued",
            IssuanceBatchAttempt.Kind.CANCEL: "BatchCanceled",
        }[attempt.kind]
        if event.event_name != expected_event:
            return
        if attempt.kind == IssuanceBatchAttempt.Kind.CREATE:
            _validate_created_event_state(
                attempt=attempt,
                event=event,
                batch_contract=batch_contract,
                soja_contract=soja_contract,
            )
        elif attempt.kind == IssuanceBatchAttempt.Kind.APPROVE_AND_ISSUE:
            _validate_automatic_issuance_events(
                attempt=attempt,
                token_event=event,
                observed_events=observed_events,
                batch_contract=batch_contract,
                soja_contract=soja_contract,
            )
        else:
            _validate_canceled_event_state(
                attempt=attempt,
                event=event,
                batch_contract=batch_contract,
            )

    return handle


def _mark_attempt_closed(attempt: IssuanceBatchAttempt) -> None:
    """Close an attempt after its transaction reaches a terminal or review state."""

    attempt.refresh_from_db()
    if attempt.is_open:
        attempt.is_open = False
        attempt.save(update_fields=("is_open", "updated_at"))


def _mark_batch_for_review(attempt: IssuanceBatchAttempt, reason: str) -> None:
    """Stop all normal progress when a mined event or resulting state is inconsistent."""

    batch = attempt.batch
    if batch.status != IssuanceBatch.Status.NEEDS_REVIEW:
        batch.status = IssuanceBatch.Status.NEEDS_REVIEW
        batch.review_reason = reason.strip()
        batch.save(update_fields=("status", "review_reason", "updated_at"))

    _mark_attempt_closed(attempt)


def confirm_batch_transaction(
    *,
    attempt: IssuanceBatchAttempt,
    user: AbstractBaseUser | None = None,
    token: str = "",
) -> BatchTransactionResult:
    """Poll one transaction and confirm only matching events and batch storage."""

    _attempt_authorization(attempt, user=user, token=token)
    record = attempt.transaction
    batch = attempt.batch

    if record.status == BlockchainTransaction.Status.REORGED:
        return BatchTransactionResult("needs_review", attempt, record)

    if batch.status == IssuanceBatch.Status.NEEDS_REVIEW:
        return BatchTransactionResult("needs_review", attempt, record)

    if record.status == BlockchainTransaction.Status.FAILED:
        return BatchTransactionResult("failed", attempt, record)

    if record.status not in {
        BlockchainTransaction.Status.SUBMITTED,
        BlockchainTransaction.Status.CONFIRMED,
    } or not record.transaction_hash:

        raise ValidationError("Esta tentativa ainda não tem uma transação enviada para consultar.")

    web3 = connect_to_rpc(record.network)

    try:
        if not _verify_transaction(attempt, record.transaction_hash):
            return BatchTransactionResult("pending", attempt, record)

    except ValidationError as error:
        _mark_batch_for_review(attempt, " ".join(error.messages))
        attempt.refresh_from_db()
        batch.refresh_from_db()
        return BatchTransactionResult("needs_review", attempt, record)

    required_event = {
        IssuanceBatchAttempt.Kind.CREATE: ("BatchCreated",),
        IssuanceBatchAttempt.Kind.APPROVE_AND_ISSUE: (
            "BatchApproved",
            "BatchIssuanceRecorded",
            "BatchCompleted",
            "TokensIssued",
        ),
        IssuanceBatchAttempt.Kind.CANCEL: ("BatchCanceled",),
    }[attempt.kind]

    try:
        with db_transaction.atomic():
            confirmed_record = confirm_transaction_from_chain(
                record.pk,
                event_handler=_make_batch_event_handler(attempt=attempt, web3=web3),
                required_event_names=required_event,
                additional_event_contracts=(batch.soja_coin,)
                if attempt.kind == IssuanceBatchAttempt.Kind.APPROVE_AND_ISSUE
                else (),
            )

            if confirmed_record is None:
                return BatchTransactionResult("pending", attempt, record)

            confirmed_record.refresh_from_db()
            attempt.refresh_from_db()
            batch.refresh_from_db()

            if confirmed_record.status == BlockchainTransaction.Status.FAILED:
                _restore_batch_after_revert(attempt)
                _mark_attempt_closed(attempt)

                return BatchTransactionResult("failed", attempt, confirmed_record)

            _mark_attempt_closed(attempt)

            if batch.status == IssuanceBatch.Status.NEEDS_REVIEW:
                return BatchTransactionResult("needs_review", attempt, confirmed_record)

            return BatchTransactionResult("confirmed", attempt, confirmed_record)

    except TransactionNotFound:

        return BatchTransactionResult("pending", attempt, record)

    except ValidationError as error:
        # Required event missing or an event/state mismatch after a successful receipt
        # is a review state. A missing receipt remains pending, not a failed action.
        try:
            chain_receipt = web3.eth.get_transaction_receipt(record.transaction_hash)
        except TransactionNotFound:
            return BatchTransactionResult("pending", attempt, record)

        if int(chain_receipt.get("status", 0)) == 1:
            with db_transaction.atomic():
                _mark_batch_for_review(attempt, " ".join(error.messages))

            attempt.refresh_from_db()
            batch.refresh_from_db()
            record.refresh_from_db()

            return BatchTransactionResult("needs_review", attempt, record)

        raise
