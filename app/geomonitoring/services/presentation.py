"""Read-only presentation and aggregation queries for geomonitoring screens.

Keeps ORM annotations, permission-scoped filtering, KPI calculations, and Leaflet
GeoJSON FeatureCollection serialization inside services rather than Django views.
"""

from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
import json
from typing import Any

from django.contrib.auth.models import AbstractBaseUser
from django.db.models import Count, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.urls import reverse

from companies.models import Company
from geomonitoring.models import ComplianceCheck, FarmProperty, FieldPlot
from geomonitoring.rules import (
    require_company_monitoring_access,
    require_farm_access,
    require_plot_access,
    visible_farms_for_user,
    visible_plots_for_user,
)
from geomonitoring.services.compliance import build_compliance_overlaps_geojson
from geomonitoring.types import (
    ErpFarmDetailData,
    ErpMonitoringDashboardData,
    ErpPlotDetailData,
    FarmPlotSummaryRow,
    FarmSummaryRow,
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
    plots = tuple(
        farm.field_plots.select_related("created_by")
        .annotate(latest_compliance_id=Subquery(latest_check_id_subquery))
        .order_by("name", "-created_at")
    )
    latest_ids = [
        plot.latest_compliance_id
        for plot in plots
        if getattr(plot, "latest_compliance_id", None)
    ]
    checks_by_id = ComplianceCheck.objects.in_bulk(latest_ids) if latest_ids else {}
    plot_rows = tuple(
        FarmPlotSummaryRow(
            plot=plot,
            latest_check=checks_by_id.get(getattr(plot, "latest_compliance_id", None)),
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
    )


def get_erp_plot_detail(
    user: AbstractBaseUser | None,
    company: Company,
    plot_id: int,
) -> ErpPlotDetailData:
    """Load one company `FieldPlot`, GeoJSON geometry, compliance snapshot, and NDVI count."""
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
    ndvi_count = plot.optical_observations.count()
    status_map = {plot.pk: latest_check.status} if latest_check is not None else None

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
