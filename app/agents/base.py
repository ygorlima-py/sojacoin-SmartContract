"""Base agent contract, specification dataclasses, and LangGraph builder."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import logging
from pathlib import Path
import time
from typing import Annotated, Any, Literal, TypedDict

from django.utils import timezone
import httpcore
import httpx
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.config import get_config_list
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode, tools_condition
from langgraph.prebuilt.tool_node import ToolRuntime
from langgraph.runtime import Runtime
from langgraph.types import Command

from agents.exceptions import (
    AgentCancelledError,
    AgentUpstreamStreamError,
    AgentValidationError,
)
from agents.runtime.context import ExecutionContext
from agents.runtime.llm import build_chat_model, build_fallback_chat_model
from agents.runtime.summarization import (
    TokenCounter,
    compact_state_if_needed,
    should_compact_state,
)
from agents.tools.base import (
    COMPANY_ID_CONFIG_KEY,
    EXECUTION_CONTEXT_CONFIG_KEY,
    USER_ID_CONFIG_KEY,
    get_execution_context_from_config,
)
from agents.tools.read_tools import READ_TOOLS
from agents.tools.skill_tools import SKILL_TOOLS
from agents.skills import format_skills_index
from agents.tools.write_tools import (
    cancel_barter_order,
    cancel_cpr,
    cancel_trading_contract,
    create_farm,
    create_producer,
    update_farm,
    update_producer,
)
from companies.rules.permissions import MODULE_PERMISSION_SPECS, has_module_permission

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
GLOBAL_SAFETY_PROMPT_FILENAME = "_global_safety.md"

logger = logging.getLogger(__name__)

_FALLBACK_RETRY_EXCEPTIONS = (
    httpx.TimeoutException,
    httpcore.TimeoutException,
    TimeoutError,
    httpx.HTTPError,
    httpcore.NetworkError,
    AgentUpstreamStreamError,
)


def _is_openrouter_stream_error(exc: BaseException) -> bool:
    """Detect chunk-level error payloads raised as ValueError by ChatOpenRouter._stream."""

    return isinstance(exc, ValueError) and "openrouter api returned an error" in str(exc).lower()


def _init_telemetry(telemetry: dict[str, Any] | None, *, requested_model: str = "") -> dict[str, Any]:
    sink = telemetry if telemetry is not None else {}
    if requested_model and not sink.get("model_requested"):
        sink["model_requested"] = requested_model
    sink.setdefault("model_requested", "")
    sink.setdefault("model_served", "")
    sink.setdefault("provider_served", "")
    sink.setdefault("generation_ids", [])
    sink.setdefault("used_fallback", False)
    sink.setdefault("model_calls", 0)
    sink.setdefault("prompt_tokens", 0)
    sink.setdefault("cached_tokens", 0)
    sink.setdefault("completion_tokens", 0)
    sink.setdefault("reasoning_tokens", 0)
    sink.setdefault("estimated_cost_usd", 0.0)
    sink.setdefault("ttft_ms", None)
    sink.setdefault("finish_reason", "")
    sink.setdefault("native_finish_reason", "")
    sink.setdefault("truncated", False)
    return sink


def _record_message_telemetry(
    sink: dict[str, Any],
    message: Any,
    *,
    used_fallback: bool = False,
) -> None:
    """Aggregate usage, cost, provider, and finish metadata for internal telemetry."""

    sink["model_calls"] = int(sink.get("model_calls") or 0) + 1
    if used_fallback:
        sink["used_fallback"] = True

    meta = getattr(message, "response_metadata", None) or {}
    if isinstance(meta, Mapping):
        served_model = str(meta.get("model_name") or "").strip()
        if served_model:
            sink["model_served"] = served_model
        served_provider = str(meta.get("provider") or "").strip()
        if served_provider:
            sink["provider_served"] = served_provider
        finish_reason = str(meta.get("finish_reason") or "").strip()
        if finish_reason:
            sink["finish_reason"] = finish_reason
            if finish_reason == "length":
                sink["truncated"] = True
        native_fr = str(meta.get("native_finish_reason") or "").strip()
        if native_fr:
            sink["native_finish_reason"] = native_fr
        gen_id = str(meta.get("id") or "").strip()
        if gen_id:
            gen_ids = sink.setdefault("generation_ids", [])
            if gen_id not in gen_ids:
                gen_ids.append(gen_id)
        cost = meta.get("cost")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            sink["estimated_cost_usd"] = round(
                float(sink.get("estimated_cost_usd") or 0.0) + float(cost),
                8,
            )

    usage = getattr(message, "usage_metadata", None) or {}
    if isinstance(usage, Mapping):
        in_tok = usage.get("input_tokens")
        out_tok = usage.get("output_tokens")
        if isinstance(in_tok, int) and not isinstance(in_tok, bool):
            sink["prompt_tokens"] = int(sink.get("prompt_tokens") or 0) + in_tok
        if isinstance(out_tok, int) and not isinstance(out_tok, bool):
            sink["completion_tokens"] = int(sink.get("completion_tokens") or 0) + out_tok
        in_details = usage.get("input_token_details") or {}
        if isinstance(in_details, Mapping):
            cache_read = in_details.get("cache_read")
            if isinstance(cache_read, int) and not isinstance(cache_read, bool):
                sink["cached_tokens"] = int(sink.get("cached_tokens") or 0) + cache_read
        out_details = usage.get("output_token_details") or {}
        if isinstance(out_details, Mapping):
            reasoning_tok = out_details.get("reasoning")
            if isinstance(reasoning_tok, int) and not isinstance(reasoning_tok, bool):
                sink["reasoning_tokens"] = (
                    int(sink.get("reasoning_tokens") or 0) + reasoning_tok
                )


def _get_model_name(model_obj: Any) -> str:
    if model_obj is None:
        return ""
    return str(getattr(model_obj, "model_name", "") or getattr(model_obj, "model", "") or "").strip()

AgentEmitter = Callable[[dict[str, Any]], None]

_VISIBILITY_LABELS: dict[str, str] = {
    "all_units": "Todas as unidades da empresa",
    "selected_units": "Unidades atribuídas ao membro",
    "own_records": "Somente carteira e registros próprios",
}


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Security and routing metadata attached to a LangChain ``BaseTool``."""

    tool: BaseTool
    required_permission: str | None = None
    is_write_action: bool = False
    requires_business_workspace: bool = False
    requires_ownership_admin: bool = False


@dataclass(frozen=True, slots=True)
class AgentSpec:
    """Declarative specification for an agent implementation."""

    key: str
    name: str
    description: str
    prompt_filename: str
    max_steps: int | None = None
    temperature: float | None = 0.2
    streaming: bool = True


class AgentState(TypedDict):
    """Minimal LangGraph state.

    Security invariant: never store cached permission flags, unit IDs, or
    tenant credentials in state/checkpoints; permissions are always reloaded
    from PostgreSQL on each run via ``ExecutionContext``.
    """

    messages: Annotated[list[AnyMessage], add_messages]
    summary: str


def _extract_text_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                text_val = item.get("text")
                if isinstance(text_val, str):
                    parts.append(text_val)
        return "".join(parts)
    return str(content)


def _extract_user_message(payload: str | Mapping[str, Any]) -> str:
    if isinstance(payload, str):
        text = payload.strip()
    elif isinstance(payload, Mapping):
        raw = payload.get("message")
        if raw is None:
            raw = payload.get("content")
        text = str(raw).strip() if raw is not None else ""
    else:
        raise AgentValidationError("Payload de entrada do agente inválido.")

    if not text:
        raise AgentValidationError("A mensagem do usuário não pode ser vazia.")
    return text


class _InThreadToolNode(ToolNode):
    """Execute tool calls on the caller thread instead of a ThreadPoolExecutor.

    Why:
        LangGraph's default ``ToolNode._func`` uses ``get_executor_for_config``
        (``ContextThreadPoolExecutor``). Each spawned worker thread opens its
        own thread-local Django PostgreSQL connection, which cannot see
        uncommitted rows inside Django ``TestCase`` transactions and can leave
        lingering DB sessions open. Executing tools on the caller thread keeps
        single-connection hygiene in tests and Celery ``-Q ai`` workers while
        preserving ``handle_tool_errors=True`` and ``ToolRuntime``.
    """

    def _func(
        self,
        input: list[AnyMessage] | dict[str, Any] | Any,
        config: RunnableConfig,
        runtime: Runtime,
    ) -> Any:
        tool_calls, input_type = self._parse_input(input)
        config_list: list[RunnableConfig] = [
            {
                **cfg,
                "metadata": {**(cfg.get("metadata") or {}), "lc_tool_call_id": call["id"]},
            }
            for call, cfg in zip(
                tool_calls, get_config_list(config, len(tool_calls)), strict=False
            )
        ]

        tool_runtimes: list[ToolRuntime] = []
        for call, cfg in zip(tool_calls, config_list, strict=False):
            state = self._extract_state(input, cfg)
            tool_runtimes.append(
                ToolRuntime(
                    state=state,
                    tool_call_id=call["id"],
                    config=cfg,
                    context=runtime.context,
                    store=runtime.store,
                    stream_writer=runtime.stream_writer,
                    tools=list(self.tools_by_name.values()),
                    execution_info=runtime.execution_info,
                    server_info=runtime.server_info,
                )
            )

        outputs = [
            self._run_one(call, input_type, tool_runtime)
            for call, tool_runtime in zip(tool_calls, tool_runtimes, strict=False)
        ]
        return self._combine_tool_outputs(outputs, input_type)


class BaseAgent(ABC):
    """Abstract base class defining permission-filtered tools, prompts, and graph runtime."""

    spec: AgentSpec

    @abstractmethod
    def get_tool_specs(self) -> tuple[ToolSpec, ...]:
        """Return all tool specifications eligible for this agent before filtering."""

    def resolve_tools(
        self,
        ctx: ExecutionContext,
        *,
        include_write_tools: bool = True,
    ) -> list[BaseTool]:
        """Return only the tools permitted for the caller's live ``ExecutionContext``.

        Unauthorized tools are excluded before ``model.bind_tools(...)`` so the
        LLM never sees or attempts to call restricted operations.
        """

        ctx.validate_active()
        allowed: list[BaseTool] = []

        for tool_spec in self.get_tool_specs():
            if tool_spec.is_write_action and not include_write_tools:
                continue
            if tool_spec.requires_business_workspace and ctx.is_personal_workspace:
                continue
            if tool_spec.requires_ownership_admin and not ctx.can_manage_ownership:
                continue
            if tool_spec.required_permission and not has_module_permission(
                ctx.membership,
                tool_spec.required_permission,
            ):
                continue
            allowed.append(tool_spec.tool)

        return allowed

    @staticmethod
    def _load_prompt_markdown(filename: str) -> str:
        prompt_path = (PROMPTS_DIR / filename).resolve()
        if prompt_path.parent != PROMPTS_DIR.resolve() or not prompt_path.is_file():
            raise FileNotFoundError(f"Arquivo de prompt não encontrado: {filename}")
        return prompt_path.read_text(encoding="utf-8").strip()

    def get_skills_index(self) -> str:
        """Return compact static ``<available_skills>`` metadata for prefix caching."""

        return format_skills_index()

    def get_allowed_capabilities(
        self,
        ctx: ExecutionContext,
        *,
        tools: Sequence[BaseTool] | None = None,
    ) -> list[str]:
        """Return labels describing only capabilities backed by actually bound tools.

        Why:
            Listing raw web-account module flags (e.g. "Cadastrar e editar produtores")
            when no write tools are bound confuses the LLM into promising mutations
            it cannot execute inside chat.
        """

        ctx.validate_active()
        active_tools = list(tools) if tools is not None else self.resolve_tools(ctx)
        active_names = {tool.name for tool in active_tools}
        active_specs = [
            spec for spec in self.get_tool_specs() if spec.tool.name in active_names
        ]
        read_count = sum(1 for spec in active_specs if not spec.is_write_action)
        write_specs = [spec for spec in active_specs if spec.is_write_action]

        if not write_specs:
            return [f"Somente leitura ({read_count} ferramentas de consulta)"]

        capabilities: list[str] = [f"Ferramentas de leitura disponíveis ({read_count})"]
        permission_labels = dict(MODULE_PERMISSION_SPECS)
        seen_perms: set[str] = set()
        for spec in write_specs:
            perm = spec.required_permission
            if perm and perm not in seen_perms and perm in permission_labels:
                seen_perms.add(perm)
                capabilities.append(str(permission_labels[perm]))
        return capabilities

    def build_system_prompt(
        self,
        ctx: ExecutionContext,
        *,
        summary: str = "",
        tools: Sequence[BaseTool] | None = None,
    ) -> str:
        """Assemble global safety rules, agent instructions, and minimal safe context."""

        ctx.validate_active()
        global_safety = self._load_prompt_markdown(GLOBAL_SAFETY_PROMPT_FILENAME)
        agent_prompt = self._load_prompt_markdown(self.spec.prompt_filename)

        workspace_label = (
            "Conta Pessoal (Individual)"
            if ctx.is_personal_workspace
            else "Conta Empresarial (Multiusuário)"
        )
        scope_label = _VISIBILITY_LABELS.get(
            ctx.visibility_scope,
            "Escopo restrito ao membro",
        )
        today_str = timezone.localdate().isoformat()
        capabilities = self.get_allowed_capabilities(ctx, tools=tools)

        session_lines = [
            "## Session Context (Server-Verified)",
            f"- Current date: {today_str}",
            f"- Workspace mode: {workspace_label}",
            f"- Visibility scope: {scope_label}",
            f"- Session tool access: {', '.join(capabilities)}",
        ]

        # Why: Keep static markdown rules and the sorted skills index strictly
        # before dynamic per-turn/session context and conversation summaries so
        # provider prefix caches stay warm.
        sections = [global_safety, agent_prompt]
        skills_index = self.get_skills_index().strip()
        if skills_index:
            sections.append(skills_index)
        sections.append("\n".join(session_lines))

        cleaned_summary = summary.strip()
        if cleaned_summary:
            sections.append(
                "<conversation_summary>\n"
                f"{cleaned_summary}\n"
                "</conversation_summary>"
            )

        return "\n\n---\n\n".join(sections)

    def get_max_steps(self, ctx: ExecutionContext) -> int:
        """Return the effective LangGraph ``recursion_limit`` for a run."""

        configured = (
            self.spec.max_steps
            if self.spec.max_steps is not None
            else ctx.runtime_config.max_steps
        )
        return max(3, int(configured))

    def build_run_config(
        self,
        ctx: ExecutionContext,
        *,
        thread_id: str,
    ) -> RunnableConfig:
        """Build ``RunnableConfig`` injecting server-side identity and step caps."""

        ctx.validate_active()
        return {
            "configurable": {
                "thread_id": str(thread_id),
                EXECUTION_CONTEXT_CONFIG_KEY: ctx,
                USER_ID_CONFIG_KEY: ctx.user_id,
                COMPANY_ID_CONFIG_KEY: ctx.company_id,
            },
            "recursion_limit": self.get_max_steps(ctx),
        }

    def build_graph(
        self,
        *,
        ctx: ExecutionContext,
        checkpointer: BaseCheckpointSaver | None = None,
        model: BaseChatModel | None = None,
        fallback_model: BaseChatModel | None = None,
        summary_model: BaseChatModel | None = None,
        tools: Sequence[BaseTool] | None = None,
        token_counter: TokenCounter | None = None,
        emitter: AgentEmitter | None = None,
        stream_tokens: bool = False,
        should_cancel: Callable[[], bool] | None = None,
        telemetry: dict[str, Any] | None = None,
    ):
        """Compile conditional compaction + ReAct ``model <-> tools`` LangGraph state machine."""

        ctx.validate_active()
        active_tools = list(tools) if tools is not None else self.resolve_tools(ctx)
        base_model = (
            model
            if model is not None
            else build_chat_model(
                temperature=self.spec.temperature,
                streaming=self.spec.streaming,
            )
        )
        effective_fallback = (
            fallback_model
            if fallback_model is not None
            else (
                build_fallback_chat_model(
                    temperature=self.spec.temperature,
                    streaming=self.spec.streaming,
                )
                if model is None
                else None
            )
        )
        compaction_model = summary_model if summary_model is not None else base_model
        bound_model = (
            base_model.bind_tools(active_tools) if active_tools else base_model
        )
        bound_fallback = (
            (
                effective_fallback.bind_tools(active_tools)
                if active_tools
                else effective_fallback
            )
            if effective_fallback is not None
            else None
        )
        telemetry_sink = _init_telemetry(
            telemetry,
            requested_model=_get_model_name(base_model),
        )
        turn_started_at = time.monotonic()

        def should_compact(
            state: AgentState, config: RunnableConfig
        ) -> Literal["summarize", "model"]:
            if should_cancel is not None and should_cancel():
                raise AgentCancelledError("Execução cancelada pelo usuário.")
            active_ctx = get_execution_context_from_config(config)
            active_ctx.validate_active()
            needs_compaction = should_compact_state(
                dict(state),
                trigger_tokens=active_ctx.runtime_config.summary_trigger_tokens,
                target_tokens=active_ctx.runtime_config.summary_target_tokens,
                token_counter=token_counter,
            )
            return "summarize" if needs_compaction else "model"

        def summarize_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
            if should_cancel is not None and should_cancel():
                raise AgentCancelledError("Execução cancelada pelo usuário.")
            active_ctx = get_execution_context_from_config(config)
            active_ctx.validate_active()
            if stream_tokens:
                self._emit(emitter, {"type": "status", "stage": "compacting"})
            return compact_state_if_needed(
                dict(state),
                model=compaction_model,
                trigger_tokens=active_ctx.runtime_config.summary_trigger_tokens,
                target_tokens=active_ctx.runtime_config.summary_target_tokens,
                token_counter=token_counter,
            )

        def model_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
            if should_cancel is not None and should_cancel():
                raise AgentCancelledError("Execução cancelada pelo usuário.")
            active_ctx = get_execution_context_from_config(config)
            active_ctx.validate_active()
            system_content = self.build_system_prompt(
                active_ctx,
                summary=str(state.get("summary") or ""),
                tools=active_tools,
            )
            prompt_messages = [
                SystemMessage(content=system_content),
                *(state.get("messages") or ()),
            ]

            if not stream_tokens:
                used_fallback = False
                try:
                    response = bound_model.invoke(prompt_messages, config=config)
                    resp_meta = getattr(response, "response_metadata", None) or {}
                    if isinstance(resp_meta, Mapping) and resp_meta.get("finish_reason") == "error":
                        raise AgentUpstreamStreamError()
                except (*_FALLBACK_RETRY_EXCEPTIONS, ValueError) as exc:
                    if isinstance(exc, ValueError) and not _is_openrouter_stream_error(exc):
                        raise
                    if bound_fallback is None:
                        if _is_openrouter_stream_error(exc):
                            raise AgentUpstreamStreamError() from exc
                        raise
                    if should_cancel is not None and should_cancel():
                        raise AgentCancelledError("Execução cancelada pelo usuário.") from exc
                    logger.warning(
                        "Primary model failed (%s); retrying with fallback model.",
                        type(exc).__name__,
                    )
                    used_fallback = True
                    response = bound_fallback.invoke(prompt_messages, config=config)
                _record_message_telemetry(
                    telemetry_sink,
                    response,
                    used_fallback=used_fallback,
                )
                return {"messages": [response]}

            emitted_any_text = False
            used_fallback = False

            def _stream_once(candidate_model: Any) -> Any:
                nonlocal emitted_any_text
                merged: Any = None
                for chunk in candidate_model.stream(prompt_messages, config=config):
                    if should_cancel is not None and should_cancel():
                        raise AgentCancelledError("Execução cancelada pelo usuário.")

                    reasoning_delta = ""
                    if hasattr(chunk, "additional_kwargs") and isinstance(
                        chunk.additional_kwargs, Mapping
                    ):
                        reasoning_delta = str(
                            chunk.additional_kwargs.get("reasoning_content") or ""
                        )
                    if not reasoning_delta:
                        reasoning_delta = str(getattr(chunk, "reasoning_content", "") or "")
                    if reasoning_delta:
                        self._emit(
                            emitter,
                            {"type": "thinking", "content": reasoning_delta},
                        )

                    has_tool_chunks = bool(
                        getattr(chunk, "tool_call_chunks", None)
                        or getattr(chunk, "tool_calls", None)
                    )
                    delta_text = _extract_text_content(getattr(chunk, "content", ""))
                    if delta_text and not has_tool_chunks:
                        if telemetry_sink.get("ttft_ms") is None:
                            telemetry_sink["ttft_ms"] = round(
                                (time.monotonic() - turn_started_at) * 1000,
                                1,
                            )
                        emitted_any_text = True
                        self._emit(emitter, {"type": "token", "content": delta_text})

                    merged = chunk if merged is None else merged + chunk

                if merged is not None:
                    merged_meta = getattr(merged, "response_metadata", None) or {}
                    if (
                        isinstance(merged_meta, Mapping)
                        and merged_meta.get("finish_reason") == "error"
                    ):
                        raise AgentUpstreamStreamError()
                return merged

            # Stream directly on the caller thread instead of LangGraph's
            # stream_mode="messages", which spawns a background ThreadPoolExecutor
            # that creates isolated thread-local Django DB connections.
            try:
                merged_chunk = _stream_once(bound_model)
            except (*_FALLBACK_RETRY_EXCEPTIONS, ValueError) as exc:
                if isinstance(exc, ValueError) and not _is_openrouter_stream_error(exc):
                    raise
                # Why: OpenRouter fallback routing cannot recover after HTTP 200
                # stalls mid-stream. Retry transparently on the fallback model
                # ONLY when no visible text tokens have reached the user yet.
                if bound_fallback is None or emitted_any_text:
                    if _is_openrouter_stream_error(exc):
                        raise AgentUpstreamStreamError() from exc
                    raise
                if should_cancel is not None and should_cancel():
                    raise AgentCancelledError("Execução cancelada pelo usuário.") from exc
                logger.warning(
                    "Primary model stream failed (%s) before text output; switching to fallback model.",
                    type(exc).__name__,
                )
                used_fallback = True
                merged_chunk = _stream_once(bound_fallback)

            if merged_chunk is None:
                return {"messages": [AIMessage(content="")]}

            final_response = AIMessage(
                content=merged_chunk.content,
                additional_kwargs=dict(getattr(merged_chunk, "additional_kwargs", None) or {}),
                response_metadata=dict(getattr(merged_chunk, "response_metadata", None) or {}),
                tool_calls=list(getattr(merged_chunk, "tool_calls", None) or ()),
                id=getattr(merged_chunk, "id", None),
                usage_metadata=getattr(merged_chunk, "usage_metadata", None),
            )
            _record_message_telemetry(
                telemetry_sink,
                final_response,
                used_fallback=used_fallback,
            )
            return {"messages": [final_response]}

        builder = StateGraph(AgentState)
        builder.add_node("summarize", summarize_node)
        builder.add_node("model", model_node)
        builder.add_conditional_edges(
            START,
            should_compact,
            {"summarize": "summarize", "model": "model"},
        )
        builder.add_edge("summarize", "model")

        if active_tools:
            builder.add_node(
                "tools",
                _InThreadToolNode(active_tools, handle_tool_errors=True),
            )
            builder.add_conditional_edges(
                "model",
                tools_condition,
                {"tools": "tools", END: END},
            )
            builder.add_conditional_edges(
                "tools",
                should_compact,
                {"summarize": "summarize", "model": "model"},
            )
        else:
            builder.add_edge("model", END)

        return builder.compile(checkpointer=checkpointer)

    @staticmethod
    def _emit(emitter: AgentEmitter | None, event: dict[str, Any]) -> None:
        if emitter is not None:
            emitter(event)

    def stream(
        self,
        ctx: ExecutionContext,
        thread_id: str,
        payload: str | Mapping[str, Any] | None = None,
        emitter: AgentEmitter | None = None,
        *,
        checkpointer: BaseCheckpointSaver | None = None,
        model: BaseChatModel | None = None,
        fallback_model: BaseChatModel | None = None,
        summary_model: BaseChatModel | None = None,
        reload_context: bool = True,
        token_counter: TokenCounter | None = None,
        stream_tokens: bool = False,
        should_cancel: Callable[[], bool] | None = None,
        emit_done: bool = True,
        emit_approval: bool = True,
        resume_decision: Any = None,
        telemetry: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute or resume one conversational turn and emit structured lifecycle events."""

        active_ctx = ctx.reload() if reload_context else ctx
        active_ctx.validate_active()

        if should_cancel is not None and should_cancel():
            raise AgentCancelledError("Execução cancelada pelo usuário.")

        telemetry_sink = _init_telemetry(telemetry)
        if resume_decision is not None:
            graph_input: Any = Command(resume=resume_decision)
        else:
            user_text = _extract_user_message("" if payload is None else payload)
            graph_input = {"messages": [HumanMessage(content=user_text)]}

        active_tools = self.resolve_tools(active_ctx)
        graph = self.build_graph(
            ctx=active_ctx,
            checkpointer=checkpointer,
            model=model,
            fallback_model=fallback_model,
            summary_model=summary_model,
            tools=active_tools,
            token_counter=token_counter,
            emitter=emitter,
            stream_tokens=stream_tokens,
            should_cancel=should_cancel,
            telemetry=telemetry_sink,
        )
        run_config = self.build_run_config(active_ctx, thread_id=str(thread_id))

        self._emit(emitter, {"type": "status", "stage": "running"})

        latest_state: dict[str, Any] = {}
        final_text = ""
        interrupted_payload: dict[str, Any] | None = None
        interrupt_id = ""

        for mode, chunk in graph.stream(
            graph_input,
            config=run_config,
            stream_mode=["updates", "values"],
        ):
            if should_cancel is not None and should_cancel():
                raise AgentCancelledError("Execução cancelada pelo usuário.")

            if mode == "values":
                if isinstance(chunk, dict):
                    latest_state = chunk
                continue

            if not isinstance(chunk, dict):
                continue

            if "__interrupt__" in chunk and chunk["__interrupt__"]:
                interrupts = chunk["__interrupt__"]
                first = interrupts[0]
                raw_value = getattr(first, "value", first)
                interrupted_payload = (
                    dict(raw_value)
                    if isinstance(raw_value, Mapping)
                    else {"summary": str(raw_value)}
                )
                interrupt_id = str(getattr(first, "id", "") or "")
                continue

            if "summarize" in chunk and isinstance(chunk["summarize"], dict):
                if "summary" in chunk["summarize"]:
                    self._emit(emitter, {"type": "status", "stage": "compacted"})

            if "model" in chunk and isinstance(chunk["model"], dict):
                for msg in chunk["model"].get("messages") or ():
                    if isinstance(msg, AIMessage):
                        for tc in msg.tool_calls or ():
                            self._emit(
                                emitter,
                                {
                                    "type": "tool_start",
                                    "tool": tc.get("name", ""),
                                    "call_id": tc.get("id", ""),
                                },
                            )
                        text = _extract_text_content(msg.content)
                        if text and not msg.tool_calls:
                            final_text = text
                            if not stream_tokens:
                                self._emit(emitter, {"type": "token", "content": text})

            if "tools" in chunk and isinstance(chunk["tools"], dict):
                for msg in chunk["tools"].get("messages") or ():
                    if isinstance(msg, ToolMessage):
                        self._emit(
                            emitter,
                            {
                                "type": "tool_end",
                                "tool": getattr(msg, "name", "") or "",
                                "call_id": getattr(msg, "tool_call_id", "") or "",
                            },
                        )

        if interrupted_payload is not None:
            if emit_approval:
                self._emit(
                    emitter,
                    {
                        "type": "approval_required",
                        "interrupt_id": interrupt_id,
                        "approval": interrupted_payload,
                    },
                )
            return {
                "thread_id": str(thread_id),
                "interrupted": True,
                "interrupt_id": interrupt_id,
                "approval": interrupted_payload,
                "content": final_text,
                "summary": str(latest_state.get("summary") or ""),
                "messages": list(latest_state.get("messages") or ()),
                "finish_reason": str(telemetry_sink.get("finish_reason") or ""),
                "truncated": bool(telemetry_sink.get("truncated")),
                "telemetry": telemetry_sink,
            }

        if not final_text:
            for msg in reversed(latest_state.get("messages") or ()):
                if isinstance(msg, AIMessage) and not msg.tool_calls:
                    final_text = _extract_text_content(msg.content)
                    if final_text:
                        break

        if emit_done:
            self._emit(emitter, {"type": "done", "content": final_text})

        return {
            "thread_id": str(thread_id),
            "interrupted": False,
            "content": final_text,
            "summary": str(latest_state.get("summary") or ""),
            "messages": list(latest_state.get("messages") or ()),
            "finish_reason": str(telemetry_sink.get("finish_reason") or ""),
            "truncated": bool(telemetry_sink.get("truncated")),
            "telemetry": telemetry_sink,
        }

    def invoke(
        self,
        ctx: ExecutionContext,
        thread_id: str,
        payload: str | Mapping[str, Any],
        *,
        checkpointer: BaseCheckpointSaver | None = None,
        model: BaseChatModel | None = None,
        summary_model: BaseChatModel | None = None,
        reload_context: bool = True,
        token_counter: TokenCounter | None = None,
    ) -> dict[str, Any]:
        """Convenience synchronous execution wrapper without an event emitter."""

        return self.stream(
            ctx,
            thread_id,
            payload,
            emitter=None,
            checkpointer=checkpointer,
            model=model,
            summary_model=summary_model,
            reload_context=reload_context,
            token_counter=token_counter,
        )


def list_read_tool_specs() -> tuple[ToolSpec, ...]:
    """Build default read-only :class:`ToolSpec` entries for ``READ_TOOLS``.

    Why ``required_permission=None`` on read tools:
        In SojaCoin's ERP permission model, module flags (``can_manage_*``)
        govern write mutations, while read access is governed uniformly inside
        each domain toolkit via ``ExecutionContext`` three-gate checks and
        Axis 1 visibility scoping (``ALL_UNITS``, ``SELECTED_UNITS``,
        ``OWN_RECORDS``). Phase 2 write tools will declare explicit flags.
    """

    return tuple(
        ToolSpec(tool=tool_obj, required_permission=None, is_write_action=False)
        for tool_obj in READ_TOOLS
    )


def list_write_tool_specs() -> tuple[ToolSpec, ...]:
    """Build permission-gated Phase 2 HITL :class:`ToolSpec` entries."""

    return (
        ToolSpec(
            tool=create_producer,
            required_permission="can_manage_producers",
            is_write_action=True,
        ),
        ToolSpec(
            tool=update_producer,
            required_permission="can_manage_producers",
            is_write_action=True,
        ),
        ToolSpec(
            tool=create_farm,
            required_permission="can_manage_producers",
            is_write_action=True,
        ),
        ToolSpec(
            tool=update_farm,
            required_permission="can_manage_producers",
            is_write_action=True,
        ),
        ToolSpec(
            tool=cancel_barter_order,
            required_permission="can_manage_orders",
            is_write_action=True,
        ),
        ToolSpec(
            tool=cancel_cpr,
            required_permission="can_manage_cprs",
            is_write_action=True,
        ),
        ToolSpec(
            tool=cancel_trading_contract,
            required_permission="can_manage_contracts",
            is_write_action=True,
        ),
    )


def list_skill_tool_specs() -> tuple[ToolSpec, ...]:
    """Build read-only :class:`ToolSpec` entries for progressive-disclosure skills."""

    return tuple(
        ToolSpec(tool=tool_obj, required_permission=None, is_write_action=False)
        for tool_obj in SKILL_TOOLS
    )
