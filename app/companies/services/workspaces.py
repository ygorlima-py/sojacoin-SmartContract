"""Workspace provisioning and Personal-to-Business lifecycle services."""

from __future__ import annotations

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from utils.identifiers import is_valid_cnpj, normalize_cnpj

from accounts.rules.account_access import is_active_account

from ..models import AccessChange, Company, CompanyMembership, MembershipRole
from ..rules.company_access import has_administrator_role
from .access_history import record_access_change

DEFAULT_PERSONAL_WORKSPACE_NAME = "Conta Pessoal"


def _require_active_user(user: AbstractBaseUser | None) -> AbstractBaseUser:
    """Reject anonymous or inactive accounts before creating/modifying workspaces."""

    if not is_active_account(user):
        raise ValidationError("A conta informada está inativa ou não autenticada.")
    assert user is not None
    return user


def _validate_corporate_identity(
    *,
    legal_name: str,
    trade_name: str = "",
    cnpj: str,
    exclude_company_id: int | None = None,
) -> tuple[str, str, str]:
    """Normalize and validate corporate identity fields and CNPJ uniqueness."""

    clean_legal_name = " ".join((legal_name or "").split())
    clean_trade_name = " ".join((trade_name or "").split())
    if not clean_legal_name:
        raise ValidationError({"legal_name": "Informe a razão social da empresa."})

    normalized_cnpj = normalize_cnpj(cnpj or "")
    if len(normalized_cnpj) != 14 or not is_valid_cnpj(normalized_cnpj):
        raise ValidationError({"cnpj": "Informe um CNPJ válido com 14 caracteres."})

    duplicate_qs = Company.objects.filter(cnpj=normalized_cnpj)
    if exclude_company_id is not None:
        duplicate_qs = duplicate_qs.exclude(pk=exclude_company_id)
    if duplicate_qs.exists():
        raise ValidationError({"cnpj": "Já existe uma empresa cadastrada com este CNPJ."})

    return clean_legal_name, clean_trade_name, normalized_cnpj


def _provision_founder_membership(
    *,
    company: Company,
    user: AbstractBaseUser,
) -> CompanyMembership:
    """Grant full founder administrator membership and record bootstrap history.

    Founder bootstrap intentionally sets ``granted_by=None`` because no prior
    company administrator exists when a workspace is first created.
    """

    membership = CompanyMembership.objects.create(
        company=company,
        user=user,
        visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
        can_manage_producers=True,
        can_manage_orders=True,
        can_manage_cprs=True,
        can_manage_contracts=True,
        can_receive_grains=True,
        active=True,
    )
    MembershipRole.objects.create(
        membership=membership,
        role=MembershipRole.Role.ADMINISTRATOR,
        active=True,
        granted_by=None,
    )
    founder_context = {
        "active": True,
        "user_id": user.pk,
        "workspace_type": company.workspace_type,
        "founder": True,
    }
    record_access_change(
        company_id=company.pk,
        membership=membership,
        actor=user,
        action=AccessChange.Action.MEMBERSHIP_GRANTED,
        new_value=founder_context,
    )
    record_access_change(
        company_id=company.pk,
        membership=membership,
        actor=user,
        action=AccessChange.Action.ROLE_GRANTED,
        new_value={
            "active": True,
            "role": MembershipRole.Role.ADMINISTRATOR,
            "founder": True,
        },
    )
    return membership


def create_personal_workspace(
    *,
    user: AbstractBaseUser,
) -> tuple[Company, CompanyMembership]:
    """Atomically provision (or return idempotently) the user's Personal Account."""

    active_user = _require_active_user(user)

    existing = Company.objects.filter(personal_owner=active_user).first()
    if existing is not None:
        membership = CompanyMembership.objects.filter(
            company=existing,
            user=active_user,
        ).first()
        if membership is None:
            raise ValidationError(
                "Conta pessoal existente sem vínculo válido para o titular."
            )
        return existing, membership

    try:
        with transaction.atomic():
            existing_locked = Company.objects.filter(personal_owner=active_user).first()
            if existing_locked is not None:
                membership = CompanyMembership.objects.get(
                    company=existing_locked,
                    user=active_user,
                )
                return existing_locked, membership

            company = Company(
                workspace_type=Company.WorkspaceType.PERSONAL,
                personal_owner=active_user,
                legal_name=DEFAULT_PERSONAL_WORKSPACE_NAME,
                trade_name="",
                cnpj=None,
                active=True,
            )
            company.full_clean()
            company.save()
            membership = _provision_founder_membership(
                company=company,
                user=active_user,
            )
            return company, membership
    except IntegrityError:
        # Handle concurrent first-request race safely while enforcing single Personal Account.
        existing_company = Company.objects.filter(personal_owner=active_user).first()
        if existing_company is not None:
            existing_membership = CompanyMembership.objects.filter(
                company=existing_company,
                user=active_user,
            ).first()
            if existing_membership is not None:
                return existing_company, existing_membership
        raise


def create_business_workspace(
    *,
    user: AbstractBaseUser,
    legal_name: str,
    trade_name: str = "",
    cnpj: str,
) -> tuple[Company, CompanyMembership]:
    """Atomically create a new Business Account with founder administrator access."""

    active_user = _require_active_user(user)
    clean_legal_name, clean_trade_name, normalized_cnpj = _validate_corporate_identity(
        legal_name=legal_name,
        trade_name=trade_name,
        cnpj=cnpj,
    )

    try:
        with transaction.atomic():
            company = Company(
                workspace_type=Company.WorkspaceType.COMPANY,
                personal_owner=None,
                legal_name=clean_legal_name,
                trade_name=clean_trade_name,
                cnpj=normalized_cnpj,
                active=True,
            )
            company.full_clean()
            company.save()
            membership = _provision_founder_membership(
                company=company,
                user=active_user,
            )
            return company, membership
    except IntegrityError as error:
        raise ValidationError(
            {"cnpj": "Já existe uma empresa cadastrada com este CNPJ."}
        ) from error


def migrate_to_business_workspace(
    *,
    membership: CompanyMembership,
    legal_name: str,
    trade_name: str = "",
    cnpj: str,
    actor: AbstractBaseUser | None = None,
) -> Company:
    """Promote an active Personal Account to a Business Account atomically.

    All existing producers, farms, plots, orders, CPRs, and contracts stay
    attached to the same ``Company`` primary key while unlocking corporate team
    invitations and branch/warehouse units.
    """

    acting_user = _require_active_user(actor if actor is not None else membership.user)

    with transaction.atomic():
        locked_membership = (
            CompanyMembership.objects.select_for_update()
            .select_related("company", "user")
            .get(pk=membership.pk)
        )
        locked_company = Company.objects.select_for_update().get(
            pk=locked_membership.company_id
        )

        if not locked_membership.active or not has_administrator_role(locked_membership):
            raise PermissionDenied(
                "Apenas um administrador ativo pode migrar para Conta Empresarial."
            )
        if acting_user.pk != locked_membership.user_id:
            raise PermissionDenied(
                "Somente o titular do vínculo pode executar a migração desta conta."
            )
        if not locked_company.active:
            raise PermissionDenied("Não é possível migrar uma conta inativa.")
        if locked_company.workspace_type != Company.WorkspaceType.PERSONAL:
            raise ValidationError(
                "Esta conta já é uma Conta Empresarial."
            )

        clean_legal_name, clean_trade_name, normalized_cnpj = _validate_corporate_identity(
            legal_name=legal_name,
            trade_name=trade_name,
            cnpj=cnpj,
            exclude_company_id=locked_company.pk,
        )

        previous_value = {
            "workspace_type": locked_company.workspace_type,
            "legal_name": locked_company.legal_name,
            "trade_name": locked_company.trade_name,
            "cnpj": locked_company.cnpj,
        }

        locked_company.workspace_type = Company.WorkspaceType.COMPANY
        locked_company.personal_owner = None
        locked_company.legal_name = clean_legal_name
        locked_company.trade_name = clean_trade_name
        locked_company.cnpj = normalized_cnpj

        try:
            locked_company.full_clean()
            locked_company.save()
        except IntegrityError as error:
            raise ValidationError(
                {"cnpj": "Já existe uma empresa cadastrada com este CNPJ."}
            ) from error

        record_access_change(
            company_id=locked_company.pk,
            membership=locked_membership,
            actor=acting_user,
            action=AccessChange.Action.WORKSPACE_MIGRATED,
            previous_value=previous_value,
            new_value={
                "workspace_type": locked_company.workspace_type,
                "legal_name": locked_company.legal_name,
                "trade_name": locked_company.trade_name,
                "cnpj": locked_company.cnpj,
            },
        )
        return locked_company
