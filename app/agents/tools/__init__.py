"""Thin LangGraph ``@tool`` adapter helpers for ``app/agents/``."""

from agents.tools.base import (
    COMPANY_ID_CONFIG_KEY,
    EXECUTION_CONTEXT_CONFIG_KEY,
    USER_ID_CONFIG_KEY,
    StrictToolInput,
    execute_toolkit_action,
    format_tool_error,
    get_execution_context_from_config,
)

__all__ = [
    "COMPANY_ID_CONFIG_KEY",
    "EXECUTION_CONTEXT_CONFIG_KEY",
    "StrictToolInput",
    "USER_ID_CONFIG_KEY",
    "execute_toolkit_action",
    "format_tool_error",
    "get_execution_context_from_config",
]
