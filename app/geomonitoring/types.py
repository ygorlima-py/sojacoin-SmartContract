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
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from django.contrib.gis.geos import MultiPolygon
from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser

    from companies.models import Company, CompanyMembership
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
