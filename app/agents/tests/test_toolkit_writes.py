"""Unit and security tests for Phase 2 write methods on domain toolkits."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from agents.exceptions import (
    DEFAULT_NOT_FOUND_MESSAGE,
    AgentNotFoundError,
    AgentPermissionError,
    AgentValidationError,
)
from agents.runtime import load_execution_context
from agents.toolkits import (
    BarterOrderToolkit,
    CPRToolkit,
    GeomonitoringToolkit,
    ProducerToolkit,
    TradingContractToolkit,
)
from barter.models import (
    CPR,
    BarterOrder,
    Currency,
    TradingContract,
    TradingContractAllocation,
)
from companies.models import Company, CompanyMembership, MembershipRole, Unit, UnitAccess
from geomonitoring.models import FarmProperty
from participants.models import Participant

User = get_user_model()


def _valid_cpf(prefix: str = "529982247") -> str:
    digits = [int(ch) for ch in prefix]
    for weight in (10, 11):
        total = sum(d * (weight - i) for i, d in enumerate(digits))
        rem = (total * 10) % 11
        digits.append(0 if rem == 10 else rem)
    return "".join(str(d) for d in digits)


class ToolkitWriteOperationsTests(TestCase):
    """Covers permission gates, IDOR isolation, block reasons, and diffs for 7 writes."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.admin = User.objects.create_user(username="wt_admin", password="pw")
        cls.readonly = User.objects.create_user(username="wt_readonly", password="pw")
        cls.branch_writer = User.objects.create_user(username="wt_branch", password="pw")
        cls.owner_writer = User.objects.create_user(username="wt_owner", password="pw")
        cls.outsider = User.objects.create_user(username="wt_outsider", password="pw")

        cls.company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Agro Escrita Ltda",
            cnpj="11222333000181",
            active=True,
        )
        cls.other_company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Outra Empresa Ltda",
            cnpj="44555666000170",
            active=True,
        )
        cls.unit_a = Unit.objects.create(
            company=cls.company,
            name="Filial Norte",
            code="FN",
            cnpj="11222333000262",
            is_warehouse=True,
            active=True,
        )
        cls.unit_b = Unit.objects.create(
            company=cls.company,
            name="Filial Sul",
            code="FS",
            cnpj="11222333000343",
            is_warehouse=True,
            active=True,
        )

        m_admin = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.admin,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
        )
        MembershipRole.objects.create(
            membership=m_admin,
            role=MembershipRole.Role.ADMINISTRATOR,
        )
        CompanyMembership.objects.create(
            company=cls.company,
            user=cls.readonly,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
        )
        m_branch = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.branch_writer,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            can_manage_producers=True,
            can_manage_orders=True,
            can_manage_cprs=True,
            can_manage_contracts=True,
        )
        UnitAccess.objects.create(membership=m_branch, unit=cls.unit_a, can_view=True, active=True)

        CompanyMembership.objects.create(
            company=cls.company,
            user=cls.owner_writer,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            can_manage_producers=True,
            can_manage_orders=True,
            can_manage_cprs=True,
            can_manage_contracts=True,
        )
        m_outsider = CompanyMembership.objects.create(
            company=cls.other_company,
            user=cls.outsider,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
        )
        MembershipRole.objects.create(
            membership=m_outsider,
            role=MembershipRole.Role.ADMINISTRATOR,
        )

        cls.producer_a = Participant.objects.create(
            company=cls.company,
            created_by=cls.admin,
            responsible_user=cls.owner_writer,
            name="Produtor Alfa",
            document=_valid_cpf("529982247"),
            postal_code="78890000",
            street_address="Rua 1",
            address_number="10",
            neighborhood="Centro",
            city="Sorriso",
            state_uf="MT",
        )
        cls.producer_a.units.add(cls.unit_a)

        cls.producer_b = Participant.objects.create(
            company=cls.company,
            created_by=cls.admin,
            responsible_user=cls.admin,
            name="Produtor Beta",
            document=_valid_cpf("111444777"),
            postal_code="78550000",
            street_address="Rua 2",
            address_number="20",
            neighborhood="Centro",
            city="Sinop",
            state_uf="MT",
        )
        cls.producer_b.units.add(cls.unit_b)

        cls.producer_outsider = Participant.objects.create(
            company=cls.other_company,
            created_by=cls.outsider,
            responsible_user=cls.outsider,
            name="Produtor Externo",
            document=_valid_cpf("123456789"),
            postal_code="78890000",
            street_address="Rua X",
            address_number="99",
            neighborhood="Centro",
            city="Cuiabá",
            state_uf="MT",
        )

        cls.farm_a = FarmProperty.objects.create(
            company=cls.company,
            created_by=cls.admin,
            responsible_user=cls.owner_writer,
            unit=cls.unit_a,
            participant=cls.producer_a,
            name="Fazenda Alfa",
            producer_name=cls.producer_a.name,
            municipality="Sorriso",
            state_uf="MT",
        )
        cls.farm_b = FarmProperty.objects.create(
            company=cls.company,
            created_by=cls.admin,
            responsible_user=cls.admin,
            unit=cls.unit_b,
            participant=cls.producer_b,
            name="Fazenda Beta",
            producer_name=cls.producer_b.name,
            municipality="Sinop",
            state_uf="MT",
        )

        today = date.today()
        cls.order_open = BarterOrder.objects.create(
            company=cls.company,
            unit=cls.unit_a,
            created_by=cls.admin,
            responsible_user=cls.owner_writer,
            participant=cls.producer_a,
            order_number="PED-OPEN-1",
            crop_year="2026/2027",
            currency=Currency.BRL,
            package_value=Decimal("100000.00"),
            locked_price_per_bag=Decimal("100.00"),
            locked_kg=60000,
            due_date=today + timedelta(days=60),
            delivery_mode=BarterOrder.DeliveryMode.OWN_UNIT,
            delivery_unit=cls.unit_a,
            status=BarterOrder.Status.ACTIVE,
        )
        cls.order_b = BarterOrder.objects.create(
            company=cls.company,
            unit=cls.unit_b,
            created_by=cls.admin,
            responsible_user=cls.admin,
            participant=cls.producer_b,
            order_number="PED-B-1",
            crop_year="2026/2027",
            currency=Currency.BRL,
            package_value=Decimal("100000.00"),
            locked_price_per_bag=Decimal("100.00"),
            locked_kg=60000,
            due_date=today + timedelta(days=60),
            delivery_mode=BarterOrder.DeliveryMode.OWN_UNIT,
            delivery_unit=cls.unit_b,
            status=BarterOrder.Status.ACTIVE,
        )
        cls.order_allocated = BarterOrder.objects.create(
            company=cls.company,
            unit=cls.unit_a,
            created_by=cls.admin,
            responsible_user=cls.admin,
            participant=cls.producer_a,
            order_number="PED-ALLOC-1",
            crop_year="2026/2027",
            currency=Currency.BRL,
            package_value=Decimal("100000.00"),
            locked_price_per_bag=Decimal("100.00"),
            locked_kg=60000,
            due_date=today + timedelta(days=60),
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            status=BarterOrder.Status.ACTIVE,
        )

        cls.cpr_open = CPR.objects.create(
            company=cls.company,
            unit=cls.unit_a,
            created_by=cls.admin,
            responsible_user=cls.owner_writer,
            participant=cls.producer_a,
            cpr_number="CPR-OPEN-1",
            crop_year="2026/2027",
            modality=CPR.Modality.PHYSICAL,
            issue_date=today - timedelta(days=5),
            due_date=today + timedelta(days=90),
            initial_kg=30000,
            status=CPR.Status.OPEN,
        )
        cls.cpr_b = CPR.objects.create(
            company=cls.company,
            unit=cls.unit_b,
            created_by=cls.admin,
            responsible_user=cls.admin,
            participant=cls.producer_b,
            cpr_number="CPR-B-1",
            crop_year="2026/2027",
            modality=CPR.Modality.PHYSICAL,
            issue_date=today - timedelta(days=5),
            due_date=today + timedelta(days=90),
            initial_kg=30000,
            status=CPR.Status.OPEN,
        )

        cls.contract_open = TradingContract.objects.create(
            company=cls.company,
            unit=cls.unit_a,
            created_by=cls.admin,
            responsible_user=cls.owner_writer,
            contract_holder=TradingContract.ContractHolder.PRODUCER,
            participant=cls.producer_a,
            trading_name="Trading Teste",
            trading_cnpj="11222333000424",
            delivery_location="Sorriso/MT",
            freight_mode=TradingContract.FreightMode.CIF,
            contract_number="CCV-OPEN-1",
            crop_year="2026/2027",
            currency=Currency.BRL,
            pricing_type=TradingContract.PricingType.FIXED,
            price_per_bag=Decimal("120.00"),
            total_contract_kg=60000,
            assigned_to_revenda_kg=60000,
            status=TradingContract.Status.ACTIVE,
        )
        cls.contract_with_alloc = TradingContract.objects.create(
            company=cls.company,
            unit=cls.unit_a,
            created_by=cls.admin,
            responsible_user=cls.admin,
            contract_holder=TradingContract.ContractHolder.PRODUCER,
            participant=cls.producer_a,
            trading_name="Trading Teste",
            trading_cnpj="11222333000424",
            delivery_location="Sorriso/MT",
            freight_mode=TradingContract.FreightMode.CIF,
            contract_number="CCV-ALLOC-1",
            crop_year="2026/2027",
            currency=Currency.BRL,
            pricing_type=TradingContract.PricingType.FIXED,
            price_per_bag=Decimal("120.00"),
            total_contract_kg=60000,
            assigned_to_revenda_kg=60000,
            status=TradingContract.Status.ACTIVE,
        )
        TradingContractAllocation.objects.create(
            trading_contract=cls.contract_with_alloc,
            barter_order=cls.order_allocated,
            allocated_kg=60000,
        )

    def _ctx(self, user, company=None):
        return load_execution_context(
            user_id=user.pk,
            company_id=(company or self.company).pk,
        )

    def test_readonly_member_is_denied_on_all_seven_write_methods(self) -> None:
        ro_ctx = self._ctx(self.readonly)

        with self.assertRaises(AgentPermissionError):
            ProducerToolkit(ro_ctx).create(
                name="Sem Perm",
                document=_valid_cpf("390533447"),
                postal_code="78890000",
                street_address="Rua 1",
                address_number="1",
                neighborhood="Centro",
                city="Sorriso",
                state_uf="MT",
            )
        with self.assertRaises(AgentPermissionError):
            ProducerToolkit(ro_ctx).update(participant_id=self.producer_a.pk, city="Lucas")
        with self.assertRaises(AgentPermissionError):
            GeomonitoringToolkit(ro_ctx).create(name="Fazenda Negada")
        with self.assertRaises(AgentPermissionError):
            GeomonitoringToolkit(ro_ctx).update(farm_id=self.farm_a.pk, name="Outro Nome")
        with self.assertRaises(AgentPermissionError):
            BarterOrderToolkit(ro_ctx).cancel(order_id=self.order_open.pk)
        with self.assertRaises(AgentPermissionError):
            CPRToolkit(ro_ctx).cancel(cpr_id=self.cpr_open.pk)
        with self.assertRaises(AgentPermissionError):
            TradingContractToolkit(ro_ctx).cancel(contract_id=self.contract_open.pk)

    def test_producer_create_and_update_patch_and_idor(self) -> None:
        admin_tk = ProducerToolkit(self._ctx(self.admin))
        created = admin_tk.create(
            name="Novo Produtor",
            document=_valid_cpf("390533447"),
            postal_code="78890000",
            street_address="Av Brasil",
            address_number="100",
            neighborhood="Centro",
            city="Sorriso",
            state_uf="MT",
        )
        self.assertEqual(created["name"], "Novo Produtor")
        self.assertTrue(Participant.objects.filter(pk=created["id"]).exists())

        updated = admin_tk.update(
            participant_id=created["id"],
            city="Lucas do Rio Verde",
            phone="66999990000",
        )
        self.assertEqual(updated["changes"]["city"]["before"], "Sorriso")
        self.assertEqual(updated["changes"]["city"]["after"], "Lucas do Rio Verde")
        self.assertEqual(updated["changes"]["phone"]["after"], "66999990000")

        # Invalid CPF delegates to domain validation.
        with self.assertRaises(AgentValidationError):
            admin_tk.update(participant_id=created["id"], document="123456789")

        # Branch and cross-company isolation return neutral IDOR error.
        branch_tk = ProducerToolkit(self._ctx(self.branch_writer))
        with self.assertRaises(AgentNotFoundError) as ctx:
            branch_tk.update(participant_id=self.producer_b.pk, city="Outro")
        self.assertEqual(str(ctx.exception), DEFAULT_NOT_FOUND_MESSAGE)

        outsider_tk = ProducerToolkit(self._ctx(self.outsider, self.other_company))
        with self.assertRaises(AgentNotFoundError) as ctx:
            outsider_tk.update(participant_id=self.producer_a.pk, city="Invasão")
        self.assertEqual(str(ctx.exception), DEFAULT_NOT_FOUND_MESSAGE)

    def test_farm_create_and_update_gate_scope_and_coordinates(self) -> None:
        branch_tk = GeomonitoringToolkit(self._ctx(self.branch_writer))
        created = branch_tk.create(
            name="Fazenda Nova",
            participant_id=self.producer_a.pk,
            unit_id=self.unit_a.pk,
            municipality="Sorriso",
            state_uf="MT",
            car_code="MT-1234567",
            car_status=FarmProperty.CarStatus.ACTIVE,
            latitude=-12.5425,
            longitude=-55.7211,
        )
        self.assertEqual(created["farm"]["participant_id"], self.producer_a.pk)
        self.assertAlmostEqual(created["farm"]["latitude"], -12.5425, places=4)

        updated = branch_tk.update(
            farm_id=created["id"],
            municipality="Tapurah",
        )
        self.assertEqual(updated["changes"]["municipality"]["before"], "Sorriso")
        self.assertEqual(updated["changes"]["municipality"]["after"], "Tapurah")
        # Preserved coordinates when omitted from patch.
        self.assertAlmostEqual(updated["farm"]["latitude"], -12.5425, places=4)

        # Incomplete coordinate pair fails cleanly via domain service.
        with self.assertRaises(AgentValidationError):
            branch_tk.create(name="Fazenda Sem Lon", latitude=-12.5)

        # Out-of-branch farm, producer, and unit fail neutrally.
        with self.assertRaises(AgentNotFoundError) as ctx:
            branch_tk.update(farm_id=self.farm_b.pk, name="Invasão")
        self.assertEqual(str(ctx.exception), DEFAULT_NOT_FOUND_MESSAGE)

        with self.assertRaises(AgentNotFoundError):
            branch_tk.create(name="Fazenda Cruzada", participant_id=self.producer_b.pk)

        with self.assertRaises(AgentNotFoundError):
            branch_tk.create(name="Fazenda Unidade B", unit_id=self.unit_b.pk)

    def test_cancel_operations_respect_scope_and_business_rules(self) -> None:
        branch_orders = BarterOrderToolkit(self._ctx(self.branch_writer))
        with self.assertRaises(AgentNotFoundError):
            branch_orders.cancel(order_id=self.order_b.pk)

        admin_orders = BarterOrderToolkit(self._ctx(self.admin))
        with self.assertRaises(AgentValidationError):
            admin_orders.cancel(order_id=self.order_allocated.pk)

        canceled_order = branch_orders.cancel(order_id=self.order_open.pk)
        self.assertEqual(canceled_order["status"], BarterOrder.Status.CANCELED)

        # Cancel same order twice hits domain block reason.
        with self.assertRaises(AgentValidationError):
            branch_orders.cancel(order_id=self.order_open.pk)

        branch_cprs = CPRToolkit(self._ctx(self.branch_writer))
        with self.assertRaises(AgentNotFoundError):
            branch_cprs.cancel(cpr_id=self.cpr_b.pk)
        canceled_cpr = branch_cprs.cancel(cpr_id=self.cpr_open.pk)
        self.assertEqual(canceled_cpr["status"], CPR.Status.CANCELED)

        admin_contracts = TradingContractToolkit(self._ctx(self.admin))
        with self.assertRaises(AgentValidationError):
            admin_contracts.cancel(contract_id=self.contract_with_alloc.pk)
        owner_contracts = TradingContractToolkit(self._ctx(self.owner_writer))
        canceled_contract = owner_contracts.cancel(contract_id=self.contract_open.pk)
        self.assertEqual(canceled_contract["status"], TradingContract.Status.CANCELED)
