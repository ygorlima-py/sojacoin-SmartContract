"""ERP and future monitoring views for the geomonitoring app."""

from geomonitoring.views.erp_farms import (
    ErpFarmCreateView,
    ErpFarmDeleteView,
    ErpFarmDetailView,
    ErpFarmUpdateView,
    ErpMonitoringDashboardView,
)
from geomonitoring.views.erp_plots import (
    ErpPlotCreateView,
    ErpPlotDeleteView,
    ErpPlotDetailView,
    ErpPlotRunComplianceView,
    ErpPlotSourceFileDownloadView,
    ErpPlotToggleMonitoringView,
    ErpPlotUpdateView,
)

__all__ = [
    "ErpFarmCreateView",
    "ErpFarmDeleteView",
    "ErpFarmDetailView",
    "ErpFarmUpdateView",
    "ErpMonitoringDashboardView",
    "ErpPlotCreateView",
    "ErpPlotDeleteView",
    "ErpPlotDetailView",
    "ErpPlotRunComplianceView",
    "ErpPlotSourceFileDownloadView",
    "ErpPlotToggleMonitoringView",
    "ErpPlotUpdateView",
]
