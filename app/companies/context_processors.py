"""Template context for the user's company switcher."""

from typing import Any

from django.http import HttpRequest

from companies.models import MembershipRole
from companies.navigation import (
    get_active_company_memberships,
    get_selected_company_membership,
)


def company_navigation(request: HttpRequest) -> dict[str, Any]:
    """Expose only active memberships and the validated UI selection."""

    memberships = list(get_active_company_memberships(request.user))
    selected_membership = get_selected_company_membership(request, memberships)
    can_manage_company = bool(
        selected_membership
        and any(
            role.active and role.role == MembershipRole.Role.ADMINISTRATOR
            for role in selected_membership.roles.all()
        )
    )
    return {
        "company_memberships": memberships,
        "selected_company_membership": selected_membership,
        "has_multiple_companies": len(memberships) > 1,
        # This controls navigation visibility only; company views enforce roles.
        "can_manage_company": can_manage_company,
    }
