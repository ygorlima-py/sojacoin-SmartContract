"""Typed contracts, schemas, exceptions, and provider Protocol for satellite integrations.

Kept strictly independent of Django ORM models so `app/integrations/` stays
reusable across standalone monitoring, company ERP workspaces, and CLI tasks.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

QUANT_4 = Decimal("0.0001")
QUANT_2 = Decimal("0.01")


def quantize_decimal(value: float | Decimal | None, quant: Decimal = QUANT_4) -> Decimal | None:
    """Convert a numeric value to a quantized Decimal or return None."""
    if value is None:
        return None
    return Decimal(str(value)).quantize(quant, rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------------------
# Integration exceptions
# ---------------------------------------------------------------------------


class SatelliteIntegrationError(Exception):
    """Base exception raised by satellite/earth-observation connectors."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "satellite_integration_error",
        provider: str = "",
    ) -> None:
        self.message = message
        self.code = code
        self.provider = provider
        super().__init__(message)


class SatelliteConfigurationError(SatelliteIntegrationError):
    """Raised when provider credentials, SDK dependencies, or settings are invalid."""

    def __init__(self, message: str, *, provider: str = "") -> None:
        super().__init__(message, code="satellite_not_configured", provider=provider)


class SatelliteUnavailableError(SatelliteIntegrationError):
    """Raised when the remote satellite engine fails, times out, or exceeds quota."""

    def __init__(self, message: str, *, provider: str = "") -> None:
        super().__init__(message, code="satellite_unavailable", provider=provider)


class SatellitePayloadError(SatelliteIntegrationError):
    """Raised when input geometries/windows or remote provider outputs fail validation."""

    def __init__(self, message: str, *, provider: str = "") -> None:
        super().__init__(message, code="satellite_payload_error", provider=provider)


# ---------------------------------------------------------------------------
# Input contracts (frozen dataclasses)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SatelliteProviderConfig:
    """Runtime configuration for satellite and climate data extraction."""

    key_path: str = ""
    service_account_email: str = ""
    project_id: str = ""
    ee_deadline_ms: int = 45_000
    optical_scale_m: int = 20
    sar_scale_m: int = 20
    climate_scale_m: int = 5_500
    land_use_scale_m: int = 30
    cloud_score_band: str = "cs_cdf"
    cloud_score_threshold: float = 0.60
    edge_buffer_m: float = -15.0
    min_buffered_area_ratio: float = 0.25
    mapbiomas_asset_id: str = (
        "projects/mapbiomas-public/assets/brazil/lulc/collection9/"
        "mapbiomas_collection90_integration_v1"
    )
    mapbiomas_collection_label: str = "collection9"
    batch_size: int = 20


@dataclass(frozen=True, slots=True)
class SatelliteDateRange:
    """Inclusive date interval `[start_date, end_date]` queried from a satellite provider."""

    start_date: date
    end_date: date

    def __post_init__(self) -> None:
        if self.start_date > self.end_date:
            raise ValueError("start_date must be less than or equal to end_date.")


@dataclass(frozen=True, slots=True)
class SatellitePlotTarget:
    """Geospatial polygon target sent to a satellite provider."""

    plot_id: str
    geojson_geometry: dict[str, Any]
    edge_buffer_m: float | None = None

    def __post_init__(self) -> None:
        geom_type = self.geojson_geometry.get("type") if isinstance(self.geojson_geometry, dict) else None
        if geom_type not in {"Polygon", "MultiPolygon"}:
            raise ValueError("geojson_geometry must be a GeoJSON Polygon or MultiPolygon.")


@dataclass(frozen=True, slots=True)
class SatelliteFarmPointTarget:
    """Farm-level geographic point target used to fetch regional climate observations."""

    farm_id: str
    latitude: float
    longitude: float
    buffer_radius_m: float = 1_000.0

    def __post_init__(self) -> None:
        if not (-90.0 <= self.latitude <= 90.0) or not (-180.0 <= self.longitude <= 180.0):
            raise ValueError("latitude/longitude must be valid WGS84 coordinates.")


# ---------------------------------------------------------------------------
# Validated external output schemas (Pydantic)
# ---------------------------------------------------------------------------


class SatelliteExternalSchema(BaseModel):
    """Base Pydantic schema for normalized payloads returned by satellite providers."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class IndexSummaryStats(SatelliteExternalSchema):
    """Spatial summary statistics for one vegetation/spectral index inside a plot."""

    mean: Decimal | None = None
    std_dev: Decimal | None = None
    p10: Decimal | None = None
    p50: Decimal | None = None
    p90: Decimal | None = None


class OpticalObservationPayload(SatelliteExternalSchema):
    """Normalized optical multispectral observation (Sentinel-2 + Cloud Score+)."""

    plot_id: str = Field(min_length=1)
    window_start: date
    window_end: date
    acquired_date: date | None = None
    satellite: str = "Sentinel-2"
    source: str = "gee"
    scene_id: str = ""
    total_pixels: int = Field(ge=0, default=0)
    valid_pixels: int = Field(ge=0, default=0)
    valid_pixel_pct: Decimal = Field(ge=Decimal("0"), le=Decimal("100"))
    cloud_score_threshold: Decimal = Field(ge=Decimal("0"), le=Decimal("1"))
    scale_m: int = Field(ge=1)
    buffer_applied_m: Decimal
    ndvi: IndexSummaryStats = Field(default_factory=IndexSummaryStats)
    ndre: IndexSummaryStats = Field(default_factory=IndexSummaryStats)
    evi: IndexSummaryStats = Field(default_factory=IndexSummaryStats)
    ndmi: IndexSummaryStats = Field(default_factory=IndexSummaryStats)
    bsi: IndexSummaryStats = Field(default_factory=IndexSummaryStats)
    nbr: IndexSummaryStats = Field(default_factory=IndexSummaryStats)

    @model_validator(mode="after")
    def validate_pixel_counts(self) -> "OpticalObservationPayload":
        """Ensure valid_pixels does not exceed total_pixels when totals are known."""
        if self.total_pixels > 0 and self.valid_pixels > self.total_pixels:
            self.valid_pixels = self.total_pixels
        return self


class SarObservationPayload(SatelliteExternalSchema):
    """Normalized Sentinel-1 SAR backscatter observation separated by orbital pass."""

    plot_id: str = Field(min_length=1)
    acquired_date: date
    satellite: str = "Sentinel-1"
    source: str = "gee"
    scene_id: str = ""
    orbit_pass: Literal["ASCENDING", "DESCENDING"]
    relative_orbit_number: int | None = None
    valid_pixels: int = Field(ge=0, default=0)
    vv_linear: float | None = None
    vh_linear: float | None = None
    vv_db: Decimal | None = None
    vh_db: Decimal | None = None
    vh_vv_diff_db: Decimal | None = None
    dp_rvi: Decimal | None = None


class LandUseYearPayload(SatelliteExternalSchema):
    """Annual land-use composition extracted from MapBiomas for one year."""

    year: int = Field(ge=1985, le=2100)
    total_area_ha: Decimal = Field(ge=Decimal("0"))
    native_veg_ha: Decimal = Field(ge=Decimal("0"))
    native_veg_pct: Decimal = Field(ge=Decimal("0"), le=Decimal("100"))
    agriculture_pct: Decimal = Field(ge=Decimal("0"), le=Decimal("100"))
    pasture_pct: Decimal = Field(ge=Decimal("0"), le=Decimal("100"))
    other_pct: Decimal = Field(ge=Decimal("0"), le=Decimal("100"))
    class_breakdown_ha: dict[str, float] = Field(default_factory=dict)
    class_breakdown_pct: dict[str, float] = Field(default_factory=dict)


class PlotLandUseHistoryPayload(SatelliteExternalSchema):
    """Multi-year MapBiomas land-use history and EUDR post-2020 conversion summary."""

    plot_id: str = Field(min_length=1)
    collection: str = Field(min_length=1)
    asset_id: str = Field(min_length=1)
    years: list[LandUseYearPayload] = Field(default_factory=list)
    native_veg_pct_2020: Decimal | None = None
    latest_year: int | None = None
    latest_native_veg_pct: Decimal | None = None
    post_2020_native_veg_loss_pct: Decimal | None = None
    eudr_conversion_alert: bool = False


class FarmClimatePayload(SatelliteExternalSchema):
    """Aggregated farm-level rainfall, temperature, and evaporation summary."""

    farm_id: str = Field(min_length=1)
    period_start: date
    period_end: date
    source: str = "gee"
    rain_chirps_mm: Decimal | None = None
    rain_era5_mm: Decimal | None = None
    temp_mean_c: Decimal | None = None
    temp_min_c: Decimal | None = None
    temp_max_c: Decimal | None = None
    evaporation_era5_mm: Decimal | None = None


# ---------------------------------------------------------------------------
# Provider Protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class SatelliteProvider(Protocol):
    """Structural contract implemented by any earth-observation backend (GEE, STAC, mock)."""

    provider_name: str

    def fetch_optical_observations(
        self,
        targets: Sequence[SatellitePlotTarget],
        window: SatelliteDateRange,
        *,
        cloud_score_threshold: float | None = None,
    ) -> list[OpticalObservationPayload]:
        """Fetch optical multispectral metrics for `targets` over `window`."""

    def fetch_sar_observations(
        self,
        targets: Sequence[SatellitePlotTarget],
        window: SatelliteDateRange,
    ) -> list[SarObservationPayload]:
        """Fetch SAR radar backscatter readings separated by orbit pass over `window`."""

    def fetch_land_use_history(
        self,
        targets: Sequence[SatellitePlotTarget],
        *,
        years: Sequence[int] | None = None,
    ) -> list[PlotLandUseHistoryPayload]:
        """Fetch annual land-use history and post-2020 EUDR conversion assessment."""

    def fetch_farm_climate(
        self,
        targets: Sequence[SatelliteFarmPointTarget],
        window: SatelliteDateRange,
    ) -> list[FarmClimatePayload]:
        """Fetch regional rainfall, temperature, and evaporation for farm point targets."""
