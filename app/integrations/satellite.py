"""Google Earth Engine connector and provider-agnostic satellite extraction helpers.

Implements the `SatelliteProvider` Protocol defined in `integrations.satellite_types`
using Google Earth Engine (Sentinel-2 + Cloud Score+, Sentinel-1 SAR linear power,
MapBiomas annual land use, and CHIRPS + ERA5-Land farm climate).
"""

from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import json
import math
from pathlib import Path
from typing import Any

from django.conf import settings

from integrations.satellite_types import (
    FarmClimatePayload,
    IndexSummaryStats,
    LandUseYearPayload,
    OpticalObservationPayload,
    PlotLandUseHistoryPayload,
    QUANT_2,
    QUANT_4,
    SarObservationPayload,
    SatelliteConfigurationError,
    SatelliteDateRange,
    SatelliteFarmPointTarget,
    SatelliteIntegrationError,
    SatellitePayloadError,
    SatellitePlotTarget,
    SatelliteProviderConfig,
    SatelliteUnavailableError,
    quantize_decimal,
)

S2_COLLECTION_ID = "COPERNICUS/S2_SR_HARMONIZED"
CLOUD_SCORE_PLUS_COLLECTION_ID = "GOOGLE/CLOUD_SCORE_PLUS/V1/S2_HARMONIZED"
S1_FLOAT_COLLECTION_ID = "COPERNICUS/S1_GRD_FLOAT"
CHIRPS_COLLECTION_ID = "UCSB-CHG/CHIRPS/DAILY"
ERA5_LAND_COLLECTION_ID = "ECMWF/ERA5_LAND/DAILY_AGGR"

OPTICAL_INDEX_NAMES: tuple[str, ...] = ("ndvi", "ndre", "evi", "ndmi", "bsi", "nbr")

# MapBiomas Collection 9 (Brazil) land-use class buckets.
MAPBIOMAS_NATIVE_VEG_CODES: frozenset[int] = frozenset({3, 4, 5, 6, 11, 12, 29, 32, 49, 50})
MAPBIOMAS_PASTURE_CODES: frozenset[int] = frozenset({15})
MAPBIOMAS_AGRICULTURE_CODES: frozenset[int] = frozenset(
    {18, 19, 20, 35, 36, 39, 40, 41, 46, 47, 48, 62}
)

DEFAULT_LAND_USE_START_YEAR = 2015
EUDR_BASELINE_YEAR = 2020
EUDR_MIN_BASELINE_NATIVE_PCT = Decimal("5.00")
EUDR_MIN_LOSS_ALERT_PCT = Decimal("2.00")


def _iter_chunks[T](items: Sequence[T], chunk_size: int) -> Iterable[Sequence[T]]:
    """Yield slices of at most `chunk_size` elements from `items`."""
    size = max(1, chunk_size)
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _linear_to_db(linear_value: float | None) -> Decimal | None:
    """Convert positive linear SAR backscatter power to decibels (10 * log10(x))."""
    if linear_value is None or linear_value <= 0:
        return None
    return quantize_decimal(10.0 * math.log10(linear_value), QUANT_4)


def _compute_dp_rvi(vv_linear: float | None, vh_linear: float | None) -> Decimal | None:
    """Compute dual-pol Radar Vegetation Index `4 * VH / (VV + VH)` from linear power."""
    if vv_linear is None or vh_linear is None or vv_linear < 0 or vh_linear < 0:
        return None
    denominator = vv_linear + vh_linear
    if denominator <= 0:
        return None
    return quantize_decimal((4.0 * vh_linear) / denominator, QUANT_4)


def _ms_to_utc_date(timestamp_ms: Any) -> date | None:
    """Convert an Earth Engine `system:time_start` millisecond timestamp to a UTC date."""
    if timestamp_ms is None:
        return None
    try:
        seconds = float(timestamp_ms) / 1000.0
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(seconds, tz=UTC).date()


def _safe_int(value: Any, default: int = 0) -> int:
    """Convert numeric GEE reduction counts to integer safely."""
    if value is None:
        return default
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _extract_index_stats(props: dict[str, Any], index_name: str) -> IndexSummaryStats:
    """Build an `IndexSummaryStats` object from flattened GEE `reduceRegions` keys."""
    return IndexSummaryStats(
        mean=quantize_decimal(props.get(f"{index_name}_mean"), QUANT_4),
        std_dev=quantize_decimal(props.get(f"{index_name}_stdDev"), QUANT_4),
        p10=quantize_decimal(props.get(f"{index_name}_p10"), QUANT_4),
        p50=quantize_decimal(props.get(f"{index_name}_p50"), QUANT_4),
        p90=quantize_decimal(props.get(f"{index_name}_p90"), QUANT_4),
    )


def _summarize_land_use_year(
    year: int,
    histogram: dict[str, Any],
    *,
    scale_m: int,
) -> LandUseYearPayload:
    """Aggregate one MapBiomas `frequencyHistogram` dictionary into land-use buckets."""
    pixel_area_ha = (scale_m * scale_m) / 10_000.0
    counts_by_code: dict[int, float] = {}
    for raw_code, raw_count in histogram.items():
        if raw_code == "null" or raw_count is None:
            continue
        try:
            code = int(float(raw_code))
            count = float(raw_count)
        except (TypeError, ValueError):
            continue
        if count > 0:
            counts_by_code[code] = counts_by_code.get(code, 0.0) + count

    total_pixels = sum(counts_by_code.values())
    total_area_ha = total_pixels * pixel_area_ha
    if total_pixels <= 0:
        return LandUseYearPayload(
            year=year,
            total_area_ha=Decimal("0.00"),
            native_veg_ha=Decimal("0.00"),
            native_veg_pct=Decimal("0.00"),
            agriculture_pct=Decimal("0.00"),
            pasture_pct=Decimal("0.00"),
            other_pct=Decimal("0.00"),
        )

    native_px = sum(c for code, c in counts_by_code.items() if code in MAPBIOMAS_NATIVE_VEG_CODES)
    pasture_px = sum(c for code, c in counts_by_code.items() if code in MAPBIOMAS_PASTURE_CODES)
    agri_px = sum(c for code, c in counts_by_code.items() if code in MAPBIOMAS_AGRICULTURE_CODES)

    native_pct = quantize_decimal((native_px / total_pixels) * 100.0, QUANT_2) or Decimal("0.00")
    pasture_pct = quantize_decimal((pasture_px / total_pixels) * 100.0, QUANT_2) or Decimal("0.00")
    agri_pct = quantize_decimal((agri_px / total_pixels) * 100.0, QUANT_2) or Decimal("0.00")
    other_pct = max(Decimal("0.00"), Decimal("100.00") - native_pct - pasture_pct - agri_pct)

    breakdown_ha = {
        str(code): round(count * pixel_area_ha, 4)
        for code, count in sorted(counts_by_code.items())
    }
    breakdown_pct = {
        str(code): round((count / total_pixels) * 100.0, 2)
        for code, count in sorted(counts_by_code.items())
    }

    return LandUseYearPayload(
        year=year,
        total_area_ha=quantize_decimal(total_area_ha, QUANT_2) or Decimal("0.00"),
        native_veg_ha=quantize_decimal(native_px * pixel_area_ha, QUANT_2) or Decimal("0.00"),
        native_veg_pct=native_pct,
        agriculture_pct=agri_pct,
        pasture_pct=pasture_pct,
        other_pct=other_pct,
        class_breakdown_ha=breakdown_ha,
        class_breakdown_pct=breakdown_pct,
    )


def _evaluate_eudr_summary(
    years: Sequence[LandUseYearPayload],
) -> tuple[Decimal | None, int | None, Decimal | None, Decimal | None, bool]:
    """Compute post-2020 native vegetation loss and EUDR deforestation conversion alert."""
    if not years:
        return None, None, None, None, False

    sorted_years = sorted(years, key=lambda item: item.year)
    latest = sorted_years[-1]
    baseline_2020 = next((item for item in sorted_years if item.year == EUDR_BASELINE_YEAR), None)
    if baseline_2020 is None:
        return None, latest.year, latest.native_veg_pct, None, False

    loss_pct = quantize_decimal(
        max(Decimal("0.00"), baseline_2020.native_veg_pct - latest.native_veg_pct),
        QUANT_2,
    )
    alert = bool(
        latest.year > EUDR_BASELINE_YEAR
        and baseline_2020.native_veg_pct >= EUDR_MIN_BASELINE_NATIVE_PCT
        and loss_pct is not None
        and loss_pct >= EUDR_MIN_LOSS_ALERT_PCT
    )
    return (
        baseline_2020.native_veg_pct,
        latest.year,
        latest.native_veg_pct,
        loss_pct,
        alert,
    )


def build_default_gee_config() -> SatelliteProviderConfig:
    """Build default `SatelliteProviderConfig` from Django settings."""
    return SatelliteProviderConfig(
        key_path=getattr(settings, "GEE_PRIVATE_KEY_PATH", ""),
        service_account_email=getattr(settings, "GEE_SERVICE_ACCOUNT_EMAIL", ""),
    )


class GoogleEarthEngineConnector:
    """Decoupled Google Earth Engine client implementing `SatelliteProvider`."""

    provider_name = "gee"

    def __init__(
        self,
        config: SatelliteProviderConfig | None = None,
        *,
        ee_module: Any | None = None,
    ) -> None:
        self.config = config or build_default_gee_config()
        self._ee = ee_module
        self._initialized = ee_module is not None

    def _load_service_account_metadata(self) -> tuple[str, str]:
        """Read and validate Service Account email and GCP project ID from JSON key."""
        key_path = (self.config.key_path or "").strip()
        if not key_path:
            raise SatelliteConfigurationError(
                "GEE_PRIVATE_KEY_PATH não configurado para acessar o Google Earth Engine.",
                provider=self.provider_name,
            )

        path_obj = Path(key_path)
        if not path_obj.is_file():
            raise SatelliteConfigurationError(
                f"Arquivo de credenciais do Earth Engine não encontrado: {key_path}",
                provider=self.provider_name,
            )

        try:
            payload = json.loads(path_obj.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SatelliteConfigurationError(
                "Falha ao ler o JSON da conta de serviço do Earth Engine.",
                provider=self.provider_name,
            ) from exc

        email = (self.config.service_account_email or payload.get("client_email") or "").strip()
        project_id = (self.config.project_id or payload.get("project_id") or "").strip()
        if not email or not project_id:
            raise SatelliteConfigurationError(
                "Credenciais GEE incompletas: 'client_email' e 'project_id' são obrigatórios.",
                provider=self.provider_name,
            )
        return email, project_id

    def _ensure_initialized(self) -> Any:
        """Lazily authenticate and initialize the `ee` SDK once per connector instance."""
        if self._initialized and self._ee is not None:
            return self._ee

        try:
            import ee
        except ImportError as exc:
            raise SatelliteConfigurationError(
                "Pacote 'earthengine-api' não instalado no ambiente.",
                provider=self.provider_name,
            ) from exc

        email, project_id = self._load_service_account_metadata()
        try:
            credentials = ee.ServiceAccountCredentials(email, self.config.key_path)
            ee.Initialize(credentials=credentials, project=project_id)
            ee.data.setDeadline(self.config.ee_deadline_ms)
        except Exception as exc:
            raise SatelliteUnavailableError(
                f"Falha ao inicializar sessão no Google Earth Engine: {exc}",
                provider=self.provider_name,
            ) from exc

        self._ee = ee
        self._initialized = True
        return ee

    def _execute_ee(self, callable_fn: Callable[[], Any], operation: str) -> Any:
        """Run a synchronous Earth Engine computation and normalize transient errors."""
        try:
            return callable_fn()
        except SatelliteIntegrationError:
            raise
        except Exception as exc:
            raise SatelliteUnavailableError(
                f"Erro ao consultar Google Earth Engine ({operation}): {exc}",
                provider=self.provider_name,
            ) from exc

    def _build_buffered_feature(self, ee: Any, target: SatellitePlotTarget) -> tuple[Any, Any]:
        """Return `(ee.Feature, ee.Geometry)` applying safe negative interior buffering."""
        raw_geom = ee.Geometry(target.geojson_geometry)
        requested_buffer = (
            target.edge_buffer_m if target.edge_buffer_m is not None else self.config.edge_buffer_m
        )
        if requested_buffer >= 0:
            feature = ee.Feature(
                raw_geom,
                {"plot_id": str(target.plot_id), "buffer_applied_m": 0.0},
            )
            return feature, raw_geom

        buffered = raw_geom.buffer(requested_buffer)
        raw_area = raw_geom.area(10)
        buffered_area = buffered.area(10)
        keep_buffered = buffered_area.gt(0).And(
            buffered_area.divide(raw_area.max(1.0)).gte(self.config.min_buffered_area_ratio)
        )
        final_geom = ee.Geometry(ee.Algorithms.If(keep_buffered, buffered, raw_geom))
        applied_buffer = ee.Number(ee.Algorithms.If(keep_buffered, requested_buffer, 0.0))
        feature = ee.Feature(
            final_geom,
            {"plot_id": str(target.plot_id), "buffer_applied_m": applied_buffer},
        )
        return feature, raw_geom

    def _build_s2_composite(
        self,
        ee: Any,
        batch_bounds: Any,
        window: SatelliteDateRange,
        threshold: float,
    ) -> tuple[Any, int, str]:
        """Build a Cloud Score+ masked Sentinel-2 multispectral composite for a window."""
        start_iso = window.start_date.isoformat()
        end_exclusive = (window.end_date + timedelta(days=1)).isoformat()
        cs_band = self.config.cloud_score_band

        s2_base = self._execute_ee(
            lambda: ee.ImageCollection(S2_COLLECTION_ID)
            .filterBounds(batch_bounds)
            .filterDate(start_iso, end_exclusive),
            "s2_filter_collection",
        )
        scene_count = _safe_int(
            self._execute_ee(lambda: s2_base.size().getInfo(), "s2_scene_count")
        )
        if scene_count <= 0:
            return None, 0, ""

        cs_col = (
            ee.ImageCollection(CLOUD_SCORE_PLUS_COLLECTION_ID)
            .filterBounds(batch_bounds)
            .filterDate(start_iso, end_exclusive)
        )
        linked = s2_base.linkCollection(cs_col, [cs_band])

        def _add_indices(image: Any) -> Any:
            b2 = image.select("B2").divide(10_000.0)
            b4 = image.select("B4").divide(10_000.0)
            b8 = image.select("B8").divide(10_000.0)

            ndvi = image.normalizedDifference(["B8", "B4"]).rename("ndvi")
            ndre = image.normalizedDifference(["B8", "B5"]).rename("ndre")
            ndmi = image.normalizedDifference(["B8", "B11"]).rename("ndmi")
            nbr = image.normalizedDifference(["B8", "B12"]).rename("nbr")
            bsi = image.expression(
                "((swir1 + red) - (nir + blue)) / ((swir1 + red) + (nir + blue))",
                {
                    "swir1": image.select("B11"),
                    "red": image.select("B4"),
                    "nir": image.select("B8"),
                    "blue": image.select("B2"),
                },
            ).rename("bsi")
            evi = image.expression(
                "2.5 * ((nir - red) / (nir + 6.0 * red - 7.5 * blue + 1.0))",
                {"nir": b8, "red": b4, "blue": b2},
            ).rename("evi")
            acq_ms = image.metadata("system:time_start").rename("acq_ms")
            return image.addBands([ndvi, ndre, evi, ndmi, bsi, nbr, acq_ms])

        mosaic = linked.map(_add_indices).qualityMosaic(cs_band)
        footprint = mosaic.select("B8").mask()
        clear_mask = mosaic.select(cs_band).gte(threshold).And(footprint)
        clear_flag = clear_mask.rename("clear_flag").updateMask(footprint)

        masked_indices = mosaic.select([*OPTICAL_INDEX_NAMES, "acq_ms"]).updateMask(clear_mask)
        composite = masked_indices.addBands(clear_flag)
        latest_scene_id = str(
            self._execute_ee(
                lambda: s2_base.sort("system:time_start", False).first().get("system:index").getInfo(),
                "s2_latest_scene_id",
            )
            or ""
        )
        return composite, scene_count, latest_scene_id

    def fetch_optical_observations(
        self,
        targets: Sequence[SatellitePlotTarget],
        window: SatelliteDateRange,
        *,
        cloud_score_threshold: float | None = None,
    ) -> list[OpticalObservationPayload]:
        """Extract Cloud Score+ filtered Sentinel-2 multispectral stats per plot."""
        if not targets:
            return []

        ee = self._ensure_initialized()
        threshold = (
            cloud_score_threshold
            if cloud_score_threshold is not None
            else self.config.cloud_score_threshold
        )
        if not (0.0 <= threshold <= 1.0):
            raise SatellitePayloadError(
                "cloud_score_threshold deve estar entre 0 e 1.",
                provider=self.provider_name,
            )

        results: list[OpticalObservationPayload] = []
        reducer = (
            ee.Reducer.mean()
            .combine(ee.Reducer.stdDev(), sharedInputs=True)
            .combine(ee.Reducer.percentile([10, 50, 90]), sharedInputs=True)
            .combine(ee.Reducer.count(), sharedInputs=True)
        )

        for chunk in _iter_chunks(targets, self.config.batch_size):
            features, raw_geoms = zip(
                *(self._build_buffered_feature(ee, target) for target in chunk),
                strict=True,
            )
            batch_bounds = ee.FeatureCollection(list(raw_geoms)).geometry().bounds()
            composite, scene_count, latest_scene_id = self._build_s2_composite(
                ee,
                batch_bounds,
                window,
                threshold,
            )
            if composite is None or scene_count == 0:
                for target in chunk:
                    requested_buf = (
                        target.edge_buffer_m
                        if target.edge_buffer_m is not None
                        else self.config.edge_buffer_m
                    )
                    results.append(
                        OpticalObservationPayload(
                            plot_id=str(target.plot_id),
                            window_start=window.start_date,
                            window_end=window.end_date,
                            valid_pixel_pct=Decimal("0.00"),
                            cloud_score_threshold=quantize_decimal(threshold, QUANT_2) or Decimal("0.65"),
                            scale_m=self.config.optical_scale_m,
                            buffer_applied_m=quantize_decimal(requested_buf, QUANT_2) or Decimal("0.00"),
                        )
                    )
                continue

            reduced = composite.reduceRegions(
                collection=ee.FeatureCollection(list(features)),
                reducer=reducer,
                scale=self.config.optical_scale_m,
            )
            fc_dict = self._execute_ee(lambda: reduced.getInfo(), "s2_reduce_regions")
            raw_features = (fc_dict or {}).get("features", [])
            for feat in raw_features:
                props = feat.get("properties") or {}
                total_pixels = _safe_int(props.get("clear_flag_count"))
                valid_pixels = _safe_int(props.get("ndvi_count"))
                clear_ratio = props.get("clear_flag_mean")
                valid_pct = (
                    quantize_decimal(float(clear_ratio) * 100.0, QUANT_2)
                    if clear_ratio is not None
                    else (
                        quantize_decimal((valid_pixels / total_pixels) * 100.0, QUANT_2)
                        if total_pixels > 0
                        else Decimal("0.00")
                    )
                )
                payload = OpticalObservationPayload.model_validate(
                    {
                        "plot_id": str(props.get("plot_id", "")),
                        "window_start": window.start_date,
                        "window_end": window.end_date,
                        "acquired_date": _ms_to_utc_date(props.get("acq_ms_p50")),
                        "satellite": "Sentinel-2",
                        "source": self.provider_name,
                        "scene_id": latest_scene_id,
                        "total_pixels": total_pixels,
                        "valid_pixels": valid_pixels,
                        "valid_pixel_pct": valid_pct or Decimal("0.00"),
                        "cloud_score_threshold": quantize_decimal(threshold, QUANT_2),
                        "scale_m": self.config.optical_scale_m,
                        "buffer_applied_m": quantize_decimal(props.get("buffer_applied_m"), QUANT_2)
                        or Decimal("0.00"),
                        **{name: _extract_index_stats(props, name) for name in OPTICAL_INDEX_NAMES},
                    }
                )
                results.append(payload)

        return results

    def fetch_sar_observations(
        self,
        targets: Sequence[SatellitePlotTarget],
        window: SatelliteDateRange,
    ) -> list[SarObservationPayload]:
        """Extract Sentinel-1 (`S1_GRD_FLOAT`) backscatter separated by orbital pass."""
        if not targets:
            return []

        ee = self._ensure_initialized()
        start_iso = window.start_date.isoformat()
        end_exclusive = (window.end_date + timedelta(days=1)).isoformat()
        reducer = ee.Reducer.mean().combine(ee.Reducer.count(), sharedInputs=True)

        deduped: dict[tuple[str, date, str, int | None], SarObservationPayload] = {}
        for chunk in _iter_chunks(targets, self.config.batch_size):
            features, raw_geoms = zip(
                *(self._build_buffered_feature(ee, target) for target in chunk),
                strict=True,
            )
            fc = ee.FeatureCollection(list(features))
            batch_bounds = ee.FeatureCollection(list(raw_geoms)).geometry().bounds()

            s1_col = (
                ee.ImageCollection(S1_FLOAT_COLLECTION_ID)
                .filterBounds(batch_bounds)
                .filterDate(start_iso, end_exclusive)
                .filter(ee.Filter.eq("instrumentMode", "IW"))
                .filter(ee.Filter.listContains("transmitterReceiverPolarisation", "VV"))
                .filter(ee.Filter.listContains("transmitterReceiverPolarisation", "VH"))
            )
            scene_count = _safe_int(
                self._execute_ee(lambda: s1_col.size().getInfo(), "s1_scene_count")
            )
            if scene_count <= 0:
                continue

            def _reduce_s1_image(image: Any) -> Any:
                reduced = image.select(["VV", "VH"]).reduceRegions(
                    collection=fc,
                    reducer=reducer,
                    scale=self.config.sar_scale_m,
                )
                orbit_pass = image.get("orbitProperties_pass")
                rel_orbit = image.get("relativeOrbitNumber_start")
                scene_id = image.get("system:index")
                time_start = image.get("system:time_start")
                return reduced.map(
                    lambda feat: feat.set(
                        {
                            "orbit_pass": orbit_pass,
                            "relative_orbit_number": rel_orbit,
                            "scene_id": scene_id,
                            "time_start": time_start,
                        }
                    )
                )

            flattened = s1_col.map(_reduce_s1_image).flatten()
            fc_dict = self._execute_ee(lambda: flattened.getInfo(), "s1_reduce_regions")
            for feat in (fc_dict or {}).get("features", []):
                props = feat.get("properties") or {}
                acquired = _ms_to_utc_date(props.get("time_start"))
                orbit_pass = props.get("orbit_pass")
                valid_pixels = _safe_int(props.get("VH_count") or props.get("VV_count"))
                vv_lin = props.get("VV_mean")
                vh_lin = props.get("VH_mean")
                if acquired is None or orbit_pass not in {"ASCENDING", "DESCENDING"}:
                    continue
                if valid_pixels <= 0 or (vv_lin is None and vh_lin is None):
                    continue

                vv_db = _linear_to_db(vv_lin)
                vh_db = _linear_to_db(vh_lin)
                vh_vv_diff = (
                    quantize_decimal(vh_db - vv_db, QUANT_4)
                    if (vh_db is not None and vv_db is not None)
                    else None
                )
                rel_orbit = (
                    _safe_int(props.get("relative_orbit_number"))
                    if props.get("relative_orbit_number") is not None
                    else None
                )
                payload = SarObservationPayload.model_validate(
                    {
                        "plot_id": str(props.get("plot_id", "")),
                        "acquired_date": acquired,
                        "satellite": "Sentinel-1",
                        "source": self.provider_name,
                        "scene_id": str(props.get("scene_id") or ""),
                        "orbit_pass": orbit_pass,
                        "relative_orbit_number": rel_orbit,
                        "valid_pixels": valid_pixels,
                        "vv_linear": vv_lin,
                        "vh_linear": vh_lin,
                        "vv_db": vv_db,
                        "vh_db": vh_db,
                        "vh_vv_diff_db": vh_vv_diff,
                        "dp_rvi": _compute_dp_rvi(vv_lin, vh_lin),
                    }
                )
                dedup_key = (payload.plot_id, payload.acquired_date, payload.orbit_pass, rel_orbit)
                existing = deduped.get(dedup_key)
                if existing is None or payload.valid_pixels > existing.valid_pixels:
                    deduped[dedup_key] = payload

        return sorted(deduped.values(), key=lambda item: (item.plot_id, item.acquired_date))

    def fetch_land_use_history(
        self,
        targets: Sequence[SatellitePlotTarget],
        *,
        years: Sequence[int] | None = None,
    ) -> list[PlotLandUseHistoryPayload]:
        """Extract annual MapBiomas land-use breakdown and post-2020 EUDR conversion alert."""
        if not targets:
            return []

        ee = self._ensure_initialized()
        mb_image = ee.Image(self.config.mapbiomas_asset_id)
        available_bands = self._execute_ee(
            lambda: mb_image.bandNames().getInfo(),
            "mapbiomas_band_names",
        )
        available_years: dict[int, str] = {}
        for band in available_bands or []:
            if isinstance(band, str) and band.startswith("classification_"):
                suffix = band.removeprefix("classification_")
                if suffix.isdigit():
                    available_years[int(suffix)] = band

        if years is not None:
            selected_years = sorted({int(y) for y in years if int(y) in available_years})
        else:
            selected_years = sorted(y for y in available_years if y >= DEFAULT_LAND_USE_START_YEAR)

        if not selected_years:
            return [
                PlotLandUseHistoryPayload(
                    plot_id=str(target.plot_id),
                    collection=self.config.mapbiomas_collection_label,
                    asset_id=self.config.mapbiomas_asset_id,
                )
                for target in targets
            ]

        selected_bands = [available_years[y] for y in selected_years]
        selected_image = mb_image.select(selected_bands)
        reducer = ee.Reducer.frequencyHistogram()

        results: list[PlotLandUseHistoryPayload] = []
        for chunk in _iter_chunks(targets, self.config.batch_size):
            features = [
                ee.Feature(ee.Geometry(target.geojson_geometry), {"plot_id": str(target.plot_id)})
                for target in chunk
            ]
            reduced = selected_image.reduceRegions(
                collection=ee.FeatureCollection(features),
                reducer=reducer,
                scale=self.config.land_use_scale_m,
            )
            fc_dict = self._execute_ee(lambda: reduced.getInfo(), "mapbiomas_reduce_regions")
            for feat in (fc_dict or {}).get("features", []):
                props = feat.get("properties") or {}
                plot_id = str(props.get("plot_id", ""))
                year_rows: list[LandUseYearPayload] = []
                for year in selected_years:
                    band_name = available_years[year]
                    raw_hist = props.get(band_name)
                    if not isinstance(raw_hist, dict) and len(selected_years) == 1:
                        raw_hist = props.get("histogram")
                    if isinstance(raw_hist, dict):
                        year_rows.append(
                            _summarize_land_use_year(
                                year,
                                raw_hist,
                                scale_m=self.config.land_use_scale_m,
                            )
                        )

                (
                    baseline_2020_pct,
                    latest_year,
                    latest_native_pct,
                    loss_pct,
                    eudr_alert,
                ) = _evaluate_eudr_summary(year_rows)
                results.append(
                    PlotLandUseHistoryPayload(
                        plot_id=plot_id,
                        collection=self.config.mapbiomas_collection_label,
                        asset_id=self.config.mapbiomas_asset_id,
                        years=year_rows,
                        native_veg_pct_2020=baseline_2020_pct,
                        latest_year=latest_year,
                        latest_native_veg_pct=latest_native_pct,
                        post_2020_native_veg_loss_pct=loss_pct,
                        eudr_conversion_alert=eudr_alert,
                    )
                )

        return results

    def fetch_farm_climate(
        self,
        targets: Sequence[SatelliteFarmPointTarget],
        window: SatelliteDateRange,
    ) -> list[FarmClimatePayload]:
        """Extract farm-level CHIRPS rainfall and ERA5-Land temperature/evaporation."""
        if not targets:
            return []

        ee = self._ensure_initialized()
        start_iso = window.start_date.isoformat()
        end_exclusive = (window.end_date + timedelta(days=1)).isoformat()

        results: list[FarmClimatePayload] = []
        for chunk in _iter_chunks(targets, self.config.batch_size):
            features = [
                ee.Feature(
                    ee.Geometry.Point([target.longitude, target.latitude]).buffer(
                        target.buffer_radius_m
                    ),
                    {"farm_id": str(target.farm_id)},
                )
                for target in chunk
            ]
            fc = ee.FeatureCollection(features)
            batch_bounds = fc.geometry().bounds()

            chirps_col = (
                ee.ImageCollection(CHIRPS_COLLECTION_ID)
                .filterBounds(batch_bounds)
                .filterDate(start_iso, end_exclusive)
                .select("precipitation")
            )
            chirps_count = _safe_int(
                self._execute_ee(lambda: chirps_col.size().getInfo(), "chirps_count")
            )
            chirps_by_farm: dict[str, dict[str, Any]] = {}
            if chirps_count > 0:
                chirps_img = chirps_col.sum().rename("rain_chirps_mm")
                chirps_fc = self._execute_ee(
                    lambda: chirps_img.reduceRegions(
                        collection=fc,
                        reducer=ee.Reducer.mean(),
                        scale=self.config.climate_scale_m,
                    ).getInfo(),
                    "chirps_reduce_regions",
                )
                for feat in (chirps_fc or {}).get("features", []):
                    props = feat.get("properties") or {}
                    chirps_by_farm[str(props.get("farm_id", ""))] = props

            era5_col = (
                ee.ImageCollection(ERA5_LAND_COLLECTION_ID)
                .filterBounds(batch_bounds)
                .filterDate(start_iso, end_exclusive)
            )
            era5_count = _safe_int(
                self._execute_ee(lambda: era5_col.size().getInfo(), "era5_count")
            )
            era5_by_farm: dict[str, dict[str, Any]] = {}
            if era5_count > 0:
                era5_img = ee.Image.cat(
                    [
                        era5_col.select("total_precipitation_sum")
                        .sum()
                        .multiply(1_000.0)
                        .rename("rain_era5_mm"),
                        era5_col.select("temperature_2m")
                        .mean()
                        .subtract(273.15)
                        .rename("temp_mean_c"),
                        era5_col.select("temperature_2m_min")
                        .min()
                        .subtract(273.15)
                        .rename("temp_min_c"),
                        era5_col.select("temperature_2m_max")
                        .max()
                        .subtract(273.15)
                        .rename("temp_max_c"),
                        era5_col.select("total_evaporation_sum")
                        .sum()
                        .multiply(-1_000.0)
                        .rename("evaporation_era5_mm"),
                    ]
                )
                era5_fc = self._execute_ee(
                    lambda: era5_img.reduceRegions(
                        collection=fc,
                        reducer=ee.Reducer.mean(),
                        scale=self.config.climate_scale_m,
                    ).getInfo(),
                    "era5_reduce_regions",
                )
                for feat in (era5_fc or {}).get("features", []):
                    props = feat.get("properties") or {}
                    era5_by_farm[str(props.get("farm_id", ""))] = props

            for target in chunk:
                fid = str(target.farm_id)
                c_props = chirps_by_farm.get(fid, {})
                e_props = era5_by_farm.get(fid, {})
                results.append(
                    FarmClimatePayload.model_validate(
                        {
                            "farm_id": fid,
                            "period_start": window.start_date,
                            "period_end": window.end_date,
                            "source": self.provider_name,
                            "rain_chirps_mm": quantize_decimal(
                                c_props.get("mean")
                                if "mean" in c_props
                                else c_props.get("rain_chirps_mm"),
                                QUANT_2,
                            ),
                            "rain_era5_mm": quantize_decimal(e_props.get("rain_era5_mm"), QUANT_2),
                            "temp_mean_c": quantize_decimal(e_props.get("temp_mean_c"), QUANT_2),
                            "temp_min_c": quantize_decimal(e_props.get("temp_min_c"), QUANT_2),
                            "temp_max_c": quantize_decimal(e_props.get("temp_max_c"), QUANT_2),
                            "evaporation_era5_mm": quantize_decimal(
                                e_props.get("evaporation_era5_mm"), QUANT_2
                            ),
                        }
                    )
                )

        return results


def get_satellite_provider(
    config: SatelliteProviderConfig | None = None,
) -> GoogleEarthEngineConnector:
    """Return the configured default `SatelliteProvider` instance."""
    return GoogleEarthEngineConnector(config=config)


__all__ = [
    "CHIRPS_COLLECTION_ID",
    "CLOUD_SCORE_PLUS_COLLECTION_ID",
    "ERA5_LAND_COLLECTION_ID",
    "FarmClimatePayload",
    "GoogleEarthEngineConnector",
    "IndexSummaryStats",
    "LandUseYearPayload",
    "OpticalObservationPayload",
    "PlotLandUseHistoryPayload",
    "S1_FLOAT_COLLECTION_ID",
    "S2_COLLECTION_ID",
    "SarObservationPayload",
    "SatelliteConfigurationError",
    "SatelliteDateRange",
    "SatelliteFarmPointTarget",
    "SatelliteIntegrationError",
    "SatellitePayloadError",
    "SatellitePlotTarget",
    "SatelliteProvider",
    "SatelliteProviderConfig",
    "SatelliteUnavailableError",
    "get_satellite_provider",
]
