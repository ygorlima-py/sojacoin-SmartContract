"""Shared fixtures for receipt service tests."""

from __future__ import annotations

import tempfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from web3 import Web3

from companies.models import (
    Company,
    CompanyMembership,
    MembershipRole,
    Unit,
    UnitAccess,
)
from participants.models import Participant, ParticipantTerms
from receipts.models import Receipt
from receipts.services.receipt_creation import save_complete_receipt


VALID_PDF = b"%PDF-1.7\nReceipt service test document.\n%%EOF\n"
INVOICE_ACCESS_KEY = "0" * 43 + "1"
OPERATOR_ADDRESS = "0x" + "11" * 20
PARTICIPANT_ADDRESS = "0x" + "22" * 20
TERMS_HASH = "0x" + "33" * 32


def uploaded_pdf(
    name: str = "document.pdf",
    content: bytes = VALID_PDF,
) -> SimpleUploadedFile:
    """Build a fresh upload object for each service invocation."""

    return SimpleUploadedFile(name, content, content_type="application/pdf")


class ReceiptServiceTestCase(TestCase):
    """Create one authorized operator and isolated private storage for service tests."""

    def setUp(self) -> None:
        """Prepare a receiving user, registered unit, and confirmed participant."""

        self.media_directory = tempfile.TemporaryDirectory()
        self.media_override = override_settings(
            MEDIA_ROOT=Path(self.media_directory.name),
            RECEIPT_DOCUMENT_MAX_PDF_SIZE=1024 * 1024,
        )
        self.media_override.enable()

        user_model = get_user_model()
        self.grantor = user_model.objects.create_user(
            username="receipt-grantor",
            password="test-password",
        )
        self.operator = user_model.objects.create_user(
            username="receipt-operator",
            password="test-password",
        )
        self.company = Company.objects.create(
            legal_name="Receipt Test Company",
            cnpj="11444777000323",
        )
        self.membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.operator,
        )
        MembershipRole.objects.create(
            membership=self.membership,
            role=MembershipRole.Role.RECEIVING,
            granted_by=self.grantor,
        )
        self.unit = Unit.objects.create(
            company=self.company,
            name="Test receiving unit",
            code="TEST-UNIT",
            cnpj="11444777000404",
            chain_unit_id=1,
            registration_hash="0x" + "44" * 32,
        )
        UnitAccess.objects.create(
            membership=self.membership,
            unit=self.unit,
            can_view=True,
            can_receive=True,
        )
        self.participant = self.create_participant(
            name="Test participant",
            wallet_address=PARTICIPANT_ADDRESS,
        )

    def tearDown(self) -> None:
        """Remove isolated receipt files and restore the project's storage settings."""

        self.media_override.disable()
        self.media_directory.cleanup()
        super().tearDown()

    def create_participant(
        self,
        *,
        name: str,
        wallet_address: str,
        company: Company | None = None,
    ) -> Participant:
        """Create a participant with one locally confirmed terms version."""

        owner = company or self.company
        participant = Participant.objects.create(
            company=owner,
            name=name,
            wallet_address=wallet_address,
            created_by=self.operator,
        )
        terms_content = f"Confirmed terms for {name}."
        ParticipantTerms.objects.create(
            participant=participant,
            version=1,
            content=terms_content,
            terms_hash=Web3.to_hex(Web3.keccak(text=terms_content)).lower(),
            status=ParticipantTerms.Status.CONFIRMED,
        )
        return participant

    def complete_receipt_kwargs(self, **overrides: object) -> dict[str, object]:
        """Return a valid complete-receipt service input with fresh uploaded files."""

        values: dict[str, object] = {
            "user": self.operator,
            "company_id": self.company.pk,
            "participant_id": self.participant.pk,
            "unit_id": self.unit.pk,
            "crop_year": "2026/2027",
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
            "invoice_access_key": INVOICE_ACCESS_KEY,
            "weighing_ticket_pdf": uploaded_pdf("ticket.pdf"),
            "invoice_pdf": uploaded_pdf("invoice.pdf"),
        }
        values.update(overrides)
        return values

    def create_complete_receipt(self, **overrides: object) -> Receipt:
        """Persist one complete receipt through the public receipt creation service."""

        return save_complete_receipt(**self.complete_receipt_kwargs(**overrides))
