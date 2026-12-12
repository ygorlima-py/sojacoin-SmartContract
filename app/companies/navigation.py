"""Resolve and remember the company context used by the navigation UI.

The session value is only a navigation preference. Company views must still
validate the requested company against the signed-in user's active membership.
"""

from collections.abc import Sequence

from django.contrib.auth.models import AbstractBaseUser, AnonymousUser
from django.db.models import QuerySet
from django.http import Http404, HttpRequest
from django.urls import reverse

from companies.models import CompanyMembership


ACTIVE_COMPANY_SESSION_KEY = "active_company_id"


def get_active_company_memberships(
    user: AbstractBaseUser | AnonymousUser,
) -> QuerySet[CompanyMembership]:
    """Return the user's active company memberships in display order."""

    if not user.is_authenticated:
        return CompanyMembership.objects.none()

    return (
        CompanyMembership.objects.filter(user=user, active=True)
        .select_related("company")
        .prefetch_related("roles")
        .order_by("company__legal_name", "company_id")
    )


def get_selected_company_membership(
    request: HttpRequest,
    memberships: Sequence[CompanyMembership] | None = None,
) -> CompanyMembership | None:
    """Resolve a remembered company, or the sole membership when unambiguous.

    Stale session values are discarded. A session value never grants access;
    company-scoped views validate membership independently from the URL.
    """

    available = list(
        memberships
        if memberships is not None
        else get_active_company_memberships(request.user)
    )
    raw_company_id = request.session.get(ACTIVE_COMPANY_SESSION_KEY)

    if raw_company_id is not None:
        try:
            company_id = int(raw_company_id)
        except (TypeError, ValueError):
            company_id = None

        if company_id is not None:
            for membership in available:
                if membership.company_id == company_id:
                    return membership

        request.session.pop(ACTIVE_COMPANY_SESSION_KEY, None)

    if len(available) == 1:
        return available[0]
    return None


def remember_company_selection(
    request: HttpRequest,
    membership: CompanyMembership,
) -> None:
    """Remember a membership that the caller has already validated."""

    request.session[ACTIVE_COMPANY_SESSION_KEY] = membership.company_id


def get_company_landing_url(membership: CompanyMembership) -> str:
    """Choose the first useful page for a member's selected company.

    Members enter the dashboard when the company already has units. If it has
    none, send them to the unit list, whose empty state offers unit creation to
    administrators and explains the missing setup to other members.
    """

    company_id = membership.company_id
    if membership.company.units.exists():
        return reverse("dashboard:home", kwargs={"company_id": company_id})
    return reverse("companies:unit_list", kwargs={"company_id": company_id})


def select_company_for_user(
    request: HttpRequest,
    company_id: int,
) -> CompanyMembership:
    """Validate and remember a requested company, hiding unrelated companies."""

    membership = get_active_company_memberships(request.user).filter(
        company_id=company_id
    ).first()
    if membership is None:
        raise Http404

    remember_company_selection(request, membership)
    return membership
