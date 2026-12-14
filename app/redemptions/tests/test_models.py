"""Redemption model invariants, constraints, and audit tests."""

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

from ..models import (
    MG_PER_SJC_UNIT,
    REDEMPTION_OPERATION_TYPE,
    WITHDRAWAL_PERIOD_SECONDS,
    Redemption,
    RedemptionAttempt,
    RedemptionParticipantLink,
    RedemptionReturnDocument,
)
from ..services import hash_link_token, request_email
from ..services.creation import (
    create_redemption_request,
    sjc_decimal_to_minimal_units,
)
from ..utils import session_token_key
from .base import (
    AUTHORIZER_WALLET,
    COMPLETER_WALLET,
    PARTICIPANT_WALLET,
    SAMPLE_NFE_HASH,
    SAMPLE_NFE_KEY,
    SAMPLE_PDF_BYTES,
    RedemptionStageThreeMixin,
)

User = get_user_model()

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

