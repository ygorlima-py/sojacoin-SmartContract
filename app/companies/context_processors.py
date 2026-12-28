"""Template context for the user's company switcher."""

from typing import Any

from django.http import HttpRequest

from companies.models import Company
from companies.navigation import (
    get_active_company_memberships,
    get_selected_company_membership,
)
from companies.rules.permissions import has_module_permission, is_company_admin


def company_navigation(request: HttpRequest) -> dict[str, Any]:
    """Expose only active memberships and the validated UI selection."""

    memberships = list(get_active_company_memberships(request.user))
    selected_membership = get_selected_company_membership(request, memberships)
    can_manage_company = bool(
        selected_membership and is_company_admin(selected_membership)
    )
    can_browse_receipts_nav = bool(
        selected_membership
        and has_module_permission(selected_membership, "can_receive_grains")
    )
    company_has_units = bool(
        selected_membership and selected_membership.company.units.exists()
    )
    company_has_warehouses = bool(
        selected_membership
        and selected_membership.company.units.filter(
            active=True,
            is_warehouse=True,
        ).exists()
    )
    selected_workspace_is_personal = bool(
        selected_membership
        and selected_membership.company.workspace_type == Company.WorkspaceType.PERSONAL
    )
    return {
        "company_memberships": memberships,
        "selected_company_membership": selected_membership,
        "has_multiple_companies": len(memberships) > 1,
        "selected_workspace_is_personal": selected_workspace_is_personal,
        "company_has_units": company_has_units,
        "company_has_warehouses": company_has_warehouses,
        "can_browse_receipts_nav": can_browse_receipts_nav,
        # This controls navigation visibility only; company views enforce roles.
        "can_manage_company": can_manage_company,
    }
