"""Fresh PostgreSQL execution context for multi-tenant AI agent runs.

Every agent tool invocation resolves its tenant, active workspace, membership,
and permissions strictly from PostgreSQL—never from arguments supplied by the
LLM or cached permission flags inside checkpoints.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AbstractBaseUser
from django.db.models import Prefetch

from accounts.rules.account_access import is_active_account
from agents.conf import AgentRuntimeConfig, get_agent_runtime_config
from agents.exceptions import AgentContextError
from companies.models import Company, CompanyMembership, MembershipRole
from companies.rules.permissions import effective_visibility_scope, is_company_admin
from companies.services.ownership import can_manage_company_ownership

UserModel = get_user_model()


@dataclass(frozen=True, slots=True)
class ExecutionContext:
    """Validated server-side execution context for a single tenant and member."""

    user: AbstractBaseUser
    company: Company
    membership: CompanyMembership
    runtime_config: AgentRuntimeConfig = field(default_factory=get_agent_runtime_config)

    def __post_init__(self) -> None:
        self.validate_active()

    def validate_active(self) -> None:
        """Enforce the three-gate entry check on every context use.

        Why:
            Even if a context object was constructed before an offboarding or
            deactivation change in PostgreSQL, re-verifying user/profile,
            company, and membership flags prevents stale privilege carry-over.
        """

        if not is_active_account(self.user):
            raise AgentContextError("Sua conta de usuário está inativa ou indisponível.")
        if not self.membership.active or self.membership.user_id != self.user.pk:
            raise AgentContextError("Acesso à empresa indisponível ou vínculo inativo.")
        if not self.company.active or self.membership.company_id != self.company.pk:
            raise AgentContextError("A empresa selecionada está inativa ou indisponível.")

    @property
    def user_id(self) -> int:
        return int(self.user.pk)

    @property
    def company_id(self) -> int:
        return int(self.company.pk)

    @property
    def membership_id(self) -> int:
        return int(self.membership.pk)

    @property
    def is_personal_workspace(self) -> bool:
        return self.company.workspace_type == Company.WorkspaceType.PERSONAL

    @property
    def is_business_workspace(self) -> bool:
        return self.company.workspace_type == Company.WorkspaceType.COMPANY

    @property
    def visibility_scope(self) -> str:
        return effective_visibility_scope(self.membership)

    @property
    def is_admin(self) -> bool:
        return is_company_admin(self.membership)

    @property
    def can_manage_ownership(self) -> bool:
        return can_manage_company_ownership(self.company, self.membership)

    def reload(self) -> ExecutionContext:
        """Reload fresh user, company, and membership state from PostgreSQL."""

        return load_execution_context(
            user_id=self.user_id,
            company_id=self.company_id,
        )


def load_execution_context(
    *,
    user_id: int,
    company_id: int,
) -> ExecutionContext:
    """Load and validate an :class:`ExecutionContext` fresh from PostgreSQL.

    Enforces the three-gate entry check:
    1. User and user profile are active (``is_active_account``).
    2. ``CompanyMembership`` exists and is ``active=True`` for ``company_id``.
    3. Target ``Company`` is ``active=True``.
    """

    if isinstance(user_id, bool) or isinstance(company_id, bool):
        raise AgentContextError("Contexto de execução inválido.")

    user = (
        UserModel.objects.select_related("profile")
        .filter(pk=user_id)
        .first()
    )
    if user is None or not is_active_account(user):
        raise AgentContextError("Sua conta de usuário está inativa ou indisponível.")

    active_roles_prefetch = Prefetch(
        "roles",
        queryset=MembershipRole.objects.filter(active=True),
    )
    membership = (
        CompanyMembership.objects.select_related("company", "user", "user__profile")
        .prefetch_related(active_roles_prefetch)
        .filter(
            user_id=user.pk,
            company_id=company_id,
            active=True,
        )
        .first()
    )
    if membership is None:
        # Neutral message avoids revealing whether company_id exists for another tenant.
        raise AgentContextError("Acesso à empresa indisponível ou vínculo inativo.")

    if not membership.company.active:
        raise AgentContextError("A empresa selecionada está inativa ou indisponível.")

    return ExecutionContext(
        user=user,
        company=membership.company,
        membership=membership,
        runtime_config=get_agent_runtime_config(),
    )
