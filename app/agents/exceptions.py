"""Domain and security exception hierarchy for the ``agents`` application."""

from __future__ import annotations

import re

DEFAULT_NOT_FOUND_MESSAGE = "Registro não encontrado ou indisponível."
DEFAULT_UNAVAILABLE_MESSAGE = (
    "O AI Copilot está temporariamente indisponível. Tente novamente em alguns instantes."
)

# Prevent internal infrastructure, provider, or env-var names from reaching end users.
_INTERNAL_ERROR_LEAK_RE = re.compile(
    r"(openrouter|api[_ ]?key|chat[_ ]?model|postgressaver|postgresql|postgres|"
    r"psycopg|sqlite|checkpointer|conninfo|celery|redis|langgraph|langchain|"
    r"pydantic|traceback|database|fila de ia|settings\.|deepseek|openai|anthropic|"
    r"deepinfra|alibaba|inference-net|wafer|relace|fireworks|together|siliconflow|"
    r"reka|exception|environ|sk-or-)",
    re.IGNORECASE,
)


def sanitize_user_error_message(
    raw_message: str | None,
    *,
    default: str = DEFAULT_UNAVAILABLE_MESSAGE,
) -> str:
    """Return a clean user-facing error message with zero internal provider leaks."""

    text = str(raw_message or "").strip()
    if not text:
        return default
    if _INTERNAL_ERROR_LEAK_RE.search(text):
        return default
    return text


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


class AgentConcurrencyError(AgentError):
    """Raised when per-thread or per-user active run concurrency caps are reached."""

    error_code = "concurrency_limit"

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "concurrency_limit",
    ) -> None:
        self.error_code = error_code
        super().__init__(message)


class AgentCancelledError(AgentError):
    """Raised when an active agent execution is cooperatively cancelled."""

    error_code = "cancelled"


class AgentQueueError(AgentError):
    """Raised when dispatching or tracking an asynchronous agent job fails."""

    error_code = "queue_error"


class AgentUpstreamStreamError(AgentError):
    """Raised when an upstream LLM stream terminates with an error payload."""

    error_code = "service_unavailable"

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or DEFAULT_UNAVAILABLE_MESSAGE)
