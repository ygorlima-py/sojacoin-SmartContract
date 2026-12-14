"""Read-only presentation and aggregation queries for geomonitoring screens.

Keeps ORM annotations, permission-scoped filtering, KPI calculations, and Leaflet
GeoJSON FeatureCollection serialization inside services rather than Django views.
"""

from collections.abc import Iterable
from decimal import Decimal
import json
from typing import Any

from django.contrib.auth.models import AbstractBaseUser
from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.urls import reverse

from companies.models import Company
from geomonitoring.models import FarmProperty, FieldPlot
from geomonitoring.rules import (
    require_company_monitoring_access,
    require_farm_access,
    require_plot_access,
    visible_farms_for_user,
    visible_plots_for_user,
)
from geomonitoring.types import (
    ErpFarmDetailData,
    ErpMonitoringDashboardData,
    ErpPlotDetailData,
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
    plots_qs = (
        visible_plots_for_user(user, company=company)
        .select_related("farm_property", "farm_property__participant")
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

    farm_rows = tuple(
        FarmSummaryRow(
            farm=farm,
            plot_count=int(farm.plot_count_agg or 0),
            total_area_ha=farm.total_area_agg or Decimal("0.0000"),
        )
        for farm in farms_qs
    )
    plots = list(plots_qs)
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

    plots = tuple(
        farm.field_plots.select_related("created_by").order_by("name", "-created_at")
    )
    total_area_ha = sum((plot.area_ha for plot in plots), start=Decimal("0.0000"))
    active_monitoring_plots = sum(1 for plot in plots if plot.is_monitoring_active)

    return ErpFarmDetailData(
        actor_context=context,
        farm=farm,
        plots=plots,
        total_area_ha=total_area_ha,
        active_monitoring_plots=active_monitoring_plots,
        plots_geojson=serialize_plots_to_geojson(plots, company_id=company.pk),
        farm_point_geojson=(
            serialize_farm_points_to_geojson([farm], company_id=company.pk)
            if farm.location is not None
            else None
        ),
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
        plot.compliance_checks.select_related("checked_by").order_by("-created_at")[:5]
    )
    latest_check = compliance_history[0] if compliance_history else None
    ndvi_count = plot.ndvi_observations.count()

    return ErpPlotDetailData(
        actor_context=context,
        plot=plot,
        plot_geojson=serialize_plots_to_geojson([plot], company_id=company.pk),
        latest_compliance_check=latest_check,
        compliance_history=compliance_history,
        ndvi_observation_count=ndvi_count,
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
) -> dict[str, Any]:
    """Serialize `FieldPlot` geometries into an RFC 7946 GeoJSON FeatureCollection."""
    features: list[dict[str, Any]] = []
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
                    "detail_url": detail_url,
                },
            }
        )
    return {"type": "FeatureCollection", "features": features}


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
