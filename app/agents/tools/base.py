"""Shared helpers for thin LangGraph ``@tool`` adapters.

Why this module exists:
    ``@tool`` functions must stay tiny (~5-10 lines) with strict Pydantic input
    validation (``extra="forbid"``) and zero raw ORM queries. Context identity
    is extracted strictly from ``RunnableConfig["configurable"]`` so tenant and
    user IDs never appear in any LLM-exposed tool schema.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, TypeVar

from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, ConfigDict

from agents.exceptions import AgentContextError, AgentError
from agents.runtime.context import ExecutionContext, load_execution_context
from agents.toolkits.base import BaseDomainToolkit

logger = logging.getLogger(__name__)

EXECUTION_CONTEXT_CONFIG_KEY = "execution_context"
USER_ID_CONFIG_KEY = "user_id"
COMPANY_ID_CONFIG_KEY = "company_id"

ToolkitT = TypeVar("ToolkitT", bound=BaseDomainToolkit)


class StrictToolInput(BaseModel):
    """Base Pydantic input schema rejecting unknown/injected tool arguments."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def get_execution_context_from_config(
    config: RunnableConfig | None,
) -> ExecutionContext:
    """Resolve server-injected :class:`ExecutionContext` from ``RunnableConfig``.

    Supports either a pre-validated ``execution_context`` object or integer
    ``user_id`` + ``company_id`` keys (which are loaded fresh from PostgreSQL).
    """

    configurable = (config or {}).get("configurable")
    if not isinstance(configurable, dict):
        raise AgentContextError("Contexto de execução ausente.")

    preloaded = configurable.get(EXECUTION_CONTEXT_CONFIG_KEY)
    if preloaded is not None:
        if not isinstance(preloaded, ExecutionContext):
            raise AgentContextError("Contexto de execução inválido.")
        preloaded.validate_active()
        return preloaded

    user_id = configurable.get(USER_ID_CONFIG_KEY)
    company_id = configurable.get(COMPANY_ID_CONFIG_KEY)
    if (
        isinstance(user_id, bool)
        or isinstance(company_id, bool)
        or not isinstance(user_id, int)
        or not isinstance(company_id, int)
    ):
        raise AgentContextError("Identificadores de contexto ausentes ou inválidos.")

    return load_execution_context(user_id=user_id, company_id=company_id)


def format_tool_error(error: Exception) -> dict[str, Any]:
    """Convert internal exceptions into a safe, predictable tool response envelope."""

    if isinstance(error, AgentError):
        return {
            "ok": False,
            "error_code": error.error_code,
            "error": str(error),
        }

    logger.exception("Unexpected error inside agent tool execution.", exc_info=error)
    return {
        "ok": False,
        "error_code": "internal_error",
        "error": "Não foi possível concluir a consulta no momento.",
    }


def execute_toolkit_action(
    config: RunnableConfig | None,
    toolkit_cls: type[ToolkitT],
    action: Callable[[ToolkitT], Any],
) -> dict[str, Any]:
    """Extract server context, instantiate ``toolkit_cls``, and run ``action`` safely."""

    try:
        ctx = get_execution_context_from_config(config)
        toolkit = toolkit_cls(ctx)
        data = action(toolkit)
        return {"ok": True, "data": data}
    except Exception as error:
        return format_tool_error(error)
