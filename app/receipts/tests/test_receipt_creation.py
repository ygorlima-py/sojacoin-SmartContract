"""Boundary tests for complete receipt creation and editing services."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.storage import default_storage
from django.urls import reverse
from django.utils import timezone
from web3 import Web3

from companies.models import Company, Unit
from participants.models import Participant
from receipts.models import Receipt, ReceiptDocument, TaxInvoice, WeighingTicket
from receipts.services.offchain import confirm_receipt_offchain
from receipts.services.receipt_creation import (
    percentage_to_basis_points,
    save_complete_receipt,
)

from .base import INVOICE_ACCESS_KEY, ReceiptServiceTestCase, uploaded_pdf


class PercentageConversionTests(ReceiptServiceTestCase):
    """Protect exact decimal percentage conversion at service boundaries."""

    def test_percentages_convert_to_hundredths_without_float_rounding(self) -> None:
        """Zero, maximum, and two-decimal percentages map exactly to basis points."""

        examples = (
            (Decimal("0"), 0),
            (Decimal("100"), 10_000),
            (Decimal("15.50"), 1_550),
            ("12.34", 1_234),
        )
        for value, expected in examples:
            with self.subTest(value=value):
                self.assertEqual(percentage_to_basis_points(value), expected)

    def test_percentage_conversion_rejects_non_finite_out_of_range_and_excess_precision(self) -> None:
        """Negative, over-100, non-finite, malformed, and over-precision values fail validation."""

        values = (
            Decimal("-0.01"),
            Decimal("100.01"),
            Decimal("1.001"),
            Decimal("NaN"),
            Decimal("Infinity"),
            "not-a-number",
        )
        for value in values:
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    percentage_to_basis_points(value)


class CompleteReceiptServiceTests(ReceiptServiceTestCase):
    """Exercise complete-receipt creation and editable-state rules."""

    def test_create_persists_normalized_identity_weights_hashes_and_documents(self) -> None:
        """A valid input returns a ready receipt with exact net weight, key hash, and PDF hashes."""

        receipt = save_complete_receipt(
            **self.complete_receipt_kwargs(
                crop_year=" 2026/2027 ",
                invoice_access_key=f" {INVOICE_ACCESS_KEY} ",
            )
        )

        self.assertEqual(receipt.status, Receipt.Status.READY_FOR_BLOCKCHAIN)
        self.assertEqual(receipt.crop_year, "2026/2027")
        self.assertEqual(receipt.crop_year_bytes32, "0x" + "323032362f32303237".ljust(64, "0"))
        ticket = receipt.weighing_ticket
        self.assertEqual(ticket.net_weight_kg, 21_750)
        self.assertEqual(ticket.moisture_bps, 1_350)
        self.assertEqual(ticket.impurities_bps, 120)
        self.assertEqual(ticket.damaged_grain_bps, 200)
        self.assertEqual(ticket.report_hash, "0x" + "00" * 32)
        invoice = receipt.tax_invoice
        self.assertEqual(invoice.access_key, INVOICE_ACCESS_KEY)
        self.assertEqual(
            invoice.access_key_hash,
            Web3.to_hex(Web3.keccak(text=INVOICE_ACCESS_KEY)).lower(),
        )
        self.assertEqual(
            receipt.documents.get(kind=ReceiptDocument.Kind.WEIGHING_TICKET).file_hash,
            ticket.weighing_ticket_hash,
        )
        self.assertEqual(invoice.document.kind, ReceiptDocument.Kind.TAX_INVOICE)

    def test_creation_rejects_negative_weights_or_deductions(self) -> None:
        """Every negative weight or deduction is rejected before a receipt is committed."""

        fields = (
            "gross_weight_kg",
            "tare_weight_kg",
            "moisture_deduction_kg",
            "impurities_deduction_kg",
            "damaged_grain_deduction_kg",
            "other_deductions_kg",
        )
        for field in fields:
            with self.subTest(field=field):
                kwargs = self.complete_receipt_kwargs(**{field: -1})
                with self.assertRaises(ValidationError):
                    save_complete_receipt(**kwargs)
                self.assertFalse(Receipt.objects.exists())

    def test_creation_rejects_non_positive_net_weight(self) -> None:
        """Gross weight at or below tare and deductions consuming all net weight are invalid."""

        invalid_inputs = (
            {"gross_weight_kg": 10_000, "tare_weight_kg": 10_000},
            {"gross_weight_kg": 9_999, "tare_weight_kg": 10_000},
            {
                "gross_weight_kg": 10_100,
                "tare_weight_kg": 10_000,
                "moisture_deduction_kg": 100,
            },
        )
        for overrides in invalid_inputs:
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValidationError):
                    save_complete_receipt(
                        **self.complete_receipt_kwargs(**overrides)
                    )
                self.assertFalse(Receipt.objects.exists())

    def test_creation_rejects_boolean_and_fractional_integer_weights(self) -> None:
        """Boolean and fractional kilograms must not silently become whole contract kilograms."""

        invalid_inputs = (
            {"gross_weight_kg": 32_000.5},
            {"moisture_deduction_kg": True},
        )
        for overrides in invalid_inputs:
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValidationError):
                    save_complete_receipt(
                        **self.complete_receipt_kwargs(**overrides)
                    )

    def test_creation_rejects_invalid_percentages(self) -> None:
        """Each classification percentage is constrained to 0–100 with at most two decimals."""

        fields = (
            "moisture_percent",
            "impurities_percent",
            "damaged_grain_percent",
        )
        for field in fields:
            for value in (Decimal("-0.01"), Decimal("100.01"), Decimal("1.001")):
                with self.subTest(field=field, value=value):
                    with self.assertRaises(ValidationError):
                        save_complete_receipt(
                            **self.complete_receipt_kwargs(**{field: value})
                        )

    def test_creation_rejects_naive_or_future_weighing_time(self) -> None:
        """A weighing timestamp without timezone or later than now is never persisted."""

        future = timezone.now() + timedelta(minutes=1)
        naive = timezone.make_naive(timezone.now())
        for value in (naive, future):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    save_complete_receipt(
                        **self.complete_receipt_kwargs(weighed_at=value)
                    )

    def test_creation_rejects_invalid_invoice_key_and_missing_required_pdf(self) -> None:
        """Only a trimmed 44-digit ASCII NF-e key and both required PDFs can create a receipt."""

        for key in ("1" * 43, "1" * 45, "1" * 43 + "A", "١" * 44):
            with self.subTest(key=key):
                with self.assertRaises(ValidationError):
                    save_complete_receipt(
                        **self.complete_receipt_kwargs(invoice_access_key=key)
                    )

        for field in ("weighing_ticket_pdf", "invoice_pdf"):
            with self.subTest(field=field):
                with self.assertRaises(ValidationError):
                    save_complete_receipt(
                        **self.complete_receipt_kwargs(**{field: None})
                    )

        self.assertFalse(Receipt.objects.exists())

    def test_creation_rejects_foreign_participant_and_unregistered_unit(self) -> None:
        """Participant ownership and a registered unit are required inputs."""

        foreign_company = Company.objects.create(
            legal_name="Foreign Receipt Company",
            cnpj="11444777000676",
        )
        foreign_participant = self.create_participant(
            name="Foreign participant",
            wallet_address="0x" + "55" * 20,
            company=foreign_company,
        )
        with self.assertRaises(ValidationError):
            save_complete_receipt(
                **self.complete_receipt_kwargs(participant_id=foreign_participant.pk)
            )

        self.unit.chain_unit_id = None
        self.unit.save(update_fields=("chain_unit_id",))
        offchain_receipt = save_complete_receipt(**self.complete_receipt_kwargs())
        self.assertEqual(offchain_receipt.status, Receipt.Status.READY_FOR_BLOCKCHAIN)

        self.unit.is_warehouse = False
        self.unit.save(update_fields=("is_warehouse",))
        with self.assertRaises(ValidationError):
            save_complete_receipt(**self.complete_receipt_kwargs())

    def test_creation_requires_receiving_role_and_unit_grant(self) -> None:
        """A missing receiving role or unit grant prevents writing a receipt through the service."""

        self.membership.roles.filter(role="receiving").update(active=False)

        with self.assertRaises(PermissionDenied):
            save_complete_receipt(**self.complete_receipt_kwargs())

        self.membership.roles.filter(role="receiving").update(active=True)
        self.unit.access_grants.filter(membership=self.membership).update(can_receive=False)
        with self.assertRaises(PermissionDenied):
            save_complete_receipt(**self.complete_receipt_kwargs())

    def test_update_without_uploads_retains_existing_documents_and_replaces_weighing_values(self) -> None:
        """An omitted PDF during an allowed complete-receipt edit keeps its saved file and hash."""

        receipt = self.create_complete_receipt()
        old_documents = {
            document.kind: (document.pdf_file.name, document.file_hash)
            for document in receipt.documents.all()
        }
        updated = save_complete_receipt(
            **self.complete_receipt_kwargs(
                receipt_id=receipt.pk,
                gross_weight_kg=33_000,
                weighing_ticket_pdf=None,
                invoice_pdf=None,
            )
        )

        self.assertEqual(updated.pk, receipt.pk)
        self.assertEqual(updated.weighing_ticket.gross_weight_kg, 33_000)
        self.assertEqual(updated.weighing_ticket.net_weight_kg, 22_750)
        self.assertEqual(
            {
                document.kind: (document.pdf_file.name, document.file_hash)
                for document in updated.documents.all()
            },
            old_documents,
        )

    def test_update_replaces_pdf_files_and_keeps_the_new_hashes(self) -> None:
        """New uploads replace the old receipt documents while preserving document kinds."""

        receipt = self.create_complete_receipt()
        old_names = {
            document.pdf_file.name for document in receipt.documents.all()
        }
        replacement_ticket = b"%PDF-1.7\nreplacement ticket\n%%EOF\n"
        replacement_invoice = b"%PDF-1.7\nreplacement invoice\n%%EOF\n"

        with self.captureOnCommitCallbacks(execute=True):
            updated = save_complete_receipt(
                **self.complete_receipt_kwargs(
                    receipt_id=receipt.pk,
                    weighing_ticket_pdf=uploaded_pdf("new-ticket.pdf", replacement_ticket),
                    invoice_pdf=uploaded_pdf("new-invoice.pdf", replacement_invoice),
                )
            )

        self.assertFalse(any(updated.documents.model._meta.get_field("pdf_file").storage.exists(name) for name in old_names))
        self.assertEqual(
            updated.weighing_ticket.weighing_ticket_hash,
            Web3.to_hex(Web3.keccak(primitive=replacement_ticket)).lower(),
        )
        self.assertEqual(
            updated.tax_invoice.document.file_hash,
            Web3.to_hex(Web3.keccak(primitive=replacement_invoice)).lower(),
        )

    def test_update_rejects_missing_or_non_editable_receipt(self) -> None:
        """An unknown receipt or a draft outside the complete-edit state cannot be updated."""

        with self.assertRaises(ValidationError):
            save_complete_receipt(
                **self.complete_receipt_kwargs(receipt_id=999_999)
            )

        draft = Receipt.objects.create(
            company=self.company,
            participant=self.participant,
            unit=self.unit,
            crop_year="2026/2027",
            status=Receipt.Status.DRAFT,
            created_by=self.operator,
        )
        with self.assertRaises(ValidationError):
            save_complete_receipt(
                **self.complete_receipt_kwargs(receipt_id=draft.pk)
            )

    def test_failed_complete_receipt_write_rolls_back_rows_and_removes_new_files(self) -> None:
        """A database failure after PDF storage leaves no receipt rows or orphaned new files."""

        from receipts.services import receipt_creation

        original_store = receipt_creation.store_receipt_document
        stored_names: list[str] = []

        def record_stored_file(**kwargs):
            document = original_store(**kwargs)
            stored_names.append(document.pdf_file.name)
            return document

        with (
            patch(
                "receipts.services.receipt_creation.store_receipt_document",
                side_effect=record_stored_file,
            ),
            patch(
                "receipts.services.receipt_creation.WeighingTicket.objects.update_or_create",
                side_effect=ValidationError("simulated database failure"),
            ),
        ):
            with self.assertRaises(ValidationError):
                save_complete_receipt(**self.complete_receipt_kwargs())

        self.assertFalse(Receipt.objects.exists())
        self.assertFalse(ReceiptDocument.objects.exists())
        self.assertTrue(stored_names)
        self.assertTrue(all(not default_storage.exists(name) for name in stored_names))

    def test_offchain_confirmation_service_and_view_confirm_without_chain_id(self) -> None:
        """A warehouse receipt without chain_unit_id confirms off-chain and locks edits."""

        self.unit.chain_unit_id = None
        self.unit.save(update_fields=("chain_unit_id",))
        receipt = self.create_complete_receipt()

        self.client.force_login(self.operator)
        detail_url = reverse(
            "receipts:detail",
            kwargs={"company_id": self.company.pk, "receipt_id": receipt.pk},
        )
        confirm_url = reverse(
            "receipts:confirm",
            kwargs={"company_id": self.company.pk, "receipt_id": receipt.pk},
        )

        before_resp = self.client.get(detail_url)
        self.assertEqual(before_resp.status_code, 200)
        self.assertContains(before_resp, "Confirmar recebimento")
        self.assertNotContains(before_resp, "Registrar o recebimento na blockchain")

        post_resp = self.client.post(confirm_url)
        self.assertRedirects(post_resp, detail_url)

        receipt.refresh_from_db()
        self.assertEqual(receipt.status, Receipt.Status.CONFIRMED)
        self.assertTrue(receipt.is_confirmed)
        self.assertFalse(receipt.can_edit_before_blockchain())

        # Re-confirming is idempotent, and editing a confirmed receipt is rejected.
        confirm_receipt_offchain(
            user=self.operator,
            company_id=self.company.pk,
            receipt_id=receipt.pk,
        )
        with self.assertRaises(ValidationError):
            save_complete_receipt(**self.complete_receipt_kwargs(receipt_id=receipt.pk))

        after_resp = self.client.get(detail_url)
        self.assertContains(after_resp, "Recebimento confirmado")
        self.assertNotContains(after_resp, "Confirmar recebimento")

        list_resp = self.client.get(
            reverse("receipts:list", kwargs={"company_id": self.company.pk})
        )
        self.assertContains(list_resp, "Confirmado")
        self.assertNotContains(list_resp, "registrada na blockchain")
