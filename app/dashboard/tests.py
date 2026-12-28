"""Tests for the Barter-first company dashboard home."""

from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from barter.models import CPR, BarterOrder, TradingContract
from companies.models import Company, CompanyMembership, MembershipRole
from companies.navigation import get_company_landing_url
from participants.models import Participant


User = get_user_model()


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
