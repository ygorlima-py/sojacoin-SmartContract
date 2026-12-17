"""Reclassify pre-migration 21-day/historical optical observations as `season_history`."""

from datetime import date, timedelta

from django.db import migrations


def _reclassify_legacy_season_history(apps, schema_editor) -> None:
    PlotOpticalObservation = apps.get_model("geomonitoring", "PlotOpticalObservation")
    legacy_cutoff = date(2026, 6, 15)
    min_season_span = timedelta(days=18)

    existing_history_keys = set(
        PlotOpticalObservation.objects.filter(series_kind="season_history").values_list(
            "field_plot_id", "observed_at", "satellite"
        )
    )

    ids_to_move: list[int] = []
    candidates = PlotOpticalObservation.objects.filter(series_kind="monitoring").only(
        "id",
        "field_plot_id",
        "observed_at",
        "satellite",
        "window_start",
        "window_end",
    )
    for obs in candidates.iterator():
        is_season_span = (
            obs.window_start is not None
            and obs.window_end is not None
            and (obs.window_end - obs.window_start) >= min_season_span
        )
        is_pre_cutoff = obs.observed_at < legacy_cutoff
        if is_season_span or is_pre_cutoff:
            key = (obs.field_plot_id, obs.observed_at, obs.satellite)
            if key not in existing_history_keys:
                ids_to_move.append(obs.id)
                existing_history_keys.add(key)

    if ids_to_move:
        PlotOpticalObservation.objects.filter(pk__in=ids_to_move).update(
            series_kind="season_history"
        )


class Migration(migrations.Migration):

    dependencies = [
        (
            "geomonitoring",
            "0010_remove_plotopticalobservation_uniq_optical_plot_date_satellite_and_more",
        ),
    ]

    operations = [
        migrations.RunPython(
            _reclassify_legacy_season_history,
            migrations.RunPython.noop,
        ),
    ]
