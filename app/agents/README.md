# `agents` App

Conversational AI agent application for the SojaCoin multi-tenant ERP.

## Current Structure

```text
agents/
├── __init__.py
├── admin.py
├── apps.py                 # AgentsConfig ("Agentes")
├── conf.py                 # AgentRuntimeConfig & get_agent_runtime_config()
├── exceptions.py           # Safe domain/IDOR/permission/unsupported-op errors
├── migrations/
├── models.py
├── runtime/
│   ├── __init__.py
│   └── context.py          # Fresh PostgreSQL ExecutionContext (three-gate validation)
├── toolkits/
│   ├── __init__.py
│   ├── barter_orders.py    # BarterOrderToolkit (summary, list, get -> BarterOrder + invoices + links)
│   ├── base.py             # Permissive BaseDomainToolkit & security guardrails
│   ├── contracts.py        # TradingContractToolkit (summary, list, get -> TradingContract + barter/services)
│   ├── cprs.py             # CPRToolkit (summary, list, get -> CPR + registration/settlement links)
│   ├── dashboard.py        # DashboardToolkit (summary -> dashboard.services)
│   ├── geomonitoring.py    # GeomonitoringToolkit (summary, list_farms/plots, farm/temporal/season/compliance)
│   └── producers.py        # ProducerToolkit (list, get -> participants + visible_participants_for_membership)
├── docs/
│   ├── toolkit.md          # Toolkit architecture, security guardrails & method return schemas
│   └── tools.md            # LangGraph @tool wrappers, Pydantic input types & error contracts
├── tools/
│   ├── __init__.py
│   ├── base.py             # StrictToolInput, RunnableConfig extraction, safe errors
│   ├── read_tools.py       # 19 thin read-only LangGraph @tool wrappers + READ_TOOLS
│   └── types.py            # Strict Pydantic input schemas (extra="forbid")
├── tests/
│   ├── __init__.py
│   ├── test_barter_order_toolkit.py
│   ├── test_contract_toolkit.py
│   ├── test_cpr_toolkit.py
│   ├── test_dashboard_toolkit.py
│   ├── test_geomonitoring_toolkit.py
│   ├── test_initial_config.py
│   ├── test_producer_toolkit.py
│   ├── test_read_tools.py
│   ├── test_tool_foundation.py
│   └── test_tool_types.py
├── urls.py                 # Mounted at /agents/ (app_name="agents")
└── views.py
```

## Runtime Configuration (`config.settings` / `.env`)

All settings are read via `agents.conf.get_agent_runtime_config()`:

| Setting / Env Var | Default | Purpose |
| :--- | :--- | :--- |
| `OPENROUTER_API_KEY` | `""` | API key read into `AgentRuntimeConfig.api_key` |
| `OPENROUTER_CHAT_MODEL` | `""` | Default model identifier read into `AgentRuntimeConfig.chat_model` |
| `AGENTS_CELERY_QUEUE` | `"ai"` | Dedicated Celery queue for AI agent execution |
| `AGENTS_MAX_STEPS` | `12` | Recursion/step cap per agent run |
| `AGENTS_TOOL_DEFAULT_LIMIT` | `10` | Default list-tool page size |
| `AGENTS_TOOL_MAX_LIMIT` | `20` | Hard upper bound on list-tool query results |
| `AGENTS_SUMMARY_TRIGGER_TOKENS` | `300000` | Token threshold triggering conversation compaction |
| `AGENTS_SUMMARY_TARGET_TOKENS` | `25000` | Target token budget retained after summarization |
| `AGENTS_STREAM_MAXLEN` | `1000` | Max Redis Stream entries retained per run |
| `AGENTS_STREAM_TTL_SECONDS` | `1800` | Redis Stream TTL protecting `noeviction` memory limits |
