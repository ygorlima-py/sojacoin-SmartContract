"""Strict Pydantic input schemas and typed aliases for LangGraph ``@tool`` adapters.

Why this module exists:
    Keeping LLM-facing argument schemas in a dedicated ``types.py`` module keeps
    ``read_tools.py`` (and future ``write_tools.py``) focused on ultra-thin
    adapters (~5-10 lines each). Every schema inherits from ``StrictToolInput``
    (``extra="forbid"``) and exposes zero ``user_id``, ``company_id``,
    ``membership_id``, or permission flag fields—identity and workspace scoping
    come strictly from server-side ``RunnableConfig``.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, StrictBool, StrictInt

from agents.tools.base import StrictToolInput


def _strip_empty_to_none(value: Any) -> Any:
    """Convert blank strings to ``None`` while preserving non-string inputs for validation."""

    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return value


def _normalize_choice(*, uppercase: bool = False, blank_to_none: bool = True) -> BeforeValidator:
    """Build a validator normalizing string choices without coercing non-string types."""

    def _validator(value: Any) -> Any:
        if isinstance(value, str):
            cleaned = value.strip()
            if not cleaned:
                return None if blank_to_none else ""
            return cleaned.upper() if uppercase else cleaned.lower()
        return value

    return BeforeValidator(_validator)


OptionalCleanStr = Annotated[
    Annotated[str, Field(max_length=120)] | None,
    BeforeValidator(_strip_empty_to_none),
]
OptionalCropYearStr = Annotated[
    Annotated[str, Field(max_length=32)] | None,
    BeforeValidator(_strip_empty_to_none),
]

PositiveStrictInt = Annotated[StrictInt, Field(ge=1)]
ToolLimitInt = Annotated[StrictInt, Field(ge=1)]
LookbackDaysInt = Annotated[StrictInt, Field(ge=14, le=730)]
SeasonsBackInt = Annotated[StrictInt, Field(ge=1, le=10)]

ProducerStatusFilter = Annotated[
    Literal["active", "inactive", "all"],
    _normalize_choice(uppercase=False, blank_to_none=False),
]
PersonTypeFilter = Annotated[
    Literal["PF", "PJ"],
    _normalize_choice(uppercase=True),
]
StateUFFilter = Annotated[
    Literal[
        "AC",
        "AL",
        "AP",
        "AM",
        "BA",
        "CE",
        "DF",
        "ES",
        "GO",
        "MA",
        "MT",
        "MS",
        "MG",
        "PA",
        "PB",
        "PR",
        "PE",
        "PI",
        "RJ",
        "RN",
        "RS",
        "RO",
        "RR",
        "SC",
        "SP",
        "SE",
        "TO",
    ],
    _normalize_choice(uppercase=True),
]
CurrencyFilter = Annotated[
    Literal["BRL", "USD"],
    _normalize_choice(uppercase=True),
]
ContractStatusFilter = Annotated[
    Literal["active", "partial_delivery", "delivered", "settled", "canceled"],
    _normalize_choice(uppercase=False),
]
ContractHolderFilter = Annotated[
    Literal["producer", "revenda"],
    _normalize_choice(uppercase=False),
]
BarterOrderStatusFilter = Annotated[
    Literal["draft", "active", "partial_delivery", "settled", "defaulted", "canceled"],
    _normalize_choice(uppercase=False),
]
DeliveryModeFilter = Annotated[
    Literal["own_unit", "external_trading"],
    _normalize_choice(uppercase=False),
]
CPRStatusFilter = Annotated[
    Literal["open", "partial", "settled", "overdue", "canceled"],
    _normalize_choice(uppercase=False),
]
CPRModalityFilter = Annotated[
    Literal["physical", "financial"],
    _normalize_choice(uppercase=False),
]
ComplianceStatusFilter = Annotated[
    Literal["clean", "warning", "blocked", "unchecked"],
    _normalize_choice(uppercase=False),
]
PlotAlertLevelFilter = Annotated[
    Literal["none", "info", "warning", "critical"],
    _normalize_choice(uppercase=False),
]
PlotCoverageStageFilter = Annotated[
    Literal["no_reading", "bare_soil", "emergence", "vegetative", "dense_canopy"],
    _normalize_choice(uppercase=False),
]


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------


class DashboardSummaryInput(StrictToolInput):
    """No-argument input schema for the workspace operational summary tool."""


# ---------------------------------------------------------------------------
# Producers (Participants)
# ---------------------------------------------------------------------------


class ProducerListInput(StrictToolInput):
    """Input filters for searching and paginating visible producers."""

    search: OptionalCleanStr = Field(
        default=None,
        description=(
            "Optional search text matching producer name, trade name, city, "
            "email, or CPF/CNPJ tax ID."
        ),
    )
    status: ProducerStatusFilter = Field(
        default="active",
        description="Registration status filter: 'active', 'inactive', or 'all'.",
    )
    person_type: PersonTypeFilter | None = Field(
        default=None,
        description="Legal person type filter: 'PF' (individual) or 'PJ' (company).",
    )
    state_uf: StateUFFilter | None = Field(
        default=None,
        description="2-letter Brazilian state code (UF), e.g. 'MT', 'GO', or 'PR'.",
    )
    unit_id: PositiveStrictInt | None = Field(
        default=None,
        description="Positive integer ID of a linked branch unit (business accounts only).",
    )
    limit: ToolLimitInt | None = Field(
        default=None,
        description="Maximum rows to return (clamped to the runtime maximum limit).",
    )


class ProducerDetailInput(StrictToolInput):
    """Input schema for retrieving detailed dossier of one visible producer."""

    participant_id: PositiveStrictInt = Field(
        ...,
        description="Positive integer ID of the producer participant.",
    )


# ---------------------------------------------------------------------------
# Trading Contracts (CCVs)
# ---------------------------------------------------------------------------


class ContractSummaryInput(StrictToolInput):
    """Optional filters for pre-aggregated TradingContract KPIs and alerts."""

    crop_year: OptionalCropYearStr = Field(
        default=None,
        description="Optional crop season filter, e.g. '2025/2026'.",
    )
    status: ContractStatusFilter | None = Field(
        default=None,
        description=(
            "Optional contract status filter: 'active', 'partial_delivery', "
            "'delivered', 'settled', or 'canceled'."
        ),
    )


class ContractListInput(StrictToolInput):
    """Input filters for searching and paginating visible TradingContracts."""

    search: OptionalCleanStr = Field(
        default=None,
        description=(
            "Optional search text matching contract number, crop season, "
            "producer name/CPF/CNPJ, or buyer trading company."
        ),
    )
    status: ContractStatusFilter | None = Field(
        default=None,
        description=(
            "Optional contract status: 'active', 'partial_delivery', "
            "'delivered', 'settled', or 'canceled'."
        ),
    )
    crop_year: OptionalCropYearStr = Field(
        default=None,
        description="Optional crop season filter, e.g. '2025/2026'.",
    )
    contract_holder: ContractHolderFilter | None = Field(
        default=None,
        description="Contract holder party: 'producer' or 'revenda' (input dealer).",
    )
    participant_id: PositiveStrictInt | None = Field(
        default=None,
        description="Positive integer producer ID to filter contracts.",
    )
    currency: CurrencyFilter | None = Field(
        default=None,
        description="Contract currency: 'BRL' or 'USD'.",
    )
    limit: ToolLimitInt | None = Field(
        default=None,
        description="Maximum rows to return (clamped to the runtime maximum limit).",
    )


class ContractDetailInput(StrictToolInput):
    """Input schema for retrieving full scoped details of one TradingContract."""

    contract_id: PositiveStrictInt = Field(
        ...,
        description="Positive integer ID of the trading contract.",
    )


# ---------------------------------------------------------------------------
# Barter Orders
# ---------------------------------------------------------------------------


class BarterOrderSummaryInput(StrictToolInput):
    """Optional filters for pre-aggregated BarterOrder volumes and overdue alerts."""

    crop_year: OptionalCropYearStr = Field(
        default=None,
        description="Optional crop season filter, e.g. '2025/2026'.",
    )
    status: BarterOrderStatusFilter | None = Field(
        default=None,
        description=(
            "Optional order status: 'draft', 'active', 'partial_delivery', "
            "'settled', 'defaulted', or 'canceled'."
        ),
    )
    delivery_mode: DeliveryModeFilter | None = Field(
        default=None,
        description="Grain delivery mode: 'own_unit' or 'external_trading'.",
    )


class BarterOrderListInput(StrictToolInput):
    """Input filters for searching and paginating visible BarterOrders."""

    search: OptionalCleanStr = Field(
        default=None,
        description="Optional search text matching order number, crop season, or producer name.",
    )
    status: BarterOrderStatusFilter | None = Field(
        default=None,
        description=(
            "Optional order status: 'draft', 'active', 'partial_delivery', "
            "'settled', 'defaulted', or 'canceled'."
        ),
    )
    delivery_mode: DeliveryModeFilter | None = Field(
        default=None,
        description="Grain delivery mode: 'own_unit' or 'external_trading'.",
    )
    crop_year: OptionalCropYearStr = Field(
        default=None,
        description="Optional crop season filter, e.g. '2025/2026'.",
    )
    participant_id: PositiveStrictInt | None = Field(
        default=None,
        description="Positive integer producer ID linked to the order.",
    )
    currency: CurrencyFilter | None = Field(
        default=None,
        description="Order currency: 'BRL' or 'USD'.",
    )
    overdue_only: StrictBool = Field(
        default=False,
        description="When true, returns only overdue or defaulted orders.",
    )
    limit: ToolLimitInt | None = Field(
        default=None,
        description="Maximum rows to return (clamped to the runtime maximum limit).",
    )


class BarterOrderDetailInput(StrictToolInput):
    """Input schema for retrieving full scoped details of one BarterOrder."""

    order_id: PositiveStrictInt = Field(
        ...,
        description="Positive integer ID of the barter order.",
    )


# ---------------------------------------------------------------------------
# CPR Guarantees
# ---------------------------------------------------------------------------


class CPRSummaryInput(StrictToolInput):
    """Optional filters for aggregated CPR balances and formalization alerts."""

    crop_year: OptionalCropYearStr = Field(
        default=None,
        description="Optional crop season filter, e.g. '2025/2026'.",
    )
    status: CPRStatusFilter | None = Field(
        default=None,
        description="Optional CPR status: 'open', 'partial', 'settled', 'overdue', or 'canceled'.",
    )


class CPRListInput(StrictToolInput):
    """Input filters for searching and paginating visible CPR guarantees."""

    search: OptionalCleanStr = Field(
        default=None,
        description="Optional search text matching CPR number, crop season, or issuer name.",
    )
    status: CPRStatusFilter | None = Field(
        default=None,
        description="Optional CPR status: 'open', 'partial', 'settled', 'overdue', or 'canceled'.",
    )
    modality: CPRModalityFilter | None = Field(
        default=None,
        description="CPR settlement modality: 'physical' or 'financial'.",
    )
    crop_year: OptionalCropYearStr = Field(
        default=None,
        description="Optional crop season filter, e.g. '2025/2026'.",
    )
    unregistered_only: StrictBool = Field(
        default=False,
        description="When true, filters only CPRs pending registry formalization.",
    )
    participant_id: PositiveStrictInt | None = Field(
        default=None,
        description="Positive integer producer/issuer ID.",
    )
    limit: ToolLimitInt | None = Field(
        default=None,
        description="Maximum rows to return (clamped to the runtime maximum limit).",
    )


class CPRDetailInput(StrictToolInput):
    """Input schema for retrieving full scoped dossier of one CPR."""

    cpr_id: PositiveStrictInt = Field(
        ...,
        description="Positive integer ID of the CPR.",
    )


# ---------------------------------------------------------------------------
# Geomonitoring & Agronomic Analytics
# ---------------------------------------------------------------------------


class GeomonitoringSummaryInput(StrictToolInput):
    """No-argument input schema for the workspace geomonitoring summary tool."""


class GeomonitoringFarmListInput(StrictToolInput):
    """Input filters for listing visible farms with compliance and alert rollups."""

    participant_id: PositiveStrictInt | None = Field(
        default=None,
        description="Positive integer producer ID owning/linked to the farms.",
    )
    state_uf: StateUFFilter | None = Field(
        default=None,
        description="2-letter Brazilian state code (UF), e.g. 'MT', 'GO', or 'BA'.",
    )
    search: OptionalCleanStr = Field(
        default=None,
        description="Optional search text matching farm name, CAR code, municipality, or producer.",
    )
    limit: ToolLimitInt | None = Field(
        default=None,
        description="Maximum rows to return (clamped to the runtime maximum limit).",
    )


class GeomonitoringPlotListInput(StrictToolInput):
    """Input filters for listing visible plots with compact agronomic and EUDR insights."""

    farm_id: PositiveStrictInt | None = Field(
        default=None,
        description="Positive integer farm ID to filter its field plots.",
    )
    participant_id: PositiveStrictInt | None = Field(
        default=None,
        description="Positive integer producer ID to filter plots across their farms.",
    )
    compliance_status: ComplianceStatusFilter | None = Field(
        default=None,
        description="Socio-environmental compliance status: 'clean', 'warning', 'blocked', or 'unchecked'.",
    )
    alert_level: PlotAlertLevelFilter | None = Field(
        default=None,
        description="Agronomic alert severity: 'none', 'info', 'warning', or 'critical'.",
    )
    coverage_stage: PlotCoverageStageFilter | None = Field(
        default=None,
        description=(
            "Crop canopy stage: 'no_reading', 'bare_soil', 'emergence', "
            "'vegetative', or 'dense_canopy'."
        ),
    )
    eudr_only: StrictBool = Field(
        default=False,
        description="When true, returns only plots with post-2020 deforestation alerts (EUDR).",
    )
    search: OptionalCleanStr = Field(
        default=None,
        description="Optional search text matching plot name, crop, crop season, or farm name.",
    )
    limit: ToolLimitInt | None = Field(
        default=None,
        description="Maximum rows to return (clamped to the runtime maximum limit).",
    )


class GeomonitoringFarmAnalysisInput(StrictToolInput):
    """Input schema for area-weighted farm analytics, outlier benchmarks, and NDVI trend."""

    farm_id: PositiveStrictInt = Field(
        ...,
        description="Positive integer ID of the farm to analyze.",
    )


class GeomonitoringPlotTemporalInput(StrictToolInput):
    """Input schema for 6-index temporal phenology, skewness, and SAR cloud fallback."""

    plot_id: PositiveStrictInt = Field(
        ...,
        description="Positive integer ID of the field plot.",
    )
    lookback_days: LookbackDaysInt = Field(
        default=180,
        description="Temporal lookback window in days (14 to 730; default 180).",
    )


class GeomonitoringPlotSeasonsInput(StrictToolInput):
    """Input schema for multi-season crop comparison and day-of-season benchmark."""

    plot_id: PositiveStrictInt = Field(
        ...,
        description="Positive integer ID of the field plot.",
    )
    seasons_back: SeasonsBackInt = Field(
        default=5,
        description="Number of historical seasons to compare (1 to 10; default 5).",
    )


class GeomonitoringPlotComplianceInput(StrictToolInput):
    """Input schema for socio-environmental overlap dossier and MapBiomas EUDR history."""

    plot_id: PositiveStrictInt = Field(
        ...,
        description="Positive integer ID of the field plot.",
    )


# ---------------------------------------------------------------------------
# Phase 2 write tool input schemas (HITL approval required before execution)
# ---------------------------------------------------------------------------

OptionalShortText = Annotated[
    Annotated[str, Field(max_length=200)] | None,
    BeforeValidator(_strip_empty_to_none),
]
OptionalNotesText = Annotated[
    Annotated[str, Field(max_length=2000)] | None,
    BeforeValidator(_strip_empty_to_none),
]
CarStatusFilter = Annotated[
    Literal["not_informed", "active", "pending", "suspended", "canceled"],
    _normalize_choice(uppercase=False),
]


class ProducerCreateInput(StrictToolInput):
    """Input schema for proposing a new producer (participant) registration."""

    name: str = Field(..., min_length=1, max_length=200, description="Full name or legal name.")
    document: str = Field(..., min_length=11, max_length=20, description="Valid CPF (11 digits) or CNPJ (14 chars).")
    postal_code: str = Field(..., min_length=8, max_length=12, description="Brazilian CEP (8 digits).")
    street_address: str = Field(..., min_length=1, max_length=200, description="Street or rural road address.")
    address_number: str = Field(..., min_length=1, max_length=40, description="Address number or 'S/N'.")
    neighborhood: str = Field(..., min_length=1, max_length=120, description="Neighborhood or locality.")
    city: str = Field(..., min_length=1, max_length=120, description="Municipality name.")
    state_uf: StateUFFilter = Field(..., description="Two-letter Brazilian state code (UF).")
    person_type: PersonTypeFilter = Field(
        default="PF",
        description="Person type: 'PF' (individual) or 'PJ' (company).",
    )
    trade_name: str = Field(default="", max_length=200, description="Optional trade name.")
    phone: str = Field(default="", max_length=40, description="Optional phone number.")
    email: str = Field(default="", max_length=254, description="Optional e-mail address.")
    notes: str = Field(default="", max_length=2000, description="Optional notes.")
    active: StrictBool = Field(default=True, description="Whether the producer starts active.")
    unit_ids: list[PositiveStrictInt] | None = Field(
        default=None,
        description="Optional branch unit IDs visible to the user.",
    )


class ProducerUpdateInput(StrictToolInput):
    """Input schema for proposing partial updates to an existing producer."""

    participant_id: PositiveStrictInt = Field(
        ...,
        description="Positive integer ID of the producer to update.",
    )
    person_type: PersonTypeFilter | None = Field(default=None, description="Optional person type ('PF' or 'PJ').")
    name: OptionalShortText = Field(default=None, description="Optional updated name.")
    trade_name: OptionalShortText = Field(default=None, description="Optional updated trade name.")
    document: OptionalCleanStr = Field(default=None, description="Optional updated CPF or CNPJ.")
    phone: OptionalCleanStr = Field(default=None, description="Optional updated phone.")
    email: OptionalShortText = Field(default=None, description="Optional updated e-mail.")
    postal_code: OptionalCleanStr = Field(default=None, description="Optional updated CEP.")
    street_address: OptionalShortText = Field(default=None, description="Optional updated street address.")
    address_number: OptionalCleanStr = Field(default=None, description="Optional updated address number.")
    neighborhood: OptionalCleanStr = Field(default=None, description="Optional updated neighborhood.")
    city: OptionalCleanStr = Field(default=None, description="Optional updated municipality.")
    state_uf: StateUFFilter | None = Field(default=None, description="Optional updated UF.")
    notes: OptionalNotesText = Field(default=None, description="Optional updated notes.")
    active: StrictBool | None = Field(default=None, description="Optional active/inactive status.")
    unit_ids: list[PositiveStrictInt] | None = Field(
        default=None,
        description="Optional updated list of branch unit IDs.",
    )


class FarmCreateInput(StrictToolInput):
    """Input schema for proposing a new rural farm property registration."""

    name: str = Field(..., min_length=1, max_length=200, description="Name of the farm or rural property.")
    participant_id: PositiveStrictInt | None = Field(
        default=None,
        description="Optional producer ID owning this farm.",
    )
    unit_id: PositiveStrictInt | None = Field(
        default=None,
        description="Optional branch unit ID managing this farm.",
    )
    state_registration: str = Field(
        default="",
        max_length=80,
        description="Optional state registration (Inscrição Estadual).",
    )
    car_code: str = Field(default="", max_length=120, description="Optional CAR code.")
    car_status: CarStatusFilter = Field(
        default="not_informed",
        description="Optional CAR status: 'not_informed', 'active', 'pending', 'suspended', or 'canceled'.",
    )
    municipality: str = Field(default="", max_length=120, description="Optional municipality.")
    state_uf: StateUFFilter | None = Field(default=None, description="Optional two-letter Brazilian UF.")
    latitude: float | None = Field(
        default=None,
        ge=-90.0,
        le=90.0,
        description="Optional reference latitude (-90 to 90). Requires longitude when provided.",
    )
    longitude: float | None = Field(
        default=None,
        ge=-180.0,
        le=180.0,
        description="Optional reference longitude (-180 to 180). Requires latitude when provided.",
    )


class FarmUpdateInput(StrictToolInput):
    """Input schema for proposing partial updates to an existing rural farm property."""

    farm_id: PositiveStrictInt = Field(..., description="Positive integer ID of the farm to update.")
    name: OptionalShortText = Field(default=None, description="Optional updated farm name.")
    participant_id: PositiveStrictInt | None = Field(
        default=None,
        description="Optional updated producer ID owning this farm.",
    )
    clear_participant: StrictBool = Field(
        default=False,
        description="Set true only to unlink the current producer.",
    )
    unit_id: PositiveStrictInt | None = Field(
        default=None,
        description="Optional updated branch unit ID.",
    )
    state_registration: OptionalCleanStr = Field(default=None, description="Optional state registration.")
    car_code: OptionalCleanStr = Field(default=None, description="Optional CAR code.")
    car_status: CarStatusFilter | None = Field(default=None, description="Optional CAR status.")
    municipality: OptionalCleanStr = Field(default=None, description="Optional municipality.")
    state_uf: StateUFFilter | None = Field(default=None, description="Optional UF.")
    latitude: float | None = Field(
        default=None,
        ge=-90.0,
        le=90.0,
        description="Optional updated latitude (-90 to 90).",
    )
    longitude: float | None = Field(
        default=None,
        ge=-180.0,
        le=180.0,
        description="Optional updated longitude (-180 to 180).",
    )


class BarterOrderCancelInput(StrictToolInput):
    """Input schema for proposing cancellation of an eligible barter order."""

    order_id: PositiveStrictInt = Field(
        ...,
        description="Positive integer ID of the barter order to cancel.",
    )


class CPRCancelInput(StrictToolInput):
    """Input schema for proposing cancellation of an eligible CPR."""

    cpr_id: PositiveStrictInt = Field(
        ...,
        description="Positive integer ID of the CPR to cancel.",
    )


class ContractCancelInput(StrictToolInput):
    """Input schema for proposing cancellation of an eligible trading contract (CCV)."""

    contract_id: PositiveStrictInt = Field(
        ...,
        description="Positive integer ID of the trading contract to cancel.",
    )


class LoadSkillInput(StrictToolInput):
    """Input schema for loading a task-specific analysis playbook on demand."""

    skill_name: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="Exact lowercase kebab-case skill name listed in <available_skills>.",
    )
