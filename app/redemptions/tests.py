"""Focused tests for redemption model invariants, constraints and immutability."""

from __future__ import annotations

import hashlib
import json
import tempfile
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from eth_account import Account
from web3 import Web3
from web3.exceptions import TransactionNotFound

from accounts.models import UserWallet, Wallet
from blockchain.models import BlockchainTransaction, ContractInstance, Network
from blockchain.services import transaction_confirmation
from blockchain.services.contracts import load_contract_abi
from companies.models import Company, CompanyMembership, MembershipRole, Unit, UnitAccess
from participants.models import Participant, ParticipantTerms, ParticipantTermsDocument

from .models import (
    MG_PER_SJC_UNIT,
    REDEMPTION_OPERATION_TYPE,
    WITHDRAWAL_PERIOD_SECONDS,
    Redemption,
    RedemptionAttempt,
    RedemptionParticipantLink,
    RedemptionReturnDocument,
)
from .services import hash_link_token, request_email
from .services.creation import (
    create_redemption_request,
    sjc_decimal_to_minimal_units,
)
from .utils import session_token_key


User = get_user_model()
PARTICIPANT_WALLET = Account.from_key("0x" + "01" * 32)
AUTHORIZER_WALLET = Account.from_key("0x" + "02" * 32)
COMPLETER_WALLET = Account.from_key("0x" + "03" * 32)
SAMPLE_NFE_KEY = "35260411222333000181550010000001231000001234"
SAMPLE_NFE_HASH = Web3.to_hex(Web3.keccak(text=SAMPLE_NFE_KEY)).lower()
SAMPLE_PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"


class RedemptionModelsTestCase(TestCase):
    """Verify domain rules, contract arithmetic and audit protections on models."""

    def setUp(self) -> None:
        """Build isolated company, unit, participant, user and contract fixtures."""

        self.user = User.objects.create_user(
            username="redemption-operator",
            password="test-password",
        )
        self.company = Company.objects.create(
            legal_name="Armazém Modelo S.A.",
            trade_name="Armazém Modelo",
            cnpj="11222333000181",
        )
        self.network = Network.objects.create(
            name="BSC Testnet",
            chain_id=97,
            rpc_url="https://data-seed-prebsc-1-s1.bnbchain.org:8545",
        )
        self.unit = Unit.objects.create(
            company=self.company,
            name="Unidade Matriz",
            code="UN-01",
            cnpj="11222333000181",
            chain_unit_id=1,
        )
        self.participant = Participant.objects.create(
            company=self.company,
            name="Produtor Teste",
            wallet_address=PARTICIPANT_WALLET.address,
            created_by=self.user,
        )
        self.soja_coin = self._contract(ContractInstance.Kind.SOJA_COIN, "11")
        self.unit_registry = self._contract(ContractInstance.Kind.UNIT_REGISTRY, "22")
        self.redemptions_module = self._contract(
            ContractInstance.Kind.SOJA_COIN_REDEMPTIONS, "33"
        )

    def _contract(self, kind: str, address_byte: str) -> ContractInstance:
        """Create a deployment fixture scoped to the test company and network."""

        return ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=kind,
            address="0x" + address_byte * 20,
            version="test-v1",
        )

    def _create_redemption(self, **overrides: object) -> Redemption:
        """Create a valid Redemption record with sensible defaults."""

        defaults: dict[str, object] = {
            "company": self.company,
            "unit": self.unit,
            "participant": self.participant,
            "origin": Redemption.Origin.WAREHOUSE_ERP,
            "created_by": self.user,
            "network": self.network,
            "soja_coin": self.soja_coin,
            "unit_registry": self.unit_registry,
            "redemptions_module": self.redemptions_module,
            "unit_chain_id": 1,
            "holder_address": PARTICIPANT_WALLET.address,
            "requested_amount_sjc": 1_500_000,  # 1.50 SJC = 90 kg
        }
        defaults.update(overrides)
        return Redemption.objects.create(**defaults)

    def test_redemption_derives_mass_and_supports_fractional_two_decimal_sjc(self) -> None:
        """Ensure requested_mass_mg and decimal formatting stay exact for 2-decimal SJC."""

        redemption = self._create_redemption(requested_amount_sjc=1_500_000)

        self.assertIsNotNone(redemption.created_at)
        self.assertIsNotNone(redemption.updated_at)
        self.assertEqual(redemption.requested_mass_mg, 1_500_000 * MG_PER_SJC_UNIT)
        self.assertEqual(redemption.requested_amount_decimal, Decimal("1.5"))
        self.assertEqual(redemption.holder_address, PARTICIPANT_WALLET.address.lower())
        self.assertEqual(redemption.status, Redemption.Status.AWAITING_PARTICIPANT)

    def test_redemption_supports_future_participant_portal_without_erp_creator(self) -> None:
        """Allow participant-portal origin without created_by while requiring it for ERP."""

        with self.assertRaises(ValidationError):
            self._create_redemption(origin=Redemption.Origin.WAREHOUSE_ERP, created_by=None)

        portal_redemption = self._create_redemption(
            origin=Redemption.Origin.PARTICIPANT_PORTAL,
            created_by=None,
        )
        self.assertEqual(portal_redemption.origin, Redemption.Origin.PARTICIPANT_PORTAL)

    def test_local_cancellation_uses_single_canceled_status_without_chain_id(self) -> None:
        """Allow canceling an awaiting redemption locally and distinguish it via property."""

        redemption = self._create_redemption()
        redemption.status = Redemption.Status.CANCELED
        redemption.canceled_by = self.user
        redemption.canceled_at = timezone.now()
        redemption.cancel_reason = "Solicitado encerramento antes do envio à rede."
        redemption.save()

        self.assertTrue(redemption.is_local_only_cancellation)
        self.assertIsNone(redemption.chain_redemption_id)

    def test_authorization_computes_arbitration_deadline_and_enforces_role_separation(self) -> None:
        """Validate 7-day deadline calculation, rounding math, NF-e hash and role separation."""

        redemption = self._create_redemption(
            chain_redemption_id=12,
            status=Redemption.Status.REQUESTED,
            requested_at=timezone.now(),
        )
        auth_block_ts = int((timezone.now() - timedelta(days=8)).timestamp())

        # Skipping submission state must be rejected.
        redemption.status = Redemption.Status.AUTHORIZED
        redemption.authorized_by = self.user
        redemption.authorized_by_address = AUTHORIZER_WALLET.address
        redemption.authorized_block_timestamp = auth_block_ts
        redemption.authorized_at = timezone.now()
        with self.assertRaises(ValidationError):
            redemption.save()

        redemption.refresh_from_db()
        redemption.status = Redemption.Status.AUTHORIZATION_SUBMITTED
        redemption.save()

        redemption.status = Redemption.Status.AUTHORIZED
        redemption.authorized_by = self.user
        redemption.authorized_by_address = AUTHORIZER_WALLET.address
        redemption.authorized_block_timestamp = auth_block_ts
        redemption.authorized_at = timezone.now()
        redemption.save()

        self.assertEqual(
            int(redemption.arbitration_eligible_at.timestamp()),
            auth_block_ts + WITHDRAWAL_PERIOD_SECONDS,
        )
        self.assertTrue(redemption.arbitration_deadline_reached)

        redemption.status = Redemption.Status.COMPLETION_SUBMITTED
        redemption.save()

        # Authorizer cannot complete a normal withdrawal.
        redemption.status = Redemption.Status.COMPLETED
        redemption.completed_by = self.user
        redemption.completed_by_address = AUTHORIZER_WALLET.address
        redemption.delivered_weight_kg = 60
        redemption.burned_amount_sjc = 1_000_000
        redemption.returned_amount_sjc = 500_000
        redemption.return_tax_invoice_key = SAMPLE_NFE_KEY
        redemption.completed_at = timezone.now()
        with self.assertRaises(ValidationError):
            redemption.save()

        # Distinct completer wallet succeeds and derives NF-e Keccak-256 hash.
        redemption.completed_by_address = COMPLETER_WALLET.address
        redemption.save()
        self.assertEqual(redemption.return_tax_invoice_hash, SAMPLE_NFE_HASH)

    def test_completed_settlement_rejects_wrong_ceil_rounding_and_deletes(self) -> None:
        """Enforce Solidity ceil(delivered_mg / 60) math and non-deletable audit history."""

        redemption = self._create_redemption(
            chain_redemption_id=19,
            requested_amount_sjc=1_700_000,  # 102 kg
            status=Redemption.Status.AUTHORIZED,
            authorized_by_address=AUTHORIZER_WALLET.address,
            authorized_block_timestamp=1_700_000_000,
            authorized_at=timezone.now(),
        )
        redemption.status = Redemption.Status.COMPLETION_SUBMITTED
        redemption.save()

        # 100 kg = 100_000_000 mg; ceil(100_000_000 / 60) = 1_666_667 minimal units.
        redemption.status = Redemption.Status.COMPLETED
        redemption.completed_by_address = COMPLETER_WALLET.address
        redemption.delivered_weight_kg = 100
        redemption.burned_amount_sjc = 1_666_666  # 1 unit short of ceil
        redemption.returned_amount_sjc = 33_334
        redemption.return_tax_invoice_key = SAMPLE_NFE_KEY
        redemption.completed_at = timezone.now()
        with self.assertRaises(ValidationError):
            redemption.save()

        redemption.burned_amount_sjc = 1_666_667
        redemption.returned_amount_sjc = 33_333
        redemption.save()

        with self.assertRaises(ValidationError):
            redemption.delete()

    def test_return_document_validates_pdf_hash_and_parent_status(self) -> None:
        """Require authorized state before upload and verify Keccak-256 PDF integrity."""

        awaiting = self._create_redemption()
        with tempfile.TemporaryDirectory() as media_dir, override_settings(MEDIA_ROOT=media_dir):
            pdf = SimpleUploadedFile("nf_retorno.pdf", SAMPLE_PDF_BYTES, content_type="application/pdf")
            with self.assertRaises(ValidationError):
                RedemptionReturnDocument.objects.create(
                    redemption=awaiting,
                    kind=RedemptionReturnDocument.Kind.RETURN_TAX_INVOICE,
                    original_filename="nf_retorno.pdf",
                    pdf_file=pdf,
                    uploaded_by=self.user,
                )

            authorized = self._create_redemption(
                chain_redemption_id=25,
                status=Redemption.Status.AUTHORIZED,
                authorized_by_address=AUTHORIZER_WALLET.address,
                authorized_block_timestamp=1_700_000_000,
                authorized_at=timezone.now(),
            )
            doc = RedemptionReturnDocument.objects.create(
                redemption=authorized,
                kind=RedemptionReturnDocument.Kind.RETURN_TAX_INVOICE,
                original_filename="nf_retorno.pdf",
                pdf_file=SimpleUploadedFile(
                    "nf_retorno.pdf", SAMPLE_PDF_BYTES, content_type="application/pdf"
                ),
                uploaded_by=self.user,
            )
            self.assertEqual(
                doc.file_hash,
                Web3.to_hex(Web3.keccak(primitive=SAMPLE_PDF_BYTES)).lower(),
            )
            self.assertEqual(doc.size_bytes, len(SAMPLE_PDF_BYTES))

    def test_participant_link_and_attempt_enforce_single_open_action_and_portal_compat(self) -> None:
        """Enforce unique open link/attempt constraints and allow portal or bearer requests."""

        redemption = self._create_redemption()
        token_hash = hashlib.sha256(b"secret-bearer-token").hexdigest()
        link = RedemptionParticipantLink.objects.create(
            redemption=redemption,
            purpose=RedemptionParticipantLink.Purpose.REQUEST_REDEMPTION,
            token_hash=token_hash,
            expires_at=timezone.now() + timedelta(days=2),
            created_by=self.user,
        )
        self.assertTrue(link.is_usable)

        # Duplicate open link for the same redemption and purpose must fail DB constraint.
        second_link = RedemptionParticipantLink(
            redemption=redemption,
            purpose=RedemptionParticipantLink.Purpose.REQUEST_REDEMPTION,
            token_hash=hashlib.sha256(b"other-token").hexdigest(),
            expires_at=timezone.now() + timedelta(days=2),
            created_by=self.user,
        )
        with patch.object(RedemptionParticipantLink, "full_clean", return_value=None):
            with self.assertRaises(IntegrityError), transaction.atomic():
                second_link.save()

        tx = BlockchainTransaction.objects.create(
            company=self.company,
            network=self.network,
            contract=self.soja_coin,
            operation_type=REDEMPTION_OPERATION_TYPE,
            sender_address=PARTICIPANT_WALLET.address,
        )
        attempt = RedemptionAttempt.objects.create(
            redemption=redemption,
            transaction=tx,
            link=link,
            requested_by=None,
            kind=RedemptionAttempt.Kind.REQUEST,
            sender_address=PARTICIPANT_WALLET.address,
            prepared_data="0x1234abcd",
            expected_arguments={"amount_sjc": 1_500_000, "unit_chain_id": 1},
        )
        self.assertEqual(attempt.status, BlockchainTransaction.Status.PREPARED)

        # Duplicate open attempt for the same action must fail DB constraint.
        duplicate_tx = BlockchainTransaction.objects.create(
            company=self.company,
            network=self.network,
            contract=self.soja_coin,
            operation_type=REDEMPTION_OPERATION_TYPE,
            sender_address=PARTICIPANT_WALLET.address,
        )
        duplicate_attempt = RedemptionAttempt(
            redemption=redemption,
            transaction=duplicate_tx,
            link=link,
            requested_by=None,
            kind=RedemptionAttempt.Kind.REQUEST,
            sender_address=PARTICIPANT_WALLET.address,
            prepared_data="0x1234abcd",
            expected_arguments={"amount_sjc": 1_500_000, "unit_chain_id": 1},
        )
        with patch.object(RedemptionAttempt, "full_clean", return_value=None):
            with self.assertRaises(IntegrityError), transaction.atomic():
                duplicate_attempt.save()

        # Future portal flow: request attempt can use requested_by without link.
        portal_redemption = self._create_redemption(
            origin=Redemption.Origin.PARTICIPANT_PORTAL,
            created_by=None,
        )
        portal_tx = BlockchainTransaction.objects.create(
            company=self.company,
            network=self.network,
            contract=self.soja_coin,
            operation_type=REDEMPTION_OPERATION_TYPE,
            sender_address=PARTICIPANT_WALLET.address,
        )
        portal_attempt = RedemptionAttempt.objects.create(
            redemption=portal_redemption,
            transaction=portal_tx,
            link=None,
            requested_by=self.user,
            kind=RedemptionAttempt.Kind.REQUEST,
            sender_address=PARTICIPANT_WALLET.address,
            prepared_data="0x1234abcd",
            expected_arguments={"amount_sjc": 1_500_000, "unit_chain_id": 1},
        )
        self.assertIsNone(portal_attempt.link)
        self.assertEqual(portal_attempt.requested_by, self.user)


class RedemptionCreationServiceAndViewTestCase(TestCase):
    """Verify local redemption creation service, decimal conversion and create view."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="operator_create",
            email="operator_create@example.com",
            password="strong-password",
        )
        self.company = Company.objects.create(
            legal_name="Armazém Criação LTDA",
            trade_name="Armazém Criação",
            cnpj="11222333000181",
        )
        CompanyMembership.objects.create(
            company=self.company,
            user=self.user,
            active=True,
        )
        self.unit = Unit.objects.create(
            company=self.company,
            name="Unidade Norte",
            code="UN-01",
            cnpj="11222333000181",
            chain_unit_id=3,
            active=True,
        )
        self.participant = Participant.objects.create(
            company=self.company,
            name="Produtor Confirmado",
            wallet_address=PARTICIPANT_WALLET.address,
            created_by=self.user,
        )
        self.network = Network.objects.create(
            name="BNB Testnet",
            chain_id=97,
            rpc_url="https://data-seed-prebsc-1-s1.binance.org:8545/",
            active=True,
        )
        self.soja_coin = ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=ContractInstance.Kind.SOJA_COIN,
            address="0x" + "11" * 20,
            version="1.0.0",
            active=True,
        )
        self.unit_registry = ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=ContractInstance.Kind.UNIT_REGISTRY,
            address="0x" + "22" * 20,
            version="1.0.0",
            active=True,
        )
        with tempfile.TemporaryDirectory() as tmp_dir, override_settings(MEDIA_ROOT=tmp_dir):
            terms_doc = ParticipantTermsDocument.objects.create(
                company=self.company,
                version=1,
                original_filename="terms.pdf",
                terms_hash=Web3.to_hex(Web3.keccak(SAMPLE_PDF_BYTES)).lower(),
                company_approval_confirmed=True,
                pdf_file=SimpleUploadedFile(
                    "terms.pdf",
                    SAMPLE_PDF_BYTES,
                    content_type="application/pdf",
                ),
                uploaded_by=self.user,
            )
            ParticipantTerms.objects.create(
                participant=self.participant,
                document=terms_doc,
                version=1,
                terms_hash=terms_doc.terms_hash,
                status=ParticipantTerms.Status.CONFIRMED,
                network=self.network,
                contract=self.soja_coin,
                accepted_at=timezone.now(),
            )

    def test_sjc_decimal_to_minimal_units_validates_two_decimals(self) -> None:
        self.assertEqual(sjc_decimal_to_minimal_units(Decimal("12.34")), 12_340_000)
        with self.assertRaises(ValidationError):
            sjc_decimal_to_minimal_units(Decimal("1.234"))
        with self.assertRaises(ValidationError):
            sjc_decimal_to_minimal_units(Decimal("0.00"))

    def test_create_redemption_request_creates_draft_and_hashed_link(self) -> None:
        result = create_redemption_request(
            user=self.user,
            company_id=self.company.pk,
            unit_id=self.unit.pk,
            participant_id=self.participant.pk,
            kind=Redemption.Kind.FINANCIAL_SETTLEMENT,
            amount_sjc=Decimal("2.50"),
            notes="Liquidação acordada",
        )
        redemption = result.redemption
        self.assertEqual(redemption.status, Redemption.Status.AWAITING_PARTICIPANT)
        self.assertEqual(redemption.kind, Redemption.Kind.FINANCIAL_SETTLEMENT)
        self.assertEqual(redemption.requested_amount_sjc, 2_500_000)
        self.assertEqual(redemption.requested_mass_mg, 2_500_000 * MG_PER_SJC_UNIT)
        self.assertEqual(redemption.unit_chain_id, 3)
        self.assertEqual(redemption.holder_address, self.participant.wallet_address_normalized)
        expected_hash = hashlib.sha256(result.raw_token.encode("utf-8")).hexdigest()
        self.assertEqual(result.participant_link.token_hash, expected_hash)
        self.assertEqual(
            result.participant_link.purpose,
            RedemptionParticipantLink.Purpose.REQUEST_REDEMPTION,
        )

    def test_create_redemption_request_rejects_unconfirmed_participant(self) -> None:
        unconfirmed = Participant.objects.create(
            company=self.company,
            name="Produtor Pendente",
            wallet_address=AUTHORIZER_WALLET.address,
            created_by=self.user,
        )
        with self.assertRaises(ValidationError):
            create_redemption_request(
                user=self.user,
                company_id=self.company.pk,
                unit_id=self.unit.pk,
                participant_id=unconfirmed.pk,
                kind=Redemption.Kind.PHYSICAL_WITHDRAWAL,
                amount_sjc=Decimal("1.00"),
            )

    def test_redemption_create_view_get_and_post(self) -> None:
        self.client.force_login(self.user)
        url = reverse("redemptions:create", kwargs={"company_id": self.company.pk})

        get_response = self.client.get(url)
        self.assertEqual(get_response.status_code, 200)
        self.assertContains(get_response, "Novo resgate")

        post_response = self.client.post(
            url,
            data={
                "unit": self.unit.pk,
                "participant": self.participant.pk,
                "kind": Redemption.Kind.PHYSICAL_WITHDRAWAL,
                "amount_sjc": "5.25",
                "notes": "Caminhão ABC-1234",
            },
        )
        created = Redemption.objects.get(company=self.company)
        detail_url = reverse(
            "redemptions:detail",
            kwargs={"company_id": self.company.pk, "redemption_id": created.pk},
        )
        self.assertRedirects(post_response, detail_url)
        self.assertEqual(created.requested_amount_sjc, 5_250_000)
        self.assertEqual(created.kind, Redemption.Kind.PHYSICAL_WITHDRAWAL)
        self.assertTrue(created.participant_links.exists())

        detail_response = self.client.get(detail_url)
        self.assertEqual(detail_response.status_code, 200)
        self.assertIsNotNone(detail_response.context["session_raw_token"])
        self.assertContains(
            detail_response,
            detail_response.context["session_raw_token"],
        )

    def test_redemption_list_view_counts_and_filters(self) -> None:
        self.client.force_login(self.user)
        second_unit = Unit.objects.create(
            company=self.company,
            name="Unidade Filial",
            code="UN-02",
            cnpj="11222333000262",
            chain_unit_id=4,
        )
        first = create_redemption_request(
            user=self.user,
            company_id=self.company.pk,
            unit_id=self.unit.pk,
            participant_id=self.participant.pk,
            kind=Redemption.Kind.PHYSICAL_WITHDRAWAL,
            amount_sjc=Decimal("2.00"),
        ).redemption
        second = create_redemption_request(
            user=self.user,
            company_id=self.company.pk,
            unit_id=second_unit.pk,
            participant_id=self.participant.pk,
            kind=Redemption.Kind.FINANCIAL_SETTLEMENT,
            amount_sjc=Decimal("3.50"),
        ).redemption
        second.status = Redemption.Status.CANCELED
        second.canceled_at = timezone.now()
        second.save()

        list_url = reverse("redemptions:list", kwargs={"company_id": self.company.pk})

        response = self.client.get(list_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_redemptions"], 2)
        self.assertEqual(response.context["awaiting_count"], 1)
        self.assertEqual(response.context["in_progress_count"], 0)
        self.assertEqual(response.context["completed_count"], 0)
        self.assertEqual(len(response.context["units"]), 2)
        self.assertContains(response, self.participant.name)
        self.assertContains(response, "Unidade Filial")

        # Filter by unit
        by_unit = self.client.get(list_url, {"unit": str(second_unit.pk)})
        self.assertEqual(by_unit.context["total_redemptions"], 1)
        self.assertEqual(by_unit.context["redemptions"][0]["id"], second.pk)
        self.assertEqual(by_unit.context["awaiting_count"], 1)

        # Filter by status
        by_status = self.client.get(list_url, {"status": Redemption.Status.AWAITING_PARTICIPANT})
        self.assertEqual(by_status.context["total_redemptions"], 1)
        self.assertEqual(by_status.context["redemptions"][0]["id"], first.pk)

        # Filter by numeric ID
        by_id = self.client.get(list_url, {"q": f"#{first.pk}"})
        self.assertEqual(by_id.context["total_redemptions"], 1)
        self.assertEqual(by_id.context["redemptions"][0]["id"], first.pk)

        # Filter with no matches shows filtered empty state
        empty = self.client.get(list_url, {"q": "inexistente"})
        self.assertEqual(empty.context["total_redemptions"], 0)
        self.assertTrue(empty.context["has_active_filters"])
        self.assertContains(empty, "Nenhum resgate encontrado")

        # Targeted HTMX filter request renders only the results fragment
        htmx_response = self.client.get(
            list_url,
            {"unit": str(second_unit.pk)},
            HTTP_HX_REQUEST="true",
            HTTP_HX_TARGET="redemption-results",
        )
        self.assertEqual(htmx_response.status_code, 200)
        self.assertTemplateUsed(htmx_response, "redemptions/_redemption_list_results.html")
        self.assertTemplateNotUsed(htmx_response, "redemptions/redemption_list.html")
        self.assertContains(htmx_response, 'id="redemption-results"')
        self.assertContains(htmx_response, "Unidade Filial")
        self.assertNotContains(htmx_response, "<html")

    def test_redemption_detail_regenerate_link_and_local_cancel(self) -> None:
        self.client.force_login(self.user)
        created = create_redemption_request(
            user=self.user,
            company_id=self.company.pk,
            unit_id=self.unit.pk,
            participant_id=self.participant.pk,
            kind=Redemption.Kind.PHYSICAL_WITHDRAWAL,
            amount_sjc=Decimal("4.50"),
            notes="Carregamento pela manhã",
        )
        redemption = created.redemption
        first_link = created.participant_link
        detail_url = reverse(
            "redemptions:detail",
            kwargs={"company_id": self.company.pk, "redemption_id": redemption.pk},
        )

        # Fresh session without stored token hides secret until regenerated
        detail_response = self.client.get(detail_url)
        self.assertEqual(detail_response.status_code, 200)
        self.assertIsNone(detail_response.context["session_raw_token"])
        self.assertContains(detail_response, "Carregamento pela manhã")
        self.assertContains(detail_response, "Link ativo")

        # Regenerating revokes old link and stores new raw token in session
        regen_url = reverse(
            "redemptions:regenerate_link",
            kwargs={"company_id": self.company.pk, "redemption_id": redemption.pk},
        )
        regen_response = self.client.post(regen_url)
        self.assertRedirects(regen_response, detail_url)

        first_link.refresh_from_db()
        self.assertIsNotNone(first_link.canceled_at)
        self.assertEqual(redemption.participant_links.count(), 2)

        after_regen = self.client.get(detail_url)
        self.assertIsNotNone(after_regen.context["session_raw_token"])
        self.assertContains(after_regen, after_regen.context["session_raw_token"])

        # Local cancellation revokes open link, stores reason and blocks duplicate cancellation
        cancel_url = reverse(
            "redemptions:cancel_local",
            kwargs={"company_id": self.company.pk, "redemption_id": redemption.pk},
        )
        cancel_response = self.client.post(
            cancel_url,
            data={"reason": "Alteração de janela de embarque"},
        )
        self.assertRedirects(cancel_response, detail_url)

        redemption.refresh_from_db()
        self.assertEqual(redemption.status, Redemption.Status.CANCELED)
        self.assertTrue(redemption.is_local_only_cancellation)
        self.assertEqual(redemption.canceled_by, self.user)
        self.assertEqual(redemption.cancel_reason, "Alteração de janela de embarque")
        self.assertEqual(
            redemption.participant_links.filter(
                used_at__isnull=True,
                canceled_at__isnull=True,
            ).count(),
            0,
        )

        canceled_detail = self.client.get(detail_url)
        self.assertContains(canceled_detail, "Alteração de janela de embarque")
        self.assertFalse(canceled_detail.context["can_cancel_locally"])
        self.assertFalse(canceled_detail.context["can_regenerate_link"])

        # Attempting to cancel again flashes validation error without altering timestamp
        previous_canceled_at = redemption.canceled_at
        second_cancel = self.client.post(cancel_url, data={"reason": "Novo motivo"}, follow=True)
        redemption.refresh_from_db()
        self.assertEqual(redemption.canceled_at, previous_canceled_at)
        self.assertContains(
            second_cancel,
            "Somente pedidos ainda não enviados à blockchain podem ser cancelados localmente.",
        )

    def test_redemption_detail_renders_english_translations_and_blocks_other_company(self) -> None:
        from django.utils import translation

        created = create_redemption_request(
            user=self.user,
            company_id=self.company.pk,
            unit_id=self.unit.pk,
            participant_id=self.participant.pk,
            kind=Redemption.Kind.PHYSICAL_WITHDRAWAL,
            amount_sjc=Decimal("1.00"),
        )
        detail_url = reverse(
            "redemptions:detail",
            kwargs={"company_id": self.company.pk, "redemption_id": created.redemption.pk},
        )

        self.client.force_login(self.user)
        with translation.override("en"):
            response = self.client.get(detail_url, HTTP_ACCEPT_LANGUAGE="en")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Back to redemptions")
        self.assertContains(response, "Participant link")

        other_company = Company.objects.create(
            legal_name="Outro Armazém S.A.",
            trade_name="Outro Armazém",
            cnpj="99888777000166",
        )
        other_user = User.objects.create_user(username="other-op", password="test-password")
        CompanyMembership.objects.create(
            company=other_company,
            user=other_user,
            active=True,
        )
        self.client.force_login(other_user)
        blocked_company_url = self.client.get(detail_url)
        self.assertEqual(blocked_company_url.status_code, 404)

        blocked_cross_tenant = self.client.get(
            reverse(
                "redemptions:detail",
                kwargs={
                    "company_id": other_company.pk,
                    "redemption_id": created.redemption.pk,
                },
            )
        )
        self.assertEqual(blocked_cross_tenant.status_code, 404)


class RedemptionStageTwoEmailAndParticipantFlowTestCase(TestCase):
    """Verify Stage 2 link email delivery and public MetaMask requestRedemption workflow."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="operator_stage2",
            email="operator_stage2@example.com",
            password="strong-password",
        )
        self.company = Company.objects.create(
            legal_name="Armazém Etapa Dois LTDA",
            trade_name="Armazém Etapa Dois",
            cnpj="22333444000155",
        )
        CompanyMembership.objects.create(
            company=self.company,
            user=self.user,
            active=True,
        )
        self.unit = Unit.objects.create(
            company=self.company,
            name="Unidade Leste",
            code="UN-02",
            cnpj="22333444000155",
            chain_unit_id=5,
            active=True,
        )
        self.participant = Participant.objects.create(
            company=self.company,
            name="Produtora Clara",
            email="clara@fazenda.test",
            wallet_address=PARTICIPANT_WALLET.address,
            created_by=self.user,
        )
        self.network = Network.objects.create(
            name="BNB Testnet",
            chain_id=97,
            rpc_url="https://data-seed-prebsc-1-s1.binance.org:8545/",
            active=True,
        )
        self.soja_coin = ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=ContractInstance.Kind.SOJA_COIN,
            address="0x" + "11" * 20,
            version="1.0.0",
            active=True,
        )
        self.unit_registry = ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=ContractInstance.Kind.UNIT_REGISTRY,
            address="0x" + "22" * 20,
            version="1.0.0",
            active=True,
        )
        with tempfile.TemporaryDirectory() as tmp_dir, override_settings(MEDIA_ROOT=tmp_dir):
            terms_doc = ParticipantTermsDocument.objects.create(
                company=self.company,
                version=1,
                original_filename="terms.pdf",
                terms_hash=Web3.to_hex(Web3.keccak(SAMPLE_PDF_BYTES)).lower(),
                company_approval_confirmed=True,
                pdf_file=SimpleUploadedFile(
                    "terms.pdf",
                    SAMPLE_PDF_BYTES,
                    content_type="application/pdf",
                ),
                uploaded_by=self.user,
            )
            ParticipantTerms.objects.create(
                participant=self.participant,
                document=terms_doc,
                version=1,
                terms_hash=terms_doc.terms_hash,
                status=ParticipantTerms.Status.CONFIRMED,
                network=self.network,
                contract=self.soja_coin,
                accepted_at=timezone.now(),
            )

    def _build_real_encoded_calldata(self, redemption: Redemption) -> str:
        """Encode exact requestRedemption calldata from the packaged SojaCoin ABI."""

        w3 = Web3()
        contract = w3.eth.contract(
            address=Web3.to_checksum_address(self.soja_coin.address_normalized),
            abi=load_contract_abi(ContractInstance.Kind.SOJA_COIN),
        )
        return (
            contract.functions.requestRedemption(
                redemption.requested_amount_sjc,
                redemption.unit_chain_id,
            )
            ._encode_transaction_data()
            .lower()
        )

    def _mock_rpc_and_contracts(
        self,
        redemption: Redemption,
        *,
        paused: bool = False,
        registered: bool = True,
        balance: int | None = None,
        inventory_mg: int | None = None,
        chain_redemption_id: int = 12,
        chain_status: int = 1,
        tx_receipt_status: int = 1,
        rpc_tx_input: str | None = None,
        rpc_tx_from: str | None = None,
        rpc_tx_to: str | None = None,
    ):
        """Construct a lightweight Web3 + Contract mock for RPC boundaries."""

        expected_calldata = self._build_real_encoded_calldata(redemption)
        free_balance = redemption.requested_amount_sjc if balance is None else balance
        free_inventory = redemption.requested_mass_mg if inventory_mg is None else inventory_mg

        w3 = Web3()
        real_soja = w3.eth.contract(
            address=Web3.to_checksum_address(self.soja_coin.address_normalized),
            abi=load_contract_abi(ContractInstance.Kind.SOJA_COIN),
        )
        mock_soja = MagicMock()
        mock_soja.address = Web3.to_checksum_address(self.soja_coin.address_normalized)
        mock_soja.abi = real_soja.abi
        mock_soja.functions.paused.return_value.call.return_value = paused
        mock_soja.functions.unitRegistry.return_value.call.return_value = Web3.to_checksum_address(
            self.unit_registry.address_normalized
        )
        mock_soja.functions.participantRegistered.return_value.call.return_value = registered
        mock_soja.functions.balanceOf.return_value.call.return_value = free_balance
        mock_soja.functions.requestRedemption.side_effect = real_soja.functions.requestRedemption
        mock_soja.functions.redemptions.return_value.call.return_value = (
            Web3.to_checksum_address(redemption.holder_address),
            "0x" + "00" * 20,
            redemption.requested_amount_sjc,
            redemption.unit_chain_id,
            chain_status,
            0,
        )

        mock_registry = MagicMock()
        mock_registry.address = Web3.to_checksum_address(self.unit_registry.address_normalized)
        mock_registry.functions.availableInventoryMg.return_value.call.return_value = free_inventory

        tx_hash = "0x" + "ab" * 32
        block_hash = bytes.fromhex("cd" * 32)
        mock_web3 = MagicMock()
        mock_web3.eth.get_code.return_value = b"\x60\x80"
        mock_web3.eth.get_transaction.return_value = {
            "from": Web3.to_checksum_address(rpc_tx_from or redemption.holder_address),
            "to": Web3.to_checksum_address(rpc_tx_to or self.soja_coin.address_normalized),
            "input": rpc_tx_input or expected_calldata,
        }
        mock_web3.eth.get_transaction_receipt.return_value = {
            "transactionHash": bytes.fromhex(tx_hash[2:]),
            "status": tx_receipt_status,
            "blockNumber": 42001,
            "blockHash": block_hash,
        }

        return expected_calldata, tx_hash, mock_web3, mock_soja, mock_registry

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_send_link_email_reuses_session_token_or_rolls_back_on_error(self) -> None:
        self.client.force_login(self.user)
        create_url = reverse("redemptions:create", kwargs={"company_id": self.company.pk})
        post_response = self.client.post(
            create_url,
            data={
                "unit": self.unit.pk,
                "participant": self.participant.pk,
                "kind": Redemption.Kind.PHYSICAL_WITHDRAWAL,
                "amount_sjc": "3.00",
            },
        )
        redemption = Redemption.objects.get(company=self.company)
        detail_url = reverse(
            "redemptions:detail",
            kwargs={"company_id": self.company.pk, "redemption_id": redemption.pk},
        )
        self.assertRedirects(post_response, detail_url)

        initial_link = redemption.participant_links.get()
        detail_response = self.client.get(detail_url)
        session_token = detail_response.context["session_raw_token"]
        self.assertIsNotNone(session_token)

        # Sending to the participant's registered select option with the session token present keeps the same link active
        email_url = reverse(
            "redemptions:send_link_email",
            kwargs={"company_id": self.company.pk, "redemption_id": redemption.pk},
        )
        send_response = self.client.post(
            email_url,
            data={"email_choice": "clara@fazenda.test"},
            follow=True,
        )
        self.assertEqual(send_response.status_code, 200)
        self.assertEqual(redemption.participant_links.count(), 1)
        initial_link.refresh_from_db()
        self.assertIsNone(initial_link.canceled_at)
        self.assertEqual(initial_link.email_recipient, "clara@fazenda.test")
        self.assertIsNotNone(initial_link.email_sent_at)
        self.assertContains(send_response, "clara@fazenda.test (Principal)")
        self.assertNotContains(send_response, "Informar outro e-mail")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(f"/redemptions/request/{session_token}/", mail.outbox[0].body)

        # Unlisted arbitrary email is rejected by the pure select
        unlisted_send = self.client.post(
            email_url,
            data={"email_choice": "desconhecido@fazenda.test"},
            follow=True,
        )
        self.assertContains(unlisted_send, "Informe um e-mail válido para o participante.")
        self.assertEqual(len(mail.outbox), 1)

        # Sending without session token issues a new link; if mail backend fails, old link stays active
        session = self.client.session
        session.pop(session_token_key(redemption.pk), None)
        session.save()

        with patch.object(request_email, "send_mail", side_effect=OSError("smtp down")):
            failed_send = self.client.post(
                email_url,
                data={"email_choice": "clara@fazenda.test"},
                follow=True,
            )
        self.assertContains(failed_send, "Não foi possível enviar o e-mail pelo servidor configurado")
        initial_link.refresh_from_db()
        self.assertIsNone(initial_link.canceled_at)
        self.assertEqual(redemption.participant_links.count(), 1)

        # Once backend recovers without session token, a fresh link is created and old one revoked
        recovered_send = self.client.post(
            email_url,
            data={"email_choice": "clara@fazenda.test"},
            follow=True,
        )
        self.assertEqual(recovered_send.status_code, 200)
        initial_link.refresh_from_db()
        self.assertIsNotNone(initial_link.canceled_at)
        self.assertEqual(redemption.participant_links.count(), 2)
        self.assertEqual(len(mail.outbox), 2)
        new_session_token = recovered_send.context["session_raw_token"]
        self.assertNotEqual(new_session_token, session_token)
        self.assertIn(f"/redemptions/request/{new_session_token}/", mail.outbox[1].body)

    def test_public_participant_request_prepare_started_reject_hash_and_confirm(self) -> None:
        from django.utils import translation

        created = create_redemption_request(
            user=self.user,
            company_id=self.company.pk,
            unit_id=self.unit.pk,
            participant_id=self.participant.pk,
            kind=Redemption.Kind.PHYSICAL_WITHDRAWAL,
            amount_sjc=Decimal("2.50"),
            notes="Embarque confirmado",
        )
        redemption = created.redemption
        token = created.raw_token
        public_url = reverse("redemptions:participant_request", kwargs={"token": token})

        # Unauthenticated participant can view public page in PT and EN
        get_pt = self.client.get(public_url)
        self.assertEqual(get_pt.status_code, 200)
        self.assertEqual(get_pt["Cache-Control"], "private, no-store")
        self.assertEqual(get_pt["Referrer-Policy"], "same-origin")
        self.assertContains(get_pt, "2,50 SJC")
        self.assertContains(get_pt, "150,00 kg")
        self.assertContains(get_pt, self.participant.wallet_address_normalized)

        with translation.override("en"):
            get_en = self.client.get(public_url, HTTP_ACCEPT_LANGUAGE="en")
        self.assertEqual(get_en.status_code, 200)
        self.assertContains(get_en, "Confirm and submit your redemption request")

        # Invalid / unknown token returns 410 Gone
        missing_get = self.client.get(
            reverse("redemptions:participant_request", kwargs={"token": "nonexistent-token"})
        )
        self.assertEqual(missing_get.status_code, 410)

        prepare_url = reverse("redemptions:participant_request_prepare", kwargs={"token": token})

        # Wrong wallet or wrong network is blocked cleanly
        wrong_chain = self.client.post(
            prepare_url,
            data=json.dumps(
                {
                    "wallet_address": PARTICIPANT_WALLET.address,
                    "wallet_chain_id": 1,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(wrong_chain.status_code, 400)

        wrong_wallet = self.client.post(
            prepare_url,
            data=json.dumps(
                {
                    "wallet_address": AUTHORIZER_WALLET.address,
                    "wallet_chain_id": self.network.chain_id,
                    "cancel_reason": "Motivo de cancelamento informado",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(wrong_wallet.status_code, 400)

        # Insufficient balance pre-flight error
        _expected_data, _tx_hash, low_w3, low_soja, low_reg = self._mock_rpc_and_contracts(
            redemption,
            balance=100,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=low_w3),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(low_soja, low_reg),
            ),
        ):
            low_balance_resp = self.client.post(
                prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": PARTICIPANT_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(low_balance_resp.status_code, 400)
        self.assertIn("Saldo disponível em SJC insuficiente", low_balance_resp.json()["error"])

        # Valid prepare creates exact requestRedemption calldata and attempt
        expected_calldata, tx_hash, ok_w3, ok_soja, ok_reg = self._mock_rpc_and_contracts(
            redemption,
            chain_redemption_id=19,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=ok_w3),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(ok_soja, ok_reg),
            ),
        ):
            prep_resp = self.client.post(
                prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": PARTICIPANT_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(prep_resp.status_code, 200)
        prep_json = prep_resp.json()
        self.assertEqual(prep_json["data"], expected_calldata)
        self.assertEqual(prep_json["from"], redemption.holder_address)
        self.assertEqual(prep_json["to"], self.soja_coin.address_normalized)
        self.assertTrue(prep_json["send_allowed"])

        attempt_id = prep_json["attempt_id"]

        # Rejecting in MetaMask closes attempt and keeps awaiting_participant
        start_url = reverse(
            "redemptions:participant_request_started",
            kwargs={"token": token, "attempt_id": attempt_id},
        )
        reject_url = reverse(
            "redemptions:participant_request_rejected",
            kwargs={"token": token, "attempt_id": attempt_id},
        )
        started_1 = self.client.post(start_url)
        self.assertEqual(started_1.status_code, 200)
        self.assertTrue(started_1.json()["send_allowed"])
        redemption.refresh_from_db()
        self.assertEqual(redemption.status, Redemption.Status.REQUEST_SUBMITTED)

        rejected_resp = self.client.post(
            reject_url,
            data=json.dumps({"reason": "User denied transaction signature"}),
            content_type="application/json",
        )
        self.assertEqual(rejected_resp.status_code, 200)
        redemption.refresh_from_db()
        first_attempt = RedemptionAttempt.objects.get(pk=attempt_id)
        self.assertFalse(first_attempt.is_open)
        self.assertEqual(redemption.status, Redemption.Status.AWAITING_PARTICIPANT)

        # Second attempt: prepare -> started (second started returns send_allowed=False) -> tampered hash rejected -> valid hash -> confirm
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=ok_w3),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(ok_soja, ok_reg),
            ),
        ):
            prep2_resp = self.client.post(
                prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": PARTICIPANT_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(prep2_resp.status_code, 200)
        attempt2_id = prep2_resp.json()["attempt_id"]
        self.assertNotEqual(attempt2_id, attempt_id)

        start2_url = reverse(
            "redemptions:participant_request_started",
            kwargs={"token": token, "attempt_id": attempt2_id},
        )
        first_start2 = self.client.post(start2_url)
        second_start2 = self.client.post(start2_url)
        self.assertTrue(first_start2.json()["send_allowed"])
        self.assertFalse(second_start2.json()["send_allowed"])

        hash2_url = reverse(
            "redemptions:participant_request_hash",
            kwargs={"token": token, "attempt_id": attempt2_id},
        )

        # Tampered calldata found on RPC is rejected
        _ed, _th, bad_w3, _bs, _br = self._mock_rpc_and_contracts(
            redemption,
            rpc_tx_input="0xdeadbeef",
        )
        with patch("redemptions.services.attempts.connect_to_rpc", return_value=bad_w3):
            bad_hash_resp = self.client.post(
                hash2_url,
                data=json.dumps({"transaction_hash": tx_hash}),
                content_type="application/json",
            )
        self.assertEqual(bad_hash_resp.status_code, 400)

        # Valid RPC tx saves hash cleanly
        with patch("redemptions.services.attempts.connect_to_rpc", return_value=ok_w3):
            ok_hash_resp = self.client.post(
                hash2_url,
                data=json.dumps({"transaction_hash": tx_hash}),
                content_type="application/json",
            )
        self.assertEqual(ok_hash_resp.status_code, 200)
        self.assertEqual(ok_hash_resp.json()["transaction_hash"], tx_hash)

        # Confirming with mined receipt + RedemptionRequested event moves redemption to requested and burns bearer link
        decoded_event = transaction_confirmation.DecodedContractEvent(
            event_name="RedemptionRequested",
            transaction_hash=tx_hash,
            log_index=0,
            block_number=42001,
            block_hash="0x" + "cd" * 32,
            args={
                "redemptionId": 19,
                "holder": Web3.to_checksum_address(redemption.holder_address),
                "unitId": redemption.unit_chain_id,
                "amountSJC": redemption.requested_amount_sjc,
            },
            contract_instance=self.soja_coin,
        )
        confirm2_url = reverse(
            "redemptions:participant_request_confirm",
            kwargs={"token": token, "attempt_id": attempt2_id},
        )
        with (
            patch("redemptions.services.confirmation.connect_to_rpc", return_value=ok_w3),
            patch(
                "redemptions.services.confirmation.bind_redemption_contracts",
                return_value=(ok_soja, ok_reg),
            ),
            patch("blockchain.services.transaction_confirmation.connect_to_rpc", return_value=ok_w3),
            patch("blockchain.services.transaction_confirmation.bind_contract_to_web3", return_value=ok_soja),
            patch(
                "blockchain.services.transaction_confirmation._decode_receipt_events",
                return_value=[decoded_event],
            ),
        ):
            confirm_resp = self.client.post(confirm2_url)

        self.assertEqual(confirm_resp.status_code, 200)
        confirm_json = confirm_resp.json()
        self.assertEqual(confirm_json["status"], "confirmed")
        self.assertEqual(confirm_json["chain_redemption_id"], 19)
        self.assertEqual(confirm_json["redemption_status"], Redemption.Status.REQUESTED)

        redemption.refresh_from_db()
        created.participant_link.refresh_from_db()
        attempt2 = RedemptionAttempt.objects.get(pk=attempt2_id)
        self.assertEqual(redemption.chain_redemption_id, 19)
        self.assertEqual(redemption.status, Redemption.Status.REQUESTED)
        self.assertIsNotNone(redemption.requested_at)
        self.assertIsNotNone(created.participant_link.used_at)
        self.assertFalse(attempt2.is_open)

        # Public page remains readable cleanly as completed status without allowing a new send
        post_confirm_page = self.client.get(public_url)
        self.assertEqual(post_confirm_page.status_code, 200)
        self.assertContains(post_confirm_page, "#19")

    def test_reverted_on_chain_receipt_releases_attempt_for_retry(self) -> None:
        created = create_redemption_request(
            user=self.user,
            company_id=self.company.pk,
            unit_id=self.unit.pk,
            participant_id=self.participant.pk,
            kind=Redemption.Kind.FINANCIAL_SETTLEMENT,
            amount_sjc=Decimal("1.00"),
        )
        redemption = created.redemption
        token = created.raw_token
        prepare_url = reverse("redemptions:participant_request_prepare", kwargs={"token": token})
        _ed, tx_hash, revert_w3, rev_soja, rev_reg = self._mock_rpc_and_contracts(
            redemption,
            tx_receipt_status=0,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=revert_w3),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(rev_soja, rev_reg),
            ),
        ):
            prep = self.client.post(
                prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": PARTICIPANT_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                    }
                ),
                content_type="application/json",
            )
        attempt_id = prep.json()["attempt_id"]
        self.client.post(
            reverse(
                "redemptions:participant_request_started",
                kwargs={"token": token, "attempt_id": attempt_id},
            )
        )
        with patch("redemptions.services.attempts.connect_to_rpc", return_value=revert_w3):
            self.client.post(
                reverse(
                    "redemptions:participant_request_hash",
                    kwargs={"token": token, "attempt_id": attempt_id},
                ),
                data=json.dumps({"transaction_hash": tx_hash}),
                content_type="application/json",
            )

        confirm_url = reverse(
            "redemptions:participant_request_confirm",
            kwargs={"token": token, "attempt_id": attempt_id},
        )
        with (
            patch("redemptions.services.confirmation.connect_to_rpc", return_value=revert_w3),
            patch(
                "redemptions.services.confirmation.bind_redemption_contracts",
                return_value=(rev_soja, rev_reg),
            ),
            patch("blockchain.services.transaction_confirmation.connect_to_rpc", return_value=revert_w3),
        ):
            revert_confirm = self.client.post(confirm_url)

        self.assertEqual(revert_confirm.status_code, 200)
        self.assertEqual(revert_confirm.json()["status"], "failed")
        redemption.refresh_from_db()
        attempt = RedemptionAttempt.objects.get(pk=attempt_id)
        self.assertEqual(redemption.status, Redemption.Status.AWAITING_PARTICIPANT)
        self.assertFalse(attempt.is_open)
        self.assertEqual(attempt.transaction.status, BlockchainTransaction.Status.FAILED)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_regenerate_link_and_email_support_htmx_partial_swap(self) -> None:
        created = create_redemption_request(
            user=self.user,
            company_id=self.company.pk,
            unit_id=self.unit.pk,
            participant_id=self.participant.pk,
            kind=Redemption.Kind.PHYSICAL_WITHDRAWAL,
            amount_sjc=Decimal("2.00"),
        )
        redemption = created.redemption
        self.client.force_login(self.user)

        regen_url = reverse(
            "redemptions:regenerate_link",
            kwargs={"company_id": self.company.pk, "redemption_id": redemption.pk},
        )
        htmx_regen = self.client.post(regen_url, HTTP_HX_REQUEST="true")
        self.assertEqual(htmx_regen.status_code, 200)
        self.assertContains(htmx_regen, 'id="redemption-participant-link-card"')
        self.assertContains(
            htmx_regen,
            "Novo link do participante gerado com validade de 7 dias.",
        )
        self.assertNotContains(htmx_regen, "<html")
        new_token = htmx_regen.context["session_raw_token"]
        self.assertIsNotNone(new_token)
        self.assertNotEqual(new_token, created.raw_token)
        self.assertContains(htmx_regen, new_token)

        email_url = reverse(
            "redemptions:send_link_email",
            kwargs={"company_id": self.company.pk, "redemption_id": redemption.pk},
        )
        htmx_email = self.client.post(
            email_url,
            data={"email_choice": "clara@fazenda.test"},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(htmx_email.status_code, 200)
        self.assertContains(htmx_email, 'id="redemption-participant-link-card"')
        self.assertContains(htmx_email, "clara@fazenda.test")
        self.assertNotContains(htmx_email, "<html")
        self.assertEqual(htmx_email.context["session_raw_token"], new_token)


class _RedemptionStageThreeMixin:
    """Shared warehouse, wallet, and requested-redemption fixture setup."""

    def setUp(self) -> None:
        self.user_model = get_user_model()
        self.admin_user = self.user_model.objects.create_user(
            username="admin_s3",
            email="admin_s3@example.com",
            password="StrongPassword123!",
        )
        self.authorizer_user = self.user_model.objects.create_user(
            username="auth_user",
            email="auth_user@example.com",
            password="StrongPassword123!",
        )
        self.completer_user = self.user_model.objects.create_user(
            username="comp_user",
            email="comp_user@example.com",
            password="StrongPassword123!",
        )
        self.company = Company.objects.create(
            legal_name="Armazém Etapa 3 LTDA",
            trade_name="Armazém Etapa 3",
            cnpj="12345678000188",
            active=True,
        )
        self.unit = Unit.objects.create(
            company=self.company,
            name="Filial Norte",
            code="NORTE",
            cnpj="12345678000188",
            chain_unit_id=1,
            active=True,
        )

        # Admin membership
        CompanyMembership.objects.create(
            company=self.company,
            user=self.admin_user,
            active=True,
        )

        # Authorizer membership + unit access + verified wallet
        auth_member = CompanyMembership.objects.create(
            company=self.company,
            user=self.authorizer_user,
            active=True,
        )
        MembershipRole.objects.create(
            membership=auth_member,
            role=MembershipRole.Role.WITHDRAWAL_AUTHORIZER,
            granted_by=self.admin_user,
            active=True,
        )
        UnitAccess.objects.create(
            membership=auth_member,
            unit=self.unit,
            can_authorize_withdrawal=True,
            active=True,
        )
        self.auth_wallet = Wallet.objects.create(
            address=AUTHORIZER_WALLET.address,
            label="Autorizadora",
            active=True,
        )
        UserWallet.objects.create(
            user=self.authorizer_user,
            wallet=self.auth_wallet,
            verification_status=UserWallet.VerificationStatus.VERIFIED,
            verified_at=timezone.now(),
        )

        # Completer membership + unit access + verified wallet
        comp_member = CompanyMembership.objects.create(
            company=self.company,
            user=self.completer_user,
            active=True,
        )
        MembershipRole.objects.create(
            membership=comp_member,
            role=MembershipRole.Role.WITHDRAWAL_COMPLETER,
            granted_by=self.admin_user,
            active=True,
        )
        UnitAccess.objects.create(
            membership=comp_member,
            unit=self.unit,
            can_complete_withdrawal=True,
            active=True,
        )
        self.comp_wallet = Wallet.objects.create(
            address=COMPLETER_WALLET.address,
            label="Concluinte",
            active=True,
        )
        UserWallet.objects.create(
            user=self.completer_user,
            wallet=self.comp_wallet,
            verification_status=UserWallet.VerificationStatus.VERIFIED,
            verified_at=timezone.now(),
        )

        self.network = Network.objects.create(
            name="Anvil Local S3",
            chain_id=31337,
            rpc_url="http://127.0.0.1:8545",
            active=True,
        )
        self.soja_coin = ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=ContractInstance.Kind.SOJA_COIN,
            address="0x1111111111111111111111111111111111111111",
            version="1.0.0",
            active=True,
        )
        self.unit_registry = ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=ContractInstance.Kind.UNIT_REGISTRY,
            address="0x2222222222222222222222222222222222222222",
            version="1.0.0",
            active=True,
        )
        self.participant = Participant.objects.create(
            company=self.company,
            name="Fazenda Etapa 3",
            wallet_address=PARTICIPANT_WALLET.address,
            email="etapa3@fazenda.test",
            created_by=self.admin_user,
        )
        self.redemption = Redemption.objects.create(
            company=self.company,
            unit=self.unit,
            participant=self.participant,
            created_by=self.admin_user,
            kind=Redemption.Kind.PHYSICAL_WITHDRAWAL,
            origin=Redemption.Origin.WAREHOUSE_ERP,
            status=Redemption.Status.REQUESTED,
            network=self.network,
            soja_coin=self.soja_coin,
            unit_registry=self.unit_registry,
            chain_redemption_id=42,
            unit_chain_id=1,
            holder_address=PARTICIPANT_WALLET.address.lower(),
            requested_amount_sjc=2_000_000,
            token_decimals=6,
            requested_at=timezone.now(),
        )

    def _mock_authorize_chain(self, *, status_code: int = 1, authorized_in: int = 0) -> tuple[str, str, MagicMock, MagicMock, MagicMock]:
        real_w3 = Web3()
        real_soja = real_w3.eth.contract(
            address=Web3.to_checksum_address(self.soja_coin.address),
            abi=load_contract_abi(ContractInstance.Kind.SOJA_COIN),
        )
        expected_calldata = (
            real_soja.functions.authorizeWithdrawal(self.redemption.chain_redemption_id)
            ._encode_transaction_data()
            .lower()
        )
        tx_hash = "0x" + "ab" * 32

        soja_mock = MagicMock()
        soja_mock.functions.paused.return_value.call.return_value = False
        soja_mock.functions.unitRegistry.return_value.call.return_value = self.unit_registry.address_normalized
        soja_mock.functions.AUDIT_PERIOD.return_value.call.return_value = 30 * 24 * 60 * 60
        soja_mock.functions.sacksInWithdrawal.return_value.call.return_value = 0
        soja_mock.functions.issuanceCapSJC.return_value.call.return_value = 10_000_000
        soja_mock.functions.redemptions.return_value.call.return_value = (
            Web3.to_checksum_address(PARTICIPANT_WALLET.address),
            Web3.to_checksum_address(AUTHORIZER_WALLET.address)
            if status_code >= 2
            else "0x0000000000000000000000000000000000000000",
            self.redemption.requested_amount_sjc,
            self.redemption.unit_chain_id,
            status_code,
            authorized_in,
        )
        soja_mock.functions.authorizeWithdrawal.return_value._encode_transaction_data.return_value = expected_calldata

        reg_mock = MagicMock()
        reg_mock.functions.lastAuditAt.return_value.call.return_value = 1_700_000_000
        reg_mock.functions.PERMISSION_AUTHORIZE_WITHDRAWAL.return_value.call.return_value = 4
        reg_mock.functions.hasPermissionForUnit.return_value.call.return_value = True
        reg_mock.functions.availableInventoryMg.return_value.call.return_value = 200_000_000

        w3_mock = MagicMock()
        w3_mock.eth.get_block.return_value = {
            "timestamp": 1_700_001_000,
            "hash": bytes.fromhex("ee" * 32),
        }
        w3_mock.eth.block_number = 50
        w3_mock.eth.get_transaction.return_value = {
            "from": Web3.to_checksum_address(AUTHORIZER_WALLET.address),
            "to": Web3.to_checksum_address(self.soja_coin.address),
            "input": expected_calldata,
        }
        w3_mock.eth.get_transaction_receipt.return_value = {
            "status": 1,
            "blockNumber": 48,
            "blockHash": bytes.fromhex("ee" * 32),
            "transactionHash": bytes.fromhex(tx_hash[2:]),
        }
        return expected_calldata, tx_hash, w3_mock, soja_mock, reg_mock


class RedemptionStageThreeAuthorizationAndCompletionTestCase(_RedemptionStageThreeMixin, TestCase):
    """Verify warehouse authorizeWithdrawal, PDF upload and completeWithdrawal flows."""

    def test_authorize_and_complete_withdrawal_end_to_end(self) -> None:
        # Step 1: Completer user cannot prepare authorizeWithdrawal (403)
        self.client.force_login(self.completer_user)
        auth_prepare_url = reverse(
            "redemptions:authorize_prepare",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )
        forbidden = self.client.post(
            auth_prepare_url,
            data=json.dumps(
                {
                    "wallet_address": COMPLETER_WALLET.address,
                    "wallet_chain_id": self.network.chain_id,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(forbidden.status_code, 403)

        # Step 2: Authorizer prepares, starts, submits hash, and confirms WithdrawalAuthorized
        self.client.force_login(self.authorizer_user)
        expected_auth_data, auth_tx_hash, auth_w3, auth_soja, auth_reg = self._mock_authorize_chain()
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=auth_w3),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(auth_soja, auth_reg),
            ),
        ):
            prep_auth = self.client.post(
                auth_prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": AUTHORIZER_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                        "cancel_reason": "Motivo de cancelamento informado",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(prep_auth.status_code, 200)
        self.assertEqual(prep_auth.json()["data"], expected_auth_data)
        auth_attempt_id = prep_auth.json()["attempt_id"]

        started_auth = self.client.post(
            reverse(
                "redemptions:operator_attempt_started",
                kwargs={
                    "company_id": self.company.pk,
                    "redemption_id": self.redemption.pk,
                    "attempt_id": auth_attempt_id,
                    "action_kind": "authorize",
                },
            )
        )
        self.assertEqual(started_auth.status_code, 200)
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.AUTHORIZATION_SUBMITTED)

        with patch("redemptions.services.attempts.connect_to_rpc", return_value=auth_w3):
            hash_auth = self.client.post(
                reverse(
                    "redemptions:operator_attempt_hash",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": auth_attempt_id,
                        "action_kind": "authorize",
                    },
                ),
                data=json.dumps({"transaction_hash": auth_tx_hash}),
                content_type="application/json",
            )
        self.assertEqual(hash_auth.status_code, 200)

        _d, _h, conf_w3, conf_soja, conf_reg = self._mock_authorize_chain(
            status_code=2,
            authorized_in=1_700_002_000,
        )
        auth_event = transaction_confirmation.DecodedContractEvent(
            event_name="WithdrawalAuthorized",
            transaction_hash=auth_tx_hash,
            log_index=0,
            block_number=48,
            block_hash="0x" + "ee" * 32,
            args={
                "redemptionId": self.redemption.chain_redemption_id,
                "unitId": self.redemption.unit_chain_id,
                "authorizedBy": Web3.to_checksum_address(AUTHORIZER_WALLET.address),
                "amountSJC": self.redemption.requested_amount_sjc,
            },
            contract_instance=self.soja_coin,
        )
        with (
            patch("redemptions.services.confirmation.connect_to_rpc", return_value=conf_w3),
            patch(
                "redemptions.services.confirmation.bind_redemption_contracts",
                return_value=(conf_soja, conf_reg),
            ),
            patch("blockchain.services.transaction_confirmation.connect_to_rpc", return_value=conf_w3),
            patch("blockchain.services.transaction_confirmation.bind_contract_to_web3", return_value=conf_soja),
            patch(
                "blockchain.services.transaction_confirmation._decode_receipt_events",
                return_value=[auth_event],
            ),
        ):
            confirm_auth = self.client.post(
                reverse(
                    "redemptions:operator_attempt_confirm",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": auth_attempt_id,
                        "action_kind": "authorize",
                    },
                )
            )
        self.assertEqual(confirm_auth.status_code, 200)
        self.assertEqual(confirm_auth.json()["status"], "confirmed")
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.AUTHORIZED)
        self.assertEqual(self.redemption.authorized_by_address, AUTHORIZER_WALLET.address.lower())
        self.assertEqual(self.redemption.authorized_block_timestamp, 1_700_002_000)
        self.assertIsNotNone(self.redemption.arbitration_eligible_at)

        # Step 3: Authorizer cannot complete even if granted role; completer completes with partial kg + PDFs
        self.client.force_login(self.completer_user)
        nfe_key = "35260412345678000188550010000001231000001234"
        invoice_hash = Web3.to_hex(Web3.keccak(text=nfe_key)).lower()
        delivered_kg = 59
        expected_burned = (delivered_kg * 1_000_000 + 59) // 60  # 983334
        expected_returned = self.redemption.requested_amount_sjc - expected_burned  # 1016666

        real_w3 = Web3()
        real_soja = real_w3.eth.contract(
            address=Web3.to_checksum_address(self.soja_coin.address),
            abi=load_contract_abi(ContractInstance.Kind.SOJA_COIN),
        )
        expected_comp_data = (
            real_soja.functions.completeWithdrawal(
                self.redemption.chain_redemption_id,
                delivered_kg,
                bytes.fromhex(invoice_hash[2:]),
            )
            ._encode_transaction_data()
            .lower()
        )
        comp_tx_hash = "0x" + "cd" * 32

        comp_soja = MagicMock()
        comp_soja.functions.unitRegistry.return_value.call.return_value = self.unit_registry.address_normalized
        comp_soja.functions.redemptions.return_value.call.return_value = (
            Web3.to_checksum_address(PARTICIPANT_WALLET.address),
            Web3.to_checksum_address(AUTHORIZER_WALLET.address),
            self.redemption.requested_amount_sjc,
            self.redemption.unit_chain_id,
            2,
            1_700_002_000,
        )
        comp_soja.functions.completeWithdrawal.return_value._encode_transaction_data.return_value = expected_comp_data

        comp_reg = MagicMock()
        comp_reg.functions.PERMISSION_COMPLETE_WITHDRAWAL.return_value.call.return_value = 8
        comp_reg.functions.hasPermissionForUnit.return_value.call.return_value = True
        comp_reg.functions.units.return_value.call.return_value = (
            b"NORTE".ljust(32, b"\x00"),
            b"\x01" * 32,
            b"\x00" * 32,
            200_000_000,
            1_700_000_000,
            True,
        )
        comp_w3 = MagicMock()
        comp_w3.eth.block_number = 60
        comp_w3.eth.get_block.return_value = {
            "timestamp": 1_700_003_000,
            "hash": bytes.fromhex("ff" * 32),
        }
        comp_w3.eth.get_transaction.return_value = {
            "from": Web3.to_checksum_address(COMPLETER_WALLET.address),
            "to": Web3.to_checksum_address(self.soja_coin.address),
            "input": expected_comp_data,
        }
        comp_w3.eth.get_transaction_receipt.return_value = {
            "status": 1,
            "blockNumber": 58,
            "blockHash": bytes.fromhex("ff" * 32),
            "transactionHash": bytes.fromhex(comp_tx_hash[2:]),
        }

        complete_prepare_url = reverse(
            "redemptions:complete_prepare",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )
        invoice_pdf = SimpleUploadedFile("nfe_retorno.pdf", SAMPLE_PDF_BYTES, content_type="application/pdf")
        ticket_pdf = SimpleUploadedFile("romaneio_saida.pdf", SAMPLE_PDF_BYTES + b"\n", content_type="application/pdf")

        # Authorizer wallet rejected even if submitted
        same_wallet_resp = self.client.post(
            complete_prepare_url,
            data={
                "wallet_address": AUTHORIZER_WALLET.address,
                "wallet_chain_id": str(self.network.chain_id),
                "delivered_weight_kg": str(delivered_kg),
                "return_tax_invoice_key": nfe_key,
            },
        )
        self.assertEqual(same_wallet_resp.status_code, 403)

        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            override_settings(MEDIA_ROOT=tmp_dir),
        ):
            with (
                patch("redemptions.services.contracts.connect_to_rpc", return_value=comp_w3),
                patch(
                    "redemptions.services.contracts.bind_redemption_contracts",
                    return_value=(comp_soja, comp_reg),
                ),
            ):
                prep_comp = self.client.post(
                    complete_prepare_url,
                    data={
                        "wallet_address": COMPLETER_WALLET.address,
                        "wallet_chain_id": str(self.network.chain_id),
                        "delivered_weight_kg": str(delivered_kg),
                        "return_tax_invoice_key": nfe_key,
                        "return_tax_invoice_pdf": invoice_pdf,
                        "outbound_weighing_ticket_pdf": ticket_pdf,
                    },
                )
            self.assertEqual(prep_comp.status_code, 200)
            self.assertEqual(prep_comp.json()["data"], expected_comp_data)
            comp_attempt_id = prep_comp.json()["attempt_id"]

            self.client.post(
                reverse(
                    "redemptions:operator_attempt_started",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": comp_attempt_id,
                        "action_kind": "complete",
                    },
                )
            )
            with patch("redemptions.services.attempts.connect_to_rpc", return_value=comp_w3):
                self.client.post(
                    reverse(
                        "redemptions:operator_attempt_hash",
                        kwargs={
                            "company_id": self.company.pk,
                            "redemption_id": self.redemption.pk,
                            "attempt_id": comp_attempt_id,
                            "action_kind": "complete",
                        },
                    ),
                    data=json.dumps({"transaction_hash": comp_tx_hash}),
                    content_type="application/json",
                )

            comp_soja.functions.redemptions.return_value.call.return_value = (
                Web3.to_checksum_address(PARTICIPANT_WALLET.address),
                Web3.to_checksum_address(AUTHORIZER_WALLET.address),
                self.redemption.requested_amount_sjc,
                self.redemption.unit_chain_id,
                3,
                1_700_002_000,
            )
            comp_event = transaction_confirmation.DecodedContractEvent(
                event_name="WithdrawalCompleted",
                transaction_hash=comp_tx_hash,
                log_index=0,
                block_number=58,
                block_hash="0x" + "ff" * 32,
                args={
                    "redemptionId": self.redemption.chain_redemption_id,
                    "unitId": self.redemption.unit_chain_id,
                    "deliveredWeightKg": delivered_kg,
                    "burnedAmountSJC": expected_burned,
                    "returnedAmountSJC": expected_returned,
                    "returnTaxInvoiceHash": bytes.fromhex(invoice_hash[2:]),
                },
                contract_instance=self.soja_coin,
            )
            with (
                patch("redemptions.services.confirmation.connect_to_rpc", return_value=comp_w3),
                patch(
                    "redemptions.services.confirmation.bind_redemption_contracts",
                    return_value=(comp_soja, comp_reg),
                ),
                patch("blockchain.services.transaction_confirmation.connect_to_rpc", return_value=comp_w3),
                patch("blockchain.services.transaction_confirmation.bind_contract_to_web3", return_value=comp_soja),
                patch(
                    "blockchain.services.transaction_confirmation._decode_receipt_events",
                    return_value=[comp_event],
                ),
            ):
                confirm_comp = self.client.post(
                    reverse(
                        "redemptions:operator_attempt_confirm",
                        kwargs={
                            "company_id": self.company.pk,
                            "redemption_id": self.redemption.pk,
                            "attempt_id": comp_attempt_id,
                            "action_kind": "complete",
                        },
                    )
                )
            self.assertEqual(confirm_comp.status_code, 200)
            self.assertEqual(confirm_comp.json()["status"], "confirmed")

            self.redemption.refresh_from_db()
            self.assertEqual(self.redemption.status, Redemption.Status.COMPLETED)
            self.assertEqual(self.redemption.delivered_weight_kg, delivered_kg)
            self.assertEqual(self.redemption.burned_amount_sjc, expected_burned)
            self.assertEqual(self.redemption.returned_amount_sjc, expected_returned)
            self.assertEqual(self.redemption.return_tax_invoice_key, nfe_key)
            self.assertEqual(self.redemption.return_tax_invoice_hash, invoice_hash)

            docs = list(self.redemption.return_documents.order_by("kind"))
            self.assertEqual(len(docs), 2)
            doc_resp = self.client.get(
                reverse(
                    "redemptions:document_file",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "document_id": docs[0].pk,
                    },
                )
            )
            self.assertEqual(doc_resp.status_code, 200)
            self.assertEqual(doc_resp["Content-Type"], "application/pdf")
            self.assertEqual(doc_resp["Cache-Control"], "private, no-store")
            doc_resp.close()

    def test_duplicate_return_tax_invoice_key_is_rejected(self) -> None:
        duplicate_key = "35260412345678000188550010000009991000009991"
        duplicate_hash = Web3.to_hex(Web3.keccak(text=duplicate_key)).lower()
        Redemption.objects.create(
            company=self.company,
            unit=self.unit,
            participant=self.participant,
            created_by=self.admin_user,
            kind=Redemption.Kind.PHYSICAL_WITHDRAWAL,
            origin=Redemption.Origin.WAREHOUSE_ERP,
            status=Redemption.Status.COMPLETED,
            network=self.network,
            soja_coin=self.soja_coin,
            unit_registry=self.unit_registry,
            chain_redemption_id=43,
            unit_chain_id=1,
            holder_address=PARTICIPANT_WALLET.address.lower(),
            requested_amount_sjc=2_000_000,
            token_decimals=6,
            requested_at=timezone.now(),
            authorized_by=self.authorizer_user,
            authorized_by_address=AUTHORIZER_WALLET.address.lower(),
            authorized_at=timezone.now(),
            authorized_block_timestamp=1_700_000_000,
            arbitration_eligible_at=timezone.now() + timedelta(days=7),
            completed_by=self.completer_user,
            completed_by_address=COMPLETER_WALLET.address.lower(),
            delivered_weight_kg=120,
            burned_amount_sjc=2_000_000,
            returned_amount_sjc=0,
            return_tax_invoice_key=duplicate_key,
            return_tax_invoice_hash=duplicate_hash,
            completed_at=timezone.now(),
        )

        self.redemption.status = Redemption.Status.AUTHORIZATION_SUBMITTED
        self.redemption.save()
        self.redemption.status = Redemption.Status.AUTHORIZATION_SUBMITTED
        self.redemption.save()
        self.redemption.status = Redemption.Status.AUTHORIZED
        self.redemption.authorized_by = self.authorizer_user
        self.redemption.authorized_by_address = AUTHORIZER_WALLET.address.lower()
        self.redemption.authorized_at = timezone.now()
        self.redemption.authorized_block_timestamp = 1_700_000_000
        self.redemption.arbitration_eligible_at = timezone.now() + timedelta(days=7)
        self.redemption.save()

        self.client.force_login(self.completer_user)
        complete_url = reverse(
            "redemptions:complete_prepare",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )
        response = self.client.post(
            complete_url,
            data={
                "wallet_address": COMPLETER_WALLET.address,
                "wallet_chain_id": self.network.chain_id,
                "delivered_weight_kg": 100,
                "return_tax_invoice_key": duplicate_key,
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("já foi utilizada em outro resgate", response.json()["error"])

        # Also verify model full_clean + partial UniqueConstraint rejects duplicate keys.
        self.redemption.status = Redemption.Status.COMPLETION_SUBMITTED
        self.redemption.save()
        self.redemption.status = Redemption.Status.COMPLETED
        self.redemption.completed_by = self.completer_user
        self.redemption.completed_by_address = COMPLETER_WALLET.address.lower()
        self.redemption.delivered_weight_kg = 100
        self.redemption.burned_amount_sjc = 1_666_667
        self.redemption.returned_amount_sjc = 333_333
        self.redemption.return_tax_invoice_key = duplicate_key
        self.redemption.return_tax_invoice_hash = duplicate_hash
        self.redemption.completed_at = timezone.now()
        with self.assertRaises(ValidationError):
            self.redemption.save()

    def test_document_ocr_extracts_return_invoice_and_weighing_ticket(self) -> None:
        from integrations.ocr import (
            OCRDocumentType,
            RedemptionReturnInvoiceOCRResult,
            RedemptionWeighingTicketOCRResult,
        )

        ocr_url = reverse(
            "redemptions:document_ocr",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )
        valid_pdf = SimpleUploadedFile(
            "retorno.pdf",
            b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n",
            content_type="application/pdf",
        )

        # User without completion permission is rejected.
        self.client.force_login(self.authorizer_user)
        denied = self.client.post(
            ocr_url,
            data={"pdf": valid_pdf, "document_type": OCRDocumentType.REDEMPTION_RETURN_INVOICE},
        )
        self.assertEqual(denied.status_code, 403)

        # Completer can extract NF-e key + delivered weight from return NF-e PDF.
        self.client.force_login(self.completer_user)
        nfe_key = "35260412345678000188550010000001231000001234"
        valid_pdf.seek(0)
        with patch(
            "redemptions.views.extract_document_fields",
            return_value=RedemptionReturnInvoiceOCRResult(
                return_tax_invoice_key=nfe_key,
                delivered_weight_kg=540,
            ),
        ) as mock_ocr:
            nfe_resp = self.client.post(
                ocr_url,
                data={"pdf": valid_pdf, "document_type": OCRDocumentType.REDEMPTION_RETURN_INVOICE},
            )
        self.assertEqual(nfe_resp.status_code, 200)
        self.assertEqual(
            nfe_resp.json(),
            {"return_tax_invoice_key": nfe_key, "delivered_weight_kg": 540},
        )
        mock_ocr.assert_called_once()

        # Completer can also extract delivered weight from outbound weighing ticket PDF.
        valid_pdf.seek(0)
        with patch(
            "redemptions.views.extract_document_fields",
            return_value=RedemptionWeighingTicketOCRResult(delivered_weight_kg=535),
        ):
            ticket_resp = self.client.post(
                ocr_url,
                data={"pdf": valid_pdf, "document_type": OCRDocumentType.REDEMPTION_WEIGHING_TICKET},
            )
        self.assertEqual(ticket_resp.status_code, 200)
        self.assertEqual(ticket_resp.json(), {"delivered_weight_kg": 535})

        # Receipt-only document types are rejected on the redemption OCR endpoint.
        valid_pdf.seek(0)
        bad_type_resp = self.client.post(
            ocr_url,
            data={"pdf": valid_pdf, "document_type": OCRDocumentType.TAX_INVOICE},
        )
        self.assertEqual(bad_type_resp.status_code, 400)


class RedemptionRequestCancellationTests(_RedemptionStageThreeMixin, TestCase):
    """Verify on-chain cancelRequest flows for authorized operators and holder links."""

    def _mock_cancel_request_chain(
        self,
        *,
        sender_address: str,
        status_code: int = 1,
        has_permission: bool = True,
        tx_status: int = 1,
    ) -> tuple[str, str, MagicMock, MagicMock, MagicMock]:
        real_w3 = Web3()
        real_soja = real_w3.eth.contract(
            address=Web3.to_checksum_address(self.soja_coin.address),
            abi=load_contract_abi(ContractInstance.Kind.SOJA_COIN),
        )
        expected_calldata = (
            real_soja.functions.cancelRequest(self.redemption.chain_redemption_id)
            ._encode_transaction_data()
            .lower()
        )
        tx_hash = "0x" + "ef" * 32

        soja_mock = MagicMock()
        soja_mock.functions.unitRegistry.return_value.call.return_value = self.unit_registry.address_normalized
        soja_mock.functions.redemptions.return_value.call.return_value = (
            Web3.to_checksum_address(PARTICIPANT_WALLET.address),
            "0x0000000000000000000000000000000000000000",
            self.redemption.requested_amount_sjc,
            self.redemption.unit_chain_id,
            status_code,
            0,
        )
        soja_mock.functions.cancelRequest.return_value._encode_transaction_data.return_value = expected_calldata

        reg_mock = MagicMock()
        reg_mock.functions.PERMISSION_AUTHORIZE_WITHDRAWAL.return_value.call.return_value = 4
        reg_mock.functions.hasPermissionForUnit.return_value.call.return_value = has_permission

        w3_mock = MagicMock()
        w3_mock.eth.get_block.return_value = {
            "timestamp": 1_700_001_500,
            "hash": bytes.fromhex("dd" * 32),
        }
        w3_mock.eth.block_number = 60
        w3_mock.eth.get_transaction.return_value = {
            "from": Web3.to_checksum_address(sender_address),
            "to": Web3.to_checksum_address(self.soja_coin.address),
            "input": expected_calldata,
        }
        w3_mock.eth.get_transaction_receipt.return_value = {
            "status": tx_status,
            "blockNumber": 58,
            "blockHash": bytes.fromhex("dd" * 32),
            "transactionHash": bytes.fromhex(tx_hash[2:]),
        }
        return expected_calldata, tx_hash, w3_mock, soja_mock, reg_mock

    def test_operator_cancel_request_end_to_end_and_permissions(self) -> None:
        detail_url = reverse(
            "redemptions:detail",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )
        self.client.force_login(self.completer_user)
        completer_detail = self.client.get(detail_url)
        self.assertEqual(completer_detail.status_code, 200)
        self.assertNotContains(completer_detail, 'id="redemption-cancel-panel"')

        self.client.force_login(self.authorizer_user)
        authorizer_detail = self.client.get(detail_url)
        self.assertEqual(authorizer_detail.status_code, 200)
        self.assertContains(authorizer_detail, 'id="redemption-cancel-panel"')
        self.assertContains(authorizer_detail, 'id="cancel-request-modal"')

        cancel_prepare_url = reverse(
            "redemptions:cancel_prepare",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )

        # Completer user cannot prepare cancelRequest (403)
        self.client.force_login(self.completer_user)
        forbidden = self.client.post(
            cancel_prepare_url,
            data=json.dumps(
                {
                    "wallet_address": COMPLETER_WALLET.address,
                    "wallet_chain_id": self.network.chain_id,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(forbidden.status_code, 403)

        # Authorizer without on-chain permission is rejected
        self.client.force_login(self.authorizer_user)
        _d, _h, deny_w3, deny_soja, deny_reg = self._mock_cancel_request_chain(
            sender_address=AUTHORIZER_WALLET.address,
            has_permission=False,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=deny_w3),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(deny_soja, deny_reg),
            ),
        ):
            onchain_denied = self.client.post(
                cancel_prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": AUTHORIZER_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                        "cancel_reason": "Motivo de cancelamento informado",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(onchain_denied.status_code, 403)

        # Authorizer prepares, starts, submits hash, and confirms RedemptionCanceled
        expected_data, tx_hash, w3_mock, soja_mock, reg_mock = self._mock_cancel_request_chain(
            sender_address=AUTHORIZER_WALLET.address,
            status_code=1,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=w3_mock),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(soja_mock, reg_mock),
            ),
        ):
            prep = self.client.post(
                cancel_prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": AUTHORIZER_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                        "cancel_reason": "Motivo de cancelamento informado",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(prep.status_code, 200)
        self.assertEqual(prep.json()["data"], expected_data)
        attempt_id = prep.json()["attempt_id"]

        started = self.client.post(
            reverse(
                "redemptions:operator_attempt_started",
                kwargs={
                    "company_id": self.company.pk,
                    "redemption_id": self.redemption.pk,
                    "attempt_id": attempt_id,
                    "action_kind": "cancel_request",
                },
            )
        )
        self.assertEqual(started.status_code, 200)
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.CANCEL_SUBMITTED)

        with patch("redemptions.services.attempts.connect_to_rpc", return_value=w3_mock):
            hashed = self.client.post(
                reverse(
                    "redemptions:operator_attempt_hash",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": attempt_id,
                        "action_kind": "cancel_request",
                    },
                ),
                data=json.dumps({"transaction_hash": tx_hash}),
                content_type="application/json",
            )
        self.assertEqual(hashed.status_code, 200)

        _d, _h, conf_w3, conf_soja, conf_reg = self._mock_cancel_request_chain(
            sender_address=AUTHORIZER_WALLET.address,
            status_code=4,
        )
        cancel_event = transaction_confirmation.DecodedContractEvent(
            event_name="RedemptionCanceled",
            transaction_hash=tx_hash,
            log_index=0,
            block_number=58,
            block_hash="0x" + "dd" * 32,
            args={
                "redemptionId": self.redemption.chain_redemption_id,
                "unitId": self.redemption.unit_chain_id,
                "holder": Web3.to_checksum_address(PARTICIPANT_WALLET.address),
            },
            contract_instance=self.soja_coin,
        )
        with (
            patch("redemptions.services.confirmation.connect_to_rpc", return_value=conf_w3),
            patch(
                "redemptions.services.confirmation.bind_redemption_contracts",
                return_value=(conf_soja, conf_reg),
            ),
            patch("blockchain.services.transaction_confirmation.connect_to_rpc", return_value=conf_w3),
            patch("blockchain.services.transaction_confirmation.bind_contract_to_web3", return_value=conf_soja),
            patch(
                "blockchain.services.transaction_confirmation._decode_receipt_events",
                return_value=[cancel_event],
            ),
        ):
            confirmed = self.client.post(
                reverse(
                    "redemptions:operator_attempt_confirm",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": attempt_id,
                        "action_kind": "cancel_request",
                    },
                )
            )
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()["status"], "confirmed")
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.CANCELED)
        self.assertEqual(self.redemption.canceled_by, self.authorizer_user)
        self.assertEqual(self.redemption.canceled_by_address, AUTHORIZER_WALLET.address.lower())
        self.assertEqual(self.redemption.cancel_reason, "Motivo de cancelamento informado")
        self.assertIsNotNone(self.redemption.canceled_at)

    def test_operator_cancel_request_revert_rolls_back_to_requested(self) -> None:
        self.client.force_login(self.authorizer_user)
        _d, tx_hash, w3_mock, soja_mock, reg_mock = self._mock_cancel_request_chain(
            sender_address=AUTHORIZER_WALLET.address,
            status_code=1,
            tx_status=0,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=w3_mock),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(soja_mock, reg_mock),
            ),
        ):
            prep = self.client.post(
                reverse(
                    "redemptions:cancel_prepare",
                    kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
                ),
                data=json.dumps(
                    {
                        "wallet_address": AUTHORIZER_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                        "cancel_reason": "Motivo de cancelamento informado",
                    }
                ),
                content_type="application/json",
            )
        attempt_id = prep.json()["attempt_id"]
        self.client.post(
            reverse(
                "redemptions:operator_attempt_started",
                kwargs={
                    "company_id": self.company.pk,
                    "redemption_id": self.redemption.pk,
                    "attempt_id": attempt_id,
                    "action_kind": "cancel_request",
                },
            )
        )
        with patch("redemptions.services.attempts.connect_to_rpc", return_value=w3_mock):
            self.client.post(
                reverse(
                    "redemptions:operator_attempt_hash",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": attempt_id,
                        "action_kind": "cancel_request",
                    },
                ),
                data=json.dumps({"transaction_hash": tx_hash}),
                content_type="application/json",
            )
        with (
            patch("redemptions.services.confirmation.connect_to_rpc", return_value=w3_mock),
            patch(
                "redemptions.services.confirmation.bind_redemption_contracts",
                return_value=(soja_mock, reg_mock),
            ),
            patch("blockchain.services.transaction_confirmation.connect_to_rpc", return_value=w3_mock),
        ):
            confirm_resp = self.client.post(
                reverse(
                    "redemptions:operator_attempt_confirm",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": attempt_id,
                        "action_kind": "cancel_request",
                    },
                )
            )
        self.assertEqual(confirm_resp.status_code, 200)
        self.assertEqual(confirm_resp.json()["status"], "failed")
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.REQUESTED)

    def test_participant_holder_cancel_request_link_flow(self) -> None:
        raw_token = "cancel-holder-token-123"
        cancel_link = RedemptionParticipantLink.objects.create(
            redemption=self.redemption,
            purpose=RedemptionParticipantLink.Purpose.CANCEL_REQUEST,
            token_hash=hash_link_token(raw_token),
            expires_at=timezone.now() + timedelta(days=2),
            created_by=self.authorizer_user,
        )

        cancel_page = self.client.get(
            reverse("redemptions:participant_cancel", kwargs={"token": raw_token})
        )
        self.assertEqual(cancel_page.status_code, 200)
        self.assertContains(cancel_page, 'id="redemption-request-flow"')
        self.assertContains(cancel_page, "Assinar e cancelar solicitação")

        prepare_url = reverse("redemptions:participant_cancel_prepare", kwargs={"token": raw_token})
        wrong_wallet = self.client.post(
            prepare_url,
            data=json.dumps(
                {
                    "wallet_address": AUTHORIZER_WALLET.address,
                    "wallet_chain_id": self.network.chain_id,
                    "cancel_reason": "Motivo de cancelamento informado",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(wrong_wallet.status_code, 400)

        expected_data, tx_hash, w3_mock, soja_mock, reg_mock = self._mock_cancel_request_chain(
            sender_address=PARTICIPANT_WALLET.address,
            status_code=1,
            has_permission=False,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=w3_mock),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(soja_mock, reg_mock),
            ),
        ):
            prep = self.client.post(
                prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": PARTICIPANT_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(prep.status_code, 200)
        self.assertEqual(prep.json()["data"], expected_data)
        attempt_id = prep.json()["attempt_id"]

        self.client.post(
            reverse(
                "redemptions:participant_cancel_started",
                kwargs={"token": raw_token, "attempt_id": attempt_id},
            )
        )
        with patch("redemptions.services.attempts.connect_to_rpc", return_value=w3_mock):
            self.client.post(
                reverse(
                    "redemptions:participant_cancel_hash",
                    kwargs={"token": raw_token, "attempt_id": attempt_id},
                ),
                data=json.dumps({"transaction_hash": tx_hash}),
                content_type="application/json",
            )

        _d, _h, conf_w3, conf_soja, conf_reg = self._mock_cancel_request_chain(
            sender_address=PARTICIPANT_WALLET.address,
            status_code=4,
            has_permission=False,
        )
        cancel_event = transaction_confirmation.DecodedContractEvent(
            event_name="RedemptionCanceled",
            transaction_hash=tx_hash,
            log_index=0,
            block_number=58,
            block_hash="0x" + "dd" * 32,
            args={
                "redemptionId": self.redemption.chain_redemption_id,
                "unitId": self.redemption.unit_chain_id,
                "holder": Web3.to_checksum_address(PARTICIPANT_WALLET.address),
            },
            contract_instance=self.soja_coin,
        )
        with (
            patch("redemptions.services.confirmation.connect_to_rpc", return_value=conf_w3),
            patch(
                "redemptions.services.confirmation.bind_redemption_contracts",
                return_value=(conf_soja, conf_reg),
            ),
            patch("blockchain.services.transaction_confirmation.connect_to_rpc", return_value=conf_w3),
            patch("blockchain.services.transaction_confirmation.bind_contract_to_web3", return_value=conf_soja),
            patch(
                "blockchain.services.transaction_confirmation._decode_receipt_events",
                return_value=[cancel_event],
            ),
        ):
            confirmed = self.client.post(
                reverse(
                    "redemptions:participant_cancel_confirm",
                    kwargs={"token": raw_token, "attempt_id": attempt_id},
                )
            )
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()["status"], "confirmed")
        self.redemption.refresh_from_db()
        cancel_link.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.CANCELED)
        self.assertIsNone(self.redemption.canceled_by)
        self.assertEqual(self.redemption.canceled_by_address, PARTICIPANT_WALLET.address.lower())
        self.assertIsNotNone(cancel_link.used_at)


class RedemptionAuthorizedWithdrawalCancellationTests(_RedemptionStageThreeMixin, TestCase):
    """Verify on-chain cancelAuthorizedWithdrawal backend preparation, confirmation, and guards."""

    def setUp(self) -> None:
        super().setUp()
        self.redemption.status = Redemption.Status.AUTHORIZATION_SUBMITTED
        self.redemption.save()
        self.redemption.status = Redemption.Status.AUTHORIZED
        self.redemption.authorized_by = self.authorizer_user
        self.redemption.authorized_by_address = AUTHORIZER_WALLET.address.lower()
        self.redemption.authorized_block_timestamp = 1_700_000_500
        self.redemption.authorized_at = timezone.now()
        self.redemption.save()

    def _mock_cancel_authorized_chain(
        self,
        *,
        sender_address: str,
        status_code: int = 2,
        has_permission: bool = True,
        tx_status: int = 1,
    ) -> tuple[str, str, MagicMock, MagicMock, MagicMock]:
        real_w3 = Web3()
        real_soja = real_w3.eth.contract(
            address=Web3.to_checksum_address(self.soja_coin.address),
            abi=load_contract_abi(ContractInstance.Kind.SOJA_COIN),
        )
        expected_calldata = (
            real_soja.functions.cancelAuthorizedWithdrawal(self.redemption.chain_redemption_id)
            ._encode_transaction_data()
            .lower()
        )
        tx_hash = "0x" + "ab" * 32

        soja_mock = MagicMock()
        soja_mock.functions.unitRegistry.return_value.call.return_value = self.unit_registry.address_normalized
        soja_mock.functions.redemptions.return_value.call.return_value = (
            Web3.to_checksum_address(PARTICIPANT_WALLET.address),
            Web3.to_checksum_address(AUTHORIZER_WALLET.address),
            self.redemption.requested_amount_sjc,
            self.redemption.unit_chain_id,
            status_code,
            1_700_000_500,
        )
        soja_mock.functions.cancelAuthorizedWithdrawal.return_value._encode_transaction_data.return_value = (
            expected_calldata
        )

        reg_mock = MagicMock()
        reg_mock.functions.PERMISSION_AUTHORIZE_WITHDRAWAL.return_value.call.return_value = 4
        reg_mock.functions.hasPermissionForUnit.return_value.call.return_value = has_permission

        w3_mock = MagicMock()
        w3_mock.eth.get_block.return_value = {
            "timestamp": 1_700_001_600,
            "hash": bytes.fromhex("ee" * 32),
        }
        w3_mock.eth.block_number = 65
        w3_mock.eth.get_transaction.return_value = {
            "from": Web3.to_checksum_address(sender_address),
            "to": Web3.to_checksum_address(self.soja_coin.address),
            "input": expected_calldata,
        }
        w3_mock.eth.get_transaction_receipt.return_value = {
            "status": tx_status,
            "blockNumber": 63,
            "blockHash": bytes.fromhex("ee" * 32),
            "transactionHash": bytes.fromhex(tx_hash[2:]),
        }
        return expected_calldata, tx_hash, w3_mock, soja_mock, reg_mock

    def test_operator_cancel_authorized_end_to_end_and_permissions(self) -> None:
        detail_url = reverse(
            "redemptions:detail",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )
        self.client.force_login(self.completer_user)
        completer_detail = self.client.get(detail_url)
        self.assertEqual(completer_detail.status_code, 200)
        self.assertNotContains(completer_detail, 'id="redemption-cancel-authorized-panel"')
        self.assertNotContains(completer_detail, 'id="cancel-authorized-modal"')

        self.client.force_login(self.authorizer_user)
        authorizer_detail = self.client.get(detail_url)
        self.assertEqual(authorizer_detail.status_code, 200)
        self.assertContains(authorizer_detail, 'id="redemption-cancel-authorized-panel"')
        self.assertContains(authorizer_detail, 'id="cancel-authorized-modal"')

        prepare_url = reverse(
            "redemptions:cancel_authorized_prepare",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )

        # Completer user cannot prepare cancelAuthorizedWithdrawal (403)
        self.client.force_login(self.completer_user)
        forbidden = self.client.post(
            prepare_url,
            data=json.dumps(
                {
                    "wallet_address": COMPLETER_WALLET.address,
                    "wallet_chain_id": self.network.chain_id,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(forbidden.status_code, 403)

        # Missing cancel_reason is rejected (400)
        self.client.force_login(self.authorizer_user)
        missing_reason = self.client.post(
            prepare_url,
            data=json.dumps(
                {
                    "wallet_address": AUTHORIZER_WALLET.address,
                    "wallet_chain_id": self.network.chain_id,
                    "cancel_reason": "   ",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(missing_reason.status_code, 400)

        # Authorizer without on-chain permission is rejected (403)
        self.client.force_login(self.authorizer_user)
        _d, _h, deny_w3, deny_soja, deny_reg = self._mock_cancel_authorized_chain(
            sender_address=AUTHORIZER_WALLET.address,
            has_permission=False,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=deny_w3),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(deny_soja, deny_reg),
            ),
        ):
            onchain_denied = self.client.post(
                prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": AUTHORIZER_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                        "cancel_reason": "Motivo de cancelamento informado",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(onchain_denied.status_code, 403)

        # Authorizer prepares, starts, submits hash, and confirms RedemptionCanceled
        expected_data, tx_hash, w3_mock, soja_mock, reg_mock = self._mock_cancel_authorized_chain(
            sender_address=AUTHORIZER_WALLET.address,
            status_code=2,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=w3_mock),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(soja_mock, reg_mock),
            ),
        ):
            prepared = self.client.post(
                prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": AUTHORIZER_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                        "cancel_reason": "Motivo de cancelamento informado",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(prepared.status_code, 200)
        payload = prepared.json()
        self.assertEqual(payload["data"], expected_data)
        attempt_id = payload["attempt_id"]

        started = self.client.post(
            reverse(
                "redemptions:operator_attempt_started",
                kwargs={
                    "company_id": self.company.pk,
                    "redemption_id": self.redemption.pk,
                    "attempt_id": attempt_id,
                    "action_kind": "cancel_authorized",
                },
            )
        )
        self.assertEqual(started.status_code, 200)
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.CANCEL_SUBMITTED)

        with patch("redemptions.services.attempts.connect_to_rpc", return_value=w3_mock):
            hashed = self.client.post(
                reverse(
                    "redemptions:operator_attempt_hash",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": attempt_id,
                        "action_kind": "cancel_authorized",
                    },
                ),
                data=json.dumps({"transaction_hash": tx_hash}),
                content_type="application/json",
            )
        self.assertEqual(hashed.status_code, 200)

        _d2, _h2, conf_w3, conf_soja, conf_reg = self._mock_cancel_authorized_chain(
            sender_address=AUTHORIZER_WALLET.address,
            status_code=4,
            tx_status=1,
        )
        cancel_event = transaction_confirmation.DecodedContractEvent(
            event_name="RedemptionCanceled",
            transaction_hash=tx_hash,
            log_index=0,
            block_number=63,
            block_hash="0x" + "ee" * 32,
            args={
                "redemptionId": self.redemption.chain_redemption_id,
                "unitId": self.redemption.unit_chain_id,
                "holder": Web3.to_checksum_address(PARTICIPANT_WALLET.address),
            },
            contract_instance=self.soja_coin,
        )
        with (
            patch("redemptions.services.confirmation.connect_to_rpc", return_value=conf_w3),
            patch(
                "redemptions.services.confirmation.bind_redemption_contracts",
                return_value=(conf_soja, conf_reg),
            ),
            patch("blockchain.services.transaction_confirmation.connect_to_rpc", return_value=conf_w3),
            patch("blockchain.services.transaction_confirmation.bind_contract_to_web3", return_value=conf_soja),
            patch(
                "blockchain.services.transaction_confirmation._decode_receipt_events",
                return_value=[cancel_event],
            ),
        ):
            confirmed = self.client.post(
                reverse(
                    "redemptions:operator_attempt_confirm",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": attempt_id,
                        "action_kind": "cancel_authorized",
                    },
                )
            )
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()["status"], "confirmed")
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.CANCELED)
        self.assertEqual(self.redemption.canceled_by, self.authorizer_user)
        self.assertEqual(self.redemption.canceled_by_address, AUTHORIZER_WALLET.address.lower())
        self.assertEqual(self.redemption.cancel_reason, "Motivo de cancelamento informado")
        self.assertIsNotNone(self.redemption.canceled_at)

    def test_cancel_authorized_guards_and_failed_tx_reverts_to_authorized(self) -> None:
        prepare_url = reverse(
            "redemptions:cancel_authorized_prepare",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )
        self.client.force_login(self.authorizer_user)

        # In-flight completion attempt blocks cancelAuthorizedWithdrawal
        complete_tx = BlockchainTransaction.objects.create(
            company=self.company,
            network=self.network,
            contract=self.soja_coin,
            operation_type="redemption",
            sender_address=COMPLETER_WALLET.address.lower(),
            status=BlockchainTransaction.Status.PREPARED,
        )
        complete_attempt = RedemptionAttempt.objects.create(
            redemption=self.redemption,
            transaction=complete_tx,
            requested_by=self.completer_user,
            kind=RedemptionAttempt.Kind.COMPLETE,
            sender_address=COMPLETER_WALLET.address.lower(),
            prepared_data="0xdeadbeef",
            expected_arguments={
                "chain_redemption_id": self.redemption.chain_redemption_id,
                "unit_chain_id": self.redemption.unit_chain_id,
                "delivered_weight_kg": 10,
                "return_tax_invoice_hash": "0x" + "11" * 32,
                "return_tax_invoice_key": "2" * 44,
            },
            submission_started_at=timezone.now(),
        )
        blocked = self.client.post(
            prepare_url,
            data=json.dumps(
                {
                    "wallet_address": AUTHORIZER_WALLET.address,
                    "wallet_chain_id": self.network.chain_id,
                    "cancel_reason": "Motivo de cancelamento informado",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(blocked.status_code, 400)
        from blockchain.services.transactions import fail_transaction

        fail_transaction(complete_tx, "Aborted in test")
        complete_attempt.refresh_from_db()

        # Prepare and fail -> redemption status reverts to AUTHORIZED (not REQUESTED)
        expected_data, tx_hash, w3_mock, soja_mock, reg_mock = self._mock_cancel_authorized_chain(
            sender_address=AUTHORIZER_WALLET.address,
            status_code=2,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=w3_mock),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(soja_mock, reg_mock),
            ),
        ):
            prepared = self.client.post(
                prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": AUTHORIZER_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                        "cancel_reason": "Motivo de cancelamento informado",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(prepared.status_code, 200)
        attempt_id = prepared.json()["attempt_id"]

        self.client.post(
            reverse(
                "redemptions:operator_attempt_started",
                kwargs={
                    "company_id": self.company.pk,
                    "redemption_id": self.redemption.pk,
                    "attempt_id": attempt_id,
                    "action_kind": "cancel_authorized",
                },
            )
        )
        rejected = self.client.post(
            reverse(
                "redemptions:operator_attempt_rejected",
                kwargs={
                    "company_id": self.company.pk,
                    "redemption_id": self.redemption.pk,
                    "attempt_id": attempt_id,
                    "action_kind": "cancel_authorized",
                },
            ),
            data=json.dumps({"reason": "User rejected"}),
            content_type="application/json",
        )
        self.assertEqual(rejected.status_code, 200)
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.AUTHORIZED)

        # Cannot prepare when status is REQUESTED
        requested_redemption = Redemption.objects.create(
            company=self.company,
            unit=self.unit,
            participant=self.redemption.participant,
            network=self.network,
            soja_coin=self.soja_coin,
            unit_registry=self.unit_registry,
            holder_address=PARTICIPANT_WALLET.address.lower(),
            requested_amount_sjc=500,
            requested_mass_mg=500 * 60,
            unit_chain_id=self.redemption.unit_chain_id,
            chain_redemption_id=99,
            status=Redemption.Status.REQUESTED,
            created_by=self.authorizer_user,
        )
        wrong_status = self.client.post(
            reverse(
                "redemptions:cancel_authorized_prepare",
                kwargs={"company_id": self.company.pk, "redemption_id": requested_redemption.pk},
            ),
            data=json.dumps(
                {
                    "wallet_address": AUTHORIZER_WALLET.address,
                    "wallet_chain_id": self.network.chain_id,
                    "cancel_reason": "Motivo de cancelamento informado",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(wrong_status.status_code, 400)
