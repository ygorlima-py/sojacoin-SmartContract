"""End-to-end tests for thin LangGraph read-only ``@tool`` wrappers in ``agents.tools.read_tools``."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import json

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Polygon
from django.test import TestCase, override_settings
from django.utils import timezone
from langchain_core.runnables import RunnableConfig
from pydantic import ValidationError

from agents.exceptions import DEFAULT_NOT_FOUND_MESSAGE
from agents.runtime import load_execution_context
from agents.tools import (
    COMPANY_ID_CONFIG_KEY,
    EXECUTION_CONTEXT_CONFIG_KEY,
    READ_TOOLS,
    USER_ID_CONFIG_KEY,
    BarterOrderDetailInput,
    BarterOrderListInput,
    BarterOrderSummaryInput,
    ContractDetailInput,
    ContractListInput,
    ContractSummaryInput,
    CPRDetailInput,
    CPRListInput,
    CPRSummaryInput,
    DashboardSummaryInput,
    GeomonitoringFarmAnalysisInput,
    GeomonitoringFarmListInput,
    GeomonitoringPlotComplianceInput,
    GeomonitoringPlotListInput,
    GeomonitoringPlotSeasonsInput,
    GeomonitoringPlotTemporalInput,
    GeomonitoringSummaryInput,
    ProducerDetailInput,
    ProducerListInput,
    compare_plot_seasons,
    get_barter_order,
    get_barter_orders_summary,
    get_contract,
    get_contracts_summary,
    get_cpr,
    get_cprs_summary,
    get_dashboard_summary,
    get_farm_analysis,
    get_geomonitoring_summary,
    get_plot_compliance,
    get_plot_temporal_analysis,
    get_producer,
    list_barter_orders,
    list_contracts,
    list_cprs,
    list_farms,
    list_plots,
    list_producers,
)
from barter.models import (
    CPR,
    BarterOrder,
    Currency,
    TradingCompany,
    TradingContract,
    TradingWarehouse,
)
from companies.models import Company, CompanyMembership, MembershipRole, Unit
from companies.services.workspaces import create_personal_workspace
from geomonitoring.models import FarmProperty, FieldPlot
from geomonitoring.utils.geometry import normalize_to_multipolygon
from participants.models import Participant

UserModel = get_user_model()

FORBIDDEN_EXPOSED_KEYS = frozenset(
    {
        "config",
        "execution_context",
        "user_id",
        "company_id",
        "membership_id",
        "is_admin",
    }
)


def _square_multipolygon(lon_offset: float = 0.0):
    base_lon = -55.70 + lon_offset
    return normalize_to_multipolygon(
        Polygon(
            (
                (base_lon, -12.50),
                (base_lon + 0.005, -12.50),
                (base_lon + 0.005, -12.495),
                (base_lon, -12.495),
                (base_lon, -12.50),
            )
        )
    )


class ReadToolsIntegrationTests(TestCase):
    """Verify LangGraph @tool wrappers, RunnableConfig injection, IDOR, and limits."""

    def setUp(self) -> None:
        self.admin = UserModel.objects.create_user(username="rt_admin", password="secret")
        self.owner_a = UserModel.objects.create_user(username="rt_owner_a", password="secret")
        self.owner_b = UserModel.objects.create_user(username="rt_owner_b", password="secret")
        self.outsider = UserModel.objects.create_user(username="rt_outsider", password="secret")
        self.personal_user = UserModel.objects.create_user(
            username="rt_personal",
            password="secret",
        )

        self.company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="ReadTools Agro S.A.",
            cnpj="11222333000181",
            active=True,
        )
        self.other_company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Concorrente ReadTools S.A.",
            cnpj="44555666000170",
            active=True,
        )
        self.personal_company, _ = create_personal_workspace(user=self.personal_user)

        self.unit_a = Unit.objects.create(
            company=self.company,
            name="Filial Matriz",
            code="RT-A",
            cnpj="11222333000262",
            is_warehouse=True,
            active=True,
        )

        m_admin = CompanyMembership.objects.create(
            company=self.company,
            user=self.admin,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )
        MembershipRole.objects.create(
            membership=m_admin,
            role=MembershipRole.Role.ADMINISTRATOR,
            active=True,
        )
        self.m_owner_a = CompanyMembership.objects.create(
            company=self.company,
            user=self.owner_a,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            active=True,
        )
        self.m_owner_b = CompanyMembership.objects.create(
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
            name="Produtor Read Alfa",
            person_type=Participant.PersonType.INDIVIDUAL,
            document="52998224725",
            state_uf="MT",
            created_by=self.admin,
            responsible_user=self.owner_a,
            active=True,
        )
        self.producer_a.units.add(self.unit_a)

        self.producer_b = Participant.objects.create(
            company=self.company,
            name="Produtor Read Beta",
            person_type=Participant.PersonType.INDIVIDUAL,
            document="11144477735",
            state_uf="MT",
            created_by=self.admin,
            responsible_user=self.owner_b,
            active=True,
        )
        self.producer_b.units.add(self.unit_a)

        self.trading = TradingCompany.objects.create(
            company=self.company,
            name="Trading Alfa",
            cnpj="60498706000157",
            created_by=self.admin,
        )
        self.warehouse = TradingWarehouse.objects.create(
            company=self.company,
            trading_company=self.trading,
            name="Terminal RT",
            branch_cnpj="60498706000157",
            state_registration="123456789",
            city="Sorriso",
            state="MT",
            address="BR-163",
            created_by=self.admin,
        )

        today = timezone.localdate()
        self.contract_a = TradingContract.objects.create(
            company=self.company,
            unit=self.unit_a,
            contract_holder=TradingContract.ContractHolder.PRODUCER,
            participant=self.producer_a,
            trading_company=self.trading,
            trading_name=self.trading.name,
            trading_cnpj=self.trading.cnpj,
            warehouse=self.warehouse,
            contract_number="CCV-RT-001",
            crop_year="2025/2026",
            delivery_location=self.warehouse.display_location,
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            currency=Currency.BRL,
            pricing_type=TradingContract.PricingType.FIXED,
            price_per_bag=Decimal("125.00"),
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.contract_b = TradingContract.objects.create(
            company=self.company,
            unit=self.unit_a,
            contract_holder=TradingContract.ContractHolder.REVENDA,
            trading_company=self.trading,
            trading_name=self.trading.name,
            trading_cnpj=self.trading.cnpj,
            warehouse=self.warehouse,
            contract_number="CCV-RT-002",
            crop_year="2025/2026",
            delivery_location=self.warehouse.display_location,
            total_contract_kg=30_000,
            assigned_to_revenda_kg=30_000,
            currency=Currency.BRL,
            pricing_type=TradingContract.PricingType.FIXED,
            price_per_bag=Decimal("120.00"),
            created_by=self.admin,
            responsible_user=self.owner_b,
        )

        self.order_a = BarterOrder.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_a,
            order_number="PED-RT-001",
            crop_year="2025/2026",
            currency=Currency.BRL,
            package_value=Decimal("100000.00"),
            locked_price_per_bag=Decimal("100.00"),
            locked_kg=60_000,
            due_date=today + timedelta(days=30),
            status=BarterOrder.Status.ACTIVE,
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.order_b = BarterOrder.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_b,
            order_number="PED-RT-002",
            crop_year="2025/2026",
            currency=Currency.BRL,
            package_value=Decimal("50000.00"),
            locked_price_per_bag=Decimal("100.00"),
            locked_kg=30_000,
            due_date=today + timedelta(days=30),
            status=BarterOrder.Status.ACTIVE,
            created_by=self.admin,
            responsible_user=self.owner_b,
        )

        self.cpr_a = CPR.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_a,
            cpr_number="CPR-RT-001",
            modality=CPR.Modality.PHYSICAL,
            crop_year="2025/2026",
            delivery_warehouse=self.warehouse,
            initial_kg=30_000,
            currency=Currency.BRL,
            issue_date=today - timedelta(days=10),
            due_date=today + timedelta(days=45),
            status=CPR.Status.OPEN,
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.cpr_b = CPR.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_b,
            cpr_number="CPR-RT-002",
            modality=CPR.Modality.FINANCIAL,
            crop_year="2025/2026",
            delivery_warehouse=self.warehouse,
            initial_kg=15_000,
            currency=Currency.BRL,
            reference_value=Decimal("50000.00"),
            issue_date=today - timedelta(days=10),
            due_date=today + timedelta(days=45),
            status=CPR.Status.OPEN,
            created_by=self.admin,
            responsible_user=self.owner_b,
        )

        self.farm_a = FarmProperty.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_a,
            name="Fazenda Read Alfa",
            state_uf="MT",
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.farm_b = FarmProperty.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_b,
            name="Fazenda Read Beta",
            state_uf="MT",
            created_by=self.admin,
            responsible_user=self.owner_b,
        )
        self.plot_a = FieldPlot.objects.create(
            farm_property=self.farm_a,
            name="Talhão RT-A",
            geom=_square_multipolygon(0.0),
            area_ha=Decimal("100.00"),
            created_by=self.admin,
        )
        self.plot_b = FieldPlot.objects.create(
            farm_property=self.farm_b,
            name="Talhão RT-B",
            geom=_square_multipolygon(0.02),
            area_ha=Decimal("80.00"),
            created_by=self.admin,
        )

    def _id_config(self, user, company) -> RunnableConfig:
        return RunnableConfig(
            configurable={
                USER_ID_CONFIG_KEY: user.pk,
                COMPANY_ID_CONFIG_KEY: company.pk,
            }
        )

    def test_read_tools_catalog_metadata_and_hidden_runtime_fields(self) -> None:
        self.assertEqual(len(READ_TOOLS), 19)
        names = [tool_obj.name for tool_obj in READ_TOOLS]
        self.assertEqual(len(set(names)), 19)

        expected_schemas = {
            "get_dashboard_summary": DashboardSummaryInput,
            "list_producers": ProducerListInput,
            "get_producer": ProducerDetailInput,
            "get_contracts_summary": ContractSummaryInput,
            "list_contracts": ContractListInput,
            "get_contract": ContractDetailInput,
            "get_barter_orders_summary": BarterOrderSummaryInput,
            "list_barter_orders": BarterOrderListInput,
            "get_barter_order": BarterOrderDetailInput,
            "get_cprs_summary": CPRSummaryInput,
            "list_cprs": CPRListInput,
            "get_cpr": CPRDetailInput,
            "get_geomonitoring_summary": GeomonitoringSummaryInput,
            "list_farms": GeomonitoringFarmListInput,
            "list_plots": GeomonitoringPlotListInput,
            "get_farm_analysis": GeomonitoringFarmAnalysisInput,
            "get_plot_temporal_analysis": GeomonitoringPlotTemporalInput,
            "compare_plot_seasons": GeomonitoringPlotSeasonsInput,
            "get_plot_compliance": GeomonitoringPlotComplianceInput,
        }
        self.assertEqual(set(names), set(expected_schemas.keys()))

        for tool_obj in READ_TOOLS:
            schema_cls = expected_schemas[tool_obj.name]
            with self.subTest(tool=tool_obj.name):
                self.assertIs(tool_obj.args_schema, schema_cls)
                self.assertTrue(bool((tool_obj.description or "").strip()))
                json_schema = tool_obj.get_input_schema().model_json_schema()
                props = set(json_schema.get("properties", {}).keys())
                self.assertEqual(props & FORBIDDEN_EXPOSED_KEYS, set())
                self.assertIs(json_schema.get("additionalProperties"), False)

    def test_all_19_read_tools_execute_end_to_end_via_runnable_config(self) -> None:
        admin_cfg = self._id_config(self.admin, self.company)
        ctx = load_execution_context(user_id=self.admin.pk, company_id=self.company.pk)
        ctx_cfg = RunnableConfig(configurable={EXECUTION_CONTEXT_CONFIG_KEY: ctx})

        invocations = [
            (get_dashboard_summary, {}, ctx_cfg),
            (list_producers, {"state_uf": "mt"}, admin_cfg),
            (get_producer, {"participant_id": self.producer_a.pk}, admin_cfg),
            (get_contracts_summary, {"crop_year": "2025/2026"}, admin_cfg),
            (list_contracts, {"currency": "brl"}, admin_cfg),
            (get_contract, {"contract_id": self.contract_a.pk}, admin_cfg),
            (get_barter_orders_summary, {"crop_year": "2025/2026"}, admin_cfg),
            (list_barter_orders, {"status": "active"}, admin_cfg),
            (get_barter_order, {"order_id": self.order_a.pk}, admin_cfg),
            (get_cprs_summary, {"crop_year": "2025/2026"}, admin_cfg),
            (list_cprs, {"modality": "physical"}, admin_cfg),
            (get_cpr, {"cpr_id": self.cpr_a.pk}, admin_cfg),
            (get_geomonitoring_summary, {}, ctx_cfg),
            (list_farms, {"state_uf": "mt"}, admin_cfg),
            (list_plots, {"farm_id": self.farm_a.pk}, admin_cfg),
            (get_farm_analysis, {"farm_id": self.farm_a.pk}, admin_cfg),
            (get_plot_temporal_analysis, {"plot_id": self.plot_a.pk, "lookback_days": 90}, admin_cfg),
            (compare_plot_seasons, {"plot_id": self.plot_a.pk, "seasons_back": 3}, admin_cfg),
            (get_plot_compliance, {"plot_id": self.plot_a.pk}, admin_cfg),
        ]

        self.assertEqual(len(invocations), 19)
        for tool_obj, payload, cfg in invocations:
            with self.subTest(tool=tool_obj.name):
                result = tool_obj.invoke(payload, config=cfg)
                self.assertTrue(result["ok"], msg=result)
                self.assertIn("data", result)
                # Tool outputs passed to LLMs must be cleanly JSON-serializable.
                json.dumps(result)

    def test_extra_forbid_and_missing_or_inactive_context_fail_safely(self) -> None:
        admin_cfg = self._id_config(self.admin, self.company)
        with self.assertRaises(ValidationError):
            get_producer.invoke(
                {"participant_id": self.producer_a.pk, "company_id": self.other_company.pk},
                config=admin_cfg,
            )
        with self.assertRaises(ValidationError):
            list_contracts.invoke({"user_id": self.outsider.pk}, config=admin_cfg)

        # Zero-arg tools ignore any extra dict keys in LangChain's _to_args_and_kwargs
        # and still reject extra keys directly on their Pydantic schema.
        with self.assertRaises(ValidationError):
            DashboardSummaryInput.model_validate({"user_id": self.outsider.pk})
        spoofed_dash = get_dashboard_summary.invoke(
            {"user_id": self.outsider.pk},
            config=admin_cfg,
        )
        self.assertTrue(spoofed_dash["ok"])
        self.assertTrue(spoofed_dash["data"]["workspace"]["is_admin"])

        missing_cfg_res = get_dashboard_summary.invoke({})
        self.assertEqual(
            missing_cfg_res,
            {
                "ok": False,
                "error_code": "context_error",
                "error": "Identificadores de contexto ausentes ou inválidos.",
            },
        )

        # Deactivated membership immediately blocks tool execution cleanly.
        self.m_owner_a.active = False
        self.m_owner_a.save(update_fields=["active"])
        inactive_res = list_producers.invoke({}, config=self._id_config(self.owner_a, self.company))
        self.assertFalse(inactive_res["ok"])
        self.assertEqual(inactive_res["error_code"], "context_error")

    def test_idor_and_personal_workspace_isolation_through_tools(self) -> None:
        owner_b_cfg = self._id_config(self.owner_b, self.company)
        outsider_cfg = self._id_config(self.outsider, self.other_company)
        personal_cfg = self._id_config(self.personal_user, self.personal_company)

        # owner_b (OWN_RECORDS) cannot inspect owner_a's records -> neutral not_found.
        idor_calls = [
            (get_producer, {"participant_id": self.producer_a.pk}),
            (get_contract, {"contract_id": self.contract_a.pk}),
            (get_barter_order, {"order_id": self.order_a.pk}),
            (get_cpr, {"cpr_id": self.cpr_a.pk}),
            (get_farm_analysis, {"farm_id": self.farm_a.pk}),
            (get_plot_temporal_analysis, {"plot_id": self.plot_a.pk}),
            (compare_plot_seasons, {"plot_id": self.plot_a.pk}),
            (get_plot_compliance, {"plot_id": self.plot_a.pk}),
        ]
        for cfg in (owner_b_cfg, outsider_cfg, personal_cfg):
            for tool_obj, payload in idor_calls:
                with self.subTest(tool=tool_obj.name, cfg=cfg["configurable"]):
                    res = tool_obj.invoke(payload, config=cfg)
                    self.assertEqual(
                        res,
                        {
                            "ok": False,
                            "error_code": "not_found",
                            "error": DEFAULT_NOT_FOUND_MESSAGE,
                        },
                    )

        # List tools isolate corporate records away from Personal Accounts.
        personal_farms = list_farms.invoke({}, config=personal_cfg)
        self.assertTrue(personal_farms["ok"])
        self.assertEqual(personal_farms["data"]["items"], [])

    @override_settings(AGENTS_TOOL_MAX_LIMIT=1)
    def test_list_tools_clamp_limit_to_runtime_max_bound(self) -> None:
        admin_cfg = self._id_config(self.admin, self.company)
        for tool_obj in (
            list_producers,
            list_contracts,
            list_barter_orders,
            list_cprs,
            list_farms,
            list_plots,
        ):
            with self.subTest(tool=tool_obj.name):
                res = tool_obj.invoke({"limit": 50}, config=admin_cfg)
                self.assertTrue(res["ok"], msg=res)
                self.assertEqual(res["data"]["returned"], 1)
                self.assertTrue(res["data"]["truncated"])
                self.assertEqual(res["data"]["total_matching"], 2)
