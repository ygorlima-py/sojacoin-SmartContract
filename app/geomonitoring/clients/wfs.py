"""Shared OGC WFS (GeoServer) base client and attribute-parsing helpers."""

from abc import ABC, abstractmethod
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date, datetime
import json
import math
from typing import Any

from django.contrib.gis.geos import GEOSException, GEOSGeometry, MultiPolygon, Polygon
from pydantic import ValidationError

from geomonitoring.clients.base import BaseGeoLayerClient
from geomonitoring.exceptions import GeoLayerPayloadError, GeoLayerRequestError
from geomonitoring.types import (
    ExternalWfsFeatureCollectionSchema,
    ExternalWfsFeatureSchema,
    GeoLayerQuery,
    NormalizedReferencePolygon,
)
from geomonitoring.utils.geometry import normalize_to_multipolygon

TARGET_SRID = 4326


@dataclass(frozen=True, slots=True)
class WfsLayerSpec:
    """Configuration describing one target GeoServer WFS layer and its filter fields."""

    type_name: str
    wfs_version: str = "2.0.0"
    output_format: str = "application/json"
    srs_name: str = "EPSG:4326"
    uf_filter_field: str | None = None
    geometry_field: str = "geom"
    static_cql_filters: tuple[str, ...] = ()


class BaseWfsGeoServerClient(BaseGeoLayerClient, ABC):
    """Base WFS client handling pagination, BBOX/CQL filtering, Pydantic validation, and GEOS parsing."""

    @abstractmethod
    def _get_layer_specs(self, query: GeoLayerQuery) -> tuple[WfsLayerSpec, ...]:
        """Return one or more `WfsLayerSpec` objects to query for the given `GeoLayerQuery`."""

    @abstractmethod
    def _parse_feature(
        self,
        feature: ExternalWfsFeatureSchema,
        spec: WfsLayerSpec,
        query: GeoLayerQuery,
    ) -> NormalizedReferencePolygon | None:
        """Convert one validated WFS feature into a `NormalizedReferencePolygon`, or None to skip."""

    def fetch_polygons(
        self,
        query: GeoLayerQuery | None = None,
    ) -> list[NormalizedReferencePolygon]:
        """Fetch paginated WFS GeoJSON features up to `max_pages` into memory."""
        results: list[NormalizedReferencePolygon] = []
        for page_records in self.iter_polygon_pages(query, enforce_max_pages=True):
            results.extend(page_records)
        return results

    def iter_polygon_pages(
        self,
        query: GeoLayerQuery | None = None,
        *,
        enforce_max_pages: bool = False,
    ) -> Iterator[list[NormalizedReferencePolygon]]:
        """Yield one normalized WFS page at a time so huge layers can stream to PostGIS.

        Supports `query.start_index` for resuming partial syncs and iterates across
        all pages until exhausted when `enforce_max_pages=False` and `query.limit` is None.
        """
        resolved_query = self._normalize_and_validate_query(query or GeoLayerQuery())
        self._validate_agency_query(resolved_query)

        remaining = resolved_query.limit

        for spec in self._get_layer_specs(resolved_query):
            start_index = resolved_query.start_index
            page_index = 0
            while True:
                if enforce_max_pages and page_index >= self.config.max_pages:
                    break
                if remaining is not None and remaining <= 0:
                    break

                page_limit = (
                    min(self.config.page_size, remaining)
                    if remaining is not None
                    else self.config.page_size
                )
                params = self._build_wfs_params(
                    spec=spec,
                    query=resolved_query,
                    start_index=start_index,
                    count=page_limit,
                )
                response = self.request_with_retry("GET", self.config.base_url, params=params)
                collection = self._decode_wfs_response(response)

                if not collection.features:
                    break

                page_records: list[NormalizedReferencePolygon] = []
                for feature in collection.features:
                    parsed = self._parse_feature(feature, spec, resolved_query)
                    if parsed is not None:
                        page_records.append(parsed)
                        if remaining is not None:
                            remaining -= 1
                            if remaining <= 0:
                                break

                if page_records:
                    yield page_records

                fetched_count = len(collection.features)
                page_index += 1
                if fetched_count < page_limit:
                    break
                start_index += fetched_count

    def _validate_agency_query(self, query: GeoLayerQuery) -> None:
        """Hook allowing subclasses (e.g. SICAR/CAR) to enforce mandatory filters."""
        return None

    def _normalize_and_validate_query(self, query: GeoLayerQuery) -> GeoLayerQuery:
        """Normalize UF casing and validate optional bbox and limit values."""
        cleaned_uf: str | None = None
        if query.state_uf is not None:
            candidate = query.state_uf.strip().upper()
            if candidate:
                if len(candidate) != 2 or not candidate.isalpha():
                    raise GeoLayerRequestError(
                        "A sigla UF informada deve conter exatamente 2 letras.",
                        code="invalid_state_uf",
                        layer=self.layer_type,
                    )
                cleaned_uf = candidate

        if query.bbox is not None:
            self._validate_bbox(query.bbox)

        if query.limit is not None and query.limit <= 0:
            raise GeoLayerRequestError(
                "O limite de registros precisa ser maior que zero.",
                code="invalid_limit",
                layer=self.layer_type,
            )

        if query.start_index < 0:
            raise GeoLayerRequestError(
                "O índice inicial (`start_index`) não pode ser negativo.",
                code="invalid_start_index",
                layer=self.layer_type,
            )

        return GeoLayerQuery(
            state_uf=cleaned_uf,
            bbox=query.bbox,
            limit=query.limit,
            start_index=query.start_index,
        )

    def _validate_bbox(self, bbox: tuple[float, float, float, float]) -> None:
        """Ensure bounding box follows `(min_lon, min_lat, max_lon, max_lat)` WGS84 bounds."""
        if len(bbox) != 4:
            raise GeoLayerRequestError(
                "Bounding box inválido; informe 4 coordenadas WGS84.",
                code="invalid_bbox",
                layer=self.layer_type,
            )
        min_lon, min_lat, max_lon, max_lat = bbox
        if not all(math.isfinite(val) for val in bbox):
            raise GeoLayerRequestError(
                "Bounding box precisa conter coordenadas finitas.",
                code="invalid_bbox",
                layer=self.layer_type,
            )
        if not (-180.0 <= min_lon < max_lon <= 180.0 and -90.0 <= min_lat < max_lat <= 90.0):
            raise GeoLayerRequestError(
                "Coordenadas do bounding box fora dos limites WGS84.",
                code="invalid_bbox",
                layer=self.layer_type,
            )

    def _build_wfs_params(
        self,
        *,
        spec: WfsLayerSpec,
        query: GeoLayerQuery,
        start_index: int,
        count: int,
    ) -> dict[str, Any]:
        """Build WFS 1.x or 2.0 `GetFeature` query parameters avoiding CQL+BBOX conflicts."""
        is_wfs_v2 = spec.wfs_version.startswith("2.")
        params: dict[str, Any] = {
            "service": "WFS",
            "version": spec.wfs_version,
            "request": "GetFeature",
            "outputFormat": spec.output_format,
            "srsName": spec.srs_name,
        }
        if is_wfs_v2:
            params["typeNames"] = spec.type_name
            params["count"] = count
            params["startIndex"] = start_index
        else:
            params["typeName"] = spec.type_name
            params["maxFeatures"] = count
            if start_index > 0:
                params["startIndex"] = start_index

        cql_parts: list[str] = list(spec.static_cql_filters)
        if query.state_uf and spec.uf_filter_field:
            cql_parts.append(f"{spec.uf_filter_field}='{query.state_uf}'")

        if query.bbox is not None:
            min_lon, min_lat, max_lon, max_lat = query.bbox
            if cql_parts:
                # GeoServer forbids combining top-level BBOX and CQL_FILTER in one GET request.
                cql_parts.append(
                    f"BBOX({spec.geometry_field},{min_lon},{min_lat},{max_lon},{max_lat},'EPSG:4326')"
                )
            else:
                params["bbox"] = f"{min_lon},{min_lat},{max_lon},{max_lat},EPSG:4326"

        if cql_parts:
            params["CQL_FILTER"] = " AND ".join(cql_parts)

        return params

    def _decode_wfs_response(self, response: Any) -> ExternalWfsFeatureCollectionSchema:
        """Decode WFS JSON and validate against `ExternalWfsFeatureCollectionSchema`."""
        text = response.text or ""
        if "ServiceExceptionReport" in text or "ExceptionReport" in text:
            raise GeoLayerPayloadError(
                f"O GeoServer ({self.layer_type}) retornou uma exceção WFS.",
                code="wfs_service_exception",
                layer=self.layer_type,
                status_code=response.status_code,
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise GeoLayerPayloadError(
                f"Resposta inválida (não JSON) recebida de {self.layer_type}.",
                code="invalid_json",
                layer=self.layer_type,
                status_code=response.status_code,
            ) from exc

        try:
            return ExternalWfsFeatureCollectionSchema.model_validate(payload)
        except ValidationError as exc:
            raise GeoLayerPayloadError(
                f"Estrutura GeoJSON inesperada recebida de {self.layer_type}.",
                code="invalid_wfs_schema",
                layer=self.layer_type,
                status_code=response.status_code,
            ) from exc

    def _geometry_to_multipolygon(
        self,
        feature: ExternalWfsFeatureSchema,
    ) -> MultiPolygon | None:
        """Convert a validated Pydantic GeoJSON geometry into a 2D WGS84 `MultiPolygon`."""
        if feature.geometry is None:
            return None

        try:
            geos_geom = GEOSGeometry(json.dumps(feature.geometry.model_dump()), srid=TARGET_SRID)
        except (GEOSException, ValueError, TypeError):
            return None

        polygons = _collect_polygons(geos_geom)
        if not polygons:
            return None

        multipolygon = normalize_to_multipolygon(MultiPolygon(polygons, srid=TARGET_SRID))
        if multipolygon.empty:
            return None
        if not multipolygon.valid:
            repaired = multipolygon.buffer(0)
            repaired_parts = _collect_polygons(repaired)
            if not repaired_parts:
                return None
            multipolygon = normalize_to_multipolygon(MultiPolygon(repaired_parts, srid=TARGET_SRID))
            if multipolygon.empty or not multipolygon.valid:
                return None
        return multipolygon


def _collect_polygons(geos_geom: GEOSGeometry) -> list[Polygon]:
    """Extract non-empty Polygon parts from Polygon, MultiPolygon, or GeometryCollection."""
    if geos_geom.empty:
        return []
    if isinstance(geos_geom, Polygon):
        return [geos_geom]
    if isinstance(geos_geom, MultiPolygon):
        return [part for part in geos_geom if isinstance(part, Polygon) and not part.empty]
    if geos_geom.geom_type == "GeometryCollection":
        parts: list[Polygon] = []
        for member in geos_geom:
            parts.extend(_collect_polygons(member))
        return parts
    return []


def first_non_empty_str(properties: dict[str, Any], keys: Iterable[str], *, max_length: int = 255) -> str:
    """Return the first stripped non-empty string found among candidate property keys."""
    for key in keys:
        value = properties.get(key)
        if value is None:
            continue
        cleaned = str(value).strip()
        if cleaned:
            return cleaned[:max_length]
    return ""


def normalize_uf_value(properties: dict[str, Any], keys: Iterable[str], *, fallback: str = "") -> str:
    """Extract a normalized 2-letter uppercase Brazilian UF code when present."""
    raw = first_non_empty_str(properties, keys, max_length=32).upper()
    if len(raw) == 2 and raw.isalpha():
        return raw
    return (fallback or "").strip().upper()[:2]


def parse_flexible_date(
    properties: dict[str, Any],
    keys: Iterable[str],
    *,
    year_keys: Iterable[str] = (),
) -> date | None:
    """Parse ISO, Brazilian DD/MM/YYYY, or fallback year attributes into a `date`."""
    for key in keys:
        value = properties.get(key)
        if value is None:
            continue
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        if isinstance(value, datetime):
            return value.date()

        raw = str(value).strip()
        if not raw:
            continue

        iso_candidate = raw[:10]
        for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
            try:
                return datetime.strptime(iso_candidate if fmt == "%Y-%m-%d" else raw[:10], fmt).date()
            except ValueError:
                continue

    for y_key in year_keys:
        raw_year = properties.get(y_key)
        if raw_year is None:
            continue
        try:
            year_int = int(str(raw_year).strip()[:4])
            if 1980 <= year_int <= 2100:
                return date(year_int, 1, 1)
        except ValueError:
            continue
    return None
