"""On-demand multi-season optical comparison ("Compare previous seasons").

Builds a configurable seasonal window (e.g. Sep 1 -> Apr 30, or any month/day
range suited to the plot's region), splits each of the last N seasons into
fixed-step sub-windows, fetches only the sub-windows not yet cached in
`PlotOpticalObservation`, and returns the stored curves grouped by season.

The season window is never hard-coded: it comes from the caller or from the
`GEOMONITORING_SEASON_START` / `GEOMONITORING_SEASON_END` settings (`MM-DD`).
"""

import calendar
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
import logging
from typing import Any

from django.utils import timezone

from geomonitoring.models import FieldPlot, PlotOpticalObservation
from geomonitoring.services.satellite_sync import (
    get_default_satellite_provider,
    sync_plots_optical,
)
from geomonitoring.types import (
    SeasonComparisonResult,
    SeasonCurve,
    SeasonRange,
    SeasonWindowConfig,
)
from integrations.satellite_types import (
    SatelliteConfigurationError,
    SatelliteDateRange,
    SatelliteIntegrationError,
    SatelliteProvider,
)

logger = logging.getLogger(__name__)

MAX_SEASONS_BACK = 10
MIN_STEP_DAYS = 5
MAX_STEP_DAYS = 60


def _clamp_day(year: int, month: int, day: int) -> date:
    """Build a date, clamping `day` to the last valid day of the month (e.g. Feb 29)."""
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day, last_day))


def build_season_ranges(
    config: SeasonWindowConfig,
    *,
    reference_date: date,
    seasons_back: int = 5,
) -> list[SeasonRange]:
    """Return the most recent `seasons_back` seasons that already started by `reference_date`.

    Seasons are labeled by their start year (and `start/end` years when crossing
    the calendar boundary). The ongoing season is clipped to `reference_date`.
    """
    ranges: list[SeasonRange] = []
    for start_year in range(reference_date.year - seasons_back, reference_date.year + 1):
        start = _clamp_day(start_year, config.start_month, config.start_day)
        end_year = start_year + 1 if config.crosses_year else start_year
        end = _clamp_day(end_year, config.end_month, config.end_day)
        if start > reference_date:
            continue
        end = min(end, reference_date)
        label = f"{start_year}/{end_year}" if config.crosses_year else str(start_year)
        ranges.append(SeasonRange(label=label, start_date=start, end_date=end))
    return ranges[-seasons_back:]


def split_into_windows(season: SeasonRange, *, step_days: int) -> list[SatelliteDateRange]:
    """Split a season into contiguous, non-overlapping inclusive windows of `step_days`."""
    windows: list[SatelliteDateRange] = []
    cursor = season.start_date
    while cursor <= season.end_date:
        window_end = min(cursor + timedelta(days=step_days - 1), season.end_date)
        windows.append(SatelliteDateRange(start_date=cursor, end_date=window_end))
        cursor = window_end + timedelta(days=1)
    return windows


def _resolve_season_windows(
    plot: FieldPlot,
    *,
    seasons_back: int = 5,
    window: SeasonWindowConfig | None = None,
    step_days: int = 15,
    reference_date: date | None = None,
    force_refresh: bool = False,
) -> tuple[list[SeasonRange], list[SatelliteDateRange], list[SatelliteDateRange]]:
    """Compute target seasons, all sub-windows, and uncached sub-windows for `plot`."""
    if not 1 <= seasons_back <= MAX_SEASONS_BACK:
        raise ValueError(f"seasons_back must be between 1 and {MAX_SEASONS_BACK}.")
    if not MIN_STEP_DAYS <= step_days <= MAX_STEP_DAYS:
        raise ValueError(f"step_days must be between {MIN_STEP_DAYS} and {MAX_STEP_DAYS}.")
    if plot.pk is None or plot.geom is None:
        raise ValueError("The plot must be saved and have a geometry.")

    config = window or SeasonWindowConfig.from_settings()
    today = reference_date or timezone.localdate()
    seasons = build_season_ranges(config, reference_date=today, seasons_back=seasons_back)
    if not seasons:
        return [], [], []

    cached_keys: set[tuple[date, date]] = set()
    if not force_refresh:
        cached_keys = set(
            PlotOpticalObservation.objects.filter(
                field_plot=plot,
                window_start__gte=seasons[0].start_date,
                window_end__lte=seasons[-1].end_date,
            ).values_list("window_start", "window_end")
        )

    all_windows = [
        win
        for season in seasons
        for win in split_into_windows(season, step_days=step_days)
    ]
    missing = [w for w in all_windows if (w.start_date, w.end_date) not in cached_keys]
    return seasons, all_windows, missing


def has_missing_season_windows(
    plot: FieldPlot,
    *,
    seasons_back: int = 5,
    window: SeasonWindowConfig | None = None,
    step_days: int = 15,
    reference_date: date | None = None,
) -> bool:
    """Return True when at least one seasonal sub-window lacks cached optical data."""
    _, _, missing = _resolve_season_windows(
        plot,
        seasons_back=seasons_back,
        window=window,
        step_days=step_days,
        reference_date=reference_date,
    )
    return bool(missing)


def compare_previous_seasons(
    plot: FieldPlot,
    *,
    seasons_back: int = 5,
    window: SeasonWindowConfig | None = None,
    step_days: int = 15,
    reference_date: date | None = None,
    min_valid_pixel_pct: Decimal = Decimal("50"),
    force_refresh: bool = False,
    provider: SatelliteProvider | None = None,
) -> SeasonComparisonResult:
    """Fetch (only what is missing) and return optical curves for the last N seasons.

    Sub-windows already stored in `PlotOpticalObservation` (same `window_start` and
    `window_end`) are skipped unless `force_refresh=True`, so repeat calls cost no
    Earth Engine quota. Per-window provider failures are logged and counted; a
    configuration error (missing credentials) is re-raised.
    """
    seasons, all_windows, missing = _resolve_season_windows(
        plot,
        seasons_back=seasons_back,
        window=window,
        step_days=step_days,
        reference_date=reference_date,
        force_refresh=force_refresh,
    )
    result = SeasonComparisonResult(plot_id=plot.pk)
    if not seasons:
        return result

    result.windows_total = len(all_windows)
    result.windows_cached = len(all_windows) - len(missing)

    active_provider = provider
    for win in missing:
        if active_provider is None:
            active_provider = get_default_satellite_provider()
        try:
            sync_plots_optical([plot], win, provider=active_provider)
            result.windows_fetched += 1
        except SatelliteConfigurationError:
            raise
        except SatelliteIntegrationError as exc:
            result.windows_failed += 1
            logger.warning(
                "Season history window %s..%s failed for plot %s: %s",
                win.start_date,
                win.end_date,
                plot.pk,
                exc,
            )

    for season in seasons:
        observations = list(
            PlotOpticalObservation.objects.filter(
                field_plot=plot,
                observed_at__gte=season.start_date,
                observed_at__lte=season.end_date,
            ).order_by("observed_at")
        )
        result.seasons.append(
            _summarize_season(season, observations, min_valid_pixel_pct=min_valid_pixel_pct)
        )
    return result


def _summarize_season(
    season: SeasonRange,
    observations: Sequence[PlotOpticalObservation],
    *,
    min_valid_pixel_pct: Decimal,
) -> SeasonCurve:
    """Compute peak and mean NDVI using only observations with enough valid pixels."""
    usable = [
        obs
        for obs in observations
        if obs.ndvi_mean is not None
        and obs.valid_pixel_pct is not None
        and obs.valid_pixel_pct >= min_valid_pixel_pct
    ]
    curve = SeasonCurve(
        season=season,
        observations=list(observations),
        usable_observations=len(usable),
    )
    if usable:
        peak = max(usable, key=lambda obs: obs.ndvi_mean)
        curve.peak_ndvi = peak.ndvi_mean
        curve.peak_ndvi_date = peak.observed_at
        total = sum((obs.ndvi_mean for obs in usable), start=Decimal("0"))
        curve.mean_ndvi = (total / len(usable)).quantize(Decimal("0.0001"))
    return curve


def serialize_season_comparison(
    comparison: SeasonComparisonResult,
    window: SeasonWindowConfig,
) -> dict[str, Any]:
    """Serialize a `SeasonComparisonResult` into JSON-ready chart & table data."""
    seasons_payload: list[dict[str, Any]] = []
    for curve in comparison.seasons:
        start_date = curve.season.start_date
        points = [
            {
                "day_of_season": (obs.observed_at - start_date).days,
                "date": obs.observed_at.isoformat(),
                "label": obs.observed_at.strftime("%d/%m/%Y"),
                "ndvi": float(obs.ndvi_mean) if obs.ndvi_mean is not None else None,
                "ndre": float(obs.ndre_mean) if obs.ndre_mean is not None else None,
                "evi": float(obs.evi_mean) if obs.evi_mean is not None else None,
                "valid_pixel_pct": (
                    float(obs.valid_pixel_pct)
                    if obs.valid_pixel_pct is not None
                    else None
                ),
            }
            for obs in curve.observations
        ]
        seasons_payload.append(
            {
                "label": curve.season.label,
                "start_date": curve.season.start_date.isoformat(),
                "end_date": curve.season.end_date.isoformat(),
                "peak_ndvi": float(curve.peak_ndvi) if curve.peak_ndvi is not None else None,
                "peak_ndvi_date": (
                    curve.peak_ndvi_date.isoformat() if curve.peak_ndvi_date else None
                ),
                "mean_ndvi": float(curve.mean_ndvi) if curve.mean_ndvi is not None else None,
                "usable_observations": curve.usable_observations,
                "points": points,
            }
        )

    return {
        "plot_id": comparison.plot_id,
        "window": {
            "start": f"{window.start_month:02d}-{window.start_day:02d}",
            "end": f"{window.end_month:02d}-{window.end_day:02d}",
        },
        "windows_total": comparison.windows_total,
        "windows_cached": comparison.windows_cached,
        "windows_fetched": comparison.windows_fetched,
        "windows_failed": comparison.windows_failed,
        "seasons": seasons_payload,
    }
