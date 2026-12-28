# `agents` App

Conversational AI agent application for the SojaCoin multi-tenant ERP.

## Current Structure

```text
agents/
├── __init__.py
├── admin.py
├── apps.py          # AgentsConfig ("Agentes")
├── conf.py          # AgentRuntimeConfig & get_agent_runtime_config()
├── migrations/
├── models.py
├── tests.py
├── urls.py          # Mounted at /agents/ (app_name="agents")
└── views.py
```

## Runtime Configuration (`config.settings` / `.env`)

All settings are read via `agents.conf.get_agent_runtime_config()`:

| Setting / Env Var | Default | Purpose |
| :--- | :--- | :--- |
| `OPENROUTER_API_KEY` | `""` | OpenRouter API key shared with LLM clients |
| `OPENROUTER_CHAT_MODEL` | `""` | Default OpenRouter model identifier for agent chat |
| `AGENTS_CELERY_QUEUE` | `"ai"` | Dedicated Celery queue for AI agent execution |
| `AGENTS_MAX_STEPS` | `12` | Recursion/step cap per agent run |
| `AGENTS_TOOL_DEFAULT_LIMIT` | `10` | Default list-tool page size |
| `AGENTS_TOOL_MAX_LIMIT` | `20` | Hard upper bound on list-tool query results |
| `AGENTS_SUMMARY_TRIGGER_TOKENS` | `300000` | Token threshold triggering conversation compaction |
| `AGENTS_SUMMARY_TARGET_TOKENS` | `25000` | Target token budget retained after summarization |
| `AGENTS_STREAM_MAXLEN` | `1000` | Max Redis Stream entries retained per run |
| `AGENTS_STREAM_TTL_SECONDS` | `1800` | Redis Stream TTL protecting `noeviction` memory limits |
