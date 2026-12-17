"""On-demand Sentinel-2 optical tile-layer resolution and Redis caching."""

from __future__ import annotations

from datetime import date, timedelta
import logging
from typing import Any

from django.core.cache import cache

from geomonitoring.models import FieldPlot, PlotOpticalObservation
from geomonitoring.services.satellite_sync import (
    build_plot_target,
    get_default_satellite_provider,
)
from integrations.satellite_types import (
    OpticalTileIndex,
    OpticalTileLayerPayload,
    SatelliteDateRange,
    SatellitePayloadError,
    SatelliteProvider,
)

logger = logging.getLogger(__name__)

OPTICAL_TILE_CACHE_TTL_SECONDS = 3600
OPTICAL_TILE_JOB_TTL_SECONDS = 180
VALID_OPTICAL_TILE_INDICES: frozenset[str] = frozenset(
    {"ndvi", "ndre", "evi", "ndmi", "bsi", "nbr"}
)


def optical_tile_cache_key(
    plot_id: int,
    window: SatelliteDateRange,
    index_name: str,
) -> str:
    """Return the Redis cache key for a temporary GEE optical tile layer."""
    return (
        f"geomonitoring:optical_tile:{plot_id}:"
        f"{window.start_date.isoformat()}:{window.end_date.isoformat()}:{index_name}"
    )


def optical_tile_job_cache_key(
    plot_id: int,
    window: SatelliteDateRange,
    index_name: str,
) -> str:
    """Return the Redis cache key for an in-flight optical tile Celery task."""
    return (
        f"geomonitoring:optical_tile_job:{plot_id}:"
        f"{window.start_date.isoformat()}:{window.end_date.isoformat()}:{index_name}"
    )


def get_active_optical_tile_task_id(
    plot_id: int,
    window: SatelliteDateRange,
    index_name: str,
) -> str | None:
    """Return the active Celery task ID for `(plot_id, window, index_name)` if any."""
    try:
        raw = cache.get(optical_tile_job_cache_key(plot_id, window, index_name))
    except Exception as exc:  # pragma: no cover - defensive Redis fallback
        logger.warning("Failed reading optical tile job key: %s", exc)
        return None
    return str(raw) if raw else None


def set_active_optical_tile_task_id(
    plot_id: int,
    window: SatelliteDateRange,
    index_name: str,
    task_id: str,
) -> None:
    """Store an in-flight Celery task ID in Redis with a short safety TTL."""
    try:
        cache.set(
            optical_tile_job_cache_key(plot_id, window, index_name),
            task_id,
            timeout=OPTICAL_TILE_JOB_TTL_SECONDS,
        )
    except Exception as exc:  # pragma: no cover - defensive Redis fallback
        logger.warning("Failed writing optical tile job key: %s", exc)


def clear_active_optical_tile_task_id(
    plot_id: int,
    window: SatelliteDateRange,
    index_name: str,
    *,
    task_id: str | None = None,
) -> None:
    """Remove the active optical tile job key when it matches `task_id`."""
    key = optical_tile_job_cache_key(plot_id, window, index_name)
    try:
        if task_id is not None:
            current = cache.get(key)
            if current and str(current) != task_id:
                return
        cache.delete(key)
    except Exception as exc:  # pragma: no cover - defensive Redis fallback
        logger.warning("Failed clearing optical tile job key: %s", exc)


def get_cached_plot_optical_tile_layer(
    plot: FieldPlot,
    *,
    observation_date: date,
    index_name: OpticalTileIndex = "ndvi",
) -> OpticalTileLayerPayload | None:
    """Return only a cached optical tile payload from Redis, without calling GEE."""
    if index_name not in VALID_OPTICAL_TILE_INDICES:
        raise SatellitePayloadError(
            f"Índice óptico inválido para mapa: {index_name}.",
            provider="geomonitoring",
        )
    if plot.pk is None:
        raise SatellitePayloadError(
            "Talhão precisa estar salvo para consultar mapa óptico.",
            provider="geomonitoring",
        )
    window = resolve_optical_tile_window(plot, observation_date)
    cache_key = optical_tile_cache_key(plot.pk, window, index_name)
    try:
        cached = cache.get(cache_key)
    except Exception as exc:  # pragma: no cover - defensive Redis fallback
        logger.warning("Failed reading optical tile cache %s: %s", cache_key, exc)
        return None
    if isinstance(cached, dict):
        return OpticalTileLayerPayload.model_validate(cached)
    return None


def list_plot_clean_optical_dates(
    plot: FieldPlot,
    *,
    limit: int = 24,
) -> list[dict[str, Any]]:
    """Return distinct clean optical observation dates for `plot`, newest first."""
    qs = (
        PlotOpticalObservation.objects.filter(
            field_plot=plot,
            valid_pixel_pct__gt=0,
            ndvi_mean__isnull=False,
        )
        .order_by("-observed_at", "series_kind", "-id")
        .only(
            "observed_at",
            "window_start",
            "window_end",
            "valid_pixel_pct",
            "ndvi_mean",
        )
    )
    items: list[dict[str, Any]] = []
    seen_dates: set[date] = set()
    for obs in qs:
        if obs.observed_at in seen_dates:
            continue
        seen_dates.add(obs.observed_at)
        items.append(
            {
                "date": obs.observed_at.isoformat(),
                "window_start": obs.window_start.isoformat() if obs.window_start else None,
                "window_end": obs.window_end.isoformat() if obs.window_end else None,
                "valid_pixel_pct": float(obs.valid_pixel_pct)
                if obs.valid_pixel_pct is not None
                else 0.0,
                "ndvi_mean": float(obs.ndvi_mean) if obs.ndvi_mean is not None else 0.0,
            }
        )
        if len(items) >= limit:
            break
    return items


def resolve_optical_tile_window(
    plot: FieldPlot,
    observation_date: date,
) -> SatelliteDateRange:
    """Resolve the compositing window for `observation_date` from stored observations."""
    obs = (
        PlotOpticalObservation.objects.filter(
            field_plot=plot,
            observed_at=observation_date,
        )
        .order_by("series_kind", "-valid_pixel_pct", "-id")
        .only("window_start", "window_end")
        .first()
    )
    if (
        obs is not None
        and obs.window_start is not None
        and obs.window_end is not None
        and obs.window_start <= obs.window_end
    ):
        return SatelliteDateRange(start_date=obs.window_start, end_date=obs.window_end)
    return SatelliteDateRange(
        start_date=observation_date - timedelta(days=6),
        end_date=observation_date,
    )


def get_plot_optical_tile_layer(
    plot: FieldPlot,
    *,
    observation_date: date,
    index_name: OpticalTileIndex = "ndvi",
    provider: SatelliteProvider | None = None,
    use_cache: bool = True,
) -> OpticalTileLayerPayload | None:
    """Return a cached or freshly generated GEE optical tile descriptor for `plot`."""
    if index_name not in VALID_OPTICAL_TILE_INDICES:
        raise SatellitePayloadError(
            f"Índice óptico inválido para mapa: {index_name}.",
            provider="geomonitoring",
        )
    if plot.pk is None:
        raise SatellitePayloadError(
            "Talhão precisa estar salvo para consultar mapa óptico.",
            provider="geomonitoring",
        )

    window = resolve_optical_tile_window(plot, observation_date)
    cache_key = optical_tile_cache_key(plot.pk, window, index_name)

    if use_cache:
        try:
            cached = cache.get(cache_key)
        except Exception as exc:  # pragma: no cover - defensive Redis fallback
            logger.warning("Failed reading optical tile cache %s: %s", cache_key, exc)
            cached = None
        if isinstance(cached, dict):
            return OpticalTileLayerPayload.model_validate(cached)

    target = build_plot_target(plot)
    active_provider = provider or get_default_satellite_provider()
    payload = active_provider.fetch_optical_tile_layer(
        target,
        window,
        index_name=index_name,
    )
    if payload is not None and use_cache:
        try:
            cache.set(
                cache_key,
                payload.model_dump(mode="json"),
                timeout=OPTICAL_TILE_CACHE_TTL_SECONDS,
            )
        except Exception as exc:  # pragma: no cover - defensive Redis fallback
            logger.warning("Failed writing optical tile cache %s: %s", cache_key, exc)
    return payload
