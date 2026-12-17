"""Read-only presentation and aggregation queries for geomonitoring screens.

Keeps ORM annotations, permission-scoped filtering, KPI calculations, and Leaflet
GeoJSON FeatureCollection serialization inside services rather than Django views.
"""

from collections import defaultdict
from collections.abc import Iterable
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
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
    FarmProperty,
    FieldPlot,
    PlotInsight,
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
from geomonitoring.services.insights import classify_coverage_stage, recompute_plot_insights
from geomonitoring.services.season_history import (
    get_cached_season_comparison,
    resolve_live_season_job,
    serialize_season_comparison,
)
from geomonitoring.types import (
    ErpFarmDetailData,
    ErpMonitoringDashboardData,
    ErpPlotDetailData,
    FarmAttentionRow,
    FarmCoverageBucket,
    FarmInsightSummary,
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
    *,
    compare_plot_id: int | None = None,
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
    insights_by_plot = (
        {
            insight.field_plot_id: insight
            for insight in PlotInsight.objects.filter(field_plot__in=plots)
        }
        if plots
        else {}
    )
    if plots and len(insights_by_plot) < len(plots):
        recompute_plot_insights(plots)
        insights_by_plot = {
            insight.field_plot_id: insight
            for insight in PlotInsight.objects.filter(field_plot__in=plots)
        }
    valid_compare_id = compare_plot_id if any(p.pk == compare_plot_id for p in plots) else None
    insight_summary = _build_farm_insight_summary(plots, insights_by_plot, total_area_ha)
    farm_vigor_chart_payload = _build_farm_vigor_chart_payload(
        plots,
        compare_plot_id=valid_compare_id,
    )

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
        insight_summary=insight_summary,
        farm_vigor_chart_payload=farm_vigor_chart_payload,
        compare_plot_id=valid_compare_id,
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
    _stage, label = classify_coverage_stage(obs.ndvi_mean)
    return label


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


_INSIGHT_SEVERITY_ORDER: dict[str, int] = {
    PlotInsight.AlertLevel.CRITICAL: 3,
    PlotInsight.AlertLevel.WARNING: 2,
    PlotInsight.AlertLevel.INFO: 1,
    PlotInsight.AlertLevel.NONE: 0,
}

_COVERAGE_STAGE_ORDER: tuple[tuple[str, str], ...] = (
    (PlotInsight.CoverageStage.DENSE_CANOPY, str(_("Dossel fechado / Pico vegetativo"))),
    (PlotInsight.CoverageStage.VEGETATIVE, str(_("Crescimento vegetativo"))),
    (PlotInsight.CoverageStage.EMERGENCE, str(_("Emergência / Desenvolvimento inicial"))),
    (PlotInsight.CoverageStage.BARE_SOIL, str(_("Solo exposto / Pré-plantio"))),
    (PlotInsight.CoverageStage.NO_READING, str(_("Sem leitura"))),
)


def _weighted_pct(
    insights: Iterable[PlotInsight],
    area_by_plot: dict[int, Decimal],
    attr: str,
) -> Decimal | None:
    """Compute area-weighted average percentage for `attr` across plots that have it."""
    weighted_sum = Decimal("0")
    weight_total = Decimal("0")
    for item in insights:
        val = getattr(item, attr)
        area = area_by_plot.get(item.field_plot_id, Decimal("0"))
        if val is not None and area > 0:
            weighted_sum += val * area
            weight_total += area
    if weight_total <= 0:
        return None
    return (weighted_sum / weight_total).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def _build_farm_insight_summary(
    plots: Sequence[FieldPlot],
    insights_by_plot: dict[int, PlotInsight],
    total_area_ha: Decimal,
) -> FarmInsightSummary:
    """Aggregate precomputed `PlotInsight` rows into farm-level totals and attention queue."""
    area_by_plot = {p.pk: (p.area_ha or Decimal("0")) for p in plots}
    stage_counts: dict[str, int] = defaultdict(int)
    stage_areas: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    compliance_areas: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    attention_candidates: list[FarmAttentionRow] = []
    latest_optical_date: date | None = None
    eudr_alert_plots = 0

    for plot in plots:
        area = plot.area_ha or Decimal("0")
        insight = insights_by_plot.get(plot.pk)
        if insight is None:
            stage_counts[PlotInsight.CoverageStage.NO_READING] += 1
            stage_areas[PlotInsight.CoverageStage.NO_READING] += area
            compliance_areas["unchecked"] += area
            continue

        stage_counts[insight.coverage_stage] += 1
        stage_areas[insight.coverage_stage] += area

        comp_key = insight.compliance_status or "unchecked"
        compliance_areas[comp_key] += area
        if insight.eudr_alert:
            eudr_alert_plots += 1

        if insight.latest_observed_at is not None and (
            latest_optical_date is None or insight.latest_observed_at > latest_optical_date
        ):
            latest_optical_date = insight.latest_observed_at

        if insight.alert_level != PlotInsight.AlertLevel.NONE:
            reasons = tuple(
                str(r.get("message", ""))
                for r in (insight.alert_reasons or [])
                if isinstance(r, dict) and r.get("message")
            )
            attention_candidates.append(
                FarmAttentionRow(
                    plot_id=plot.pk,
                    plot_name=plot.name,
                    area_ha=area,
                    alert_level=insight.alert_level,
                    reasons=reasons,
                )
            )

    attention_candidates.sort(
        key=lambda row: (-_INSIGHT_SEVERITY_ORDER.get(row.alert_level, 0), -row.area_ha, row.plot_name)
    )

    coverage_buckets: list[FarmCoverageBucket] = []
    for stage_key, stage_label in _COVERAGE_STAGE_ORDER:
        area_val = stage_areas[stage_key].quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        pct = (
            ((area_val / total_area_ha) * Decimal("100")).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
            if total_area_ha > 0
            else Decimal("0.0")
        )
        coverage_buckets.append(
            FarmCoverageBucket(
                stage=stage_key,
                label=stage_label,
                plot_count=stage_counts[stage_key],
                area_ha=area_val,
                pct_of_total=pct,
            )
        )

    lu_insights = [i for i in insights_by_plot.values() if i.land_use_year is not None]
    lu_years = [i.land_use_year for i in lu_insights if i.land_use_year is not None]
    latest_lu_year = max(lu_years) if lu_years else None

    return FarmInsightSummary(
        insights_ready_count=len(insights_by_plot),
        total_plots_count=len(plots),
        latest_optical_date=latest_optical_date,
        attention_rows=tuple(attention_candidates[:8]),
        attention_total_count=len(attention_candidates),
        coverage_buckets=tuple(coverage_buckets),
        compliance_clean_ha=compliance_areas[ComplianceCheck.Status.CLEAN].quantize(Decimal("0.01")),
        compliance_warning_ha=compliance_areas[ComplianceCheck.Status.WARNING].quantize(Decimal("0.01")),
        compliance_blocked_ha=compliance_areas[ComplianceCheck.Status.BLOCKED].quantize(Decimal("0.01")),
        compliance_unchecked_ha=compliance_areas["unchecked"].quantize(Decimal("0.01")),
        land_use_year=latest_lu_year,
        land_use_soy_pct=_weighted_pct(lu_insights, area_by_plot, "soy_pct"),
        land_use_other_crops_pct=_weighted_pct(lu_insights, area_by_plot, "other_crops_pct"),
        land_use_pasture_pct=_weighted_pct(lu_insights, area_by_plot, "pasture_pct"),
        land_use_native_veg_pct=_weighted_pct(lu_insights, area_by_plot, "native_veg_pct"),
        eudr_alert_plots=eudr_alert_plots,
    )


def _build_farm_vigor_chart_payload(
    plots: Sequence[FieldPlot],
    *,
    compare_plot_id: int | None = None,
    lookback_days: int = 180,
) -> dict[str, Any]:
    """Build area-weighted weekly farm NDVI series (only weeks with >=50% area coverage)."""
    if not plots:
        return {
            "labels": [],
            "dates": [],
            "farm_ndvi": [],
            "covered_pct": [],
            "compare_ndvi": [],
            "has_points": False,
        }

    raw_cutoff = timezone.localdate() - timedelta(days=lookback_days)
    cutoff = raw_cutoff - timedelta(days=raw_cutoff.weekday())
    area_by_plot = {p.pk: (p.area_ha or Decimal("0")) for p in plots}
    monitored_area = sum(
        (p.area_ha or Decimal("0") for p in plots if p.is_monitoring_active),
        start=Decimal("0"),
    )
    if monitored_area <= 0:
        monitored_area = sum(area_by_plot.values(), start=Decimal("0"))

    obs_qs = (
        PlotOpticalObservation.objects.filter(
            field_plot__in=plots,
            series_kind=PlotOpticalObservation.SeriesKind.MONITORING,
            observed_at__gte=cutoff,
            ndvi_mean__isnull=False,
        )
        .order_by("observed_at", "created_at")
        .values_list("field_plot_id", "observed_at", "ndvi_mean")
    )

    weekly_by_plot: dict[date, dict[int, Decimal]] = defaultdict(dict)
    for plot_id, observed_at, ndvi_val in obs_qs:
        week_monday = observed_at - timedelta(days=observed_at.weekday())
        weekly_by_plot[week_monday][plot_id] = ndvi_val

    labels: list[str] = []
    dates: list[str] = []
    farm_ndvi: list[float | None] = []
    covered_pct: list[float] = []
    compare_ndvi: list[float | None] = []

    for week_monday in sorted(weekly_by_plot):
        plot_map = weekly_by_plot[week_monday]
        covered_area = sum((area_by_plot.get(pid, Decimal("0")) for pid in plot_map), start=Decimal("0"))
        cov_ratio = float(covered_area / monitored_area) if monitored_area > 0 else 0.0
        labels.append(week_monday.strftime("%d/%m"))
        dates.append(week_monday.isoformat())
        covered_pct.append(round(cov_ratio * 100.0, 1))

        if cov_ratio >= 0.5 and covered_area > 0:
            weighted_val = sum(
                (val * area_by_plot.get(pid, Decimal("0")) for pid, val in plot_map.items()),
                start=Decimal("0"),
            ) / covered_area
            farm_ndvi.append(round(float(weighted_val), 4))
        else:
            farm_ndvi.append(None)

        if compare_plot_id is not None:
            comp_val = plot_map.get(compare_plot_id)
            compare_ndvi.append(round(float(comp_val), 4) if comp_val is not None else None)

    compare_name = next((p.name for p in plots if p.pk == compare_plot_id), "")
    has_points = any(v is not None for v in farm_ndvi) or any(v is not None for v in compare_ndvi)
    return {
        "labels": labels,
        "dates": dates,
        "farm_ndvi": farm_ndvi,
        "covered_pct": covered_pct,
        "compare_plot_id": compare_plot_id,
        "compare_plot_name": compare_name,
        "compare_ndvi": compare_ndvi,
        "has_points": has_points,
    }
