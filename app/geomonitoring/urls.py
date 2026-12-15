"""URL routes for company-scoped ERP geospatial monitoring (farms and field plots)."""

from django.urls import path

from geomonitoring.views import (
    ErpFarmClimateRefreshView,
    ErpFarmCreateView,
    ErpFarmDeleteView,
    ErpFarmDetailView,
    ErpFarmUpdateView,
    ErpMonitoringDashboardView,
    ErpPlotCreateView,
    ErpPlotDeleteView,
    ErpPlotDetailView,
    ErpPlotRunComplianceView,
    ErpPlotSeasonComparisonView,
    ErpPlotSourceFileDownloadView,
    ErpPlotToggleMonitoringView,
    ErpPlotUpdateView,
)

app_name = "geomonitoring"

urlpatterns = [
    path(
        "<int:company_id>/",
        ErpMonitoringDashboardView.as_view(),
        name="erp_dashboard",
    ),
    path(
        "<int:company_id>/farms/new/",
        ErpFarmCreateView.as_view(),
        name="erp_farm_create",
    ),
    path(
        "<int:company_id>/farms/<int:farm_id>/",
        ErpFarmDetailView.as_view(),
        name="erp_farm_detail",
    ),
    path(
        "<int:company_id>/farms/<int:farm_id>/edit/",
        ErpFarmUpdateView.as_view(),
        name="erp_farm_edit",
    ),
    path(
        "<int:company_id>/farms/<int:farm_id>/climate/refresh/",
        ErpFarmClimateRefreshView.as_view(),
        name="erp_farm_climate_refresh",
    ),
    path(
        "<int:company_id>/farms/<int:farm_id>/delete/",
        ErpFarmDeleteView.as_view(),
        name="erp_farm_delete",
    ),
    path(
        "<int:company_id>/farms/<int:farm_id>/plots/new/",
        ErpPlotCreateView.as_view(),
        name="erp_plot_create",
    ),
    path(
        "<int:company_id>/plots/<int:plot_id>/",
        ErpPlotDetailView.as_view(),
        name="erp_plot_detail",
    ),
    path(
        "<int:company_id>/plots/<int:plot_id>/edit/",
        ErpPlotUpdateView.as_view(),
        name="erp_plot_edit",
    ),
    path(
        "<int:company_id>/plots/<int:plot_id>/toggle-monitoring/",
        ErpPlotToggleMonitoringView.as_view(),
        name="erp_plot_toggle_monitoring",
    ),
    path(
        "<int:company_id>/plots/<int:plot_id>/compliance/check/",
        ErpPlotRunComplianceView.as_view(),
        name="erp_plot_run_compliance",
    ),
    path(
        "<int:company_id>/plots/<int:plot_id>/season-comparison/",
        ErpPlotSeasonComparisonView.as_view(),
        name="erp_plot_season_comparison",
    ),
    path(
        "<int:company_id>/plots/<int:plot_id>/source-file/",
        ErpPlotSourceFileDownloadView.as_view(),
        name="erp_plot_source_file",
    ),
    path(
        "<int:company_id>/plots/<int:plot_id>/delete/",
        ErpPlotDeleteView.as_view(),
        name="erp_plot_delete",
    ),
]
