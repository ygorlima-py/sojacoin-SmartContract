"""Boundary tests for receipt blockchain confirmation and event reconciliation services."""

from __future__ import annotations

from unittest.mock import Mock, patch

from django.core.exceptions import ValidationError
from django.utils import timezone
from web3.exceptions import TransactionNotFound

from blockchain.models import BlockchainTransaction
from blockchain.services.transaction_confirmation import DecodedContractEvent
from blockchain.services.transactions import fail_transaction, submit_transaction
from receipts.models import Receipt, ReceiptBlockchainOperation
from receipts.services.confirmation import (
    _receipt_event_handler,
    _validate_receipt_events,
    confirm_receipt_attempt,
)

from .base import OPERATOR_ADDRESS
from .blockchain_base import ReceiptBlockchainServiceTestCase

TRANSACTION_HASH = "0x" + "ab" * 32
BLOCK_HASH = "0x" + "cd" * 32


class ReceiptConfirmationServiceTests(ReceiptBlockchainServiceTestCase):
    """Exercise event evidence validation and confirmation status outputs."""

    def submitted_attempt(self):
        """Create a submitted attempt using the receipt's normal preparation lifecycle."""

        prepared, _ = self.prepare_receipt()
        with patch(
            "receipts.services.blockchain._validate_call_context",
            return_value=self.valid_context,
        ):
            from receipts.services.blockchain import mark_receipt_call_started

            mark_receipt_call_started(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=prepared.attempt.pk,
                sender_address=OPERATOR_ADDRESS,
            )
        submit_transaction(prepared.attempt.transaction, TRANSACTION_HASH)
        prepared.attempt.refresh_from_db()
        return prepared.attempt

    def event(self, name: str, args: dict[str, object], *, index: int = 0, **overrides):
        """Build one decoded event for a submitted receipt transaction."""

        values = {
            "event_name": name,
            "transaction_hash": TRANSACTION_HASH,
            "log_index": index,
            "block_number": 100,
            "block_hash": BLOCK_HASH,
            "args": args,
        }
        values.update(overrides)
        return DecodedContractEvent(**values)

    def valid_event_set(self, attempt):
        """Return the five contract events matching the immutable receipt snapshot."""

        operation = attempt.operation
        expected = attempt.expected_arguments
        ticket = expected["weighing_ticket"]
        deposit_id = 71
        common = {"block_number": 100, "block_hash": BLOCK_HASH}
        return {
            "LoadReceiptOpened": self.event(
                "LoadReceiptOpened",
                {
                    "depositId": deposit_id,
                    "depositor": operation.participant_address,
                    "unitId": operation.unit_chain_id,
                    "openBy": attempt.sender_address,
                    "participationTermsHash": bytes.fromhex(
                        operation.participant_terms_hash[2:]
                    ),
                },
                index=0,
                **common,
            ),
            "LoadReceiptConfirmed": self.event(
                "LoadReceiptConfirmed",
                {
                    "depositId": deposit_id,
                    "unitId": operation.unit_chain_id,
                    "depositor": operation.participant_address,
                    "responsibleParty": attempt.sender_address,
                    "grossWeightKg": ticket["gross_weight_kg"],
                    "tareKg": ticket["tare_kg"],
                    "netWeightKg": 21_750,
                    "weighingTicketHash": bytes.fromhex(
                        ticket["weighing_ticket_hash"][2:]
                    ),
                    "reportHash": bytes.fromhex(ticket["report_hash"][2:]),
                    "documentTimestamp": ticket["timestamp"],
                },
                index=1,
                **common,
            ),
            "ReceiptClassified": self.event(
                "ReceiptClassified",
                {
                    "depositId": deposit_id,
                    "moistureBps": ticket["moisture_bps"],
                    "impuritiesBps": ticket["impurities_bps"],
                    "damagedGrainBps": ticket["damaged_grain_bps"],
                    "moistureDeductionKg": ticket["moisture_deduction_kg"],
                    "impuritiesDeductionKg": ticket["impurities_deduction_kg"],
                    "damagedGrainDeductionKg": ticket["damaged_grain_deduction_kg"],
                    "otherDeductionsKg": ticket["other_deductions_kg"],
                },
                index=2,
                **common,
            ),
            "TaxInvoiceLinked": self.event(
                "TaxInvoiceLinked",
                {
                    "depositId": deposit_id,
                    "unitId": operation.unit_chain_id,
                    "taxInvoiceKeyHash": bytes.fromhex(
                        expected["tax_invoice_key_hash"][2:]
                    ),
                    "linkedBy": attempt.sender_address,
                },
                index=3,
                **common,
            ),
            "TaxInvoicePdfRecorded": self.event(
                "TaxInvoicePdfRecorded",
                {
                    "depositId": deposit_id,
                    "pdfHash": bytes.fromhex(
                        expected["tax_invoice_pdf_hash"][2:]
                    ),
                },
                index=4,
                **common,
            ),
        }

    def valid_contract(self, attempt):
        """Build contract read results matching the expected deposit at its event block."""

        expected = attempt.expected_arguments
        ticket = expected["weighing_ticket"]
        state = [
            attempt.operation.participant_address,
            bytes.fromhex(expected["tax_invoice_key_hash"][2:]),
            attempt.operation.unit_chain_id,
            bytes.fromhex(attempt.operation.crop_year_bytes32[2:]),
            bytes.fromhex(attempt.operation.participant_terms_hash[2:]),
            0,
            True,
            0,
            False,
            0,
            0,
            21_750,
            0,
            bytes.fromhex(ticket["weighing_ticket_hash"][2:]),
            ticket["timestamp"],
        ]
        contract = Mock()
        contract.functions.deposits.return_value.call.return_value = state
        contract.functions.taxInvoicePdfHashByDeposit.return_value.call.return_value = bytes.fromhex(
            expected["tax_invoice_pdf_hash"][2:]
        )
        contract.functions.weighingTicketUsed.return_value.call.return_value = True
        return contract

    def test_valid_five_event_set_and_block_state_confirm_receipt(self) -> None:
        """Matching events and final contract state set the deposit ID and confirm the local receipt."""

        attempt = self.submitted_attempt()

        _validate_receipt_events(
            attempt=attempt,
            events=self.valid_event_set(attempt),
            contract=self.valid_contract(attempt),
        )

        attempt.operation.refresh_from_db()
        self.receipt.refresh_from_db()
        self.assertEqual(attempt.operation.status, ReceiptBlockchainOperation.Status.CONFIRMED)
        self.assertEqual(attempt.operation.deposit_id, 71)
        self.assertIsNotNone(attempt.operation.confirmed_at)
        self.assertEqual(self.receipt.status, Receipt.Status.BLOCKCHAIN_CONFIRMED)

    def test_event_set_rejects_different_block_hash_or_transaction(self) -> None:
        """All five receipt events must identify the same block and submitted transaction."""

        attempt = self.submitted_attempt()
        valid_events = self.valid_event_set(attempt)

        different_block = dict(valid_events)
        different_block["TaxInvoicePdfRecorded"] = self.event(
            "TaxInvoicePdfRecorded",
            valid_events["TaxInvoicePdfRecorded"].args,
            index=4,
            block_hash="0x" + "ee" * 32,
        )
        with self.assertRaises(ValidationError):
            _validate_receipt_events(
                attempt=attempt,
                events=different_block,
                contract=self.valid_contract(attempt),
            )

        different_transaction = dict(valid_events)
        different_transaction["TaxInvoicePdfRecorded"] = self.event(
            "TaxInvoicePdfRecorded",
            valid_events["TaxInvoicePdfRecorded"].args,
            index=4,
            transaction_hash="0x" + "ef" * 32,
        )
        with self.assertRaises(ValidationError):
            _validate_receipt_events(
                attempt=attempt,
                events=different_transaction,
                contract=self.valid_contract(attempt),
            )

    def test_incomplete_event_set_stays_unconfirmed_and_mismatched_values_fail(self) -> None:
        """Partial event groups cannot confirm, and a complete group with altered data fails validation."""

        attempt = self.submitted_attempt()
        events = self.valid_event_set(attempt)
        _validate_receipt_events(
            attempt=attempt,
            events={name: event for name, event in events.items() if name != "TaxInvoiceLinked"},
            contract=self.valid_contract(attempt),
        )
        attempt.operation.refresh_from_db()
        self.assertEqual(attempt.operation.status, ReceiptBlockchainOperation.Status.IN_PROGRESS)

        altered = dict(events)
        changed_args = dict(altered["LoadReceiptConfirmed"].args)
        changed_args["grossWeightKg"] += 1
        altered["LoadReceiptConfirmed"] = self.event(
            "LoadReceiptConfirmed",
            changed_args,
            index=1,
        )
        with self.assertRaises(ValidationError):
            _validate_receipt_events(
                attempt=attempt,
                events=altered,
                contract=self.valid_contract(attempt),
            )

    def test_event_set_rejects_final_chain_state_that_disagrees(self) -> None:
        """Even matching logs cannot confirm a receipt if its state at that block is inconsistent."""

        attempt = self.submitted_attempt()
        contract = self.valid_contract(attempt)
        bad_state = list(contract.functions.deposits.return_value.call.return_value)
        bad_state[11] = 1
        contract.functions.deposits.return_value.call.return_value = bad_state

        with self.assertRaises(ValidationError):
            _validate_receipt_events(
                attempt=attempt,
                events=self.valid_event_set(attempt),
                contract=contract,
            )

        attempt.operation.refresh_from_db()
        self.assertEqual(attempt.operation.status, ReceiptBlockchainOperation.Status.IN_PROGRESS)

    def test_event_handler_rejects_wrong_transaction_and_duplicate_event(self) -> None:
        """The receipt callback ignores unrelated event names but rejects foreign or repeated required events."""

        attempt = self.submitted_attempt()
        with patch("receipts.services.confirmation.bind_contract_to_web3") as bind:
            handler = _receipt_event_handler(attempt=attempt, web3=Mock())
        bind.assert_called_once()

        opened = self.event("LoadReceiptOpened", {})
        with self.assertRaises(ValidationError):
            handler(Mock(pk=attempt.transaction_id + 1), opened)

        transaction_record = attempt.transaction
        handler(transaction_record, self.event("UnrelatedEvent", {}))
        handler(transaction_record, opened)
        with self.assertRaises(ValidationError):
            handler(transaction_record, opened)

    def test_confirmation_returns_pending_for_unknown_transaction_or_receipt(self) -> None:
        """An unknown transaction or a transaction without a mined receipt remains pending."""

        attempt = self.submitted_attempt()
        rpc = Mock()
        with (
            patch("receipts.services.confirmation.connect_to_rpc", return_value=rpc),
            patch("receipts.services.confirmation._verify_chain_transaction", return_value=False),
        ):
            pending_before_node_knows_tx = confirm_receipt_attempt(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=attempt.pk,
            )
        self.assertEqual(pending_before_node_knows_tx.status, "pending")

        with (
            patch("receipts.services.confirmation.connect_to_rpc", return_value=rpc),
            patch("receipts.services.confirmation._verify_chain_transaction", return_value=True),
            patch(
                "receipts.services.confirmation.confirm_transaction_from_chain",
                return_value=None,
            ),
        ):
            pending_without_receipt = confirm_receipt_attempt(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=attempt.pk,
            )
        self.assertEqual(pending_without_receipt.status, "pending")

    def test_confirmation_returns_failed_and_needs_review_terminal_states(self) -> None:
        """Failed transactions return failed, while an operation already flagged for review stays there."""

        attempt = self.submitted_attempt()
        fail_transaction(attempt.transaction, "simulated chain revert")
        failed = confirm_receipt_attempt(
            user=self.operator,
            company_id=self.company.pk,
            receipt_id=self.receipt.pk,
            attempt_id=attempt.pk,
        )
        self.assertEqual(failed.status, "failed")

        # A separate attempt is not needed: an explicit review state takes precedence over transaction state.
        operation = attempt.operation
        operation.status = ReceiptBlockchainOperation.Status.NEEDS_REVIEW
        operation.save(update_fields=("status", "updated_at"))
        review = confirm_receipt_attempt(
            user=self.operator,
            company_id=self.company.pk,
            receipt_id=self.receipt.pk,
            attempt_id=attempt.pk,
        )
        self.assertEqual(review.status, "needs_review")

    def test_unsubmitted_attempt_is_rejected_and_wrong_chain_evidence_marks_review(self) -> None:
        """Prepared attempts cannot be polled, and mismatched transaction evidence closes into review state."""

        prepared, _ = self.prepare_receipt()
        with self.assertRaises(ValidationError):
            confirm_receipt_attempt(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=prepared.attempt.pk,
            )

        attempt = self.submitted_attempt()
        with (
            patch("receipts.services.confirmation.connect_to_rpc", return_value=Mock()),
            patch(
                "receipts.services.confirmation._verify_chain_transaction",
                side_effect=ValidationError("wrong sender"),
            ),
        ):
            review = confirm_receipt_attempt(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=attempt.pk,
            )

        attempt.refresh_from_db()
        attempt.operation.refresh_from_db()
        self.receipt.refresh_from_db()
        self.assertEqual(review.status, "needs_review")
        self.assertFalse(attempt.is_open)
        self.assertEqual(attempt.operation.status, ReceiptBlockchainOperation.Status.NEEDS_REVIEW)
        self.assertEqual(self.receipt.status, Receipt.Status.NEEDS_REVIEW)
        self.assertEqual(attempt.transaction.error_message, "wrong sender")

    def test_confirmation_malformed_successful_receipt_is_marked_for_review(self) -> None:
        """Malformed events from a successful mined transaction are retained as a review case."""

        attempt = self.submitted_attempt()
        rpc = Mock()
        rpc.eth.get_transaction_receipt.return_value = {"status": 1}
        with (
            patch("receipts.services.confirmation.connect_to_rpc", return_value=rpc),
            patch("receipts.services.confirmation._verify_chain_transaction", return_value=True),
            patch(
                "receipts.services.confirmation.confirm_transaction_from_chain",
                side_effect=ValidationError("missing receipt events"),
            ),
        ):
            result = confirm_receipt_attempt(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=attempt.pk,
            )

        self.assertEqual(result.status, "needs_review")
        attempt.refresh_from_db()
        self.assertFalse(attempt.is_open)

    def test_confirmation_maps_transaction_not_found_to_pending(self) -> None:
        """A transaction receipt disappearing between RPC reads is treated as pending, not as a failed receipt."""

        attempt = self.submitted_attempt()
        with (
            patch("receipts.services.confirmation.connect_to_rpc", return_value=Mock()),
            patch("receipts.services.confirmation._verify_chain_transaction", return_value=True),
            patch(
                "receipts.services.confirmation.confirm_transaction_from_chain",
                side_effect=TransactionNotFound("not mined"),
            ),
        ):
            result = confirm_receipt_attempt(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=attempt.pk,
            )

        self.assertEqual(result.status, "pending")

