"""Centralized authorization and multi-tenant scoping rules for geomonitoring.

Keeps standalone monitoring (creator-owned `FarmProperty` and loose `FieldPlot`
records without a `company`) strictly separated from ERP monitoring (`company`
and optional `participant` scoped to an active `CompanyMembership`).
"""

from accounts.rules.account_access import is_active_account
from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied
from django.db.models import Q, QuerySet
from django.http import Http404

from companies.models import Company, CompanyMembership, MembershipRole
from companies.rules.company_access import (
    get_membership_for_user,
    require_active_company,
)
from companies.rules.permissions import (
    can_membership_see_participant,
    can_membership_see_record,
    visible_queryset_for_membership,
)
from geomonitoring.models import ComplianceCheck, FarmProperty, FieldPlot
from geomonitoring.types import MonitoringActorContext
from participants.models import Participant

# Geomonitoring is freely available to all active company members within their
# Step 1 visibility scope (all units, assigned units, or creator-only).
ERP_GEOMONITORING_MANAGE_ROLES: tuple[str, ...] = tuple(MembershipRole.Role.values)


def require_monitoring_user(user: AbstractBaseUser | None) -> AbstractBaseUser:
    """Ensure the actor is authenticated and has an active user account."""
    if not is_active_account(user):
        raise PermissionDenied("É necessário estar autenticado com uma conta ativa.")
    return user


def has_erp_geomonitoring_manage_role(membership: CompanyMembership) -> bool:
    """Geomonitoring is open to every active company member within their scope."""
    return bool(membership.active)


def require_company_monitoring_access(
    user: AbstractBaseUser | None,
    company_id: int,
    *,
    manage: bool = False,
    participant: Participant | None = None,
) -> MonitoringActorContext:
    """Authorize a user to view or manage geomonitoring records inside a company.

    Raises `Http404` when the user has no active membership in `company_id` (hiding
    other tenants' existence) and `PermissionDenied` when company status or
    participant visibility checks fail.
    """
    active_user = require_monitoring_user(user)
    membership = get_membership_for_user(active_user, company_id)

    if manage:
        company = require_active_company(membership)
    else:
        company = membership.company

    if participant is not None:
        if participant.company_id != company.pk:
            raise PermissionDenied(
                "O produtor participante informado não pertence à empresa selecionada."
            )
        if not can_membership_see_participant(membership, participant):
            raise PermissionDenied(
                "Você não tem acesso ao produtor participante informado."
            )

    return MonitoringActorContext(
        user=active_user,
        company=company,
        membership=membership,
        participant=participant,
        can_manage=company.active,
    )


def resolve_monitoring_context(
    user: AbstractBaseUser | None,
    *,
    company_id: int | None = None,
    participant: Participant | None = None,
    manage: bool = True,
) -> MonitoringActorContext:
    """Resolve either standalone or ERP actor context cleanly for creation/list services.

    Prevents ERP-only `participant` links from leaking into standalone requests.
    """
    active_user = require_monitoring_user(user)

    if company_id is None:
        if participant is not None:
            raise PermissionDenied(
                "Não é possível vincular um participante da blockchain fora do contexto de empresa."
            )
        return MonitoringActorContext(
            user=active_user,
            company=None,
            membership=None,
            participant=None,
            can_manage=True,
        )

    return require_company_monitoring_access(
        active_user,
        company_id,
        manage=manage,
        participant=participant,
    )


def require_farm_access(
    user: AbstractBaseUser | None,
    farm_property: FarmProperty,
    *,
    manage: bool = False,
) -> MonitoringActorContext:
    """Authorize viewing or managing a `FarmProperty` in standalone or ERP mode."""
    active_user = require_monitoring_user(user)

    if farm_property.company_id is not None:
        context = require_company_monitoring_access(
            active_user,
            farm_property.company_id,
            manage=manage,
        )
        if not can_membership_see_record(context.membership, farm_property):
            raise PermissionDenied("Você não tem permissão para acessar esta fazenda.")
        return MonitoringActorContext(
            user=context.user,
            company=context.company,
            membership=context.membership,
            participant=farm_property.participant,
            can_manage=context.can_manage,
        )

    if farm_property.created_by_id != active_user.pk:
        raise PermissionDenied("Você não tem permissão para acessar esta fazenda.")

    return MonitoringActorContext(
        user=active_user,
        company=None,
        membership=None,
        participant=None,
        can_manage=True,
    )


def require_plot_access(
    user: AbstractBaseUser | None,
    field_plot: FieldPlot,
    *,
    manage: bool = False,
) -> MonitoringActorContext:
    """Authorize viewing or managing a `FieldPlot` via its farm or standalone creator."""
    active_user = require_monitoring_user(user)

    if field_plot.farm_property_id is not None:
        return require_farm_access(active_user, field_plot.farm_property, manage=manage)

    if field_plot.created_by_id != active_user.pk:
        raise PermissionDenied("Você não tem permissão para acessar este talhão.")

    return MonitoringActorContext(
        user=active_user,
        company=None,
        membership=None,
        participant=None,
        can_manage=True,
    )


def require_plot_target_farm(
    user: AbstractBaseUser | None,
    *,
    farm_property: FarmProperty | None = None,
    company_id: int | None = None,
    manage: bool = True,
) -> MonitoringActorContext:
    """Validate target workspace context before creating or assigning a `FieldPlot` to a farm.

    Ensures:
    - Loose plots without a `FarmProperty` are only permitted in standalone mode (`company_id is None`).
    - Plots in an ERP company workspace must belong to a `FarmProperty` owned by that same company.
    """
    if farm_property is None:
        if company_id is not None:
            raise PermissionDenied(
                "No modo empresa, o talhão precisa estar vinculado a uma fazenda da empresa."
            )
        return resolve_monitoring_context(user, company_id=None, manage=manage)

    if company_id is not None and farm_property.company_id != company_id:
        raise PermissionDenied("A fazenda selecionada não pertence à empresa ativa.")

    return require_farm_access(user, farm_property, manage=manage)


def require_compliance_check_access(
    user: AbstractBaseUser | None,
    compliance_check: ComplianceCheck,
) -> MonitoringActorContext:
    """Authorize reading a saved `ComplianceCheck` via its linked plot or authenticated creator."""
    active_user = require_monitoring_user(user)

    if compliance_check.field_plot_id is not None:
        return require_plot_access(active_user, compliance_check.field_plot, manage=False)

    if compliance_check.checked_by_id != active_user.pk:
        raise PermissionDenied("Você não tem permissão para visualizar esta verificação.")

    return MonitoringActorContext(
        user=active_user,
        company=None,
        membership=None,
        participant=None,
        can_manage=False,
    )


def can_access_farm(
    user: AbstractBaseUser | None,
    farm_property: FarmProperty,
    *,
    manage: bool = False,
) -> bool:
    """Non-throwing helper returning True when `user` can access `farm_property`."""
    try:
        require_farm_access(user, farm_property, manage=manage)
    except (PermissionDenied, Http404):
        return False
    return True


def can_access_plot(
    user: AbstractBaseUser | None,
    field_plot: FieldPlot,
    *,
    manage: bool = False,
) -> bool:
    """Non-throwing helper returning True when `user` can access `field_plot`."""
    try:
        require_plot_access(user, field_plot, manage=manage)
    except (PermissionDenied, Http404):
        return False
    return True


def visible_farms_for_user(
    user: AbstractBaseUser | None,
    *,
    company: Company | None = None,
) -> QuerySet[FarmProperty]:
    """Return `FarmProperty` records visible to `user` in either standalone or ERP mode.

    - When `company` is `None`: returns only standalone farms (`company is None`) created by `user`.
    - When `company` is provided: validates active company membership and returns that company's farms.
    """
    if not is_active_account(user):
        return FarmProperty.objects.none()

    if company is None:
        return FarmProperty.objects.filter(
            company__isnull=True,
            created_by=user,
        )

    try:
        context = require_company_monitoring_access(user, company.pk, manage=False)
    except (PermissionDenied, Http404):
        return FarmProperty.objects.none()

    return visible_queryset_for_membership(
        FarmProperty.objects.filter(company=company),
        context.membership,
    )


def visible_plots_for_user(
    user: AbstractBaseUser | None,
    *,
    company: Company | None = None,
) -> QuerySet[FieldPlot]:
    """Return `FieldPlot` records visible to `user` in either standalone or ERP mode.

    - When `company` is `None`: returns loose plots owned by `user` plus plots in `user`'s
      standalone farms (`company is None`).
    - When `company` is provided: validates active company membership and returns plots belonging
      to that company's visible farms.
    """
    if not is_active_account(user):
        return FieldPlot.objects.none()

    if company is None:
        return FieldPlot.objects.filter(
            Q(farm_property__isnull=True, created_by=user)
            | Q(farm_property__company__isnull=True, farm_property__created_by=user)
        )

    try:
        context = require_company_monitoring_access(user, company.pk, manage=False)
    except (PermissionDenied, Http404):
        return FieldPlot.objects.none()

    return visible_queryset_for_membership(
        FieldPlot.objects.filter(farm_property__company=company),
        context.membership,
        unit_field="farm_property__unit_id",
        owner_field="farm_property__responsible_user_id",
    )
