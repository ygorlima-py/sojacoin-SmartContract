"""Validate team invitations and apply their saved SaaS access grants."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.contrib.auth.password_validation import validate_password
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from accounts.rules.account_access import is_active_account

from ..models import (
    AccessChange,
    Company,
    CompanyInvitation,
    CompanyMembership,
    MembershipRole,
    UnitAccess,
)
from .access_history import record_access_change

User = get_user_model()


@dataclass(frozen=True)
class InvitationAcceptanceResult:
    """Describe the membership created or recovered from one acceptance."""

    membership: CompanyMembership
    account_created: bool


def get_company_invitation(token: str) -> CompanyInvitation | None:
    """Resolve a public token and persist its expiry when its deadline passed.

    Only the SHA-256 digest is queried or stored. The raw token stays in the
    request path and is never copied into the invitation record.
    """

    token_digest = _digest_token(token)
    if not token_digest:
        return None

    with transaction.atomic():
        invitation = (
            CompanyInvitation.objects.select_for_update()
            .select_related("company", "invited_by")
            .prefetch_related("roles", "unit_accesses__unit")
            .filter(token_digest=token_digest)
            .first()
        )
        if (
            invitation is not None
            and invitation.status == CompanyInvitation.Status.PENDING
            and invitation.expires_at <= timezone.now()
        ):
            invitation.status = CompanyInvitation.Status.EXPIRED
            invitation.expired_at = timezone.now()
            invitation.save(update_fields=("status", "expired_at", "updated_at"))

    return invitation


def find_account_by_email(email: str) -> AbstractBaseUser | None:
    """Return one account using the invitation email, if it already exists."""

    return (
        User._default_manager.filter(email__iexact=email.strip())
        .order_by("pk")
        .first()
    )


def accept_company_invitation(
    *,
    token: str,
    user: AbstractBaseUser | None = None,
    account_data: dict[str, Any] | None = None,
) -> InvitationAcceptanceResult:
    """Create an account when needed and atomically accept a company invite.

    Existing accounts must be authenticated by the view and match the invited
    email. New accounts are created from validated form data. All membership,
    role, unit-access and immutable history rows are committed with the
    invitation status so a partial grant cannot be left behind.
    """

    token_digest = _digest_token(token)
    if not token_digest:
        raise ValidationError(_("Este convite não está disponível."))

    result: InvitationAcceptanceResult | None = None
    expired = False

    try:
        with transaction.atomic():
            invitation = (
                CompanyInvitation.objects.select_for_update()
                .select_related("company", "invited_by")
                .prefetch_related("roles", "unit_accesses__unit")
                .filter(token_digest=token_digest)
                .first()
            )
            if invitation is None:
                raise ValidationError(_("Este convite não está disponível."))

            if invitation.status == CompanyInvitation.Status.ACCEPTED:
                accepted_membership = invitation.accepted_membership
                if (
                    user is not None
                    and accepted_membership is not None
                    and accepted_membership.user_id == user.pk
                ):
                    return InvitationAcceptanceResult(
                        membership=accepted_membership,
                        account_created=False,
                    )
                raise ValidationError(_("Este convite já foi utilizado."))

            if invitation.status != CompanyInvitation.Status.PENDING:
                raise ValidationError(_("Este convite não está mais ativo."))

            now = timezone.now()
            if invitation.expires_at <= now:
                invitation.status = CompanyInvitation.Status.EXPIRED
                invitation.expired_at = now
                invitation.save(
                    update_fields=("status", "expired_at", "updated_at")
                )
                expired = True
            else:
                _validate_invitation_authority(invitation)
                user, account_created = _resolve_recipient_account(
                    invitation=invitation,
                    user=user,
                    account_data=account_data,
                )

                if invitation.invited_by_id == user.pk:
                    raise ValidationError(
                        _("A pessoa que enviou o convite não pode aceitá-lo para a própria conta.")
                    )
                if CompanyMembership.objects.filter(
                    company=invitation.company,
                    user=user,
                ).exists():
                    raise ValidationError(
                        _("Esta conta já está vinculada à empresa do convite.")
                    )

                membership = CompanyMembership.objects.create(
                    company=invitation.company,
                    user=user,
                    active=True,
                    visibility_scope=(
                        CompanyMembership.VisibilityScope.ALL_UNITS
                        if invitation.is_admin
                        else invitation.visibility_scope
                    ),
                    can_manage_producers=(
                        True if invitation.is_admin else invitation.can_manage_producers
                    ),
                    can_manage_orders=(
                        True if invitation.is_admin else invitation.can_manage_orders
                    ),
                    can_manage_cprs=(
                        True if invitation.is_admin else invitation.can_manage_cprs
                    ),
                    can_manage_contracts=(
                        True if invitation.is_admin else invitation.can_manage_contracts
                    ),
                    can_receive_grains=(
                        True if invitation.is_admin else invitation.can_receive_grains
                    ),
                )
                record_access_change(
                    company_id=invitation.company_id,
                    membership=membership,
                    actor=invitation.invited_by,
                    action=AccessChange.Action.MEMBERSHIP_GRANTED,
                    new_value={
                        "active": True,
                        "user_id": user.pk,
                        "invitation_id": invitation.pk,
                        "visibility_scope": membership.visibility_scope,
                    },
                )

                _apply_invited_roles(invitation, membership)
                _apply_invited_unit_accesses(invitation, membership)

                invitation.status = CompanyInvitation.Status.ACCEPTED
                invitation.accepted_at = now
                invitation.accepted_membership = membership
                invitation.save(
                    update_fields=(
                        "status",
                        "accepted_at",
                        "accepted_membership",
                        "updated_at",
                    )
                )
                result = InvitationAcceptanceResult(
                    membership=membership,
                    account_created=account_created,
                )
    except IntegrityError as error:
        # Database uniqueness constraints are the final guard against races.
        raise ValidationError(
            _("A conta ou o vínculo mudou durante o aceite. Atualize a página e confira o convite.")
        ) from error

    if expired:
        raise ValidationError(_("Este convite expirou. Peça um novo convite à empresa."))
    if result is None:
        raise ValidationError(_("Não foi possível concluir o aceite do convite."))
    return result


def _digest_token(token: str) -> str:
    """Return the database digest for a bounded, non-empty invitation token."""

    if not isinstance(token, str) or not token or len(token) > 128:
        return ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _validate_invitation_authority(invitation: CompanyInvitation) -> None:
    """Reject stale invitations whose company or granting administrator is inactive."""

    if not invitation.company.active:
        raise ValidationError(_("A empresa deste convite está inativa."))
    if invitation.company.workspace_type == Company.WorkspaceType.PERSONAL:
        raise ValidationError(_("Contas pessoais não permitem convites de equipe."))
    if not is_active_account(invitation.invited_by):
        raise ValidationError(_("Este convite precisa ser renovado por um administrador."))
    if not MembershipRole.objects.filter(
        membership__company=invitation.company,
        membership__user=invitation.invited_by,
        membership__active=True,
        role=MembershipRole.Role.ADMINISTRATOR,
        active=True,
    ).exists():
        raise ValidationError(_("Este convite precisa ser renovado por um administrador."))
    if not (
        invitation.roles.exists()
        or invitation.is_admin
        or invitation.unit_accesses.exists()
        or invitation.can_manage_producers
        or invitation.can_manage_orders
        or invitation.can_manage_cprs
        or invitation.can_manage_contracts
        or invitation.can_receive_grains
        or invitation.visibility_scope == CompanyMembership.VisibilityScope.ALL_UNITS
    ):
        raise ValidationError(_("O convite não contém permissões para conceder."))


def _resolve_recipient_account(
    *,
    invitation: CompanyInvitation,
    user: AbstractBaseUser | None,
    account_data: dict[str, Any] | None,
) -> tuple[AbstractBaseUser, bool]:
    """Use the authenticated matching account or create its first account."""

    if user is not None:
        account_email = (getattr(user, "email", "") or "").strip().casefold()
        if account_email != invitation.email.casefold():
            raise ValidationError(
                _("Entre com a conta que usa o e-mail informado no convite.")
            )
        if not is_active_account(user):
            raise ValidationError(_("Esta conta está inativa."))
        return user, False

    if account_data is None:
        raise ValidationError(_("Informe os dados da nova conta."))
    if User._default_manager.filter(email__iexact=invitation.email).exists():
        raise ValidationError(
            _("Este e-mail já tem uma conta. Entre nela para aceitar o convite.")
        )

    username = str(account_data.get("username", "")).strip()
    password = str(account_data.get("password", ""))
    if not username or not password:
        raise ValidationError(_("Informe nome de usuário e senha."))
    if User._default_manager.filter(username__iexact=username).exists():
        raise ValidationError(_("Este nome de usuário já está em uso."))

    user = User(username=username, email=invitation.email)
    validate_password(password, user=user)
    user = User._default_manager.create_user(
        username=username,
        email=invitation.email,
        password=password,
    )

    profile = user.profile
    profile.full_name = str(account_data.get("full_name", "")).strip()
    profile.phone = str(account_data.get("phone", "")).strip()
    if not profile.full_name:
        raise ValidationError({"full_name": _("Informe seu nome completo.")})
    profile.save(update_fields=("full_name", "phone", "updated_at"))
    return user, True


def _apply_invited_roles(
    invitation: CompanyInvitation,
    membership: CompanyMembership,
) -> None:
    """Create the role grants stored by the administrator with audit rows."""

    for invitation_role in invitation.roles.all():
        role = MembershipRole.objects.create(
            membership=membership,
            role=invitation_role.role,
            active=True,
            granted_by=invitation.invited_by,
        )
        record_access_change(
            company_id=invitation.company_id,
            membership=membership,
            actor=invitation.invited_by,
            action=AccessChange.Action.ROLE_GRANTED,
            new_value={"active": True, "role": role.role, "invitation_id": invitation.pk},
        )


def _apply_invited_unit_accesses(
    invitation: CompanyInvitation,
    membership: CompanyMembership,
) -> None:
    """Create the unit grants saved on the invitation and record their origin."""

    for invited_access in invitation.unit_accesses.select_related("unit"):
        if not invited_access.unit.active:
            raise ValidationError(
                _("Uma unidade do convite foi desativada. Peça ao administrador para enviar outro convite.")
            )

        values = {
            "can_view": bool(getattr(invited_access, "can_view", True)),
            "can_receive": bool(
                invited_access.can_receive
                or (invitation.can_receive_grains and invited_access.unit.is_warehouse)
            ),
            "can_issue": invited_access.can_issue,
            "can_audit": invited_access.can_audit,
            "can_authorize_withdrawal": invited_access.can_authorize_withdrawal,
            "can_complete_withdrawal": invited_access.can_complete_withdrawal,
            "active": True,
        }
        access = UnitAccess.objects.create(
            membership=membership,
            unit=invited_access.unit,
            **values,
        )
        record_access_change(
            company_id=invitation.company_id,
            membership=membership,
            actor=invitation.invited_by,
            action=AccessChange.Action.UNIT_ACCESS_UPDATED,
            unit=invited_access.unit,
            new_value={**values, "invitation_id": invitation.pk},
        )
