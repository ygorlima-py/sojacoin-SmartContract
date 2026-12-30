"""Redis Streams publisher and async SSE reader for live agent run events.

Redis in ``docker-compose.yml`` runs with ``maxmemory 128mb`` and
``--maxmemory-policy noeviction``. Every stream write and cancel signal here
bounds memory with ``MAXLEN ~ AGENTS_STREAM_MAXLEN`` and refreshes an explicit
``EXPIRE`` TTL (``AGENTS_STREAM_TTL_SECONDS``) so Redis cannot exhaust memory
and block broker/cache writes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
import inspect
import json
import re
from typing import Any
from uuid import UUID

from django.conf import settings
from django.utils import timezone
import redis
import redis.asyncio as aioredis

from agents.conf import get_agent_runtime_config
from agents.exceptions import AgentValidationError

ALLOWED_STREAM_EVENTS: frozenset[str] = frozenset(
    {
        "status",
        "thinking",
        "tool_start",
        "tool_end",
        "token",
        "done",
        "error",
        "approval_required",
    }
)
TERMINAL_STREAM_EVENTS: frozenset[str] = frozenset(
    {
        "done",
        "error",
        "approval_required",
    }
)

_VALID_STREAM_ID_RE = re.compile(r"^\d+-\d+$")
_REDIS_URL_PREFIXES = ("redis://", "rediss://", "unix://")

TerminalCheckCallback = Callable[
    [],
    bool | dict[str, Any] | Awaitable[bool | dict[str, Any]],
]


@dataclass(frozen=True, slots=True)
class StreamEvent:
    """Decoded event entry read from a run's Redis Stream."""

    id: str
    event: str
    data: dict[str, Any]
    is_terminal: bool


def build_run_stream_key(run_id: UUID | str) -> str:
    """Return the Redis Stream key for an :class:`agents.models.AgentRun`."""

    return f"agent:run:{run_id}"


def build_run_cancel_key(run_id: UUID | str) -> str:
    """Return the ephemeral Redis key signaling cooperative cancellation."""

    return f"agent:cancel:{run_id}"


def resolve_stream_redis_url() -> str:
    """Resolve the Redis URL used by agent streams cleanly from Django settings."""

    explicit = str(getattr(settings, "AGENTS_REDIS_URL", "") or "").strip()
    if explicit:
        return explicit

    cache_cfg = getattr(settings, "CACHES", {}).get("default", {})
    cache_location = str(cache_cfg.get("LOCATION", "") or "").strip()
    if cache_location.startswith(_REDIS_URL_PREFIXES):
        return cache_location

    broker_url = str(getattr(settings, "CELERY_BROKER_URL", "") or "").strip()
    if broker_url.startswith(_REDIS_URL_PREFIXES):
        return broker_url

    return "redis://redis:6379/2"


def create_sync_redis_client(url: str | None = None) -> redis.Redis:
    """Create a synchronous ``redis.Redis`` client decoding UTF-8 text responses."""

    return redis.Redis.from_url(
        url or resolve_stream_redis_url(),
        decode_responses=True,
        socket_connect_timeout=5.0,
        socket_timeout=5.0,
    )


def create_async_redis_client(
    url: str | None = None,
    *,
    block_ms: int = 10000,
) -> aioredis.Redis:
    """Create an async ``redis.asyncio.Redis`` client safe for blocking ``XREAD``.

    Why: redis-py 8.x defaults to a 5s socket_timeout, which throws
    ``TimeoutError`` before a blocking ``XREAD`` returns. Setting
    ``socket_timeout`` well above ``block_ms`` prevents ASGI SSE crashes.
    """

    socket_timeout = max(30.0, (max(0, int(block_ms)) / 1000.0) + 15.0)
    return aioredis.Redis.from_url(
        url or resolve_stream_redis_url(),
        decode_responses=True,
        socket_connect_timeout=5.0,
        socket_timeout=socket_timeout,
        health_check_interval=30,
    )


def normalize_stream_cursor(last_event_id: str | None) -> str:
    """Validate an incoming SSE ``Last-Event-ID`` cursor safely for ``XREAD``.

    Returns ``"0-0"`` when omitted or malformed so page reloads and reconnects
    replay from the beginning instead of raising Redis stream ID errors.
    """

    if last_event_id is None:
        return "0-0"
    candidate = str(last_event_id).strip()
    if not candidate or candidate == "0":
        return "0-0"
    if _VALID_STREAM_ID_RE.match(candidate):
        return candidate
    return "0-0"


def is_terminal_stream_event(event_type: str, data: Mapping[str, Any]) -> bool:
    """Return True when an event marks the end of an SSE run stream."""

    normalized = (event_type or "").strip().lower()
    if normalized in TERMINAL_STREAM_EVENTS:
        return True
    if normalized == "status":
        stage = str(data.get("stage") or "").strip().lower()
        return stage in {"cancelled", "done", "failed"}
    return False


def _sanitize_sse_header_value(value: str) -> str:
    return str(value).replace("\r", "").replace("\n", "").strip()


def format_sse_event(
    *,
    event: str,
    data: Mapping[str, Any] | str,
    event_id: str | None = None,
) -> str:
    """Format a structured event as a spec-compliant Server-Sent Events frame."""

    safe_event = _sanitize_sse_header_value(event) or "message"
    payload = (
        data
        if isinstance(data, str)
        else json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    )
    lines: list[str] = []
    if event_id:
        safe_id = _sanitize_sse_header_value(event_id)
        if safe_id:
            lines.append(f"id: {safe_id}")
    lines.append(f"event: {safe_event}")
    for payload_line in payload.splitlines() or [""]:
        lines.append(f"data: {payload_line}")
    return "\n".join(lines) + "\n\n"


def _normalize_event_payload(
    run_id: UUID | str,
    event: Mapping[str, Any],
) -> tuple[str, dict[str, Any]]:
    if not isinstance(event, Mapping):
        raise AgentValidationError("Evento de stream inválido.")

    event_type = str(event.get("type") or "").strip().lower()
    if event_type not in ALLOWED_STREAM_EVENTS:
        raise AgentValidationError(
            f"Tipo de evento de stream não suportado: '{event_type}'."
        )

    payload = dict(event)
    payload["type"] = event_type
    payload.setdefault("run_id", str(run_id))
    payload.setdefault("ts", timezone.now().isoformat())
    return event_type, payload


class RunStreamPublisher:
    """Publishes structured agent run events to Redis Streams with ``noeviction`` bounds."""

    def __init__(
        self,
        run_id: UUID | str,
        *,
        client: Any | None = None,
        redis_url: str | None = None,
        maxlen: int | None = None,
        ttl_seconds: int | None = None,
    ) -> None:
        cfg = get_agent_runtime_config()
        self.run_id = str(run_id)
        self.stream_key = build_run_stream_key(self.run_id)
        self._owns_client = client is None
        self.client = (
            client if client is not None else create_sync_redis_client(redis_url)
        )
        self.maxlen = max(1, int(cfg.stream_maxlen if maxlen is None else maxlen))
        self.ttl_seconds = max(
            60, int(cfg.stream_ttl_seconds if ttl_seconds is None else ttl_seconds)
        )

    def publish(self, event: Mapping[str, Any]) -> str:
        """Append one event to the run stream while enforcing ``MAXLEN`` and ``EXPIRE``."""

        event_type, payload = _normalize_event_payload(self.run_id, event)
        fields = {
            "event": event_type,
            "data": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        }

        # Why: Docker Redis uses maxmemory 128mb with --maxmemory-policy noeviction;
        # capping stream length and refreshing EXPIRE on every XADD prevents OOM errors.
        with self.client.pipeline(transaction=True) as pipe:
            pipe.xadd(
                self.stream_key,
                fields,
                maxlen=self.maxlen,
                approximate=True,
            )
            pipe.expire(self.stream_key, self.ttl_seconds)
            results = pipe.execute()

        entry_id = results[0] if results else ""
        if isinstance(entry_id, bytes):
            return entry_id.decode("utf-8")
        return str(entry_id)

    def as_emitter(self) -> Callable[[dict[str, Any]], None]:
        """Return a callback compatible with :meth:`BaseAgent.stream`."""

        def _emit(event: dict[str, Any]) -> None:
            self.publish(event)

        return _emit

    def close(self) -> None:
        """Close the owned Redis client connection if created by this publisher."""

        if self._owns_client and hasattr(self.client, "close"):
            self.client.close()

    def __enter__(self) -> RunStreamPublisher:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()


def publish_run_event(
    run_id: UUID | str,
    event: Mapping[str, Any],
    *,
    client: Any | None = None,
    maxlen: int | None = None,
    ttl_seconds: int | None = None,
) -> str:
    """Convenience helper publishing a single event with ``MAXLEN`` and ``EXPIRE``."""

    with RunStreamPublisher(
        run_id,
        client=client,
        maxlen=maxlen,
        ttl_seconds=ttl_seconds,
    ) as publisher:
        return publisher.publish(event)


def publish_cancel_signal(
    run_id: UUID | str,
    *,
    client: Any | None = None,
    ttl_seconds: int | None = None,
) -> None:
    """Set a short-lived Redis cancellation flag so workers stop cooperatively."""

    cfg = get_agent_runtime_config()
    ttl = max(60, int(cfg.stream_ttl_seconds if ttl_seconds is None else ttl_seconds))
    owns_client = client is None
    active_client = client if client is not None else create_sync_redis_client()
    try:
        # Always expire cancel flags to respect Redis noeviction memory limits.
        active_client.set(build_run_cancel_key(run_id), "1", ex=ttl)
    finally:
        if owns_client and hasattr(active_client, "close"):
            active_client.close()


def is_cancel_signaled(
    run_id: UUID | str,
    *,
    client: Any | None = None,
) -> bool:
    """Check whether cooperative cancellation has been signaled in Redis."""

    owns_client = client is None
    active_client = client if client is not None else create_sync_redis_client()
    try:
        value = active_client.get(build_run_cancel_key(run_id))
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="ignore")
        return bool(value)
    finally:
        if owns_client and hasattr(active_client, "close"):
            active_client.close()


def _extract_stream_entries(
    raw_response: Any,
    stream_key: str,
) -> list[tuple[str, dict[str, Any]]]:
    """Normalize ``xread`` output across RESP2 lists, RESP3 dicts, and bytes keys."""

    if not raw_response:
        return []

    raw_entries: Any = None
    if isinstance(raw_response, Mapping):
        raw_entries = raw_response.get(stream_key)
        if raw_entries is None:
            raw_entries = raw_response.get(stream_key.encode("utf-8"))
    elif isinstance(raw_response, (list, tuple)):
        for item in raw_response:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                continue
            key_name, entries = item
            if isinstance(key_name, bytes):
                key_name = key_name.decode("utf-8", errors="ignore")
            if key_name == stream_key:
                raw_entries = entries
                break

    if not raw_entries:
        return []

    normalized: list[tuple[str, dict[str, Any]]] = []
    for entry_id, raw_fields in raw_entries:
        eid = entry_id.decode("utf-8") if isinstance(entry_id, bytes) else str(entry_id)
        decoded_fields: dict[str, Any] = {}
        if isinstance(raw_fields, Mapping):
            for k, v in raw_fields.items():
                dk = k.decode("utf-8") if isinstance(k, bytes) else str(k)
                dv = v.decode("utf-8") if isinstance(v, bytes) else v
                decoded_fields[dk] = dv
        normalized.append((eid, decoded_fields))
    return normalized


def _decode_stream_event(entry_id: str, fields: Mapping[str, Any]) -> StreamEvent:
    raw_data = fields.get("data")
    data: dict[str, Any] = {}
    if isinstance(raw_data, Mapping):
        data = dict(raw_data)
    elif isinstance(raw_data, str) and raw_data:
        try:
            parsed = json.loads(raw_data)
            if isinstance(parsed, dict):
                data = parsed
        except json.JSONDecodeError:
            data = {"raw": raw_data}

    event_name = str(fields.get("event") or data.get("type") or "status").strip().lower()
    data.setdefault("type", event_name)
    return StreamEvent(
        id=entry_id,
        event=event_name,
        data=data,
        is_terminal=is_terminal_stream_event(event_name, data),
    )


async def _resolve_terminal_state(
    callback: TerminalCheckCallback | None,
) -> tuple[bool, dict[str, Any] | None]:
    if callback is None:
        return False, None
    result = callback()
    if inspect.isawaitable(result):
        result = await result
    if isinstance(result, dict):
        return True, result
    return bool(result), None


async def _iter_run_stream_frames(
    run_id: UUID | str,
    *,
    last_event_id: str | None = None,
    client: Any | None = None,
    redis_url: str | None = None,
    batch_size: int = 50,
    block_ms: int = 10000,
    max_idle_polls: int = 120,
    check_terminal: TerminalCheckCallback | None = None,
    include_keepalives: bool = False,
) -> AsyncIterator[StreamEvent | None]:
    stream_key = build_run_stream_key(run_id)
    cursor = normalize_stream_cursor(last_event_id)
    owns_client = client is None
    active_client = (
        client
        if client is not None
        else create_async_redis_client(redis_url, block_ms=block_ms)
    )
    saw_terminal = False
    idle_polls = 0

    try:
        while True:
            try:
                raw = await active_client.xread(
                    streams={stream_key: cursor},
                    count=max(1, int(batch_size)),
                    block=max(0, int(block_ms)),
                )
            except (redis.exceptions.TimeoutError, TimeoutError):
                # Treat transient read timeouts as idle polls so keepalives and
                # DB terminal checks still run cleanly without crashing ASGI.
                raw = []
            entries = _extract_stream_entries(raw, stream_key)
            if entries:
                idle_polls = 0
                for entry_id, fields in entries:
                    cursor = entry_id
                    stream_event = _decode_stream_event(entry_id, fields)
                    yield stream_event
                    if stream_event.is_terminal:
                        saw_terminal = True
                        return
                continue

            # Drain any last-millisecond entries before declaring the stream terminal.
            is_terminal, fallback_event = await _resolve_terminal_state(check_terminal)
            if is_terminal:
                drain_raw = await active_client.xread(
                    streams={stream_key: cursor},
                    count=max(1, int(batch_size)),
                    block=None,
                )
                for entry_id, fields in _extract_stream_entries(drain_raw, stream_key):
                    cursor = entry_id
                    stream_event = _decode_stream_event(entry_id, fields)
                    yield stream_event
                    if stream_event.is_terminal:
                        saw_terminal = True
                        return

                if not saw_terminal and fallback_event:
                    event_type, payload = _normalize_event_payload(
                        run_id, fallback_event
                    )
                    yield StreamEvent(
                        id=cursor if cursor != "0-0" else "",
                        event=event_type,
                        data=payload,
                        is_terminal=is_terminal_stream_event(event_type, payload),
                    )
                return

            idle_polls += 1
            if idle_polls >= max(1, int(max_idle_polls)):
                return

            if include_keepalives:
                yield None
    finally:
        if owns_client and hasattr(active_client, "aclose"):
            await active_client.aclose()


async def iter_run_stream_events(
    run_id: UUID | str,
    *,
    last_event_id: str | None = None,
    client: Any | None = None,
    redis_url: str | None = None,
    batch_size: int = 50,
    block_ms: int = 10000,
    max_idle_polls: int = 120,
    check_terminal: TerminalCheckCallback | None = None,
) -> AsyncIterator[StreamEvent]:
    """Yield decoded :class:`StreamEvent` records from ``Last-Event-ID`` until terminal."""

    async for item in _iter_run_stream_frames(
        run_id,
        last_event_id=last_event_id,
        client=client,
        redis_url=redis_url,
        batch_size=batch_size,
        block_ms=block_ms,
        max_idle_polls=max_idle_polls,
        check_terminal=check_terminal,
        include_keepalives=False,
    ):
        if item is not None:
            yield item


async def async_stream_sse_events(
    run_id: UUID | str,
    *,
    last_event_id: str | None = None,
    client: Any | None = None,
    redis_url: str | None = None,
    batch_size: int = 50,
    block_ms: int = 10000,
    max_idle_polls: int = 120,
    check_terminal: TerminalCheckCallback | None = None,
) -> AsyncIterator[str]:
    """Yield formatted SSE text frames (with keepalives) for an async HTTP response."""

    async for item in _iter_run_stream_frames(
        run_id,
        last_event_id=last_event_id,
        client=client,
        redis_url=redis_url,
        batch_size=batch_size,
        block_ms=block_ms,
        max_idle_polls=max_idle_polls,
        check_terminal=check_terminal,
        include_keepalives=True,
    ):
        if item is None:
            yield ": keepalive\n\n"
            continue
        yield format_sse_event(
            event=item.event,
            data=item.data,
            event_id=item.id or None,
        )
