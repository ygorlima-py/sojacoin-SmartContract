"""Boundary tests for receipt-to-blockchain argument and request preparation services."""

from __future__ import annotations

from unittest.mock import patch

from django.core.exceptions import ValidationError

from blockchain.models import BlockchainTransaction
from receipts.models import (
    Receipt,
    ReceiptBlockchainAttempt,
    ReceiptBlockchainOperation,
    ReceiptDocument,
    WeighingTicket,
)
from receipts.services.blockchain import mark_receipt_call_started
from receipts.services.preparation import (
    _complete_receipt_arguments,
    _duplicate_ticket_exists,
    prepare_receipt_call,
)
from blockchain.services.transactions import submit_transaction

from .base import OPERATOR_ADDRESS, uploaded_pdf
from .blockchain_base import ReceiptBlockchainServiceTestCase

TRANSACTION_HASH = "0x" + "ab" * 32


class ReceiptPreparationServiceTests(ReceiptBlockchainServiceTestCase):
    """Protect the prepared-call snapshot and its retry/recovery paths."""

    def test_prepare_receipt_call_persists_complete_snapshot_and_abi_arguments(self) -> None:
        """A valid receipt returns ready calldata and stores one immutable operation and attempt."""

        prepared, warnings = self.prepare_receipt()

        self.assertEqual(prepared.status, "ready")
        self.assertEqual(prepared.chain_id, self.network.chain_id)
        self.assertEqual(prepared.contract_address, self.soja_coin.address_normalized)
        self.assertEqual(prepared.transaction_data, "0x12345678")
        self.assertEqual(warnings, [])
        self.assertEqual(ReceiptBlockchainOperation.objects.filter(receipt=self.receipt).count(), 1)
        self.assertEqual(ReceiptBlockchainAttempt.objects.filter(operation=prepared.attempt.operation).count(), 1)
        self.assertEqual(prepared.attempt.expected_arguments["participant"], self.participant.wallet_address_normalized)
        self.assertEqual(prepared.attempt.expected_arguments["unit_id"], self.unit.chain_unit_id)
        self.assertEqual(prepared.attempt.expected_arguments["weighing_ticket"]["gross_weight_kg"], 32_000)
        self.assertEqual(prepared.attempt.transaction.status, BlockchainTransaction.Status.PREPARED)
        self.assertEqual(self.soja_contract.functions.registerCompleteReceipt.call_count, 1)

    def test_complete_receipt_argument_tuple_preserves_contract_field_order(self) -> None:
        """The Python snapshot and ABI tuple keep weights, classifications, hashes, and timestamp in order."""

        ticket = self.receipt.weighing_ticket
        invoice = self.receipt.tax_invoice
        weighing_hash = self.receipt.documents.get(
            kind="weighing_ticket"
        ).file_hash
        invoice_hash = invoice.document.file_hash

        arguments, weighing_tuple = _complete_receipt_arguments(
            receipt=self.receipt,
            ticket=ticket,
            invoice=invoice,
            weighing_pdf_hash=weighing_hash,
            invoice_pdf_hash=invoice_hash,
            terms_hash=self.terms.terms_hash,
        )

        self.assertEqual(
            weighing_tuple[:9],
            (32_000, 10_000, 1_350, 120, 200, 100, 50, 75, 25),
        )
        self.assertEqual(weighing_tuple[9], bytes.fromhex(weighing_hash[2:]))
        self.assertEqual(weighing_tuple[10], bytes.fromhex(ticket.report_hash[2:]))
        self.assertEqual(weighing_tuple[11], int(ticket.weighed_at.timestamp()))
        self.assertEqual(arguments["tax_invoice_key_hash"], invoice.access_key_hash)
        self.assertEqual(arguments["tax_invoice_pdf_hash"], invoice_hash)

    def test_prepare_is_idempotent_and_reports_recovery_and_submitted_states(self) -> None:
        """Repeated preparation reuses one attempt and reports ready, recover, then submitted accurately."""

        first, _ = self.prepare_receipt()
        repeated, _ = self.prepare_receipt()
        self.assertEqual(repeated.attempt.pk, first.attempt.pk)
        self.assertEqual(ReceiptBlockchainAttempt.objects.count(), 1)

        with patch(
            "receipts.services.blockchain._validate_call_context",
            return_value=self.valid_context,
        ):
            started = mark_receipt_call_started(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=first.attempt.pk,
                sender_address=OPERATOR_ADDRESS,
            )
        self.assertIsNotNone(started.submission_started_at)

        recovered, _ = self.prepare_receipt()
        self.assertEqual(recovered.status, "recover")
        submitted_record = submit_transaction(first.attempt.transaction, TRANSACTION_HASH)
        self.assertEqual(submitted_record.status, BlockchainTransaction.Status.SUBMITTED)

        submitted, _ = self.prepare_receipt()
        self.assertEqual(submitted.status, "submitted")
        self.assertEqual(submitted.attempt.pk, first.attempt.pk)
        self.assertEqual(ReceiptBlockchainAttempt.objects.count(), 1)

    def test_prepare_rejects_missing_receipt_network_and_terminal_receipt_state(self) -> None:
        """Unknown company scope, unregistered network, and confirmed receipts cannot be prepared."""

        with self.assertRaises(ValidationError):
            prepare_receipt_call(
                user=self.operator,
                company_id=self.company.pk + 1,
                receipt_id=self.receipt.pk,
                network_id=self.network.pk,
                sender_address=OPERATOR_ADDRESS,
            )
        with self.assertRaises(ValidationError):
            prepare_receipt_call(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                network_id=self.network.pk + 1,
                sender_address=OPERATOR_ADDRESS,
            )

        Receipt._base_manager.filter(pk=self.receipt.pk).update(
            status=Receipt.Status.BLOCKCHAIN_CONFIRMED
        )
        with self.assertRaises(ValidationError):
            prepare_receipt_call(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                network_id=self.network.pk,
                sender_address=OPERATOR_ADDRESS,
            )

    def test_prepare_rejects_duplicate_romaneio_and_already_used_chain_hash(self) -> None:
        """A company-level duplicate ticket or a ticket already consumed on-chain blocks preparation."""

        self.assertFalse(
            _duplicate_ticket_exists(
                receipt=self.receipt,
                weighing_hash=self.receipt.weighing_ticket.weighing_ticket_hash,
            )
        )
        with patch(
            "receipts.services.preparation._duplicate_ticket_exists",
            return_value=True,
        ):
            with self.assertRaises(ValidationError):
                self.prepare_receipt()

        self.soja_contract.functions.weighingTicketUsed.return_value.call.return_value = True
        with self.patch_preparation_context():
            with self.assertRaises(ValidationError):
                prepare_receipt_call(
                    user=self.operator,
                    company_id=self.company.pk,
                    receipt_id=self.receipt.pk,
                    network_id=self.network.pk,
                    sender_address=OPERATOR_ADDRESS,
                )

    def test_duplicate_ticket_query_detects_another_receipt_with_the_same_file_hash(self) -> None:
        """The local duplicate lookup finds another receipt in the company but excludes its own receipt."""

        self.create_complete_receipt(
            weighing_ticket_pdf=uploaded_pdf("reused-ticket.pdf")
        )

        self.assertTrue(
            _duplicate_ticket_exists(
                receipt=self.receipt,
                weighing_hash=self.receipt.weighing_ticket.weighing_ticket_hash,
            )
        )
        self.assertFalse(
            _duplicate_ticket_exists(
                receipt=self.receipt,
                weighing_hash="0x" + "ff" * 32,
            )
        )

    def test_prepare_rejects_source_document_hash_and_net_weight_mismatches(self) -> None:
        """Tampered PDF metadata or an inconsistent stored net weight cannot become calldata."""

        document = self.receipt.documents.get(kind="weighing_ticket")
        ReceiptDocument._base_manager.filter(pk=document.pk).update(file_hash="0x" + "99" * 32)
        with self.assertRaises(ValidationError):
            self.prepare_receipt()

        ReceiptDocument._base_manager.filter(pk=document.pk).update(file_hash=document.file_hash)
        WeighingTicket._base_manager.filter(pk=self.receipt.weighing_ticket.pk).update(
            net_weight_kg=1
        )
        with self.assertRaises(ValidationError):
            self.prepare_receipt()

    def test_prepare_rejects_snapshot_changes_after_an_attempt_exists(self) -> None:
        """A valid but changed weighing snapshot cannot reuse an earlier prepared wallet call."""

        first, _ = self.prepare_receipt()
        WeighingTicket._base_manager.filter(pk=self.receipt.weighing_ticket.pk).update(
            gross_weight_kg=33_000,
            net_weight_kg=22_750,
        )

        with self.assertRaises(ValidationError):
            self.prepare_receipt()
        first.attempt.refresh_from_db()
        self.assertEqual(first.attempt.transaction.status, BlockchainTransaction.Status.PREPARED)

    def test_prepare_rejects_future_weighing_time_against_latest_chain_block(self) -> None:
        """A weighing timestamp newer than the selected network's latest block is rejected."""

        self.web3.eth.get_block.return_value = {"timestamp": 1}
        with self.patch_preparation_context():
            with self.assertRaises(ValidationError):
                prepare_receipt_call(
                    user=self.operator,
                    company_id=self.company.pk,
                    receipt_id=self.receipt.pk,
                    network_id=self.network.pk,
                    sender_address=OPERATOR_ADDRESS,
                )

    def test_invoice_duplicates_return_two_non_blocking_warnings(self) -> None:
        """A repeated invoice key and PDF produce two warnings while receipt preparation remains successful."""

        self.create_complete_receipt(
            weighing_ticket_pdf=uploaded_pdf(
                "other-ticket.pdf",
                b"%PDF-1.7\nother ticket\n%%EOF\n",
            )
        )

        prepared, warnings = self.prepare_receipt()

        self.assertEqual(prepared.status, "ready")
        self.assertEqual(len(warnings), 2)

