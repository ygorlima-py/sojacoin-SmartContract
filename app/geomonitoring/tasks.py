"""Celery tasks for scheduled geo/satellite syncing and async plot operations."""

from datetime import date
import logging
from typing import Any

from celery import shared_task

from geomonitoring.models import FieldPlot
from geomonitoring.services.layer_sync import sync_all_reference_layers
from geomonitoring.services.optical_tiles import (
    clear_active_optical_tile_task_id,
    get_plot_optical_tile_layer,
    resolve_optical_tile_window,
)
from geomonitoring.services.satellite_sync import (
    run_scheduled_satellite_collection,
    trigger_initial_plot_collection,
)
from geomonitoring.services.season_history import (
    clear_active_season_job,
    compare_previous_seasons,
    record_season_comparison_preference,
    serialize_season_comparison,
)
from geomonitoring.types import SeasonWindowConfig
from integrations.satellite_types import SatelliteUnavailableError

logger = logging.getLogger(__name__)


@shared_task(
    name="geomonitoring.tasks.collect_weekly_satellite_task",
    ignore_result=True,
)
def collect_weekly_satellite_task() -> dict[str, int]:
    """Run weekly Sentinel-2/1 optical and SAR sync for active plots."""
    result = run_scheduled_satellite_collection()
    summary = {
        "plots_processed": result.plots_processed,
        "optical_saved": result.optical_saved,
        "sar_saved": result.sar_saved,
        "land_use_saved": result.land_use_saved,
        "failed_batches": result.failed_batches,
    }
    logger.info("Weekly satellite collection completed: %s", summary)
    return summary


@shared_task(
    name="geomonitoring.tasks.sync_geo_layers_task",
    ignore_result=True,
)
def sync_geo_layers_task() -> dict[str, int]:
    """Synchronize public reference geo-layers (FUNAI, ICMBio, PRODES, IBAMA, CAR)."""
    result = sync_all_reference_layers()
    summary = {
        "layers_succeeded": len(result.results),
        "layers_failed": len(result.failures),
        "layers_skipped": len(result.skipped_layers),
        "created": result.total_created,
        "updated": result.total_updated,
        "deactivated": result.total_deactivated,
    }
    logger.info("Public geo-layer sync completed: %s", summary)
    return summary


@shared_task(
    name="geomonitoring.tasks.collect_initial_plot_satellite_task",
    autoretry_for=(SatelliteUnavailableError,),
    retry_backoff=True,
    max_retries=2,
)
def collect_initial_plot_satellite_task(
    plot_ids: list[int],
    *,
    window_days: int = 90,
    optical_step_days: int = 7,
    include_land_use: bool = True,
) -> dict[str, int]:
    """Collect initial Sentinel and MapBiomas history for newly saved plots."""
    if not plot_ids:
        return {"plots_found": 0, "optical_saved": 0, "sar_saved": 0, "land_use_saved": 0}

    plots = list(
        FieldPlot.objects.select_related("farm_property").filter(pk__in=plot_ids)
    )
    summary = trigger_initial_plot_collection(
        plots,
        window_days=window_days,
        optical_step_days=optical_step_days,
        include_land_use=include_land_use,
    )
    payload = {
        "plots_found": len(plots),
        "optical_saved": summary.optical_saved,
        "sar_saved": summary.sar_saved,
        "land_use_saved": summary.land_use_saved,
    }
    logger.info("Initial plot satellite task finished for plots=%s: %s", plot_ids, payload)
    return payload


@shared_task(
    bind=True,
    name="geomonitoring.tasks.compare_previous_seasons_task",
    autoretry_for=(SatelliteUnavailableError,),
    retry_backoff=True,
    max_retries=2,
)
def compare_previous_seasons_task(
    self: Any,
    plot_id: int,
    *,
    seasons_back: int = 5,
    season_start: str | None = None,
    season_end: str | None = None,
    step_days: int = 21,
    force_refresh: bool = False,
    company_id: int | None = None,
) -> dict[str, Any]:
    """Fetch uncached historical season observations for a plot and serialize curves."""
    retrying = False
    try:
        plot = FieldPlot.objects.select_related("farm_property").get(pk=plot_id)
        window = (
            SeasonWindowConfig.from_strings(season_start, season_end)
            if season_start and season_end
            else SeasonWindowConfig.from_settings()
        )
        comparison = compare_previous_seasons(
            plot,
            seasons_back=seasons_back,
            window=window,
            step_days=step_days,
            force_refresh=force_refresh,
        )
        payload = serialize_season_comparison(comparison, window)
        record_season_comparison_preference(
            plot.pk,
            seasons_back=seasons_back,
            season_start=f"{window.start_month:02d}-{window.start_day:02d}",
            season_end=f"{window.end_month:02d}-{window.end_day:02d}",
        )
        resolved_company_id = company_id
        if resolved_company_id is None and plot.farm_property is not None:
            resolved_company_id = plot.farm_property.company_id
        payload["company_id"] = resolved_company_id
        return payload
    except SatelliteUnavailableError:
        if self.request.retries < self.max_retries:
            retrying = True
        raise
    finally:
        if not retrying:
            clear_active_season_job(plot_id, task_id=self.request.id)


@shared_task(
    bind=True,
    name="geomonitoring.tasks.fetch_optical_tile_layer_task",
    autoretry_for=(SatelliteUnavailableError,),
    retry_backoff=True,
    retry_backoff_max=30,
    max_retries=1,
    soft_time_limit=60,
    time_limit=90,
)
def fetch_optical_tile_layer_task(
    self: Any,
    plot_id: int,
    *,
    observation_date_iso: str,
    index_name: str = "ndvi",
    company_id: int | None = None,
) -> dict[str, Any]:
    """Generate and cache a temporary GEE optical tile descriptor in the Celery queue."""
    retrying = False
    obs_date = date.fromisoformat(observation_date_iso)
    plot = FieldPlot.objects.select_related("farm_property").get(pk=plot_id)
    window = resolve_optical_tile_window(plot, obs_date)
    resolved_company_id = company_id
    if resolved_company_id is None and plot.farm_property is not None:
        resolved_company_id = plot.farm_property.company_id
    try:
        payload = get_plot_optical_tile_layer(
            plot,
            observation_date=obs_date,
            index_name=index_name,  # type: ignore[arg-type]
        )
        if payload is None:
            return {
                "found": False,
                "error": "Nenhuma cena Sentinel-2 limpa encontrada para esta data.",
                "company_id": resolved_company_id,
            }
        data = payload.model_dump(mode="json")
        data["found"] = True
        data["company_id"] = resolved_company_id
        return data
    except SatelliteUnavailableError:
        if self.request.retries < self.max_retries:
            retrying = True
        raise
    finally:
        if not retrying:
            clear_active_optical_tile_task_id(
                plot_id,
                window,
                index_name,
                task_id=self.request.id,
            )
