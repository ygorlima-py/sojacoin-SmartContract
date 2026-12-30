"""Integration and security tests for ``BaseAgent`` and ``ChatAgent``."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool, tool
from langgraph.errors import GraphRecursionError

from agents.base import AgentSpec, BaseAgent, ToolSpec
from agents.chat import ChatAgent
from agents.exceptions import AgentContextError, AgentValidationError
from agents.runtime.context import load_execution_context
from agents.runtime.llm import is_postgres_configured, open_checkpointer
from agents.tools.read_tools import READ_TOOLS
from agents.tools.skill_tools import SKILL_TOOLS
from agents.tools.write_tools import WRITE_TOOLS
from companies.models import Company, CompanyMembership, MembershipRole
from companies.services.workspaces import create_personal_workspace
from participants.models import Participant

UserModel = get_user_model()


@tool
def _dummy_write_cpr(note: str) -> str:
    """Dummy write tool protected by can_manage_cprs."""
    return f"created:{note}"


@tool
def _dummy_corp_ownership() -> str:
    """Dummy corporate ownership admin tool."""
    return "ownership-ok"


class _PermissionFilteredTestAgent(BaseAgent):
    """Test-only agent mixing read tools and permission-gated tools."""

    spec = AgentSpec(
        key="perm-test",
        name="Permission Test Agent",
        description="Test agent verifying dynamic tool filtering.",
        prompt_filename="chat_agent.md",
        max_steps=8,
    )

    def get_tool_specs(self) -> tuple[ToolSpec, ...]:
        return (
            ToolSpec(tool=READ_TOOLS[0], required_permission=None, is_write_action=False),
            ToolSpec(
                tool=_dummy_write_cpr,
                required_permission="can_manage_cprs",
                is_write_action=True,
            ),
            ToolSpec(
                tool=_dummy_corp_ownership,
                requires_business_workspace=True,
                requires_ownership_admin=True,
            ),
        )


class _ScriptedChatModel(BaseChatModel):
    """Deterministic scripted chat model recording tool bindings and messages."""

    scripted_responses: list[AIMessage]
    bound_tool_names: list[str] = []
    seen_messages: list[list[AnyMessage]] = []
    call_index: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted-chat"

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Any | BaseTool],
        *,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> _ScriptedChatModel:
        self.bound_tool_names = [
            getattr(item, "name", str(item)) for item in tools
        ]
        return self

    def _generate(
        self,
        messages: list[AnyMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.seen_messages.append(list(messages))
        idx = min(self.call_index, len(self.scripted_responses) - 1)
        self.call_index += 1
        return ChatResult(
            generations=[ChatGeneration(message=self.scripted_responses[idx])]
        )


class BaseAndChatAgentTests(TestCase):
    """Verify dynamic tool resolution, prompts, LangGraph execution, and security."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.admin_user = UserModel.objects.create_user(
            username="agent_admin",
            password="strong-password-123",
        )
        cls.readonly_user = UserModel.objects.create_user(
            username="agent_readonly",
            password="strong-password-123",
        )
        cls.personal_user = UserModel.objects.create_user(
            username="agent_personal",
            password="strong-password-123",
        )

        cls.business_company = Company.objects.create(
            legal_name="Agro Business LTDA",
            cnpj="11222333000181",
            workspace_type=Company.WorkspaceType.COMPANY,
            active=True,
        )
        cls.personal_company, cls.personal_membership = create_personal_workspace(
            user=cls.personal_user
        )

        cls.admin_membership = CompanyMembership.objects.create(
            company=cls.business_company,
            user=cls.admin_user,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )
        MembershipRole.objects.create(
            membership=cls.admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            active=True,
        )

        cls.readonly_membership = CompanyMembership.objects.create(
            company=cls.business_company,
            user=cls.readonly_user,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            active=True,
            can_manage_cprs=False,
        )

        cls.producer = Participant.objects.create(
            company=cls.business_company,
            person_type=Participant.PersonType.INDIVIDUAL,
            name="Produtor Cerrado Sul",
            document="52998224725",
            state_uf="MT",
            created_by=cls.admin_user,
            responsible_user=cls.readonly_user,
            active=True,
        )

    def test_chat_agent_exposes_all_read_tools_and_builds_safe_prompt(self) -> None:
        agent = ChatAgent()
        specs = agent.get_tool_specs()
        self.assertEqual(len(specs), len(READ_TOOLS) + len(WRITE_TOOLS) + len(SKILL_TOOLS))
        self.assertEqual(
            sum(1 for spec in specs if not spec.is_write_action),
            len(READ_TOOLS) + len(SKILL_TOOLS),
        )
        self.assertEqual(sum(1 for spec in specs if spec.is_write_action), len(WRITE_TOOLS))

        ctx = load_execution_context(
            user_id=self.readonly_user.pk,
            company_id=self.business_company.pk,
        )
        tools = agent.resolve_tools(ctx)
        self.assertEqual(len(tools), len(READ_TOOLS) + len(SKILL_TOOLS))

        prompt = agent.build_system_prompt(
            ctx,
            summary="Usuário analisou produtor Cerrado Sul.",
            tools=tools,
        )
        self.assertIn("Brazilian Portuguese", prompt)
        self.assertIn("Conta Empresarial", prompt)
        self.assertIn("<conversation_summary>", prompt)
        self.assertNotIn("strong-password-123", prompt)
        self.assertNotIn(self.readonly_user.username, prompt)
        self.assertNotIn(self.business_company.legal_name, prompt)
        self.assertNotIn(self.business_company.cnpj, prompt)
        session_section = prompt.split("## Session Context")[1].split("<conversation_summary>")[0]
        self.assertNotIn("user_id", session_section)
        self.assertNotIn("company_id", session_section)
        self.assertNotIn("membership_id", session_section)
        self.assertNotIn("unit_id", session_section)
        self.assertNotIn(f": {self.readonly_user.pk}\n", session_section)
        self.assertNotIn(f": {self.business_company.pk}\n", session_section)
        self.assertNotIn("Produtor Cerrado Sul", prompt.split("<conversation_summary>")[0])
        self.assertIn("AI Copilot", prompt)
        self.assertNotIn("SojaCoin IA", prompt)
        self.assertNotIn("ERP", prompt)
        self.assertIn("Somente leitura", session_section)

        # Admin member receives all 26 tools and sees only backed write capabilities.
        admin_ctx = load_execution_context(
            user_id=self.admin_user.pk,
            company_id=self.business_company.pk,
        )
        admin_tools = agent.resolve_tools(admin_ctx)
        self.assertEqual(
            len(admin_tools),
            len(READ_TOOLS) + len(WRITE_TOOLS) + len(SKILL_TOOLS),
        )
        admin_prompt = agent.build_system_prompt(admin_ctx, tools=admin_tools)
        admin_session = admin_prompt.split("## Session Context")[1]
        self.assertIn("Cadastrar e editar produtores", admin_session)
        self.assertIn("Fazer pedidos", admin_session)
        self.assertIn("Fazer CPR", admin_session)
        self.assertIn("Fazer contratos com trading", admin_session)
        self.assertNotIn("Receber grãos no armazém", admin_session)

    def test_resolve_tools_filters_by_membership_permissions_and_workspace(self) -> None:
        agent = _PermissionFilteredTestAgent()

        admin_ctx = load_execution_context(
            user_id=self.admin_user.pk,
            company_id=self.business_company.pk,
        )
        readonly_ctx = load_execution_context(
            user_id=self.readonly_user.pk,
            company_id=self.business_company.pk,
        )
        personal_ctx = load_execution_context(
            user_id=self.personal_user.pk,
            company_id=self.personal_company.pk,
        )

        self.assertEqual(
            [t.name for t in agent.resolve_tools(admin_ctx)],
            ["get_dashboard_summary", "_dummy_write_cpr", "_dummy_corp_ownership"],
        )
        self.assertEqual(
            [t.name for t in agent.resolve_tools(readonly_ctx)],
            ["get_dashboard_summary"],
        )
        self.assertEqual(
            [t.name for t in agent.resolve_tools(personal_ctx)],
            ["get_dashboard_summary", "_dummy_write_cpr"],
        )
        self.assertEqual(
            [t.name for t in agent.resolve_tools(admin_ctx, include_write_tools=False)],
            ["get_dashboard_summary", "_dummy_corp_ownership"],
        )

        # Granting can_manage_cprs dynamically reveals the write tool on reload.
        self.readonly_membership.can_manage_cprs = True
        self.readonly_membership.save(update_fields=["can_manage_cprs"])
        try:
            reloaded_ctx = readonly_ctx.reload()
            self.assertEqual(
                [t.name for t in agent.resolve_tools(reloaded_ctx)],
                ["get_dashboard_summary", "_dummy_write_cpr"],
            )
        finally:
            self.readonly_membership.can_manage_cprs = False
            self.readonly_membership.save(update_fields=["can_manage_cprs"])

    def test_chat_agent_stream_executes_real_read_tools_and_recovers_from_tool_errors(self) -> None:
        agent = ChatAgent()
        ctx = load_execution_context(
            user_id=self.readonly_user.pk,
            company_id=self.business_company.pk,
        )

        # Turn 1: bad extra argument -> ToolNode returns error cleanly.
        # Turn 2: corrected argument -> real ProducerToolkit runs via READ_TOOLS.
        # Turn 3: assistant delivers final answer.
        scripted_model = _ScriptedChatModel(
            scripted_responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "list_producers",
                            "args": {"unexpected_param": True},
                            "id": "call_bad",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "list_producers",
                            "args": {"search": "Cerrado Sul", "limit": 5},
                            "id": "call_good",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(content="Encontrei o produtor Cerrado Sul na sua carteira."),
            ]
        )

        events: list[dict[str, Any]] = []
        with open_checkpointer(backend="memory") as checkpointer:
            result = agent.stream(
                ctx,
                thread_id=f"chat-{uuid.uuid4().hex}",
                payload="Busque o produtor Cerrado Sul",
                emitter=events.append,
                checkpointer=checkpointer,
                model=scripted_model,
            )

        self.assertEqual(result["content"], "Encontrei o produtor Cerrado Sul na sua carteira.")
        self.assertEqual(
            len(scripted_model.bound_tool_names),
            len(READ_TOOLS) + len(SKILL_TOOLS),
        )
        self.assertIsInstance(scripted_model.seen_messages[0][0], SystemMessage)

        event_types = [ev["type"] for ev in events]
        self.assertEqual(
            event_types,
            ["status", "tool_start", "tool_end", "tool_start", "tool_end", "token", "done"],
        )

        # Confirm ToolNode passed both the validation error and the real DB result back.
        final_messages = result["messages"]
        tool_messages = [m for m in final_messages if isinstance(m, ToolMessage)]
        self.assertEqual(len(tool_messages), 2)
        self.assertIn("error", str(tool_messages[0].content).lower())
        self.assertIn("Produtor Cerrado Sul", str(tool_messages[1].content))

    def test_chat_agent_rejects_empty_payload(self) -> None:
        agent = ChatAgent()
        ctx = load_execution_context(
            user_id=self.readonly_user.pk,
            company_id=self.business_company.pk,
        )
        with self.assertRaises(AgentValidationError):
            agent.invoke(ctx, "t-empty", "   ", model=_ScriptedChatModel(scripted_responses=[]))

    def test_recursion_limit_enforces_max_steps(self) -> None:
        class _LowCapAgent(ChatAgent):
            spec = AgentSpec(
                key="chat-low-cap",
                name="Low Cap ChatAgent",
                description="Test max steps cap.",
                prompt_filename="chat_agent.md",
                max_steps=4,
            )

        agent = _LowCapAgent()
        ctx = load_execution_context(
            user_id=self.readonly_user.pk,
            company_id=self.business_company.pk,
        )
        looping_model = _ScriptedChatModel(
            scripted_responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "get_dashboard_summary",
                            "args": {},
                            "id": f"loop_{i}",
                            "type": "tool_call",
                        }
                    ],
                )
                for i in range(10)
            ]
        )

        with open_checkpointer(backend="memory") as checkpointer:
            with self.assertRaises(GraphRecursionError):
                agent.invoke(
                    ctx,
                    thread_id=f"loop-{uuid.uuid4().hex}",
                    payload="Gere o resumo",
                    checkpointer=checkpointer,
                    model=looping_model,
                )

    def test_postgres_checkpoint_roundtrip_reloads_permissions_fresh_per_turn(self) -> None:
        if not is_postgres_configured():
            self.skipTest("PostgreSQL is not configured in this test environment.")

        agent = ChatAgent()
        thread_id = f"pg-agent-{uuid.uuid4().hex}"
        ctx = load_execution_context(
            user_id=self.readonly_user.pk,
            company_id=self.business_company.pk,
        )

        with open_checkpointer(backend="postgres", setup=True) as checkpointer:
            try:
                turn1 = agent.invoke(
                    ctx,
                    thread_id=thread_id,
                    payload="Olá",
                    checkpointer=checkpointer,
                    model=_ScriptedChatModel(
                        scripted_responses=[AIMessage(content="Olá! Como posso ajudar?")]
                    ),
                )
                self.assertEqual(turn1["content"], "Olá! Como posso ajudar?")

                # Revoke membership in PostgreSQL between turns; checkpoint must NOT keep access alive.
                self.readonly_membership.active = False
                self.readonly_membership.save(update_fields=["active"])

                with self.assertRaises(AgentContextError):
                    agent.invoke(
                        ctx,
                        thread_id=thread_id,
                        payload="Consulte meus contratos",
                        checkpointer=checkpointer,
                        model=_ScriptedChatModel(
                            scripted_responses=[AIMessage(content="Não deveria executar.")]
                        ),
                        reload_context=True,
                    )
            finally:
                self.readonly_membership.active = True
                self.readonly_membership.save(update_fields=["active"])
                checkpointer.delete_thread(thread_id)

    @override_settings(
        AGENTS_SUMMARY_TRIGGER_TOKENS=260,
        AGENTS_SUMMARY_TARGET_TOKENS=150,
    )
    def test_compaction_router_skips_under_threshold_and_triggers_after_tool_return(self) -> None:
        agent = ChatAgent()
        ctx = load_execution_context(
            user_id=self.readonly_user.pk,
            company_id=self.business_company.pk,
        )
        thread_id = f"router-compact-{uuid.uuid4().hex}"

        summary_model = _ScriptedChatModel(
            scripted_responses=[
                AIMessage(content="Histórico anterior resumido com segurança.")
            ]
        )

        with open_checkpointer(backend="memory") as checkpointer:
            # Turn 1 (~180 tokens): stays below trigger (260), so summarize node is skipped.
            turn1_events: list[dict[str, Any]] = []
            turn1 = agent.stream(
                ctx,
                thread_id=thread_id,
                payload="X" * 600,
                emitter=turn1_events.append,
                checkpointer=checkpointer,
                model=_ScriptedChatModel(
                    scripted_responses=[AIMessage(content="OK inicial.")]
                ),
                summary_model=summary_model,
            )
            self.assertEqual(turn1["summary"], "")
            self.assertEqual(summary_model.call_index, 0)
            self.assertNotIn(
                ("status", "compacted"),
                [(e.get("type"), e.get("stage")) for e in turn1_events],
            )

            # Turn 2 starts below 260 tokens, but list_producers ToolMessage pushes it over 260,
            # triggering tools -> should_compact -> summarize -> model!
            turn2_events: list[dict[str, Any]] = []
            turn2_model = _ScriptedChatModel(
                scripted_responses=[
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "list_producers",
                                "args": {"search": "Cerrado Sul", "limit": 5},
                                "id": "call_compact_after_tool",
                                "type": "tool_call",
                            }
                        ],
                    ),
                    AIMessage(content="Resumo final pós-compactação."),
                ]
            )
            turn2 = agent.stream(
                ctx,
                thread_id=thread_id,
                payload="Liste produtores",
                emitter=turn2_events.append,
                checkpointer=checkpointer,
                model=turn2_model,
                summary_model=summary_model,
            )

            self.assertEqual(turn2["content"], "Resumo final pós-compactação.")
            self.assertEqual(turn2["summary"], "Histórico anterior resumido com segurança.")
            self.assertEqual(summary_model.call_index, 1)
            self.assertIn(
                ("status", "compacted"),
                [(e.get("type"), e.get("stage")) for e in turn2_events],
            )
            # Final model call received the newly compacted <conversation_summary> plus the intact ToolMessage.
            last_system = turn2_model.seen_messages[-1][0]
            self.assertIsInstance(last_system, SystemMessage)
            self.assertIn("<conversation_summary>", str(last_system.content))
            self.assertIn("Histórico anterior resumido com segurança.", str(last_system.content))
            self.assertTrue(
                any(
                    isinstance(m, ToolMessage) and "Produtor Cerrado Sul" in str(m.content)
                    for m in turn2["messages"]
                )
            )
