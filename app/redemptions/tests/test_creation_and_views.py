"""Redemption creation service and list/detail view tests."""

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

