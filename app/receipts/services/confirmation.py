"""Verify atomic receipt events and reconcile confirmed transaction state."""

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
from blockchain.services.transaction_confirmation import (
    DecodedContractEvent,
    confirm_transaction_from_chain,
)
from companies.rules.role_access import require_receiving_access
from utils.identifiers import normalize_bytes32_hash, normalize_wallet_address

from .blockchain import (
    ReceiptCallConfirmation,
    _get_attempt,
    _mark_operation_needs_review,
    _read_deposit_at_block,
    _verify_chain_transaction,
    _event_address,
    _event_hash,
    _event_integer,
)
from ..models import Receipt, ReceiptBlockchainAttempt, ReceiptBlockchainOperation
from .constants import COMPLETE_RECEIPT_EVENTS


def _validate_receipt_events(
    *,
    attempt: ReceiptBlockchainAttempt,
    events: dict[str, DecodedContractEvent],
    contract: Contract,
) -> None:
    """Verify all five contract events and the final deposit state at one block."""

    operation = attempt.operation
    expected = attempt.expected_arguments
    ticket = expected["weighing_ticket"]
    if set(events) != set(COMPLETE_RECEIPT_EVENTS):
        return
    event_blocks = {event.block_number for event in events.values()}
    event_block_hashes = {event.block_hash.lower() for event in events.values()}
    event_transaction_hashes = {
        event.transaction_hash.lower() for event in events.values()
    }
    expected_transaction_hash = (attempt.transaction.transaction_hash or "").lower()
    if (
        len(event_blocks) != 1
        or len(event_block_hashes) != 1
        or event_transaction_hashes != {expected_transaction_hash}
    ):
        raise ValidationError(
            "Os eventos do recebimento completo não pertencem ao mesmo bloco e transação."
        )

    opened = events["LoadReceiptOpened"]
    confirmed = events["LoadReceiptConfirmed"]
    classified = events["ReceiptClassified"]
    invoice_linked = events["TaxInvoiceLinked"]
    invoice_pdf = events["TaxInvoicePdfRecorded"]
    deposit_id = _event_integer(opened, "depositId")
    block_number = opened.block_number
    net_weight_kg = (
        int(ticket["gross_weight_kg"])
        - int(ticket["tare_kg"])
        - int(ticket["moisture_deduction_kg"])
        - int(ticket["impurities_deduction_kg"])
        - int(ticket["damaged_grain_deduction_kg"])
        - int(ticket["other_deductions_kg"])
    )

    common_event_checks = (
        deposit_id > 0,
        _event_address(opened, "depositor") == operation.participant_address,
        _event_integer(opened, "unitId") == operation.unit_chain_id,
        _event_address(opened, "openBy") == attempt.sender_address,
        _event_hash(opened, "participationTermsHash") == operation.participant_terms_hash,
        _event_integer(confirmed, "depositId") == deposit_id,
        _event_integer(confirmed, "unitId") == operation.unit_chain_id,
        _event_address(confirmed, "depositor") == operation.participant_address,
        _event_address(confirmed, "responsibleParty") == attempt.sender_address,
        _event_integer(confirmed, "grossWeightKg") == int(ticket["gross_weight_kg"]),
        _event_integer(confirmed, "tareKg") == int(ticket["tare_kg"]),
        _event_integer(confirmed, "netWeightKg") == net_weight_kg,
        _event_hash(confirmed, "weighingTicketHash")
        == normalize_bytes32_hash(ticket["weighing_ticket_hash"]),
        _event_hash(confirmed, "reportHash") == normalize_bytes32_hash(ticket["report_hash"]),
        _event_integer(confirmed, "documentTimestamp") == int(ticket["timestamp"]),
        _event_integer(classified, "depositId") == deposit_id,
        _event_integer(classified, "moistureBps") == int(ticket["moisture_bps"]),
        _event_integer(classified, "impuritiesBps") == int(ticket["impurities_bps"]),
        _event_integer(classified, "damagedGrainBps") == int(ticket["damaged_grain_bps"]),
        _event_integer(classified, "moistureDeductionKg") == int(ticket["moisture_deduction_kg"]),
        _event_integer(classified, "impuritiesDeductionKg") == int(ticket["impurities_deduction_kg"]),
        _event_integer(classified, "damagedGrainDeductionKg") == int(ticket["damaged_grain_deduction_kg"]),
        _event_integer(classified, "otherDeductionsKg") == int(ticket["other_deductions_kg"]),
        _event_integer(invoice_linked, "depositId") == deposit_id,
        _event_integer(invoice_linked, "unitId") == operation.unit_chain_id,
        _event_hash(invoice_linked, "taxInvoiceKeyHash")
        == normalize_bytes32_hash(expected["tax_invoice_key_hash"]),
        _event_address(invoice_linked, "linkedBy") == attempt.sender_address,
        _event_integer(invoice_pdf, "depositId") == deposit_id,
        _event_hash(invoice_pdf, "pdfHash")
        == normalize_bytes32_hash(expected["tax_invoice_pdf_hash"]),
    )
    if not all(common_event_checks):
        raise ValidationError("Os eventos do recebimento divergem dos dados preparados na plataforma.")

    state = _read_deposit_at_block(
        contract=contract,
        deposit_id=deposit_id,
        block_number=block_number,
    )
    recorded_invoice_pdf_hash = normalize_bytes32_hash(
        Web3.to_hex(
            contract.functions.taxInvoicePdfHashByDeposit(deposit_id).call(
                block_identifier=block_number
            )
        )
    )
    ticket_is_used = bool(
        contract.functions.weighingTicketUsed(
            bytes.fromhex(ticket["weighing_ticket_hash"][2:])
        ).call(block_identifier=block_number)
    )
    if (
        normalize_wallet_address(str(state[0])) != operation.participant_address
        or normalize_bytes32_hash(Web3.to_hex(state[1]))
        != normalize_bytes32_hash(expected["tax_invoice_key_hash"])
        or int(state[2]) != operation.unit_chain_id
        or normalize_bytes32_hash(Web3.to_hex(state[3])) != operation.crop_year_bytes32
        or normalize_bytes32_hash(Web3.to_hex(state[4])) != operation.participant_terms_hash
        or not bool(state[6])
        or bool(state[8])
        or int(state[11]) != net_weight_kg
        or normalize_bytes32_hash(Web3.to_hex(state[13]))
        != normalize_bytes32_hash(ticket["weighing_ticket_hash"])
        or int(state[14]) != int(ticket["timestamp"])
        or not ticket_is_used
        or recorded_invoice_pdf_hash != normalize_bytes32_hash(expected["tax_invoice_pdf_hash"])
    ):
        raise ValidationError("O estado final do recebimento diverge dos documentos e da pesagem.")

    operation.deposit_id = deposit_id
    operation.status = ReceiptBlockchainOperation.Status.CONFIRMED
    operation.confirmed_at = timezone.now()
    operation.save(update_fields=("deposit_id", "status", "confirmed_at", "updated_at"))
    receipt = operation.receipt
    receipt.status = Receipt.Status.BLOCKCHAIN_CONFIRMED
    receipt.save(update_fields=("status", "updated_at"))
    from barter.services.own_unit import sync_confirmed_receipt_to_barter

    sync_confirmed_receipt_to_barter(receipt)


def _receipt_event_handler(
    *,
    attempt: ReceiptBlockchainAttempt,
    web3: Web3,
) -> Callable[[BlockchainTransaction, DecodedContractEvent], None]:
    """Collect and validate this transaction's full event set exactly once."""

    contract = bind_contract_to_web3(web3, attempt.operation.soja_coin)
    observed_events: dict[str, DecodedContractEvent] = {}

    def handle_event(
        transaction_record: BlockchainTransaction,
        event: DecodedContractEvent,
    ) -> None:
        """Apply the complete-receipt state transition after all events match."""

        if transaction_record.pk != attempt.transaction_id:
            raise ValidationError("O evento veio de outra tentativa de recebimento.")
        if event.event_name not in COMPLETE_RECEIPT_EVENTS:
            return
        if event.event_name in observed_events:
            raise ValidationError(f"A transação repetiu o evento {event.event_name}.")
        observed_events[event.event_name] = event
        _validate_receipt_events(
            attempt=attempt,
            events=observed_events,
            contract=contract,
        )

    return handle_event


def confirm_receipt_attempt(
    *,
    user: AbstractBaseUser,
    company_id: int,
    receipt_id: int,
    attempt_id: int,
) -> ReceiptCallConfirmation:
    """Confirm a submitted atomic receipt only after event and state checks pass."""

    attempt = _get_attempt(
        company_id=company_id,
        receipt_id=receipt_id,
        attempt_id=attempt_id,
    )
    require_receiving_access(user, company_id, attempt.operation.receipt.unit_id)
    record = attempt.transaction
    operation = attempt.operation
    if operation.status == ReceiptBlockchainOperation.Status.NEEDS_REVIEW:
        return ReceiptCallConfirmation("needs_review", attempt, record, operation.deposit_id)
    if record.status == BlockchainTransaction.Status.CONFIRMED:
        return ReceiptCallConfirmation("confirmed", attempt, record, operation.deposit_id)
    if record.status == BlockchainTransaction.Status.FAILED:
        return ReceiptCallConfirmation("failed", attempt, record, operation.deposit_id)
    if record.status != BlockchainTransaction.Status.SUBMITTED or not record.transaction_hash:
        raise ValidationError("A tentativa ainda não tem uma transação enviada para consultar.")

    web3 = connect_to_rpc(record.network)
    try:
        if not _verify_chain_transaction(
            attempt=attempt,
            transaction_hash=record.transaction_hash,
        ):
            return ReceiptCallConfirmation("pending", attempt, record, operation.deposit_id)
    except ValidationError as error:
        with db_transaction.atomic():
            _mark_operation_needs_review(attempt=attempt, reason=" ".join(error.messages))
            attempt.refresh_from_db()
            operation.refresh_from_db()
        return ReceiptCallConfirmation("needs_review", attempt, record, operation.deposit_id)

    try:
        with db_transaction.atomic():
            try:
                confirmed_record = confirm_transaction_from_chain(
                    record.pk,
                    event_handler=_receipt_event_handler(attempt=attempt, web3=web3),
                    required_event_names=COMPLETE_RECEIPT_EVENTS,
                )
            except ValidationError as error:
                try:
                    chain_receipt = web3.eth.get_transaction_receipt(record.transaction_hash)
                except TransactionNotFound:
                    return ReceiptCallConfirmation("pending", attempt, record, operation.deposit_id)
                if int(chain_receipt.get("status", 0)) == 1:
                    _mark_operation_needs_review(
                        attempt=attempt,
                        reason=" ".join(error.messages),
                    )
                    attempt.refresh_from_db()
                    operation.refresh_from_db()
                    record.refresh_from_db()
                    return ReceiptCallConfirmation(
                        "needs_review",
                        attempt,
                        record,
                        operation.deposit_id,
                    )
                raise
            if confirmed_record is None:
                return ReceiptCallConfirmation("pending", attempt, record, operation.deposit_id)
            attempt.refresh_from_db()
            confirmed_record.refresh_from_db()
            if confirmed_record.status == BlockchainTransaction.Status.FAILED:
                return ReceiptCallConfirmation(
                    "failed",
                    attempt,
                    confirmed_record,
                    operation.deposit_id,
                )
            operation.refresh_from_db()
            return ReceiptCallConfirmation(
                "confirmed",
                attempt,
                confirmed_record,
                operation.deposit_id,
            )
    except TransactionNotFound:
        return ReceiptCallConfirmation("pending", attempt, record, operation.deposit_id)


