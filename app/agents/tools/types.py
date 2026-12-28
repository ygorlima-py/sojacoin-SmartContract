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
            "Termo de busca opcional para filtrar por nome, razão social, cidade, "
            "e-mail ou CPF/CNPJ do produtor."
        ),
    )
    status: ProducerStatusFilter = Field(
        default="active",
        description="Filtro de status cadastral do produtor: 'active', 'inactive' ou 'all'.",
    )
    person_type: PersonTypeFilter | None = Field(
        default=None,
        description="Filtra por tipo de pessoa: 'PF' (Pessoa Física) ou 'PJ' (Pessoa Jurídica).",
    )
    state_uf: StateUFFilter | None = Field(
        default=None,
        description="Sigla UF brasileira com 2 letras (ex.: 'MT', 'GO', 'PR').",
    )
    unit_id: PositiveStrictInt | None = Field(
        default=None,
        description="ID inteiro positivo da filial/unidade vinculada (apenas conta empresarial).",
    )
    limit: ToolLimitInt | None = Field(
        default=None,
        description=(
            "Quantidade máxima de produtores retornados. Se omitido usa o padrão "
            "configurado e sempre respeita o limite máximo do runtime."
        ),
    )


class ProducerDetailInput(StrictToolInput):
    """Input schema for retrieving detailed dossier of one visible producer."""

    participant_id: PositiveStrictInt = Field(
        ...,
        description="ID inteiro positivo do produtor/participante a consultar.",
    )


# ---------------------------------------------------------------------------
# Trading Contracts (CCVs)
# ---------------------------------------------------------------------------


class ContractSummaryInput(StrictToolInput):
    """Optional filters for pre-aggregated TradingContract KPIs and alerts."""

    crop_year: OptionalCropYearStr = Field(
        default=None,
        description="Safra opcional para filtrar o resumo (ex.: '2025/2026').",
    )
    status: ContractStatusFilter | None = Field(
        default=None,
        description=(
            "Status opcional do contrato: 'active', 'partial_delivery', "
            "'delivered', 'settled' ou 'canceled'."
        ),
    )


class ContractListInput(StrictToolInput):
    """Input filters for searching and paginating visible TradingContracts."""

    search: OptionalCleanStr = Field(
        default=None,
        description=(
            "Busca opcional por número do contrato, safra, nome/CPF/CNPJ do produtor "
            "ou nome da trading compradora."
        ),
    )
    status: ContractStatusFilter | None = Field(
        default=None,
        description=(
            "Filtra pelo status do contrato: 'active', 'partial_delivery', "
            "'delivered', 'settled' ou 'canceled'."
        ),
    )
    crop_year: OptionalCropYearStr = Field(
        default=None,
        description="Safra opcional (ex.: '2025/2026').",
    )
    contract_holder: ContractHolderFilter | None = Field(
        default=None,
        description="Titularidade do contrato: 'producer' ou 'revenda'.",
    )
    participant_id: PositiveStrictInt | None = Field(
        default=None,
        description="ID inteiro positivo do produtor para filtrar seus contratos.",
    )
    currency: CurrencyFilter | None = Field(
        default=None,
        description="Moeda do contrato: 'BRL' ou 'USD'.",
    )
    limit: ToolLimitInt | None = Field(
        default=None,
        description="Quantidade máxima de contratos retornados (respeita o teto do runtime).",
    )


class ContractDetailInput(StrictToolInput):
    """Input schema for retrieving full scoped details of one TradingContract."""

    contract_id: PositiveStrictInt = Field(
        ...,
        description="ID inteiro positivo do contrato na trading (CCV).",
    )


# ---------------------------------------------------------------------------
# Barter Orders
# ---------------------------------------------------------------------------


class BarterOrderSummaryInput(StrictToolInput):
    """Optional filters for pre-aggregated BarterOrder volumes and overdue alerts."""

    crop_year: OptionalCropYearStr = Field(
        default=None,
        description="Safra opcional para filtrar o resumo (ex.: '2025/2026').",
    )
    status: BarterOrderStatusFilter | None = Field(
        default=None,
        description=(
            "Status opcional do pedido: 'draft', 'active', 'partial_delivery', "
            "'settled', 'defaulted' ou 'canceled'."
        ),
    )
    delivery_mode: DeliveryModeFilter | None = Field(
        default=None,
        description="Modalidade logística: 'own_unit' ou 'external_trading'.",
    )


class BarterOrderListInput(StrictToolInput):
    """Input filters for searching and paginating visible BarterOrders."""

    search: OptionalCleanStr = Field(
        default=None,
        description="Busca opcional por código do pedido, safra ou nome do produtor.",
    )
    status: BarterOrderStatusFilter | None = Field(
        default=None,
        description=(
            "Status opcional: 'draft', 'active', 'partial_delivery', "
            "'settled', 'defaulted' ou 'canceled'."
        ),
    )
    delivery_mode: DeliveryModeFilter | None = Field(
        default=None,
        description="Modalidade logística: 'own_unit' ou 'external_trading'.",
    )
    crop_year: OptionalCropYearStr = Field(
        default=None,
        description="Safra opcional (ex.: '2025/2026').",
    )
    participant_id: PositiveStrictInt | None = Field(
        default=None,
        description="ID inteiro positivo do produtor vinculado ao pedido.",
    )
    currency: CurrencyFilter | None = Field(
        default=None,
        description="Moeda do pedido: 'BRL' ou 'USD'.",
    )
    overdue_only: StrictBool = Field(
        default=False,
        description="Quando True, retorna apenas pedidos em atraso/inadimplentes.",
    )
    limit: ToolLimitInt | None = Field(
        default=None,
        description="Quantidade máxima de pedidos retornados (respeita o teto do runtime).",
    )


class BarterOrderDetailInput(StrictToolInput):
    """Input schema for retrieving full scoped details of one BarterOrder."""

    order_id: PositiveStrictInt = Field(
        ...,
        description="ID inteiro positivo do pedido em barter.",
    )


# ---------------------------------------------------------------------------
# CPR Guarantees
# ---------------------------------------------------------------------------


class CPRSummaryInput(StrictToolInput):
    """Optional filters for aggregated CPR balances and formalization alerts."""

    crop_year: OptionalCropYearStr = Field(
        default=None,
        description="Safra opcional para filtrar o resumo de CPRs (ex.: '2025/2026').",
    )
    status: CPRStatusFilter | None = Field(
        default=None,
        description="Status opcional da CPR: 'open', 'partial', 'settled', 'overdue' ou 'canceled'.",
    )


class CPRListInput(StrictToolInput):
    """Input filters for searching and paginating visible CPR guarantees."""

    search: OptionalCleanStr = Field(
        default=None,
        description="Busca opcional por número da CPR, safra ou nome do emitente.",
    )
    status: CPRStatusFilter | None = Field(
        default=None,
        description="Status da CPR: 'open', 'partial', 'settled', 'overdue' ou 'canceled'.",
    )
    modality: CPRModalityFilter | None = Field(
        default=None,
        description="Modalidade da CPR: 'physical' (Física) ou 'financial' (Financeira).",
    )
    crop_year: OptionalCropYearStr = Field(
        default=None,
        description="Safra opcional (ex.: '2025/2026').",
    )
    unregistered_only: StrictBool = Field(
        default=False,
        description="Quando True, filtra apenas CPRs pendentes de registro ou sem registradora.",
    )
    participant_id: PositiveStrictInt | None = Field(
        default=None,
        description="ID inteiro positivo do produtor/emitente.",
    )
    limit: ToolLimitInt | None = Field(
        default=None,
        description="Quantidade máxima de CPRs retornadas (respeita o teto do runtime).",
    )


class CPRDetailInput(StrictToolInput):
    """Input schema for retrieving full scoped dossier of one CPR."""

    cpr_id: PositiveStrictInt = Field(
        ...,
        description="ID inteiro positivo da CPR.",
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
        description="ID inteiro positivo do produtor dono/vinculado às fazendas.",
    )
    state_uf: StateUFFilter | None = Field(
        default=None,
        description="Sigla UF brasileira com 2 letras (ex.: 'MT', 'GO', 'BA').",
    )
    search: OptionalCleanStr = Field(
        default=None,
        description="Busca opcional por nome da fazenda, código CAR, município ou produtor.",
    )
    limit: ToolLimitInt | None = Field(
        default=None,
        description="Quantidade máxima de fazendas retornadas (respeita o teto do runtime).",
    )


class GeomonitoringPlotListInput(StrictToolInput):
    """Input filters for listing visible plots with compact agronomic and EUDR insights."""

    farm_id: PositiveStrictInt | None = Field(
        default=None,
        description="ID inteiro positivo da fazenda para filtrar seus talhões.",
    )
    participant_id: PositiveStrictInt | None = Field(
        default=None,
        description="ID inteiro positivo do produtor para filtrar talhões de suas fazendas.",
    )
    compliance_status: ComplianceStatusFilter | None = Field(
        default=None,
        description="Status socioambiental: 'clean', 'warning', 'blocked' ou 'unchecked'.",
    )
    alert_level: PlotAlertLevelFilter | None = Field(
        default=None,
        description="Nível de alerta agronômico: 'none', 'info', 'warning' ou 'critical'.",
    )
    coverage_stage: PlotCoverageStageFilter | None = Field(
        default=None,
        description=(
            "Estágio de cobertura: 'no_reading', 'bare_soil', 'emergence', "
            "'vegetative' ou 'dense_canopy'."
        ),
    )
    eudr_only: StrictBool = Field(
        default=False,
        description="Quando True, retorna apenas talhões com alerta de desmatamento pós-2020 (EUDR).",
    )
    search: OptionalCleanStr = Field(
        default=None,
        description="Busca opcional por nome do talhão, cultura, safra ou nome da fazenda.",
    )
    limit: ToolLimitInt | None = Field(
        default=None,
        description="Quantidade máxima de talhões retornados (respeita o teto do runtime).",
    )


class GeomonitoringFarmAnalysisInput(StrictToolInput):
    """Input schema for area-weighted farm analytics, outlier benchmarks, and NDVI trend."""

    farm_id: PositiveStrictInt = Field(
        ...,
        description="ID inteiro positivo da fazenda a analisar.",
    )


class GeomonitoringPlotTemporalInput(StrictToolInput):
    """Input schema for 6-index temporal phenology, skewness, and SAR cloud fallback."""

    plot_id: PositiveStrictInt = Field(
        ...,
        description="ID inteiro positivo do talhão.",
    )
    lookback_days: LookbackDaysInt = Field(
        default=180,
        description="Janela temporal em dias (entre 14 e 730; padrão 180).",
    )


class GeomonitoringPlotSeasonsInput(StrictToolInput):
    """Input schema for multi-season crop comparison and day-of-season benchmark."""

    plot_id: PositiveStrictInt = Field(
        ...,
        description="ID inteiro positivo do talhão.",
    )
    seasons_back: SeasonsBackInt = Field(
        default=5,
        description="Quantidade de safras para comparação histórica (entre 1 e 10; padrão 5).",
    )


class GeomonitoringPlotComplianceInput(StrictToolInput):
    """Input schema for socio-environmental overlap dossier and MapBiomas EUDR history."""

    plot_id: PositiveStrictInt = Field(
        ...,
        description="ID inteiro positivo do talhão.",
    )
