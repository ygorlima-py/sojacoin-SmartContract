"""Focused tests for redemption model invariants, constraints and immutability."""

from __future__ import annotations

import hashlib
import json
import tempfile
from datetime import timedelta
from decimal import Decimal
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

from blockchain.models import BlockchainTransaction, ContractInstance, Network
from blockchain.services import transaction_confirmation
from blockchain.services.contracts import load_contract_abi
from companies.models import Company, CompanyMembership, Unit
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
from .services import request_email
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
