"""Domain and security exception hierarchy for the ``agents`` application."""

from __future__ import annotations

DEFAULT_NOT_FOUND_MESSAGE = "Registro não encontrado ou indisponível."


class AgentError(Exception):
    """Base exception for safe, structured agent toolkit and runtime errors."""

    error_code = "agent_error"


class AgentContextError(AgentError):
    """Raised when execution context is missing, inactive, or unauthorized."""

    error_code = "context_error"


class AgentPermissionError(AgentError):
    """Raised when a member lacks module, corporate, or ownership permission."""

    error_code = "permission_denied"


class AgentNotFoundError(AgentError):
    """Neutral IDOR-safe error returned when a record is outside the member's scope."""

    error_code = "not_found"

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or DEFAULT_NOT_FOUND_MESSAGE)


class AgentUnsupportedOperationError(NotImplementedError, AgentError):
    """Raised when calling an unimplemented optional operation on a toolkit."""

    error_code = "unsupported_operation"


class AgentValidationError(AgentError):
    """Raised when validated tool input or business constraints are invalid."""

    error_code = "validation_error"
