"""Geospatial upload parser service for GeoJSON, KML, KMZ, and zipped Shapefiles.

This module extracts and normalizes polygon plots (`FieldPlot`) without writing
to the database so callers can reuse it across single/batch farm plot imports,
map-drawn GeoJSON, and ad-hoc public compliance checks.
"""

from decimal import Decimal
import json
from pathlib import Path
import stat
import tempfile
from typing import Any
import unicodedata
import zipfile

from django.conf import settings
from django.contrib.gis.gdal import DataSource, GDALException
from django.contrib.gis.geos import GEOSException, GEOSGeometry, MultiPolygon, Polygon
from django.core.exceptions import ValidationError as DjangoValidationError
from pydantic import ValidationError

from geomonitoring.exceptions import GeoImportError
from geomonitoring.models import FieldPlot
from geomonitoring.types import (
    ExternalGeoJSONFeature,
    ExternalGeoJSONFeatureCollection,
    ExternalGeoJSONGeometry,
    GeoImportResult,
    ParsedFieldPlot,
)
from geomonitoring.utils.geometry import calculate_area_ha, normalize_to_multipolygon

TARGET_SRID = 4326
DEFAULT_MAX_FILE_SIZE_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_PLOTS_PER_UPLOAD = 200
MAX_ARCHIVE_ENTRIES = 100
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_PLOT_NAME_LENGTH = 120

SUPPORTED_EXTENSIONS: dict[str, str] = {
    ".geojson": FieldPlot.SourceFormat.GEOJSON,
    ".json": FieldPlot.SourceFormat.GEOJSON,
    ".kml": FieldPlot.SourceFormat.KML,
    ".kmz": FieldPlot.SourceFormat.KMZ,
    ".zip": FieldPlot.SourceFormat.SHAPEFILE,
}

NAME_ATTRIBUTE_CANDIDATES: tuple[str, ...] = (
    "name",
    "nome",
    "talhao",
    "nm_talhao",
    "nome_talhao",
    "identificacao",
    "codigo",
    "code",
    "label",
    "title",
    "id",
)

REQUIRED_SHAPEFILE_EXTENSIONS: tuple[str, ...] = (".shp", ".shx", ".dbf")
OPTIONAL_SHAPEFILE_EXTENSIONS: tuple[str, ...] = (".prj", ".cpg")


def parse_geo_file(uploaded_file: Any) -> GeoImportResult:
    """Validate and extract normalized polygon plots from an uploaded geo file.

    Supports `.geojson`/`.json`, `.kml`, `.kmz`, and `.zip` ESRI Shapefiles.
    Returns one `ParsedFieldPlot` per polygonal feature found in the file.
    """
    filename, source_format, max_bytes = _validate_upload(uploaded_file)
    extension = Path(filename).suffix.lower()

    with tempfile.TemporaryDirectory(prefix="geomonitoring_import_") as tmp_dir_name:
        tmp_dir = Path(tmp_dir_name)
        stored_path = _write_upload_to_tempfile(
            uploaded_file=uploaded_file,
            suffix=extension,
            tmp_dir=tmp_dir,
            max_bytes=max_bytes,
        )
        datasource_path = _resolve_datasource_path(
            source_path=stored_path,
            source_format=source_format,
            tmp_dir=tmp_dir,
        )
        plots = _read_datasource_plots(datasource_path)

    return GeoImportResult(
        source_format=source_format,
        filename=filename,
        plots=plots,
    )


def parse_geojson_payload(
    payload: str | bytes | dict[str, Any],
    *,
    source_format: str = FieldPlot.SourceFormat.DRAWN,
    filename: str = "map_selection.geojson",
) -> GeoImportResult:
    """Validate an external GeoJSON payload with Pydantic and extract polygon plots.

    Intended for geometries drawn on the Leaflet map or JSON payloads submitted
    via APIs/agents, applying the same GDAL normalization and area checks as file uploads.
    """
    parsed_json = _decode_and_validate_geojson_schema(payload)
    serialized = json.dumps(parsed_json).encode("utf-8")

    max_bytes = _get_max_file_size_bytes()
    if len(serialized) > max_bytes:
        raise GeoImportError(
            "O payload GeoJSON excede o tamanho máximo permitido.",
            code="file_too_large",
        )

    with tempfile.TemporaryDirectory(prefix="geomonitoring_geojson_") as tmp_dir_name:
        geojson_path = Path(tmp_dir_name) / "payload.geojson"
        geojson_path.write_bytes(serialized)
        plots = _read_datasource_plots(geojson_path)

    return GeoImportResult(
        source_format=source_format,
        filename=filename,
        plots=plots,
    )


def _get_max_file_size_bytes() -> int:
    """Return the configured maximum upload size in bytes for geospatial files."""
    return int(getattr(settings, "GEOMONITORING_MAX_GEO_FILE_SIZE", DEFAULT_MAX_FILE_SIZE_BYTES))


def _get_max_plots_per_upload() -> int:
    """Return the maximum number of polygon plots allowed in a single import."""
    return int(getattr(settings, "GEOMONITORING_MAX_PLOTS_PER_UPLOAD", DEFAULT_MAX_PLOTS_PER_UPLOAD))


def _validate_upload(uploaded_file: Any) -> tuple[str, str, int]:
    """Validate upload presence, file extension, and declared size bounds."""
    if uploaded_file is None:
        raise GeoImportError("Nenhum arquivo geoespacial foi enviado.", code="missing_file")

    raw_name = getattr(uploaded_file, "name", "") or ""
    filename = Path(raw_name).name.strip()
    if not filename:
        raise GeoImportError("O arquivo enviado precisa ter um nome válido.", code="missing_filename")

    extension = Path(filename).suffix.lower()
    source_format = SUPPORTED_EXTENSIONS.get(extension)
    if source_format is None:
        raise GeoImportError(
            "Formato não suportado. Envie arquivos .geojson, .kml, .kmz ou .zip (Shapefile).",
            code="unsupported_extension",
        )

    max_bytes = _get_max_file_size_bytes()
    declared_size = getattr(uploaded_file, "size", None)
    if declared_size is not None:
        if declared_size <= 0:
            raise GeoImportError("O arquivo geoespacial enviado está vazio.", code="empty_file")
        if declared_size > max_bytes:
            max_mb = max_bytes / (1024 * 1024)
            raise GeoImportError(
                f"O arquivo excede o limite máximo de {max_mb:.0f} MB.",
                code="file_too_large",
            )

    return filename, source_format, max_bytes


def _write_upload_to_tempfile(
    *,
    uploaded_file: Any,
    suffix: str,
    tmp_dir: Path,
    max_bytes: int,
) -> Path:
    """Persist an uploaded file stream inside a temporary directory enforcing size caps."""
    if hasattr(uploaded_file, "seek"):
        try:
            uploaded_file.seek(0)
        except OSError:
            pass

    target_path = tmp_dir / f"upload{suffix}"
    written_bytes = 0

    with target_path.open("wb") as destination:
        if hasattr(uploaded_file, "chunks"):
            for chunk in uploaded_file.chunks():
                written_bytes += len(chunk)
                if written_bytes > max_bytes:
                    raise GeoImportError(
                        "O arquivo excede o tamanho máximo permitido.",
                        code="file_too_large",
                    )
                destination.write(chunk)
        else:
            content = uploaded_file.read(max_bytes + 1)
            if isinstance(content, str):
                content = content.encode("utf-8")
            written_bytes = len(content)
            if written_bytes > max_bytes:
                raise GeoImportError(
                    "O arquivo excede o tamanho máximo permitido.",
                    code="file_too_large",
                )
            destination.write(content)

    if written_bytes == 0:
        raise GeoImportError("O arquivo geoespacial enviado está vazio.", code="empty_file")

    return target_path


def _resolve_datasource_path(*, source_path: Path, source_format: str, tmp_dir: Path) -> Path:
    """Resolve the readable vector file path for GDAL, unpacking archives when needed."""
    if source_format in (FieldPlot.SourceFormat.GEOJSON, FieldPlot.SourceFormat.KML):
        return source_path

    extract_dir = tmp_dir / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)

    if source_format == FieldPlot.SourceFormat.KMZ:
        return _extract_kmz(source_path, extract_dir)

    if source_format == FieldPlot.SourceFormat.SHAPEFILE:
        return _extract_shapefile_zip(source_path, extract_dir)

    raise GeoImportError("Formato geoespacial não suportado.", code="unsupported_extension")


def _extract_safe_zip_entries(archive_path: Path, extract_dir: Path) -> list[Path]:
    """Safely extract regular files from a ZIP/KMZ archive guarding against bombs and traversal."""
    try:
        zip_ctx = zipfile.ZipFile(archive_path, "r")
    except zipfile.BadZipFile as exc:
        raise GeoImportError(
            "O arquivo compactado está corrompido ou não é um ZIP válido.",
            code="corrupted_archive",
        ) from exc

    extracted_files: list[Path] = []
    total_uncompressed = 0
    resolved_root = extract_dir.resolve()

    with zip_ctx as archive:
        infos = archive.infolist()
        if len(infos) > MAX_ARCHIVE_ENTRIES:
            raise GeoImportError(
                "O arquivo compactado contém arquivos em excesso.",
                code="archive_too_many_entries",
            )

        for info in infos:
            if info.is_dir():
                continue

            entry_path = Path(info.filename)
            if _should_ignore_archive_entry(entry_path):
                continue

            if _is_unsafe_archive_member(info, entry_path, extract_dir, resolved_root):
                raise GeoImportError(
                    "O arquivo compactado contém caminhos inválidos ou não permitidos.",
                    code="unsafe_archive_path",
                )

            destination = (extract_dir / entry_path).resolve()
            destination.parent.mkdir(parents=True, exist_ok=True)

            total_uncompressed = _copy_zip_member_with_limit(
                archive=archive,
                info=info,
                destination=destination,
                running_total=total_uncompressed,
            )
            extracted_files.append(destination)

    if not extracted_files:
        raise GeoImportError(
            "O arquivo compactado não contém arquivos válidos.",
            code="empty_archive",
        )

    return extracted_files


def _should_ignore_archive_entry(entry_path: Path) -> bool:
    """Ignore macOS metadata folders and AppleDouble resource fork files."""
    parts = entry_path.parts
    return "__MACOSX" in parts or entry_path.name.startswith("._")


def _is_unsafe_archive_member(
    info: zipfile.ZipInfo,
    entry_path: Path,
    extract_dir: Path,
    resolved_root: Path,
) -> bool:
    """Detect path traversal, absolute paths, and symbolic links inside ZIP archives."""
    mode = (info.external_attr >> 16) & 0o170000
    if stat.S_ISLNK(mode):
        return True
    if entry_path.is_absolute() or ".." in entry_path.parts:
        return True

    candidate = (extract_dir / entry_path).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError:
        return True
    return False


def _copy_zip_member_with_limit(
    *,
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    destination: Path,
    running_total: int,
) -> int:
    """Stream one archive entry to disk while enforcing the cumulative uncompressed byte limit."""
    with archive.open(info, "r") as src, destination.open("wb") as dst:
        while True:
            chunk = src.read(64 * 1024)
            if not chunk:
                break
            running_total += len(chunk)
            if running_total > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                raise GeoImportError(
                    "O conteúdo descompactado excede o limite de segurança permitido.",
                    code="archive_too_large",
                )
            dst.write(chunk)
    return running_total


def _extract_kmz(archive_path: Path, extract_dir: Path) -> Path:
    """Extract a `.kmz` archive and return the primary `.kml` path for GDAL."""
    extracted = _extract_safe_zip_entries(archive_path, extract_dir)
    kml_files = [path for path in extracted if path.suffix.lower() == ".kml"]

    if not kml_files:
        raise GeoImportError(
            "O arquivo .kmz não contém nenhum documento .kml interno.",
            code="missing_kml_in_kmz",
        )

    for path in kml_files:
        if path.parent == extract_dir and path.name.lower() == "doc.kml":
            return path

    if len(kml_files) > 1:
        raise GeoImportError(
            "O arquivo .kmz contém múltiplos arquivos .kml ambíguos sem um doc.kml principal.",
            code="ambiguous_kml_in_kmz",
        )

    return kml_files[0]


def _extract_shapefile_zip(archive_path: Path, extract_dir: Path) -> Path:
    """Extract a zipped ESRI Shapefile, verify required sidecars, and normalize casing."""
    extracted = _extract_safe_zip_entries(archive_path, extract_dir)
    shp_files = [path for path in extracted if path.suffix.lower() == ".shp"]

    if not shp_files:
        raise GeoImportError(
            "O arquivo .zip não contém um arquivo .shp (Shapefile).",
            code="missing_shp",
        )

    if len(shp_files) > 1:
        raise GeoImportError(
            "Envie um arquivo .zip contendo apenas um conjunto Shapefile (.shp).",
            code="ambiguous_shapefile",
        )

    shp_path = shp_files[0]
    sidecar_map = _collect_shapefile_sidecars(shp_path)

    missing_required = [
        ext for ext in REQUIRED_SHAPEFILE_EXTENSIONS if ext not in sidecar_map
    ]
    if missing_required:
        raise GeoImportError(
            "O Shapefile .zip precisa incluir os arquivos .shp, .shx e .dbf juntos na mesma pasta.",
            code="incomplete_shapefile",
        )

    # Normalize sibling filenames to a canonical lowercase stem so GDAL resolves
    # mixed-case exports (e.g. TALHAO.SHP + talhao.dbf) reliably on Linux.
    canonical_dir = shp_path.parent / "_normalized_shp"
    canonical_dir.mkdir(exist_ok=True)
    for ext, original_file in sidecar_map.items():
        original_file.replace(canonical_dir / f"plot{ext}")

    return canonical_dir / "plot.shp"


def _collect_shapefile_sidecars(shp_path: Path) -> dict[str, Path]:
    """Collect Shapefile sidecar paths matching the `.shp` stem case-insensitively."""
    target_stem = shp_path.stem.lower()
    allowed_exts = set(REQUIRED_SHAPEFILE_EXTENSIONS + OPTIONAL_SHAPEFILE_EXTENSIONS)
    sidecars: dict[str, Path] = {}

    for candidate in shp_path.parent.iterdir():
        if not candidate.is_file():
            continue
        ext = candidate.suffix.lower()
        if candidate.stem.lower() == target_stem and ext in allowed_exts:
            sidecars[ext] = candidate

    return sidecars


def _decode_and_validate_geojson_schema(payload: str | bytes | dict[str, Any]) -> dict[str, Any]:
    """Decode JSON text/dict and validate GeoJSON structure with Pydantic schemas."""
    if isinstance(payload, bytes):
        try:
            payload = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GeoImportError(
                "O conteúdo GeoJSON não está em UTF-8 válido.",
                code="invalid_json",
            ) from exc

    if isinstance(payload, str):
        try:
            data = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise GeoImportError(
                "O texto GeoJSON informado não é um JSON válido.",
                code="invalid_json",
            ) from exc
    elif isinstance(payload, dict):
        data = payload
    else:
        raise GeoImportError("Formato de payload GeoJSON inválido.", code="invalid_geojson_schema")

    if not isinstance(data, dict):
        raise GeoImportError("O GeoJSON precisa ser um objeto JSON.", code="invalid_geojson_schema")

    geojson_type = data.get("type")
    try:
        if geojson_type == "FeatureCollection":
            validated = ExternalGeoJSONFeatureCollection.model_validate(data)
            return validated.model_dump()
        if geojson_type == "Feature":
            validated = ExternalGeoJSONFeature.model_validate(data)
            return {
                "type": "FeatureCollection",
                "features": [validated.model_dump()],
            }
        validated = ExternalGeoJSONGeometry.model_validate(data)
        return {
            "type": "FeatureCollection",
            "features": [{"type": "Feature", "geometry": validated.model_dump(), "properties": {}}],
        }
    except ValidationError as exc:
        raise GeoImportError(
            "A estrutura do GeoJSON é inválida ou está incompleta.",
            code="invalid_geojson_schema",
        ) from exc


def _read_datasource_plots(datasource_path: Path) -> tuple[ParsedFieldPlot, ...]:
    """Open a vector file via GDAL DataSource and extract all polygonal plot features."""
    try:
        data_source = DataSource(str(datasource_path))
    except GDALException as exc:
        raise GeoImportError(
            "Não foi possível ler o arquivo geoespacial enviado. Verifique se o formato está válido.",
            code="gdal_open_error",
        ) from exc

    max_plots = _get_max_plots_per_upload()
    plots: list[ParsedFieldPlot] = []

    for layer in data_source:
        for feature in layer:
            multipolygon = _extract_feature_multipolygon(feature)
            if multipolygon is None:
                continue

            if len(plots) >= max_plots:
                raise GeoImportError(
                    f"O arquivo ultrapassa o limite de {max_plots} talhões por envio.",
                    code="too_many_plots",
                )

            try:
                area_ha = calculate_area_ha(multipolygon)
            except DjangoValidationError as exc:
                raise GeoImportError(
                    exc.messages[0]
                    if exc.messages
                    else "Um dos polígonos do arquivo possui área nula ou inválida.",
                    code="zero_area_polygon",
                ) from exc
            if area_ha <= Decimal("0.0000"):
                raise GeoImportError(
                    "Um dos polígonos do arquivo possui área nula ou muito pequena.",
                    code="zero_area_polygon",
                )

            suggested_name, attributes = _extract_feature_attributes(feature)
            plots.append(
                ParsedFieldPlot(
                    index=len(plots) + 1,
                    suggested_name=suggested_name,
                    attributes=attributes,
                    geom=multipolygon,
                    area_ha=area_ha,
                )
            )

    if not plots:
        raise GeoImportError(
            "Nenhum polígono de talhão foi encontrado no arquivo enviado.",
            code="no_polygons_found",
        )

    return tuple(plots)


def _extract_feature_multipolygon(feature: Any) -> MultiPolygon | None:
    """Convert one GDAL feature geometry to a valid 2D WGS84 MultiPolygon, or None if non-polygonal."""
    try:
        ogr_geom = feature.geom
    except GDALException:
        return None

    has_source_srs = ogr_geom.srs is not None
    if has_source_srs and ogr_geom.srid != TARGET_SRID:
        try:
            ogr_geom.transform(TARGET_SRID)
        except GDALException as exc:
            raise GeoImportError(
                "Não foi possível converter o sistema de coordenadas do arquivo para WGS84.",
                code="crs_transform_error",
            ) from exc

    try:
        geos_geom = ogr_geom.geos
    except (GDALException, GEOSException) as exc:
        raise GeoImportError(
            "Uma geometria do arquivo não pôde ser interpretada.",
            code="invalid_geometry",
        ) from exc

    polygons = _collect_polygons(geos_geom)
    if not polygons:
        return None

    multipolygon = MultiPolygon(polygons, srid=TARGET_SRID)
    if not has_source_srs:
        _validate_wgs84_bounds(multipolygon)

    # Strip Z coordinates / normalize SRID before buffer(0) runs on self-intersections
    try:
        multipolygon = normalize_to_multipolygon(multipolygon, validate_topology=False)
    except DjangoValidationError as exc:
        raise GeoImportError(
            exc.messages[0] if exc.messages else "Uma geometria do arquivo é inválida.",
            code="invalid_geometry",
        ) from exc
    return _ensure_valid_multipolygon(multipolygon)


def _collect_polygons(geos_geom: GEOSGeometry) -> list[Polygon]:
    """Extract all non-empty Polygon parts from a Polygon, MultiPolygon, or GeometryCollection."""
    if geos_geom.empty:
        return []
    if isinstance(geos_geom, Polygon):
        return [geos_geom]
    if isinstance(geos_geom, MultiPolygon):
        return [part for part in geos_geom if isinstance(part, Polygon) and not part.empty]
    if geos_geom.geom_type == "GeometryCollection":
        collected: list[Polygon] = []
        for member in geos_geom:
            collected.extend(_collect_polygons(member))
        return collected
    return []


def _validate_wgs84_bounds(geom: GEOSGeometry) -> None:
    """Reject projected coordinates when a vector file (e.g. Shapefile) lacks a `.prj` CRS."""
    min_lon, min_lat, max_lon, max_lat = geom.extent
    if min_lon < -180.0 or max_lon > 180.0 or min_lat < -90.0 or max_lat > 90.0:
        raise GeoImportError(
            "Coordenadas fora do padrão WGS84 sem arquivo de projeção (.prj). "
            "Exporte em WGS84/SIRGAS 2000 ou inclua o .prj no Shapefile.",
            code="missing_crs",
        )


def _ensure_valid_multipolygon(multipolygon: MultiPolygon) -> MultiPolygon:
    """Repair minor self-intersections with buffer(0) or raise GeoImportError if still invalid."""
    if multipolygon.empty:
        raise GeoImportError("O arquivo contém uma geometria de polígono vazia.", code="empty_geometry")

    if multipolygon.valid:
        return multipolygon

    try:
        repaired = multipolygon.buffer(0)
    except GEOSException as exc:
        raise GeoImportError(
            "Polígono inválido com autointerseção que não pôde ser reparado.",
            code="invalid_geometry",
        ) from exc

    polygons = _collect_polygons(repaired)
    if not polygons:
        raise GeoImportError(
            "Polígono inválido com autointerseção que não pôde ser reparado.",
            code="invalid_geometry",
        )

    try:
        repaired_multi = normalize_to_multipolygon(MultiPolygon(polygons, srid=TARGET_SRID))
    except DjangoValidationError as exc:
        raise GeoImportError(
            exc.messages[0] if exc.messages else "Polígono inválido com autointerseção no arquivo enviado.",
            code="invalid_geometry",
        ) from exc

    if repaired_multi.empty or not repaired_multi.valid:
        raise GeoImportError(
            "Polígono inválido com autointerseção no arquivo enviado.",
            code="invalid_geometry",
        )
    return repaired_multi


def _extract_feature_attributes(feature: Any) -> tuple[str, dict[str, Any]]:
    """Extract cleaned feature attributes and pick the best human-readable plot name."""
    attributes: dict[str, Any] = {}
    normalized_lookup: dict[str, str] = {}

    for field_name in feature.fields:
        try:
            raw_value = feature.get(field_name)
        except (GDALException, UnicodeDecodeError):
            continue

        cleaned_value = _clean_attribute_value(raw_value)
        attributes[field_name] = cleaned_value

        if cleaned_value not in (None, ""):
            normalized_key = _normalize_attribute_key(field_name)
            normalized_lookup.setdefault(normalized_key, str(cleaned_value))

    suggested_name = ""
    for candidate in NAME_ATTRIBUTE_CANDIDATES:
        if candidate in normalized_lookup:
            suggested_name = normalized_lookup[candidate][:MAX_PLOT_NAME_LENGTH].strip()
            break

    return suggested_name, attributes


def _clean_attribute_value(value: Any) -> Any:
    """Normalize GDAL field values into clean Python primitives safe for serialization."""
    if isinstance(value, bytes):
        for encoding in ("utf-8", "latin-1"):
            try:
                return value.decode(encoding).strip()
            except UnicodeDecodeError:
                continue
        return ""
    if isinstance(value, str):
        return value.strip()
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _normalize_attribute_key(key: str) -> str:
    """Fold case, whitespace, and diacritics so attribute matching handles PT-BR variants."""
    nfkd = unicodedata.normalize("NFKD", key.strip().lower())
    ascii_only = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return ascii_only.replace(" ", "_")
