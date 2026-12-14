"""View mixins enforcing authenticated company membership and geomonitoring roles."""

from typing import Any

from django.http import HttpRequest
from django.views.generic.base import ContextMixin

from accounts.rules.account_access import ActiveAccountRequiredMixin
from companies.rules.company_access import CompanyContextMixin
from geomonitoring.rules import require_company_monitoring_access
from geomonitoring.types import MonitoringActorContext


class ErpGeomonitoringContextMixin(
    ActiveAccountRequiredMixin,
    CompanyContextMixin,
    ContextMixin,
):
    """Authorize ERP geomonitoring views using `CompanyContextMixin` and `geomonitoring.rules`."""

    require_manage_access: bool = False
    monitoring_context: MonitoringActorContext

    def check_company_permissions(self, request: HttpRequest) -> None:
        """Validate active user, company membership, and write role when `require_manage_access` is True."""
        self.monitoring_context = require_company_monitoring_access(
            request.user,
            self.company.pk,
            manage=self.require_manage_access,
        )

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Expose resolved monitoring permissions cleanly to ERP templates."""
        context = super().get_context_data(**kwargs)
        context.update(
            {
                "monitoring_context": self.monitoring_context,
                "can_manage_geomonitoring": self.monitoring_context.can_manage,
            }
        )
        return context
