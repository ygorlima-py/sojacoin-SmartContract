"""Decoupled domain services for syncing satellite observations.

Works identically for standalone authenticated users (`company=None`) and ERP
workspaces (`company!=None`). Persists normalized payloads from any
`SatelliteProvider` implementation into `PlotOpticalObservation`,
`PlotSarObservation`, and `PlotLandUseHistory` using idempotent upserts.
"""

from collections.abc import Sequence
from datetime import date, timedelta
import json
import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from geomonitoring.models import (
    FieldPlot,
    PlotLandUseHistory,
    PlotOpticalObservation,
    PlotSarObservation,
)
from geomonitoring.services.insights import recompute_plot_insights
from geomonitoring.types import SatelliteSyncSummary, ScheduledCollectionResult
from integrations.satellite import GoogleEarthEngineConnector
from integrations.satellite_types import (
    OpticalObservationPayload,
    PlotLandUseHistoryPayload,
    SarObservationPayload,
    SatelliteDateRange,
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


def sync_plot_bundle(
    plot: FieldPlot,
    window: SatelliteDateRange,
    *,
    include_land_use: bool = True,
    land_use_years: Sequence[int] | None = None,
    cloud_score_threshold: float | None = None,
    provider: SatelliteProvider | None = None,
) -> SatelliteSyncSummary:
    """Sync optical, SAR, and optional MapBiomas land-use observations for one plot."""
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
    recompute_plot_insights([plot])

    return SatelliteSyncSummary(
        optical_saved=optical_saved,
        sar_saved=sar_saved,
        land_use_saved=land_use_saved,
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
        recompute_plot_insights(active_plots)

        return SatelliteSyncSummary(
            optical_saved=optical_saved,
            sar_saved=sar_saved,
            land_use_saved=land_use_saved,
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
    include_land_use: bool = False,
    land_use_years: Sequence[int] | None = None,
    provider: SatelliteProvider | None = None,
) -> ScheduledCollectionResult:
    """Run batch satellite collection for all active monitored `FieldPlot`s.

    Processes plots in chunks of `batch_size` (default 20) so GEE `reduceRegions`
    calls stay within Community tier memory/EECU budgets.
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

    recompute_plot_insights(plots)

    return ScheduledCollectionResult(
        plots_processed=len(plots),
        optical_saved=optical_saved,
        sar_saved=sar_saved,
        land_use_saved=land_use_saved,
        failed_batches=failed_batches,
    )
