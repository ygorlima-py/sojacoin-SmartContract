"""TRACES NT GeoJSON (RFC 7946 / WGS84) and EUDR DDS summary builders.

Implements Level 1 (local export, zero EU API submission) per Regulation (EU)
2023/1115 and the European Commission TRACES NT GeoJSON specification:
https://acceptance.eudr.webcloud.ec.europa.eu/tracesnt/help/eudr-documentation/operator/geojson-description.html

Shared by both ``FarmProperty`` (geomonitoring) and ``TradingContract`` (barter)
exports without creating circular imports across apps.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from django.contrib.gis.geos import GEOSGeometry
from django.utils import timezone

from geomonitoring.models import ComplianceCheck, FarmProperty, FieldPlot, PlotLandUseHistory


EUDR_COMMODITY_SOYBEAN_HS = "1201"
EUDR_CUTOFF_DATE = "2020-12-31"
TRACES_COUNTRY_CODE_BR = "BR"
TRACES_MIN_COORD_DECIMALS = 6
TRACES_POLYGON_REQUIRED_ABOVE_HA = Decimal("4.0000")

# Marker tokens replaced with fixed-precision decimal literals during serialization
# so JSON numbers always keep >= 6 literal decimal places (TRACES validator rule).
_COORD_TOKEN_PREFIX = "__SC_COORD_"
_COORD_TOKEN_SUFFIX = "__"
_COORD_TOKEN_RE = re.compile(r'"__SC_COORD_(-?\d+\.\d+)__"')


@dataclass(frozen=True)
class TracesGeometryResult:
    """Normalized geometry outcome with actionable warnings and blocking errors."""

    geometry: dict[str, Any] | None
    geometry_type: str
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        return self.geometry is not None and not self.errors


@dataclass(frozen=True)
class EudrPlotSummary:
    """Per-plot compliance, land-use, and geometry validation record."""

    farm_id: int
    farm_name: str
    plot_id: int
    plot_name: str
    producer_name: str
    area_ha: float
    geometry_type: str
    exported: bool
    compliance_status: str
    compliance_checked_at: str | None
    ibama_overlap_ha: float
    prodes_overlap_ha: float
    indigenous_overlap_ha: float
    conservation_overlap_ha: float
    car_overlap_ha: float
    eudr_post_2020_alert: bool
    native_veg_pct_2020: float | None
    post_2020_native_veg_loss_pct: float | None
    land_use_year: int | None
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "farm_id": self.farm_id,
            "farm_name": self.farm_name,
            "plot_id": self.plot_id,
            "plot_name": self.plot_name,
            "producer_name": self.producer_name,
            "area_ha": self.area_ha,
            "geometry_type": self.geometry_type,
            "exported": self.exported,
            "compliance_status": self.compliance_status,
            "compliance_checked_at": self.compliance_checked_at,
            "overlaps_ha": {
                "ibama": self.ibama_overlap_ha,
                "prodes": self.prodes_overlap_ha,
                "indigenous_land": self.indigenous_overlap_ha,
                "conservation_unit": self.conservation_overlap_ha,
                "car": self.car_overlap_ha,
            },
            "eudr_post_2020_alert": self.eudr_post_2020_alert,
            "native_veg_pct_2020": self.native_veg_pct_2020,
            "post_2020_native_veg_loss_pct": self.post_2020_native_veg_loss_pct,
            "land_use_year": self.land_use_year,
            "warnings": list(self.warnings),
            "errors": list(self.errors),
        }


@dataclass(frozen=True)
class EudrGeoJsonResult:
    """Bundled TRACES-ready GeoJSON payload and plot-level metadata."""

    geojson: dict[str, Any]
    geojson_bytes: bytes
    plot_summaries: list[EudrPlotSummary]
    warnings: list[str]
    farm_records: list[dict[str, Any]]


def _to_float(value: Decimal | float | int | None, places: int = 4) -> float | None:
    if value is None:
        return None
    return round(float(value), places)


def _ensure_2d_ring(ring: Sequence[Sequence[float]], *, close_ring: bool = True) -> tuple[list[list[float]], bool]:
    """Strip Z/M ordinates, round to 6 decimals, and close polygon rings if needed."""
    cleaned: list[list[float]] = []
    for coord in ring:
        if len(coord) < 2:
            raise ValueError("Coordenada inválida: esperado par [longitude, latitude].")
        lon, lat = float(coord[0]), float(coord[1])
        if not (math.isfinite(lon) and math.isfinite(lat)):
            raise ValueError("Coordenada contém valor não numérico (NaN/Inf).")
        if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
            raise ValueError(f"Coordenada fora dos limites WGS84: [{lon}, {lat}].")
        cleaned.append([round(lon, TRACES_MIN_COORD_DECIMALS), round(lat, TRACES_MIN_COORD_DECIMALS)])

    was_closed = False
    if close_ring and cleaned and cleaned[0] != cleaned[-1]:
        cleaned.append(list(cleaned[0]))
        was_closed = True
    return cleaned, was_closed


def _encode_fixed_decimals(obj: Any) -> Any:
    """Wrap rounded coordinate floats in temporary markers for fixed 6-decimal JSON output."""
    if isinstance(obj, dict):
        result = {}
        for key, value in obj.items():
            if key == "coordinates":
                result[key] = _mark_coords(value)
            else:
                result[key] = _encode_fixed_decimals(value)
        return result
    if isinstance(obj, list):
        return [_encode_fixed_decimals(item) for item in obj]
    return obj


def _mark_coords(node: Any) -> Any:
    if isinstance(node, (list, tuple)):
        if len(node) >= 2 and all(isinstance(v, (int, float)) for v in node[:2]):
            lon = f"{float(node[0]):.{TRACES_MIN_COORD_DECIMALS}f}"
            lat = f"{float(node[1]):.{TRACES_MIN_COORD_DECIMALS}f}"
            return [
                f"{_COORD_TOKEN_PREFIX}{lon}{_COORD_TOKEN_SUFFIX}",
                f"{_COORD_TOKEN_PREFIX}{lat}{_COORD_TOKEN_SUFFIX}",
            ]
        return [_mark_coords(item) for item in node]
    return node


def serialize_traces_geojson(feature_collection: dict[str, Any]) -> bytes:
    """Serialize RFC 7946 GeoJSON ensuring every coordinate has >= 6 decimal digits."""
    marked = _encode_fixed_decimals(feature_collection)
    raw = json.dumps(marked, ensure_ascii=False, indent=2)
    fixed = _COORD_TOKEN_RE.sub(r"\1", raw)
    return (fixed + "\n").encode("utf-8")


def _coerce_to_geos(geom: GEOSGeometry | dict[str, Any] | str) -> GEOSGeometry:
    if isinstance(geom, GEOSGeometry):
        g = geom.clone()
    elif isinstance(geom, dict):
        g = GEOSGeometry(json.dumps(geom), srid=4326)
    elif isinstance(geom, str):
        g = GEOSGeometry(geom, srid=4326)
    else:
        raise ValueError("Geometria em formato não suportado.")
    if g.srid is None:
        g.srid = 4326
    elif g.srid != 4326:
        g.transform(4326)
    return g


def validate_and_normalize_traces_geometry(
    geom: GEOSGeometry | dict[str, Any] | str,
    *,
    area_ha: Decimal | float | None = None,
) -> TracesGeometryResult:
    """Validate and normalize a plot geometry according to TRACES NT EUDR rules.

    Rules enforced:
    - WGS84 (``EPSG:4326``), ``[lon, lat]`` order, 2D only, >= 6 decimals on output.
    - Rejects ``LineString``, ``MultiLineString``, and ``GeometryCollection``.
    - Plots ``> 4 ha`` must use ``Polygon`` or ``MultiPolygon`` (no points).
    - Auto-closes unclosed polygon rings (emitting a warning) and rejects
      self-intersecting or invalid rings.
    - Unwraps single-part ``MultiPolygon`` into ``Polygon`` for cleaner compatibility.
    """
    warnings: list[str] = []
    errors: list[str] = []
    pre_closed_any = False

    if isinstance(geom, dict) and geom.get("type") in {"Polygon", "MultiPolygon"}:
        try:
            coords = geom.get("coordinates") or []
            if geom["type"] == "Polygon":
                fixed_rings = []
                for ring in coords:
                    norm_ring, was_closed = _ensure_2d_ring(ring, close_ring=True)
                    if was_closed:
                        pre_closed_any = True
                    fixed_rings.append(norm_ring)
                geom = {"type": "Polygon", "coordinates": fixed_rings}
            else:
                fixed_polys = []
                for poly in coords:
                    fixed_rings = []
                    for ring in poly:
                        norm_ring, was_closed = _ensure_2d_ring(ring, close_ring=True)
                        if was_closed:
                            pre_closed_any = True
                        fixed_rings.append(norm_ring)
                    fixed_polys.append(fixed_rings)
                geom = {"type": "MultiPolygon", "coordinates": fixed_polys}
        except ValueError as exc:
            return TracesGeometryResult(
                geometry=None,
                geometry_type=str(geom.get("type")),
                errors=[str(exc)],
            )

    try:
        geos = _coerce_to_geos(geom)
    except Exception as exc:
        return TracesGeometryResult(
            geometry=None,
            geometry_type="invalid",
            errors=[f"Não foi possível ler a geometria: {exc}"],
        )

    gtype = geos.geom_type
    area_dec = Decimal(str(area_ha)) if area_ha is not None else None

    if gtype in {"LineString", "MultiLineString", "LinearRing", "GeometryCollection"}:
        return TracesGeometryResult(
            geometry=None,
            geometry_type=gtype,
            errors=[f"Tipo de geometria '{gtype}' não é aceito pelo TRACES NT."],
        )

    if gtype in {"Point", "MultiPoint"}:
        if area_dec is not None and area_dec > TRACES_POLYGON_REQUIRED_ABOVE_HA:
            return TracesGeometryResult(
                geometry=None,
                geometry_type=gtype,
                errors=[
                    f"Áreas acima de 4 ha ({area_dec:.2f} ha) exigem polígono completo "
                    "(Polygon/MultiPolygon) pelas regras da EUDR."
                ],
            )
        parsed = json.loads(geos.geojson)
        try:
            if gtype == "Point":
                lon, lat = parsed["coordinates"][:2]
                ring, _ = _ensure_2d_ring([[lon, lat]], close_ring=False)
                return TracesGeometryResult(
                    geometry={"type": "Point", "coordinates": ring[0]},
                    geometry_type="Point",
                    warnings=warnings,
                )
            pts, _ = _ensure_2d_ring(parsed["coordinates"], close_ring=False)
            return TracesGeometryResult(
                geometry={"type": "MultiPoint", "coordinates": pts},
                geometry_type="MultiPoint",
                warnings=warnings,
            )
        except ValueError as exc:
            return TracesGeometryResult(geometry=None, geometry_type=gtype, errors=[str(exc)])

    if gtype not in {"Polygon", "MultiPolygon"}:
        return TracesGeometryResult(
            geometry=None,
            geometry_type=gtype,
            errors=[f"Tipo de geometria '{gtype}' não é aceito pelo TRACES NT."],
        )

    # Validate polygon topology before normalizing coordinates.
    if not geos.valid:
        reason = geos.valid_reason or "autointerseção ou anel inválido"
        return TracesGeometryResult(
            geometry=None,
            geometry_type=gtype,
            errors=[f"Polígono inválido para o TRACES NT ({reason})."],
        )

    raw_geojson = json.loads(geos.geojson)
    polygons_raw = (
        [raw_geojson["coordinates"]] if gtype == "Polygon" else raw_geojson["coordinates"]
    )

    normalized_polygons: list[list[list[list[float]]]] = []
    auto_closed_any = False
    try:
        for poly in polygons_raw:
            norm_rings: list[list[list[float]]] = []
            for ring in poly:
                norm_ring, was_closed = _ensure_2d_ring(ring, close_ring=True)
                if was_closed:
                    auto_closed_any = True
                if len(norm_ring) < 4:
                    errors.append("Anel de polígono com menos de 4 posições (inválido no RFC 7946).")
                norm_rings.append(norm_ring)
            if norm_rings:
                normalized_polygons.append(norm_rings)
    except ValueError as exc:
        return TracesGeometryResult(geometry=None, geometry_type=gtype, errors=[str(exc)])

    if errors or not normalized_polygons:
        return TracesGeometryResult(
            geometry=None,
            geometry_type=gtype,
            errors=errors or ["Geometria sem polígonos válidos."],
        )

    if auto_closed_any or pre_closed_any:
        warnings.append("Anel de polígono aberto foi fechado automaticamente.")

    if len(normalized_polygons) == 1:
        norm_geom = {"type": "Polygon", "coordinates": normalized_polygons[0]}
        final_type = "Polygon"
    else:
        norm_geom = {"type": "MultiPolygon", "coordinates": normalized_polygons}
        final_type = "MultiPolygon"

    # Re-validate after rounding to 6 decimals (protects against collapsing tiny slivers).
    try:
        rechecked = GEOSGeometry(json.dumps(norm_geom), srid=4326)
        if not rechecked.valid:
            reason = rechecked.valid_reason or "autointerseção após arredondamento"
            return TracesGeometryResult(
                geometry=None,
                geometry_type=final_type,
                errors=[f"Polígono inválido após arredondar para 6 casas decimais ({reason})."],
            )
    except Exception as exc:
        return TracesGeometryResult(
            geometry=None,
            geometry_type=final_type,
            errors=[f"Erro ao validar polígono normalizado: {exc}"],
        )

    return TracesGeometryResult(
        geometry=norm_geom,
        geometry_type=final_type,
        warnings=warnings,
    )


def _resolve_producer_name(farm: FarmProperty, default_producer_name: str = "") -> str:
    if farm.participant_id and farm.participant.name:
        return farm.participant.name.strip()
    if farm.producer_name and farm.producer_name.strip():
        return farm.producer_name.strip()
    if default_producer_name and default_producer_name.strip():
        return default_producer_name.strip()
    return "Não informado"


def _latest_by_plot_id(model: type[ComplianceCheck] | type[PlotLandUseHistory], plot_ids: list[int]) -> dict[int, Any]:
    if not plot_ids:
        return {}
    order = ("field_plot_id", "-created_at") if model is ComplianceCheck else ("field_plot_id", "-year", "-created_at")
    qs = model.objects.filter(field_plot_id__in=plot_ids).order_by(*order)
    latest: dict[int, Any] = {}
    for row in qs:
        if row.field_plot_id not in latest:
            latest[row.field_plot_id] = row
    return latest


def build_traces_geojson(
    farms: Iterable[FarmProperty],
    *,
    default_producer_name: str = "",
) -> EudrGeoJsonResult:
    """Build a TRACES NT RFC 7946 FeatureCollection and plot rollups for the given farms."""
    farm_list = list(farms)
    farm_ids = [farm.pk for farm in farm_list if farm.pk is not None]

    plots_qs = (
        FieldPlot.objects.filter(farm_property_id__in=farm_ids)
        .select_related("farm_property", "farm_property__participant")
        .order_by("farm_property__name", "name", "pk")
    )
    plots_by_farm: dict[int, list[FieldPlot]] = {fid: [] for fid in farm_ids}
    all_plots: list[FieldPlot] = []
    for plot in plots_qs:
        all_plots.append(plot)
        if plot.farm_property_id is not None:
            plots_by_farm.setdefault(plot.farm_property_id, []).append(plot)

    plot_ids = [p.pk for p in all_plots]
    latest_checks = _latest_by_plot_id(ComplianceCheck, plot_ids)
    latest_land_use = _latest_by_plot_id(PlotLandUseHistory, plot_ids)

    features: list[dict[str, Any]] = []
    plot_summaries: list[EudrPlotSummary] = []
    farm_records: list[dict[str, Any]] = []
    warnings: list[str] = []

    for farm in farm_list:
        producer_name = _resolve_producer_name(farm, default_producer_name=default_producer_name)
        farm_plots = plots_by_farm.get(farm.pk, [])
        farm_area_total = Decimal("0")

        if not (farm.car_code or "").strip():
            warnings.append(f"Fazenda '{farm.name}' sem código CAR informado.")
        if not farm_plots:
            warnings.append(f"Fazenda '{farm.name}' não possui talhões mapeados.")

        for plot in farm_plots:
            area_dec = plot.area_ha if plot.area_ha is not None else Decimal("0")
            farm_area_total += area_dec
            area_float = round(float(area_dec), 4)

            geom_result = validate_and_normalize_traces_geometry(plot.geom, area_ha=area_dec)
            check: ComplianceCheck | None = latest_checks.get(plot.pk)
            land_use: PlotLandUseHistory | None = latest_land_use.get(plot.pk)

            plot_warnings = list(geom_result.warnings)
            plot_errors = list(geom_result.errors)

            if check is None:
                comp_status = "unchecked"
                comp_checked_at = None
                plot_warnings.append(f"Talhão '{plot.name}' ({farm.name}) ainda sem verificação socioambiental.")
            else:
                comp_status = check.status
                comp_checked_at = check.created_at.isoformat() if check.created_at else None
                if check.status == ComplianceCheck.Status.BLOCKED:
                    plot_warnings.append(f"Talhão '{plot.name}' ({farm.name}) está bloqueado na verificação socioambiental.")
                elif check.status == ComplianceCheck.Status.WARNING:
                    plot_warnings.append(f"Talhão '{plot.name}' ({farm.name}) possui alertas de atenção socioambiental.")

            eudr_alert = bool(land_use.eudr_conversion_alert) if land_use is not None else False
            if eudr_alert:
                plot_warnings.append(
                    f"Talhão '{plot.name}' ({farm.name}) possui alerta de conversão de vegetação nativa pós-2020 (EUDR)."
                )

            exported = False
            if geom_result.is_valid and geom_result.geometry is not None:
                # Official case-sensitive TRACES NT properties keys only.
                features.append(
                    {
                        "type": "Feature",
                        "properties": {
                            "ProducerCountry": TRACES_COUNTRY_CODE_BR,
                            "ProducerName": producer_name,
                            "ProductionPlace": f"{farm.name} - {plot.name}",
                            "Area": area_float,
                        },
                        "geometry": geom_result.geometry,
                    }
                )
                exported = True
            else:
                for err in plot_errors:
                    warnings.append(f"Talhão '{plot.name}' ({farm.name}) omitido do GeoJSON: {err}")

            warnings.extend(plot_warnings)
            plot_summaries.append(
                EudrPlotSummary(
                    farm_id=farm.pk,
                    farm_name=farm.name,
                    plot_id=plot.pk,
                    plot_name=plot.name,
                    producer_name=producer_name,
                    area_ha=area_float,
                    geometry_type=geom_result.geometry_type,
                    exported=exported,
                    compliance_status=comp_status,
                    compliance_checked_at=comp_checked_at,
                    ibama_overlap_ha=_to_float(check.ibama_overlap_ha if check else Decimal("0")) or 0.0,
                    prodes_overlap_ha=_to_float(check.prodes_overlap_ha if check else Decimal("0")) or 0.0,
                    indigenous_overlap_ha=_to_float(check.indigenous_overlap_ha if check else Decimal("0")) or 0.0,
                    conservation_overlap_ha=_to_float(check.conservation_overlap_ha if check else Decimal("0")) or 0.0,
                    car_overlap_ha=_to_float(check.car_overlap_ha if check else Decimal("0")) or 0.0,
                    eudr_post_2020_alert=eudr_alert,
                    native_veg_pct_2020=_to_float(land_use.native_veg_pct_2020 if land_use else None, places=2),
                    post_2020_native_veg_loss_pct=_to_float(
                        land_use.post_2020_native_veg_loss_pct if land_use else None, places=2
                    ),
                    land_use_year=land_use.year if land_use else None,
                    warnings=plot_warnings,
                    errors=plot_errors,
                )
            )

        farm_records.append(
            {
                "id": farm.pk,
                "name": farm.name,
                "producer_name": producer_name,
                "car_code": farm.car_code or "",
                "car_status": farm.car_status,
                "car_status_display": str(farm.get_car_status_display()),
                "state_registration": farm.state_registration or "",
                "municipality": farm.municipality or "",
                "state_uf": farm.state_uf or "",
                "plot_count": len(farm_plots),
                "total_area_ha": round(float(farm_area_total), 4),
            }
        )

    # Deduplicate warnings while preserving order.
    unique_warnings = list(dict.fromkeys(warnings))
    feature_collection = {
        "type": "FeatureCollection",
        "features": features,
    }
    return EudrGeoJsonResult(
        geojson=feature_collection,
        geojson_bytes=serialize_traces_geojson(feature_collection),
        plot_summaries=plot_summaries,
        warnings=unique_warnings,
        farm_records=farm_records,
    )


def build_dds_summary(
    farms: Iterable[FarmProperty],
    *,
    scope_type: str,
    reference_label: str,
    default_producer_name: str = "",
    contract_info: dict[str, Any] | None = None,
    generated_at: datetime | None = None,
    geojson_result: EudrGeoJsonResult | None = None,
) -> dict[str, Any]:
    """Build structured DDS summary JSON dictionary for a farm or trading contract."""
    bundle = geojson_result or build_traces_geojson(
        farms,
        default_producer_name=default_producer_name,
    )
    ts = (generated_at or timezone.now()).isoformat()

    compliance_counts = {"clean": 0, "warning": 0, "blocked": 0, "unchecked": 0}
    eudr_alert_count = 0
    plots_with_errors = 0
    exported_count = 0
    total_area_ha = 0.0

    for item in bundle.plot_summaries:
        key = item.compliance_status if item.compliance_status in compliance_counts else "unchecked"
        compliance_counts[key] += 1
        if item.eudr_post_2020_alert:
            eudr_alert_count += 1
        if item.errors:
            plots_with_errors += 1
        if item.exported:
            exported_count += 1
        total_area_ha += item.area_ha

    return {
        "schema_version": "1.0",
        "standard": "Regulation (EU) 2023/1115 (EUDR) / TRACES NT GeoJSON",
        "cutoff_date": EUDR_CUTOFF_DATE,
        "generated_at": ts,
        "scope": scope_type,
        "reference": reference_label,
        "commodity": {
            "description": "Soybeans",
            "hs_code": EUDR_COMMODITY_SOYBEAN_HS,
            "country_of_production": TRACES_COUNTRY_CODE_BR,
        },
        "contract": contract_info,
        "totals": {
            "farm_count": len(bundle.farm_records),
            "plot_count": len(bundle.plot_summaries),
            "exported_feature_count": exported_count,
            "plots_with_errors": plots_with_errors,
            "total_area_ha": round(total_area_ha, 4),
            "compliance_counts": compliance_counts,
            "eudr_post_2020_alert_count": eudr_alert_count,
        },
        "ready_for_traces_upload": exported_count > 0 and plots_with_errors == 0,
        "warnings": list(bundle.warnings),
        "farms": list(bundle.farm_records),
        "plots": [p.as_dict() for p in bundle.plot_summaries],
    }
