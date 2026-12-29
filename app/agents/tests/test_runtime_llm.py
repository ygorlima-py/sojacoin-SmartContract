"""Tests for OpenRouter LLM client and LangGraph checkpointer factories."""

from __future__ import annotations

from typing import TypedDict
from unittest.mock import patch
import uuid

from django.conf import settings as django_settings
from django.test import SimpleTestCase, TestCase, override_settings
from langchain_openrouter import ChatOpenRouter
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph

from agents.exceptions import AgentContextError, sanitize_user_error_message
from agents.runtime.llm import (
    _GranularTimeoutHTTPClient,
    build_chat_model,
    build_fallback_chat_model,
    build_model_fallback_list,
    build_postgres_conninfo,
    build_provider_config,
    build_reasoning_config,
    create_memory_checkpointer,
    is_postgres_configured,
    open_checkpointer,
    resolve_checkpointer_backend,
)


class _CounterState(TypedDict):
    count: int


def _build_counter_graph(checkpointer):
    def increment(state: _CounterState) -> _CounterState:
        return {"count": state.get("count", 0) + 1}

    builder = StateGraph(_CounterState)
    builder.add_node("increment", increment)
    builder.add_edge(START, "increment")
    builder.add_edge("increment", END)
    return builder.compile(checkpointer=checkpointer)


class OpenRouterClientTests(SimpleTestCase):
    """Verify ChatOpenRouter client configuration and missing-credential guards."""

    @override_settings(
        OPENROUTER_API_KEY="sk-or-test-key",
        OPENROUTER_CHAT_MODEL="deepseek/deepseek-chat",
        AGENTS_REQUEST_TIMEOUT_SECONDS=25.0,
        AGENTS_REASONING_EFFORT="low",
        AGENTS_REASONING_EXCLUDE=True,
    )
    def test_build_chat_model_reads_django_settings(self) -> None:
        llm = build_chat_model(
            temperature=0.0,
            max_tokens=1024,
            reasoning={"effort": "low"},
        )

        self.assertIsInstance(llm, ChatOpenRouter)
        self.assertEqual(llm.model_name, "deepseek/deepseek-chat")
        self.assertEqual(llm.openrouter_api_key.get_secret_value(), "sk-or-test-key")
        self.assertEqual(llm.temperature, 0.0)
        self.assertEqual(llm.max_tokens, 1024)
        self.assertTrue(llm.streaming)
        self.assertEqual(llm.reasoning, {"effort": "low"})
        # Default AGENTS_REQUEST_TIMEOUT_SECONDS (25.0s -> 25000ms) and max_retries=0
        self.assertEqual(llm.request_timeout, 25000)
        self.assertEqual(llm.max_retries, 0)

        llm_custom = build_chat_model(request_timeout=60.0)
        self.assertEqual(llm_custom.request_timeout, 60000)
        self.assertEqual(llm_custom.reasoning, {"effort": "low", "exclude": True})

    @override_settings(
        AGENTS_REASONING_EFFORT="none",
        AGENTS_REASONING_EXCLUDE=True,
    )
    def test_build_reasoning_config_supports_disabled_and_fallback_guard(self) -> None:
        self.assertEqual(
            build_reasoning_config(),
            {"enabled": False, "exclude": True},
        )
        self.assertEqual(
            build_reasoning_config("invalid-tier", exclude=False),
            {"effort": "low", "exclude": False},
        )

    @override_settings(
        OPENROUTER_API_KEY="sk-or-test-key",
        OPENROUTER_CHAT_MODEL="deepseek/deepseek-v4.1-flash",
        OPENROUTER_CHAT_FALLBACK_MODEL="google/gemini-2.5-flash-lite",
    )
    def test_build_fallback_chat_model_only_when_distinct_and_configured(self) -> None:
        fb = build_fallback_chat_model()
        self.assertIsInstance(fb, ChatOpenRouter)
        self.assertEqual(fb.model_name, "google/gemini-2.5-flash-lite")
        self.assertEqual(fb.max_retries, 0)
        self.assertEqual(fb.reasoning, {"enabled": False, "exclude": True})

        fb_custom = build_fallback_chat_model(reasoning={"effort": "low", "exclude": True})
        self.assertIsNotNone(fb_custom)
        assert fb_custom is not None
        self.assertEqual(fb_custom.reasoning, {"effort": "low", "exclude": True})

        with override_settings(OPENROUTER_CHAT_FALLBACK_MODEL="deepseek/deepseek-v4.1-flash"):
            self.assertIsNone(build_fallback_chat_model())

        with override_settings(OPENROUTER_CHAT_FALLBACK_MODEL=""):
            self.assertIsNone(build_fallback_chat_model())

    @override_settings(
        AGENTS_OPENROUTER_PROVIDER_ORDER="",
        AGENTS_OPENROUTER_PROVIDER_IGNORE="",
        AGENTS_OPENROUTER_PROVIDER_SORT="",
        AGENTS_OPENROUTER_ALLOW_FALLBACKS=True,
    )
    def test_build_provider_config_defaults_and_csv_parsing(self) -> None:
        self.assertIsNone(build_provider_config())

        with override_settings(
            AGENTS_OPENROUTER_PROVIDER_ORDER=" deepinfra/fp8, inference-net/fp8 , deepinfra/fp8, alibaba ",
            AGENTS_OPENROUTER_PROVIDER_IGNORE="relace/fp8, wafer/us",
            AGENTS_OPENROUTER_PROVIDER_SORT="latency",
            AGENTS_OPENROUTER_ALLOW_FALLBACKS=True,
        ):
            self.assertEqual(
                build_provider_config(),
                {
                    "order": ["deepinfra/fp8", "inference-net/fp8", "alibaba"],
                    "ignore": ["relace/fp8", "wafer/us"],
                    "sort": "latency",
                    "allow_fallbacks": True,
                },
            )

        with override_settings(
            AGENTS_OPENROUTER_PROVIDER_SORT="invalid-sort",
            AGENTS_OPENROUTER_ALLOW_FALLBACKS=False,
        ):
            self.assertEqual(
                build_provider_config(),
                {"allow_fallbacks": False},
            )

        with override_settings(
            AGENTS_OPENROUTER_PROVIDER_ORDER=["alibaba", "deepinfra/fp8"],
            AGENTS_OPENROUTER_ALLOW_FALLBACKS=True,
        ):
            self.assertEqual(
                build_provider_config(),
                {
                    "order": ["alibaba", "deepinfra/fp8"],
                    "allow_fallbacks": True,
                },
            )

    @override_settings(
        OPENROUTER_API_KEY="sk-or-test-key",
        OPENROUTER_CHAT_MODEL="deepseek/deepseek-v4.1-flash",
        OPENROUTER_CHAT_FALLBACK_MODEL="google/gemini-2.5-flash-lite",
        AGENTS_OPENROUTER_NATIVE_MODEL_FALLBACK=True,
    )
    def test_build_model_fallback_list(self) -> None:
        self.assertEqual(
            build_model_fallback_list("deepseek/deepseek-v4.1-flash"),
            ["deepseek/deepseek-v4.1-flash", "google/gemini-2.5-flash-lite"],
        )
        self.assertIsNone(build_model_fallback_list("google/gemini-2.5-flash-lite"))
        self.assertIsNone(
            build_model_fallback_list("deepseek/deepseek-v4.1-flash", enabled=False)
        )
        with override_settings(AGENTS_OPENROUTER_NATIVE_MODEL_FALLBACK=False):
            self.assertIsNone(build_model_fallback_list("deepseek/deepseek-v4.1-flash"))

    @override_settings(
        OPENROUTER_API_KEY="sk-or-test-key",
        OPENROUTER_CHAT_MODEL="deepseek/deepseek-v4.1-flash",
        OPENROUTER_CHAT_FALLBACK_MODEL="google/gemini-2.5-flash-lite",
        AGENTS_OPENROUTER_PROVIDER_ORDER="deepinfra/fp8,inference-net/fp8,alibaba",
        AGENTS_OPENROUTER_PROVIDER_IGNORE="relace/fp8",
        AGENTS_OPENROUTER_PROVIDER_SORT="",
        AGENTS_OPENROUTER_ALLOW_FALLBACKS=True,
        AGENTS_OPENROUTER_NATIVE_MODEL_FALLBACK=True,
    )
    def test_provider_routing_and_native_fallback_scoped_to_primary_model(self) -> None:
        primary = build_chat_model()
        expected_provider = {
            "order": ["deepinfra/fp8", "inference-net/fp8", "alibaba"],
            "ignore": ["relace/fp8"],
            "allow_fallbacks": True,
        }
        self.assertEqual(primary.openrouter_provider, expected_provider)
        self.assertEqual(
            primary.model_kwargs,
            {"models": ["deepseek/deepseek-v4.1-flash", "google/gemini-2.5-flash-lite"]},
        )
        params = primary._default_params
        self.assertEqual(params["provider"], expected_provider)
        self.assertEqual(
            params["models"],
            ["deepseek/deepseek-v4.1-flash", "google/gemini-2.5-flash-lite"],
        )

        # Fallback model belongs to a different family and must not inherit primary routing.
        fb = build_fallback_chat_model()
        self.assertIsNotNone(fb)
        assert fb is not None
        self.assertIsNone(fb.openrouter_provider)
        self.assertEqual(fb.model_kwargs, {})

        # Explicit model override also avoids inheriting primary provider routing.
        other = build_chat_model(model="openai/gpt-4o-mini")
        self.assertIsNone(other.openrouter_provider)
        self.assertEqual(other.model_kwargs, {})

        # Explicit override arguments work for any model.
        custom = build_chat_model(
            model="openai/gpt-4o-mini",
            provider={"order": ["openai"], "allow_fallbacks": False},
            fallback_models=["openai/gpt-4o-mini", "google/gemini-2.5-flash-lite"],
        )
        self.assertEqual(
            custom.openrouter_provider,
            {"order": ["openai"], "allow_fallbacks": False},
        )
        self.assertEqual(
            custom.model_kwargs,
            {"models": ["openai/gpt-4o-mini", "google/gemini-2.5-flash-lite"]},
        )

    @override_settings(
        OPENROUTER_API_KEY="sk-or-test-key",
        OPENROUTER_CHAT_MODEL="deepseek/deepseek-v4.1-flash",
        AGENTS_CONNECT_TIMEOUT_SECONDS=6.0,
        AGENTS_READ_TIMEOUT_SECONDS=14.0,
    )
    def test_build_chat_model_attaches_granular_connect_and_read_timeouts(self) -> None:
        llm = build_chat_model()
        http_client = llm.client.sdk_configuration.client
        self.assertIsInstance(http_client, _GranularTimeoutHTTPClient)
        self.assertEqual(http_client._granular_timeout.connect, 6.0)
        self.assertEqual(http_client._granular_timeout.read, 14.0)
        self.assertEqual(http_client._granular_timeout.write, 6.0)
        self.assertEqual(http_client._granular_timeout.pool, 6.0)

        custom_llm = build_chat_model(request_timeout=60.0)
        custom_http = custom_llm.client.sdk_configuration.client
        self.assertIsInstance(custom_http, _GranularTimeoutHTTPClient)
        self.assertEqual(custom_http._granular_timeout.connect, 6.0)
        self.assertEqual(custom_http._granular_timeout.read, 60.0)

    def test_sanitize_user_error_message_hides_provider_hosts(self) -> None:
        for leak in (
            "Timeout on DeepInfra upstream",
            "Alibaba returned 502",
            "inference-net connection reset",
            "Wafer stream stalled",
        ):
            sanitized = sanitize_user_error_message(leak)
            self.assertNotIn("deepinfra", sanitized.lower())
            self.assertNotIn("alibaba", sanitized.lower())
            self.assertNotIn("inference-net", sanitized.lower())
            self.assertNotIn("wafer", sanitized.lower())

    @override_settings(
        OPENROUTER_API_KEY="sk-or-default",
        OPENROUTER_CHAT_MODEL="google/gemini-2.5-flash",
    )
    def test_build_chat_model_allows_explicit_overrides(self) -> None:
        llm = build_chat_model(
            api_key="sk-or-override",
            model="deepseek/deepseek-r1",
            streaming=False,
        )

        self.assertEqual(llm.model_name, "deepseek/deepseek-r1")
        self.assertEqual(llm.openrouter_api_key.get_secret_value(), "sk-or-override")
        self.assertFalse(llm.streaming)

    @override_settings(OPENROUTER_API_KEY="", OPENROUTER_CHAT_MODEL="deepseek/deepseek-chat")
    def test_build_chat_model_requires_api_key(self) -> None:
        with self.assertRaises(AgentContextError):
            build_chat_model()

    @override_settings(OPENROUTER_API_KEY="sk-or-test", OPENROUTER_CHAT_MODEL="")
    def test_build_chat_model_requires_chat_model(self) -> None:
        with self.assertRaises(AgentContextError):
            build_chat_model()


class MemoryCheckpointerTests(SimpleTestCase):
    """Verify InMemorySaver backend and StateGraph persistence for unit tests."""

    def test_open_checkpointer_memory_persists_state_across_invocations(self) -> None:
        saver = create_memory_checkpointer()
        self.assertIsInstance(saver, InMemorySaver)

        thread_config = {"configurable": {"thread_id": f"mem-{uuid.uuid4().hex}"}}

        with open_checkpointer(backend="memory", memory_saver=saver) as checkpointer:
            self.assertIs(checkpointer, saver)
            graph = _build_counter_graph(checkpointer)
            first = graph.invoke({"count": 0}, config=thread_config)
            self.assertEqual(first["count"], 1)

        # Reopening with the same InMemorySaver preserves thread state across turns.
        with open_checkpointer(backend="memory", memory_saver=saver) as checkpointer:
            graph = _build_counter_graph(checkpointer)
            snapshot = graph.get_state(thread_config)
            self.assertEqual(snapshot.values["count"], 1)
            second = graph.invoke(snapshot.values, config=thread_config)
            self.assertEqual(second["count"], 2)

    def test_auto_backend_falls_back_to_memory_outside_postgres(self) -> None:
        sqlite_cfg = {
            "default": {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": "test.sqlite3",
            }
        }
        with patch.dict(django_settings.DATABASES, sqlite_cfg, clear=True):
            self.assertFalse(is_postgres_configured())
            self.assertEqual(resolve_checkpointer_backend("auto"), "memory")
            with self.assertRaises(AgentContextError):
                build_postgres_conninfo()
            with open_checkpointer(backend="auto") as checkpointer:
                self.assertIsInstance(checkpointer, InMemorySaver)

    def test_invalid_backend_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            resolve_checkpointer_backend("sqlite")  # type: ignore[arg-type]


class PostgresCheckpointerTests(TestCase):
    """Verify PostgresSaver conninfo construction and round-trip checkpointing."""

    def test_build_postgres_conninfo_encodes_credentials_and_options(self) -> None:
        pg_cfg = {
            "default": {
                "ENGINE": "django.contrib.gis.db.backends.postgis",
                "NAME": "sojacoin",
                "USER": "soja@user",
                "PASSWORD": "p@ss:word/1",
                "HOST": "db",
                "PORT": 5432,
                "OPTIONS": {"sslmode": "require"},
            }
        }
        with patch.dict(django_settings.DATABASES, pg_cfg, clear=True):
            uri = build_postgres_conninfo()
            self.assertEqual(
                uri,
                "postgresql://soja%40user:p%40ss%3Aword%2F1@db:5432/sojacoin?sslmode=require",
            )
            self.assertEqual(resolve_checkpointer_backend("auto"), "postgres")

    def test_open_checkpointer_postgres_roundtrip_when_configured(self) -> None:
        if not is_postgres_configured():
            self.skipTest("PostgreSQL is not configured in this test environment.")

        thread_id = f"pg-test-{uuid.uuid4().hex}"
        thread_config = {"configurable": {"thread_id": thread_id}}

        with open_checkpointer(backend="postgres", setup=True) as checkpointer:
            self.assertIsInstance(checkpointer, PostgresSaver)
            graph = _build_counter_graph(checkpointer)
            first = graph.invoke({"count": 0}, config=thread_config)
            self.assertEqual(first["count"], 1)

        # Open a brand-new connection/saver to confirm durable persistence in PostgreSQL.
        with open_checkpointer(backend="postgres", setup=False) as checkpointer:
            graph = _build_counter_graph(checkpointer)
            snapshot = graph.get_state(thread_config)
            self.assertEqual(snapshot.values["count"], 1)
            checkpointer.delete_thread(thread_id)
