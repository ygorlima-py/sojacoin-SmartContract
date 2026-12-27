"""Boundary tests for receipt draft persistence, replacement, and deletion services."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.storage import default_storage
from django.utils import timezone
from web3 import Web3

from receipts.models import (
    Receipt,
    ReceiptBlockchainOperation,
    ReceiptDocument,
    TaxInvoice,
    WeighingTicket,
)
from receipts.services.drafts import (
    DraftInvoiceData,
    DraftWeighingData,
    ReceiptDraftData,
    delete_receipt_draft,
    invoice_duplicate_warnings,
    save_receipt_draft,
)

from .base import INVOICE_ACCESS_KEY, ReceiptServiceTestCase, uploaded_pdf


class ReceiptDraftServiceTests(ReceiptServiceTestCase):
    """Verify optional document groups and safe draft transitions."""

    def draft_data(
        self,
        *,
        weighing: DraftWeighingData | None = None,
        invoice: DraftInvoiceData | None = None,
        **overrides: object,
    ) -> ReceiptDraftData:
        """Build identity data and optionally complete weighing or invoice groups."""

        values: dict[str, object] = {
            "participant_id": self.participant.pk,
            "unit_id": self.unit.pk,
            "crop_year": "2026/2027",
            "weighing": weighing,
            "invoice": invoice,
        }
        values.update(overrides)
        return ReceiptDraftData(**values)

    def weighing_data(
        self,
        *,
        classification_report_pdf=None,
        weighing_ticket_pdf=None,
        **overrides: object,
    ) -> DraftWeighingData:
        """Build a valid weighing group with independent uploaded PDF objects."""

        values: dict[str, object] = {
            "gross_weight_kg": 32_000,
            "tare_weight_kg": 10_000,
            "moisture_percent": Decimal("13.50"),
            "moisture_deduction_kg": 100,
            "impurities_percent": Decimal("1.20"),
            "impurities_deduction_kg": 50,
            "damaged_grain_percent": Decimal("2.00"),
            "damaged_grain_deduction_kg": 75,
            "other_deductions_kg": 25,
            "weighed_at": timezone.now() - timedelta(hours=1),
            "weighing_ticket_pdf": weighing_ticket_pdf or uploaded_pdf("ticket.pdf"),
            "classification_report_pdf": classification_report_pdf,
        }
        values.update(overrides)
        return DraftWeighingData(**values)

    def invoice_data(
        self,
        *,
        access_key: str = INVOICE_ACCESS_KEY,
        pdf=None,
    ) -> DraftInvoiceData:
        """Build a complete invoice group while allowing invalid boundary inputs."""

        return DraftInvoiceData(
            access_key=access_key,
            pdf=pdf if pdf is not None else uploaded_pdf("invoice.pdf"),
        )

    def test_create_identity_only_draft_without_document_groups(self) -> None:
        """A draft may begin with identity fields alone and has no ticket, invoice, or PDFs."""

        receipt = save_receipt_draft(
            user=self.operator,
            company_id=self.company.pk,
            data=self.draft_data(),
        )

        self.assertEqual(receipt.status, Receipt.Status.DRAFT)
        self.assertEqual(receipt.participant_id, self.participant.pk)
        self.assertEqual(receipt.unit_id, self.unit.pk)
        self.assertFalse(receipt.documents.exists())
        self.assertFalse(WeighingTicket.objects.filter(receipt=receipt).exists())
        self.assertFalse(TaxInvoice.objects.filter(receipt=receipt).exists())

    def test_create_draft_with_weighing_only_or_invoice_only(self) -> None:
        """Either complete document group can be saved independently while the other remains absent."""

        weighing_receipt = save_receipt_draft(
            user=self.operator,
            company_id=self.company.pk,
            data=self.draft_data(weighing=self.weighing_data()),
        )
        invoice_receipt = save_receipt_draft(
            user=self.operator,
            company_id=self.company.pk,
            data=self.draft_data(invoice=self.invoice_data()),
        )

        self.assertTrue(hasattr(weighing_receipt, "weighing_ticket"))
        self.assertFalse(hasattr(weighing_receipt, "tax_invoice"))
        self.assertTrue(hasattr(invoice_receipt, "tax_invoice"))
        self.assertFalse(hasattr(invoice_receipt, "weighing_ticket"))

    def test_create_complete_draft_calculates_net_weight_and_keccak_hashes(self) -> None:
        """Supplying both groups stores their values and hashes without advancing draft status."""

        ticket_pdf = b"%PDF-1.7\nticket draft content\n%%EOF\n"
        invoice_pdf = b"%PDF-1.7\ninvoice draft content\n%%EOF\n"
        receipt = save_receipt_draft(
            user=self.operator,
            company_id=self.company.pk,
            data=self.draft_data(
                weighing=self.weighing_data(
                    weighing_ticket_pdf=uploaded_pdf("ticket.pdf", ticket_pdf)
                ),
                invoice=self.invoice_data(pdf=uploaded_pdf("invoice.pdf", invoice_pdf)),
            ),
        )

        self.assertEqual(receipt.status, Receipt.Status.DRAFT)
        self.assertEqual(receipt.weighing_ticket.net_weight_kg, 21_750)
        self.assertEqual(
            receipt.weighing_ticket.weighing_ticket_hash,
            Web3.to_hex(Web3.keccak(primitive=ticket_pdf)).lower(),
        )
        self.assertEqual(
            receipt.tax_invoice.access_key_hash,
            Web3.to_hex(Web3.keccak(text=INVOICE_ACCESS_KEY)).lower(),
        )
        self.assertEqual(
            receipt.tax_invoice.document.file_hash,
            Web3.to_hex(Web3.keccak(primitive=invoice_pdf)).lower(),
        )

    def test_update_omitted_groups_preserves_existing_values_and_documents(self) -> None:
        """An identity-only edit preserves both previously saved document groups byte-for-byte."""

        receipt = save_receipt_draft(
            user=self.operator,
            company_id=self.company.pk,
            data=self.draft_data(
                weighing=self.weighing_data(
                    classification_report_pdf=uploaded_pdf("report.pdf")
                ),
                invoice=self.invoice_data(),
            ),
        )
        document_state = {
            document.kind: (document.pdf_file.name, document.file_hash)
            for document in receipt.documents.all()
        }
        old_net_weight = receipt.weighing_ticket.net_weight_kg

        updated = save_receipt_draft(
            user=self.operator,
            company_id=self.company.pk,
            receipt_id=receipt.pk,
            data=self.draft_data(crop_year="2027/2028"),
        )

        self.assertEqual(updated.crop_year, "2027/2028")
        self.assertEqual(updated.weighing_ticket.net_weight_kg, old_net_weight)
        self.assertEqual(
            {
                document.kind: (document.pdf_file.name, document.file_hash)
                for document in updated.documents.all()
            },
            document_state,
        )
        self.assertEqual(updated.tax_invoice.access_key, INVOICE_ACCESS_KEY)

    def test_update_replaces_invoice_and_retains_omitted_classification_report(self) -> None:
        """Replacing invoice and ticket files updates their hashes while an omitted report stays linked."""

        receipt = save_receipt_draft(
            user=self.operator,
            company_id=self.company.pk,
            data=self.draft_data(
                weighing=self.weighing_data(
                    classification_report_pdf=uploaded_pdf("report.pdf")
                ),
                invoice=self.invoice_data(),
            ),
        )
        old_report = receipt.documents.get(
            kind=ReceiptDocument.Kind.CLASSIFICATION_REPORT
        )
        new_ticket_pdf = b"%PDF-1.7\nupdated ticket\n%%EOF\n"
        new_invoice_pdf = b"%PDF-1.7\nupdated invoice\n%%EOF\n"

        with self.captureOnCommitCallbacks(execute=True):
            updated = save_receipt_draft(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=receipt.pk,
                data=self.draft_data(
                    weighing=self.weighing_data(
                        weighing_ticket_pdf=uploaded_pdf("new-ticket.pdf", new_ticket_pdf)
                    ),
                    invoice=self.invoice_data(
                        access_key="1" * 44,
                        pdf=uploaded_pdf("new-invoice.pdf", new_invoice_pdf),
                    ),
                ),
            )

        self.assertEqual(updated.weighing_ticket.report_hash, old_report.file_hash)
        self.assertTrue(updated.documents.filter(pk=old_report.pk).exists())
        self.assertEqual(
            updated.weighing_ticket.weighing_ticket_hash,
            Web3.to_hex(Web3.keccak(primitive=new_ticket_pdf)).lower(),
        )
        self.assertEqual(
            updated.tax_invoice.document.file_hash,
            Web3.to_hex(Web3.keccak(primitive=new_invoice_pdf)).lower(),
        )
        self.assertEqual(updated.tax_invoice.access_key, "1" * 44)

    def test_update_with_missing_or_non_draft_receipt_is_rejected(self) -> None:
        """Only an existing draft in the same company can be updated."""

        data = self.draft_data()
        with self.assertRaises(ValidationError):
            save_receipt_draft(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=999_999,
                data=data,
            )

        ready_receipt = self.create_complete_receipt()
        with self.assertRaises(ValidationError):
            save_receipt_draft(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=ready_receipt.pk,
                data=data,
            )

    def test_update_and_delete_reject_a_receipt_with_a_blockchain_operation(self) -> None:
        """A pinned blockchain operation makes the draft immutable and undeletable."""

        receipt = save_receipt_draft(
            user=self.operator,
            company_id=self.company.pk,
            data=self.draft_data(),
        )
        with patch("receipts.services.drafts.ReceiptBlockchainOperation.objects.filter") as query:
            query.return_value.exists.return_value = True
            with self.assertRaises(ValidationError):
                save_receipt_draft(
                    user=self.operator,
                    company_id=self.company.pk,
                    receipt_id=receipt.pk,
                    data=self.draft_data(crop_year="2027/2028"),
                )
            with self.assertRaises(ValidationError):
                delete_receipt_draft(
                    user=self.operator,
                    company_id=self.company.pk,
                    receipt_id=receipt.pk,
                )

    def test_reject_incomplete_weighing_invoice_and_invalid_identity_inputs(self) -> None:
        """Invalid crop year, partial invoice data, key, weight, percentage, and date never create drafts."""

        invalid_inputs = (
            self.draft_data(crop_year="  "),
            self.draft_data(
                invoice=DraftInvoiceData(access_key=INVOICE_ACCESS_KEY, pdf=None)
            ),
            self.draft_data(invoice=self.invoice_data(access_key="1" * 43)),
            self.draft_data(weighing=self.weighing_data(gross_weight_kg=10_000)),
            self.draft_data(weighing=self.weighing_data(moisture_percent=Decimal("100.01"))),
            self.draft_data(
                weighing=self.weighing_data(
                    weighed_at=timezone.make_naive(timezone.now())
                )
            ),
            self.draft_data(
                weighing=self.weighing_data(
                    weighed_at=timezone.now() + timedelta(minutes=1)
                )
            ),
        )
        for data in invalid_inputs:
            with self.subTest(data=data):
                with self.assertRaises(ValidationError):
                    save_receipt_draft(
                        user=self.operator,
                        company_id=self.company.pk,
                        data=data,
                    )
        self.assertFalse(Receipt.objects.exists())

    def test_draft_rejects_fractional_and_boolean_whole_kg_fields(self) -> None:
        """Draft weighing input must not accept fractional or boolean values for contract integer fields."""

        cases = (
            self.draft_data(
                weighing=self.weighing_data(gross_weight_kg=32_000.5)
            ),
            self.draft_data(
                weighing=self.weighing_data(other_deductions_kg=True)
            ),
        )
        for data in cases:
            with self.subTest(data=data):
                with self.assertRaises(ValidationError):
                    save_receipt_draft(
                        user=self.operator,
                        company_id=self.company.pk,
                        data=data,
                    )

    def test_draft_save_rejects_missing_receiving_authorization(self) -> None:
        """The service rejects an operator whose receiving role has been revoked."""

        self.membership.roles.filter(role="receiving").update(active=False)

        with self.assertRaises(PermissionDenied):
            save_receipt_draft(
                user=self.operator,
                company_id=self.company.pk,
                data=self.draft_data(),
            )

    def test_draft_save_allows_warehouse_without_chain_id_and_rejects_non_warehouse(self) -> None:
        """Drafts work for warehouse units without on-chain registration and reject regular branches."""

        self.unit.chain_unit_id = None
        self.unit.save(update_fields=("chain_unit_id",))
        draft = save_receipt_draft(
            user=self.operator,
            company_id=self.company.pk,
            data=self.draft_data(),
        )
        self.assertEqual(draft.status, Receipt.Status.DRAFT)

        self.unit.is_warehouse = False
        self.unit.save(update_fields=("is_warehouse",))
        with self.assertRaises(ValidationError):
            save_receipt_draft(
                user=self.operator,
                company_id=self.company.pk,
                data=self.draft_data(),
            )

    def test_failed_draft_write_rolls_back_rows_and_removes_new_storage_files(self) -> None:
        """A database failure after PDF writes leaves no draft rows or newly stored private files."""

        from receipts.services import drafts

        original_store = drafts.store_receipt_document
        stored_names: list[str] = []

        def record_stored_file(**kwargs):
            document = original_store(**kwargs)
            stored_names.append(document.pdf_file.name)
            return document

        with (
            patch(
                "receipts.services.drafts.store_receipt_document",
                side_effect=record_stored_file,
            ),
            patch(
                "receipts.services.drafts.TaxInvoice.objects.create",
                side_effect=ValidationError("simulated database failure"),
            ),
        ):
            with self.assertRaises(ValidationError):
                save_receipt_draft(
                    user=self.operator,
                    company_id=self.company.pk,
                    data=self.draft_data(
                        weighing=self.weighing_data(),
                        invoice=self.invoice_data(),
                    ),
                )

        self.assertFalse(Receipt.objects.exists())
        self.assertFalse(ReceiptDocument.objects.exists())
        self.assertTrue(stored_names)
        self.assertTrue(all(not default_storage.exists(name) for name in stored_names))

    def test_delete_draft_removes_its_records_and_private_files_after_commit(self) -> None:
        """Deleting a draft removes related rows and schedules all document files for cleanup."""

        receipt = save_receipt_draft(
            user=self.operator,
            company_id=self.company.pk,
            data=self.draft_data(
                weighing=self.weighing_data(),
                invoice=self.invoice_data(),
            ),
        )
        stored_names = [document.pdf_file.name for document in receipt.documents.all()]

        with self.captureOnCommitCallbacks(execute=True):
            result = delete_receipt_draft(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=receipt.pk,
            )

        self.assertIsNone(result)
        self.assertFalse(Receipt.objects.filter(pk=receipt.pk).exists())
        self.assertFalse(ReceiptDocument.objects.filter(receipt_id=receipt.pk).exists())
        self.assertTrue(all(not default_storage.exists(name) for name in stored_names))

    def test_delete_rejects_missing_or_non_draft_receipt(self) -> None:
        """Deletion returns a validation error for an unknown receipt or a completed receipt."""

        with self.assertRaises(ValidationError):
            delete_receipt_draft(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=999_999,
            )

        receipt = self.create_complete_receipt()
        with self.assertRaises(ValidationError):
            delete_receipt_draft(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=receipt.pk,
            )

    def test_invoice_duplicate_warnings_report_key_and_pdf_separately(self) -> None:
        """The service reports key and PDF duplicates separately and excludes the current receipt."""

        existing = self.create_complete_receipt()
        key_hash = existing.tax_invoice.access_key_hash
        pdf_hash = existing.tax_invoice.document.file_hash

        self.assertEqual(
            len(
                invoice_duplicate_warnings(
                    company_id=self.company.pk,
                    access_key_hash=key_hash,
                    invoice_pdf_hash=pdf_hash,
                )
            ),
            2,
        )
        self.assertEqual(
            invoice_duplicate_warnings(
                company_id=self.company.pk,
                access_key_hash=key_hash,
                invoice_pdf_hash=pdf_hash,
                exclude_receipt_id=existing.pk,
            ),
            [],
        )

        different_pdf_hash = Web3.to_hex(
            Web3.keccak(primitive=b"%PDF-1.7\ndifferent invoice\n%%EOF")
        ).lower()
        key_only = invoice_duplicate_warnings(
            company_id=self.company.pk,
            access_key_hash=key_hash,
            invoice_pdf_hash=different_pdf_hash,
        )
        self.assertEqual(len(key_only), 1)

        second = self.create_complete_receipt(
            invoice_access_key="1" * 44,
            invoice_pdf=uploaded_pdf("same-pdf-different-key.pdf"),
        )
        pdf_only = invoice_duplicate_warnings(
            company_id=self.company.pk,
            access_key_hash=Web3.to_hex(Web3.keccak(text="1" * 44)).lower(),
            invoice_pdf_hash=pdf_hash,
            exclude_receipt_id=second.pk,
        )
        self.assertEqual(len(pdf_only), 1)
