"""OpenRouter LLM client and LangGraph checkpointer factories for ``app/agents/``."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import logging
from typing import Any, Literal
from urllib.parse import quote, urlencode

from django.conf import settings
from langchain_openrouter import ChatOpenRouter
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres import PostgresSaver

from agents.conf import get_agent_runtime_config
from agents.exceptions import AgentContextError, DEFAULT_UNAVAILABLE_MESSAGE

logger = logging.getLogger(__name__)

CheckpointerBackend = Literal["postgres", "memory", "auto"]

_POSTGRES_ENGINE_TOKENS = ("postgresql", "postgis", "psycopg")
_VALID_BACKENDS = {"postgres", "memory", "auto"}
_VALID_REASONING_EFFORTS = {"minimal", "low", "medium", "high"}
_DISABLED_REASONING_TOKENS = {"none", "off", "false", "0", "disabled"}


def build_reasoning_config(
    effort: str | None = None,
    *,
    exclude: bool | None = None,
) -> dict[str, Any] | None:
    """Resolve OpenRouter ``reasoning`` options from runtime settings or overrides.

    Defaults to adaptive low reasoning with ``exclude=True`` so complex queries
    keep accurate multi-tool planning while internal scratchpad text stays hidden
    from end users.
    """

    cfg = get_agent_runtime_config()
    raw_effort = (cfg.reasoning_effort if effort is None else str(effort)).strip().lower()
    should_exclude = cfg.reasoning_exclude if exclude is None else bool(exclude)

    if not raw_effort or raw_effort == "default":
        return None
    if raw_effort in _DISABLED_REASONING_TOKENS:
        return {"enabled": False, "exclude": should_exclude}
    if raw_effort not in _VALID_REASONING_EFFORTS:
        logger.warning(
            "Invalid AGENTS_REASONING_EFFORT='%s'; defaulting to 'low'.",
            raw_effort,
        )
        raw_effort = "low"
    return {"effort": raw_effort, "exclude": should_exclude}


def build_chat_model(
    *,
    model: str | None = None,
    api_key: str | None = None,
    temperature: float | None = 0.2,
    max_tokens: int | None = None,
    request_timeout: float | None = None,
    # Why: ChatOpenRouter maps max_retries >= 1 to SDK max_elapsed_time =
    # max_retries * 150_000ms (2.5 min of hidden retries on connection errors),
    # stalling Celery workers and delaying our explicit fallback/timeout handling.
    max_retries: int = 0,
    streaming: bool = True,
    stream_usage: bool = True,
    reasoning: dict[str, Any] | None = None,
    app_title: str = "SojaCoin",
) -> ChatOpenRouter:
    """Build a configured :class:`ChatOpenRouter` client from Django settings.

    ``request_timeout`` is specified in **seconds** (defaulting to
    ``AGENTS_REQUEST_TIMEOUT_SECONDS``) and converted to integer milliseconds
    for ``ChatOpenRouter`` (whose field maps directly to SDK ``timeout_ms``).

    Reads ``OPENROUTER_API_KEY`` and ``OPENROUTER_CHAT_MODEL`` dynamically via
    :func:`agents.conf.get_agent_runtime_config` so ``@override_settings`` in
    tests works without reloading modules.
    """

    cfg = get_agent_runtime_config()
    resolved_api_key = (cfg.api_key if api_key is None else str(api_key)).strip()
    resolved_model = (cfg.chat_model if model is None else str(model)).strip()
    resolved_timeout = (
        cfg.request_timeout_seconds if request_timeout is None else request_timeout
    )
    resolved_reasoning = (
        build_reasoning_config() if reasoning is None else reasoning
    )

    if not resolved_api_key:
        logger.error("Agent LLM configuration incomplete: OPENROUTER_API_KEY is not set.")
        raise AgentContextError(DEFAULT_UNAVAILABLE_MESSAGE)
    if not resolved_model:
        logger.error("Agent LLM configuration incomplete: OPENROUTER_CHAT_MODEL is not set.")
        raise AgentContextError(DEFAULT_UNAVAILABLE_MESSAGE)

    # Why: langchain-openrouter maps request_timeout straight to SDK timeout_ms;
    # passing seconds unscaled turned 60s into 60ms TLS timeouts + retry loops.
    timeout_ms = (
        max(1000, int(round(float(resolved_timeout) * 1000)))
        if resolved_timeout is not None
        else None
    )

    kwargs: dict[str, Any] = {
        "openrouter_api_key": resolved_api_key,
        "model_name": resolved_model,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "request_timeout": timeout_ms,
        "max_retries": max(0, int(max_retries)),
        "streaming": bool(streaming),
        "stream_usage": bool(stream_usage),
        "app_title": app_title,
    }
    if resolved_reasoning is not None:
        kwargs["reasoning"] = resolved_reasoning

    return ChatOpenRouter(**kwargs)


def build_fallback_chat_model(
    *,
    temperature: float | None = 0.2,
    max_tokens: int | None = None,
    request_timeout: float | None = None,
    max_retries: int = 0,
    streaming: bool = True,
    stream_usage: bool = True,
    reasoning: dict[str, Any] | None = None,
    app_title: str = "SojaCoin",
) -> ChatOpenRouter | None:
    """Build the configured fallback :class:`ChatOpenRouter` client, if distinct."""

    cfg = get_agent_runtime_config()
    fallback_slug = cfg.fallback_chat_model
    if not fallback_slug or fallback_slug == cfg.chat_model or not cfg.api_key:
        return None
    return build_chat_model(
        model=fallback_slug,
        api_key=cfg.api_key,
        temperature=temperature,
        max_tokens=max_tokens,
        request_timeout=request_timeout,
        max_retries=max_retries,
        streaming=streaming,
        stream_usage=stream_usage,
        reasoning=reasoning,
        app_title=app_title,
    )


def is_postgres_configured(db_alias: str = "default") -> bool:
    """Return True when the target Django database alias uses PostgreSQL."""

    db_cfg = settings.DATABASES.get(db_alias)
    if not isinstance(db_cfg, dict):
        return False
    engine = str(db_cfg.get("ENGINE", "")).lower()
    return any(token in engine for token in _POSTGRES_ENGINE_TOKENS)


def build_postgres_conninfo(db_alias: str = "default") -> str:
    """Build a PostgreSQL connection URI from Django's ``DATABASES`` config.

    Resolved dynamically at call time so Django test runners (which swap
    ``NAME`` to ``test_<db>``) and ``@override_settings`` work transparently.
    """

    db_cfg = settings.DATABASES.get(db_alias)
    if not isinstance(db_cfg, dict):
        logger.error("Checkpointer database alias '%s' not found in DATABASES.", db_alias)
        raise AgentContextError(DEFAULT_UNAVAILABLE_MESSAGE)
    if not is_postgres_configured(db_alias):
        logger.error("PostgresSaver requires PostgreSQL engine for alias '%s'.", db_alias)
        raise AgentContextError(DEFAULT_UNAVAILABLE_MESSAGE)

    name = str(db_cfg.get("NAME") or "").strip()
    if not name:
        logger.error("Checkpointer database alias '%s' has empty NAME.", db_alias)
        raise AgentContextError(DEFAULT_UNAVAILABLE_MESSAGE)

    user = str(db_cfg.get("USER") or "").strip()
    password = str(db_cfg.get("PASSWORD") or "")
    host = str(db_cfg.get("HOST") or "localhost").strip() or "localhost"
    port = str(db_cfg.get("PORT") or "").strip()

    auth = ""
    if user:
        encoded_user = quote(user, safe="")
        if password:
            auth = f"{encoded_user}:{quote(password, safe='')}@"
        else:
            auth = f"{encoded_user}@"

    host_part = f"{host}:{port}" if port else host
    uri = f"postgresql://{auth}{host_part}/{quote(name, safe='')}"

    options = db_cfg.get("OPTIONS")
    if isinstance(options, dict):
        query_params = {}
        sslmode = options.get("sslmode")
        if sslmode:
            query_params["sslmode"] = str(sslmode)
        if query_params:
            uri = f"{uri}?{urlencode(query_params)}"

    return uri


def resolve_checkpointer_backend(
    backend: CheckpointerBackend | None = None,
    *,
    db_alias: str = "default",
) -> Literal["postgres", "memory"]:
    """Resolve the effective checkpointer backend (``'postgres'`` or ``'memory'``)."""

    selected = (
        getattr(settings, "AGENTS_CHECKPOINTER_BACKEND", "postgres")
        if backend is None
        else backend
    )
    normalized = str(selected).strip().lower()
    if normalized not in _VALID_BACKENDS:
        raise ValueError(
            f"Backend de checkpointer inválido: '{selected}'. "
            "Use 'postgres', 'memory' ou 'auto'."
        )

    if normalized == "auto":
        return "postgres" if is_postgres_configured(db_alias) else "memory"
    return "postgres" if normalized == "postgres" else "memory"


def create_memory_checkpointer() -> InMemorySaver:
    """Create a fresh volatile :class:`InMemorySaver` for fast unit tests."""

    return InMemorySaver()


@contextmanager
def open_checkpointer(
    *,
    backend: CheckpointerBackend | None = None,
    db_alias: str = "default",
    conninfo: str | None = None,
    setup: bool = True,
    pipeline: bool = False,
    memory_saver: InMemorySaver | None = None,
) -> Iterator[BaseCheckpointSaver]:
    """Yield a configured LangGraph checkpointer (``PostgresSaver`` or ``InMemorySaver``).

    Args:
        backend: ``"postgres"`` (durable production default), ``"memory"``
            (volatile :class:`InMemorySaver` for isolated tests), or ``"auto"``
            (uses PostgreSQL when configured, falling back to memory otherwise).
        db_alias: Django ``DATABASES`` alias used when ``conninfo`` is omitted.
        conninfo: Optional explicit PostgreSQL URI overriding Django ``DATABASES``.
        setup: When True and using ``PostgresSaver``, ensures checkpoint tables exist.
        pipeline: Forwarded to :meth:`PostgresSaver.from_conn_string`.
        memory_saver: Optional existing :class:`InMemorySaver` instance to reuse
            across multiple test turns when ``backend`` resolves to ``"memory"``.
    """

    resolved_backend = resolve_checkpointer_backend(backend, db_alias=db_alias)

    if resolved_backend == "memory":
        yield (
            memory_saver
            if memory_saver is not None
            else create_memory_checkpointer()
        )
        return

    resolved_conninfo = (
        conninfo.strip() if conninfo is not None else build_postgres_conninfo(db_alias)
    )
    if not resolved_conninfo:
        logger.error("Empty PostgreSQL connection string for checkpointer.")
        raise AgentContextError(DEFAULT_UNAVAILABLE_MESSAGE)

    with PostgresSaver.from_conn_string(
        resolved_conninfo, pipeline=pipeline
    ) as checkpointer:
        if setup:
            checkpointer.setup()
        yield checkpointer


def ensure_postgres_checkpointer_tables(
    *,
    db_alias: str = "default",
    conninfo: str | None = None,
) -> None:
    """Create LangGraph PostgreSQL checkpoint tables if they do not exist yet."""

    with open_checkpointer(
        backend="postgres",
        db_alias=db_alias,
        conninfo=conninfo,
        setup=True,
    ):
        pass
