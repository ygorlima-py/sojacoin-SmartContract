"""Read-only presentation and aggregation queries for geomonitoring screens.

Keeps ORM annotations, permission-scoped filtering, KPI calculations, and Leaflet
GeoJSON FeatureCollection serialization inside services rather than Django views.
"""

from collections import defaultdict
from collections.abc import Iterable
from datetime import timedelta
from decimal import Decimal
import json
from typing import Any

from django.contrib.auth.models import AbstractBaseUser
from django.db.models import Count, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from companies.models import Company
from geomonitoring.models import (
    ComplianceCheck,
    FarmClimateObservation,
    FarmProperty,
    FieldPlot,
    PlotLandUseHistory,
    PlotOpticalObservation,
    PlotSarObservation,
)
from geomonitoring.rules import (
    require_company_monitoring_access,
    require_farm_access,
    require_plot_access,
    visible_farms_for_user,
    visible_plots_for_user,
)
from geomonitoring.services.compliance import build_compliance_overlaps_geojson
from geomonitoring.services.season_history import (
    get_cached_season_comparison,
    resolve_live_season_job,
    serialize_season_comparison,
)
from geomonitoring.types import (
    ErpFarmDetailData,
    ErpMonitoringDashboardData,
    ErpPlotDetailData,
    FarmPlotSummaryRow,
    FarmSummaryRow,
    SeasonWindowConfig,
)
from participants.models import Participant


def get_erp_monitoring_dashboard(
    user: AbstractBaseUser | None,
    company: Company,
    *,
    search_query: str = "",
    participant_id: int | None = None,
) -> ErpMonitoringDashboardData:
    """Load company KPIs, filtered farms with area summaries, and GeoJSON map layers."""
    context = require_company_monitoring_access(user, company.pk, manage=False)
    cleaned_query = (search_query or "").strip()

    farms_qs = (
        visible_farms_for_user(user, company=company)
        .select_related("participant", "created_by")
        .annotate(
            plot_count_agg=Count("field_plots"),
            total_area_agg=Coalesce(Sum("field_plots__area_ha"), Decimal("0.0000")),
        )
        .order_by("name")
    )
    latest_status_subquery = (
        ComplianceCheck.objects.filter(field_plot_id=OuterRef("pk"))
        .order_by("-created_at", "-pk")
        .values("status")[:1]
    )
    plots_qs = (
        visible_plots_for_user(user, company=company)
        .select_related("farm_property", "farm_property__participant")
        .annotate(latest_compliance_status=Subquery(latest_status_subquery))
        .order_by("-created_at")
    )

    if participant_id is not None:
        farms_qs = farms_qs.filter(participant_id=participant_id)
        plots_qs = plots_qs.filter(farm_property__participant_id=participant_id)

    if cleaned_query:
        farms_qs = farms_qs.filter(
            Q(name__icontains=cleaned_query)
            | Q(producer_name__icontains=cleaned_query)
            | Q(participant__name__icontains=cleaned_query)
            | Q(car_code__icontains=cleaned_query)
            | Q(state_registration__icontains=cleaned_query)
            | Q(municipality__icontains=cleaned_query)
        )
        plots_qs = plots_qs.filter(
            Q(name__icontains=cleaned_query)
            | Q(farm_property__name__icontains=cleaned_query)
            | Q(farm_property__participant__name__icontains=cleaned_query)
            | Q(farm_property__car_code__icontains=cleaned_query)
        )

    plots = list(plots_qs)
    farm_status_counts: dict[int, dict[str, int]] = defaultdict(
        lambda: {"clean": 0, "warning": 0, "blocked": 0, "checked": 0}
    )
    blocked_plots = 0
    warning_plots = 0
    clean_plots = 0
    unchecked_plots = 0
    for plot in plots:
        status = getattr(plot, "latest_compliance_status", None) or ""
        if status == ComplianceCheck.Status.BLOCKED:
            blocked_plots += 1
        elif status == ComplianceCheck.Status.WARNING:
            warning_plots += 1
        elif status == ComplianceCheck.Status.CLEAN:
            clean_plots += 1
        else:
            unchecked_plots += 1

        if plot.farm_property_id and status in ("clean", "warning", "blocked"):
            bucket = farm_status_counts[plot.farm_property_id]
            bucket[status] += 1
            bucket["checked"] += 1

    farm_rows = tuple(
        _build_farm_summary_row(
            farm=farm,
            plot_count=int(farm.plot_count_agg or 0),
            total_area_ha=farm.total_area_agg or Decimal("0.0000"),
            counts=farm_status_counts.get(farm.pk),
        )
        for farm in farms_qs
    )
    total_area_ha = sum((plot.area_ha for plot in plots), start=Decimal("0.0000"))
    active_monitoring_plots = sum(1 for plot in plots if plot.is_monitoring_active)

    return ErpMonitoringDashboardData(
        actor_context=context,
        farms=farm_rows,
        total_farms=len(farm_rows),
        total_plots=len(plots),
        total_area_ha=total_area_ha,
        active_monitoring_plots=active_monitoring_plots,
        search_query=cleaned_query,
        selected_participant_id=participant_id,
        blocked_plots=blocked_plots,
        warning_plots=warning_plots,
        clean_plots=clean_plots,
        unchecked_plots=unchecked_plots,
    )


def get_erp_farm_detail(
    user: AbstractBaseUser | None,
    company: Company,
    farm_id: int,
) -> ErpFarmDetailData:
    """Load one company `FarmProperty` and its plots with Leaflet GeoJSON payloads."""
    farm = get_object_or_404(
        FarmProperty.objects.select_related("company", "participant", "created_by"),
        pk=farm_id,
        company=company,
    )
    context = require_farm_access(user, farm, manage=False)

    latest_check_id_subquery = (
        ComplianceCheck.objects.filter(field_plot_id=OuterRef("pk"))
        .order_by("-created_at", "-pk")
        .values("pk")[:1]
    )
    latest_optical_id_subquery = (
        PlotOpticalObservation.objects.filter(field_plot_id=OuterRef("pk"))
        .order_by("-observed_at", "-pk")
        .values("pk")[:1]
    )
    latest_eudr_alert_subquery = (
        PlotLandUseHistory.objects.filter(field_plot_id=OuterRef("pk"))
        .order_by("-year", "-pk")
        .values("eudr_conversion_alert")[:1]
    )
    plots = tuple(
        farm.field_plots.select_related("created_by")
        .annotate(
            latest_compliance_id=Subquery(latest_check_id_subquery),
            latest_optical_id=Subquery(latest_optical_id_subquery),
            latest_eudr_alert=Subquery(latest_eudr_alert_subquery),
        )
        .order_by("name", "-created_at")
    )
    latest_ids = [
        plot.latest_compliance_id
        for plot in plots
        if getattr(plot, "latest_compliance_id", None)
    ]
    latest_optical_ids = [
        plot.latest_optical_id
        for plot in plots
        if getattr(plot, "latest_optical_id", None)
    ]
    checks_by_id = ComplianceCheck.objects.in_bulk(latest_ids) if latest_ids else {}
    optical_by_id = (
        PlotOpticalObservation.objects.in_bulk(latest_optical_ids)
        if latest_optical_ids
        else {}
    )
    plot_rows = tuple(
        FarmPlotSummaryRow(
            plot=plot,
            latest_check=checks_by_id.get(getattr(plot, "latest_compliance_id", None)),
            latest_ndvi=(
                optical_by_id[plot.latest_optical_id].ndvi_mean
                if getattr(plot, "latest_optical_id", None) in optical_by_id
                else None
            ),
            latest_ndvi_date=(
                optical_by_id[plot.latest_optical_id].observed_at
                if getattr(plot, "latest_optical_id", None) in optical_by_id
                else None
            ),
            eudr_alert=bool(getattr(plot, "latest_eudr_alert", False)),
        )
        for plot in plots
    )
    compliance_status_by_plot = {
        row.plot.pk: row.latest_check.status
        for row in plot_rows
        if row.latest_check is not None
    }
    total_area_ha = sum((plot.area_ha for plot in plots), start=Decimal("0.0000"))
    active_monitoring_plots = sum(1 for plot in plots if plot.is_monitoring_active)

    raw_climate = list(
        farm.climate_observations.order_by("-period_end", "-period_start", "-pk")[:48]
    )
    climate_observations = _select_weekly_climate_observations(raw_climate, max_items=12)
    recent_window = climate_observations[-4:]
    climate_weeks_count = len(recent_window)
    climate_period_label = (
        f"{recent_window[0].period_start.strftime('%d/%m')} a "
        f"{recent_window[-1].period_end.strftime('%d/%m')}"
        if recent_window
        else ""
    )
    recent_rain_values = [
        obs.rain_chirps_mm if obs.rain_chirps_mm is not None else obs.rain_era5_mm
        for obs in recent_window
        if obs.rain_chirps_mm is not None or obs.rain_era5_mm is not None
    ]
    recent_temp_values = [
        obs.temp_max_c for obs in recent_window if obs.temp_max_c is not None
    ]
    recent_et_values = [
        obs.evaporation_era5_mm
        for obs in recent_window
        if obs.evaporation_era5_mm is not None
    ]

    return ErpFarmDetailData(
        actor_context=context,
        farm=farm,
        plots=plots,
        total_area_ha=total_area_ha,
        active_monitoring_plots=active_monitoring_plots,
        plots_geojson=serialize_plots_to_geojson(
            plots,
            company_id=company.pk,
            compliance_status_by_plot=compliance_status_by_plot,
        ),
        farm_point_geojson=(
            serialize_farm_points_to_geojson([farm], company_id=company.pk)
            if farm.location is not None
            else None
        ),
        plot_rows=plot_rows,
        climate_observations=climate_observations,
        climate_chart_payload=_build_climate_chart_payload(climate_observations),
        recent_rain_mm=sum(recent_rain_values, start=Decimal("0.00")) if recent_rain_values else None,
        recent_temp_max_c=(
            (sum(recent_temp_values, start=Decimal("0.00")) / Decimal(len(recent_temp_values))).quantize(Decimal("0.1"))
            if recent_temp_values
            else None
        ),
        recent_et_mm=sum(recent_et_values, start=Decimal("0.00")) if recent_et_values else None,
        climate_period_label=climate_period_label,
        climate_weeks_count=climate_weeks_count,
    )


def get_erp_plot_detail(
    user: AbstractBaseUser | None,
    company: Company,
    plot_id: int,
) -> ErpPlotDetailData:
    """Load one company `FieldPlot`, GeoJSON geometry, compliance snapshot, and satellite series."""
    plot = get_object_or_404(
        FieldPlot.objects.select_related(
            "farm_property",
            "farm_property__company",
            "farm_property__participant",
            "created_by",
        ),
        pk=plot_id,
        farm_property__company=company,
    )
    context = require_plot_access(user, plot, manage=False)
    compliance_history = tuple(
        plot.compliance_checks.select_related("checked_by").order_by("-created_at", "-pk")[:5]
    )
    latest_check = compliance_history[0] if compliance_history else None
    recent_cutoff = timezone.localdate() - timedelta(days=180)
    optical_observations = tuple(
        reversed(
            list(
                plot.optical_observations.filter(
                    series_kind=PlotOpticalObservation.SeriesKind.MONITORING,
                    observed_at__gte=recent_cutoff,
                    ndvi_mean__isnull=False,
                ).order_by("-observed_at", "-pk")[:48]
            )
        )
    )
    sar_observations = tuple(
        reversed(
            list(
                plot.sar_observations.filter(
                    observed_at__gte=recent_cutoff,
                ).order_by("-observed_at", "-pk")[:48]
            )
        )
    )
    land_use_history = tuple(plot.land_use_histories.order_by("-year", "-pk")[:10])

    ndvi_count = plot.optical_observations.filter(
        series_kind=PlotOpticalObservation.SeriesKind.MONITORING,
        ndvi_mean__isnull=False,
    ).count()
    latest_optical = optical_observations[-1] if optical_observations else None
    latest_sar = sar_observations[-1] if sar_observations else None
    cloudy_qs = plot.optical_observations.filter(
        series_kind=PlotOpticalObservation.SeriesKind.MONITORING,
        observed_at__gte=recent_cutoff,
        ndvi_mean__isnull=True,
    )
    if latest_optical is not None:
        cloudy_qs = cloudy_qs.filter(observed_at__gt=latest_optical.observed_at)
    optical_cloud_since = cloudy_qs.order_by("window_start").values_list("window_start", flat=True).first()
    heterogeneity_alert = bool(
        latest_optical is not None
        and latest_optical.ndvi_std_dev is not None
        and latest_optical.ndvi_std_dev >= Decimal("0.12")
    )
    eudr_has_alert = any(item.eudr_conversion_alert for item in land_use_history)
    eudr_loss_pct = next(
        (
            item.post_2020_native_veg_loss_pct
            for item in land_use_history
            if item.post_2020_native_veg_loss_pct is not None
        ),
        None,
    )

    status_map = {plot.pk: latest_check.status} if latest_check is not None else None
    active_season_job = resolve_live_season_job(plot.pk)

    saved_season_cycles = plot.season_comparison_cycles
    saved_season_start = plot.season_comparison_start or "09-01"
    saved_season_end = plot.season_comparison_end or "04-30"
    initial_season_comparison_payload: dict[str, Any] | None = None
    if saved_season_cycles is not None:
        try:
            saved_window = SeasonWindowConfig.from_strings(saved_season_start, saved_season_end)
        except ValueError:
            saved_window = SeasonWindowConfig.from_settings()
        cached_comparison = get_cached_season_comparison(
            plot,
            seasons_back=saved_season_cycles,
            window=saved_window,
        )
        if any(curve.observations for curve in cached_comparison.seasons):
            initial_season_comparison_payload = serialize_season_comparison(
                cached_comparison,
                saved_window,
            )

    return ErpPlotDetailData(
        actor_context=context,
        plot=plot,
        plot_geojson=serialize_plots_to_geojson(
            [plot],
            company_id=company.pk,
            compliance_status_by_plot=status_map,
        ),
        latest_compliance_check=latest_check,
        compliance_history=compliance_history,
        ndvi_observation_count=ndvi_count,
        overlaps_geojson=build_compliance_overlaps_geojson(plot, latest_check),
        latest_optical=latest_optical,
        latest_sar=latest_sar,
        optical_cloud_since=optical_cloud_since,
        optical_observations=optical_observations,
        sar_observations=sar_observations,
        land_use_history=land_use_history,
        eudr_native_veg_pct_post_2020=eudr_loss_pct,
        eudr_has_alert=eudr_has_alert,
        vigor_stage_label=_classify_vigor_stage(latest_optical),
        heterogeneity_alert=heterogeneity_alert,
        optical_chart_payload=_build_optical_chart_payload(optical_observations),
        sar_chart_payload=_build_sar_chart_payload(sar_observations),
        land_use_rows=_build_land_use_rows(land_use_history),
        active_season_job=active_season_job,
        saved_season_cycles=saved_season_cycles,
        saved_season_start=saved_season_start,
        saved_season_end=saved_season_end,
        initial_season_comparison_payload=initial_season_comparison_payload,
    )


def get_participant_farms_summary(
    user: AbstractBaseUser | None,
    company: Company,
    participant: Participant,
) -> tuple[tuple[FarmSummaryRow, ...], Decimal]:
    """Return farm summaries linked to one company participant for `participant_detail`."""
    farms_qs = (
        visible_farms_for_user(user, company=company)
        .filter(participant=participant)
        .annotate(
            plot_count_agg=Count("field_plots"),
            total_area_agg=Coalesce(Sum("field_plots__area_ha"), Decimal("0.0000")),
        )
        .order_by("name")
    )
    rows = tuple(
        FarmSummaryRow(
            farm=farm,
            plot_count=int(farm.plot_count_agg or 0),
            total_area_ha=farm.total_area_agg or Decimal("0.0000"),
        )
        for farm in farms_qs
    )
    total_area_ha = sum((row.total_area_ha for row in rows), start=Decimal("0.0000"))
    return rows, total_area_ha


def serialize_plots_to_geojson(
    plots: Iterable[FieldPlot],
    *,
    company_id: int | None = None,
    compliance_status_by_plot: dict[int, str] | None = None,
) -> dict[str, Any]:
    """Serialize `FieldPlot` geometries into an RFC 7946 GeoJSON FeatureCollection."""
    features: list[dict[str, Any]] = []
    status_lookup = compliance_status_by_plot or {}
    for plot in plots:
        if plot.geom is None:
            continue
        detail_url = (
            reverse(
                "geomonitoring:erp_plot_detail",
                kwargs={"company_id": company_id, "plot_id": plot.pk},
            )
            if company_id is not None
            else ""
        )
        features.append(
            {
                "type": "Feature",
                "id": plot.pk,
                "geometry": json.loads(plot.geom.geojson),
                "properties": {
                    "id": plot.pk,
                    "name": plot.name,
                    "farm_name": plot.farm_property.name if plot.farm_property_id else "",
                    "area_ha": f"{plot.area_ha:.2f}" if plot.area_ha is not None else "0.00",
                    "is_monitoring_active": plot.is_monitoring_active,
                    "compliance_status": status_lookup.get(plot.pk, ""),
                    "detail_url": detail_url,
                },
            }
        )
    return {"type": "FeatureCollection", "features": features}


def _build_farm_summary_row(
    *,
    farm: FarmProperty,
    plot_count: int,
    total_area_ha: Decimal,
    counts: dict[str, int] | None,
) -> FarmSummaryRow:
    """Assemble `FarmSummaryRow` with rolled-up compliance severity across its plots."""
    resolved_counts = counts or {"clean": 0, "warning": 0, "blocked": 0, "checked": 0}
    clean = resolved_counts["clean"]
    warning = resolved_counts["warning"]
    blocked = resolved_counts["blocked"]
    checked = resolved_counts["checked"]

    if blocked > 0:
        status = ComplianceCheck.Status.BLOCKED
    elif warning > 0:
        status = ComplianceCheck.Status.WARNING
    elif clean > 0:
        status = ComplianceCheck.Status.CLEAN
    else:
        status = ""

    return FarmSummaryRow(
        farm=farm,
        plot_count=plot_count,
        total_area_ha=total_area_ha,
        compliance_status=status,
        checked_plot_count=checked,
        clean_plot_count=clean,
        warning_plot_count=warning,
        blocked_plot_count=blocked,
    )


def serialize_farm_points_to_geojson(
    farms: Iterable[FarmProperty],
    *,
    company_id: int | None = None,
) -> dict[str, Any]:
    """Serialize optional `FarmProperty.location` coordinates as GeoJSON Point features."""
    features: list[dict[str, Any]] = []
    for farm in farms:
        if farm.location is None:
            continue
        detail_url = (
            reverse(
                "geomonitoring:erp_farm_detail",
                kwargs={"company_id": company_id, "farm_id": farm.pk},
            )
            if company_id is not None
            else ""
        )
        features.append(
            {
                "type": "Feature",
                "id": farm.pk,
                "geometry": json.loads(farm.location.geojson),
                "properties": {
                    "id": farm.pk,
                    "name": farm.name,
                    "municipality": farm.municipality,
                    "state_uf": farm.state_uf,
                    "detail_url": detail_url,
                },
            }
        )
    return {"type": "FeatureCollection", "features": features}


def _float_or_none(value: Decimal | None) -> float | None:
    """Convert an optional `Decimal` to `float` for JSON chart payloads."""
    return float(value) if value is not None else None


def _classify_vigor_stage(obs: PlotOpticalObservation | None) -> str:
    """Return a plain-language vigor stage label from the latest optical reading."""
    if obs is None or obs.ndvi_mean is None:
        return ""
    ndvi = obs.ndvi_mean
    if ndvi < Decimal("0.25"):
        return _("Solo exposto / Pré-plantio")
    if ndvi < Decimal("0.45"):
        return _("Emergência / Desenvolvimento inicial")
    if ndvi < Decimal("0.70"):
        return _("Crescimento vegetativo")
    return _("Dossel fechado / Pico vegetativo")


def _build_optical_chart_payload(
    observations: Iterable[PlotOpticalObservation],
) -> dict[str, Any]:
    """Serialize chronological optical indices and valid-pixel coverage for Chart.js."""
    labels: list[str] = []
    dates: list[str] = []
    window_ranges: list[str] = []
    stages: list[str] = []
    valid_pixel_pct: list[float | None] = []
    ndvi: list[float | None] = []
    ndre: list[float | None] = []
    evi: list[float | None] = []
    ndmi: list[float | None] = []
    bsi: list[float | None] = []
    ndvi_p10: list[float | None] = []
    ndvi_p90: list[float | None] = []

    for obs in observations:
        labels.append(obs.observed_at.strftime("%d/%m/%y"))
        dates.append(obs.observed_at.isoformat())
        if obs.window_start and obs.window_end:
            window_ranges.append(
                f"{obs.window_start.strftime('%d/%m')} a {obs.window_end.strftime('%d/%m')}"
            )
        else:
            window_ranges.append("")
        stages.append(_classify_vigor_stage(obs))
        valid_pixel_pct.append(_float_or_none(obs.valid_pixel_pct))
        ndvi.append(_float_or_none(obs.ndvi_mean))
        ndre.append(_float_or_none(obs.ndre_mean))
        evi.append(_float_or_none(obs.evi_mean))
        ndmi.append(_float_or_none(obs.ndmi_mean))
        bsi.append(_float_or_none(obs.bsi_mean))
        ndvi_p10.append(_float_or_none(obs.ndvi_p10))
        ndvi_p90.append(_float_or_none(obs.ndvi_p90))

    return {
        "today": timezone.localdate().isoformat(),
        "labels": labels,
        "dates": dates,
        "window_ranges": window_ranges,
        "stages": stages,
        "valid_pixel_pct": valid_pixel_pct,
        "ndvi": ndvi,
        "ndre": ndre,
        "evi": evi,
        "ndmi": ndmi,
        "bsi": bsi,
        "ndvi_p10": ndvi_p10,
        "ndvi_p90": ndvi_p90,
    }


def _build_sar_chart_payload(
    observations: Iterable[PlotSarObservation],
) -> dict[str, Any]:
    """Serialize Sentinel-1 SAR backscatter separated by orbital pass direction."""
    ascending: list[dict[str, Any]] = []
    descending: list[dict[str, Any]] = []

    for obs in observations:
        point = {
            "date": obs.observed_at.isoformat(),
            "label": obs.observed_at.strftime("%d/%m/%y"),
            "vh_db": _float_or_none(obs.vh_db),
            "vv_db": _float_or_none(obs.vv_db),
            "vh_vv_diff_db": _float_or_none(obs.vh_vv_diff_db),
            "orbit": obs.relative_orbit_number,
        }
        if obs.orbit_pass == PlotSarObservation.OrbitPass.ASCENDING:
            ascending.append(point)
        else:
            descending.append(point)

    return {
        "ascending": ascending,
        "descending": descending,
    }


def _build_land_use_rows(
    history: Iterable[PlotLandUseHistory],
) -> tuple[dict[str, Any], ...]:
    """Format annual MapBiomas land-use rows for stacked progress bars."""
    rows: list[dict[str, Any]] = []
    for item in history:
        rows.append(
            {
                "year": item.year,
                "collection": item.mapbiomas_collection,
                "agriculture_pct": float(item.agriculture_pct),
                "pasture_pct": float(item.pasture_pct),
                "native_veg_pct": float(item.native_veg_pct),
                "other_pct": float(item.other_pct),
                "eudr_conversion_alert": item.eudr_conversion_alert,
                "post_2020_loss_pct": (
                    float(item.post_2020_native_veg_loss_pct)
                    if item.post_2020_native_veg_loss_pct is not None
                    else None
                ),
            }
        )
    return tuple(rows)


def _select_weekly_climate_observations(
    observations: Iterable[FarmClimateObservation],
    *,
    max_items: int = 12,
    max_span_days: int = 14,
) -> tuple[FarmClimateObservation, ...]:
    """Select chronological non-overlapping climate windows, dropping oversized catch-alls."""
    weekly_only = [
        obs
        for obs in observations
        if (obs.period_end - obs.period_start).days <= max_span_days
    ]
    # Prefer tighter (<=7d) and newer snapshots when resolving legacy overlaps.
    prioritized = sorted(
        weekly_only,
        key=lambda obs: (
            (obs.period_end - obs.period_start).days,
            -obs.period_end.toordinal(),
            -obs.pk,
        ),
    )
    chosen: list[FarmClimateObservation] = []
    for candidate in prioritized:
        overlaps = any(
            candidate.period_start <= existing.period_end
            and candidate.period_end >= existing.period_start
            for existing in chosen
        )
        if not overlaps:
            chosen.append(candidate)

    chosen.sort(key=lambda obs: (obs.period_start, obs.period_end, obs.pk))
    return tuple(chosen[-max_items:])


def _build_climate_chart_payload(
    observations: Iterable[FarmClimateObservation],
) -> dict[str, Any]:
    """Serialize weekly farm rainfall and temperature series for Chart.js."""
    labels: list[str] = []
    period_ranges: list[str] = []
    rain_mm: list[float | None] = []
    temp_max_c: list[float | None] = []
    et_mm: list[float | None] = []

    for obs in observations:
        labels.append(f"Sem {obs.period_start.strftime('%d/%m')}")
        period_ranges.append(
            f"Semana {obs.period_start.strftime('%d/%m')} a {obs.period_end.strftime('%d/%m')}"
        )
        rain = obs.rain_chirps_mm if obs.rain_chirps_mm is not None else obs.rain_era5_mm
        rain_mm.append(_float_or_none(rain))
        temp_max_c.append(_float_or_none(obs.temp_max_c))
        et_mm.append(_float_or_none(obs.evaporation_era5_mm))

    return {
        "labels": labels,
        "period_ranges": period_ranges,
        "rain_mm": rain_mm,
        "temp_max_c": temp_max_c,
        "et_mm": et_mm,
    }
