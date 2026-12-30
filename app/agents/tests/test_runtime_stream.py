"""Tests for Redis Streams publisher, ``noeviction`` bounds, and async SSE replay."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any
import unittest
from uuid import uuid4

from django.test import SimpleTestCase, override_settings

from agents.exceptions import AgentValidationError
from agents.runtime.stream import (
    RunStreamPublisher,
    async_stream_sse_events,
    build_run_cancel_key,
    build_run_stream_key,
    create_sync_redis_client,
    format_sse_event,
    is_cancel_signaled,
    iter_run_stream_events,
    normalize_stream_cursor,
    publish_cancel_signal,
    publish_run_event,
    resolve_stream_redis_url,
)


class _FakePipeline:
    """In-memory transactional stand-in recording ``xadd`` and ``expire`` calls."""

    def __init__(self, backend: _FakeRedisBackend) -> None:
        self._backend = backend
        self._ops: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def __enter__(self) -> _FakePipeline:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        return None

    def xadd(self, *args: Any, **kwargs: Any) -> _FakePipeline:
        self._ops.append(("xadd", args, kwargs))
        return self

    def expire(self, *args: Any, **kwargs: Any) -> _FakePipeline:
        self._ops.append(("expire", args, kwargs))
        return self

    def execute(self) -> list[Any]:
        results: list[Any] = []
        for op_name, args, kwargs in self._ops:
            if op_name == "xadd":
                results.append(self._backend.xadd(*args, **kwargs))
            elif op_name == "expire":
                results.append(self._backend.expire(*args, **kwargs))
        self._ops.clear()
        return results


class _FakeRedisBackend:
    """In-memory Redis client implementing sync pipeline + async ``xread`` for tests."""

    def __init__(self) -> None:
        self.streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.ttls: dict[str, int] = {}
        self.kv: dict[str, tuple[str, int | None]] = {}
        self.xadd_calls: list[dict[str, Any]] = []
        self._seq = 0

    def pipeline(self, transaction: bool = True) -> _FakePipeline:
        return _FakePipeline(self)

    def xadd(
        self,
        name: str,
        fields: Mapping[str, str],
        *,
        id: str = "*",
        maxlen: int | None = None,
        approximate: bool = True,
    ) -> str:
        self._seq += 1
        entry_id = f"1735460000000-{self._seq}" if id == "*" else id
        entries = self.streams.setdefault(name, [])
        entries.append((entry_id, dict(fields)))
        if maxlen is not None and len(entries) > maxlen:
            del entries[: len(entries) - maxlen]
        self.xadd_calls.append(
            {
                "name": name,
                "maxlen": maxlen,
                "approximate": approximate,
                "entry_id": entry_id,
            }
        )
        return entry_id

    def expire(self, name: str, seconds: int) -> bool:
        self.ttls[name] = seconds
        return True

    def set(self, name: str, value: str, *, ex: int | None = None) -> bool:
        self.kv[name] = (value, ex)
        return True

    def get(self, name: str) -> str | None:
        entry = self.kv.get(name)
        return entry[0] if entry else None

    async def xread(
        self,
        streams: Mapping[str, str],
        count: int | None = None,
        block: int | None = None,
    ) -> list[list[Any]]:
        del block
        response: list[list[Any]] = []
        for stream_key, cursor in streams.items():
            entries = self.streams.get(stream_key, [])
            cursor_seq = self._parse_seq(cursor)
            matched = [
                (eid, fields)
                for eid, fields in entries
                if self._parse_seq(eid) > cursor_seq
            ]
            if count is not None:
                matched = matched[:count]
            if matched:
                response.append([stream_key, matched])
        return response

    @staticmethod
    def _parse_seq(entry_id: str) -> tuple[int, int]:
        if entry_id in {"", "0", "0-0"}:
            return (0, 0)
        left, right = entry_id.split("-", 1)
        return (int(left), int(right))


def _redis_is_reachable() -> bool:
    try:
        client = create_sync_redis_client()
        try:
            return bool(client.ping())
        finally:
            client.close()
    except Exception:
        return False


class RedisStreamUnitTests(SimpleTestCase):
    """Verify bounded publishing, Last-Event-ID replay, SSE formatting, and cancel keys."""

    def test_resolve_stream_redis_url_prefers_agents_setting(self) -> None:
        with override_settings(AGENTS_REDIS_URL="redis://localhost:6399/5"):
            self.assertEqual(resolve_stream_redis_url(), "redis://localhost:6399/5")

    def test_normalize_stream_cursor_and_sse_formatting(self) -> None:
        self.assertEqual(normalize_stream_cursor(None), "0-0")
        self.assertEqual(normalize_stream_cursor(""), "0-0")
        self.assertEqual(normalize_stream_cursor("0"), "0-0")
        self.assertEqual(normalize_stream_cursor("$"), "0-0")
        self.assertEqual(normalize_stream_cursor("invalid-id"), "0-0")
        self.assertEqual(normalize_stream_cursor("1735460000000-4"), "1735460000000-4")

        frame = format_sse_event(
            event="token\r\nInjected: bad",
            event_id="1735460000000-4\n",
            data={"type": "token", "content": "Olá\nmundo"},
        )
        self.assertTrue(frame.startswith("id: 1735460000000-4\n"))
        self.assertIn("event: tokenInjected: bad\n", frame)
        self.assertTrue(frame.endswith("\n\n"))

    @override_settings(AGENTS_STREAM_MAXLEN=250, AGENTS_STREAM_TTL_SECONDS=900)
    def test_publisher_enforces_maxlen_and_expire_on_every_xadd(self) -> None:
        run_id = uuid4()
        backend = _FakeRedisBackend()

        with RunStreamPublisher(run_id, client=backend) as pub:
            emit = pub.as_emitter()
            emit({"type": "status", "stage": "running"})
            emit({"type": "tool_start", "tool": "get_dashboard_summary", "call_id": "c1"})
            emit({"type": "tool_end", "tool": "get_dashboard_summary", "call_id": "c1"})
            emit({"type": "token", "content": "Carteira com 3 contratos."})
            emit({"type": "done", "content": "Carteira com 3 contratos."})

        stream_key = build_run_stream_key(run_id)
        self.assertEqual(len(backend.streams[stream_key]), 5)
        self.assertEqual(backend.ttls[stream_key], 900)
        self.assertTrue(all(call["maxlen"] == 250 for call in backend.xadd_calls))
        self.assertTrue(all(call["approximate"] is True for call in backend.xadd_calls))

        with self.assertRaises(AgentValidationError):
            publish_run_event(run_id, {"type": "unsupported_event"}, client=backend)

    def test_async_reader_replays_from_last_event_id_and_stops_on_terminal(self) -> None:
        run_id = uuid4()
        backend = _FakeRedisBackend()

        id1 = publish_run_event(run_id, {"type": "status", "stage": "running"}, client=backend)
        id2 = publish_run_event(run_id, {"type": "token", "content": "Parte 1 "}, client=backend)
        id3 = publish_run_event(run_id, {"type": "token", "content": "Parte 2"}, client=backend)
        id4 = publish_run_event(run_id, {"type": "done", "content": "Parte 1 Parte 2"}, client=backend)

        async def _collect(cursor: str | None) -> list[Any]:
            return [
                ev
                async for ev in iter_run_stream_events(
                    run_id,
                    last_event_id=cursor,
                    client=backend,
                    block_ms=1,
                    max_idle_polls=2,
                )
            ]

        all_events = asyncio.run(_collect(None))
        self.assertEqual([ev.id for ev in all_events], [id1, id2, id3, id4])
        self.assertFalse(all_events[0].is_terminal)
        self.assertTrue(all_events[-1].is_terminal)

        replayed_after_id2 = asyncio.run(_collect(id2))
        self.assertEqual([ev.id for ev in replayed_after_id2], [id3, id4])
        self.assertEqual(replayed_after_id2[0].data["content"], "Parte 2")

    def test_async_sse_emits_keepalive_and_handles_terminal_db_fallback(self) -> None:
        run_id = uuid4()
        backend = _FakeRedisBackend()
        checks = 0

        def _check_terminal() -> bool | dict[str, Any]:
            nonlocal checks
            checks += 1
            if checks == 1:
                return False
            return {"type": "status", "stage": "cancelled"}

        async def _collect_frames() -> list[str]:
            return [
                frame
                async for frame in async_stream_sse_events(
                    run_id,
                    client=backend,
                    block_ms=1,
                    max_idle_polls=5,
                    check_terminal=_check_terminal,
                )
            ]

        frames = asyncio.run(_collect_frames())
        self.assertEqual(frames[0], ": keepalive\n\n")
        self.assertIn("event: status\n", frames[1])
        self.assertIn('"stage":"cancelled"', frames[1])
        self.assertEqual(len(frames), 2)

    @override_settings(AGENTS_STREAM_TTL_SECONDS=600)
    def test_cancel_signal_uses_ttl(self) -> None:
        run_id = uuid4()
        backend = _FakeRedisBackend()

        self.assertFalse(is_cancel_signaled(run_id, client=backend))
        publish_cancel_signal(run_id, client=backend)
        self.assertTrue(is_cancel_signaled(run_id, client=backend))
        self.assertEqual(backend.kv[build_run_cancel_key(run_id)], ("1", 600))

    def test_async_client_sets_socket_timeout_above_block_ms(self) -> None:
        from agents.runtime.stream import create_async_redis_client

        client = create_async_redis_client("redis://localhost:6379/2", block_ms=10000)
        kwargs = client.connection_pool.connection_kwargs
        self.assertGreater(kwargs["socket_timeout"], 10.0)
        self.assertEqual(kwargs["socket_connect_timeout"], 5.0)
        asyncio.run(client.aclose())

    def test_async_sse_handles_transient_redis_timeout_without_crashing(self) -> None:
        import redis

        class _TimeoutOnceClient:
            def __init__(self) -> None:
                self.calls = 0

            async def xread(self, *, streams, count, block):  # noqa: ARG002
                self.calls += 1
                raise redis.exceptions.TimeoutError("Timeout reading from redis:6379")

        run_id = uuid4()
        client = _TimeoutOnceClient()

        async def _collect() -> list[str]:
            return [
                frame
                async for frame in async_stream_sse_events(
                    run_id,
                    client=client,
                    block_ms=50,
                    max_idle_polls=2,
                )
            ]

        frames = asyncio.run(_collect())
        self.assertEqual(frames, [": keepalive\n\n"])
        self.assertEqual(client.calls, 2)


class LiveRedisStreamsIntegrationTests(SimpleTestCase):
    """Verify real Redis Streams MAXLEN/EXPIRE enforcement and async Last-Event-ID replay."""

    @unittest.skipUnless(_redis_is_reachable(), "Redis server unavailable")
    def test_real_redis_stream_sets_ttl_caps_maxlen_and_replays_events(self) -> None:
        run_id = uuid4()
        stream_key = build_run_stream_key(run_id)
        sync_client = create_sync_redis_client()

        try:
            with RunStreamPublisher(
                run_id,
                client=sync_client,
                maxlen=10,
                ttl_seconds=120,
            ) as pub:
                id1 = pub.publish({"type": "status", "stage": "running"})
                id2 = pub.publish({"type": "token", "content": "Olá "})
                id3 = pub.publish({"type": "approval_required", "action": "create_cpr"})

            ttl = sync_client.ttl(stream_key)
            self.assertGreater(ttl, 0)
            self.assertLessEqual(ttl, 120)

            async def _read_after_first() -> list[str]:
                return [
                    frame
                    async for frame in async_stream_sse_events(
                        run_id,
                        last_event_id=id1,
                        block_ms=50,
                        max_idle_polls=2,
                    )
                ]

            frames = asyncio.run(_read_after_first())
            self.assertEqual(len(frames), 2)
            self.assertIn(f"id: {id2}\n", frames[0])
            self.assertIn("event: token\n", frames[0])
            self.assertIn(f"id: {id3}\n", frames[1])
            self.assertIn("event: approval_required\n", frames[1])
        finally:
            sync_client.delete(stream_key)
            sync_client.close()
