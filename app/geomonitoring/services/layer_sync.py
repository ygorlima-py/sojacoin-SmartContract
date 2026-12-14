"""Synchronization services persisting public reference polygons into PostGIS.

Acts as the bridge between external `GeoLayerProvider` API clients (`clients/`)
and local `ReferenceGeoLayerPolygon` rows, designed around a single Celery-friendly
orchestrator (`sync_all_reference_layers`) plus reusable single-layer and local
file import helpers.
"""

from collections.abc import Callable, Sequence
import logging
from pathlib import Path
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from geomonitoring.clients import GeoLayerProvider, get_geo_layer_client
from geomonitoring.clients.wfs import (
    first_non_empty_str,
    normalize_uf_value,
    parse_flexible_date,
)
from geomonitoring.exceptions import (
    GeoImportError,
    GeoLayerRequestError,
    GeomonitoringError,
)
from geomonitoring.models import FarmProperty, ReferenceGeoLayerPolygon
from geomonitoring.services.geo_import import parse_geo_file
from geomonitoring.types import (
    GeoLayerBatchSyncResult,
    GeoLayerQuery,
    GeoLayerSyncFailure,
    GeoLayerSyncResult,
    NormalizedReferencePolygon,
)
from geomonitoring.utils.geometry import normalize_to_multipolygon

logger = logging.getLogger(__name__)

BATCH_WRITE_SIZE = 500
VALID_LAYER_TYPES: frozenset[str] = frozenset(ReferenceGeoLayerPolygon.LayerType.values)
DEFAULT_BATCH_SYNC_LAYERS: tuple[str, ...] = (
    ReferenceGeoLayerPolygon.LayerType.INDIGENOUS_LAND,
    ReferenceGeoLayerPolygon.LayerType.CONSERVATION_UNIT,
    ReferenceGeoLayerPolygon.LayerType.PRODES,
    ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
    ReferenceGeoLayerPolygon.LayerType.CAR,
)
LOCAL_EXTERNAL_ID_CANDIDATES: tuple[str, ...] = (
    "num_tad",
    "nu_tad",
    "cod_imovel",
    "terrai_codigo",
    "cnuc",
    "uuid",
    "cod_embargo",
    "codigo",
    "code",
    "fid",
    "gid",
    "id",
)


class _LocalPathUploadAdapter:
    """File-like adapter exposing `.name`, `.size`, `.read()`, and `.seek()` for `parse_geo_file`."""

    def __init__(self, stream: Any, name: str, size: int) -> None:
        self._stream = stream
        self.name = name
        self.size = size

    def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._stream.seek(offset, whence)


def sync_all_reference_layers(
    *,
    layers: Sequence[str] | None = None,
    state_ufs: Sequence[str] | None = None,
    limit: int | None = None,
    deactivate_missing: bool = False,
    client_factory: Callable[[str], GeoLayerProvider] = get_geo_layer_client,
) -> GeoLayerBatchSyncResult:
    """Orchestrate periodic synchronization across public geo layers (Celery cron entry point).

    Isolates failures per layer/UF so one unavailable agency (e.g. IBAMA 403 or a
    transient timeout) never aborts synchronization of the remaining healthy layers.
    For `CAR`, resolves target UFs from explicit arguments, active `FarmProperty`
    states in PostGIS, or `settings.GEOMONITORING_DEFAULT_SYNC_UFS`.
    """
    target_layers = tuple(layers) if layers is not None else DEFAULT_BATCH_SYNC_LAYERS
    for layer_type in target_layers:
        _validate_layer_type(layer_type)

    normalized_explicit_ufs = _normalize_uf_sequence(state_ufs) if state_ufs is not None else ()
    results: list[GeoLayerSyncResult] = []
    failures: list[GeoLayerSyncFailure] = []
    skipped_layers: list[str] = []

    for layer_type in target_layers:
        try:
            provider = client_factory(layer_type)
        except GeomonitoringError as exc:
            logger.warning("Failed to build provider for layer %s: %s", layer_type, exc.message)
            failures.append(
                GeoLayerSyncFailure(
                    layer=layer_type,
                    error_code=exc.code,
                    message=exc.message,
                )
            )
            continue

        uf_slices = _resolve_layer_uf_slices(
            layer_type=layer_type,
            explicit_ufs=normalized_explicit_ufs,
            skip_car_when_empty=(layers is None and state_ufs is None),
        )
        if uf_slices is None:
            skipped_layers.append(layer_type)
            continue

        try:
            for uf in uf_slices:
                query = GeoLayerQuery(state_uf=uf or None, limit=limit)
                try:
                    sync_result = sync_geo_layer(
                        provider,
                        query=query,
                        deactivate_missing=deactivate_missing,
                    )
                except GeomonitoringError as exc:
                    logger.warning(
                        "Layer sync error layer=%s uf=%s code=%s: %s",
                        layer_type,
                        uf,
                        exc.code,
                        exc.message,
                    )
                    failures.append(
                        GeoLayerSyncFailure(
                            layer=layer_type,
                            error_code=exc.code,
                            message=exc.message,
                            state_uf=uf,
                        )
                    )
                else:
                    results.append(sync_result)
        finally:
            close_fn = getattr(provider, "close", None)
            if callable(close_fn):
                close_fn()

    return GeoLayerBatchSyncResult(
        results=tuple(results),
        failures=tuple(failures),
        skipped_layers=tuple(skipped_layers),
    )


def sync_geo_layer(
    provider: GeoLayerProvider,
    *,
    query: GeoLayerQuery | None = None,
    deactivate_missing: bool = False,
) -> GeoLayerSyncResult:
    """Fetch polygons from one `GeoLayerProvider` and upsert them into PostGIS."""
    resolved_query = query or GeoLayerQuery()
    layer = _validate_layer_type(provider.layer_type)
    _validate_deactivate_safety(
        layer=layer,
        query=resolved_query,
        deactivate_missing=deactivate_missing,
    )

    records = provider.fetch_polygons(resolved_query)
    normalized_uf = _normalize_single_uf(resolved_query.state_uf)
    return upsert_reference_polygons(
        layer=layer,
        records=records,
        state_uf=normalized_uf,
        deactivate_missing=deactivate_missing,
    )


def import_reference_layer_from_file(
    layer: str,
    file_source: Path | str | Any,
    *,
    state_uf: str = "",
    deactivate_missing: bool = False,
) -> GeoLayerSyncResult:
    """Import official reference polygons from a local `.geojson`/`.kml`/`.kmz`/`.zip` file.

    Reuses `geo_import.parse_geo_file` so operators or scripts can ingest downloaded
    agency packages (e.g. IBAMA embargo archives) into `ReferenceGeoLayerPolygon`.
    """
    validated_layer = _validate_layer_type(layer)
    normalized_uf = _normalize_single_uf(state_uf)

    if isinstance(file_source, (str, Path)):
        path = Path(file_source)
        if not path.exists() or not path.is_file():
            raise GeoImportError(
                f"Arquivo de camada de referência não encontrado: {path}",
                code="file_not_found",
            )
        with path.open("rb") as stream:
            adapter = _LocalPathUploadAdapter(stream, path.name, path.stat().st_size)
            parsed = parse_geo_file(adapter)
    else:
        parsed = parse_geo_file(file_source)

    records: list[NormalizedReferencePolygon] = []
    for plot in parsed.plots:
        attrs = dict(plot.attributes)
        lower_attrs = {str(k).strip().lower(): v for k, v in attrs.items()}
        external_id = _extract_local_external_id(
            lower_attrs=lower_attrs,
            filename=parsed.filename,
            index=plot.index,
        )
        name = (
            plot.suggested_name
            or first_non_empty_str(lower_attrs, ("nome", "name", "nom_pessoa", "nomeuc", "terrai_nome"), max_length=255)
            or external_id
        )[:255]
        record_uf = normalize_uf_value(
            lower_attrs,
            ("sig_uf", "uf_sigla", "uf", "state", "sg_uf"),
            fallback=normalized_uf,
        )
        ref_date = parse_flexible_date(
            lower_attrs,
            ("dat_embargo", "data_embargo", "data_atualizacao", "image_date", "reference_date"),
            year_keys=("year", "criacaoano"),
        )
        records.append(
            NormalizedReferencePolygon(
                layer=validated_layer,
                external_id=external_id,
                name=name,
                state_uf=record_uf,
                reference_date=ref_date,
                geom=plot.geom,
                attributes_json=attrs,
            )
        )

    return upsert_reference_polygons(
        layer=validated_layer,
        records=records,
        state_uf=normalized_uf,
        deactivate_missing=deactivate_missing,
    )


def upsert_reference_polygons(
    layer: str,
    records: Sequence[NormalizedReferencePolygon],
    *,
    state_uf: str | None = None,
    deactivate_missing: bool = False,
) -> GeoLayerSyncResult:
    """Idempotently bulk-create/update `ReferenceGeoLayerPolygon` rows inside a transaction."""
    validated_layer = _validate_layer_type(layer)
    normalized_scope_uf = _normalize_single_uf(state_uf)
    deduplicated = _deduplicate_records(validated_layer, records)

    if not deduplicated:
        if deactivate_missing:
            logger.warning(
                "Skipping deactivation for layer=%s uf=%s because fetched record list is empty.",
                validated_layer,
                normalized_scope_uf,
            )
        return GeoLayerSyncResult(
            layer=validated_layer,
            fetched_count=len(records),
            created_count=0,
            updated_count=0,
            deactivated_count=0,
            state_uf=normalized_scope_uf,
        )

    now = timezone.now()
    external_ids = list(deduplicated.keys())

    with transaction.atomic():
        existing_by_id = {
            obj.external_id: obj
            for obj in _fetch_existing_in_chunks(validated_layer, external_ids)
        }

        to_create: list[ReferenceGeoLayerPolygon] = []
        to_update: list[ReferenceGeoLayerPolygon] = []

        for ext_id, record in deduplicated.items():
            normalized_geom = normalize_to_multipolygon(record.geom)
            record_uf = _normalize_single_uf(record.state_uf) or normalized_scope_uf
            clean_name = (record.name or "").strip()[:255]

            existing = existing_by_id.get(ext_id)
            if existing is None:
                to_create.append(
                    ReferenceGeoLayerPolygon(
                        layer=validated_layer,
                        external_id=ext_id,
                        name=clean_name,
                        state_uf=record_uf,
                        reference_date=record.reference_date,
                        attributes_json=dict(record.attributes_json),
                        geom=normalized_geom,
                        is_active=True,
                    )
                )
            else:
                existing.name = clean_name
                existing.state_uf = record_uf
                existing.reference_date = record.reference_date
                existing.attributes_json = dict(record.attributes_json)
                existing.geom = normalized_geom
                existing.is_active = True
                # bulk_update bypasses auto_now=True, so updated_at must be stamped explicitly.
                existing.updated_at = now
                to_update.append(existing)

        if to_create:
            ReferenceGeoLayerPolygon.objects.bulk_create(to_create, batch_size=BATCH_WRITE_SIZE)

        if to_update:
            ReferenceGeoLayerPolygon.objects.bulk_update(
                to_update,
                fields=[
                    "name",
                    "state_uf",
                    "reference_date",
                    "attributes_json",
                    "geom",
                    "is_active",
                    "updated_at",
                ],
                batch_size=BATCH_WRITE_SIZE,
            )

        deactivated_count = 0
        if deactivate_missing:
            deactivate_qs = ReferenceGeoLayerPolygon.objects.filter(
                layer=validated_layer,
                is_active=True,
            ).exclude(external_id__in=external_ids)
            if normalized_scope_uf:
                deactivate_qs = deactivate_qs.filter(state_uf=normalized_scope_uf)
            deactivated_count = deactivate_qs.update(is_active=False, updated_at=now)

    return GeoLayerSyncResult(
        layer=validated_layer,
        fetched_count=len(records),
        created_count=len(to_create),
        updated_count=len(to_update),
        deactivated_count=deactivated_count,
        state_uf=normalized_scope_uf,
    )


def resolve_sync_target_ufs(explicit_ufs: Sequence[str] | None = None) -> tuple[str, ...]:
    """Resolve Brazilian UFs for regional layers (CAR) from input, `FarmProperty`, or settings."""
    if explicit_ufs is not None:
        return _normalize_uf_sequence(explicit_ufs)

    farm_ufs = list(
        FarmProperty.objects.exclude(state_uf="")
        .order_by("state_uf")
        .values_list("state_uf", flat=True)
        .distinct()
    )
    settings_ufs = list(getattr(settings, "GEOMONITORING_DEFAULT_SYNC_UFS", ()))
    return _normalize_uf_sequence([*farm_ufs, *settings_ufs])


def _resolve_layer_uf_slices(
    *,
    layer_type: str,
    explicit_ufs: tuple[str, ...],
    skip_car_when_empty: bool,
) -> tuple[str, ...] | None:
    """Determine UF iterations for `sync_all_reference_layers`.

    Returns `("",)` for a nationwide call without UF filter, or a tuple of UFs.
    Returns `None` only when CAR should be skipped cleanly in unconfigured automatic runs.
    """
    if explicit_ufs:
        return explicit_ufs

    if layer_type == ReferenceGeoLayerPolygon.LayerType.CAR:
        discovered = resolve_sync_target_ufs(None)
        if discovered:
            return discovered
        if skip_car_when_empty:
            logger.info("Skipping CAR sync: no FarmProperty state_uf or GEOMONITORING_DEFAULT_SYNC_UFS found.")
            return None
        return ("",)

    return ("",)


def _fetch_existing_in_chunks(
    layer: str,
    external_ids: list[str],
) -> list[ReferenceGeoLayerPolygon]:
    """Load existing `ReferenceGeoLayerPolygon` records matching `external_ids` in safe chunks."""
    rows: list[ReferenceGeoLayerPolygon] = []
    for start in range(0, len(external_ids), BATCH_WRITE_SIZE):
        chunk = external_ids[start : start + BATCH_WRITE_SIZE]
        rows.extend(
            ReferenceGeoLayerPolygon.objects.filter(
                layer=layer,
                external_id__in=chunk,
            )
        )
    return rows


def _deduplicate_records(
    expected_layer: str,
    records: Sequence[NormalizedReferencePolygon],
) -> dict[str, NormalizedReferencePolygon]:
    """Deduplicate normalized polygons by `external_id` and validate layer consistency."""
    deduped: dict[str, NormalizedReferencePolygon] = {}
    for record in records:
        if record.layer != expected_layer:
            raise GeoLayerRequestError(
                f"Registro da camada '{record.layer}' não corresponde à camada alvo '{expected_layer}'.",
                code="layer_mismatch",
                layer=expected_layer,
            )
        ext_id = (record.external_id or "").strip()[:128]
        if not ext_id:
            raise GeoLayerRequestError(
                f"Polígono da camada '{expected_layer}' sem `external_id` válido.",
                code="missing_external_id",
                layer=expected_layer,
            )
        deduped[ext_id] = record
    return deduped


def _validate_layer_type(layer: str) -> str:
    """Validate that `layer` belongs to `ReferenceGeoLayerPolygon.LayerType`."""
    if layer not in VALID_LAYER_TYPES:
        raise GeoLayerRequestError(
            f"Camada de referência desconhecida: '{layer}'.",
            code="unknown_layer_type",
            layer=layer,
        )
    return layer


def _validate_deactivate_safety(
    *,
    layer: str,
    query: GeoLayerQuery,
    deactivate_missing: bool,
) -> None:
    """Prevent accidental deactivation when running a partial `bbox` or `limit` sync."""
    if deactivate_missing and (query.bbox is not None or query.limit is not None):
        raise GeoLayerRequestError(
            "Não é permitido usar `deactivate_missing=True` em sincronizações parciais com `bbox` ou `limit`.",
            code="partial_sync_cannot_deactivate",
            layer=layer,
        )


def _normalize_single_uf(raw_uf: str | None) -> str:
    """Normalize an optional 2-letter UF string or raise on invalid length."""
    if raw_uf is None:
        return ""
    cleaned = raw_uf.strip().upper()
    if not cleaned:
        return ""
    if len(cleaned) != 2 or not cleaned.isalpha():
        raise GeoLayerRequestError(
            "A sigla UF informada deve conter exatamente 2 letras.",
            code="invalid_state_uf",
        )
    return cleaned


def _normalize_uf_sequence(raw_ufs: Sequence[str]) -> tuple[str, ...]:
    """Normalize and deduplicate a sequence of UF strings preserving order."""
    seen: list[str] = []
    for raw in raw_ufs:
        uf = _normalize_single_uf(raw)
        if uf and uf not in seen:
            seen.append(uf)
    return tuple(seen)


def _extract_local_external_id(*, lower_attrs: dict[str, Any], filename: str, index: int) -> str:
    """Extract official ID from lowercase-normalized file attributes or build a deterministic fallback."""
    found = first_non_empty_str(lower_attrs, LOCAL_EXTERNAL_ID_CANDIDATES, max_length=128)
    if found:
        return found
    stem = Path(filename).stem[:80] or "local"
    return f"file:{stem}:{index}"[:128]
