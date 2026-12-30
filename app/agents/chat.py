"""Concrete conversational ChatAgent implementation for SojaCoin."""

from __future__ import annotations

from agents.base import (
    AgentSpec,
    BaseAgent,
    ToolSpec,
    list_read_tool_specs,
    list_skill_tool_specs,
    list_write_tool_specs,
)


class ChatAgent(BaseAgent):
    """Single unified conversational assistant for ERP and geomonitoring queries."""

    spec = AgentSpec(
        key="chat",
        name="Assistente SojaCoin",
        description=(
            "Assistente conversacional para consultas de produtores, contratos de "
            "trading, pedidos de barter, CPRs, dashboard e geomonitoramento."
        ),
        prompt_filename="chat_agent.md",
        temperature=0.2,
        streaming=True,
    )

    def get_tool_specs(self) -> tuple[ToolSpec, ...]:
        """Expose read tools, skill loader tool, and permission-gated HITL write tools."""

        return (
            *list_read_tool_specs(),
            *list_write_tool_specs(),
            *list_skill_tool_specs(),
        )
