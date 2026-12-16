"""Decoupled domain services for syncing satellite and climate observations.

Works identically for standalone authenticated users (`company=None`) and ERP
workspaces (`company!=None`). Persists normalized payloads from any
`SatelliteProvider` implementation into `PlotOpticalObservation`,
`PlotSarObservation`, `PlotLandUseHistory`, and `FarmClimateObservation`
using idempotent upserts.
"""

from collections.abc import Sequence
from datetime import date, timedelta
import json
import logging

from django.conf import settings
from django.contrib.gis.geos import GeometryCollection, Point
from django.db import transaction
from django.utils import timezone

from geomonitoring.models import (
    FarmClimateObservation,
    FarmProperty,
    FieldPlot,
    PlotLandUseHistory,
    PlotOpticalObservation,
    PlotSarObservation,
)
from geomonitoring.types import SatelliteSyncSummary, ScheduledCollectionResult
from integrations.satellite import GoogleEarthEngineConnector
from integrations.satellite_types import (
    FarmClimatePayload,
    OpticalObservationPayload,
    PlotLandUseHistoryPayload,
    SarObservationPayload,
    SatelliteDateRange,
    SatelliteFarmPointTarget,
    SatelliteIntegrationError,
    SatellitePayloadError,
    SatellitePlotTarget,
    SatelliteProvider,
)

logger = logging.getLogger(__name__)

OPTICAL_INDEX_PREFIXES: tuple[str, ...] = ("ndvi", "ndre", "evi", "ndmi", "bsi", "nbr")
OPTICAL_STAT_SUFFIXES: tuple[str, ...] = ("mean", "std_dev", "p10", "p50", "p90")


def get_default_satellite_provider() -> SatelliteProvider:
    """Return the default configured `SatelliteProvider` connector."""
    return GoogleEarthEngineConnector()


def build_plot_target(plot: FieldPlot) -> SatellitePlotTarget:
    """Build a `SatellitePlotTarget` from a `FieldPlot` GeoDjango geometry."""
    if plot.geom is None:
        raise SatellitePayloadError(
            f"FieldPlot #{plot.pk} has no geometry to query.",
            provider="geomonitoring",
        )
    return SatellitePlotTarget(
        plot_id=str(plot.pk),
        geojson_geometry=json.loads(plot.geom.geojson),
    )


def resolve_farm_climate_target(farm: FarmProperty) -> SatelliteFarmPointTarget | None:
    """Resolve a WGS84 point target for `farm` using `location` or plot centroid fallback."""
    point: Point | None = farm.location
    if point is None:
        geoms = [
            geom
            for geom in farm.field_plots.exclude(geom__isnull=True).values_list("geom", flat=True)
            if geom is not None
        ]
        if not geoms:
            return None
        if len(geoms) == 1:
            point = geoms[0].centroid
        else:
            point = GeometryCollection(geoms, srid=4326).unary_union.centroid

    return SatelliteFarmPointTarget(
        farm_id=str(farm.pk),
        latitude=float(point.y),
        longitude=float(point.x),
    )


def upsert_optical_observation(
    plot: FieldPlot,
    payload: OpticalObservationPayload,
    *,
    series_kind: str = PlotOpticalObservation.SeriesKind.MONITORING,
) -> tuple[PlotOpticalObservation, bool]:
    """Idempotently persist one `OpticalObservationPayload` into `PlotOpticalObservation`."""
    observed_at = payload.acquired_date or payload.window_end
    defaults: dict[str, object] = {
        "window_start": payload.window_start,
        "window_end": payload.window_end,
        "source": payload.source,
        "scene_id": payload.scene_id,
        "total_pixels": payload.total_pixels,
        "valid_pixels": payload.valid_pixels,
        "valid_pixel_pct": payload.valid_pixel_pct,
        "cloud_score_threshold": payload.cloud_score_threshold,
        "scale_m": payload.scale_m,
        "buffer_applied_m": payload.buffer_applied_m,
    }
    for prefix in OPTICAL_INDEX_PREFIXES:
        stats = getattr(payload, prefix)
        for suffix in OPTICAL_STAT_SUFFIXES:
            defaults[f"{prefix}_{suffix}"] = getattr(stats, suffix)

    return PlotOpticalObservation.objects.update_or_create(
        field_plot=plot,
        observed_at=observed_at,
        satellite=payload.satellite,
        series_kind=series_kind,
        defaults=defaults,
    )


def upsert_sar_observation(
    plot: FieldPlot,
    payload: SarObservationPayload,
) -> tuple[PlotSarObservation, bool]:
    """Idempotently persist one `SarObservationPayload` into `PlotSarObservation`."""
    return PlotSarObservation.objects.update_or_create(
        field_plot=plot,
        observed_at=payload.acquired_date,
        orbit_pass=payload.orbit_pass,
        relative_orbit_number=payload.relative_orbit_number,
        defaults={
            "satellite": payload.satellite,
            "source": payload.source,
            "scene_id": payload.scene_id,
            "valid_pixels": payload.valid_pixels,
            "vv_db": payload.vv_db,
            "vh_db": payload.vh_db,
            "vh_vv_diff_db": payload.vh_vv_diff_db,
            "dp_rvi": payload.dp_rvi,
        },
    )


def upsert_land_use_history(
    plot: FieldPlot,
    payload: PlotLandUseHistoryPayload,
) -> list[tuple[PlotLandUseHistory, bool]]:
    """Idempotently persist all annual rows of a `PlotLandUseHistoryPayload`."""
    results: list[tuple[PlotLandUseHistory, bool]] = []
    with transaction.atomic():
        for year_item in payload.years:
            is_latest = payload.latest_year is not None and year_item.year == payload.latest_year
            obj, created = PlotLandUseHistory.objects.update_or_create(
                field_plot=plot,
                mapbiomas_collection=payload.collection,
                year=year_item.year,
                defaults={
                    "total_area_ha": year_item.total_area_ha,
                    "native_veg_ha": year_item.native_veg_ha,
                    "native_veg_pct": year_item.native_veg_pct,
                    "agriculture_pct": year_item.agriculture_pct,
                    "pasture_pct": year_item.pasture_pct,
                    "other_pct": year_item.other_pct,
                    "class_breakdown_json": {
                        "ha": year_item.class_breakdown_ha,
                        "pct": year_item.class_breakdown_pct,
                    },
                    "native_veg_pct_2020": payload.native_veg_pct_2020,
                    "post_2020_native_veg_loss_pct": (
                        payload.post_2020_native_veg_loss_pct if is_latest else None
                    ),
                    "eudr_conversion_alert": payload.eudr_conversion_alert if is_latest else False,
                },
            )
            results.append((obj, created))
    return results


def upsert_farm_climate_observation(
    farm: FarmProperty,
    payload: FarmClimatePayload,
) -> tuple[FarmClimateObservation, bool]:
    """Idempotently persist one `FarmClimatePayload` into `FarmClimateObservation`."""
    is_weekly = (payload.period_end - payload.period_start) <= timedelta(days=6)
    if is_weekly:
        # Replace an earlier partial-week snapshot for the same Monday start date.
        FarmClimateObservation.objects.filter(
            farm_property=farm,
            period_start=payload.period_start,
            source=payload.source,
        ).exclude(period_end=payload.period_end).delete()

    return FarmClimateObservation.objects.update_or_create(
        farm_property=farm,
        period_start=payload.period_start,
        period_end=payload.period_end,
        source=payload.source,
        defaults={
            "rain_chirps_mm": payload.rain_chirps_mm,
            "rain_era5_mm": payload.rain_era5_mm,
            "temp_mean_c": payload.temp_mean_c,
            "temp_min_c": payload.temp_min_c,
            "temp_max_c": payload.temp_max_c,
            "evaporation_era5_mm": payload.evaporation_era5_mm,
        },
    )


def _index_plots_by_id(plots: Sequence[FieldPlot]) -> tuple[dict[str, FieldPlot], list[SatellitePlotTarget]]:
    """Build a `{plot_id: FieldPlot}` map and corresponding `SatellitePlotTarget` list."""
    by_id: dict[str, FieldPlot] = {}
    targets: list[SatellitePlotTarget] = []
    for plot in plots:
        if plot.pk is None or plot.geom is None:
            continue
        plot_key = str(plot.pk)
        if plot_key in by_id:
            continue
        by_id[plot_key] = plot
        targets.append(build_plot_target(plot))
    return by_id, targets


def sync_plots_optical(
    plots: Sequence[FieldPlot],
    window: SatelliteDateRange,
    *,
    provider: SatelliteProvider | None = None,
    cloud_score_threshold: float | None = None,
    series_kind: str = PlotOpticalObservation.SeriesKind.MONITORING,
) -> int:
    """Fetch and upsert optical Sentinel-2 observations for `plots` over `window`."""
    by_id, targets = _index_plots_by_id(plots)
    if not targets:
        return 0

    active_provider = provider or get_default_satellite_provider()
    payloads = active_provider.fetch_optical_observations(
        targets,
        window,
        cloud_score_threshold=cloud_score_threshold,
    )
    saved = 0
    with transaction.atomic():
        for payload in payloads:
            plot = by_id.get(payload.plot_id)
            if plot is None:
                continue
            upsert_optical_observation(plot, payload, series_kind=series_kind)
            saved += 1
    return saved


def sync_plots_sar(
    plots: Sequence[FieldPlot],
    window: SatelliteDateRange,
    *,
    provider: SatelliteProvider | None = None,
) -> int:
    """Fetch and upsert Sentinel-1 SAR observations for `plots` over `window`."""
    by_id, targets = _index_plots_by_id(plots)
    if not targets:
        return 0

    active_provider = provider or get_default_satellite_provider()
    payloads = active_provider.fetch_sar_observations(targets, window)
    saved = 0
    with transaction.atomic():
        for payload in payloads:
            plot = by_id.get(payload.plot_id)
            if plot is None:
                continue
            upsert_sar_observation(plot, payload)
            saved += 1
    return saved


def sync_plots_land_use(
    plots: Sequence[FieldPlot],
    *,
    years: Sequence[int] | None = None,
    provider: SatelliteProvider | None = None,
) -> int:
    """Fetch and upsert MapBiomas annual land-use history for `plots`."""
    by_id, targets = _index_plots_by_id(plots)
    if not targets:
        return 0

    active_provider = provider or get_default_satellite_provider()
    payloads = active_provider.fetch_land_use_history(targets, years=years)
    saved = 0
    with transaction.atomic():
        for payload in payloads:
            plot = by_id.get(payload.plot_id)
            if plot is None:
                continue
            saved += len(upsert_land_use_history(plot, payload))
    return saved


def build_calendar_week_windows(
    start_date: date,
    end_date: date,
) -> list[SatelliteDateRange]:
    """Split a range into Monday-to-Sunday calendar weeks clipped at `end_date`."""
    monday = start_date - timedelta(days=start_date.weekday())
    windows: list[SatelliteDateRange] = []
    cursor = monday
    while cursor <= end_date:
        week_end = min(cursor + timedelta(days=6), end_date)
        windows.append(SatelliteDateRange(start_date=cursor, end_date=week_end))
        cursor = cursor + timedelta(days=7)
    return windows


def sync_farms_climate(
    farms: Sequence[FarmProperty],
    window: SatelliteDateRange,
    *,
    split_weekly: bool = False,
    provider: SatelliteProvider | None = None,
) -> tuple[int, int]:
    """Fetch and upsert weekly climate observations for `farms` over `window`.

    When `split_weekly=True`, partitions the range into Monday-to-Sunday weeks so
    repeated refreshes update the same week buckets without overlapping bars.
    Returns `(saved_count, skipped_farms_without_coords)`.
    """
    by_id: dict[str, FarmProperty] = {}
    targets: list[SatelliteFarmPointTarget] = []
    skipped = 0

    for farm in farms:
        if farm.pk is None:
            continue
        farm_key = str(farm.pk)
        if farm_key in by_id:
            continue
        target = resolve_farm_climate_target(farm)
        if target is None:
            skipped += 1
            continue
        by_id[farm_key] = farm
        targets.append(target)

    if not targets:
        return 0, skipped

    active_provider = provider or get_default_satellite_provider()
    climate_windows = (
        build_calendar_week_windows(window.start_date, window.end_date)
        if split_weekly
        else [window]
    )
    saved = 0
    for climate_win in climate_windows:
        payloads = active_provider.fetch_farm_climate(targets, climate_win)
        with transaction.atomic():
            for payload in payloads:
                farm = by_id.get(payload.farm_id)
                if farm is None:
                    continue
                upsert_farm_climate_observation(farm, payload)
                saved += 1
    return saved, skipped


def sync_plot_bundle(
    plot: FieldPlot,
    window: SatelliteDateRange,
    *,
    include_land_use: bool = True,
    include_climate: bool = True,
    land_use_years: Sequence[int] | None = None,
    cloud_score_threshold: float | None = None,
    provider: SatelliteProvider | None = None,
) -> SatelliteSyncSummary:
    """Sync optical, SAR, optional MapBiomas land-use, and optional farm climate for one plot."""
    active_provider = provider or get_default_satellite_provider()
    optical_saved = sync_plots_optical(
        [plot],
        window,
        provider=active_provider,
        cloud_score_threshold=cloud_score_threshold,
    )
    sar_saved = sync_plots_sar([plot], window, provider=active_provider)
    land_use_saved = (
        sync_plots_land_use([plot], years=land_use_years, provider=active_provider)
        if include_land_use
        else 0
    )

    climate_saved = 0
    skipped = 0
    if include_climate and plot.farm_property is not None:
        climate_saved, skipped = sync_farms_climate(
            [plot.farm_property],
            window,
            provider=active_provider,
        )

    return SatelliteSyncSummary(
        optical_saved=optical_saved,
        sar_saved=sar_saved,
        land_use_saved=land_use_saved,
        climate_saved=climate_saved,
        skipped_farms_without_coords=skipped,
    )


def _build_initial_optical_windows(
    start_date: date,
    end_date: date,
    *,
    step_days: int = 15,
) -> list[SatelliteDateRange]:
    """Split an initial collection range into bounded composite windows for multi-point curves."""
    step = max(1, step_days)
    windows: list[SatelliteDateRange] = []
    cursor = start_date
    while cursor <= end_date:
        win_end = min(cursor + timedelta(days=step - 1), end_date)
        windows.append(SatelliteDateRange(start_date=cursor, end_date=win_end))
        cursor = win_end + timedelta(days=1)

    if len(windows) >= 2 and (windows[-1].end_date - windows[-1].start_date).days < 4:
        tail_end = windows.pop().end_date
        prev = windows[-1]
        windows[-1] = SatelliteDateRange(start_date=prev.start_date, end_date=tail_end)

    return windows


def trigger_initial_plot_collection(
    plots: Sequence[FieldPlot],
    *,
    reference_date: date | None = None,
    window_days: int = 14,
    optical_step_days: int = 15,
    include_land_use: bool = True,
    include_climate: bool = True,
    provider: SatelliteProvider | None = None,
) -> SatelliteSyncSummary:
    """Run an immediate, best-effort initial satellite collection for newly saved plots.

    Filters to plots with `is_monitoring_active=True` and valid geometry. Optical data is
    split into `optical_step_days` sub-windows so multi-month initial syncs produce a full
    time-series curve instead of collapsing into a single dry-season mosaic pixel. Errors
    from the external provider are logged and swallowed so plot creation/editing never fails.
    """
    active_plots = [
        plot
        for plot in plots
        if plot.pk is not None and plot.geom is not None and plot.is_monitoring_active
    ]
    if not active_plots:
        return SatelliteSyncSummary()

    if provider is None and not getattr(settings, "GEE_PRIVATE_KEY_PATH", ""):
        return SatelliteSyncSummary()

    end_date = reference_date or timezone.localdate()
    start_date = end_date - timedelta(days=max(1, window_days))
    window = SatelliteDateRange(start_date=start_date, end_date=end_date)
    optical_windows = _build_initial_optical_windows(
        start_date,
        end_date,
        step_days=optical_step_days,
    )

    active_provider = provider or get_default_satellite_provider()
    try:
        optical_saved = 0
        for opt_window in optical_windows:
            try:
                optical_saved += sync_plots_optical(
                    active_plots,
                    opt_window,
                    provider=active_provider,
                )
            except SatelliteIntegrationError as exc:
                logger.warning(
                    "Initial optical window %s..%s failed for plots %s: %s",
                    opt_window.start_date,
                    opt_window.end_date,
                    [plot.pk for plot in active_plots],
                    exc,
                )
        sar_saved = sync_plots_sar(active_plots, window, provider=active_provider)
        land_use_saved = (
            sync_plots_land_use(active_plots, provider=active_provider)
            if include_land_use
            else 0
        )

        climate_saved = 0
        skipped = 0
        if include_climate:
            farms_by_id: dict[int, FarmProperty] = {}
            
            for plot in active_plots:
                if plot.farm_property is not None and plot.farm_property.pk is not None:
                    farms_by_id[plot.farm_property.pk] = plot.farm_property
            
            if farms_by_id:
                if window_days > 14:
                    climate_window = SatelliteDateRange(
                        start_date=max(start_date, end_date - timedelta(days=28)),
                        end_date=end_date,
                    )
                    climate_saved, skipped = sync_farms_climate(
                        list(farms_by_id.values()),
                        climate_window,
                        split_weekly=True,
                        provider=active_provider,
                    )
                else:
                    climate_saved, skipped = sync_farms_climate(
                        list(farms_by_id.values()),
                        window,
                        provider=active_provider,
                    )

        return SatelliteSyncSummary(
            optical_saved=optical_saved,
            sar_saved=sar_saved,
            land_use_saved=land_use_saved,
            climate_saved=climate_saved,
            skipped_farms_without_coords=skipped,
        )
        
    except SatelliteIntegrationError as exc:
        logger.warning(
            "Initial satellite collection skipped/failed for plots %s: %s",
            [plot.pk for plot in active_plots],
            exc,
        )
        return SatelliteSyncSummary()


def _iter_batches[T](items: Sequence[T], batch_size: int) -> Sequence[Sequence[T]]:
    """Split `items` into contiguous slices of at most `batch_size` elements."""
    size = max(1, batch_size)
    return [items[idx : idx + size] for idx in range(0, len(items), size)]


def run_scheduled_satellite_collection(
    *,
    window: SatelliteDateRange | None = None,
    days: int | None = None,
    plot_ids: Sequence[int] | None = None,
    batch_size: int = 20,
    include_optical: bool = True,
    include_sar: bool = True,
    include_climate: bool = True,
    include_land_use: bool = False,
    land_use_years: Sequence[int] | None = None,
    provider: SatelliteProvider | None = None,
) -> ScheduledCollectionResult:
    """Run batch satellite & climate collection for all active monitored `FieldPlot`s.

    Processes plots in chunks of `batch_size` (default 20) so GEE `reduceRegions`
    calls stay within Community tier memory/EECU budgets, and deduplicates farms so
    weekly climate (CHIRPS/ERA5-Land) is queried once per `FarmProperty`.
    """
    if window is None:
        lookback_days = max(
            1,
            int(days if days is not None else getattr(settings, "GEOMONITORING_NDVI_INTERVAL_DAYS", 7)),
        )
        end_date = timezone.localdate()
        window = SatelliteDateRange(
            start_date=end_date - timedelta(days=lookback_days),
            end_date=end_date,
        )

    queryset = (
        FieldPlot.objects.filter(is_monitoring_active=True, geom__isnull=False)
        .select_related("farm_property")
        .order_by("pk")
    )
    if plot_ids:
        queryset = queryset.filter(pk__in=list(plot_ids))

    plots = list(queryset)
    if not plots:
        return ScheduledCollectionResult()

    active_provider = provider or get_default_satellite_provider()
    optical_saved = 0
    sar_saved = 0
    land_use_saved = 0
    climate_saved = 0
    skipped_farms = 0
    failed_batches = 0

    for plot_batch in _iter_batches(plots, batch_size):
        try:
            if include_optical:
                optical_saved += sync_plots_optical(
                    plot_batch,
                    window,
                    provider=active_provider,
                )
            if include_sar:
                sar_saved += sync_plots_sar(
                    plot_batch,
                    window,
                    provider=active_provider,
                )
            if include_land_use:
                land_use_saved += sync_plots_land_use(
                    plot_batch,
                    years=land_use_years,
                    provider=active_provider,
                )
        except SatelliteIntegrationError as exc:
            failed_batches += 1
            logger.warning(
                "Scheduled satellite batch failed for plots %s: %s",
                [p.pk for p in plot_batch],
                exc,
            )

    farms_by_id: dict[int, FarmProperty] = {}
    if include_climate:
        for plot in plots:
            if plot.farm_property is not None and plot.farm_property.pk is not None:
                farms_by_id[plot.farm_property.pk] = plot.farm_property

    farms = list(farms_by_id.values())
    for farm_batch in _iter_batches(farms, batch_size):
        try:
            saved_count, skipped_count = sync_farms_climate(
                farm_batch,
                window,
                split_weekly=(window.end_date - window.start_date).days > 7,
                provider=active_provider,
            )
            climate_saved += saved_count
            skipped_farms += skipped_count
        except SatelliteIntegrationError as exc:
            failed_batches += 1
            logger.warning(
                "Scheduled climate batch failed for farms %s: %s",
                [f.pk for f in farm_batch],
                exc,
            )

    return ScheduledCollectionResult(
        plots_processed=len(plots),
        farms_processed=len(farms),
        optical_saved=optical_saved,
        sar_saved=sar_saved,
        land_use_saved=land_use_saved,
        climate_saved=climate_saved,
        skipped_farms_without_coords=skipped_farms,
        failed_batches=failed_batches,
    )
