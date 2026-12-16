"""ERP and future monitoring views for the geomonitoring app."""

from geomonitoring.views.erp_farms import (
    ErpFarmClimateRefreshView,
    ErpFarmCreateView,
    ErpFarmDeleteView,
    ErpFarmDetailView,
    ErpFarmUpdateView,
    ErpMonitoringDashboardView,
)
from geomonitoring.views.erp_plots import (
    ErpCeleryTaskStatusView,
    ErpPlotCreateView,
    ErpPlotDeleteView,
    ErpPlotDetailView,
    ErpPlotRunComplianceView,
    ErpPlotSeasonComparisonView,
    ErpPlotSourceFileDownloadView,
    ErpPlotToggleMonitoringView,
    ErpPlotUpdateView,
)

__all__ = [
    "ErpCeleryTaskStatusView",
    "ErpFarmClimateRefreshView",
    "ErpFarmCreateView",
    "ErpFarmDeleteView",
    "ErpFarmDetailView",
    "ErpFarmUpdateView",
    "ErpMonitoringDashboardView",
    "ErpPlotCreateView",
    "ErpPlotDeleteView",
    "ErpPlotDetailView",
    "ErpPlotRunComplianceView",
    "ErpPlotSeasonComparisonView",
    "ErpPlotSourceFileDownloadView",
    "ErpPlotToggleMonitoringView",
    "ErpPlotUpdateView",
]
