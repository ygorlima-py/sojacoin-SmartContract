"""PostGIS socio-environmental compliance checking service.

Evaluates a `FieldPlot` (or ad-hoc MultiPolygon from public landing queries) against
locally synced active `ReferenceGeoLayerPolygon` rows using GiST spatial indexing,
exact geodesic intersection areas (`ST_Area(..., geography=True)`), and per-layer
geometric union (`ST_Union`) so overlapping agency features are never double-counted.
"""

from decimal import Decimal, ROUND_HALF_UP
import json
from typing import Any

from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser
from django.contrib.gis.geos import GEOSGeometry
from django.db import connection, transaction

from geomonitoring.exceptions import FieldPlotError
from geomonitoring.models import ComplianceCheck, FieldPlot, ReferenceGeoLayerPolygon
from geomonitoring.rules import require_plot_access
from geomonitoring.types import ComplianceCheckResult, ComplianceLayerHit
from geomonitoring.utils.geometry import calculate_area_ha, normalize_to_multipolygon

AREA_QUANTIZE = Decimal("0.0001")
SQM_PER_HECTARE = Decimal("10000")
DEFAULT_AREA_TOLERANCE_HA = Decimal("0.0010")
MAX_DETAILS_HITS_PER_CHECK = 50

BLOCKING_LAYERS: frozenset[str] = frozenset(
    {
        ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
        ReferenceGeoLayerPolygon.LayerType.INDIGENOUS_LAND,
        ReferenceGeoLayerPolygon.LayerType.CONSERVATION_UNIT,
    }
)
WARNING_LAYERS: frozenset[str] = frozenset(
    {
        ReferenceGeoLayerPolygon.LayerType.PRODES,
    }
)


def run_plot_compliance_check(
    actor: AbstractBaseUser | None,
    field_plot: FieldPlot,
    *,
    origin: str = ComplianceCheck.Origin.MANUAL,
    save: bool = True,
) -> ComplianceCheckResult:
    """Authorize `actor` for `field_plot` and run a PostGIS socio-environmental check."""
    context = require_plot_access(actor, field_plot, manage=False)
    result = check_polygon_compliance(
        field_plot.geom,
        actor=context.user,
        field_plot=field_plot,
        origin=origin,
        save=save,
    )
    if save:
        from geomonitoring.services.insights import recompute_plot_insights

        recompute_plot_insights([field_plot])
    return result


def check_polygon_compliance(
    geom: GEOSGeometry | str,
    *,
    actor: AbstractBaseUser | None = None,
    field_plot: FieldPlot | None = None,
    origin: str = ComplianceCheck.Origin.LANDING_PUBLIC,
    save: bool = True,
) -> ComplianceCheckResult:
    """Check one geometry against all active PostGIS reference layers and persist snapshot.

    Uses:
    - `ST_Union` per layer to compute exact deduplicated overlap hectares (preventing
      double counting when multiple reference polygons in the same layer overlap);
    - `DEFAULT_AREA_TOLERANCE_HA` (10 m²) to ignore zero-area shared border touches;
    - Rules: IBAMA / FUNAI / ICMBio -> `BLOCKED`, PRODES -> `WARNING` (or `BLOCKED` if
      `GEOMONITORING_PRODES_BLOCKS_COMPLIANCE=True`), CAR -> informational overlap.
    """
    normalized_geom = _prepare_checked_geometry(geom)
    checked_area_ha = calculate_area_ha(normalized_geom)
    if checked_area_ha <= Decimal("0.0000"):
        raise FieldPlotError(
            "A geometria informada possui área nula para verificação de conformidade.",
            code="zero_area_polygon",
        )

    tolerance_ha = _get_area_tolerance_ha()
    layer_totals = _compute_deduplicated_layer_overlaps(
        checked_geom=normalized_geom,
        checked_area_ha=checked_area_ha,
    )
    hits = _query_intersecting_reference_hits(
        checked_geom=normalized_geom,
        checked_area_ha=checked_area_ha,
        tolerance_ha=tolerance_ha,
    )

    ibama_ha = layer_totals.get(ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO, Decimal("0.0000"))
    prodes_ha = layer_totals.get(ReferenceGeoLayerPolygon.LayerType.PRODES, Decimal("0.0000"))
    indigenous_ha = layer_totals.get(ReferenceGeoLayerPolygon.LayerType.INDIGENOUS_LAND, Decimal("0.0000"))
    conservation_ha = layer_totals.get(ReferenceGeoLayerPolygon.LayerType.CONSERVATION_UNIT, Decimal("0.0000"))
    car_ha = layer_totals.get(ReferenceGeoLayerPolygon.LayerType.CAR, Decimal("0.0000"))

    status, reasons = _evaluate_compliance_status(
        ibama_ha=ibama_ha,
        prodes_ha=prodes_ha,
        indigenous_ha=indigenous_ha,
        conservation_ha=conservation_ha,
        car_ha=car_ha,
        tolerance_ha=tolerance_ha,
    )

    details_json = _build_details_payload(
        hits=hits,
        reasons=reasons,
        tolerance_ha=tolerance_ha,
    )

    saved_check: ComplianceCheck | None = None
    if save:
        with transaction.atomic():
            saved_check = ComplianceCheck.objects.create(
                field_plot=field_plot,
                checked_by=actor,
                origin=origin,
                checked_geom=normalized_geom,
                checked_area_ha=checked_area_ha,
                status=status,
                ibama_overlap_ha=ibama_ha,
                prodes_overlap_ha=prodes_ha,
                indigenous_overlap_ha=indigenous_ha,
                conservation_overlap_ha=conservation_ha,
                car_overlap_ha=car_ha,
                details_json=details_json,
            )

    return ComplianceCheckResult(
        compliance_check=saved_check,
        status=status,
        checked_area_ha=checked_area_ha,
        ibama_overlap_ha=ibama_ha,
        prodes_overlap_ha=prodes_ha,
        indigenous_overlap_ha=indigenous_ha,
        conservation_overlap_ha=conservation_ha,
        car_overlap_ha=car_ha,
        hits=hits,
        reasons=reasons,
    )


def build_compliance_overlaps_geojson(
    field_plot: FieldPlot,
    latest_check: ComplianceCheck | None,
) -> dict[str, Any]:
    """Build an RFC 7946 FeatureCollection of clipped PostGIS overlap polygons for Leaflet."""
    empty_collection: dict[str, Any] = {"type": "FeatureCollection", "features": []}
    if latest_check is None or field_plot.geom is None:
        return empty_collection

    hits = (latest_check.details_json or {}).get("hits") or []
    hit_by_ref_id: dict[int, dict[str, Any]] = {}
    for hit in hits:
        ref_id = hit.get("reference_id")
        if ref_id is None:
            continue
        hit_by_ref_id[int(ref_id)] = hit

    if not hit_by_ref_id:
        return empty_collection

    checked_geom = latest_check.checked_geom or field_plot.geom
    wkb_bytes = bytes(checked_geom.wkb)
    sql = """
        SELECT
            ref.id,
            ref.layer,
            ref.external_id,
            ref.name,
            ref.state_uf,
            ST_AsGeoJSON(
                ST_CollectionExtract(
                    ST_Intersection(
                        ST_MakeValid(ST_GeomFromWKB(%s, 4326)),
                        ST_MakeValid(ref.geom)
                    ),
                    3
                ),
                6
            ) AS intersection_geojson
        FROM geomonitoring_referencegeolayerpolygon AS ref
        WHERE ref.id = ANY(%s)
          AND ST_Intersects(ref.geom, ST_GeomFromWKB(%s, 4326))
        ORDER BY ref.layer ASC, ref.external_id ASC
    """
    layer_labels = dict(ReferenceGeoLayerPolygon.LayerType.choices)
    features: list[dict[str, Any]] = []

    with connection.cursor() as cursor:
        cursor.execute(sql, [wkb_bytes, list(hit_by_ref_id.keys()), wkb_bytes])
        for ref_id, layer, ext_id, name, state_uf, raw_geojson in cursor.fetchall():
            if not raw_geojson:
                continue
            parsed_geom = json.loads(raw_geojson)
            if not parsed_geom or not parsed_geom.get("coordinates"):
                continue

            hit_meta = hit_by_ref_id.get(int(ref_id), {})
            overlap_ha_decimal = Decimal(str(hit_meta.get("overlap_ha", "0")))
            features.append(
                {
                    "type": "Feature",
                    "id": int(ref_id),
                    "geometry": parsed_geom,
                    "properties": {
                        "reference_id": int(ref_id),
                        "layer": str(layer),
                        "layer_label": str(layer_labels.get(layer, layer)),
                        "severity": _resolve_layer_severity(str(layer)),
                        "external_id": str(ext_id),
                        "name": str(name or ""),
                        "state_uf": str(state_uf or ""),
                        "reference_date": hit_meta.get("reference_date"),
                        "overlap_ha": f"{overlap_ha_decimal:.2f}",
                    },
                }
            )

    return {"type": "FeatureCollection", "features": features}


def _resolve_layer_severity(layer: str) -> str:
    """Map one `ReferenceGeoLayerPolygon.LayerType` to Leaflet styling severity."""
    if layer in BLOCKING_LAYERS:
        return ComplianceCheck.Status.BLOCKED
    if layer in WARNING_LAYERS:
        prodes_blocks = bool(getattr(settings, "GEOMONITORING_PRODES_BLOCKS_COMPLIANCE", False))
        return ComplianceCheck.Status.BLOCKED if prodes_blocks else ComplianceCheck.Status.WARNING
    return "info"


def _prepare_checked_geometry(geom: GEOSGeometry | str) -> Any:
    """Normalize geometry to 2D WGS84 MultiPolygon and repair minor ring pinches."""
    multi = normalize_to_multipolygon(geom)
    if multi.empty:
        raise FieldPlotError("A geometria para verificação está vazia.", code="empty_geometry")
    if not multi.valid:
        repaired = multi.buffer(0)
        repaired.srid = 4326
        multi = normalize_to_multipolygon(repaired)
        if multi.empty or not multi.valid:
            raise FieldPlotError(
                "A geometria informada possui autointerseção inválida.",
                code="invalid_geometry",
            )
    return multi


def _get_area_tolerance_ha() -> Decimal:
    """Return minimum overlap threshold in hectares to ignore boundary-touch slivers."""
    raw = getattr(settings, "GEOMONITORING_COMPLIANCE_TOLERANCE_HA", DEFAULT_AREA_TOLERANCE_HA)
    return Decimal(str(raw)).quantize(AREA_QUANTIZE, rounding=ROUND_HALF_UP)


def _compute_deduplicated_layer_overlaps(
    *,
    checked_geom: Any,
    checked_area_ha: Decimal,
) -> dict[str, Decimal]:
    """Compute true unioned intersection area (ha) per layer via PostGIS `ST_Union`.

    Guarantees two overlapping reference polygons in the same layer are counted once,
    never inflating overlap beyond `checked_area_ha`.
    """
    sql = """
        SELECT
            ref.layer,
            ST_Area(
                ST_Intersection(
                    ST_MakeValid(ST_GeomFromWKB(%s, 4326)),
                    ST_MakeValid(ST_Union(ref.geom))
                )::geography
            ) / 10000.0 AS overlap_ha
        FROM geomonitoring_referencegeolayerpolygon AS ref
        WHERE ref.is_active = TRUE
          AND ST_Intersects(ref.geom, ST_GeomFromWKB(%s, 4326))
        GROUP BY ref.layer
    """
    wkb_bytes = bytes(checked_geom.wkb)
    totals: dict[str, Decimal] = {}

    with connection.cursor() as cursor:
        cursor.execute(sql, [wkb_bytes, wkb_bytes])
        for layer, raw_ha in cursor.fetchall():
            if raw_ha is None:
                continue
            quantized = Decimal(str(raw_ha)).quantize(AREA_QUANTIZE, rounding=ROUND_HALF_UP)
            clamped = min(max(quantized, Decimal("0.0000")), checked_area_ha)
            totals[str(layer)] = clamped

    return totals


def _query_intersecting_reference_hits(
    *,
    checked_geom: Any,
    checked_area_ha: Decimal,
    tolerance_ha: Decimal,
) -> tuple[ComplianceLayerHit, ...]:
    """Fetch detailed intersecting `ReferenceGeoLayerPolygon` hits via WGS84 geography area."""
    sql = """
        SELECT
            ref.id,
            ref.layer,
            ref.external_id,
            ref.name,
            ref.state_uf,
            ref.reference_date,
            ST_Area(
                ST_Intersection(
                    ST_MakeValid(ST_GeomFromWKB(%s, 4326)),
                    ST_MakeValid(ref.geom)
                )::geography
            ) / 10000.0 AS overlap_ha
        FROM geomonitoring_referencegeolayerpolygon AS ref
        WHERE ref.is_active = TRUE
          AND ST_Intersects(ref.geom, ST_GeomFromWKB(%s, 4326))
        ORDER BY overlap_ha DESC, ref.layer ASC, ref.external_id ASC
        LIMIT %s
    """
    wkb_bytes = bytes(checked_geom.wkb)
    hits: list[ComplianceLayerHit] = []

    with connection.cursor() as cursor:
        cursor.execute(sql, [wkb_bytes, wkb_bytes, MAX_DETAILS_HITS_PER_CHECK])
        for ref_id, layer, ext_id, name, state_uf, ref_date, raw_ha in cursor.fetchall():
            if raw_ha is None:
                continue
            overlap_ha = Decimal(str(raw_ha)).quantize(AREA_QUANTIZE, rounding=ROUND_HALF_UP)
            overlap_ha = min(max(overlap_ha, Decimal("0.0000")), checked_area_ha)
            if overlap_ha <= tolerance_ha:
                continue

            hits.append(
                ComplianceLayerHit(
                    reference_id=int(ref_id),
                    layer=str(layer),
                    external_id=str(ext_id),
                    name=str(name or ""),
                    state_uf=str(state_uf or ""),
                    reference_date=ref_date.isoformat() if ref_date else None,
                    overlap_ha=overlap_ha,
                )
            )

    return tuple(hits)


def _evaluate_compliance_status(
    *,
    ibama_ha: Decimal,
    prodes_ha: Decimal,
    indigenous_ha: Decimal,
    conservation_ha: Decimal,
    car_ha: Decimal,
    tolerance_ha: Decimal,
) -> tuple[str, tuple[str, ...]]:
    """Classify check status (`clean` / `warning` / `blocked`) and human-readable reasons."""
    reasons: list[str] = []
    blocked = False
    warning = False

    if ibama_ha > tolerance_ha:
        blocked = True
        reasons.append(f"Sobreposição com área embargada pelo IBAMA ({ibama_ha:.2f} ha).")

    if indigenous_ha > tolerance_ha:
        blocked = True
        reasons.append(f"Sobreposição com Terra Indígena FUNAI ({indigenous_ha:.2f} ha).")

    if conservation_ha > tolerance_ha:
        blocked = True
        reasons.append(f"Sobreposição com Unidade de Conservação ICMBio ({conservation_ha:.2f} ha).")

    if prodes_ha > tolerance_ha:
        prodes_blocks = bool(getattr(settings, "GEOMONITORING_PRODES_BLOCKS_COMPLIANCE", False))
        if prodes_blocks:
            blocked = True
        else:
            warning = True
        reasons.append(f"Sobreposição com alerta/polígono PRODES INPE ({prodes_ha:.2f} ha).")

    if car_ha > tolerance_ha:
        reasons.append(f"Perímetro com sobreposição registrada no SICAR/CAR ({car_ha:.2f} ha).")

    if blocked:
        return ComplianceCheck.Status.BLOCKED, tuple(reasons)
    if warning:
        return ComplianceCheck.Status.WARNING, tuple(reasons)

    if not reasons:
        reasons.append("Nenhuma sobreposição impeditiva encontrada nas camadas ativas.")
    return ComplianceCheck.Status.CLEAN, tuple(reasons)


def _build_details_payload(
    *,
    hits: tuple[ComplianceLayerHit, ...],
    reasons: tuple[str, ...],
    tolerance_ha: Decimal,
) -> dict[str, Any]:
    """Build JSON-serializable audit details persisted in `ComplianceCheck.details_json`."""
    return {
        "tolerance_ha": str(tolerance_ha),
        "reasons": list(reasons),
        "hits": [
            {
                "reference_id": hit.reference_id,
                "layer": hit.layer,
                "external_id": hit.external_id,
                "name": hit.name,
                "state_uf": hit.state_uf,
                "reference_date": hit.reference_date,
                "overlap_ha": str(hit.overlap_ha),
            }
            for hit in hits
        ],
    }
