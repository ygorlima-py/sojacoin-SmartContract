"""Tests for the company dashboard's wallet-verification onboarding."""

from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override

from eth_account import Account
from eth_account.messages import encode_defunct

from accounts.models import UserWallet, Wallet, WalletVerificationChallenge
from accounts.services.wallet_verification import (
    consume_wallet_verification_challenge,
    create_wallet_verification_challenge,
)
from barter.models import CPR, BarterOrder, TradingContract
from blockchain.models import (
    BlockchainTransaction,
    ContractInstance,
    Network,
    UnitRegistrationAttempt,
    UNIT_REGISTRATION_OPERATION_TYPE,
)
from companies.models import Company, CompanyMembership, MembershipRole, Unit, UnitAccess
from companies.navigation import get_company_landing_url
from participants.models import Participant
from receipts.models import Receipt
from .services import resolve_wallet_onboarding_network


User = get_user_model()


class WalletOnboardingTests(TestCase):
    """Cover access, network resolution, and verified success rendering."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="wallet-onboarding-member",
            password="secure-test-password",
        )
        self.company = Company.objects.create(
            legal_name="Wallet Onboarding Company",
            cnpj="11444777000323",
        )
        self.membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.user,
        )
        self.unit = Unit.objects.create(
            company=self.company,
            name="Assigned unit",
            code="ASSIGNED",
            cnpj="11444777000404",
            chain_unit_id=1,
        )
        UnitAccess.objects.create(
            membership=self.membership,
            unit=self.unit,
            can_receive=True,
        )
        self.network = self._create_network("Test network", 97)
        self._register_unit(self.unit, self.network, "1")
        self.client.force_login(self.user)
        self.url = reverse(
            "dashboard:wallet_onboarding",
            kwargs={"company_id": self.company.pk},
        )

    def _create_network(self, name: str, chain_id: int) -> Network:
        """Create a valid network fixture for the company unit registration."""

        return Network.objects.create(
            name=name,
            chain_id=chain_id,
            rpc_url=f"http://127.0.0.1:{8545 + chain_id}",
            active=True,
        )

    def _register_unit(self, unit: Unit, network: Network, suffix: str) -> None:
        """Create the local evidence recorded after a confirmed unit registration."""

        contract, _created = ContractInstance.objects.get_or_create(
            company=self.company,
            network=network,
            kind=ContractInstance.Kind.UNIT_REGISTRY,
            defaults={
                "address": f"0x{network.chain_id:040x}",
                "version": "test-1",
            },
        )
        now = timezone.now()
        transaction_record = BlockchainTransaction.objects.create(
            company=self.company,
            network=network,
            contract=contract,
            operation_type=UNIT_REGISTRATION_OPERATION_TYPE,
            sender_address="0x2222222222222222222222222222222222222222",
            transaction_hash=f"0x{suffix * 64}",
            status=BlockchainTransaction.Status.CONFIRMED,
            block_number=101,
            block_hash=f"0x{suffix * 64}",
            submitted_at=now - timedelta(minutes=1),
            confirmed_at=now,
        )
        UnitRegistrationAttempt.objects.create(
            unit=unit,
            transaction=transaction_record,
            unit_code=unit.code,
            registration_hash=f"0x{'a' * 64}",
            prepared_data="0x1234",
            is_open=False,
        )

    def test_dashboard_prompt_uses_only_confirmed_unit_network(self) -> None:
        """An unverified member receives a prompt with the registered chain."""

        response = self.client.get(self.url, HTTP_HX_REQUEST="true")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Conecte sua carteira")
        self.assertContains(response, "Test network · ID 97")
        self.assertContains(response, 'data-chain-id="97"')

    def test_prompt_uses_the_selected_english_locale(self) -> None:
        """The onboarding prompt follows the site's current language choice."""

        with override("en"):
            response = self.client.get(
                self.url,
                HTTP_HX_REQUEST="true",
                HTTP_ACCEPT_LANGUAGE="en",
            )

        self.assertContains(response, "Connect your wallet")
        self.assertContains(response, "Connect wallet")
        self.assertContains(response, "Test network · ID 97")

    def test_non_htmx_and_other_company_access_are_rejected(self) -> None:
        """The fragment requires HTMX and remains scoped to the signed-in member."""

        self.assertEqual(self.client.get(self.url).status_code, 400)

        other_user = User.objects.create_user(
            username="unrelated-member",
            password="secure-test-password",
        )
        self.client.force_login(other_user)
        self.assertEqual(
            self.client.get(self.url, HTTP_HX_REQUEST="true").status_code,
            404,
        )

    def test_missing_and_ambiguous_networks_never_offer_connect(self) -> None:
        """The UI does not guess when unit access has no single active chain."""

        existing_access = UnitAccess.objects.get(
            membership=self.membership,
            unit=self.unit,
        )
        existing_access.active = False
        existing_access.save()
        second_unit = Unit.objects.create(
            company=self.company,
            name="Unregistered unit",
            code="UNREGISTERED",
            cnpj="11444777000757",
        )
        UnitAccess.objects.create(
            membership=self.membership,
            unit=second_unit,
            can_receive=True,
        )
        network, state = resolve_wallet_onboarding_network(self.membership)
        self.assertIsNone(network)
        self.assertEqual(state, "missing")

        second_unit.chain_unit_id = 2
        second_unit.save()
        self._register_unit(second_unit, self.network, "2")
        second_network = self._create_network("Second test network", 31337)
        third_unit = Unit.objects.create(
            company=self.company,
            name="Second registered unit",
            code="SECOND",
            cnpj="11444777000595",
            chain_unit_id=3,
        )
        UnitAccess.objects.create(
            membership=self.membership,
            unit=third_unit,
            can_issue=True,
        )
        self._register_unit(third_unit, second_network, "3")

        network, state = resolve_wallet_onboarding_network(self.membership)
        self.assertIsNone(network)
        self.assertEqual(state, "ambiguous")

        response = self.client.get(self.url, HTTP_HX_REQUEST="true")
        self.assertContains(response, "redes diferentes")
        self.assertNotContains(response, "data-wallet-onboarding-connect")

    def test_success_requires_a_consumed_challenge_for_this_user_and_network(self) -> None:
        """The green state appears only after the wallet service consumes a signature."""

        account = Account.create()
        challenge = create_wallet_verification_challenge(
            self.user,
            account.address,
            self.network.chain_id,
        )
        signature = Account.sign_message(
            encode_defunct(text=challenge.message),
            private_key=account.key,
        ).signature.hex()
        consume_wallet_verification_challenge(self.user, challenge.pk, signature)

        response = self.client.post(
            self.url,
            {"action": "complete", "challenge_id": challenge.pk},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Carteira conectada e verificada")
        self.assertNotContains(response, "permissões da unidade")

        prompt_response = self.client.get(self.url, HTTP_HX_REQUEST="true")
        self.assertEqual(prompt_response.status_code, 204)

    def test_success_is_not_shown_for_another_members_challenge(self) -> None:
        """A challenge belonging to a different account cannot complete onboarding."""

        other_user = User.objects.create_user(
            username="challenge-owner",
            password="secure-test-password",
        )
        account = Account.create()
        challenge = create_wallet_verification_challenge(
            other_user,
            account.address,
            self.network.chain_id,
        )
        challenge.status = WalletVerificationChallenge.Status.CONSUMED
        challenge.signature = "0xsignature"
        challenge.consumed_at = timezone.now()
        challenge.save()
        challenge.user_wallet.verification_status = UserWallet.VerificationStatus.VERIFIED
        challenge.user_wallet.verified_at = timezone.now()
        challenge.user_wallet.save()

        response = self.client.post(
            self.url,
            {"action": "complete", "challenge_id": challenge.pk},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Carteira conectada e verificada")
        self.assertContains(response, "A verificação não foi confirmada")

    def test_existing_verified_wallet_skips_the_prompt(self) -> None:
        """An already-verified member does not see the first-login prompt again."""

        wallet = Wallet.objects.create(
            address="0x3333333333333333333333333333333333333333"
        )
        UserWallet.objects.create(
            user=self.user,
            wallet=wallet,
            verification_status=UserWallet.VerificationStatus.VERIFIED,
            verified_at=timezone.now(),
        )

        response = self.client.get(self.url, HTTP_HX_REQUEST="true")

        self.assertEqual(response.status_code, 204)

    def test_dismissal_hides_prompt_for_current_session(self) -> None:
        """Closing the prompt suppresses it for this browser session only."""

        response = self.client.post(
            self.url,
            {"action": "dismiss"},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.client.get(self.url, HTTP_HX_REQUEST="true").status_code,
            204,
        )


class CompanyHomeStageOneTests(TestCase):
    """Verify cleaned sidebar navigation, unlocked participants, and Barter-first home."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.grantor = User.objects.create_user(
            username="home-stage1-grantor",
            password="secure-test-password",
        )
        cls.admin = User.objects.create_user(
            username="home-stage1-admin",
            password="secure-test-password",
        )
        cls.company = Company.objects.create(
            legal_name="Revenda Sem Armazém Ltda",
            cnpj="11444777000161",
        )
        cls.membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.admin,
        )
        MembershipRole.objects.create(
            membership=cls.membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=cls.grantor,
        )
        cls.participant = Participant.objects.create(
            company=cls.company,
            person_type=Participant.PersonType.INDIVIDUAL,
            name="Produtor Teste",
            document="52998224725",
            postal_code="78550000",
            street_address="Rodovia MT-140",
            address_number="Km 5",
            neighborhood="Rural",
            city="Sinop",
            state_uf="MT",
            created_by=cls.admin,
        )
        cls.order = BarterOrder.objects.create(
            company=cls.company,
            participant=cls.participant,
            order_number="PED-STAGE1-01",
            crop_year="2025/2026",
            package_value=Decimal("120000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=60_000,
            due_date=date.today() - timedelta(days=2),
            status=BarterOrder.Status.DEFAULTED,
            created_by=cls.admin,
        )
        cls.cpr = CPR.objects.create(
            company=cls.company,
            participant=cls.participant,
            cpr_number="CPR-STAGE1-01",
            crop_year="2025/2026",
            initial_kg=60_000,
            due_date=date.today() - timedelta(days=2),
            status=CPR.Status.OVERDUE,
            created_by=cls.admin,
        )
        cls.contract = TradingContract.objects.create(
            company=cls.company,
            contract_holder=TradingContract.ContractHolder.PRODUCER,
            participant=cls.participant,
            trading_name="Trading Modelo",
            trading_cnpj="11444777000242",
            contract_number="CCV-STAGE1-01",
            delivery_location="Sinop/MT",
            crop_year="2025/2026",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            price_per_bag=Decimal("125.00"),
            created_by=cls.admin,
        )

    def setUp(self) -> None:
        self.client.force_login(self.admin)

    def test_company_without_units_opens_home_and_unlocks_participants(self) -> None:
        """Companies without units land on Home, access Participantes, and see zero SJC UI."""

        home_url = reverse("dashboard:home", kwargs={"company_id": self.company.pk})
        self.assertEqual(get_company_landing_url(self.membership), home_url)

        response = self.client.get(home_url)
        self.assertEqual(response.status_code, 200)

        # Sidebar unlocks Home & Participantes, omits SJC links and hidden operations without units.
        participants_url = reverse("participants:list", kwargs={"company_id": self.company.pk})
        self.assertContains(response, f'href="{home_url}"')
        self.assertContains(response, f'href="{participants_url}"')
        self.assertNotContains(response, "Emissões")
        self.assertNotContains(response, "Resgates")
        self.assertNotContains(response, "Saldos")
        self.assertNotContains(response, "Recebimentos")

        # Home drops MetaMask onboarding & SJC tables while showing Barter metrics and alerts.
        self.assertNotContains(response, "wallet-onboarding-slot")
        self.assertNotContains(response, "wallet_onboarding.js")
        self.assertNotContains(response, "Emissões recentes")
        self.assertNotContains(response, "Lotes aguardando participante")
        self.assertContains(response, "Pedidos em barter ativos")
        self.assertContains(response, "CPRs em aberto")
        self.assertContains(response, "Pedidos em barter vencidos")
        self.assertContains(response, "CPRs vencidas / em execução")

        # Direct participants navigation succeeds without any Unit record.
        participants_response = self.client.get(participants_url)
        self.assertEqual(participants_response.status_code, 200)
        self.assertContains(participants_response, "Produtor Teste")

    def test_company_with_branch_unit_only_hides_receipts_nav_until_warehouse_enabled(self) -> None:
        """Non-warehouse branch units keep OPERAÇÕES/Recebimentos hidden; warehouse units unlock it."""

        branch_unit = Unit.objects.create(
            company=self.company,
            name="Filial Comercial",
            code="FILIAL-COM",
            cnpj="11444777000676",
            is_warehouse=False,
        )
        home_url = reverse("dashboard:home", kwargs={"company_id": self.company.pk})
        receipts_list_url = reverse("receipts:list", kwargs={"company_id": self.company.pk})
        branch_home = self.client.get(home_url)
        self.assertEqual(branch_home.status_code, 200)
        self.assertNotContains(branch_home, f'href="{receipts_list_url}"')

        branch_unit.delete()
        unit = Unit.objects.create(
            company=self.company,
            name="Filial Armazém",
            code="FILIAL1",
            cnpj="11444777000323",
            is_warehouse=True,
        )
        MembershipRole.objects.create(
            membership=self.membership,
            role=MembershipRole.Role.RECEIVING,
            granted_by=self.grantor,
        )
        UnitAccess.objects.create(
            membership=self.membership,
            unit=unit,
            can_receive=True,
        )
        receipt = Receipt.objects.create(
            company=self.company,
            participant=self.participant,
            unit=unit,
            crop_year="2025/2026",
            status=Receipt.Status.CONFIRMED,
            created_by=self.admin,
        )

        home_response = self.client.get(home_url)
        self.assertContains(home_response, f'href="{receipts_list_url}"')
        self.assertContains(home_response, "Confirmado")
        self.assertNotContains(home_response, "Emissões recentes")
        self.assertNotContains(home_response, "Resgates")
        self.assertNotContains(home_response, "Saldos")

        detail_response = self.client.get(
            reverse(
                "receipts:detail",
                kwargs={"company_id": self.company.pk, "receipt_id": receipt.pk},
            )
        )
        self.assertEqual(detail_response.status_code, 200)
        self.assertNotContains(detail_response, "issuance-batch-ui")
        self.assertNotContains(detail_response, "Lote de emissão")
        self.assertNotContains(detail_response, "issuance_batch.js")
        self.assertNotContains(detail_response, "Registrar o recebimento na blockchain")
