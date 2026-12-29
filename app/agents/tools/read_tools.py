"""Thin read-only LangGraph ``@tool`` wrappers delegating 1:1 to domain toolkits.

Why this module exists:
    Issue #22 enforces strict two-layer separation: these ``@tool`` functions
    contain zero raw ORM queries and zero permission/business rules. Each tool
    validates LLM-supplied inputs via ``agents.tools.types`` (``extra="forbid"``),
    extracts server-side ``ExecutionContext`` from ``RunnableConfig``, and
    delegates safely via ``execute_toolkit_action``.
"""

from __future__ import annotations

from typing import Any

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool

from agents.toolkits import (
    BarterOrderToolkit,
    CPRToolkit,
    DashboardToolkit,
    GeomonitoringToolkit,
    ProducerToolkit,
    TradingContractToolkit,
)
from agents.tools.base import execute_toolkit_action
from agents.tools.types import (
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
)


@tool(args_schema=DashboardSummaryInput)
def get_dashboard_summary(config: RunnableConfig) -> dict[str, Any]:
    """Return workspace operational summary: KPIs for producers, barter orders, CPRs, contracts, and permitted receipts."""

    return execute_toolkit_action(config, DashboardToolkit, lambda tk: tk.summary())


@tool(args_schema=ProducerListInput)
def list_producers(
    config: RunnableConfig,
    search: str | None = None,
    status: str = "active",
    person_type: str | None = None,
    state_uf: str | None = None,
    unit_id: int | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Search and paginate visible producers in the current workspace."""

    return execute_toolkit_action(
        config,
        ProducerToolkit,
        lambda tk: tk.list(
            search=search,
            status=status,
            person_type=person_type,
            state_uf=state_uf,
            unit_id=unit_id,
            limit=limit,
        ),
    )


@tool(args_schema=ProducerDetailInput)
def get_producer(
    config: RunnableConfig,
    participant_id: int,
) -> dict[str, Any]:
    """Return detailed dossier for a single visible producer."""

    return execute_toolkit_action(
        config,
        ProducerToolkit,
        lambda tk: tk.get(participant_id=participant_id),
    )


@tool(args_schema=ContractSummaryInput)
def get_contracts_summary(
    config: RunnableConfig,
    crop_year: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """Return aggregated trading contract (CCV) KPIs, volumes, financials, and deadline alerts."""

    return execute_toolkit_action(
        config,
        TradingContractToolkit,
        lambda tk: tk.summary(crop_year=crop_year, status=status),
    )


@tool(args_schema=ContractListInput)
def list_contracts(
    config: RunnableConfig,
    search: str | None = None,
    status: str | None = None,
    crop_year: str | None = None,
    contract_holder: str | None = None,
    participant_id: int | None = None,
    currency: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Search and paginate visible trading contracts (CCVs) with physical and financial progress."""

    return execute_toolkit_action(
        config,
        TradingContractToolkit,
        lambda tk: tk.list(
            search=search,
            status=status,
            crop_year=crop_year,
            contract_holder=contract_holder,
            participant_id=participant_id,
            currency=currency,
            limit=limit,
        ),
    )


@tool(args_schema=ContractDetailInput)
def get_contract(
    config: RunnableConfig,
    contract_id: int,
) -> dict[str, Any]:
    """Return full scoped dossier for a trading contract, including visible allocations, deliveries, and settlements."""

    return execute_toolkit_action(
        config,
        TradingContractToolkit,
        lambda tk: tk.get(contract_id=contract_id),
    )


@tool(args_schema=BarterOrderSummaryInput)
def get_barter_orders_summary(
    config: RunnableConfig,
    crop_year: str | None = None,
    status: str | None = None,
    delivery_mode: str | None = None,
) -> dict[str, Any]:
    """Return aggregated barter order KPIs: locked/delivered/pending volumes, invoiced totals, and overdue alerts."""

    return execute_toolkit_action(
        config,
        BarterOrderToolkit,
        lambda tk: tk.summary(
            crop_year=crop_year,
            status=status,
            delivery_mode=delivery_mode,
        ),
    )


@tool(args_schema=BarterOrderListInput)
def list_barter_orders(
    config: RunnableConfig,
    search: str | None = None,
    status: str | None = None,
    delivery_mode: str | None = None,
    crop_year: str | None = None,
    participant_id: int | None = None,
    currency: str | None = None,
    overdue_only: bool = False,
    limit: int | None = None,
) -> dict[str, Any]:
    """Search and paginate visible barter orders with physical/financial balances and overdue flags."""

    return execute_toolkit_action(
        config,
        BarterOrderToolkit,
        lambda tk: tk.list(
            search=search,
            status=status,
            delivery_mode=delivery_mode,
            crop_year=crop_year,
            participant_id=participant_id,
            currency=currency,
            overdue_only=overdue_only,
            limit=limit,
        ),
    )


@tool(args_schema=BarterOrderDetailInput)
def get_barter_order(
    config: RunnableConfig,
    order_id: int,
) -> dict[str, Any]:
    """Return full scoped dossier for one barter order with invoices, deliveries, contracts, and linked CPRs."""

    return execute_toolkit_action(
        config,
        BarterOrderToolkit,
        lambda tk: tk.get(order_id=order_id),
    )


@tool(args_schema=CPRSummaryInput)
def get_cprs_summary(
    config: RunnableConfig,
    crop_year: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """Return aggregated CPR guarantee KPIs: kg/bag balances, modality split, overdue counts, and registry alerts."""

    return execute_toolkit_action(
        config,
        CPRToolkit,
        lambda tk: tk.summary(crop_year=crop_year, status=status),
    )


@tool(args_schema=CPRListInput)
def list_cprs(
    config: RunnableConfig,
    search: str | None = None,
    status: str | None = None,
    modality: str | None = None,
    crop_year: str | None = None,
    unregistered_only: bool = False,
    participant_id: int | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Search and paginate visible CPR guarantees with balances, registration status, and maturity/endorsement alerts."""

    return execute_toolkit_action(
        config,
        CPRToolkit,
        lambda tk: tk.list(
            search=search,
            status=status,
            modality=modality,
            crop_year=crop_year,
            unregistered_only=unregistered_only,
            participant_id=participant_id,
            limit=limit,
        ),
    )


@tool(args_schema=CPRDetailInput)
def get_cpr(
    config: RunnableConfig,
    cpr_id: int,
) -> dict[str, Any]:
    """Return full scoped dossier for one CPR with formalization details, documents, linked orders, and settlements."""

    return execute_toolkit_action(
        config,
        CPRToolkit,
        lambda tk: tk.get(cpr_id=cpr_id),
    )


@tool(args_schema=GeomonitoringSummaryInput)
def get_geomonitoring_summary(config: RunnableConfig) -> dict[str, Any]:
    """Return executive geomonitoring summary: monitored area, canopy coverage stages, agronomic alerts, and compliance."""

    return execute_toolkit_action(config, GeomonitoringToolkit, lambda tk: tk.summary())


@tool(args_schema=GeomonitoringFarmListInput)
def list_farms(
    config: RunnableConfig,
    participant_id: int | None = None,
    state_uf: str | None = None,
    search: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Search and paginate visible farms with plot count, total area, and rolled-up socio-environmental status."""

    return execute_toolkit_action(
        config,
        GeomonitoringToolkit,
        lambda tk: tk.list_farms(
            participant_id=participant_id,
            state_uf=state_uf,
            search=search,
            limit=limit,
        ),
    )


@tool(args_schema=GeomonitoringPlotListInput)
def list_plots(
    config: RunnableConfig,
    farm_id: int | None = None,
    participant_id: int | None = None,
    compliance_status: str | None = None,
    alert_level: str | None = None,
    coverage_stage: str | None = None,
    eudr_only: bool = False,
    search: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Search and paginate visible field plots with spectral insights, canopy stage, and EUDR/compliance status."""

    return execute_toolkit_action(
        config,
        GeomonitoringToolkit,
        lambda tk: tk.list_plots(
            farm_id=farm_id,
            participant_id=participant_id,
            compliance_status=compliance_status,
            alert_level=alert_level,
            coverage_stage=coverage_stage,
            eudr_only=eudr_only,
            search=search,
            limit=limit,
        ),
    )


@tool(args_schema=GeomonitoringFarmAnalysisInput)
def get_farm_analysis(
    config: RunnableConfig,
    farm_id: int,
) -> dict[str, Any]:
    """Return area-weighted farm analytics, priority attention queue, intra-farm MAD outliers, and NDVI trend."""

    return execute_toolkit_action(
        config,
        GeomonitoringToolkit,
        lambda tk: tk.get_farm_analysis(farm_id=farm_id),
    )


@tool(args_schema=GeomonitoringPlotTemporalInput)
def get_plot_temporal_analysis(
    config: RunnableConfig,
    plot_id: int,
    lookback_days: int = 180,
) -> dict[str, Any]:
    """Return 6-index temporal spectral phenology, agronomic stress signals (drought/nitrogen/senescence), and SAR fallback."""

    return execute_toolkit_action(
        config,
        GeomonitoringToolkit,
        lambda tk: tk.get_plot_temporal_analysis(
            plot_id=plot_id,
            lookback_days=lookback_days,
        ),
    )


@tool(args_schema=GeomonitoringPlotSeasonsInput)
def compare_plot_seasons(
    config: RunnableConfig,
    plot_id: int,
    seasons_back: int = 5,
) -> dict[str, Any]:
    """Compare field plot performance across historical crop seasons (peaks, AUC) and day-of-season benchmark."""

    return execute_toolkit_action(
        config,
        GeomonitoringToolkit,
        lambda tk: tk.compare_plot_seasons(
            plot_id=plot_id,
            seasons_back=seasons_back,
        ),
    )


@tool(args_schema=GeomonitoringPlotComplianceInput)
def get_plot_compliance(
    config: RunnableConfig,
    plot_id: int,
) -> dict[str, Any]:
    """Return socio-environmental compliance dossier, overlap checks, and post-2020 MapBiomas/EUDR trajectory for a plot."""

    return execute_toolkit_action(
        config,
        GeomonitoringToolkit,
        lambda tk: tk.get_plot_compliance(plot_id=plot_id),
    )


READ_TOOLS: tuple[BaseTool, ...] = (
    get_dashboard_summary,
    list_producers,
    get_producer,
    get_contracts_summary,
    list_contracts,
    get_contract,
    get_barter_orders_summary,
    list_barter_orders,
    get_barter_order,
    get_cprs_summary,
    list_cprs,
    get_cpr,
    get_geomonitoring_summary,
    list_farms,
    list_plots,
    get_farm_analysis,
    get_plot_temporal_analysis,
    compare_plot_seasons,
    get_plot_compliance,
)

__all__ = [
    "READ_TOOLS",
    "compare_plot_seasons",
    "get_barter_order",
    "get_barter_orders_summary",
    "get_contract",
    "get_contracts_summary",
    "get_cpr",
    "get_cprs_summary",
    "get_dashboard_summary",
    "get_farm_analysis",
    "get_geomonitoring_summary",
    "get_plot_compliance",
    "get_plot_temporal_analysis",
    "get_producer",
    "list_barter_orders",
    "list_contracts",
    "list_cprs",
    "list_farms",
    "list_plots",
    "list_producers",
]
