"""Tests for initial configuration, Django registration, and runtime settings of ``agents``."""

from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.contrib.staticfiles.handlers import ASGIStaticFilesHandler
from django.core.handlers.asgi import ASGIHandler
from django.test import SimpleTestCase, override_settings
from django.urls import include, path

from agents.apps import AgentsConfig
from agents.conf import get_agent_runtime_config
from config.asgi import build_asgi_application


class AgentsInitialConfigurationTests(SimpleTestCase):
    """Verify the agents Django app is registered and runtime defaults are valid."""

    def test_app_config_is_registered(self) -> None:
        config = apps.get_app_config("agents")
        self.assertIsInstance(config, AgentsConfig)
        self.assertEqual(config.name, "agents")

    def test_root_urlconf_mounts_agents_namespace(self) -> None:
        from django.conf import settings

        urlconf = __import__(settings.ROOT_URLCONF, fromlist=["urlpatterns"])
        agent_patterns = [
            pattern
            for pattern in urlconf.urlpatterns
            if getattr(pattern, "app_name", None) == "agents"
        ]
        self.assertEqual(len(agent_patterns), 1)
        self.assertEqual(str(agent_patterns[0].pattern), "agents/")
        self.assertIsNotNone(include("agents.urls"))
        self.assertIsNotNone(path)

    def test_default_runtime_config_matches_baseline_invariants(self) -> None:
        # Patch with an empty namespace so local .env overrides (e.g.
        # AGENTS_SUMMARY_TRIGGER_TOKENS=120000) do not leak into fallback tests.
        with patch("agents.conf.settings", SimpleNamespace()):
            cfg = get_agent_runtime_config()

        self.assertEqual(cfg.api_key, "")
        self.assertEqual(cfg.chat_model, "")
        self.assertEqual(cfg.celery_queue, "ai")
        self.assertEqual(cfg.max_steps, 12)
        self.assertEqual(cfg.tool_default_limit, 10)
        self.assertEqual(cfg.tool_max_limit, 20)
        self.assertEqual(cfg.summary_trigger_tokens, 300000)
        self.assertEqual(cfg.summary_target_tokens, 25000)
        self.assertEqual(cfg.stream_maxlen, 1000)
        self.assertEqual(cfg.stream_ttl_seconds, 1800)
        self.assertFalse(cfg.is_llm_configured)

    @override_settings(
        OPENROUTER_API_KEY="sk-or-test",
        OPENROUTER_CHAT_MODEL="google/gemini-2.5-pro",
        AGENTS_CELERY_QUEUE="custom-ai",
        AGENTS_TOOL_DEFAULT_LIMIT=50,
        AGENTS_TOOL_MAX_LIMIT=20,
        AGENTS_SUMMARY_TRIGGER_TOKENS=10000,
        AGENTS_SUMMARY_TARGET_TOKENS=25000,
    )
    def test_runtime_config_clamps_bounds_and_detects_llm_readiness(self) -> None:
        cfg = get_agent_runtime_config()

        self.assertTrue(cfg.is_llm_configured)
        self.assertEqual(cfg.api_key, "sk-or-test")
        self.assertEqual(cfg.celery_queue, "custom-ai")
        self.assertEqual(cfg.tool_default_limit, 20)
        self.assertEqual(cfg.tool_max_limit, 20)
        self.assertEqual(cfg.summary_target_tokens, 25000)
        self.assertEqual(cfg.summary_trigger_tokens, 25001)

    def test_asgi_application_wraps_staticfiles_only_in_debug(self) -> None:
        self.assertIsInstance(
            build_asgi_application(debug=True),
            ASGIStaticFilesHandler,
        )
        self.assertIsInstance(
            build_asgi_application(debug=False),
            ASGIHandler,
        )
