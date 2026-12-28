"""Unified 2-axis visibility scope and module permission helpers for company members."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import QuerySet
from django.utils.translation import gettext as _

from ..models import CompanyInvitation, CompanyMembership, MembershipRole, Unit, UnitAccess
from .company_access import get_membership_for_user, require_active_company

if TYPE_CHECKING:
    from participants.models import Participant


MODULE_PERMISSION_SPECS: tuple[tuple[str, str], ...] = (
    ("can_manage_producers", _("Cadastrar e editar produtores")),
    ("can_manage_orders", _("Fazer pedidos")),
    ("can_manage_cprs", _("Fazer CPR")),
    ("can_manage_contracts", _("Fazer contratos com trading")),
    ("can_receive_grains", _("Receber grãos no armazém (NF-e e romaneio)")),
)
MODULE_PERMISSION_FIELDS: frozenset[str] = frozenset(
    field_name for field_name, _label in MODULE_PERMISSION_SPECS
)
_LEGACY_REGISTRATION_MODULES: frozenset[str] = frozenset(
    {
        "can_manage_producers",
        "can_manage_orders",
        "can_manage_cprs",
        "can_manage_contracts",
    }
)


def _active_role_codes(membership: CompanyMembership) -> set[str]:
    """Return active MembershipRole codes, using prefetched roles when available."""

    prefetched = getattr(membership, "_prefetched_objects_cache", {})
    if "roles" in prefetched:
        return {role.role for role in prefetched["roles"] if role.active}
    if hasattr(membership, "active_roles"):
        return {role.role for role in membership.active_roles if role.active}
    return set(
        membership.roles.filter(active=True).values_list("role", flat=True)
    )


def is_company_admin(membership: CompanyMembership) -> bool:
    """Return True when the membership holds an active company administrator role."""

    return MembershipRole.Role.ADMINISTRATOR in _active_role_codes(membership)


def effective_visibility_scope(membership: CompanyMembership) -> str:
    """Return the effective visibility scope; administrators always see all units."""

    if is_company_admin(membership):
        return CompanyMembership.VisibilityScope.ALL_UNITS
    return membership.visibility_scope


def get_assigned_unit_ids(
    membership: CompanyMembership,
    *,
    active_units_only: bool = False,
) -> set[int]:
    """Return unit IDs explicitly granted to this membership via active UnitAccess."""

    queryset = UnitAccess.objects.filter(
        membership=membership,
        active=True,
        unit__company_id=membership.company_id,
    )
    if active_units_only:
        queryset = queryset.filter(unit__active=True)
    return set(queryset.values_list("unit_id", flat=True))


def get_accessible_units(
    membership: CompanyMembership,
    *,
    active_only: bool = True,
    warehouses_only: bool = False,
) -> QuerySet[Unit]:
    """Return units accessible to this member according to their visibility scope."""

    queryset = Unit.objects.filter(company_id=membership.company_id)
    if active_only:
        queryset = queryset.filter(active=True)
    if warehouses_only:
        queryset = queryset.filter(is_warehouse=True)
    if effective_visibility_scope(membership) != CompanyMembership.VisibilityScope.ALL_UNITS:
        queryset = queryset.filter(
            pk__in=get_assigned_unit_ids(membership, active_units_only=active_only)
        )
    return queryset.order_by("name", "pk")


def has_module_permission(membership: CompanyMembership, flag_name: str) -> bool:
    """Return whether a member can perform actions in the given module."""

    if flag_name not in MODULE_PERMISSION_FIELDS:
        raise ValueError(f"Unknown module permission: {flag_name}")
    if is_company_admin(membership):
        return True
    if bool(getattr(membership, flag_name, False)):
        return True

    active_roles = _active_role_codes(membership)
    if (
        flag_name in _LEGACY_REGISTRATION_MODULES
        and MembershipRole.Role.REGISTRATION in active_roles
    ):
        return True
    if flag_name == "can_receive_grains" and MembershipRole.Role.RECEIVING in active_roles:
        return True
    return False


def require_module_permission(
    user: AbstractBaseUser | None,
    company_id: int,
    flag_name: str,
    *,
    require_active: bool = True,
) -> CompanyMembership:
    """Validate active membership, module permission, and optional active company."""

    membership = get_membership_for_user(user, company_id)
    if not has_module_permission(membership, flag_name):
        raise PermissionDenied("Você não tem permissão para realizar esta operação.")
    if require_active:
        require_active_company(membership)
    return membership


def visible_queryset_for_membership(
    queryset: QuerySet,
    membership: CompanyMembership,
    *,
    unit_field: str = "unit_id",
    owner_field: str = "responsible_user_id",
) -> QuerySet:
    """Restrict a company-scoped queryset by ALL_UNITS / SELECTED_UNITS / OWN_RECORDS."""

    scope = effective_visibility_scope(membership)
    if scope == CompanyMembership.VisibilityScope.ALL_UNITS:
        return queryset
    if scope == CompanyMembership.VisibilityScope.SELECTED_UNITS:
        unit_ids = get_assigned_unit_ids(membership)
        if not unit_ids:
            return queryset.none()
        return queryset.filter(**{f"{unit_field}__in": unit_ids})
    if scope == CompanyMembership.VisibilityScope.OWN_RECORDS:
        return queryset.filter(**{owner_field: membership.user_id})
    return queryset.none()


def visible_participants_for_membership(
    membership: CompanyMembership,
    queryset: QuerySet[Participant] | None = None,
) -> QuerySet[Participant]:
    """Filter company participants by ALL_UNITS, linked Unit M2M, or current owner."""

    from participants.models import Participant

    base_qs = (
        queryset
        if queryset is not None
        else Participant.objects.filter(company_id=membership.company_id)
    )
    scope = effective_visibility_scope(membership)
    if scope == CompanyMembership.VisibilityScope.ALL_UNITS:
        return base_qs
    if scope == CompanyMembership.VisibilityScope.SELECTED_UNITS:
        unit_ids = get_assigned_unit_ids(membership)
        if not unit_ids:
            return base_qs.none()
        return base_qs.filter(units__id__in=unit_ids).distinct()
    if scope == CompanyMembership.VisibilityScope.OWN_RECORDS:
        return base_qs.filter(responsible_user_id=membership.user_id)
    return base_qs.none()


def can_membership_see_record(
    membership: CompanyMembership,
    record: Any,
    *,
    unit_attr: str = "unit_id",
    owner_attr: str = "responsible_user_id",
) -> bool:
    """Check whether a single record belongs to the membership's visibility scope."""

    if getattr(record, "company_id", None) != membership.company_id:
        return False
    scope = effective_visibility_scope(membership)
    if scope == CompanyMembership.VisibilityScope.ALL_UNITS:
        return True
    if scope == CompanyMembership.VisibilityScope.SELECTED_UNITS:
        unit_id = getattr(record, unit_attr, None)
        return unit_id is not None and unit_id in get_assigned_unit_ids(membership)
    if scope == CompanyMembership.VisibilityScope.OWN_RECORDS:
        return getattr(record, owner_attr, None) == membership.user_id
    return False


def can_membership_see_participant(
    membership: CompanyMembership,
    participant: Participant,
) -> bool:
    """Check whether a participant is visible under the membership's visibility scope."""

    if participant.company_id != membership.company_id:
        return False
    scope = effective_visibility_scope(membership)
    if scope == CompanyMembership.VisibilityScope.ALL_UNITS:
        return True
    if scope == CompanyMembership.VisibilityScope.SELECTED_UNITS:
        unit_ids = get_assigned_unit_ids(membership)
        if not unit_ids:
            return False
        return participant.units.filter(pk__in=unit_ids).exists()
    if scope == CompanyMembership.VisibilityScope.OWN_RECORDS:
        return participant.responsible_user_id == membership.user_id
    return False


def resolve_unit_for_membership(
    membership: CompanyMembership,
    submitted_unit: Unit | None,
) -> Unit | None:
    """Validate and resolve the owning branch Unit when creating/updating a record."""

    scope = effective_visibility_scope(membership)
    if scope == CompanyMembership.VisibilityScope.ALL_UNITS:
        if submitted_unit is not None:
            if submitted_unit.company_id != membership.company_id:
                raise PermissionDenied("A unidade informada não pertence à empresa.")
            if not submitted_unit.active:
                raise ValidationError({"unit": "A unidade selecionada está inativa."})
        return submitted_unit

    allowed_units = list(get_accessible_units(membership, active_only=True))
    allowed_by_id = {unit.pk: unit for unit in allowed_units}

    if submitted_unit is None:
        if len(allowed_units) == 1:
            return allowed_units[0]
        if (
            not allowed_units
            and scope == CompanyMembership.VisibilityScope.OWN_RECORDS
            and not Unit.objects.filter(company_id=membership.company_id, active=True).exists()
        ):
            return None
        raise ValidationError({"unit": "Selecione a unidade responsável pelo lançamento."})

    if submitted_unit.pk not in allowed_by_id:
        raise PermissionDenied("Você não tem acesso para lançar registros nesta unidade.")
    return allowed_by_id[submitted_unit.pk]


def summarize_membership_permissions(membership: CompanyMembership) -> dict[str, Any]:
    """Return human-readable visibility and action labels for templates."""

    is_admin = is_company_admin(membership)
    scope = effective_visibility_scope(membership)
    units = list(get_accessible_units(membership, active_only=False))
    unit_names = [unit.name for unit in units]

    if is_admin:
        scope_label = _("Tudo da empresa (Administrador)")
    elif scope == CompanyMembership.VisibilityScope.ALL_UNITS:
        scope_label = _("Tudo da empresa")
    elif scope == CompanyMembership.VisibilityScope.OWN_RECORDS:
        scope_label = _("Sob sua responsabilidade")
    else:
        scope_label = _("Só das unidades marcadas")

    actions = [
        label
        for field_name, label in MODULE_PERMISSION_SPECS
        if has_module_permission(membership, field_name)
    ]

    return {
        "is_admin": is_admin,
        "scope": scope,
        "scope_label": scope_label,
        "unit_names": unit_names,
        "actions": actions,
    }


def summarize_invitation_permissions(invitation: CompanyInvitation) -> dict[str, Any]:
    """Return human-readable visibility and action labels for a pending invitation."""

    is_admin = bool(
        invitation.is_admin
        or invitation.roles.filter(role=MembershipRole.Role.ADMINISTRATOR).exists()
    )
    scope = (
        CompanyMembership.VisibilityScope.ALL_UNITS
        if is_admin
        else invitation.visibility_scope
    )
    unit_names = [
        access.unit.name
        for access in invitation.unit_accesses.select_related("unit").order_by("unit__name")
    ]

    if is_admin:
        scope_label = _("Tudo da empresa (Administrador)")
    elif scope == CompanyMembership.VisibilityScope.ALL_UNITS:
        scope_label = _("Tudo da empresa")
    elif scope == CompanyMembership.VisibilityScope.OWN_RECORDS:
        scope_label = _("Sob sua responsabilidade")
    else:
        scope_label = _("Só das unidades marcadas")

    legacy_roles = {role.role for role in invitation.roles.all()}
    actions: list[str] = []
    for field_name, label in MODULE_PERMISSION_SPECS:
        enabled = is_admin or bool(getattr(invitation, field_name, False))
        if not enabled and MembershipRole.Role.REGISTRATION in legacy_roles and field_name in _LEGACY_REGISTRATION_MODULES:
            enabled = True
        if not enabled and MembershipRole.Role.RECEIVING in legacy_roles and field_name == "can_receive_grains":
            enabled = True
        if enabled:
            actions.append(label)

    return {
        "is_admin": is_admin,
        "scope": scope,
        "scope_label": scope_label,
        "unit_names": unit_names,
        "actions": actions,
    }
