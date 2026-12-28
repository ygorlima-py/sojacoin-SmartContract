"""Typed contracts (internal dataclasses and external Pydantic schemas) for geomonitoring.

Convention:
- Internal domain inputs/outputs (especially those holding GeoDjango `MultiPolygon`
  or `Decimal` values passed between services and views) use frozen `@dataclass`
  hierarchies.
- Untrusted external JSON payloads (Leaflet GeoJSON input, future gov/WFS APIs,
  Earth Engine NDVI responses, and AI audit inputs) use Pydantic `BaseModel`
  hierarchies for schema validation.
"""

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from django.contrib.gis.geos import MultiPolygon
from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser

    from companies.models import Company, CompanyMembership
    from geomonitoring.models import (
        ComplianceCheck,
        FarmProperty,
        FieldPlot,
        PlotLandUseHistory,
        PlotOpticalObservation,
        PlotSarObservation,
    )
    from participants.models import Participant


# ---------------------------------------------------------------------------
# Internal domain dataclasses (services <-> views / tasks)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BasePolygonPayload:
    """Base contract for any normalized 2D WGS84 MultiPolygon with calculated area."""

    geom: MultiPolygon
    area_ha: Decimal


@dataclass(frozen=True, slots=True)
class ParsedFieldPlot(BasePolygonPayload):
    """Single agricultural field plot extracted from an uploaded geo file or GeoJSON."""

    index: int
    suggested_name: str = ""
    attributes: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class GeoImportResult:
    """Structured result returned by geospatial file and GeoJSON parsers."""

    source_format: str
    filename: str
    plots: tuple[ParsedFieldPlot, ...]

    @property
    def plot_count(self) -> int:
        """Return the total number of polygon plots extracted."""
        return len(self.plots)

    @property
    def is_batch(self) -> bool:
        """Return True when more than one plot was extracted from the same input."""
        return len(self.plots) > 1

    @property
    def total_area_ha(self) -> Decimal:
        """Return the summed area in hectares across all extracted plots."""
        return sum((plot.area_ha for plot in self.plots), start=Decimal("0.0000"))


@dataclass(frozen=True, slots=True)
class MonitoringActorContext:
    """Authorized execution context resolved for standalone or ERP geomonitoring actions."""

    user: "AbstractBaseUser"
    company: "Company | None" = None
    membership: "CompanyMembership | None" = None
    participant: "Participant | None" = None
    can_manage: bool = False

    @property
    def is_erp_mode(self) -> bool:
        """Return True when acting inside a company/ERP workspace."""
        return self.company is not None


@dataclass(frozen=True, slots=True)
class FarmPropertyInput:
    """Validated input contract for creating or updating a `FarmProperty`."""

    name: str
    producer_name: str = ""
    state_registration: str = ""
    car_code: str = ""
    car_status: str = "not_informed"
    municipality: str = ""
    state_uf: str = ""
    latitude: float | Decimal | None = None
    longitude: float | Decimal | None = None


@dataclass(frozen=True, slots=True)
class FarmDeletionResult:
    """Structured summary returned after deleting a `FarmProperty`."""

    farm_id: int
    farm_name: str
    unlinked_plot_count: int = 0


@dataclass(frozen=True, slots=True)
class PlotCreationResult:
    """Structured output returned after persisting one or more `FieldPlot` records."""

    plots: tuple["FieldPlot", ...]
    source_format: str
    total_area_ha: Decimal
    compliance_checks: tuple["ComplianceCheck", ...] = ()

    @property
    def created_count(self) -> int:
        """Return the number of `FieldPlot` rows created."""
        return len(self.plots)

    @property
    def is_batch(self) -> bool:
        """Return True when multiple plots were created in a single operation."""
        return len(self.plots) > 1

    @property
    def clean_count(self) -> int:
        """Return how many created plots passed socio-environmental checks cleanly."""
        return sum(1 for check in self.compliance_checks if check.status == "clean")

    @property
    def warning_count(self) -> int:
        """Return how many created plots triggered socio-environmental warnings."""
        return sum(1 for check in self.compliance_checks if check.status == "warning")

    @property
    def blocked_count(self) -> int:
        """Return how many created plots triggered socio-environmental blocks."""
        return sum(1 for check in self.compliance_checks if check.status == "blocked")


@dataclass(frozen=True, slots=True)
class FarmPlotSummaryRow:
    """Pair a `FieldPlot` with its latest compliance, optical NDVI, and EUDR snapshots."""

    plot: "FieldPlot"
    latest_check: "ComplianceCheck | None" = None
    latest_ndvi: Decimal | None = None
    latest_ndvi_date: date | None = None
    eudr_alert: bool = False


@dataclass(frozen=True, slots=True)
class FarmSummaryRow:
    """Aggregated farm row presented in company dashboards and participant cards."""

    farm: "FarmProperty"
    plot_count: int
    total_area_ha: Decimal
    compliance_status: str = ""
    checked_plot_count: int = 0
    clean_plot_count: int = 0
    warning_plot_count: int = 0
    blocked_plot_count: int = 0


@dataclass(frozen=True, slots=True)
class ErpMonitoringDashboardData:
    """Aggregated read model for the company geomonitoring farms table screen."""

    actor_context: MonitoringActorContext
    farms: tuple[FarmSummaryRow, ...]
    total_farms: int
    total_plots: int
    total_area_ha: Decimal
    active_monitoring_plots: int
    search_query: str = ""
    selected_participant_id: int | None = None
    blocked_plots: int = 0
    warning_plots: int = 0
    clean_plots: int = 0
    unchecked_plots: int = 0


@dataclass(frozen=True, slots=True)
class FarmAttentionRow:
    """One prioritized plot entry displayed in the farm attention queue."""

    plot_id: int
    plot_name: str
    area_ha: Decimal
    alert_level: str
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FarmCoverageBucket:
    """Area and plot count aggregated into one canonical coverage stage."""

    stage: str
    label: str
    plot_count: int
    area_ha: Decimal
    pct_of_total: Decimal


@dataclass(frozen=True, slots=True)
class FarmInsightSummary:
    """Farm-level totals aggregated from precomputed `PlotInsight` rows."""

    insights_ready_count: int
    total_plots_count: int
    latest_optical_date: date | None = None
    attention_rows: tuple[FarmAttentionRow, ...] = ()
    attention_total_count: int = 0
    coverage_buckets: tuple[FarmCoverageBucket, ...] = ()
    compliance_clean_ha: Decimal = Decimal("0.00")
    compliance_warning_ha: Decimal = Decimal("0.00")
    compliance_blocked_ha: Decimal = Decimal("0.00")
    compliance_unchecked_ha: Decimal = Decimal("0.00")
    land_use_year: int | None = None
    land_use_soy_pct: Decimal | None = None
    land_use_other_crops_pct: Decimal | None = None
    land_use_pasture_pct: Decimal | None = None
    land_use_native_veg_pct: Decimal | None = None
    eudr_alert_plots: int = 0


@dataclass(frozen=True, slots=True)
class ErpFarmDetailData:
    """Read model for one company `FarmProperty` and its `FieldPlot`s."""

    actor_context: MonitoringActorContext
    farm: "FarmProperty"
    plots: tuple["FieldPlot", ...]
    total_area_ha: Decimal
    active_monitoring_plots: int
    plots_geojson: dict[str, Any]
    farm_point_geojson: dict[str, Any] | None
    plot_rows: tuple[FarmPlotSummaryRow, ...] = ()
    insight_summary: FarmInsightSummary | None = None
    farm_vigor_chart_payload: dict[str, Any] = field(default_factory=dict)
    compare_plot_id: int | None = None


@dataclass(frozen=True, slots=True)
class ActiveSeasonJob:
    """Tracks an in-flight or recently completed multi-season Celery job for a plot."""

    task_id: str
    company_id: int | None
    seasons_back: int
    season_start: str
    season_end: str
    status: str = "PENDING"
    error: str = ""


@dataclass(frozen=True, slots=True)
class ErpPlotDetailData:
    """Read model for one company `FieldPlot` detail screen."""

    actor_context: MonitoringActorContext
    plot: "FieldPlot"
    plot_geojson: dict[str, Any]
    latest_compliance_check: "ComplianceCheck | None"
    compliance_history: tuple["ComplianceCheck", ...]
    ndvi_observation_count: int
    overlaps_geojson: dict[str, Any] = field(
        default_factory=lambda: {"type": "FeatureCollection", "features": []}
    )
    latest_optical: "PlotOpticalObservation | None" = None
    latest_sar: "PlotSarObservation | None" = None
    optical_cloud_since: date | None = None
    optical_observations: tuple["PlotOpticalObservation", ...] = ()
    sar_observations: tuple["PlotSarObservation", ...] = ()
    land_use_history: tuple["PlotLandUseHistory", ...] = ()
    eudr_native_veg_pct_post_2020: Decimal | None = None
    eudr_has_alert: bool = False
    vigor_stage_label: str = ""
    heterogeneity_alert: bool = False
    optical_chart_payload: dict[str, Any] = field(default_factory=dict)
    sar_chart_payload: dict[str, Any] = field(default_factory=dict)
    land_use_rows: tuple[dict[str, Any], ...] = ()
    active_season_job: ActiveSeasonJob | None = None
    saved_season_cycles: int | None = None
    saved_season_start: str = "09-01"
    saved_season_end: str = "04-30"
    initial_season_comparison_payload: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# External payload schemas (Pydantic with inheritance)
# ---------------------------------------------------------------------------


class GeomonitoringExternalSchema(BaseModel):
    """Base Pydantic schema for external geospatial JSON payloads (RFC 7946 compatible)."""

    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)


class ExternalGeoJSONGeometry(GeomonitoringExternalSchema):
    """Pydantic schema validating the structural shape of a GeoJSON geometry object."""

    type: str = Field(min_length=1)
    coordinates: list[Any] | None = None
    geometries: list["ExternalGeoJSONGeometry"] | None = None

    @model_validator(mode="after")
    def validate_geometry_members(self) -> "ExternalGeoJSONGeometry":
        """Ensure GeometryCollection uses `geometries` and standard geometries use `coordinates`."""
        if self.type == "GeometryCollection":
            if not self.geometries:
                raise ValueError("GeometryCollection precisa conter ao menos uma geometria.")
        elif self.coordinates is None:
            raise ValueError(f"Geometria GeoJSON do tipo '{self.type}' precisa conter 'coordinates'.")
        return self


class ExternalGeoJSONFeature(GeomonitoringExternalSchema):
    """Pydantic schema for a single GeoJSON Feature."""

    type: Literal["Feature"]
    geometry: ExternalGeoJSONGeometry | None
    properties: dict[str, Any] | None = None


class ExternalGeoJSONFeatureCollection(GeomonitoringExternalSchema):
    """Pydantic schema for a GeoJSON FeatureCollection containing one or more Features."""

    type: Literal["FeatureCollection"]
    features: list[ExternalGeoJSONFeature] = Field(min_length=1)


class ExternalWfsFeatureSchema(ExternalGeoJSONFeature):
    """Pydantic schema for a WFS GeoJSON Feature returned by public Brazilian GeoServers."""

    id: str | int | None = None


class ExternalWfsFeatureCollectionSchema(GeomonitoringExternalSchema):
    """Pydantic schema for a WFS GetFeature GeoJSON response (empty feature lists allowed)."""

    type: Literal["FeatureCollection"]
    features: list[ExternalWfsFeatureSchema] = Field(default_factory=list)
    totalFeatures: int | str | None = None
    numberMatched: int | str | None = None
    numberReturned: int | str | None = None


@dataclass(frozen=True, slots=True)
class GeoClientConfig:
    """Transport, timeout, retry, and pagination configuration for external geo clients."""

    base_url: str
    timeout_seconds: float = 30.0
    max_retries: int = 3
    backoff_base_seconds: float = 0.5
    backoff_max_seconds: float = 8.0
    page_size: int = 500
    max_pages: int = 100
    verify_ssl: bool = True
    allow_legacy_tls: bool = False
    default_headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class GeoLayerQuery:
    """Filter parameters passed when fetching reference polygons from a public geo layer."""

    state_uf: str | None = None
    bbox: tuple[float, float, float, float] | None = None
    limit: int | None = None
    start_index: int = 0


@dataclass(frozen=True, slots=True)
class NormalizedReferencePolygon:
    """Clean internal record produced by geo layer clients for persistence in PostGIS."""

    layer: str
    external_id: str
    name: str
    state_uf: str
    reference_date: date | None
    geom: MultiPolygon
    attributes_json: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class GeoLayerSyncResult:
    """Summary of one synchronized reference layer (or one state slice) in PostGIS."""

    layer: str
    fetched_count: int
    created_count: int
    updated_count: int
    deactivated_count: int = 0
    state_uf: str = ""


@dataclass(frozen=True, slots=True)
class GeoLayerBatchProgress:
    """Live progress snapshot emitted after each persisted 500-record sync batch."""

    layer: str
    state_uf: str
    batch_number: int
    batch_fetched: int
    batch_created: int
    batch_updated: int
    total_fetched: int
    total_created: int
    total_updated: int
    next_start_index: int | None = None


@dataclass(frozen=True, slots=True)
class GeoLayerSyncFailure:
    """Structured error entry captured when one layer fails during a batch sync."""

    layer: str
    error_code: str
    message: str
    state_uf: str = ""


@dataclass(frozen=True, slots=True)
class GeoLayerBatchSyncResult:
    """Aggregated outcome returned by `sync_all_reference_layers` for Celery cron jobs."""

    results: tuple[GeoLayerSyncResult, ...] = ()
    failures: tuple[GeoLayerSyncFailure, ...] = ()
    skipped_layers: tuple[str, ...] = ()

    @property
    def total_created(self) -> int:
        """Return total newly created polygons across all succeeded layers."""
        return sum(item.created_count for item in self.results)

    @property
    def total_updated(self) -> int:
        """Return total updated polygons across all succeeded layers."""
        return sum(item.updated_count for item in self.results)

    @property
    def total_deactivated(self) -> int:
        """Return total deactivated polygons across all succeeded layers."""
        return sum(item.deactivated_count for item in self.results)

    @property
    def has_failures(self) -> bool:
        """Return True if at least one layer reported an error during the batch."""
        return bool(self.failures)


@dataclass(frozen=True, slots=True)
class ComplianceLayerHit:
    """Single active reference polygon intersecting the checked plot geometry."""

    reference_id: int
    layer: str
    external_id: str
    name: str
    state_uf: str
    reference_date: str | None
    overlap_ha: Decimal


@dataclass(frozen=True, slots=True)
class ComplianceCheckResult:
    """Structured outcome returned by `services/compliance.py`."""

    compliance_check: "ComplianceCheck | None"
    status: str
    checked_area_ha: Decimal
    ibama_overlap_ha: Decimal
    prodes_overlap_ha: Decimal
    indigenous_overlap_ha: Decimal
    conservation_overlap_ha: Decimal
    car_overlap_ha: Decimal
    hits: tuple[ComplianceLayerHit, ...]
    reasons: tuple[str, ...]

    @property
    def is_clean(self) -> bool:
        """Return True when no blocker or warning overlap was detected."""
        return self.status == "clean"


@dataclass(frozen=True, slots=True)
class SatelliteSyncSummary:
    """Counters returned by batch or single-plot satellite sync operations."""

    optical_saved: int = 0
    sar_saved: int = 0
    land_use_saved: int = 0


@dataclass(frozen=True, slots=True)
class ScheduledCollectionResult:
    """Aggregated counters returned by `run_scheduled_satellite_collection`."""

    plots_processed: int = 0
    optical_saved: int = 0
    sar_saved: int = 0
    land_use_saved: int = 0
    failed_batches: int = 0


_SEASON_LEAP_YEAR = 2024


def _parse_season_month_day(raw: str) -> tuple[int, int]:
    """Parse an `MM-DD` string into a validated `(month, day)` tuple."""
    try:
        month_raw, day_raw = raw.strip().split("-")
        month, day = int(month_raw), int(day_raw)
        date(_SEASON_LEAP_YEAR, month, day)
    except ValueError as exc:
        raise ValueError(f"Invalid season boundary '{raw}'. Expected MM-DD.") from exc
    return month, day


@dataclass(frozen=True, slots=True)
class SeasonWindowConfig:
    """Configurable seasonal boundaries expressed as month/day pairs.

    When the end boundary is earlier in the calendar than the start boundary
    (e.g. Sep 1 -> Apr 30), the season crosses into the following year.
    """

    start_month: int = 9
    start_day: int = 1
    end_month: int = 4
    end_day: int = 30

    def __post_init__(self) -> None:
        for month, day in (
            (self.start_month, self.start_day),
            (self.end_month, self.end_day),
        ):
            try:
                date(_SEASON_LEAP_YEAR, month, day)
            except ValueError as exc:
                raise ValueError(f"Invalid season boundary {month:02d}-{day:02d}.") from exc

    @property
    def crosses_year(self) -> bool:
        """Return True when the season ends in the calendar year after it starts."""
        return (self.end_month, self.end_day) < (self.start_month, self.start_day)

    @classmethod
    def from_strings(cls, start: str, end: str) -> "SeasonWindowConfig":
        """Create a config from `MM-DD` boundary strings."""
        start_month, start_day = _parse_season_month_day(start)
        end_month, end_day = _parse_season_month_day(end)
        return cls(start_month, start_day, end_month, end_day)

    @classmethod
    def from_settings(cls) -> "SeasonWindowConfig":
        """Create a config from `GEOMONITORING_SEASON_START` / `GEOMONITORING_SEASON_END`."""
        from django.conf import settings

        return cls.from_strings(
            getattr(settings, "GEOMONITORING_SEASON_START", "09-01"),
            getattr(settings, "GEOMONITORING_SEASON_END", "04-30"),
        )


@dataclass(frozen=True, slots=True)
class SeasonRange:
    """One concrete season interval (already clipped to the reference date)."""

    label: str
    start_date: date
    end_date: date


@dataclass(slots=True)
class SeasonCurve:
    """Stored optical observations and summary KPIs for one season."""

    season: SeasonRange
    observations: list["PlotOpticalObservation"] = field(default_factory=list)
    peak_ndvi: Decimal | None = None
    peak_ndvi_date: date | None = None
    mean_ndvi: Decimal | None = None
    usable_observations: int = 0


@dataclass(slots=True)
class SeasonComparisonResult:
    """Outcome of `compare_previous_seasons` for one plot."""

    plot_id: int
    seasons: list[SeasonCurve] = field(default_factory=list)
    windows_total: int = 0
    windows_fetched: int = 0
    windows_cached: int = 0
    windows_failed: int = 0


# ---------------------------------------------------------------------------
# PlotInsight pure calculation contracts
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class InsightThresholds:
    """Configurable thresholds guarding farm/plot alerts against false positives."""

    bare_soil_max_ndvi: Decimal = Decimal("0.25")
    emergence_max_ndvi: Decimal = Decimal("0.45")
    vegetative_max_ndvi: Decimal = Decimal("0.70")
    canopy_min_ndvi_for_ndmi: Decimal = Decimal("0.55")
    active_min_ndvi_for_uniformity: Decimal = Decimal("0.35")
    ndvi_std_dev_alert: Decimal = Decimal("0.12")
    ndvi_spread_alert: Decimal = Decimal("0.28")
    ndmi_min_peers: int = 3
    ndmi_min_delta: Decimal = Decimal("0.10")
    ndmi_z_threshold: Decimal = Decimal("2.0")
    stale_optical_days: int = 30
    missing_optical_grace_days: int = 14

    @classmethod
    def from_settings(cls) -> "InsightThresholds":
        """Build thresholds using Django settings overrides when configured."""
        from django.conf import settings

        return cls(
            stale_optical_days=int(getattr(settings, "GEOMONITORING_INSIGHT_STALE_DAYS", 30)),
            ndmi_min_peers=int(getattr(settings, "GEOMONITORING_INSIGHT_NDMI_MIN_PEERS", 3)),
        )


@dataclass(frozen=True, slots=True)
class OpticalSummaryInput:
    """Pure value representation of a plot's latest valid Sentinel-2 reading."""

    observed_at: date | None = None
    ndvi_mean: Decimal | None = None
    ndre_mean: Decimal | None = None
    ndmi_mean: Decimal | None = None
    bsi_mean: Decimal | None = None
    ndvi_std_dev: Decimal | None = None
    ndvi_p10: Decimal | None = None
    ndvi_p90: Decimal | None = None
    valid_pixel_pct: Decimal | None = None


@dataclass(frozen=True, slots=True)
class LandUseSummaryInput:
    """Pure value representation of the latest MapBiomas annual record for a plot."""

    year: int | None = None
    native_veg_pct: Decimal | None = None
    agriculture_pct: Decimal | None = None
    pasture_pct: Decimal | None = None
    other_pct: Decimal | None = None
    class_breakdown_json: dict[str, Any] = field(default_factory=dict)
    post_2020_native_veg_loss_pct: Decimal | None = None
    eudr_conversion_alert: bool = False


@dataclass(frozen=True, slots=True)
class LandUseBreakdown:
    """Normalized land-use percentages separating Soy (code 39) from other crops."""

    year: int | None = None
    soy_pct: Decimal | None = None
    other_crops_pct: Decimal | None = None
    pasture_pct: Decimal | None = None
    native_veg_pct: Decimal | None = None
    other_pct: Decimal | None = None
    post_2020_loss_pct: Decimal | None = None
    eudr_alert: bool = False


@dataclass(frozen=True, slots=True)
class NdmiPeerBaseline:
    """Robust farm-level NDMI reference computed across dense-canopy peer plots."""

    peer_count: int
    median_ndmi: Decimal
    mad_sigma: Decimal
    threshold: Decimal


@dataclass(frozen=True, slots=True)
class PlotAlertReason:
    """Structured alert explanation displayed to farm managers and technicians."""

    code: str
    level: str
    message: str

    def to_dict(self) -> dict[str, str]:
        """Serialize alert reason into a JSON-compatible dictionary."""
        return {"code": self.code, "level": self.level, "message": self.message}


@dataclass(frozen=True, slots=True)
class PlotInsightComputationInput:
    """All raw per-plot inputs required to compute a `PlotInsight` snapshot."""

    plot_id: int
    is_monitoring_active: bool = True
    created_date: date | None = None
    optical: OpticalSummaryInput | None = None
    compliance_status: str = ""
    land_use: LandUseSummaryInput | None = None


@dataclass(frozen=True, slots=True)
class PlotInsightValues:
    """Computed snapshot ready to persist on `PlotInsight`."""

    plot_id: int
    coverage_stage: str
    latest_observed_at: date | None
    days_since_optical: int | None
    latest_ndvi: Decimal | None
    latest_ndre: Decimal | None
    latest_ndmi: Decimal | None
    latest_bsi: Decimal | None
    ndvi_std_dev: Decimal | None
    ndvi_spread: Decimal | None
    compliance_status: str
    eudr_alert: bool
    land_use_year: int | None
    soy_pct: Decimal | None
    other_crops_pct: Decimal | None
    pasture_pct: Decimal | None
    native_veg_pct: Decimal | None
    other_land_use_pct: Decimal | None
    alert_level: str
    alert_codes: tuple[str, ...]
    alert_reasons: tuple[PlotAlertReason, ...]
    computed_at: datetime


# ---------------------------------------------------------------------------
# Pure agronomic & temporal analytics contracts (service -> view / agent)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class IndexSpatialDistribution:
    """Spatial spread and p10/p50/p90 skewness for one optical index."""

    index: str
    mean: Decimal | None
    std_dev: Decimal | None
    p10: Decimal | None
    p50: Decimal | None
    p90: Decimal | None
    spread: Decimal | None
    upper_tail: Decimal | None
    lower_tail: Decimal | None
    skew_direction: str
    is_heterogeneous: bool


@dataclass(frozen=True, slots=True)
class MultiIndexCrossSignal:
    """Agronomic cross-index interpretation grounded in persisted Sentinel-2 indices."""

    code: str
    severity: Literal["info", "warning", "critical"]
    label: str
    evidence: str


@dataclass(frozen=True, slots=True)
class PlotPhenologyMetrics:
    """Phenological milestones, cumulative AUC, cloud gaps, and deltas for a plot."""

    total_points: int
    reliable_points: int
    latest_reliable_date: date | None
    optical_cloud_since: date | None
    days_since_optical: int | None
    is_cloud_blind: bool
    sos_date: date | None
    green_up_rate_per_week: Decimal | None
    pos_date: date | None
    peak_ndvi: Decimal | None
    peak_evi: Decimal | None
    peak_ndre: Decimal | None
    eos_date: date | None
    ndvi_auc: Decimal | None
    evi_auc: Decimal | None
    ndvi_delta_14d: Decimal | None
    ndvi_delta_30d: Decimal | None
    ndvi_delta_60d: Decimal | None
    ndre_delta_14d: Decimal | None
    evi_delta_14d: Decimal | None
    ndmi_delta_14d: Decimal | None
    bsi_delta_14d: Decimal | None
    nbr_delta_14d: Decimal | None
    trajectory_label: str


@dataclass(frozen=True, slots=True)
class SarCloudGapSignal:
    """Same-orbit Sentinel-1 SAR summary used especially during optical cloud gaps."""

    orbit_pass: str | None
    relative_orbit_number: int | None
    observations_in_track: int
    baseline_observed_at: date | None
    latest_observed_at: date | None
    days_since_sar: int | None
    latest_dp_rvi: Decimal | None
    latest_vh_db: Decimal | None
    latest_vv_db: Decimal | None
    latest_vh_vv_diff_db: Decimal | None
    dp_rvi_delta: Decimal | None
    vh_db_delta: Decimal | None
    recent_dp_rvi_delta: Decimal | None
    recent_vh_db_delta: Decimal | None
    signal_code: str
    note: str


@dataclass(frozen=True, slots=True)
class OpticalTimelineAnchor:
    """One downsampled reliable optical composite anchor for compact context."""

    observed_at: date
    valid_pixel_pct: Decimal | None
    ndvi: Decimal | None
    ndre: Decimal | None
    evi: Decimal | None
    ndmi: Decimal | None
    bsi: Decimal | None
    nbr: Decimal | None


@dataclass(frozen=True, slots=True)
class PlotTemporalAnalysis:
    """Integrated optical, spatial skew, phenology, cross-signal, and SAR digest."""

    plot_id: int
    coverage_stage: str
    coverage_stage_label: str
    latest_reliable_date: date | None
    latest_snapshot: dict[str, Decimal | None]
    spatial_skew: tuple[IndexSpatialDistribution, ...]
    cross_signals: tuple[MultiIndexCrossSignal, ...]
    phenology: PlotPhenologyMetrics
    sar_signal: SarCloudGapSignal
    timeline_anchors: tuple[OpticalTimelineAnchor, ...]


@dataclass(frozen=True, slots=True)
class SeasonIndexSummary:
    """Per-season multi-index summary computed from cached `season_history` rows."""

    season_label: str
    start_date: date
    end_date: date
    total_observations: int
    usable_observations: int
    peak_ndvi: Decimal | None
    peak_ndvi_date: date | None
    peak_evi: Decimal | None
    peak_evi_date: date | None
    peak_ndre: Decimal | None
    peak_ndre_date: date | None
    mean_ndvi: Decimal | None
    mean_ndre: Decimal | None
    mean_ndmi: Decimal | None
    ndvi_auc: Decimal | None
    evi_auc: Decimal | None
    sos_date: date | None
    eos_date: date | None
    active_cycle_days: int | None


@dataclass(frozen=True, slots=True)
class DayOfSeasonBenchmark:
    """Current season compared at matching `day_of_season` (±tolerance) vs history."""

    current_season_label: str | None
    current_date: date | None
    day_of_season: int | None
    window_tolerance_days: int
    matched_historical_seasons: int
    ndvi_current: Decimal | None
    ndvi_hist_median: Decimal | None
    ndvi_delta: Decimal | None
    evi_current: Decimal | None
    evi_hist_median: Decimal | None
    evi_delta: Decimal | None
    ndre_current: Decimal | None
    ndre_hist_median: Decimal | None
    ndre_delta: Decimal | None
    ndmi_current: Decimal | None
    ndmi_hist_median: Decimal | None
    ndmi_delta: Decimal | None
    bsi_current: Decimal | None
    bsi_hist_median: Decimal | None
    bsi_delta: Decimal | None
    auc_ndvi_current: Decimal | None
    auc_ndvi_hist_median: Decimal | None
    auc_ndvi_delta: Decimal | None
    status_label: str


@dataclass(frozen=True, slots=True)
class PlotSeasonAnalytics:
    """Multi-season summaries plus `day_of_season` anomaly alignment."""

    plot_id: int
    season_summaries: tuple[SeasonIndexSummary, ...]
    day_of_season_benchmark: DayOfSeasonBenchmark


@dataclass(frozen=True, slots=True)
class LandUseYearPoint:
    """Annual MapBiomas land-use summary point."""

    year: int
    soy_pct: Decimal
    other_crops_pct: Decimal
    pasture_pct: Decimal
    native_veg_pct: Decimal
    other_pct: Decimal
    eudr_conversion_alert: bool


@dataclass(frozen=True, slots=True)
class LandUseTrajectory:
    """Multi-year MapBiomas trajectory classification and EUDR baseline audit."""

    trajectory_code: str
    conversion_year: int | None
    native_veg_pct_2020: Decimal | None
    post_2020_native_veg_loss_pct: Decimal | None
    eudr_conversion_alert: bool
    latest_year: int | None
    years: tuple[LandUseYearPoint, ...]


@dataclass(frozen=True, slots=True)
class ComplianceHitSummary:
    """Compact overlapping reference polygon metadata (zero GeoJSON)."""

    layer: str
    external_id: str
    name: str
    state_uf: str
    reference_date: str | None
    overlap_ha: Decimal


@dataclass(frozen=True, slots=True)
class ComplianceStatusTransition:
    """Collapsed chronological status transition entry across compliance checks."""

    checked_at: date
    status: str
    status_label: str
    origin: str


@dataclass(frozen=True, slots=True)
class PlotComplianceDossier:
    """Summarized socio-environmental compliance + MapBiomas trajectory dossier."""

    plot_id: int
    plot_area_ha: Decimal
    latest_status: str | None
    latest_status_label: str | None
    latest_checked_at: date | None
    latest_origin: str | None
    checked_area_ha: Decimal | None
    overlaps_ha: dict[str, Decimal]
    overlaps_pct: dict[str, Decimal]
    reasons: tuple[str, ...]
    hits: tuple[ComplianceHitSummary, ...]
    hits_total_count: int
    status_history: tuple[ComplianceStatusTransition, ...]
    land_use_trajectory: LandUseTrajectory


@dataclass(frozen=True, slots=True)
class FarmPeerOutlier:
    """One plot deviating strongly from its intra-farm peer median."""

    plot_id: int
    plot_name: str
    area_ha: Decimal
    value: Decimal
    delta_from_median: Decimal
    direction: Literal["low", "high"]


@dataclass(frozen=True, slots=True)
class FarmIndexPeerBenchmark:
    """Intra-farm median/MAD distribution and flagged outlier plots for one index."""

    index: str
    peer_group_stage: str
    peer_count: int
    median: Decimal
    mad: Decimal
    low_outliers: tuple[FarmPeerOutlier, ...]
    high_outliers: tuple[FarmPeerOutlier, ...]


@dataclass(frozen=True, slots=True)
class FarmNdviTrendPoint:
    """Area-weighted farm-level NDVI anchor at one observation week."""

    observed_at: date
    weighted_ndvi: Decimal
    plots_covered: int
    area_covered_ha: Decimal


@dataclass(frozen=True, slots=True)
class FarmAnalyticsSummary:
    """Area-weighted multi-plot farm intelligence & intra-farm peer benchmarks."""

    insight_summary: FarmInsightSummary
    total_area_ha: Decimal
    peer_benchmarks: tuple[FarmIndexPeerBenchmark, ...]
    ndvi_trend: tuple[FarmNdviTrendPoint, ...]


# ---------------------------------------------------------------------------
# Re-exported earth-observation provider contracts (decoupled from ORM)
# ---------------------------------------------------------------------------

from integrations.satellite_types import (  # noqa: E402, F401
    IndexSummaryStats,
    LandUseYearPayload,
    OpticalObservationPayload,
    PlotLandUseHistoryPayload,
    SarObservationPayload,
    SatelliteDateRange,
    SatellitePlotTarget,
    SatelliteProvider,
    SatelliteProviderConfig,
)
