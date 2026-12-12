"""Tests for unit audit status and auditor assignment workflows."""

from datetime import datetime, timezone as datetime_timezone
from decimal import Decimal
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, SimpleTestCase
from django.test.utils import override_settings
from django.urls import reverse
from django.utils import timezone
from web3 import Web3

from blockchain.models import (
    BlockchainTransaction,
    ContractInstance,
    Network,
    UNIT_REGISTRATION_OPERATION_TYPE,
    UnitRegistrationAttempt,
    UNIT_AUDIT_SUBMISSION_OPERATION_TYPE,
)
from blockchain.services.transaction_confirmation import (
    DecodedContractEvent,
    RequiredContractEventMissing,
)
from blockchain.services.transactions import (
    confirm_transaction,
    mark_transaction_reorged,
    submit_transaction,
)
from accounts.models import UserWallet, Wallet
from companies.models import (
    Company,
    CompanyMembership,
    MembershipRole,
    Unit,
    UnitAccess,
)
from audits.models import (
    UnitAuditReport,
    UnitAuditTransactionAttempt,
    UnitAuditorAssignmentAttempt,
)
from audits.services.blockchain import (
    PreparedUnitAuditSubmission,
    confirm_unit_audit_submission,
    handle_unit_audited_event,
    mark_unit_audit_submission_started,
    prepare_unit_audit_submission,
    register_unit_audit_transaction_hash,
    reject_unit_audit_submission,
)
from audits.services.assignments import (
    _check_contract_accepts_assignment,
    confirm_unit_auditor_assignment,
    current_auditor_name,
    handle_unit_auditor_set_event,
    list_auditor_candidates,
    mark_auditor_assignment_submission_started,
    prepare_unit_auditor_assignment,
    register_auditor_assignment_transaction_hash,
)
from audits.services.reports import (
    archive_unit_audit_draft,
    save_unit_audit_draft,
)

from .services.unit_status import (
    AuditContractContext,
    AuditDataMismatch,
    MILLIGRAMS_PER_KILOGRAM,
    UnitAuditSnapshot,
    _get_unit_audit_state,
    _load_contract_context,
    _read_snapshot_at_block,
    read_unit_audit_snapshot,
    ZERO_ADDRESS,
)
from receipts.services.documents import receipt_pdf_hash


User = get_user_model()
UNIT_REGISTRATION_HASH = "0x" + "11" * 32
TRANSACTION_HASH = "0x" + "aa" * 32
BLOCK_HASH = "0x" + "bb" * 32


class AuditPageAccessTests(TestCase):
    """Check company and unit isolation on the audit status page."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.grantor = User.objects.create_user(
            username="audit-grantor",
            password="audit-test-password",
        )
        cls.admin = User.objects.create_user(
            username="audit-admin",
            password="audit-test-password",
        )
        cls.auditor = User.objects.create_user(
            username="audit-user",
            password="audit-test-password",
        )
        cls.receiving_user = User.objects.create_user(
            username="audit-receiver",
            password="audit-test-password",
        )
        cls.company = Company.objects.create(
            legal_name="Audit Company",
            trade_name="Audit Co.",
            cnpj="11222333000181",
        )
        cls.other_company = Company.objects.create(
            legal_name="Other Audit Company",
            cnpj="11444777000676",
        )
        cls.admin_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.admin,
        )
        cls.auditor_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.auditor,
        )
        cls.receiver_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.receiving_user,
        )
        MembershipRole.objects.create(
            membership=cls.admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=cls.grantor,
        )
        MembershipRole.objects.create(
            membership=cls.auditor_membership,
            role=MembershipRole.Role.AUDITOR,
            granted_by=cls.admin,
        )
        MembershipRole.objects.create(
            membership=cls.receiver_membership,
            role=MembershipRole.Role.RECEIVING,
            granted_by=cls.admin,
        )
        cls.unit = Unit.objects.create(
            company=cls.company,
            name="North Warehouse",
            code="NORTH",
            cnpj="11444777000404",
        )
        cls.other_unit = Unit.objects.create(
            company=cls.other_company,
            name="Outside Warehouse",
            code="OUTSIDE",
            cnpj="11444777000757",
        )
        UnitAccess.objects.create(
            membership=cls.auditor_membership,
            unit=cls.unit,
            can_audit=True,
        )

    def audit_url(self, *, company_id: int | None = None, unit_id: int | None = None) -> str:
        """Build the company-scoped audit URL used by this test case."""

        return reverse(
            "companies:audits:unit_detail",
            kwargs={
                "company_id": company_id or self.company.pk,
                "unit_id": unit_id or self.unit.pk,
            },
        )

    def test_administrator_can_open_audit_status(self) -> None:
        """Let a company administrator inspect the unit's audit status."""

        self.client.force_login(self.admin)

        response = self.client.get(self.audit_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Unidade ainda não conectada à rede")

    @patch("audits.views.read_unit_audit_snapshot")
    def test_audit_page_hides_internal_contract_addresses(
        self,
        read_snapshot: Mock,
    ) -> None:
        """Keep implementation addresses out of the user-facing audit screen."""

        registry_address = "0x" + "11" * 20
        soja_coin_address = "0x" + "22" * 20
        read_snapshot.return_value = UnitAuditSnapshot(
            source="available",
            audit_state="valid",
            network_name="BNB Smart Chain Testnet",
            chain_id=97,
            registry_address=registry_address,
            soja_coin_address=soja_coin_address,
            chain_unit_id=8,
            unit_active=True,
            auditor_address="0x" + "33" * 20,
            registered_inventory_kg=Decimal("42589"),
            global_audits_current=True,
            active_unit_count=1,
            audit_period_days=60,
            observed_block_number=123,
        )
        self.client.force_login(self.admin)

        response = self.client.get(self.audit_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "BNB Smart Chain Testnet")
        self.assertNotContains(response, registry_address)
        self.assertNotContains(response, soja_coin_address)
        self.assertNotContains(response, "UnitRegistry")
        self.assertNotContains(response, "Contratos vinculados")

    def test_assigned_auditor_can_open_audit_status(self) -> None:
        """Let an active auditor with unit access read the chain status."""

        self.client.force_login(self.auditor)

        response = self.client.get(self.audit_url())

        self.assertEqual(response.status_code, 200)

    def test_receiving_user_without_auditor_role_is_denied(self) -> None:
        """Keep audit data private from company members with other roles."""

        self.client.force_login(self.receiving_user)

        response = self.client.get(self.audit_url())

        self.assertEqual(response.status_code, 403)

    def test_auditor_without_access_to_this_unit_is_denied(self) -> None:
        """Require a unit-level audit grant as well as the auditor role."""

        UnitAccess.objects.filter(
            membership=self.auditor_membership,
            unit=self.unit,
        ).update(active=False)
        self.client.force_login(self.auditor)

        response = self.client.get(self.audit_url())

        self.assertEqual(response.status_code, 403)

    def test_url_cannot_read_a_unit_owned_by_another_company(self) -> None:
        """Hide a unit outside the company named by the URL."""

        self.client.force_login(self.admin)

        response = self.client.get(self.audit_url(unit_id=self.other_unit.pk))

        self.assertEqual(response.status_code, 404)


class UnitAuditReportWorkflowTests(TestCase):
    """Exercise draft, immutable wallet-attempt and event-confirmation rules."""

    PDF_BYTES = b"%PDF-1.4\nunit stock report\n%%EOF"
    AUDITOR_ADDRESS = "0x" + "44" * 20
    OWNER_ADDRESS = "0x" + "55" * 20
    REPORT_HASH = receipt_pdf_hash(PDF_BYTES)

    def setUp(self) -> None:
        """Create one BNB deployment and an auditor with a verified wallet."""

        self.temp_media = TemporaryDirectory()
        self.enterContext(override_settings(MEDIA_ROOT=self.temp_media.name))
        self.grantor = User.objects.create_user(username="report-grantor", password="test-pass")
        self.auditor = User.objects.create_user(username="report-auditor", password="test-pass")
        self.company = Company.objects.create(
            legal_name="Report Company",
            cnpj="11444777000323",
        )
        self.membership = CompanyMembership.objects.create(company=self.company, user=self.auditor)
        MembershipRole.objects.create(
            membership=self.membership,
            role=MembershipRole.Role.AUDITOR,
            granted_by=self.grantor,
        )
        self.unit = Unit.objects.create(
            company=self.company,
            name="Report Warehouse",
            code="REPORT-UNIT",
            cnpj="11444777000595",
            chain_unit_id=12,
            registration_hash=UNIT_REGISTRATION_HASH,
        )
        UnitAccess.objects.create(membership=self.membership, unit=self.unit, can_audit=True)
        self.network = Network.objects.create(
            name="BNB Smart Chain Testnet",
            chain_id=97,
            rpc_url="https://rpc.invalid",
        )
        self.registry = ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=ContractInstance.Kind.UNIT_REGISTRY,
            address="0x" + "11" * 20,
            version="report-test",
        )
        self.soja_coin = ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=ContractInstance.Kind.SOJA_COIN,
            address="0x" + "22" * 20,
            version="report-test",
        )
        now = timezone.now()
        registration_tx = BlockchainTransaction.objects.create(
            company=self.company,
            network=self.network,
            contract=self.registry,
            operation_type=UNIT_REGISTRATION_OPERATION_TYPE,
            sender_address=self.OWNER_ADDRESS,
            transaction_hash=TRANSACTION_HASH,
            status=BlockchainTransaction.Status.CONFIRMED,
            block_number=10,
            block_hash=BLOCK_HASH,
            submitted_at=now,
            confirmed_at=now,
        )
        self.registration = UnitRegistrationAttempt.objects.create(
            unit=self.unit,
            transaction=registration_tx,
            unit_code=self.unit.code,
            registration_hash=self.unit.registration_hash,
            prepared_data="0x1234",
            is_open=False,
        )
        wallet = Wallet.objects.create(address=self.AUDITOR_ADDRESS, label="Auditor")
        self.user_wallet = UserWallet.objects.create(
            user=self.auditor,
            wallet=wallet,
            verification_status=UserWallet.VerificationStatus.VERIFIED,
            verified_at=now,
        )

    def uploaded_pdf(self, *, name: str = "audit.pdf", content: bytes | None = None):
        """Build a fresh upload because Django consumes file streams during validation."""

        return SimpleUploadedFile(name, content or self.PDF_BYTES, content_type="application/pdf")

    def save_draft(self, *, count: int | None = 42589) -> UnitAuditReport:
        """Save a representative draft using the exact confirmed registration."""

        with patch(
            "audits.services.reports._get_confirmed_registration",
            return_value=self.registration,
        ):
            return save_unit_audit_draft(
                company_id=self.company.pk,
                unit_id=self.unit.pk,
                actor=self.auditor,
                physical_inventory_kg=count,
                report_pdf=self.uploaded_pdf(),
            )

    def test_auditor_can_open_and_save_the_report_form(self) -> None:
        """Exercise the routed form page as well as its draft service."""

        self.client.force_login(self.auditor)
        url = reverse(
            "companies:audits:report_create",
            kwargs={"company_id": self.company.pk, "unit_id": self.unit.pk},
        )
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Contagem física")

        missing_pdf = self.client.post(url, {"physical_inventory_kg": "0"})
        self.assertEqual(missing_pdf.status_code, 200)
        self.assertContains(missing_pdf, "Anexe o PDF para salvar o rascunho.")
        self.assertFalse(UnitAuditReport.objects.filter(unit=self.unit).exists())

        with patch(
            "audits.services.reports._get_confirmed_registration",
            return_value=self.registration,
        ):
            response = self.client.post(
                url,
                {
                    "physical_inventory_kg": "0",
                    "report_pdf": self.uploaded_pdf(),
                },
            )

        self.assertEqual(response.status_code, 302)
        report = UnitAuditReport.objects.get(unit=self.unit)
        self.assertEqual(report.physical_inventory_kg, 0)
        self.assertTrue(report.is_complete)

    def test_edit_keeps_the_saved_pdf_until_a_replacement_is_uploaded(self) -> None:
        """Allow count edits with the existing PDF and replace it on upload."""

        report = self.save_draft()
        saved_pdf = report.report_pdf.name
        saved_hash = report.report_hash
        self.client.force_login(self.auditor)
        url = reverse(
            "companies:audits:report_edit",
            kwargs={
                "company_id": self.company.pk,
                "unit_id": self.unit.pk,
                "report_id": report.pk,
            },
        )

        with patch(
            "audits.services.reports._get_confirmed_registration",
            return_value=self.registration,
        ):
            edit = self.client.post(url, {"physical_inventory_kg": "12"})
            self.assertEqual(edit.status_code, 302)
            report.refresh_from_db()
            self.assertEqual(report.physical_inventory_kg, 12)
            self.assertEqual(report.report_pdf.name, saved_pdf)
            self.assertEqual(report.report_hash, saved_hash)

            replacement_pdf = b"%PDF-1.4\nreplacement audit report\n%%EOF"
            replacement = self.client.post(
                url,
                {
                    "physical_inventory_kg": "12",
                    "report_pdf": self.uploaded_pdf(content=replacement_pdf),
                },
            )

        self.assertEqual(replacement.status_code, 302)
        report.refresh_from_db()
        self.assertNotEqual(report.report_pdf.name, saved_pdf)
        self.assertEqual(report.report_hash, receipt_pdf_hash(replacement_pdf))

    @patch("audits.views.read_unit_audit_snapshot")
    def test_report_panel_uses_only_the_designated_wallet(self, read_snapshot: Mock) -> None:
        """Render the verified wallet assigned on-chain directly on the send button."""

        self.save_draft()
        another_wallet = Wallet.objects.create(address=self.OWNER_ADDRESS, label="Other wallet")
        UserWallet.objects.create(
            user=self.auditor,
            wallet=another_wallet,
            verification_status=UserWallet.VerificationStatus.VERIFIED,
        )
        read_snapshot.return_value = UnitAuditSnapshot(
            source="available",
            chain_id=97,
            unit_active=True,
            auditor_address=self.AUDITOR_ADDRESS,
        )
        url = reverse(
            "companies:audits:unit_detail",
            kwargs={"company_id": self.company.pk, "unit_id": self.unit.pk},
        )
        self.client.force_login(self.auditor)

        response = self.client.get(url, {"fragment": "audit-reports"})

        self.assertContains(response, "Enviar auditoria")
        self.assertContains(response, f'data-audit-wallet-id="{self.user_wallet.pk}"')
        self.assertContains(response, f'data-audit-wallet-address="{self.AUDITOR_ADDRESS}"')
        self.assertNotContains(response, self.OWNER_ADDRESS)
        self.assertNotContains(response, "<select")

    @patch("audits.views.read_unit_audit_snapshot")
    def test_report_panel_blocks_send_without_verified_designation(self, read_snapshot: Mock) -> None:
        """Keep draft actions available if the chain wallet cannot be used by this auditor."""

        self.save_draft()
        UserWallet.objects.create(
            user=self.auditor,
            wallet=Wallet.objects.create(address=self.OWNER_ADDRESS),
        )
        url = reverse(
            "companies:audits:unit_detail",
            kwargs={"company_id": self.company.pk, "unit_id": self.unit.pk},
        )
        self.client.force_login(self.auditor)

        for assigned_address, warning in (
            (self.OWNER_ADDRESS, "A carteira designada não está verificada no seu perfil."),
            ("", "Nenhum auditor designado"),
        ):
            with self.subTest(assigned_address=assigned_address):
                read_snapshot.return_value = UnitAuditSnapshot(
                    source="available",
                    chain_id=97,
                    unit_active=True,
                    auditor_address=assigned_address,
                )

                response = self.client.get(url, {"fragment": "audit-reports"})

                self.assertContains(response, warning)
                self.assertContains(response, "Editar rascunho")
                self.assertNotContains(response, "data-audit-prepare-url")

    def test_report_form_denies_a_user_without_auditor_access(self) -> None:
        """Keep the draft form behind the role and per-unit grant."""

        receiver = User.objects.create_user(username="form-receiver", password="test-pass")
        receiver_membership = CompanyMembership.objects.create(company=self.company, user=receiver)
        MembershipRole.objects.create(
            membership=receiver_membership,
            role=MembershipRole.Role.RECEIVING,
            granted_by=self.grantor,
        )
        self.client.force_login(receiver)
        response = self.client.get(
            reverse(
                "companies:audits:report_create",
                kwargs={"company_id": self.company.pk, "unit_id": self.unit.pk},
            )
        )

        self.assertEqual(response.status_code, 403)

    def chain_context(self, contract: Mock | None = None):
        """Return a minimal contract context for mocked BNB preflight checks."""

        registry = contract or Mock()
        registry.address = self.registry.address_normalized
        return SimpleNamespace(
            block_number=1_000,
            block_timestamp=1_800_000_000,
            registry=registry,
            soja_coin_instance=self.soja_coin,
            web3=Mock(),
        )

    def prepare_attempt(self, report: UnitAuditReport | None = None) -> UnitAuditTransactionAttempt:
        """Create a persisted request with an encoded call and mocked RPC simulation."""

        target_report = report or self.save_draft()
        result = self.prepare_submission(target_report)
        self.assertEqual(result.status, "ready")
        self.assertIsNotNone(result.attempt)
        return result.attempt

    def prepare_submission(
        self,
        report: UnitAuditReport,
    ) -> PreparedUnitAuditSubmission:
        """Return the preparation result for retry and recovery assertions."""

        contract = Mock()
        contract.functions.recordUnitAudit.return_value._encode_transaction_data.return_value = (
            "0x1234"
        )
        context = self.chain_context(contract)
        with (
            patch(
                "audits.services.blockchain._get_confirmed_registration",
                return_value=self.registration,
            ),
            patch(
                "audits.services.blockchain._load_chain_assignment_state",
                return_value=(context, self.OWNER_ADDRESS, self.AUDITOR_ADDRESS),
            ),
            patch("audits.services.blockchain._simulate_audit_call"),
        ):
            return prepare_unit_audit_submission(
                company_id=self.company.pk,
                unit_id=self.unit.pk,
                report_id=report.pk,
                user_wallet_id=self.user_wallet.pk,
                wallet_address=self.AUDITOR_ADDRESS,
                wallet_chain_id=97,
                actor=self.auditor,
            )

    def start_submission(
        self,
        attempt: UnitAuditTransactionAttempt,
        transaction_hash: str,
    ) -> BlockchainTransaction:
        """Cross the wallet-submission boundary and save one transaction hash."""

        with patch(
            "audits.services.blockchain._load_chain_assignment_state",
            return_value=(self.chain_context(), self.OWNER_ADDRESS, self.AUDITOR_ADDRESS),
        ):
            mark_unit_audit_submission_started(attempt.pk)

        return submit_transaction(attempt.transaction, transaction_hash)

    def test_save_requires_a_pdf_and_keeps_count_optional(self) -> None:
        """Require a PDF at the service boundary and preserve exact file bytes."""

        with (
            patch(
                "audits.services.reports._get_confirmed_registration",
                return_value=self.registration,
            ),
            self.assertRaisesMessage(ValidationError, "Anexe o PDF para salvar o rascunho."),
        ):
            save_unit_audit_draft(
                company_id=self.company.pk,
                unit_id=self.unit.pk,
                actor=self.auditor,
                physical_inventory_kg=None,
                report_pdf=None,
            )

        self.assertFalse(UnitAuditReport.objects.filter(unit=self.unit).exists())
        uncounted = self.save_draft(count=None)
        report = self.save_draft(count=0)

        self.assertEqual(uncounted.status, UnitAuditReport.Status.DRAFT)
        self.assertFalse(uncounted.is_complete)
        self.assertEqual(report.physical_inventory_kg, 0)
        self.assertEqual(report.report_hash, receipt_pdf_hash(self.PDF_BYTES))
        self.assertEqual(report.size_bytes, len(self.PDF_BYTES))
        self.assertTrue(report.is_complete)

    def test_non_auditor_cannot_save_a_draft(self) -> None:
        """Enforce the company role and unit grant in the service layer."""

        receiver = User.objects.create_user(username="report-receiver", password="test-pass")
        receiver_membership = CompanyMembership.objects.create(company=self.company, user=receiver)
        MembershipRole.objects.create(
            membership=receiver_membership,
            role=MembershipRole.Role.RECEIVING,
            granted_by=self.grantor,
        )
        with self.assertRaises(PermissionDenied), patch(
            "audits.services.reports._get_confirmed_registration",
            return_value=self.registration,
        ):
            save_unit_audit_draft(
                company_id=self.company.pk,
                unit_id=self.unit.pk,
                actor=receiver,
                physical_inventory_kg=0,
                report_pdf=self.uploaded_pdf(),
            )

    def test_invalid_pdf_is_rejected_and_draft_can_be_archived(self) -> None:
        """Reject non-PDF bytes before storage and preserve a discarded record."""

        with patch(
            "audits.services.reports._get_confirmed_registration",
            return_value=self.registration,
        ):
            with self.assertRaises(ValidationError):
                save_unit_audit_draft(
                    company_id=self.company.pk,
                    unit_id=self.unit.pk,
                    actor=self.auditor,
                    physical_inventory_kg=5,
                    report_pdf=self.uploaded_pdf(content=b"not a pdf"),
                )
        report = self.save_draft()
        archived = archive_unit_audit_draft(
            company_id=self.company.pk,
            unit_id=self.unit.pk,
            report_id=report.pk,
            actor=self.auditor,
        )

        self.assertEqual(archived.status, UnitAuditReport.Status.ARCHIVED)
        self.assertTrue(UnitAuditReport.objects.filter(pk=report.pk).exists())

    def test_submission_snapshots_calldata_pdf_and_locks_other_drafts(self) -> None:
        """Save the exact attempt before wallet use and block another open send."""

        report = self.save_draft()
        attempt = self.prepare_attempt(report)
        second_report = self.save_draft(count=50)
        with (
            patch(
                "audits.services.blockchain._get_confirmed_registration",
                return_value=self.registration,
            ),
            patch(
                "audits.services.blockchain._load_chain_assignment_state",
                return_value=(self.chain_context(), self.OWNER_ADDRESS, self.AUDITOR_ADDRESS),
            ),
        ):
            with self.assertRaises(ValidationError):
                prepare_unit_audit_submission(
                    company_id=self.company.pk,
                    unit_id=self.unit.pk,
                    report_id=second_report.pk,
                    user_wallet_id=self.user_wallet.pk,
                    wallet_address=self.AUDITOR_ADDRESS,
                    wallet_chain_id=97,
                    actor=self.auditor,
                )

        attempt.refresh_from_db()
        report.refresh_from_db()
        self.assertEqual(attempt.prepared_data, "0x1234")
        self.assertEqual(attempt.report_hash, report.report_hash)
        self.assertEqual(attempt.physical_inventory_kg, 42589)
        self.assertEqual(attempt.size_bytes, len(self.PDF_BYTES))
        self.assertTrue(attempt.pdf_snapshot.name)
        self.assertEqual(report.status, UnitAuditReport.Status.PREPARED)

    def test_repeated_prepare_reuses_the_same_saved_wallet_request(self) -> None:
        """Make a second click recover the open request instead of creating another."""

        report = self.save_draft()
        first = self.prepare_attempt(report)
        second = self.prepare_submission(report)

        self.assertEqual(second.attempt.pk, first.pk)
        self.assertEqual(second.status, "ready")
        self.assertEqual(
            UnitAuditTransactionAttempt.objects.filter(
                registration_attempt=self.registration,
                is_open=True,
            ).count(),
            1,
        )

        with patch(
            "audits.services.blockchain._load_chain_assignment_state",
            return_value=(self.chain_context(), self.OWNER_ADDRESS, self.AUDITOR_ADDRESS),
        ):
            mark_unit_audit_submission_started(first.pk)

        recovered = self.prepare_submission(report)

        self.assertEqual(recovered.attempt.pk, first.pk)
        self.assertEqual(recovered.status, "recover")
        self.assertEqual(
            BlockchainTransaction.objects.filter(
                company=self.company,
                operation_type=UNIT_AUDIT_SUBMISSION_OPERATION_TYPE,
            ).count(),
            1,
        )

    def test_submission_rejects_a_wallet_other_than_the_verified_auditor(self) -> None:
        """Require the connected wallet to match the signed-in auditor profile."""

        report = self.save_draft()

        with self.assertRaisesMessage(ValidationError, "não é a carteira verificada"):
            prepare_unit_audit_submission(
                company_id=self.company.pk,
                unit_id=self.unit.pk,
                report_id=report.pk,
                user_wallet_id=self.user_wallet.pk,
                wallet_address=self.OWNER_ADDRESS,
                wallet_chain_id=97,
                actor=self.auditor,
            )

        self.assertFalse(UnitAuditTransactionAttempt.objects.exists())

    def test_explicit_wallet_rejection_returns_report_to_draft(self) -> None:
        """Release the unit lock only after an explicit wallet rejection."""

        attempt = self.prepare_attempt()
        with patch(
            "audits.services.blockchain._load_chain_assignment_state",
            return_value=(self.chain_context(), self.OWNER_ADDRESS, self.AUDITOR_ADDRESS),
        ):
            mark_unit_audit_submission_started(attempt.pk)
        rejected = reject_unit_audit_submission(attempt.pk)
        attempt.report.refresh_from_db()

        self.assertFalse(rejected.is_open)
        self.assertEqual(rejected.transaction.status, BlockchainTransaction.Status.FAILED)
        self.assertEqual(attempt.report.status, UnitAuditReport.Status.DRAFT)

    def test_event_must_match_prepared_unit_wallet_weight_and_pdf_hash(self) -> None:
        """Reject a successful-looking event when any prepared value differs."""

        attempt = self.prepare_attempt()
        with patch(
            "audits.services.blockchain._load_chain_assignment_state",
            return_value=(self.chain_context(), self.OWNER_ADDRESS, self.AUDITOR_ADDRESS),
        ):
            mark_unit_audit_submission_started(attempt.pk)
        attempt.refresh_from_db()
        submit_transaction(attempt.transaction, "0x" + "cc" * 32)
        event = DecodedContractEvent(
            event_name="UnitAudited",
            transaction_hash="0x" + "cc" * 32,
            log_index=0,
            block_number=100,
            block_hash=BLOCK_HASH,
            args={
                "unitId": attempt.chain_unit_id,
                "auditor": self.AUDITOR_ADDRESS,
                "physicalInventoryKg": attempt.physical_inventory_kg + 1,
                "reportHash": bytes.fromhex(attempt.report_hash[2:]),
                "timestamp": 1_800_000_000,
            },
            contract_instance=self.registry,
        )

        with self.assertRaises(RequiredContractEventMissing):
            handle_unit_audited_event(attempt.transaction, event)
        attempt.report.refresh_from_db()
        self.assertEqual(attempt.report.status, UnitAuditReport.Status.PREPARED)

    def test_transaction_hash_is_checked_against_sender_contract_chain_and_calldata(self) -> None:
        """Submit only the exact saved call from the verified auditor on BNB."""

        attempt = self.prepare_attempt()
        with patch(
            "audits.services.blockchain._load_chain_assignment_state",
            return_value=(self.chain_context(), self.OWNER_ADDRESS, self.AUDITOR_ADDRESS),
        ):
            mark_unit_audit_submission_started(attempt.pk)
        attempt.refresh_from_db()
        chain_transaction = {
            "hash": Web3.to_bytes(hexstr="0x" + "cc" * 32),
            "from": self.AUDITOR_ADDRESS,
            "to": self.registry.address_normalized,
            "chainId": 97,
            "value": 0,
            "input": attempt.prepared_data,
        }
        web3 = Mock()
        web3.eth.get_transaction.return_value = chain_transaction
        with patch("audits.services.blockchain.connect_to_rpc", return_value=web3):
            submitted = register_unit_audit_transaction_hash(
                attempt_id=attempt.pk,
                transaction_hash="0x" + "cc" * 32,
            )

        self.assertEqual(submitted.status, BlockchainTransaction.Status.SUBMITTED)
        self.assertEqual(submitted.transaction_hash, "0x" + "cc" * 32)

    def test_transaction_hash_waits_for_rpc_and_cannot_be_replaced(self) -> None:
        """Keep an uncertain hash on its original attempt while the RPC catches up."""

        from web3.exceptions import TransactionNotFound

        attempt = self.prepare_attempt()
        with patch(
            "audits.services.blockchain._load_chain_assignment_state",
            return_value=(self.chain_context(), self.OWNER_ADDRESS, self.AUDITOR_ADDRESS),
        ):
            mark_unit_audit_submission_started(attempt.pk)

        web3 = Mock()
        web3.eth.get_transaction.side_effect = TransactionNotFound("not indexed yet")
        transaction_hash = "0x" + "cc" * 32
        with patch("audits.services.blockchain.connect_to_rpc", return_value=web3):
            first_check = register_unit_audit_transaction_hash(
                attempt_id=attempt.pk,
                transaction_hash=transaction_hash,
            )
            retry = register_unit_audit_transaction_hash(
                attempt_id=attempt.pk,
                transaction_hash=transaction_hash,
            )

        self.assertIsNone(first_check)
        self.assertIsNone(retry)
        attempt.refresh_from_db()
        self.assertEqual(attempt.returned_transaction_hash, transaction_hash)
        self.assertEqual(attempt.transaction.status, BlockchainTransaction.Status.PREPARED)
        self.assertTrue(attempt.is_open)

        with self.assertRaisesMessage(ValidationError, "Use a mesma hash"):
            register_unit_audit_transaction_hash(
                attempt_id=attempt.pk,
                transaction_hash="0x" + "dd" * 32,
            )

    def test_pending_receipt_stays_open_and_reverted_receipt_returns_to_draft(self) -> None:
        """Keep an unmined request pending and release it after a reverted receipt."""

        from web3.exceptions import TransactionNotFound

        attempt = self.prepare_attempt()
        transaction_hash = "0x" + "cc" * 32
        transaction_record = self.start_submission(attempt, transaction_hash)
        web3 = Mock()
        web3.eth.get_transaction_receipt.side_effect = TransactionNotFound("pending")

        with patch(
            "blockchain.services.transaction_confirmation.connect_to_rpc",
            return_value=web3,
        ):
            pending = confirm_unit_audit_submission(attempt.pk)

        attempt.refresh_from_db()
        attempt.report.refresh_from_db()
        self.assertEqual(pending.status, "pending")
        self.assertEqual(transaction_record.status, BlockchainTransaction.Status.SUBMITTED)
        self.assertTrue(attempt.is_open)
        self.assertEqual(attempt.report.status, UnitAuditReport.Status.PREPARED)

        web3.eth.get_transaction_receipt.side_effect = None
        web3.eth.get_transaction_receipt.return_value = {
            "transactionHash": Web3.to_bytes(hexstr=transaction_hash),
            "status": 0,
        }
        with patch(
            "blockchain.services.transaction_confirmation.connect_to_rpc",
            return_value=web3,
        ):
            reverted = confirm_unit_audit_submission(attempt.pk)

        attempt.refresh_from_db()
        attempt.report.refresh_from_db()
        transaction_record.refresh_from_db()
        self.assertEqual(reverted.status, "failed")
        self.assertEqual(transaction_record.status, BlockchainTransaction.Status.FAILED)
        self.assertFalse(attempt.is_open)
        self.assertEqual(attempt.report.status, UnitAuditReport.Status.DRAFT)

    def test_matching_event_confirmation_is_idempotent(self) -> None:
        """Confirm a matching audit event and safely process the same result again."""

        attempt = self.prepare_attempt()
        transaction_hash = "0x" + "ee" * 32
        transaction_record = self.start_submission(attempt, transaction_hash)
        event = DecodedContractEvent(
            event_name="UnitAudited",
            transaction_hash=transaction_hash,
            log_index=0,
            block_number=101,
            block_hash=BLOCK_HASH,
            args={
                "unitId": attempt.chain_unit_id,
                "auditor": self.AUDITOR_ADDRESS,
                "physicalInventoryKg": attempt.physical_inventory_kg,
                "reportHash": bytes.fromhex(attempt.report_hash[2:]),
                "timestamp": 1_800_000_000,
            },
            contract_instance=self.registry,
        )

        def confirm_saved_event(
            transaction_id: int,
            *,
            event_handler,
            required_event_names: tuple[str, ...],
        ) -> BlockchainTransaction:
            """Apply the decoded matching event through the normal callback contract."""

            self.assertEqual(required_event_names, ("UnitAudited",))
            event_handler(transaction_record, event)
            return confirm_transaction(transaction_record, 101, BLOCK_HASH)

        with (
            patch(
                "audits.services.blockchain.confirm_transaction_from_chain",
                side_effect=confirm_saved_event,
            ) as confirm_chain,
            patch(
                "audits.services.blockchain._audit_confirmation_is_canonical",
                return_value=True,
            ),
        ):
            first = confirm_unit_audit_submission(attempt.pk)
            second = confirm_unit_audit_submission(attempt.pk)

        attempt.refresh_from_db()
        attempt.report.refresh_from_db()
        transaction_record.refresh_from_db()
        self.assertEqual(first.status, "confirmed")
        self.assertEqual(second.status, "confirmed")
        self.assertEqual(confirm_chain.call_count, 2)
        self.assertEqual(attempt.report.status, UnitAuditReport.Status.CONFIRMED)
        self.assertEqual(transaction_record.status, BlockchainTransaction.Status.CONFIRMED)
        self.assertFalse(attempt.is_open)
        self.assertEqual(
            UnitAuditTransactionAttempt.objects.filter(transaction=transaction_record).count(),
            1,
        )

    def test_mismatched_event_moves_report_to_review(self) -> None:
        """Do not leave a submitted report looking pending after event mismatch."""

        attempt = self.prepare_attempt()
        with patch(
            "audits.services.blockchain._load_chain_assignment_state",
            return_value=(self.chain_context(), self.OWNER_ADDRESS, self.AUDITOR_ADDRESS),
        ):
            mark_unit_audit_submission_started(attempt.pk)
        attempt.refresh_from_db()
        submit_transaction(attempt.transaction, "0x" + "dd" * 32)
        with patch(
            "audits.services.blockchain.confirm_transaction_from_chain",
            side_effect=RequiredContractEventMissing("event mismatch"),
        ):
            result = confirm_unit_audit_submission(attempt.pk)
        attempt.report.refresh_from_db()
        attempt.refresh_from_db()

        self.assertEqual(result.status, "needs_review")
        self.assertEqual(attempt.report.status, UnitAuditReport.Status.NEEDS_REVIEW)
        self.assertFalse(attempt.is_open)

    def test_private_pdf_requires_company_and_auditor_scope(self) -> None:
        """Stream the report only to this company's admin or unit auditor."""

        report = self.save_draft()
        self.client.force_login(self.auditor)
        response = self.client.get(
            reverse(
                "companies:audits:report_file",
                kwargs={
                    "company_id": self.company.pk,
                    "unit_id": self.unit.pk,
                    "report_id": report.pk,
                },
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response["Content-Type"], "application/pdf")

        receiver = User.objects.create_user(username="report-file-receiver", password="test-pass")
        receiver_membership = CompanyMembership.objects.create(company=self.company, user=receiver)
        MembershipRole.objects.create(
            membership=receiver_membership,
            role=MembershipRole.Role.RECEIVING,
            granted_by=self.grantor,
        )
        self.client.force_login(receiver)
        denied = self.client.get(
            reverse(
                "companies:audits:report_file",
                kwargs={
                    "company_id": self.company.pk,
                    "unit_id": self.unit.pk,
                    "report_id": report.pk,
                },
            )
        )
        self.assertEqual(denied.status_code, 403)

    def test_reorganized_confirmation_removes_confirmed_state(self) -> None:
        """Move a confirmed audit to review when its saved block is no longer canonical."""

        attempt = self.prepare_attempt()
        with patch(
            "audits.services.blockchain._load_chain_assignment_state",
            return_value=(self.chain_context(), self.OWNER_ADDRESS, self.AUDITOR_ADDRESS),
        ):
            mark_unit_audit_submission_started(attempt.pk)
        attempt.refresh_from_db()
        transaction_record = submit_transaction(attempt.transaction, "0x" + "ee" * 32)
        report = attempt.report
        report.status = UnitAuditReport.Status.CONFIRMED
        report.confirmed_at = timezone.now()
        report.save(update_fields=("status", "confirmed_at", "updated_at"))
        transaction_record = confirm_transaction(transaction_record, 101, BLOCK_HASH)
        web3 = Mock()
        web3.eth.get_block.return_value = {"hash": Web3.to_bytes(hexstr="0x" + "ff" * 32)}

        with patch("audits.services.blockchain.connect_to_rpc", return_value=web3):
            result = confirm_unit_audit_submission(attempt.pk)
        report.refresh_from_db()
        transaction_record.refresh_from_db()

        self.assertEqual(result.status, "needs_review")
        self.assertEqual(report.status, UnitAuditReport.Status.NEEDS_REVIEW)
        self.assertEqual(transaction_record.status, BlockchainTransaction.Status.REORGED)


class UnitAuditResolutionTests(TestCase):
    """Check the chain registration reference used to resolve the audit."""

    def setUp(self) -> None:
        self.company = Company.objects.create(
            legal_name="Resolution Company",
            cnpj="11444777000323",
        )
        self.unit = Unit.objects.create(
            company=self.company,
            name="Main Warehouse",
            code="MAIN",
            cnpj="11444777000595",
            registration_hash=UNIT_REGISTRATION_HASH,
            chain_unit_id=1,
        )
        self.network = Network.objects.create(
            name="Local test network",
            chain_id=31337,
            rpc_url="http://127.0.0.1:8545",
        )
        self.registry = ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=ContractInstance.Kind.UNIT_REGISTRY,
            address="0x1111111111111111111111111111111111111111",
            version="audit-test-1",
        )
        self.soja_coin_instance = ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=ContractInstance.Kind.SOJA_COIN,
            address="0x2222222222222222222222222222222222222222",
            version="audit-test-1",
        )

    def create_confirmed_registration(self) -> UnitRegistrationAttempt:
        """Create a registration attempt that points to the saved registry."""

        now = timezone.now()
        transaction = BlockchainTransaction.objects.create(
            company=self.company,
            network=self.network,
            contract=self.registry,
            operation_type=UNIT_REGISTRATION_OPERATION_TYPE,
            sender_address="0x2222222222222222222222222222222222222222",
            transaction_hash=TRANSACTION_HASH,
            status=BlockchainTransaction.Status.CONFIRMED,
            block_number=1,
            block_hash=BLOCK_HASH,
            submitted_at=now,
            confirmed_at=now,
        )
        return UnitRegistrationAttempt.objects.create(
            unit=self.unit,
            transaction=transaction,
            unit_code=self.unit.code,
            registration_hash=self.unit.registration_hash,
            prepared_data="0x1234",
            is_open=False,
        )

    def test_missing_chain_id_does_not_query_rpc(self) -> None:
        """Avoid an RPC call while the unit has no confirmed chain ID."""

        self.unit.chain_unit_id = None
        self.unit.save(update_fields=("chain_unit_id", "updated_at"))
        with patch("audits.services.unit_status.connect_to_rpc") as connect_to_rpc:
            snapshot = read_unit_audit_snapshot(self.unit)

        self.assertEqual(snapshot.source, "not_registered")
        connect_to_rpc.assert_not_called()

    def test_saved_attempt_selects_its_own_deployment_and_rejects_anvil(self) -> None:
        """Use the recorded deployment and refuse a non-BNB chain for this page."""

        self.create_confirmed_registration()
        with patch("audits.services.unit_status.connect_to_rpc") as connect_to_rpc:
            snapshot = read_unit_audit_snapshot(self.unit)

        self.assertEqual(snapshot.source, "wrong_network")
        self.assertEqual(snapshot.registry_address, self.registry.address_normalized)
        self.assertEqual(snapshot.chain_unit_id, self.unit.chain_unit_id)
        connect_to_rpc.assert_not_called()

    def test_rpc_failure_preserves_the_saved_registry_reference(self) -> None:
        """Keep local deployment details visible when BNB RPC is unavailable."""

        self.network.chain_id = 97
        self.network.save(update_fields=("chain_id", "updated_at"))
        self.create_confirmed_registration()

        with patch(
            "audits.services.unit_status.connect_to_rpc",
            side_effect=ConnectionError("RPC unavailable"),
        ):
            snapshot = read_unit_audit_snapshot(self.unit)

        self.assertEqual(snapshot.source, "rpc_unavailable")
        self.assertEqual(snapshot.registry_address, self.registry.address_normalized)
        self.assertEqual(snapshot.chain_id, 97)

    def test_confirmed_unit_without_attempt_does_not_guess_active_registry(self) -> None:
        """Do not infer a deployment from an ID that may repeat on another contract."""

        with patch("audits.services.unit_status.connect_to_rpc") as connect_to_rpc:
            snapshot = read_unit_audit_snapshot(self.unit)

        self.assertEqual(snapshot.source, "registration_missing")
        self.assertEqual(snapshot.chain_unit_id, self.unit.chain_unit_id)
        self.assertEqual(snapshot.registry_address, "")
        connect_to_rpc.assert_not_called()

    def test_latest_attempt_must_match_the_unit_identity(self) -> None:
        """Do not query a registration whose saved hash no longer matches the unit."""

        self.create_confirmed_registration()
        self.unit.registration_hash = "0x" + "22" * 32
        self.unit.save(update_fields=("registration_hash", "updated_at"))

        with patch("audits.services.unit_status.connect_to_rpc") as connect_to_rpc:
            snapshot = read_unit_audit_snapshot(self.unit)

        self.assertEqual(snapshot.source, "registration_unconfirmed")
        connect_to_rpc.assert_not_called()

    def test_load_context_checks_the_two_contracts_are_linked(self) -> None:
        """Read the exact saved registry and reject a mismatched SojaCoin link."""

        attempt = self.create_confirmed_registration()
        web3 = Mock()
        web3.eth.get_block.return_value = {"number": 123, "timestamp": 1_800_000_000}
        web3.eth.get_code.return_value = b"\x01"

        registry_contract = Mock()
        registry_contract.functions.sojaCoin.return_value.call.return_value = (
            self.soja_coin_instance.address_normalized
        )
        soja_coin_contract = Mock()
        soja_coin_contract.functions.unitRegistry.return_value.call.return_value = (
            self.registry.address_normalized
        )

        with (
            patch("audits.services.unit_status.connect_to_rpc", return_value=web3),
            patch(
                "audits.services.unit_status.bind_contract_to_web3",
                side_effect=[registry_contract, soja_coin_contract],
            ),
        ):
            context = _load_contract_context(self.unit, attempt)

        self.assertEqual(context.block_number, 123)
        self.assertEqual(context.registry, registry_contract)
        self.assertEqual(
            context.soja_coin_instance,
            self.soja_coin_instance,
        )

        soja_coin_contract.functions.unitRegistry.return_value.call.return_value = (
            "0x7777777777777777777777777777777777777777"
        )
        with (
            patch("audits.services.unit_status.connect_to_rpc", return_value=web3),
            patch(
                "audits.services.unit_status.bind_contract_to_web3",
                side_effect=[registry_contract, soja_coin_contract],
            ),
        ):
            with self.assertRaises(AuditDataMismatch):
                _load_contract_context(self.unit, attempt)

        self.assertEqual(web3.eth.get_block.call_args.args, ("latest",))
        self.assertEqual(web3.eth.get_code.call_count, 4)


class UnitAuditSnapshotTests(TestCase):
    """Check snapshot calculations without sending transactions to an RPC."""

    class CallResult:
        """Stand in for a Web3 contract function call result."""

        def __init__(self, value: object) -> None:
            self.value = value

        def call(self, *, block_identifier: int) -> object:
            """Return a predetermined value for the pinned block."""

            return self.value

    class RegistryFunctions:
        """Expose only the read methods consumed by the status service."""

        def __init__(self, values: dict[str, object]) -> None:
            self.values = values

        def unitIdByCode(self, _code: bytes) -> "UnitAuditSnapshotTests.CallResult":
            return UnitAuditSnapshotTests.CallResult(self.values["unit_id"])

        def units(self, _unit_id: int) -> "UnitAuditSnapshotTests.CallResult":
            return UnitAuditSnapshotTests.CallResult(self.values["unit"])

        def auditorByUnit(self, _unit_id: int) -> "UnitAuditSnapshotTests.CallResult":
            return UnitAuditSnapshotTests.CallResult(self.values["auditor"])

        def lastAuditAt(self) -> "UnitAuditSnapshotTests.CallResult":
            return UnitAuditSnapshotTests.CallResult(self.values["global_last_audit"])

        def activeUnitCount(self) -> "UnitAuditSnapshotTests.CallResult":
            return UnitAuditSnapshotTests.CallResult(self.values["active_unit_count"])

        def AUDIT_PERIOD(self) -> "UnitAuditSnapshotTests.CallResult":
            return UnitAuditSnapshotTests.CallResult(self.values["audit_period"])

        def allUnitAuditsCurrent(self) -> "UnitAuditSnapshotTests.CallResult":
            return UnitAuditSnapshotTests.CallResult(self.values["all_current"])

    class RegistryContract:
        """Provide a small object matching the contract's ``functions`` API."""

        def __init__(self, values: dict[str, object]) -> None:
            self.functions = UnitAuditSnapshotTests.RegistryFunctions(values)

    def setUp(self) -> None:
        self.company = Company.objects.create(
            legal_name="Snapshot Company",
            cnpj="11444777000676",
        )
        self.unit = Unit.objects.create(
            company=self.company,
            name="Snapshot Warehouse",
            code="SNAPSHOT",
            cnpj="11444777000757",
            registration_hash=UNIT_REGISTRATION_HASH,
            chain_unit_id=4,
        )
        self.network = Network.objects.create(
            name="BNB Smart Chain Testnet",
            chain_id=97,
            rpc_url="https://rpc.example.invalid",
        )
        self.registry_instance = ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=ContractInstance.Kind.UNIT_REGISTRY,
            address="0x3333333333333333333333333333333333333333",
            version="audit-test-1",
        )
        self.soja_coin_instance = ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=ContractInstance.Kind.SOJA_COIN,
            address="0x4444444444444444444444444444444444444444",
            version="audit-test-1",
        )
        self.transaction = BlockchainTransaction.objects.create(
            company=self.company,
            network=self.network,
            contract=self.registry_instance,
            operation_type=UNIT_REGISTRATION_OPERATION_TYPE,
            sender_address="0x5555555555555555555555555555555555555555",
            transaction_hash=TRANSACTION_HASH,
            status=BlockchainTransaction.Status.CONFIRMED,
            block_number=1,
            block_hash=BLOCK_HASH,
            submitted_at=timezone.now(),
            confirmed_at=timezone.now(),
        )
        self.attempt = UnitRegistrationAttempt.objects.create(
            unit=self.unit,
            transaction=self.transaction,
            unit_code=self.unit.code,
            registration_hash=self.unit.registration_hash,
            prepared_data="0x1234",
            is_open=False,
        )

    def _context(
        self,
        *,
        unit_id: int = 4,
        last_audit: int = 1_000_000,
        block_timestamp: int = 1_000_000 + 60 * 24 * 60 * 60 - 8 * 24 * 60 * 60,
        active: bool = True,
    ) -> AuditContractContext:
        """Build a pinned fake contract state for one read-only snapshot."""

        audit_period = 60 * 24 * 60 * 60
        unit_code = self.unit.code.encode("utf-8").ljust(32, b"\x00")
        report_hash = bytes.fromhex("22" * 32)
        registry = self.RegistryContract(
            {
                "unit_id": unit_id,
                "unit": (
                    unit_code,
                    bytes.fromhex(UNIT_REGISTRATION_HASH[2:]),
                    report_hash,
                    42_589 * MILLIGRAMS_PER_KILOGRAM,
                    last_audit,
                    active,
                ),
                "auditor": "0x6666666666666666666666666666666666666666",
                "global_last_audit": last_audit,
                "active_unit_count": 1,
                "audit_period": audit_period,
                "all_current": True,
            }
        )
        return AuditContractContext(
            block_number=999,
            block_timestamp=block_timestamp,
            registry=registry,  # type: ignore[arg-type]
            soja_coin_instance=self.soja_coin_instance,
        )

    def test_snapshot_uses_registered_unit_data_and_inventory_units(self) -> None:
        """Convert milligrams exactly and report the linked auditor and hash."""

        snapshot = _read_snapshot_at_block(self.unit, self.attempt, self._context())

        self.assertEqual(snapshot.source, "available")
        self.assertEqual(snapshot.registered_inventory_kg, Decimal("42589"))
        self.assertEqual(snapshot.audit_state, "valid")
        self.assertEqual(snapshot.report_hash, "0x" + "22" * 32)
        self.assertEqual(snapshot.chain_unit_id, 4)
        self.assertEqual(snapshot.observed_block_number, 999)

    def test_unit_code_mapping_must_match_saved_id(self) -> None:
        """Reject an ID lookup that points at a different unit in this registry."""

        context = self._context(unit_id=5)

        with self.assertRaises(AuditDataMismatch):
            _read_snapshot_at_block(self.unit, self.attempt, context)


class UnitAuditFreshnessTests(SimpleTestCase):
    """Match display boundaries to UnitRegistry's audit-period rule."""

    AUDIT_PERIOD = 60 * 24 * 60 * 60

    def test_missing_audit_is_waiting_and_inactive_unit_is_not_due(self) -> None:
        """Do not label a never-audited active unit as expired."""

        state, expiry = _get_unit_audit_state(
            is_active=True,
            last_audit_timestamp=0,
            audit_period=self.AUDIT_PERIOD,
            block_timestamp=1_800_000_000,
        )
        self.assertEqual((state, expiry), ("waiting", None))

        state, expiry = _get_unit_audit_state(
            is_active=False,
            last_audit_timestamp=0,
            audit_period=self.AUDIT_PERIOD,
            block_timestamp=1_800_000_000,
        )
        self.assertEqual((state, expiry), ("inactive", None))

    def test_warning_and_expiry_follow_the_contract_boundary(self) -> None:
        """Keep an audit current at the exact deadline and expire it after it."""

        last_audit = 1_700_000_000
        expiry = last_audit + self.AUDIT_PERIOD
        seven_days = 7 * 24 * 60 * 60

        state, _ = _get_unit_audit_state(
            is_active=True,
            last_audit_timestamp=last_audit,
            audit_period=self.AUDIT_PERIOD,
            block_timestamp=expiry - seven_days - 1,
        )
        self.assertEqual(state, "valid")

        state, _ = _get_unit_audit_state(
            is_active=True,
            last_audit_timestamp=last_audit,
            audit_period=self.AUDIT_PERIOD,
            block_timestamp=expiry - seven_days,
        )
        self.assertEqual(state, "expiring")

        state, due_at = _get_unit_audit_state(
            is_active=True,
            last_audit_timestamp=last_audit,
            audit_period=self.AUDIT_PERIOD,
            block_timestamp=expiry,
        )
        self.assertEqual(state, "expiring")
        self.assertEqual(due_at, datetime.fromtimestamp(expiry, tz=datetime_timezone.utc))

        state, _ = _get_unit_audit_state(
            is_active=True,
            last_audit_timestamp=last_audit,
            audit_period=self.AUDIT_PERIOD,
            block_timestamp=expiry + 1,
        )
        self.assertEqual(state, "expired")


class AuditorAssignmentServiceTests(TestCase):
    """Check candidate eligibility and the saved assignment transaction cycle."""

    owner_address = "0x" + "77" * 20
    auditor_address = "0x" + "88" * 20
    previous_auditor_address = "0x" + "00" * 20
    registration_hash = "0x" + "33" * 32
    assignment_hash = "0x" + "cc" * 32

    def setUp(self) -> None:
        self.grantor = User.objects.create_user(
            username="assignment-grantor",
            password="audit-test-password",
        )
        self.admin = User.objects.create_user(
            username="assignment-admin",
            password="audit-test-password",
        )
        self.auditor = User.objects.create_user(
            username="assignment-auditor",
            password="audit-test-password",
        )
        self.company = Company.objects.create(
            legal_name="Assignment Company",
            cnpj="11444777000404",
        )
        self.admin_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.admin,
        )
        self.auditor_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.auditor,
        )
        MembershipRole.objects.create(
            membership=self.admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=self.grantor,
        )
        MembershipRole.objects.create(
            membership=self.auditor_membership,
            role=MembershipRole.Role.AUDITOR,
            granted_by=self.admin,
        )
        self.unit = Unit.objects.create(
            company=self.company,
            name="Assignment Warehouse",
            code="ASSIGNMENT",
            cnpj="11444777000595",
            registration_hash=self.registration_hash,
            chain_unit_id=7,
        )
        UnitAccess.objects.create(
            membership=self.auditor_membership,
            unit=self.unit,
            can_audit=True,
        )
        self.network = Network.objects.create(
            name="BNB Smart Chain Testnet",
            chain_id=97,
            rpc_url="https://rpc.example.invalid",
        )
        self.registry = ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=ContractInstance.Kind.UNIT_REGISTRY,
            address="0x1111111111111111111111111111111111111111",
            version="assignment-test-1",
        )
        self.registration_transaction = BlockchainTransaction.objects.create(
            company=self.company,
            network=self.network,
            contract=self.registry,
            operation_type=UNIT_REGISTRATION_OPERATION_TYPE,
            sender_address=self.owner_address,
            transaction_hash=TRANSACTION_HASH,
            status=BlockchainTransaction.Status.CONFIRMED,
            submitted_at=timezone.now(),
            confirmed_at=timezone.now(),
            block_number=10,
            block_hash=BLOCK_HASH,
        )
        self.registration_attempt = UnitRegistrationAttempt.objects.create(
            unit=self.unit,
            transaction=self.registration_transaction,
            unit_code=self.unit.code,
            registration_hash=self.unit.registration_hash,
            prepared_data="0x1234",
            is_open=False,
        )
        self.wallet = Wallet.objects.create(
            address=self.auditor_address,
            label="Auditor wallet",
        )
        self.user_wallet = UserWallet.objects.create(
            user=self.auditor,
            wallet=self.wallet,
            verification_status=UserWallet.VerificationStatus.VERIFIED,
            verified_at=timezone.now(),
        )
        self.fake_context = SimpleNamespace(registry=Mock(), block_number=100)

    def _prepare(self):
        """Run preparation against a mocked, validated chain snapshot."""

        with (
            patch(
                "audits.services.assignments._load_chain_assignment_state",
                return_value=(
                    self.fake_context,
                    self.owner_address,
                    self.previous_auditor_address,
                ),
            ),
            patch("audits.services.assignments._check_contract_accepts_assignment"),
            patch(
                "audits.services.assignments._encode_assignment_call",
                return_value="0x123456",
            ),
        ):
            return prepare_unit_auditor_assignment(
                company_id=self.company.pk,
                unit_id=self.unit.pk,
                membership_id=self.auditor_membership.pk,
                user_wallet_id=self.user_wallet.pk,
                owner_address=self.owner_address,
                wallet_chain_id=97,
                actor=self.admin,
            )

    def test_only_active_auditor_with_unit_access_and_verified_wallet_is_listed(self) -> None:
        """Exclude a member after their unit-level audit grant is removed."""

        candidates = list_auditor_candidates(self.unit)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(
            candidates[0]["value"],
            f"{self.auditor_membership.pk}:{self.user_wallet.pk}",
        )
        self.assertEqual(candidates[0]["wallet_suffix"], self.auditor_address[-6:])

        UnitAccess.objects.filter(membership=self.auditor_membership).update(can_audit=False)
        self.assertEqual(list_auditor_candidates(self.unit), [])

    def test_zero_address_means_no_current_auditor(self) -> None:
        """Treat the contract's zero address as an empty auditor assignment."""

        self.assertEqual(current_auditor_name(self.unit, ZERO_ADDRESS), "")

    @patch("audits.views.read_unit_audit_snapshot")
    def test_assignment_button_waits_for_candidate_selection(self, read_snapshot: Mock) -> None:
        """Keep the assignment action disabled until an eligible member is selected."""

        read_snapshot.return_value = UnitAuditSnapshot(
            source="available",
            audit_state="waiting",
            network_name="BNB Smart Chain Testnet",
            chain_id=97,
            auditor_address=ZERO_ADDRESS,
            registered_inventory_kg=Decimal("0"),
            global_audits_current=False,
            active_unit_count=1,
            audit_period_days=60,
        )
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse(
                "companies:audits:unit_detail",
                kwargs={"company_id": self.company.pk, "unit_id": self.unit.pk},
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Nenhum auditor designado")
        self.assertNotContains(response, "Auditor externo")
        self.assertEqual(len(response.context["auditor_candidates"]), 1)
        self.assertRegex(
            response.content.decode(),
            r'data-assignment-action\s+disabled',
        )

    def test_prepare_saves_exact_call_and_reuses_one_open_attempt(self) -> None:
        """Create the transaction before the wallet opens and prevent duplicates."""

        first = self._prepare()
        second = self._prepare()

        self.assertEqual(first.status, "ready")
        self.assertEqual(first.transaction_data, "0x123456")
        self.assertIsNotNone(first.attempt)
        self.assertEqual(second.attempt.pk, first.attempt.pk)
        self.assertEqual(
            BlockchainTransaction.objects.filter(
                operation_type="unit_auditor_assignment"
            ).count(),
            1,
        )

    def test_prepare_requires_administrator_matching_network_and_owner(self) -> None:
        """Reject non-admin callers, another chain and an unrelated connected wallet."""

        with self.assertRaises(PermissionDenied):
            prepare_unit_auditor_assignment(
                company_id=self.company.pk,
                unit_id=self.unit.pk,
                membership_id=self.auditor_membership.pk,
                user_wallet_id=self.user_wallet.pk,
                owner_address=self.owner_address,
                wallet_chain_id=97,
                actor=self.auditor,
            )
        with self.assertRaises(ValidationError):
            prepare_unit_auditor_assignment(
                company_id=self.company.pk,
                unit_id=self.unit.pk,
                membership_id=self.auditor_membership.pk,
                user_wallet_id=self.user_wallet.pk,
                owner_address=self.owner_address,
                wallet_chain_id=56,
                actor=self.admin,
            )

        with patch(
            "audits.services.assignments._load_chain_assignment_state",
            return_value=(
                self.fake_context,
                "0x" + "99" * 20,
                self.previous_auditor_address,
            ),
        ):
            with self.assertRaisesMessage(ValidationError, "carteira dona"):
                prepare_unit_auditor_assignment(
                    company_id=self.company.pk,
                    unit_id=self.unit.pk,
                    membership_id=self.auditor_membership.pk,
                    user_wallet_id=self.user_wallet.pk,
                    owner_address=self.owner_address,
                    wallet_chain_id=97,
                    actor=self.admin,
                )

        self.assertFalse(UnitAuditorAssignmentAttempt.objects.filter(unit=self.unit).exists())

    def test_contract_permission_conflict_is_reported_before_wallet_prompt(self) -> None:
        """Detect inventory permissions that cannot coexist with the auditor role."""

        functions = Mock()
        for name, value in (
            ("PERMISSION_RECEIVE_SOYBEANS", 1),
            ("PERMISSION_ISSUE_SJC", 2),
            ("PERMISSION_AUTHORIZE_WITHDRAWAL", 4),
            ("PERMISSION_COMPLETE_WITHDRAWAL", 8),
            ("PERMISSION_TRANSFER_INVENTORY", 32),
        ):
            getattr(functions, name).return_value.call.return_value = value
        functions.permissionsGeneral.return_value.call.return_value = 1
        functions.permissionsByUnit.return_value.call.return_value = 0

        with self.assertRaisesMessage(ValidationError, "movimentar estoque"):
            _check_contract_accepts_assignment(
                contract=SimpleNamespace(functions=functions),
                unit_id=7,
                target=self.auditor_address,
                owner=self.owner_address,
                block_number=100,
            )
        functions.setUnitAuditor.assert_not_called()

    def test_returned_hash_is_saved_while_rpc_catches_up_and_cannot_be_swapped(self) -> None:
        """Keep an unknown wallet hash on one attempt and require the same hash again."""

        from web3.exceptions import TransactionNotFound

        prepared = self._prepare()
        attempt = prepared.attempt
        mark_auditor_assignment_submission_started(attempt.pk)
        attempt.refresh_from_db()
        web3 = Mock()
        web3.eth.get_transaction.side_effect = TransactionNotFound("pending in RPC")
        with patch("audits.services.assignments.connect_to_rpc", return_value=web3):
            first = register_auditor_assignment_transaction_hash(
                attempt_id=attempt.pk,
                transaction_hash=self.assignment_hash,
            )
            retry = register_auditor_assignment_transaction_hash(
                attempt_id=attempt.pk,
                transaction_hash=self.assignment_hash,
            )

        self.assertIsNone(first)
        self.assertIsNone(retry)
        attempt.refresh_from_db()
        self.assertEqual(attempt.returned_transaction_hash, self.assignment_hash)
        self.assertEqual(attempt.transaction.status, BlockchainTransaction.Status.PREPARED)
        with self.assertRaisesMessage(ValidationError, "mesma hash"):
            register_auditor_assignment_transaction_hash(
                attempt_id=attempt.pk,
                transaction_hash="0x" + "dd" * 32,
            )

    def test_hash_submission_confirmation_and_reorganization_keep_history(self) -> None:
        """Validate the event, confirm the attempt, and flag it if its block is reorged."""

        prepared = self._prepare()
        attempt = prepared.attempt
        mark_auditor_assignment_submission_started(attempt.pk)
        web3 = Mock()
        web3.eth.get_transaction.return_value = {
            "hash": bytes.fromhex(self.assignment_hash[2:]),
            "from": self.owner_address,
            "to": self.registry.address_normalized,
            "chainId": 97,
            "value": 0,
            "input": "0x123456",
        }
        with patch("audits.services.assignments.connect_to_rpc", return_value=web3):
            submitted = register_auditor_assignment_transaction_hash(
                attempt_id=attempt.pk,
                transaction_hash=self.assignment_hash,
            )
        self.assertEqual(submitted.status, BlockchainTransaction.Status.SUBMITTED)

        event = DecodedContractEvent(
            event_name="UnitAuditorSet",
            transaction_hash=self.assignment_hash,
            log_index=0,
            block_number=101,
            block_hash="0x" + "de" * 32,
            args={
                "unitId": 7,
                "auditorPrevious": self.previous_auditor_address,
                "newAuditor": self.auditor_address,
                "setBy": self.owner_address,
            },
            contract_instance=self.registry,
        )
        handle_unit_auditor_set_event(submitted, event)
        mismatched = DecodedContractEvent(
            event_name=event.event_name,
            transaction_hash=event.transaction_hash,
            log_index=event.log_index,
            block_number=event.block_number,
            block_hash=event.block_hash,
            args={**event.args, "newAuditor": "0x" + "99" * 20},
            contract_instance=self.registry,
        )
        with self.assertRaises(RequiredContractEventMissing):
            handle_unit_auditor_set_event(submitted, mismatched)

        confirmed = confirm_transaction(
            submitted,
            block_number=101,
            block_hash=event.block_hash,
        )
        attempt.refresh_from_db()
        self.assertEqual(confirmed.status, BlockchainTransaction.Status.CONFIRMED)
        self.assertFalse(attempt.is_open)

        mark_transaction_reorged(confirmed, "Test reorganization")
        attempt.refresh_from_db()
        self.assertTrue(attempt.needs_review)
        self.assertEqual(attempt.transaction.status, BlockchainTransaction.Status.REORGED)

    def test_confirmation_marks_missing_event_for_review(self) -> None:
        """Do not report success when the successful receipt lacks UnitAuditorSet."""

        prepared = self._prepare()
        attempt = prepared.attempt
        mark_auditor_assignment_submission_started(attempt.pk)
        attempt.refresh_from_db()
        attempt.returned_transaction_hash = self.assignment_hash
        attempt.save(update_fields=("returned_transaction_hash", "updated_at"))
        submitted = BlockchainTransaction.objects.get(pk=attempt.transaction_id)
        submitted.transaction_hash = self.assignment_hash
        submitted.submitted_at = timezone.now()
        submitted.status = BlockchainTransaction.Status.SUBMITTED
        submitted.save()

        with patch(
            "audits.services.assignments.confirm_transaction_from_chain",
            side_effect=RequiredContractEventMissing("Expected event missing"),
        ):
            result = confirm_unit_auditor_assignment(attempt.pk)

        self.assertEqual(result.status, "needs_review")
        attempt.refresh_from_db()
        self.assertTrue(attempt.needs_review)
        self.assertTrue(attempt.is_open)


class AuditorAssignmentViewTests(TestCase):
    """Protect assignment operations by administrator, company and unit scope."""

    def setUp(self) -> None:
        self.grantor = User.objects.create_user(username="route-grantor", password="password")
        self.admin = User.objects.create_user(username="route-admin", password="password")
        self.member = User.objects.create_user(username="route-member", password="password")
        self.company = Company.objects.create(
            legal_name="Route Company",
            cnpj="11444777000676",
        )
        self.admin_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.admin,
        )
        self.member_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.member,
        )
        MembershipRole.objects.create(
            membership=self.admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=self.grantor,
        )
        MembershipRole.objects.create(
            membership=self.member_membership,
            role=MembershipRole.Role.AUDITOR,
            granted_by=self.admin,
        )
        self.unit = Unit.objects.create(
            company=self.company,
            name="Route Warehouse",
            code="ROUTE",
            cnpj="11444777000757",
        )
        self.prepare_url = reverse(
            "companies:audits:assignment_prepare",
            kwargs={"company_id": self.company.pk, "unit_id": self.unit.pk},
        )

    def test_assignment_endpoint_requires_company_administrator(self) -> None:
        """A unit auditor cannot submit the owner's designation operation."""

        self.client.force_login(self.member)
        response = self.client.post(self.prepare_url, {})
        self.assertEqual(response.status_code, 403)

    def test_prepare_endpoint_hides_units_outside_the_url_company(self) -> None:
        """An administrator cannot use an assignment route to cross company scope."""

        other_company = Company.objects.create(
            legal_name="Other Route Company",
            cnpj="11444777000838",
        )
        other_unit = Unit.objects.create(
            company=other_company,
            name="Other Warehouse",
            code="OTHER",
            cnpj="11444777000919",
        )
        url = reverse(
            "companies:audits:assignment_prepare",
            kwargs={"company_id": self.company.pk, "unit_id": other_unit.pk},
        )
        self.client.force_login(self.admin)
        response = self.client.post(url, {"target": "1:1", "wallet_chain_id": "97"})
        self.assertEqual(response.status_code, 404)
