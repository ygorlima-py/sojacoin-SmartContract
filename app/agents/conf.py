"""Typed runtime configuration accessors for ``app/agents/``.

All defaults match the Django settings defined in ``config.settings`` so tests
and agent runtime components read from a single validated source of truth.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from django.conf import settings


def _parse_csv_setting(value: object) -> tuple[str, ...]:
    """Normalize a CSV string or iterable of strings into a deduplicated tuple."""

    if not value:
        return ()
    if isinstance(value, str):
        raw_items: Iterable[object] = value.split(",")
    elif isinstance(value, Iterable):
        raw_items = value
    else:
        return ()

    items: list[str] = []
    seen: set[str] = set()
    for raw in raw_items:
        token = str(raw).strip()
        if not token or token in seen:
            continue
        seen.add(token)
        items.append(token)
    return tuple(items)


@dataclass(frozen=True, slots=True)
class AgentRuntimeConfig:
    """Resolved runtime settings controlling LLM, queue, limits, and compaction."""

    api_key: str
    chat_model: str
    celery_queue: str
    max_steps: int
    tool_default_limit: int
    tool_max_limit: int
    summary_trigger_tokens: int
    summary_target_tokens: int
    stream_maxlen: int
    stream_ttl_seconds: int
    max_active_runs_per_thread: int
    max_active_runs_per_user: int
    fallback_chat_model: str = ""
    request_timeout_seconds: float = 25.0
    connect_timeout_seconds: float = 8.0
    read_timeout_seconds: float = 15.0
    reasoning_effort: str = "low"
    reasoning_exclude: bool = True
    provider_order: tuple[str, ...] = ()
    provider_ignore: tuple[str, ...] = ()
    provider_sort: str = ""
    provider_allow_fallbacks: bool = True
    native_model_fallback: bool = True

    @property
    def is_llm_configured(self) -> bool:
        """Return True when the LLM API key and chat model are both set."""

        return bool(self.api_key and self.chat_model)


def get_agent_runtime_config() -> AgentRuntimeConfig:
    """Build an :class:`AgentRuntimeConfig` from active Django settings.

    Reads values dynamically on each call so ``@override_settings`` in tests
    takes effect immediately without module reload quirks.
    """

    tool_max_limit = max(1, int(getattr(settings, "AGENTS_TOOL_MAX_LIMIT", 20)))
    tool_default_limit = max(
        1,
        min(
            int(getattr(settings, "AGENTS_TOOL_DEFAULT_LIMIT", 10)),
            tool_max_limit,
        ),
    )
    summary_target_tokens = max(
        1, int(getattr(settings, "AGENTS_SUMMARY_TARGET_TOKENS", 25000))
    )
    summary_trigger_tokens = max(
        summary_target_tokens + 1,
        int(getattr(settings, "AGENTS_SUMMARY_TRIGGER_TOKENS", 300000)),
    )

    return AgentRuntimeConfig(
        api_key=str(getattr(settings, "OPENROUTER_API_KEY", "")).strip(),
        chat_model=str(getattr(settings, "OPENROUTER_CHAT_MODEL", "")).strip(),
        celery_queue=str(getattr(settings, "AGENTS_CELERY_QUEUE", "ai")).strip() or "ai",
        max_steps=max(1, int(getattr(settings, "AGENTS_MAX_STEPS", 12))),
        tool_default_limit=tool_default_limit,
        tool_max_limit=tool_max_limit,
        summary_trigger_tokens=summary_trigger_tokens,
        summary_target_tokens=summary_target_tokens,
        stream_maxlen=max(1, int(getattr(settings, "AGENTS_STREAM_MAXLEN", 1000))),
        stream_ttl_seconds=max(
            60, int(getattr(settings, "AGENTS_STREAM_TTL_SECONDS", 1800))
        ),
        max_active_runs_per_thread=max(
            1, int(getattr(settings, "AGENTS_MAX_ACTIVE_RUNS_PER_THREAD", 1))
        ),
        max_active_runs_per_user=max(
            1, int(getattr(settings, "AGENTS_MAX_ACTIVE_RUNS_PER_USER", 2))
        ),
        fallback_chat_model=str(
            getattr(settings, "OPENROUTER_CHAT_FALLBACK_MODEL", "")
        ).strip(),
        request_timeout_seconds=max(
            5.0, float(getattr(settings, "AGENTS_REQUEST_TIMEOUT_SECONDS", 25.0))
        ),
        connect_timeout_seconds=max(
            1.0, float(getattr(settings, "AGENTS_CONNECT_TIMEOUT_SECONDS", 8.0))
        ),
        read_timeout_seconds=max(
            3.0, float(getattr(settings, "AGENTS_READ_TIMEOUT_SECONDS", 15.0))
        ),
        reasoning_effort=str(
            getattr(settings, "AGENTS_REASONING_EFFORT", "low")
        )
        .strip()
        .lower(),
        reasoning_exclude=bool(getattr(settings, "AGENTS_REASONING_EXCLUDE", True)),
        provider_order=_parse_csv_setting(
            getattr(settings, "AGENTS_OPENROUTER_PROVIDER_ORDER", "")
        ),
        provider_ignore=_parse_csv_setting(
            getattr(settings, "AGENTS_OPENROUTER_PROVIDER_IGNORE", "")
        ),
        provider_sort=str(
            getattr(settings, "AGENTS_OPENROUTER_PROVIDER_SORT", "")
        )
        .strip()
        .lower(),
        provider_allow_fallbacks=bool(
            getattr(settings, "AGENTS_OPENROUTER_ALLOW_FALLBACKS", True)
        ),
        native_model_fallback=bool(
            getattr(settings, "AGENTS_OPENROUTER_NATIVE_MODEL_FALLBACK", True)
        ),
    )
