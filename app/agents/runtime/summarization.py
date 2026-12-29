"""Context window estimation and compaction helpers for LangGraph agent checkpoints.

Compaction operates strictly on the LangGraph checkpoint message state
(``AgentState``) and never deletes or mutates user-facing ``AgentMessage``
records in Django/PostgreSQL.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import json
import math
import re
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    BaseMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)

from agents.conf import get_agent_runtime_config

TokenCounter = Callable[[Sequence[BaseMessage]], int]

_CHARS_PER_TOKEN = 4
_MESSAGE_OVERHEAD_TOKENS = 4

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-or-v1-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"Bearer\s+[A-Za-z0-9._-]{10,}", re.IGNORECASE),
)

_SENSITIVE_METADATA_PATTERN = re.compile(
    r"\b(?:user_id|company_id|membership_id|unit_ids|visibility_scope|"
    r"can_manage_[a-z_]+|can_receive_grains|OPENROUTER_API_KEY)\b\s*[:=]\s*[^\s,;]+",
    re.IGNORECASE,
)

_SUMMARIZATION_SYSTEM_PROMPT = (
    "You are compacting an ongoing SojaCoin ERP conversation checkpoint.\n"
    "Produce a concise, factual running summary in Brazilian Portuguese (pt-BR) "
    "preserving ONLY:\n"
    "- User goals, constraints, and open questions.\n"
    "- Confirmed facts, figures, dates, and domain conclusions already obtained.\n"
    "- Referenced entities by user-facing name/document/code already shown.\n\n"
    "STRICT SECURITY RULES:\n"
    "- NEVER include permissions, roles, visibility scopes, user_id, company_id, "
    "membership_id, unit_ids, API keys, tokens, or credentials.\n"
    "- NEVER invent figures or extrapolate beyond the messages provided.\n"
    "- Keep the summary compact and structured with short bullet points."
)


def estimate_text_tokens(text: str) -> int:
    """Estimate token count for plain text using a deterministic 4-char heuristic."""

    if not text:
        return 0
    return math.ceil(len(text) / _CHARS_PER_TOKEN)


def _stringify_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    try:
        return json.dumps(content, ensure_ascii=False, sort_keys=True, default=str)
    except TypeError:
        return str(content)


def estimate_message_tokens(message: BaseMessage) -> int:
    """Estimate token usage of a single LangChain message including tool payloads."""

    parts = [_stringify_content(getattr(message, "content", ""))]

    if isinstance(message, AIMessage):
        if message.tool_calls:
            parts.append(
                json.dumps(message.tool_calls, ensure_ascii=False, sort_keys=True, default=str)
            )
        if message.invalid_tool_calls:
            parts.append(
                json.dumps(
                    message.invalid_tool_calls,
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                )
            )
        for extra_key in ("reasoning_content", "reasoning_details"):
            if extra_key in message.additional_kwargs:
                parts.append(_stringify_content(message.additional_kwargs[extra_key]))
    elif isinstance(message, ToolMessage):
        if getattr(message, "tool_call_id", ""):
            parts.append(str(message.tool_call_id))

    if getattr(message, "name", None):
        parts.append(str(message.name))

    total_chars = sum(len(part) for part in parts if part)
    return _MESSAGE_OVERHEAD_TOKENS + math.ceil(total_chars / _CHARS_PER_TOKEN)


def estimate_messages_tokens(
    messages: Sequence[BaseMessage],
    *,
    summary_text: str = "",
) -> int:
    """Estimate total tokens across active checkpoint messages plus optional summary."""

    msg_tokens = sum(estimate_message_tokens(message) for message in messages)
    return msg_tokens + estimate_text_tokens(summary_text)


def group_atomic_message_blocks(
    messages: Sequence[AnyMessage],
) -> list[list[AnyMessage]]:
    """Group messages into atomic blocks that never split tool-call pairs.

    An ``AIMessage`` carrying ``tool_calls`` or ``invalid_tool_calls`` is always
    grouped together with all immediately following ``ToolMessage`` responses.
    """

    blocks: list[list[AnyMessage]] = []
    index = 0
    total = len(messages)

    while index < total:
        current = messages[index]
        if isinstance(current, AIMessage) and (
            current.tool_calls or current.invalid_tool_calls
        ):
            block: list[AnyMessage] = [current]
            next_index = index + 1
            while next_index < total and isinstance(messages[next_index], ToolMessage):
                block.append(messages[next_index])
                next_index += 1
            blocks.append(block)
            index = next_index
        else:
            blocks.append([current])
            index += 1

    return blocks


def _summary_budget_for_target(target_tokens: int) -> int:
    if target_tokens <= 500:
        return max(64, target_tokens // 3)
    return min(4000, max(256, target_tokens // 5))


def select_compaction_split(
    messages: Sequence[AnyMessage],
    *,
    summary_text: str = "",
    trigger_tokens: int | None = None,
    target_tokens: int | None = None,
    token_counter: TokenCounter | None = None,
) -> tuple[list[AnyMessage], list[AnyMessage]] | None:
    """Return ``(evicted_messages, kept_messages)`` when compaction is triggered.

    Returns ``None`` when total tokens remain below ``trigger_tokens`` or when
    history cannot be shortened without breaking the single active atomic block.
    """

    cfg = get_agent_runtime_config()
    resolved_target = max(
        1,
        cfg.summary_target_tokens if target_tokens is None else int(target_tokens),
    )
    resolved_trigger = max(
        resolved_target + 1,
        cfg.summary_trigger_tokens if trigger_tokens is None else int(trigger_tokens),
    )

    counter = token_counter or (lambda seq: estimate_messages_tokens(seq))
    total_tokens = counter(messages) + estimate_text_tokens(summary_text)
    if total_tokens < resolved_trigger:
        return None

    blocks = group_atomic_message_blocks(messages)
    if len(blocks) <= 1:
        return None

    summary_budget = _summary_budget_for_target(resolved_target)
    retained_budget = max(1, resolved_target - summary_budget)

    kept_reversed: list[list[AnyMessage]] = []
    kept_tokens = 0

    for block in reversed(blocks):
        block_tokens = counter(block)
        if not kept_reversed:
            kept_reversed.append(block)
            kept_tokens += block_tokens
            continue
        if kept_tokens + block_tokens <= retained_budget:
            kept_reversed.append(block)
            kept_tokens += block_tokens
        else:
            break

    keep_count = len(kept_reversed)
    evict_blocks = blocks[:-keep_count]
    if not evict_blocks:
        return None

    evicted = [msg for block in evict_blocks for msg in block]
    kept = [msg for block in reversed(kept_reversed) for msg in block]
    return evicted, kept


def sanitize_summary_text(text: str) -> str:
    """Strip accidental secrets or internal access metadata from generated summaries."""

    cleaned = (text or "").strip()
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    cleaned = _SENSITIVE_METADATA_PATTERN.sub("[OMITTED]", cleaned)
    return cleaned.strip()


def _format_messages_for_summary(messages: Sequence[BaseMessage]) -> str:
    lines: list[str] = []
    for msg in messages:
        if isinstance(msg, SystemMessage):
            continue
        if isinstance(msg, HumanMessage):
            role = "USER"
        elif isinstance(msg, AIMessage):
            role = "ASSISTANT"
        elif isinstance(msg, ToolMessage):
            role = f"TOOL({getattr(msg, 'name', '') or 'tool'})"
        else:
            role = msg.__class__.__name__.upper()

        content = _stringify_content(getattr(msg, "content", "")).strip()
        if isinstance(msg, AIMessage) and msg.tool_calls and not content:
            tool_names = ", ".join(tc.get("name", "tool") for tc in msg.tool_calls)
            content = f"[tool_calls: {tool_names}]"
        if content:
            lines.append(f"{role}: {content}")
    return "\n".join(lines)


def summarize_messages_with_model(
    model: BaseChatModel,
    messages_to_summarize: Sequence[BaseMessage],
    *,
    existing_summary: str = "",
    max_summary_tokens: int = 4000,
) -> str:
    """Invoke ``model`` to compact older turns into a sanitized running summary."""

    transcript = _format_messages_for_summary(messages_to_summarize)
    if not transcript and not existing_summary:
        return ""

    user_sections: list[str] = []
    if existing_summary.strip():
        user_sections.append(
            f"Existing running summary:\n{existing_summary.strip()}"
        )
    if transcript:
        user_sections.append(f"New older messages to compact:\n{transcript}")

    response = model.invoke(
        [
            SystemMessage(content=_SUMMARIZATION_SYSTEM_PROMPT),
            HumanMessage(content="\n\n".join(user_sections)),
        ]
    )
    raw_summary = _stringify_content(getattr(response, "content", response))
    sanitized = sanitize_summary_text(raw_summary)

    max_chars = max(128, max_summary_tokens * _CHARS_PER_TOKEN)
    if len(sanitized) > max_chars:
        sanitized = sanitized[: max_chars - 3].rstrip() + "..."
    return sanitized


def should_compact_state(
    state: dict[str, Any],
    *,
    trigger_tokens: int | None = None,
    target_tokens: int | None = None,
    token_counter: TokenCounter | None = None,
) -> bool:
    """Return True only when active checkpoint state exceeds threshold and can split."""

    messages: Sequence[AnyMessage] = state.get("messages") or ()
    existing_summary = str(state.get("summary") or "")
    return (
        select_compaction_split(
            messages,
            summary_text=existing_summary,
            trigger_tokens=trigger_tokens,
            target_tokens=target_tokens,
            token_counter=token_counter,
        )
        is not None
    )


def compact_state_if_needed(
    state: dict[str, Any],
    *,
    model: BaseChatModel,
    trigger_tokens: int | None = None,
    target_tokens: int | None = None,
    token_counter: TokenCounter | None = None,
) -> dict[str, Any]:
    """Compact ``state['messages']`` into ``state['summary']`` when over threshold.

    Uses :class:`RemoveMessage` so only the LangGraph checkpoint state is
    compacted while preserving every kept ``AIMessage(tool_calls)`` /
    ``ToolMessage`` pair intact.
    """

    messages: Sequence[AnyMessage] = state.get("messages") or ()
    existing_summary = str(state.get("summary") or "")

    split = select_compaction_split(
        messages,
        summary_text=existing_summary,
        trigger_tokens=trigger_tokens,
        target_tokens=target_tokens,
        token_counter=token_counter,
    )
    if split is None:
        return {}

    evicted_messages, _kept_messages = split
    cfg = get_agent_runtime_config()
    resolved_target = max(
        1,
        cfg.summary_target_tokens if target_tokens is None else int(target_tokens),
    )
    summary_budget = _summary_budget_for_target(resolved_target)

    new_summary = summarize_messages_with_model(
        model,
        evicted_messages,
        existing_summary=existing_summary,
        max_summary_tokens=summary_budget,
    )

    removals = [
        RemoveMessage(id=msg.id)
        for msg in evicted_messages
        if getattr(msg, "id", None) is not None
    ]
    update: dict[str, Any] = {"summary": new_summary}
    if removals:
        update["messages"] = removals
    return update
