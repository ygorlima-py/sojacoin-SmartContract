"""Services that deactivate access records and append their audit entries."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import datetime
from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction as db_transaction
from django.utils import timezone

from accounts.rules.account_access import is_active_account

from ..models import (
    AccessChange,
    Company,
    CompanyMembership,
    MembershipRole,
    Unit,
    UnitAccess,
)
from ..rules.company_access import has_administrator_role
from ..rules.role_access import (
    require_administrator_access,
    require_role_grant_access,
)


def record_access_change(
    *,
    company_id: int,
    membership: CompanyMembership,
    actor: AbstractBaseUser,
    action: str,
    unit: Unit | None = None,
    previous_value: Mapping[str, object] | None = None,
    new_value: Mapping[str, object] | None = None,
    transaction_hash: str = "",
    occurred_at: datetime | None = None,
) -> AccessChange:
    """Append one company-scoped access change to the immutable history."""

    if membership.company_id != company_id:
        raise ValidationError("The membership does not belong to this company.")
    if unit is not None and unit.company_id != company_id:
        raise ValidationError("The unit does not belong to this company.")

    return AccessChange.objects.create(
        company_id=company_id,
        membership=membership,
        unit=unit,
        actor=actor,
        action=action,
        previous_value=dict(previous_value or {}),
        new_value=dict(new_value or {}),
        transaction=transaction_hash,
        occurred_at=occurred_at or timezone.now(),
    )


def _require_corporate_membership_status_actor(
    membership: CompanyMembership,
    actor: AbstractBaseUser,
) -> None:
    """Validate active admin actor and Business Account before toggling membership."""

    require_administrator_access(actor, membership.company_id)
    if membership.company.workspace_type != Company.WorkspaceType.COMPANY:
        raise PermissionDenied(
            "A gestão de membros está disponível apenas para Contas Empresariais."
        )


def deactivate_membership(
    membership: CompanyMembership,
    actor: AbstractBaseUser,
) -> AccessChange:
    """Deactivate a Business Account membership while preserving audit & portfolio data."""

    _require_corporate_membership_status_actor(membership, actor)

    with db_transaction.atomic():
        locked = (
            CompanyMembership.objects.select_for_update(of=("self",))
            .select_related("company", "user")
            .get(pk=membership.pk, company_id=membership.company_id)
        )
        if not locked.active:
            raise ValidationError("Este membro já está desativado.")
        if actor.pk == locked.user_id:
            raise ValidationError("Você não pode desativar o seu próprio acesso na empresa.")

        if has_administrator_role(locked):
            other_admin_exists = (
                MembershipRole.objects.filter(
                    membership__company_id=locked.company_id,
                    membership__active=True,
                    role=MembershipRole.Role.ADMINISTRATOR,
                    active=True,
                )
                .exclude(membership=locked)
                .exists()
            )
            if not other_admin_exists:
                raise ValidationError(
                    "A empresa precisa manter pelo menos um administrador ativo."
                )

        locked.active = False
        locked.save(update_fields=("active", "updated_at"))
        membership.active = False
        return record_access_change(
            company_id=locked.company_id,
            membership=locked,
            actor=actor,
            action=AccessChange.Action.MEMBERSHIP_REVOKED,
            previous_value={"active": True, "user_id": locked.user_id},
            new_value={"active": False, "user_id": locked.user_id},
        )


def reactivate_membership(
    membership: CompanyMembership,
    actor: AbstractBaseUser,
) -> AccessChange:
    """Reactivate an inactive Business Account membership and record the audit entry."""

    _require_corporate_membership_status_actor(membership, actor)

    with db_transaction.atomic():
        locked = (
            CompanyMembership.objects.select_for_update(of=("self",))
            .select_related("company", "user", "user__profile")
            .get(pk=membership.pk, company_id=membership.company_id)
        )
        if locked.active:
            raise ValidationError("Este membro já está ativo.")
        if not is_active_account(locked.user):
            raise ValidationError(
                "A conta deste usuário está inativa na plataforma."
            )

        locked.active = True
        locked.save(update_fields=("active", "updated_at"))
        membership.active = True
        return record_access_change(
            company_id=locked.company_id,
            membership=locked,
            actor=actor,
            action=AccessChange.Action.MEMBERSHIP_GRANTED,
            previous_value={"active": False, "user_id": locked.user_id},
            new_value={"active": True, "user_id": locked.user_id},
        )


def grant_membership_role(
    membership: CompanyMembership,
    role: str,
    actor: AbstractBaseUser,
) -> MembershipRole:
    """Grant one active SaaS function and append its immutable history row."""

    require_role_grant_access(actor, membership)
    if not membership.active:
        raise ValidationError("Não é possível conceder função a um membro inativo.")

    valid_roles = {value for value, _label in MembershipRole.Role.choices}
    if role not in valid_roles:
        raise ValidationError({"role": "Função inválida."})

    if MembershipRole.objects.filter(
        membership=membership,
        role=role,
        active=True,
    ).exists():
        raise ValidationError("Esta função já está ativa para este membro.")

    try:
        with db_transaction.atomic():
            membership_role = MembershipRole.objects.create(
                membership=membership,
                role=role,
                active=True,
                granted_by=actor,
            )
            record_access_change(
                company_id=membership.company_id,
                membership=membership,
                actor=actor,
                action=AccessChange.Action.ROLE_GRANTED,
                new_value={"active": True, "role": role},
            )
    except IntegrityError as error:
        # The conditional unique constraint protects against concurrent grants.
        raise ValidationError(
            "Esta função já está ativa para este membro."
        ) from error

    return membership_role


def revoke_membership_role(
    role: MembershipRole,
    actor: AbstractBaseUser,
) -> AccessChange:
    """Revoke a role without deleting it and append the role change history."""

    if not role.active:
        raise ValidationError("The role is already inactive.")

    revoked_at = timezone.now()
    with db_transaction.atomic():
        role.active = False
        role.revoked_at = revoked_at
        role.save(update_fields=("active", "revoked_at", "updated_at"))
        return record_access_change(
            company_id=role.membership.company_id,
            membership=role.membership,
            actor=actor,
            action=AccessChange.Action.ROLE_REVOKED,
            previous_value={"active": True, "role": role.role},
            new_value={"active": False, "revoked_at": revoked_at.isoformat()},
            occurred_at=revoked_at,
        )


def set_unit_access(
    membership: CompanyMembership,
    unit: Unit,
    actor: AbstractBaseUser,
    *,
    can_view: bool,
    can_receive: bool,
    can_issue: bool,
    can_audit: bool,
    can_authorize_withdrawal: bool = False,
    can_complete_withdrawal: bool = False,
) -> UnitAccess | None:
    """Create, update or deactivate one company-scoped unit grant.

    The SaaS grant is intentionally separate from any wallet permission sent
    to the blockchain. When all flags are false, an existing grant is marked
    inactive instead of being deleted.
    """

    if membership.company_id != unit.company_id:
        raise ValidationError("O vínculo e a unidade devem pertencer à mesma empresa.")

    require_administrator_access(actor, membership.company_id)
    if not membership.active:
        raise ValidationError("Não é possível conceder acesso a um membro inativo.")

    values = {
        "can_view": can_view,
        "can_receive": can_receive,
        "can_issue": can_issue,
        "can_audit": can_audit,
        "can_authorize_withdrawal": can_authorize_withdrawal,
        "can_complete_withdrawal": can_complete_withdrawal,
    }
    access = UnitAccess.objects.filter(
        membership=membership,
        unit=unit,
    ).first()

    if not any(values.values()):
        if access is None or not access.active:
            return access
        return deactivate_unit_access(access, actor)

    if access is not None and access.active and all(
        getattr(access, field_name) == value
        for field_name, value in values.items()
    ):
        return access

    previous_value = (
        {
            "active": access.active,
            **{
                field_name: getattr(access, field_name)
                for field_name in values
            },
        }
        if access is not None
        else {}
    )

    try:
        with db_transaction.atomic():
            if access is None:
                access = UnitAccess.objects.create(
                    membership=membership,
                    unit=unit,
                    active=True,
                    **values,
                )
            else:
                for field_name, value in values.items():
                    setattr(access, field_name, value)
                access.active = True
                access.save(
                    update_fields=(
                        *values.keys(),
                        "active",
                        "updated_at",
                    )
                )

            record_access_change(
                company_id=membership.company_id,
                membership=membership,
                unit=unit,
                actor=actor,
                action=AccessChange.Action.UNIT_ACCESS_UPDATED,
                previous_value=previous_value,
                new_value={"active": True, **values},
            )
    except IntegrityError as error:
        raise ValidationError(
            "Já existe um acesso para este membro e esta unidade."
        ) from error

    return access


def deactivate_unit_access(
    access: UnitAccess,
    actor: AbstractBaseUser,
) -> AccessChange:
    """Deactivate a unit grant and preserve its previous permission flags."""

    if not access.active:
        raise ValidationError("The unit access is already inactive.")

    previous_value = {
        "active": access.active,
        "can_view": access.can_view,
        "can_receive": access.can_receive,
        "can_issue": access.can_issue,
        "can_audit": access.can_audit,
        "can_authorize_withdrawal": access.can_authorize_withdrawal,
        "can_complete_withdrawal": access.can_complete_withdrawal,
    }
    with db_transaction.atomic():
        access.active = False
        access.save(update_fields=("active", "updated_at"))
        return record_access_change(
            company_id=access.unit.company_id,
            membership=access.membership,
            unit=access.unit,
            actor=actor,
            action=AccessChange.Action.UNIT_ACCESS_UPDATED,
            previous_value=previous_value,
            new_value={"active": False},
        )


def update_member_permissions(
    *,
    membership: CompanyMembership,
    actor: AbstractBaseUser,
    visibility_scope: str,
    is_admin: bool = False,
    unit_ids: Collection[int] = (),
    can_manage_producers: bool = False,
    can_manage_orders: bool = False,
    can_manage_cprs: bool = False,
    can_manage_contracts: bool = False,
    can_receive_grains: bool = False,
) -> CompanyMembership:
    """Update a member's visibility scope, module flags, admin status, and unit links atomically."""

    require_administrator_access(actor, membership.company_id)
    if not membership.active:
        raise ValidationError("Não é possível alterar permissões de um membro inativo.")

    valid_scopes = {choice for choice, _label in CompanyMembership.VisibilityScope.choices}
    if visibility_scope not in valid_scopes:
        raise ValidationError({"visibility_scope": "Opção de visualização inválida."})

    was_admin = has_administrator_role(membership)
    if is_admin and visibility_scope != CompanyMembership.VisibilityScope.ALL_UNITS:
        visibility_scope = CompanyMembership.VisibilityScope.ALL_UNITS

    if actor.pk == membership.user_id and was_admin and not is_admin:
        raise ValidationError(
            "Você não pode remover seu próprio acesso de administrador."
        )

    if was_admin and not is_admin:
        other_admin_exists = MembershipRole.objects.filter(
            membership__company_id=membership.company_id,
            membership__active=True,
            role=MembershipRole.Role.ADMINISTRATOR,
            active=True,
        ).exclude(membership=membership).exists()
        if not other_admin_exists:
            raise ValidationError(
                "A empresa precisa manter pelo menos um administrador ativo."
            )

    requested_unit_ids = {int(uid) for uid in unit_ids}
    if visibility_scope == CompanyMembership.VisibilityScope.ALL_UNITS or is_admin:
        selected_units: list[Unit] = []
    else:
        selected_units = list(
            Unit.objects.filter(
                company_id=membership.company_id,
                pk__in=requested_unit_ids,
            )
        )
        if len(selected_units) != len(requested_unit_ids):
            raise ValidationError("Uma das unidades informadas não pertence à empresa.")
        inactive_new = [
            u for u in selected_units
            if not u.active
            and not UnitAccess.objects.filter(
                membership=membership, unit=u, active=True
            ).exists()
        ]
        if inactive_new:
            raise ValidationError("Não é possível vincular uma unidade inativa.")
        if visibility_scope == CompanyMembership.VisibilityScope.SELECTED_UNITS and not selected_units:
            raise ValidationError(
                "Selecione ao menos uma unidade para o membro visualizar."
            )
        if (
            visibility_scope == CompanyMembership.VisibilityScope.OWN_RECORDS
            and not selected_units
            and Unit.objects.filter(company_id=membership.company_id, active=True).exists()
        ):
            raise ValidationError(
                "Selecione em qual unidade essa pessoa trabalha."
            )

    if is_admin:
        can_manage_producers = True
        can_manage_orders = True
        can_manage_cprs = True
        can_manage_contracts = True
        can_receive_grains = True

    previous_state = {
        "visibility_scope": membership.visibility_scope,
        "is_admin": was_admin,
        "can_manage_producers": membership.can_manage_producers,
        "can_manage_orders": membership.can_manage_orders,
        "can_manage_cprs": membership.can_manage_cprs,
        "can_manage_contracts": membership.can_manage_contracts,
        "can_receive_grains": membership.can_receive_grains,
        "unit_ids": sorted(
            UnitAccess.objects.filter(membership=membership, active=True).values_list(
                "unit_id", flat=True
            )
        ),
    }

    with db_transaction.atomic():
        membership.visibility_scope = visibility_scope
        membership.can_manage_producers = can_manage_producers
        membership.can_manage_orders = can_manage_orders
        membership.can_manage_cprs = can_manage_cprs
        membership.can_manage_contracts = can_manage_contracts
        membership.can_receive_grains = can_receive_grains
        membership.save(
            update_fields=(
                "visibility_scope",
                "can_manage_producers",
                "can_manage_orders",
                "can_manage_cprs",
                "can_manage_contracts",
                "can_receive_grains",
                "updated_at",
            )
        )

        # Sync ADMINISTRATOR role and deactivate legacy roles removed from the UI.
        if is_admin and not was_admin:
            grant_membership_role(
                membership=membership,
                role=MembershipRole.Role.ADMINISTRATOR,
                actor=actor,
            )
        elif not is_admin and was_admin:
            for active_admin_role in MembershipRole.objects.filter(
                membership=membership,
                role=MembershipRole.Role.ADMINISTRATOR,
                active=True,
            ):
                revoke_membership_role(active_admin_role, actor)

        for legacy_role in MembershipRole.objects.filter(
            membership=membership,
            active=True,
        ).exclude(role=MembershipRole.Role.ADMINISTRATOR):
            revoke_membership_role(legacy_role, actor)

        selected_by_id = {u.pk: u for u in selected_units}
        existing_grants = {
            grant.unit_id: grant
            for grant in UnitAccess.objects.filter(membership=membership).select_related("unit")
        }

        for unit_id, grant in existing_grants.items():
            if unit_id not in selected_by_id:
                if grant.active:
                    deactivate_unit_access(grant, actor)
                continue
            target_unit = selected_by_id[unit_id]
            set_unit_access(
                membership=membership,
                unit=target_unit,
                actor=actor,
                can_view=True,
                can_receive=bool(can_receive_grains and target_unit.is_warehouse),
                can_issue=False,
                can_audit=False,
                can_authorize_withdrawal=False,
                can_complete_withdrawal=False,
            )

        for unit_id, target_unit in selected_by_id.items():
            if unit_id not in existing_grants:
                set_unit_access(
                    membership=membership,
                    unit=target_unit,
                    actor=actor,
                    can_view=True,
                    can_receive=bool(can_receive_grains and target_unit.is_warehouse),
                    can_issue=False,
                    can_audit=False,
                    can_authorize_withdrawal=False,
                    can_complete_withdrawal=False,
                )

        new_state = {
            "visibility_scope": membership.visibility_scope,
            "is_admin": is_admin,
            "can_manage_producers": membership.can_manage_producers,
            "can_manage_orders": membership.can_manage_orders,
            "can_manage_cprs": membership.can_manage_cprs,
            "can_manage_contracts": membership.can_manage_contracts,
            "can_receive_grains": membership.can_receive_grains,
            "unit_ids": sorted(selected_by_id.keys()),
        }
        if new_state != previous_state:
            record_access_change(
                company_id=membership.company_id,
                membership=membership,
                actor=actor,
                action=AccessChange.Action.ROLE_GRANTED
                if is_admin and not was_admin
                else AccessChange.Action.UNIT_ACCESS_UPDATED,
                previous_value=previous_state,
                new_value=new_state,
            )

    return membership
