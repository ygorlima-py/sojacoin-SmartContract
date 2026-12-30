"""ERP and future monitoring views for the geomonitoring app."""

from geomonitoring.views.erp_farms import (
    ErpFarmCreateView,
    ErpFarmDeleteView,
    ErpFarmDetailView,
    ErpFarmEudrExportView,
    ErpFarmUpdateView,
    ErpMonitoringDashboardView,
)
from geomonitoring.views.erp_plots import (
    ErpCeleryTaskStatusView,
    ErpPlotCreateView,
    ErpPlotDeleteView,
    ErpPlotDetailView,
    ErpPlotOpticalTilesView,
    ErpPlotRunComplianceView,
    ErpPlotSeasonComparisonView,
    ErpPlotSourceFileDownloadView,
    ErpPlotToggleMonitoringView,
    ErpPlotUpdateView,
)

__all__ = [
    "ErpCeleryTaskStatusView",
    "ErpFarmCreateView",
    "ErpFarmDeleteView",
    "ErpFarmDetailView",
    "ErpFarmEudrExportView",
    "ErpFarmUpdateView",
    "ErpMonitoringDashboardView",
    "ErpPlotCreateView",
    "ErpPlotDeleteView",
    "ErpPlotDetailView",
    "ErpPlotOpticalTilesView",
    "ErpPlotRunComplianceView",
    "ErpPlotSeasonComparisonView",
    "ErpPlotSourceFileDownloadView",
    "ErpPlotToggleMonitoringView",
    "ErpPlotUpdateView",
]
