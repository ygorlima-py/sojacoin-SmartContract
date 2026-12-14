"""Geospatial geometry normalization and metric area helpers."""

from decimal import Decimal, ROUND_HALF_UP

from django.contrib.gis.geos import GEOSException, GEOSGeometry, MultiPolygon, Polygon
from django.core.exceptions import ValidationError
from django.db import connection
from django.utils.translation import gettext_lazy as _

AREA_QUANTIZE = Decimal("0.0001")
SQM_PER_HECTARE = Decimal("10000")


def _rebuild_2d(geom: GEOSGeometry) -> GEOSGeometry:
    """Rebuild a Polygon or MultiPolygon without Z coordinates for 2D PostGIS columns."""
    if isinstance(geom, Polygon):
        rings = [tuple((x, y) for x, y, *_ in ring.coords) for ring in geom]
        return Polygon(*rings, srid=geom.srid or 4326)
    if isinstance(geom, MultiPolygon):
        polygons = [
            Polygon(
                *[tuple((x, y) for x, y, *_ in ring.coords) for ring in poly],
                srid=geom.srid or 4326,
            )
            for poly in geom
        ]
        return MultiPolygon(polygons, srid=geom.srid or 4326)
    raise ValidationError(_("A geometria deve ser um Polígono ou MultiPolígono."))


def normalize_to_multipolygon(
    geom: GEOSGeometry | str,
    *,
    validate_topology: bool = True,
) -> MultiPolygon:
    """Validate and normalize a Polygon/MultiPolygon into a 2D WGS84 (SRID 4326) MultiPolygon."""
    if isinstance(geom, str):
        try:
            geom = GEOSGeometry(geom)
        except (GEOSException, ValueError, TypeError) as exc:
            raise ValidationError(_("Geometria inválida: não foi possível interpretar os dados.")) from exc

    if not isinstance(geom, (Polygon, MultiPolygon)):
        raise ValidationError(_("A geometria do talhão deve ser do tipo Polígono ou MultiPolígono."))

    if geom.srid is None:
        geom.srid = 4326
    elif geom.srid != 4326:
        geom = geom.transform(4326, clone=True)

    if geom.hasz:
        geom = _rebuild_2d(geom)

    if isinstance(geom, Polygon):
        geom = MultiPolygon(geom, srid=4326)

    if geom.empty:
        raise ValidationError(_("A geometria do talhão não pode estar vazia."))
    if validate_topology and not geom.valid:
        raise ValidationError(
            _("Geometria topologicamente inválida (ex.: auto-interseção): %(reason)s")
            % {"reason": geom.valid_reason}
        )
    return geom


def calculate_area_ha(geom: GEOSGeometry) -> Decimal:
    """Calculate the geodesic area in hectares using PostGIS geography (WGS84 spheroid)."""
    normalized = normalize_to_multipolygon(geom)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT ST_Area(ST_GeogFromWKB(%s))",
            [bytes(normalized.wkb)],
        )
        (area_sqm,) = cursor.fetchone()

    if area_sqm is None or area_sqm <= 0:
        raise ValidationError(_("Não foi possível calcular uma área positiva para o polígono."))

    hectares = Decimal(str(area_sqm)) / SQM_PER_HECTARE
    return hectares.quantize(AREA_QUANTIZE, rounding=ROUND_HALF_UP)
