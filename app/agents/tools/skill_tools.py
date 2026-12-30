"""Read-only LangGraph ``@tool`` wrapper for progressive-disclosure skills."""

from __future__ import annotations

from typing import Any

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from agents.skills import get_skill_body
from agents.tools.base import format_tool_error, get_execution_context_from_config
from agents.tools.types import LoadSkillInput


@tool(args_schema=LoadSkillInput)
def load_skill(
    config: RunnableConfig,
    skill_name: str,
) -> dict[str, Any]:
    """Load the full Markdown playbook for an allowlisted analysis skill."""

    try:
        get_execution_context_from_config(config)
        skill = get_skill_body(skill_name)
        return {
            "ok": True,
            "data": {
                "name": skill.name,
                "description": skill.description,
                "instructions": skill.body,
            },
        }
    except Exception as error:
        return format_tool_error(error)


SKILL_TOOLS = (load_skill,)
