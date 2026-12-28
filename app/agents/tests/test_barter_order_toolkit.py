"""Unit and security tests for ``BarterOrderToolkit``."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import json

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from agents.exceptions import (
    DEFAULT_NOT_FOUND_MESSAGE,
    AgentNotFoundError,
    AgentUnsupportedOperationError,
    AgentValidationError,
)
from agents.runtime import load_execution_context
from agents.toolkits import BarterOrderToolkit
from barter.models import (
    CPR,
    BarterOrder,
    BarterOrderInvoice,
    Currency,
    OwnUnitOrderDelivery,
    TradingContract,
    TradingContractAllocation,
)
from companies.models import Company, CompanyMembership, MembershipRole, Unit, UnitAccess
from companies.services.ownership import transfer_user_portfolio
from companies.services.workspaces import create_personal_workspace
from geomonitoring.models import FarmProperty
from participants.models import Participant
from receipts.models import Receipt

UserModel = get_user_model()


class BarterOrderToolkitTests(TestCase):
    """Verify BarterOrderToolkit scoping, overdue logic, invoices, nested masking, and IDOR."""

    def setUp(self) -> None:
        self.admin = UserModel.objects.create_user(
            username="ord_tk_admin",
            password="secret",
        )
        self.branch_user = UserModel.objects.create_user(
            username="ord_tk_branch",
            password="secret",
        )
        self.owner_a = UserModel.objects.create_user(
            username="ord_tk_owner_a",
            password="secret",
        )
        self.owner_b = UserModel.objects.create_user(
            username="ord_tk_owner_b",
            password="secret",
        )
        self.outsider = UserModel.objects.create_user(
            username="ord_tk_outsider",
            password="secret",
        )

        self.company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Barter Pedidos Ltda",
            cnpj="11222333000181",
            active=True,
        )
        self.other_company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Outra Barter Ltda",
            cnpj="44555666000170",
            active=True,
        )
        self.unit_a = Unit.objects.create(
            company=self.company,
            name="Filial Sorriso",
            code="SOR",
            cnpj="11222333000262",
            is_warehouse=True,
            active=True,
        )
        self.unit_b = Unit.objects.create(
            company=self.company,
            name="Filial Lucas",
            code="LVR",
            cnpj="11222333000343",
            is_warehouse=True,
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
            name="Produtor Alfa",
            wallet_address="0x1111111111111111111111111111111111111111",
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.producer_a.units.add(self.unit_a)

        self.producer_b = Participant.objects.create(
            company=self.company,
            name="Produtor Beta",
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

        self.farm_b = FarmProperty.objects.create(
            company=self.company,
            unit=self.unit_b,
            participant=self.producer_a,
            name="Fazenda Unidade B",
            created_by=self.admin,
            responsible_user=self.admin,
        )

        today = date.today()
        # External trading order on unit_a (owner_a), overdue by 4 days, linked to farm_b & unit_b contract/CPR
        self.order_a = BarterOrder.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_a,
            farm_property=self.farm_b,
            order_number="PED-2026-001",
            crop_year="2025/2026",
            package_description="Defensivos + Fertilizantes",
            currency=Currency.BRL,
            package_value=Decimal("120000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=60_000,
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            due_date=today - timedelta(days=4),
            status=BarterOrder.Status.ACTIVE,
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        BarterOrderInvoice.objects.create(
            barter_order=self.order_a,
            invoice_number="NFE-001",
            issued_at=today - timedelta(days=20),
            invoice_value=Decimal("45000.00"),
            created_by=self.admin,
        )

        # Own-unit order on unit_b (admin), USD, defaulted
        self.order_own_b = BarterOrder.objects.create(
            company=self.company,
            unit=self.unit_b,
            participant=self.producer_b,
            order_number="PED-2026-002",
            crop_year="2025/2026",
            package_description="Sementes Soja",
            currency=Currency.USD,
            package_value=Decimal("25000.00"),
            locked_price_per_bag=Decimal("25.00"),
            locked_kg=60_000,
            delivery_mode=BarterOrder.DeliveryMode.OWN_UNIT,
            delivery_unit=self.unit_b,
            due_date=today - timedelta(days=10),
            status=BarterOrder.Status.DEFAULTED,
            created_by=self.admin,
            responsible_user=self.admin,
        )
        receipt_b = Receipt.objects.create(
            company=self.company,
            unit=self.unit_b,
            participant=self.producer_b,
            crop_year="2025/2026",
            status=Receipt.Status.CONFIRMED,
            created_by=self.admin,
            responsible_user=self.admin,
        )
        OwnUnitOrderDelivery.objects.create(
            barter_order=self.order_own_b,
            receipt=receipt_b,
            allocated_kg=24_000,
            physical_applied=True,
        )

        # Canceled order (excluded from volumes/financials)
        self.order_canceled = BarterOrder.objects.create(
            company=self.company,
            unit=self.unit_b,
            participant=self.producer_b,
            order_number="PED-2025-CAN",
            crop_year="2024/2025",
            currency=Currency.BRL,
            package_value=Decimal("50000.00"),
            locked_price_per_bag=Decimal("100.00"),
            locked_kg=30_000,
            due_date=today + timedelta(days=10),
            status=BarterOrder.Status.CANCELED,
            created_by=self.admin,
            responsible_user=self.admin,
        )

        # Cross-unit links on order_a so we verify nested masking for owner_a / branch_user
        self.contract_visible = TradingContract.objects.create(
            company=self.company,
            unit=self.unit_a,
            contract_holder=TradingContract.ContractHolder.PRODUCER,
            participant=self.producer_a,
            trading_name="Amaggi",
            trading_cnpj="11222333000424",
            contract_number="CCV-ORD-VIS",
            delivery_location="Sorriso/MT",
            crop_year="2025/2026",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            currency=Currency.BRL,
            pricing_type=TradingContract.PricingType.FIXED,
            price_per_bag=Decimal("120.00"),
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.contract_hidden = TradingContract.objects.create(
            company=self.company,
            unit=self.unit_b,
            contract_holder=TradingContract.ContractHolder.REVENDA,
            trading_name="Bunge",
            trading_cnpj="22333444000155",
            contract_number="CCV-ORD-HID",
            delivery_location="Lucas/MT",
            crop_year="2025/2026",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            currency=Currency.BRL,
            pricing_type=TradingContract.PricingType.FIXED,
            price_per_bag=Decimal("120.00"),
            created_by=self.admin,
            responsible_user=self.admin,
        )
        TradingContractAllocation.objects.create(
            trading_contract=self.contract_visible,
            barter_order=self.order_a,
            allocated_kg=12_000,
        )
        TradingContractAllocation.objects.create(
            trading_contract=self.contract_hidden,
            barter_order=self.order_a,
            allocated_kg=12_000,
        )
        # Apply physical/financial progress after contract allocation, matching real workflow.
        BarterOrder.objects.filter(pk=self.order_a.pk).update(
            delivered_physical_kg=30_000,
            settled_financial_kg=15_000,
            status=BarterOrder.Status.PARTIAL_DELIVERY,
        )
        self.order_a.refresh_from_db()

        self.cpr_visible = CPR.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_a,
            cpr_number="CPR-ORD-VIS",
            crop_year="2025/2026",
            initial_kg=30_000,
            due_date=today + timedelta(days=30),
            status=CPR.Status.OPEN,
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.cpr_hidden = CPR.objects.create(
            company=self.company,
            unit=self.unit_b,
            participant=self.producer_a,
            cpr_number="CPR-ORD-HID",
            crop_year="2025/2026",
            initial_kg=30_000,
            due_date=today + timedelta(days=30),
            status=CPR.Status.OPEN,
            created_by=self.admin,
            responsible_user=self.admin,
        )
        self.cpr_visible.orders.add(self.order_a)
        self.cpr_hidden.orders.add(self.order_a)

        self.order_outsider = BarterOrder.objects.create(
            company=self.other_company,
            participant=self.producer_outsider,
            order_number="PED-EXT-999",
            crop_year="2025/2026",
            currency=Currency.BRL,
            package_value=Decimal("80000.00"),
            locked_price_per_bag=Decimal("100.00"),
            locked_kg=48_000,
            due_date=today + timedelta(days=10),
            status=BarterOrder.Status.ACTIVE,
            created_by=self.outsider,
            responsible_user=self.outsider,
        )

    def test_summary_aggregates_volumes_invoices_currencies_and_overdue_alerts(self) -> None:
        admin_tk = BarterOrderToolkit(
            load_execution_context(user_id=self.admin.pk, company_id=self.company.pk)
        )
        res = admin_tk.summary()

        self.assertEqual(res["counts"]["total"], 3)
        self.assertEqual(res["counts"]["non_canceled"], 2)
        self.assertEqual(res["counts"]["by_status"]["canceled"], 1)
        self.assertEqual(res["volumes"]["locked_kg"], 120_000)
        self.assertEqual(res["volumes"]["locked_bags"], 2000.0)
        self.assertEqual(res["volumes"]["delivered_physical_kg"], 30_000)
        self.assertEqual(res["volumes"]["settled_financial_kg"], 15_000)
        self.assertEqual(res["financials"]["total_brl"], 120000.0)
        self.assertEqual(res["financials"]["total_usd"], 25000.0)
        self.assertEqual(res["financials"]["invoiced_brl"], 45000.0)
        self.assertEqual(res["financials"]["invoiced_usd"], 0.0)
        self.assertEqual(res["alerts"]["defaulted_count"], 1)
        self.assertEqual(res["alerts"]["overdue_open_count"], 2)

        # Delivery mode filter narrows cleanly to own_unit
        own_summary = admin_tk.summary(delivery_mode="own_unit")
        self.assertEqual(own_summary["counts"]["total"], 1)
        self.assertEqual(own_summary["financials"]["total_usd"], 25000.0)

        # Invalid choices fail cleanly
        with self.assertRaises(AgentValidationError):
            admin_tk.summary(status="invalid")
        with self.assertRaises(AgentValidationError):
            admin_tk.summary(delivery_mode="warehouse")

    def test_list_filters_overdue_flag_pagination_and_participant_probing_guard(self) -> None:
        admin_tk = BarterOrderToolkit(
            load_execution_context(user_id=self.admin.pk, company_id=self.company.pk)
        )

        # Search + overdue_only returns order_a and order_own_b with days_overdue populated
        overdue_res = admin_tk.list(overdue_only=True)
        self.assertEqual(overdue_res["total_matching"], 2)
        by_id = {item["id"]: item for item in overdue_res["items"]}
        self.assertTrue(by_id[self.order_a.pk]["is_overdue"])
        self.assertEqual(by_id[self.order_a.pk]["days_overdue"], 4)
        self.assertEqual(by_id[self.order_a.pk]["invoiced_total"], 45000.0)
        self.assertEqual(by_id[self.order_a.pk]["physical_pct"], 50)
        self.assertEqual(by_id[self.order_a.pk]["financial_pct"], 25)
        self.assertEqual(by_id[self.order_own_b.pk]["days_overdue"], 10)

        # Search by package_description & currency
        usd_res = admin_tk.list(search="Sementes", currency="usd")
        self.assertEqual([i["id"] for i in usd_res["items"]], [self.order_own_b.pk])

        # Clamped pagination preserves total_matching & truncated
        with override_settings(AGENTS_TOOL_MAX_LIMIT=1):
            capped_tk = BarterOrderToolkit(
                load_execution_context(user_id=self.admin.pk, company_id=self.company.pk)
            )
            page = capped_tk.list(limit=30)
            self.assertEqual(page["total_matching"], 3)
            self.assertEqual(page["returned"], 1)
            self.assertTrue(page["truncated"])

        # branch_user filtering by producer_b (unit_b only) returns 0 without probing
        branch_tk = BarterOrderToolkit(
            load_execution_context(user_id=self.branch_user.pk, company_id=self.company.pk)
        )
        self.assertEqual(
            branch_tk.list(participant_id=self.producer_b.pk)["total_matching"], 0
        )

        # Validation + permissive unsupported verbs
        with self.assertRaises(AgentValidationError):
            admin_tk.list(currency="EUR")
        with self.assertRaises(AgentValidationError):
            admin_tk.list(overdue_only="yes")  # type: ignore[arg-type]
        with self.assertRaises(AgentValidationError):
            admin_tk.list(participant_id=True)
        for verb in ("create", "update", "cancel"):
            with self.assertRaises(AgentUnsupportedOperationError):
                getattr(admin_tk, verb)()

    def test_get_dossier_masks_nested_links_and_enforces_idor_and_transfers(self) -> None:
        # owner_a sees order_a, but farm_b (unit_b/admin), contract_hidden, and cpr_hidden stay hidden!
        owner_a_tk = BarterOrderToolkit(
            load_execution_context(user_id=self.owner_a.pk, company_id=self.company.pk)
        )
        detail = owner_a_tk.get(order_id=self.order_a.pk)
        serialized = json.dumps(detail)
        self.assertNotIn("private_media", serialized)
        self.assertEqual(detail["order_number"], "PED-2026-001")
        self.assertEqual(detail["farm_name"], "")
        self.assertEqual(
            [a["contract_id"] for a in detail["trading_allocations"]],
            [self.contract_visible.pk],
        )
        self.assertEqual([c["id"] for c in detail["cprs"]], [self.cpr_visible.pk])
        self.assertEqual(detail["invoices"][0]["invoice_number"], "NFE-001")
        self.assertEqual(detail["own_unit_deliveries"], [])

        # Admin sees all linked allocations, CPRs, farm_b, and own_unit_deliveries on order_own_b
        admin_tk = BarterOrderToolkit(
            load_execution_context(user_id=self.admin.pk, company_id=self.company.pk)
        )
        admin_detail_a = admin_tk.get(order_id=self.order_a.pk)
        self.assertEqual(admin_detail_a["farm_name"], "Fazenda Unidade B")
        self.assertEqual(len(admin_detail_a["trading_allocations"]), 2)
        self.assertEqual(len(admin_detail_a["cprs"]), 2)
        admin_detail_own = admin_tk.get(order_id=self.order_own_b.pk)
        self.assertEqual(len(admin_detail_own["own_unit_deliveries"]), 1)
        self.assertEqual(
            admin_detail_own["own_unit_deliveries"][0]["allocated_kg"], 24_000
        )

        # Out-of-scope IDOR returns neutral error
        for forbidden_id in (
            self.order_own_b.pk,
            self.order_canceled.pk,
            self.order_outsider.pk,
            999999,
        ):
            with self.assertRaises(AgentNotFoundError) as exc_ctx:
                owner_a_tk.get(order_id=forbidden_id)
            self.assertEqual(str(exc_ctx.exception), DEFAULT_NOT_FOUND_MESSAGE)

        # Portfolio transfer flips visibility immediately
        transfer_user_portfolio(
            company=self.company,
            actor=self.admin,
            source_user=self.owner_a,
            target_user=self.owner_b,
        )
        owner_a_after = BarterOrderToolkit(
            load_execution_context(user_id=self.owner_a.pk, company_id=self.company.pk)
        )
        owner_b_after = BarterOrderToolkit(
            load_execution_context(user_id=self.owner_b.pk, company_id=self.company.pk)
        )
        with self.assertRaises(AgentNotFoundError):
            owner_a_after.get(order_id=self.order_a.pk)
        self.assertEqual(
            owner_b_after.get(order_id=self.order_a.pk)["id"],
            self.order_a.pk,
        )

    def test_personal_workspace_isolates_orders_and_hides_corporate_fields(self) -> None:
        personal_company, _ = create_personal_workspace(user=self.owner_a)
        personal_producer = Participant.objects.create(
            company=personal_company,
            name="Produtor Pessoal",
            created_by=self.owner_a,
            responsible_user=self.owner_a,
        )
        personal_order = BarterOrder.objects.create(
            company=personal_company,
            participant=personal_producer,
            order_number="PED-PERS-01",
            crop_year="2025/2026",
            currency=Currency.BRL,
            package_value=Decimal("60000.00"),
            locked_price_per_bag=Decimal("100.00"),
            locked_kg=36_000,
            due_date=date.today() + timedelta(days=15),
            status=BarterOrder.Status.ACTIVE,
            created_by=self.owner_a,
            responsible_user=self.owner_a,
        )

        personal_tk = BarterOrderToolkit(
            load_execution_context(user_id=self.owner_a.pk, company_id=personal_company.pk)
        )
        res = personal_tk.list()
        self.assertEqual(res["total_matching"], 1)
        item = res["items"][0]
        self.assertEqual(item["id"], personal_order.pk)
        self.assertNotIn("unit_name", item)
        self.assertNotIn("responsible_name", item)

        with self.assertRaises(AgentNotFoundError):
            personal_tk.get(order_id=self.order_a.pk)
