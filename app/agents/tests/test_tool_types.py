"""Unit and security tests for Pydantic tool input schemas in ``agents.tools.types``."""

from __future__ import annotations

import inspect

from django.test import SimpleTestCase
from pydantic import ValidationError

from agents.toolkits import (
    BarterOrderToolkit,
    CPRToolkit,
    DashboardToolkit,
    GeomonitoringToolkit,
    ProducerToolkit,
    TradingContractToolkit,
)
from agents.tools import (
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
    StrictToolInput,
)

FORBIDDEN_SCHEMA_FIELDS = frozenset(
    {
        "user_id",
        "company_id",
        "membership_id",
        "is_admin",
        "can_manage_producers",
        "can_manage_orders",
        "can_manage_cprs",
        "can_manage_contracts",
        "can_receive_grains",
        "execution_context",
    }
)

SCHEMA_TO_TOOLKIT_METHOD = (
    (DashboardSummaryInput, DashboardToolkit.summary, {}),
    (ProducerListInput, ProducerToolkit.list, {}),
    (ProducerDetailInput, ProducerToolkit.get, {"participant_id": 1}),
    (ContractSummaryInput, TradingContractToolkit.summary, {}),
    (ContractListInput, TradingContractToolkit.list, {}),
    (ContractDetailInput, TradingContractToolkit.get, {"contract_id": 1}),
    (BarterOrderSummaryInput, BarterOrderToolkit.summary, {}),
    (BarterOrderListInput, BarterOrderToolkit.list, {}),
    (BarterOrderDetailInput, BarterOrderToolkit.get, {"order_id": 1}),
    (CPRSummaryInput, CPRToolkit.summary, {}),
    (CPRListInput, CPRToolkit.list, {}),
    (CPRDetailInput, CPRToolkit.get, {"cpr_id": 1}),
    (GeomonitoringSummaryInput, GeomonitoringToolkit.summary, {}),
    (GeomonitoringFarmListInput, GeomonitoringToolkit.list_farms, {}),
    (GeomonitoringPlotListInput, GeomonitoringToolkit.list_plots, {}),
    (GeomonitoringFarmAnalysisInput, GeomonitoringToolkit.get_farm_analysis, {"farm_id": 1}),
    (GeomonitoringPlotTemporalInput, GeomonitoringToolkit.get_plot_temporal_analysis, {"plot_id": 1}),
    (GeomonitoringPlotSeasonsInput, GeomonitoringToolkit.compare_plot_seasons, {"plot_id": 1}),
    (GeomonitoringPlotComplianceInput, GeomonitoringToolkit.get_plot_compliance, {"plot_id": 1}),
)


class ToolInputSchemasTests(SimpleTestCase):
    """Validate security guardrails, field parity, normalization, and bounds across all 19 schemas."""

    def test_all_schemas_inherit_strict_base_and_hide_tenant_identity_fields(self) -> None:
        self.assertEqual(len(SCHEMA_TO_TOOLKIT_METHOD), 19)

        for schema_cls, _, _ in SCHEMA_TO_TOOLKIT_METHOD:
            with self.subTest(schema=schema_cls.__name__):
                self.assertTrue(issubclass(schema_cls, StrictToolInput))
                json_schema = schema_cls.model_json_schema()
                props = set(json_schema.get("properties", {}).keys())
                self.assertEqual(props & FORBIDDEN_SCHEMA_FIELDS, set())
                self.assertIs(json_schema.get("additionalProperties"), False)

    def test_all_schemas_match_corresponding_toolkit_method_parameters(self) -> None:
        for schema_cls, method, _ in SCHEMA_TO_TOOLKIT_METHOD:
            with self.subTest(schema=schema_cls.__name__, method=method.__name__):
                sig_params = [
                    name
                    for name in inspect.signature(method).parameters
                    if name != "self"
                ]
                self.assertEqual(set(schema_cls.model_fields.keys()), set(sig_params))

    def test_all_schemas_forbid_extra_or_injected_arguments(self) -> None:
        for schema_cls, _, valid_kwargs in SCHEMA_TO_TOOLKIT_METHOD:
            with self.subTest(schema=schema_cls.__name__):
                # Baseline valid instantiation succeeds.
                schema_cls(**valid_kwargs)

                for injected_key in ("user_id", "company_id", "membership_id", "unexpected"):
                    with self.assertRaises(ValidationError):
                        schema_cls(**valid_kwargs, **{injected_key: 1})

    def test_normalization_and_defaults(self) -> None:
        producer_args = ProducerListInput(
            search="   ",
            status="  ALL ",
            person_type="pf",
            state_uf=" mt ",
        )
        self.assertIsNone(producer_args.search)
        self.assertEqual(producer_args.status, "all")
        self.assertEqual(producer_args.person_type, "PF")
        self.assertEqual(producer_args.state_uf, "MT")
        self.assertEqual(ProducerListInput().status, "active")

        contract_args = ContractListInput(currency="usd", contract_holder="REVENDA", crop_year="  ")
        self.assertEqual(contract_args.currency, "USD")
        self.assertEqual(contract_args.contract_holder, "revenda")
        self.assertIsNone(contract_args.crop_year)

        barter_args = BarterOrderListInput(delivery_mode="OWN_UNIT")
        self.assertEqual(barter_args.delivery_mode, "own_unit")
        self.assertFalse(barter_args.overdue_only)

        cpr_args = CPRListInput(modality="FINANCIAL")
        self.assertEqual(cpr_args.modality, "financial")
        self.assertFalse(cpr_args.unregistered_only)

        temporal = GeomonitoringPlotTemporalInput(plot_id=12)
        self.assertEqual(temporal.lookback_days, 180)
        seasons = GeomonitoringPlotSeasonsInput(plot_id=12)
        self.assertEqual(seasons.seasons_back, 5)

    def test_rejects_booleans_for_ints_out_of_range_bounds_and_invalid_choices(self) -> None:
        for invalid_int in (True, False, 0, -1, "1", 1.5):
            with self.subTest(invalid_int=invalid_int):
                with self.assertRaises(ValidationError):
                    ProducerDetailInput(participant_id=invalid_int)  # type: ignore[arg-type]
                with self.assertRaises(ValidationError):
                    ProducerListInput(limit=invalid_int)  # type: ignore[arg-type]

        with self.assertRaises(ValidationError):
            ProducerListInput(state_uf="XX")  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            ProducerListInput(status="deleted")  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            BarterOrderListInput(overdue_only="true")  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            GeomonitoringPlotTemporalInput(plot_id=1, lookback_days=13)
        with self.assertRaises(ValidationError):
            GeomonitoringPlotTemporalInput(plot_id=1, lookback_days=731)
        with self.assertRaises(ValidationError):
            GeomonitoringPlotSeasonsInput(plot_id=1, seasons_back=0)
        with self.assertRaises(ValidationError):
            GeomonitoringPlotSeasonsInput(plot_id=1, seasons_back=11)
        with self.assertRaises(ValidationError):
            ProducerListInput(search="x" * 121)
        with self.assertRaises(ValidationError):
            ContractSummaryInput(crop_year="2025/2026" + "x" * 30)
