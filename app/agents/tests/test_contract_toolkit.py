"""Unit and security tests for ``TradingContractToolkit``."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import json

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import MultiPolygon, Polygon
from django.test import TestCase, override_settings
from django.utils import timezone

from agents.exceptions import (
    DEFAULT_NOT_FOUND_MESSAGE,
    AgentNotFoundError,
    AgentUnsupportedOperationError,
    AgentValidationError,
)
from agents.runtime import load_execution_context
from agents.toolkits import TradingContractToolkit
from barter.models import (
    BarterOrder,
    Currency,
    TradingContract,
    TradingContractAllocation,
    TradingDelivery,
    TradingSettlement,
)
from companies.models import Company, CompanyMembership, MembershipRole, Unit, UnitAccess
from companies.services.ownership import transfer_user_portfolio
from companies.services.workspaces import create_personal_workspace
from geomonitoring.models import ComplianceCheck, FarmProperty, FieldPlot
from participants.models import Participant

UserModel = get_user_model()


class TradingContractToolkitTests(TestCase):
    """Verify TradingContractToolkit aggregations, filters, nested scoping, and IDOR."""

    def setUp(self) -> None:
        self.admin = UserModel.objects.create_user(
            username="ccv_tk_admin",
            password="secret",
        )
        self.branch_user = UserModel.objects.create_user(
            username="ccv_tk_branch",
            password="secret",
        )
        self.owner_a = UserModel.objects.create_user(
            username="ccv_tk_owner_a",
            password="secret",
        )
        self.owner_b = UserModel.objects.create_user(
            username="ccv_tk_owner_b",
            password="secret",
        )
        self.outsider = UserModel.objects.create_user(
            username="ccv_tk_outsider",
            password="secret",
        )

        self.company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Trading Desk Revenda Ltda",
            cnpj="11222333000181",
            active=True,
        )
        self.other_company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Outra Trading Desk Ltda",
            cnpj="44555666000170",
            active=True,
        )
        self.unit_a = Unit.objects.create(
            company=self.company,
            name="Filial Norte",
            code="NOR",
            cnpj="11222333000262",
            active=True,
        )
        self.unit_b = Unit.objects.create(
            company=self.company,
            name="Filial Sul",
            code="SUL",
            cnpj="11222333000343",
            active=True,
        )

        admin_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.admin,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )
        MembershipRole.objects.create(
            membership=admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            active=True,
        )

        branch_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.branch_user,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            active=True,
        )
        UnitAccess.objects.create(
            membership=branch_membership,
            unit=self.unit_a,
            can_view=True,
            active=True,
        )

        CompanyMembership.objects.create(
            company=self.company,
            user=self.owner_a,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            active=True,
        )
        CompanyMembership.objects.create(
            company=self.company,
            user=self.owner_b,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            active=True,
        )
        CompanyMembership.objects.create(
            company=self.other_company,
            user=self.outsider,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )

        self.producer_a = Participant.objects.create(
            company=self.company,
            name="Produtor Norte",
            wallet_address="0x1111111111111111111111111111111111111111",
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.producer_a.units.add(self.unit_a)

        self.producer_b = Participant.objects.create(
            company=self.company,
            name="Produtor Sul",
            wallet_address="0x2222222222222222222222222222222222222222",
            created_by=self.admin,
            responsible_user=self.admin,
        )
        self.producer_b.units.add(self.unit_b)

        self.producer_outsider = Participant.objects.create(
            company=self.other_company,
            name="Produtor Externo",
            wallet_address="0x3333333333333333333333333333333333333333",
            created_by=self.outsider,
            responsible_user=self.outsider,
        )

        self.farm_a = FarmProperty.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_a,
            name="Fazenda Norte",
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.farm_b = FarmProperty.objects.create(
            company=self.company,
            unit=self.unit_b,
            participant=self.producer_b,
            name="Fazenda Sul",
            created_by=self.admin,
            responsible_user=self.admin,
        )
        ring = Polygon(
            (
                (-55.50, -12.50),
                (-55.49, -12.50),
                (-55.49, -12.49),
                (-55.50, -12.49),
                (-55.50, -12.50),
            )
        )
        plot_a = FieldPlot.objects.create(
            farm_property=self.farm_a,
            name="Talhão 01",
            geom=MultiPolygon(ring),
            area_ha=Decimal("120.5000"),
            created_by=self.admin,
        )
        ComplianceCheck.objects.create(
            field_plot=plot_a,
            checked_geom=plot_a.geom,
            status=ComplianceCheck.Status.WARNING,
            ibama_overlap_ha=Decimal("3.2500"),
            details_json={
                "hits": [{"layer": "car", "external_id": "MT-5107925-ABC", "overlap_ha": "120.5"}]
            },
            checked_by=self.admin,
        )

        self.order_a = BarterOrder.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_a,
            farm_property=self.farm_a,
            order_number="PED-CCV-A",
            crop_year="2025/2026",
            package_value=Decimal("60000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=30_000,
            due_date=date.today() + timedelta(days=15),
            status=BarterOrder.Status.ACTIVE,
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.order_b = BarterOrder.objects.create(
            company=self.company,
            unit=self.unit_b,
            participant=self.producer_b,
            farm_property=self.farm_b,
            order_number="PED-CCV-B",
            crop_year="2025/2026",
            package_value=Decimal("60000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=30_000,
            due_date=date.today() + timedelta(days=20),
            status=BarterOrder.Status.ACTIVE,
            created_by=self.admin,
            responsible_user=self.admin,
        )

        today = date.today()
        # Producer USD contract on unit_a (owner_a), partial physical & financial, expired delivery window
        self.contract_a = TradingContract.objects.create(
            company=self.company,
            unit=self.unit_a,
            contract_holder=TradingContract.ContractHolder.PRODUCER,
            participant=self.producer_a,
            trading_name="Amaggi Export",
            trading_cnpj="11222333000424",
            contract_number="CCV-USD-001",
            delivery_location="Sorriso/MT",
            freight_mode=TradingContract.FreightMode.CIF,
            delivery_start_date=today - timedelta(days=30),
            delivery_end_date=today - timedelta(days=2),
            crop_year="2025/2026",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=48_000,
            delivered_physical_kg=24_000,
            settled_financial_kg=12_000,
            currency=Currency.USD,
            pricing_type=TradingContract.PricingType.FIXED,
            price_per_bag=Decimal("25.00"),
            ptax_rule="PTAX venda D-1",
            status=TradingContract.Status.PARTIAL_DELIVERY,
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.contract_a.origin_farms.add(self.farm_a)
        TradingContractAllocation.objects.create(
            trading_contract=self.contract_a,
            barter_order=self.order_a,
            allocated_kg=30_000,
        )
        TradingDelivery.objects.create(
            trading_contract=self.contract_a,
            farm_property=self.farm_a,
            romaneio_number="ROM-001",
            nfe_number="IGNORED-ON-PRODUCER",
            delivered_at=timezone.now() - timedelta(days=5),
            net_weight_kg=24_000,
            created_by=self.admin,
        )
        TradingSettlement.objects.create(
            trading_contract=self.contract_a,
            settled_at=today - timedelta(days=3),
            settled_kg=12_000,
            net_received_brl=Decimal("27500.00"),
            ptax_rate=Decimal("5.5000"),
            created_by=self.admin,
        )

        # Revenda BRL formula contract on unit_a (admin) referencing farm_a AND farm_b + order_b
        self.contract_revenda = TradingContract.objects.create(
            company=self.company,
            unit=self.unit_a,
            contract_holder=TradingContract.ContractHolder.REVENDA,
            trading_name="Bunge Alimentos",
            trading_cnpj="22333444000155",
            contract_number="CCV-REV-002",
            delivery_location="Rondonópolis/MT",
            crop_year="2025/2026",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            currency=Currency.BRL,
            pricing_type=TradingContract.PricingType.FORMULA,
            fixing_deadline=today - timedelta(days=1),
            pricing_formula_notes="CBOT + Prêmio Paranaguá - Frete",
            status=TradingContract.Status.ACTIVE,
            created_by=self.admin,
            responsible_user=self.admin,
        )
        self.contract_revenda.origin_farms.add(self.farm_a, self.farm_b)
        TradingContractAllocation.objects.create(
            trading_contract=self.contract_revenda,
            barter_order=self.order_b,
            allocated_kg=30_000,
        )
        TradingDelivery.objects.create(
            trading_contract=self.contract_revenda,
            farm_property=self.farm_b,
            romaneio_number="ROM-REV-01",
            nfe_number="NFE-9988",
            delivered_at=timezone.now() - timedelta(days=1),
            net_weight_kg=18_000,
            created_by=self.admin,
        )

        # Canceled contract on unit_b (excluded from volume/financial totals)
        self.contract_canceled = TradingContract.objects.create(
            company=self.company,
            unit=self.unit_b,
            contract_holder=TradingContract.ContractHolder.PRODUCER,
            participant=self.producer_b,
            trading_name="Cargill Agrícola",
            trading_cnpj="33444555000166",
            contract_number="CCV-CAN-003",
            delivery_location="Sinop/MT",
            crop_year="2024/2025",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            currency=Currency.BRL,
            pricing_type=TradingContract.PricingType.FIXED,
            price_per_bag=Decimal("130.00"),
            status=TradingContract.Status.CANCELED,
            created_by=self.admin,
            responsible_user=self.admin,
        )

        # External company contract (must stay completely hidden)
        self.contract_outsider = TradingContract.objects.create(
            company=self.other_company,
            contract_holder=TradingContract.ContractHolder.REVENDA,
            trading_name="External Trading",
            trading_cnpj="55666777000188",
            contract_number="CCV-EXT-999",
            delivery_location="Paranaguá/PR",
            crop_year="2025/2026",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            currency=Currency.BRL,
            pricing_type=TradingContract.PricingType.FIXED,
            price_per_bag=Decimal("140.00"),
            status=TradingContract.Status.ACTIVE,
            created_by=self.outsider,
            responsible_user=self.outsider,
        )

    def test_summary_aggregates_volumes_currencies_and_alerts_within_scope(self) -> None:
        admin_tk = TradingContractToolkit(
            load_execution_context(user_id=self.admin.pk, company_id=self.company.pk)
        )
        res = admin_tk.summary()

        self.assertEqual(res["counts"]["total"], 3)
        self.assertEqual(res["counts"]["non_canceled"], 2)
        self.assertEqual(res["counts"]["by_status"]["canceled"], 1)

        # Non-canceled contracts: 48,000 + 60,000 = 108,000 kg (1,800 bags)
        self.assertEqual(res["volumes"]["assigned_kg"], 108_000)
        self.assertEqual(res["volumes"]["assigned_bags"], 1800.0)
        self.assertEqual(res["volumes"]["delivered_physical_kg"], 24_000)
        self.assertEqual(res["volumes"]["settled_financial_kg"], 12_000)
        # USD fixed value: 48,000 / 60 * 25.00 = 20,000.00; formula BRL omitted
        self.assertEqual(res["financials"]["assigned_fixed_usd"], 20000.0)
        self.assertEqual(res["financials"]["assigned_fixed_brl"], 0.0)
        self.assertEqual(res["financials"]["settled_received_brl"], 27500.0)
        self.assertEqual(res["alerts"]["formula_fixing_due_count"], 1)
        self.assertEqual(res["alerts"]["delivery_window_expired_count"], 1)

        # Crop year filter narrows cleanly to 2024/2025 canceled contract
        past = admin_tk.summary(crop_year="2024/2025")
        self.assertEqual(past["counts"]["total"], 1)
        self.assertEqual(past["counts"]["non_canceled"], 0)

        # Branch user only sees unit_a contracts (excludes canceled unit_b contract)
        branch_tk = TradingContractToolkit(
            load_execution_context(user_id=self.branch_user.pk, company_id=self.company.pk)
        )
        branch_summary = branch_tk.summary()
        self.assertEqual(branch_summary["counts"]["total"], 2)

        # Invalid status fails cleanly
        with self.assertRaises(AgentValidationError):
            admin_tk.summary(status="unknown")

    def test_list_filters_search_pagination_and_prevents_participant_probing(self) -> None:
        admin_tk = TradingContractToolkit(
            load_execution_context(user_id=self.admin.pk, company_id=self.company.pk)
        )

        # Search by CNPJ with formatting punctuation
        cnpj_res = admin_tk.list(search="22.333.444/0001-55")
        self.assertEqual(
            [item["id"] for item in cnpj_res["items"]],
            [self.contract_revenda.pk],
        )

        # Filter by currency + holder
        usd_res = admin_tk.list(currency="usd", contract_holder="producer")
        self.assertEqual(
            [item["id"] for item in usd_res["items"]],
            [self.contract_a.pk],
        )
        self.assertEqual(usd_res["items"][0]["physical_pct"], 50)
        self.assertEqual(usd_res["items"][0]["financial_pct"], 25)

        # Clamped pagination keeps accurate total_matching
        with override_settings(AGENTS_TOOL_MAX_LIMIT=1):
            capped_tk = TradingContractToolkit(
                load_execution_context(user_id=self.admin.pk, company_id=self.company.pk)
            )
            page = capped_tk.list(limit=25)
            self.assertEqual(page["total_matching"], 3)
            self.assertEqual(page["returned"], 1)
            self.assertTrue(page["truncated"])

        # branch_user filtering by producer_b (unit_b only) must return 0 without probing
        branch_tk = TradingContractToolkit(
            load_execution_context(user_id=self.branch_user.pk, company_id=self.company.pk)
        )
        self.assertEqual(
            branch_tk.list(participant_id=self.producer_b.pk)["total_matching"], 0
        )

        # Validation errors + permissive unsupported verbs
        with self.assertRaises(AgentValidationError):
            admin_tk.list(currency="EUR")
        with self.assertRaises(AgentValidationError):
            admin_tk.list(contract_holder="trading")
        with self.assertRaises(AgentValidationError):
            admin_tk.list(participant_id=True)
        for verb in ("create", "update", "cancel"):
            with self.assertRaises(AgentUnsupportedOperationError):
                getattr(admin_tk, verb)()

    def test_get_dossier_masks_nested_farms_orders_and_enforces_idor_and_transfers(self) -> None:
        # branch_user opens contract_revenda (unit_a), which links farm_a (unit_a),
        # farm_b (unit_b), and order_b (unit_b): farm_b & order_b MUST be masked!
        branch_tk = TradingContractToolkit(
            load_execution_context(user_id=self.branch_user.pk, company_id=self.company.pk)
        )
        rev_detail = branch_tk.get(contract_id=self.contract_revenda.pk)
        self.assertEqual(rev_detail["contract_number"], "CCV-REV-002")
        self.assertEqual(rev_detail["allocations"], [])
        self.assertEqual(
            [f["farm_id"] for f in rev_detail["origin_farms_summary"]],
            [self.farm_a.pk],
        )
        self.assertEqual(rev_detail["recent_deliveries"][0]["nfe_number"], "NFE-9988")
        self.assertEqual(rev_detail["recent_deliveries"][0]["farm_name"], "")

        # owner_a sees contract_a with producer compliance hits, USD ptax_rate, and no nfe_number
        owner_a_tk = TradingContractToolkit(
            load_execution_context(user_id=self.owner_a.pk, company_id=self.company.pk)
        )
        detail_a = owner_a_tk.get(contract_id=self.contract_a.pk)
        serialized = json.dumps(detail_a)
        self.assertNotIn("private_media", serialized)
        self.assertEqual(detail_a["producer_surplus_kg"], 0)
        self.assertEqual(detail_a["recent_deliveries"][0]["nfe_number"], "")
        self.assertEqual(detail_a["recent_settlements"][0]["ptax_rate"], 5.5)
        self.assertEqual(len(detail_a["allocations"]), 1)
        self.assertEqual(detail_a["origin_farms_summary"][0]["worst_status"], "warning")
        self.assertEqual(
            detail_a["origin_farms_summary"][0]["car_codes"],
            ["MT-5107925-ABC"],
        )

        # Out-of-scope IDOR returns neutral error
        for forbidden_id in (
            self.contract_revenda.pk,
            self.contract_canceled.pk,
            self.contract_outsider.pk,
            999999,
        ):
            with self.assertRaises(AgentNotFoundError) as exc_ctx:
                owner_a_tk.get(contract_id=forbidden_id)
            self.assertEqual(str(exc_ctx.exception), DEFAULT_NOT_FOUND_MESSAGE)

        # Portfolio transfer flips visibility immediately
        transfer_user_portfolio(
            company=self.company,
            actor=self.admin,
            source_user=self.owner_a,
            target_user=self.owner_b,
        )
        owner_a_after = TradingContractToolkit(
            load_execution_context(user_id=self.owner_a.pk, company_id=self.company.pk)
        )
        owner_b_after = TradingContractToolkit(
            load_execution_context(user_id=self.owner_b.pk, company_id=self.company.pk)
        )
        with self.assertRaises(AgentNotFoundError):
            owner_a_after.get(contract_id=self.contract_a.pk)
        self.assertEqual(
            owner_b_after.get(contract_id=self.contract_a.pk)["id"],
            self.contract_a.pk,
        )

    def test_personal_workspace_isolates_contracts_and_hides_corporate_fields(self) -> None:
        personal_company, _ = create_personal_workspace(user=self.owner_a)
        personal_contract = TradingContract.objects.create(
            company=personal_company,
            contract_holder=TradingContract.ContractHolder.REVENDA,
            trading_name="Trading Pessoal",
            trading_cnpj="66777888000199",
            contract_number="CCV-PERS-01",
            delivery_location="Sorriso/MT",
            crop_year="2025/2026",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            currency=Currency.BRL,
            pricing_type=TradingContract.PricingType.FIXED,
            price_per_bag=Decimal("125.00"),
            created_by=self.owner_a,
            responsible_user=self.owner_a,
        )

        personal_tk = TradingContractToolkit(
            load_execution_context(user_id=self.owner_a.pk, company_id=personal_company.pk)
        )
        res = personal_tk.list()
        self.assertEqual(res["total_matching"], 1)
        item = res["items"][0]
        self.assertEqual(item["id"], personal_contract.pk)
        self.assertNotIn("unit_name", item)
        self.assertNotIn("responsible_name", item)

        with self.assertRaises(AgentNotFoundError):
            personal_tk.get(contract_id=self.contract_a.pk)
