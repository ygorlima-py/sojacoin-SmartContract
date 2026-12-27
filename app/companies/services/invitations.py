"""Create team invitations and capture initial company-unit permissions."""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Collection, Mapping
from datetime import timedelta
from typing import Any

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from ..models import (
    Company,
    CompanyInvitation,
    CompanyInvitationRole,
    CompanyInvitationUnitAccess,
    CompanyMembership,
    MembershipRole,
    Unit,
)
from .invitation_email import send_company_invitation_email

INVITATION_VALIDITY = timedelta(days=7)

_PERMISSION_FIELDS = (
    "can_receive",
    "can_issue",
    "can_audit",
    "can_authorize_withdrawal",
    "can_complete_withdrawal",
)
_PERMISSION_LABELS = {
    "can_receive": _("Registrar recebimentos"),
    "can_issue": _("Criar lotes de emissão"),
    "can_audit": _("Registrar auditorias"),
    "can_authorize_withdrawal": _("Autorizar retiradas"),
    "can_complete_withdrawal": _("Concluir retiradas"),
}
_PERMISSION_ROLES = {
    "can_receive": MembershipRole.Role.RECEIVING,
    "can_issue": MembershipRole.Role.ISSUANCE,
    "can_audit": MembershipRole.Role.AUDITOR,
    "can_authorize_withdrawal": MembershipRole.Role.WITHDRAWAL_AUTHORIZER,
    "can_complete_withdrawal": MembershipRole.Role.WITHDRAWAL_COMPLETER,
}
_COMPANY_WIDE_ROLES = {
    MembershipRole.Role.ADMINISTRATOR,
    MembershipRole.Role.REGISTRATION,
}


def create_and_send_company_invitation(
    *,
    company: Company,
    email: str,
    actor: AbstractBaseUser,
    site_base_url: str,
    company_roles: Collection[str] = (),
    unit_permissions: Mapping[int, Mapping[str, bool]] | None = None,
    visibility_scope: str | None = None,
    is_admin: bool | None = None,
    unit_ids: Collection[int] = (),
    module_permissions: Mapping[str, bool] | None = None,
) -> CompanyInvitation:
    """Persist and email one invitation without creating an account or membership."""

    normalized_email = email.strip().casefold()
    inviter_email = (getattr(actor, "email", "") or "").strip().casefold()
    if not company.active:
        raise ValidationError(_("Não é possível convidar pessoas para uma empresa inativa."))

    if not normalized_email:
        raise ValidationError(_("Informe o e-mail de quem será convidado."))

    if inviter_email and normalized_email == inviter_email:
        raise ValidationError(_("Você não pode convidar o próprio e-mail."))

    if CompanyMembership.objects.filter(
        company=company,
        user__email__iexact=normalized_email,
    ).exists():
        raise ValidationError(
            _("Este e-mail já pertence a uma pessoa vinculada a esta empresa.")
        )

    unit_permissions = unit_permissions or {}
    module_permissions = dict(module_permissions or {})
    selected_company_roles = set(company_roles)
    if selected_company_roles - _COMPANY_WIDE_ROLES:
        raise ValidationError(_("Uma função geral selecionada não é válida."))

    permission_keys = set(unit_permissions)
    allowed_permissions = set(_PERMISSION_FIELDS)
    if any(set(values) - allowed_permissions for values in unit_permissions.values()):
        raise ValidationError(_("O convite contém uma permissão de unidade inválida."))

    resolved_is_admin = (
        bool(is_admin)
        if is_admin is not None
        else MembershipRole.Role.ADMINISTRATOR in selected_company_roles
    )
    resolved_scope = visibility_scope
    if resolved_scope is None:
        if resolved_is_admin or MembershipRole.Role.REGISTRATION in selected_company_roles:
            resolved_scope = CompanyMembership.VisibilityScope.ALL_UNITS
        else:
            resolved_scope = CompanyMembership.VisibilityScope.SELECTED_UNITS
    valid_scopes = {c for c, _label in CompanyMembership.VisibilityScope.choices}
    if resolved_scope not in valid_scopes:
        raise ValidationError(_("Opção de visualização inválida."))

    if resolved_is_admin:
        resolved_scope = CompanyMembership.VisibilityScope.ALL_UNITS
        can_manage_producers = True
        can_manage_orders = True
        can_manage_cprs = True
        can_manage_contracts = True
        can_receive_grains = True
    else:
        reg_legacy = MembershipRole.Role.REGISTRATION in selected_company_roles
        rec_legacy = any(
            vals.get("can_receive", False) for vals in unit_permissions.values()
        )
        can_manage_producers = bool(
            module_permissions.get("can_manage_producers", reg_legacy)
        )
        can_manage_orders = bool(
            module_permissions.get("can_manage_orders", reg_legacy)
        )
        can_manage_cprs = bool(module_permissions.get("can_manage_cprs", reg_legacy))
        can_manage_contracts = bool(
            module_permissions.get("can_manage_contracts", reg_legacy)
        )
        can_receive_grains = bool(
            module_permissions.get("can_receive_grains", rec_legacy)
        )

    requested_unit_ids = set(permission_keys) | {int(uid) for uid in unit_ids}
    if resolved_scope == CompanyMembership.VisibilityScope.ALL_UNITS or resolved_is_admin:
        if permission_keys:
            active_units = {
                unit.pk: unit
                for unit in Unit.objects.filter(
                    company=company, active=True, pk__in=permission_keys
                )
            }
            if permission_keys != set(active_units):
                raise ValidationError(
                    _("Uma das unidades selecionadas não pertence à empresa ativa.")
                )
        else:
            active_units = {}
        assigned_unit_ids: set[int] = set()
    else:
        active_units = {
            unit.pk: unit
            for unit in Unit.objects.filter(
                company=company,
                active=True,
                pk__in=requested_unit_ids,
            )
        }
        if requested_unit_ids != set(active_units):
            raise ValidationError(
                _("Uma das unidades selecionadas não pertence à empresa ativa.")
            )
        assigned_unit_ids = requested_unit_ids
        if (
            resolved_scope == CompanyMembership.VisibilityScope.SELECTED_UNITS
            and not assigned_unit_ids
        ):
            raise ValidationError(
                _("Selecione ao menos uma unidade para o membro visualizar.")
            )
        if (
            resolved_scope == CompanyMembership.VisibilityScope.OWN_RECORDS
            and not assigned_unit_ids
            and Unit.objects.filter(company=company, active=True).exists()
        ):
            raise ValidationError(
                _("Selecione em qual unidade essa pessoa trabalha.")
            )

    invitation_roles = set(selected_company_roles)
    if resolved_is_admin:
        invitation_roles.add(MembershipRole.Role.ADMINISTRATOR)
    for submitted_permissions in unit_permissions.values():
        for permission_name, role_name in _PERMISSION_ROLES.items():
            if submitted_permissions.get(permission_name, False):
                invitation_roles.add(role_name)

    has_any_grant = bool(
        invitation_roles
        or resolved_is_admin
        or assigned_unit_ids
        or can_manage_producers
        or can_manage_orders
        or can_manage_cprs
        or can_manage_contracts
        or can_receive_grains
        or resolved_scope == CompanyMembership.VisibilityScope.ALL_UNITS
    )
    if not has_any_grant:
        raise ValidationError(_("Selecione ao menos uma permissão ou unidade para o convite."))

    now = timezone.now()
    try:
        with transaction.atomic():
            # Free the company/email pending slot only after its existing token
            # has expired; unexpired invitations are never silently invalidated.
            CompanyInvitation.objects.filter(
                company=company,
                email__iexact=normalized_email,
                status=CompanyInvitation.Status.PENDING,
                expires_at__lte=now,
            ).update(
                status=CompanyInvitation.Status.EXPIRED,
                expired_at=now,
                updated_at=now,
            )

            if CompanyInvitation.objects.filter(
                company=company,
                email__iexact=normalized_email,
                status=CompanyInvitation.Status.PENDING,
            ).exists():
                raise ValidationError(
                    _("Já existe um convite pendente para este e-mail nesta empresa.")
                )

            raw_token = secrets.token_urlsafe(32)
            token_digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
            invitation = CompanyInvitation.objects.create(
                company=company,
                email=normalized_email,
                invited_by=actor,
                token_digest=token_digest,
                expires_at=now + INVITATION_VALIDITY,
                visibility_scope=resolved_scope,
                is_admin=resolved_is_admin,
                can_manage_producers=can_manage_producers,
                can_manage_orders=can_manage_orders,
                can_manage_cprs=can_manage_cprs,
                can_manage_contracts=can_manage_contracts,
                can_receive_grains=can_receive_grains,
            )

            for role_name in sorted(invitation_roles):
                CompanyInvitationRole.objects.create(
                    invitation=invitation,
                    role=role_name,
                )

            for unit_id in sorted(assigned_unit_ids | set(unit_permissions)):
                submitted_permissions = unit_permissions.get(unit_id, {})
                values = {
                    field_name: bool(submitted_permissions.get(field_name, False))
                    for field_name in _PERMISSION_FIELDS
                }
                if unit_id in assigned_unit_ids and can_receive_grains and active_units[unit_id].is_warehouse:
                    values["can_receive"] = True
                CompanyInvitationUnitAccess.objects.create(
                    invitation=invitation,
                    unit=active_units[unit_id],
                    can_view=True,
                    **values,
                )

            base_url = site_base_url.rstrip("/")
            invitation_url = f"{base_url}{reverse('companies:invitation_accept', kwargs={'token': raw_token})}"
            
            inviter_name = _get_inviter_name(actor)
            access_rows = _get_email_access_rows(invitation)
            sent_count = send_company_invitation_email(
                invitation=invitation,
                invitation_url=invitation_url,
                inviter_name=inviter_name,
                unit_accesses=access_rows,
            )
            
            if sent_count != 1:
                raise ValidationError(
                    _("O backend de e-mail não confirmou a impressão do convite.")
                )

            invitation.email_sent_at = now
            invitation.save(update_fields=("email_sent_at", "updated_at"))
            
    except IntegrityError as error:
        # The partial unique constraint protects simultaneous submissions for
        # the same company and normalized email address.
        raise ValidationError(
            _("Já existe um convite pendente para este e-mail nesta empresa.")
        ) from error

    return invitation


def resend_company_invitation(
    *,
    invitation_id: int,
    company: Company,
    site_base_url: str,
) -> CompanyInvitation:
    """Replace a pending invitation's token and send its new link.

    Keep the original permissions and expiry. The transaction preserves the
    existing token if the configured email backend reports a delivery failure.
    """

    with transaction.atomic():
        invitation = (
            CompanyInvitation.objects.select_for_update()
            .select_related("company", "invited_by")
            .get(pk=invitation_id, company=company)
        )
        now = timezone.now()
        if invitation.status != CompanyInvitation.Status.PENDING or invitation.expires_at <= now:
            raise ValidationError(_("Este convite não está mais pendente ou expirou."))

        raw_token = secrets.token_urlsafe(32)
        invitation.token_digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        invitation.email_sent_at = now
        invitation.save(update_fields=("token_digest", "email_sent_at", "updated_at"))

        invitation_url = (
            f"{site_base_url.rstrip('/')}"
            f"{reverse('companies:invitation_accept', kwargs={'token': raw_token})}"
        )
        sent_count = send_company_invitation_email(
            invitation=invitation,
            invitation_url=invitation_url,
            inviter_name=_get_inviter_name(invitation.invited_by),
            unit_accesses=_get_email_access_rows(invitation),
        )
        if sent_count != 1:
            raise ValidationError(_("Não foi possível reenviar o convite."))

    return invitation


def _get_inviter_name(actor: AbstractBaseUser) -> str:
    """Return the inviter's profile name, falling back to the account name."""

    profile = getattr(actor, "profile", None)
    profile_name = getattr(profile, "full_name", "") if profile is not None else ""
    
    return profile_name or actor.get_username()


def _get_email_access_rows(invitation: CompanyInvitation) -> list[dict[str, Any]]:
    """Build a readable list of initial unit permissions for the test email."""

    access_rows: list[dict[str, Any]] = []
    accesses = invitation.unit_accesses.select_related("unit").order_by("unit__name")
    for access in accesses:
        labels = [
            _PERMISSION_LABELS[field_name]
            for field_name in _PERMISSION_FIELDS
            if getattr(access, field_name)
        ]
        access_rows.append({"unit_name": access.unit.name, "permissions": labels})
        
    return access_rows
