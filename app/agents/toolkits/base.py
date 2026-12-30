"""Permissive base contract and multi-tenant security guardrails for toolkits."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, NoReturn

from django.core.exceptions import ValidationError
from django.db.models import QuerySet

from agents.exceptions import (
    AgentNotFoundError,
    AgentPermissionError,
    AgentUnsupportedOperationError,
    AgentValidationError,
)
from agents.runtime.context import ExecutionContext
from companies.rules.permissions import (
    has_module_permission,
    visible_participants_for_membership,
    visible_queryset_for_membership,
)


class BaseDomainToolkit:
    """Permissive concrete base class for domain category toolkits.

    Why permissive (no ``@abstractmethod``):
        Each business domain exposes only the operations that fit its data
        (for example, dashboard exposes ``summary`` while producers expose
        ``list`` and ``get``). Subclasses inherit uniform scoping, permission,
        and pagination protections without writing dummy stubs for unused verbs.
    """

    def __init__(self, ctx: ExecutionContext) -> None:
        if not isinstance(ctx, ExecutionContext):
            raise TypeError("BaseDomainToolkit requires a validated ExecutionContext.")
        ctx.validate_active()
        self.ctx = ctx

    def _unsupported(self, operation: str) -> NoReturn:
        raise AgentUnsupportedOperationError(
            f"Operação '{operation}' não é suportada por {self.__class__.__name__}."
        )

    # Standardized optional operations (subclasses override only what they support).

    def list(self, **kwargs: Any) -> dict[str, Any]:
        """List visible records inside the caller's workspace scope."""

        self._unsupported("list")

    def get(self, **kwargs: Any) -> dict[str, Any]:
        """Fetch a single visible record inside the caller's workspace scope."""

        self._unsupported("get")

    def summary(self, **kwargs: Any) -> dict[str, Any]:
        """Return aggregated metrics inside the caller's workspace scope."""

        self._unsupported("summary")

    def create(self, **kwargs: Any) -> dict[str, Any]:
        """Create a domain record when explicitly implemented and authorized."""

        self._unsupported("create")

    def update(self, **kwargs: Any) -> dict[str, Any]:
        """Update a domain record when explicitly implemented and authorized."""

        self._unsupported("update")

    def cancel(self, **kwargs: Any) -> dict[str, Any]:
        """Cancel a domain record when explicitly implemented and authorized."""

        self._unsupported("cancel")

    # Shared security, multi-tenant scoping, and pagination helpers.

    def scoped_queryset(
        self,
        queryset: QuerySet,
        *,
        company_field: str = "company_id",
        unit_field: str = "unit_id",
        owner_field: str = "responsible_user_id",
    ) -> QuerySet:
        """Restrict a queryset to the active company and member visibility scope.

        Delegates visibility filtering (``ALL_UNITS``, ``SELECTED_UNITS``,
        ``OWN_RECORDS`` using ``responsible_user_id``) to
        ``companies.rules.permissions.visible_queryset_for_membership``.
        """

        self.ctx.validate_active()
        company_scoped = queryset.filter(**{company_field: self.ctx.company_id})
        return visible_queryset_for_membership(
            company_scoped,
            self.ctx.membership,
            unit_field=unit_field,
            owner_field=owner_field,
        )

    def scoped_participants(
        self,
        queryset: QuerySet | None = None,
    ) -> QuerySet:
        """Restrict participants to the active company and member visibility scope."""

        self.ctx.validate_active()
        scoped_input = (
            queryset.filter(company_id=self.ctx.company_id)
            if queryset is not None
            else None
        )
        return visible_participants_for_membership(
            self.ctx.membership,
            queryset=scoped_input,
        )

    def require_permission(self, flag_name: str) -> None:
        """Require an active company module permission flag on the membership."""

        self.ctx.validate_active()
        try:
            allowed = has_module_permission(self.ctx.membership, flag_name)
        except ValueError as error:
            raise AgentPermissionError(str(error)) from error
        if not allowed:
            raise AgentPermissionError(
                "Você não tem permissão para realizar esta operação."
            )

    def require_business_workspace(self) -> None:
        """Reject corporate-only capabilities inside a Personal Account."""

        self.ctx.validate_active()
        if self.ctx.is_personal_workspace:
            raise AgentPermissionError(
                "Este recurso está disponível apenas para Contas Empresariais."
            )

    def require_corporate_ownership_admin(self) -> None:
        """Require an active Business Account administrator for team/portfolio actions."""

        self.require_business_workspace()
        if not self.ctx.can_manage_ownership:
            raise AgentPermissionError(
                "Apenas administradores ativos da empresa podem consultar ou transferir carteiras."
            )

    def clamp_limit(self, limit: int | None = None) -> int:
        """Bound list query limits using ``AGENTS_TOOL_DEFAULT_LIMIT`` / ``MAX_LIMIT``."""

        cfg = self.ctx.runtime_config
        if limit is None:
            return cfg.tool_default_limit
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise AgentValidationError("O limite de resultados deve ser um número inteiro.")
        if limit < 1:
            return 1
        return min(limit, cfg.tool_max_limit)

    def not_found(self, message: str | None = None) -> NoReturn:
        """Raise a neutral IDOR-safe error without confirming out-of-scope records."""

        raise AgentNotFoundError(message)

    def get_object_or_not_found(self, queryset: QuerySet, **lookup: Any) -> Any:
        """Fetch one visible object from an already-scoped queryset or fail neutrally."""

        obj = queryset.filter(**lookup).first()
        if obj is None:
            self.not_found()
        return obj

    @staticmethod
    def user_display_name(user: Any) -> str:
        """Return a readable user label without exposing internal credentials."""

        if user is None:
            return ""
        profile = getattr(user, "profile", None)
        full_name = (getattr(profile, "full_name", "") or "").strip() if profile else ""
        if full_name:
            return f"{full_name} (@{user.username})"
        return f"@{user.username}"

    @staticmethod
    def iso_date(value: date | datetime | None) -> str | None:
        """Format a date or datetime consistently as ISO ``YYYY-MM-DD``."""

        if value is None:
            return None
        if isinstance(value, datetime):
            return value.date().isoformat()
        return value.isoformat()

    @staticmethod
    def validate_choice(
        raw: str | None,
        valid_values: frozenset[str],
        error_message: str,
        *,
        uppercase: bool = False,
    ) -> str | None:
        """Normalize and validate an optional string choice filter."""

        if raw is None or not str(raw).strip():
            return None
        cleaned = str(raw).strip()
        cleaned = cleaned.upper() if uppercase else cleaned.lower()
        if cleaned not in valid_values:
            raise AgentValidationError(error_message)
        return cleaned

    @staticmethod
    def validate_positive_id(value: Any, error_message: str) -> int:
        """Validate a strictly positive integer primary key (rejecting bools)."""

        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise AgentValidationError(error_message)
        return value

    @staticmethod
    def format_validation_error(error: ValidationError) -> str:
        """Flatten a Django ``ValidationError`` into a safe user-facing string."""

        messages = [str(msg).strip() for msg in error.messages if str(msg).strip()]
        return "; ".join(messages) or "Dados inválidos para esta operação."
