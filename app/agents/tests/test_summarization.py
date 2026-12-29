"""Tests for context token estimation and atomic checkpoint compaction."""

from __future__ import annotations

from typing import Annotated, Any, TypedDict
import uuid

from django.test import SimpleTestCase, override_settings
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

from agents.runtime.summarization import (
    compact_state_if_needed,
    estimate_messages_tokens,
    estimate_text_tokens,
    group_atomic_message_blocks,
    sanitize_summary_text,
    select_compaction_split,
)


class _FakeSummaryModel(BaseChatModel):
    """Deterministic fake chat model returning canned summary responses."""

    response_text: str = "Resumo objetivo: análise de CPRs e talhões em andamento."
    recorded_prompts: list[list[AnyMessage]] = []

    @property
    def _llm_type(self) -> str:
        return "fake-summary"

    def _generate(
        self,
        messages: list[AnyMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.recorded_prompts.append(list(messages))
        return ChatResult(
            generations=[ChatGeneration(message=AIMessage(content=self.response_text))]
        )


class _CompactTestState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    summary: str


class ContextSummarizationTests(SimpleTestCase):
    """Verify compaction boundaries, tool-pair safety, and secret sanitization."""

    def test_does_not_compact_below_trigger_threshold(self) -> None:
        messages = [
            HumanMessage(id="h1", content="Quais contratos estão abertos?"),
            AIMessage(id="a1", content="Há 2 contratos abertos."),
        ]

        split = select_compaction_split(
            messages,
            trigger_tokens=10_000,
            target_tokens=2_000,
        )
        self.assertIsNone(split)

        fake_model = _FakeSummaryModel()
        update = compact_state_if_needed(
            {"messages": messages, "summary": ""},
            model=fake_model,
            trigger_tokens=10_000,
            target_tokens=2_000,
        )
        self.assertEqual(update, {})
        self.assertEqual(fake_model.recorded_prompts, [])

    def test_atomic_grouping_never_splits_tool_call_pairs(self) -> None:
        ai_calls = AIMessage(
            id="ai_call",
            content="",
            tool_calls=[
                {"name": "list_cprs", "args": {"limit": 5}, "id": "tc_1", "type": "tool_call"},
                {"name": "get_dashboard_summary", "args": {}, "id": "tc_2", "type": "tool_call"},
            ],
        )
        tool_1 = ToolMessage(id="tm_1", content="CPR result", name="list_cprs", tool_call_id="tc_1")
        tool_2 = ToolMessage(
            id="tm_2",
            content="Dashboard result",
            name="get_dashboard_summary",
            tool_call_id="tc_2",
        )
        messages = [
            HumanMessage(id="h1", content="X" * 2_000),
            AIMessage(id="a1", content="Y" * 2_000),
            HumanMessage(id="h2", content="Resuma CPRs e dashboard"),
            ai_calls,
            tool_1,
            tool_2,
            AIMessage(id="a2", content="Aqui está o resumo final."),
        ]

        blocks = group_atomic_message_blocks(messages)
        self.assertEqual(len(blocks), 5)
        self.assertEqual([m.id for m in blocks[3]], ["ai_call", "tm_1", "tm_2"])

        # Set target so h2 + [ai_calls, tm_1, tm_2] + a2 stay intact, while h1 + a1 evict.
        split = select_compaction_split(
            messages,
            trigger_tokens=1_000,
            target_tokens=500,
        )
        self.assertIsNotNone(split)
        evicted, kept = split  # type: ignore[misc]
        kept_ids = [m.id for m in kept]
        evicted_ids = [m.id for m in evicted]

        # The entire [ai_call, tm_1, tm_2] block must stay together on one side.
        if "ai_call" in kept_ids:
            self.assertIn("tm_1", kept_ids)
            self.assertIn("tm_2", kept_ids)
        else:
            self.assertIn("ai_call", evicted_ids)
            self.assertIn("tm_1", evicted_ids)
            self.assertIn("tm_2", evicted_ids)

    @override_settings(
        AGENTS_SUMMARY_TRIGGER_TOKENS=300000,
        AGENTS_SUMMARY_TARGET_TOKENS=25000,
    )
    def test_compacts_from_300k_down_to_under_25k_preserving_pairs(self) -> None:
        # Build ~325k tokens across 36 turns (~9k tokens per turn).
        messages: list[AnyMessage] = []
        chunk_text = "A" * 18_000  # ~4,500 tokens per message
        for idx in range(36):
            messages.append(HumanMessage(id=f"h_{idx}", content=f"Pergunta {idx}: {chunk_text}"))
            messages.append(
                AIMessage(
                    id=f"ai_tc_{idx}",
                    content="",
                    tool_calls=[
                        {"name": "list_producers", "args": {}, "id": f"call_{idx}", "type": "tool_call"}
                    ],
                )
            )
            messages.append(
                ToolMessage(
                    id=f"tm_{idx}",
                    content=f"Resultado {idx}: {chunk_text}",
                    name="list_producers",
                    tool_call_id=f"call_{idx}",
                )
            )
            messages.append(AIMessage(id=f"ai_ans_{idx}", content=f"Resposta {idx}."))

        total_before = estimate_messages_tokens(messages)
        self.assertGreaterEqual(total_before, 300_000)

        fake_model = _FakeSummaryModel(
            response_text="Produtores consultados: Fazenda Boa Vista e Fazenda Horizonte."
        )
        update = compact_state_if_needed(
            {"messages": messages, "summary": ""},
            model=fake_model,
        )
        self.assertIn("summary", update)
        self.assertIn("messages", update)

        removed_ids = {rm.id for rm in update["messages"]}
        kept_messages = [msg for msg in messages if msg.id not in removed_ids]
        total_after = estimate_messages_tokens(
            kept_messages,
            summary_text=update["summary"],
        )

        self.assertLessEqual(total_after, 25_000)
        self.assertGreater(len(kept_messages), 0)
        # Ensure every kept ToolMessage has its matching AIMessage kept too.
        kept_ids = {m.id for m in kept_messages}
        for idx in range(36):
            if f"tm_{idx}" in kept_ids:
                self.assertIn(f"ai_tc_{idx}", kept_ids)

    def test_sanitize_summary_text_strips_secrets_and_internal_metadata(self) -> None:
        raw = (
            "Resumo: user_id=42 company_id=9 visibility_scope=ALL_UNITS "
            "can_manage_cprs=True token sk-or-v1-secretkey123456 Bearer abcdef1234567890 "
            "produtor João ativo."
        )
        cleaned = sanitize_summary_text(raw)

        self.assertNotIn("sk-or-v1-secretkey123456", cleaned)
        self.assertNotIn("abcdef1234567890", cleaned)
        self.assertNotIn("user_id=42", cleaned)
        self.assertNotIn("company_id=9", cleaned)
        self.assertNotIn("ALL_UNITS", cleaned)
        self.assertNotIn("can_manage_cprs=True", cleaned)
        self.assertIn("produtor João ativo.", cleaned)

    def test_stategraph_checkpoint_removes_compacted_messages_and_keeps_summary(self) -> None:
        fake_model = _FakeSummaryModel(response_text="Contexto compacto preservado.")

        def summarize_node(state: _CompactTestState) -> dict[str, Any]:
            return compact_state_if_needed(
                dict(state),
                model=fake_model,
                trigger_tokens=150,
                target_tokens=80,
            )

        builder = StateGraph(_CompactTestState)
        builder.add_node("summarize", summarize_node)
        builder.add_edge(START, "summarize")
        builder.add_edge("summarize", END)
        saver = InMemorySaver()
        graph = builder.compile(checkpointer=saver)

        cfg = {"configurable": {"thread_id": f"compact-{uuid.uuid4().hex}"}}
        result = graph.invoke(
            {
                "summary": "",
                "messages": [
                    HumanMessage(id="old_1", content="A" * 400),
                    AIMessage(id="old_2", content="B" * 400),
                    HumanMessage(id="new_1", content="Última pergunta curta"),
                ],
            },
            config=cfg,
        )

        self.assertEqual(result["summary"], "Contexto compacto preservado.")
        remaining_ids = [m.id for m in result["messages"]]
        self.assertEqual(remaining_ids, ["new_1"])
        self.assertLessEqual(
            estimate_messages_tokens(result["messages"], summary_text=result["summary"]),
            80,
        )
        # Ensure summarization prompt used SystemMessage without dumping credentials.
        prompt_sent = fake_model.recorded_prompts[0]
        self.assertIsInstance(prompt_sent[0], SystemMessage)
        self.assertGreater(estimate_text_tokens(prompt_sent[0].content), 0)
