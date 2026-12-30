# `agents` App

Conversational AI agent application for the SojaCoin multi-tenant ERP.

## Current Structure

```text
agents/
├── __init__.py
├── admin.py                # AgentThreadAdmin, AgentRunAdmin, AgentMessageAdmin
├── apps.py                 # AgentsConfig ("Agentes")
├── base.py                 # BaseAgent (ABC), AgentSpec, ToolSpec, AgentState, token streaming
├── chat.py                 # ChatAgent(BaseAgent) binding READ_TOOLS + WRITE_TOOLS + SKILL_TOOLS (27 total)
├── conf.py                 # AgentRuntimeConfig & get_agent_runtime_config()
├── exceptions.py           # Safe domain/IDOR/concurrency/cancellation/queue errors
├── migrations/             # 0001_initial .. 0003_agentrun_pending_approval
├── models.py               # AgentThread, AgentRun (concurrency-capped + pending_approval), AgentMessage
├── prompts/
│   ├── _global_safety.md   # Shared PT-BR safety, anti-leak & anti-IDOR instructions
│   └── chat_agent.md       # ChatAgent domain role & tool guidelines
├── runtime/
│   ├── __init__.py
│   ├── context.py          # Fresh PostgreSQL ExecutionContext (three-gate validation)
│   ├── llm.py              # OpenRouter client (ChatOpenRouter) & Postgres/InMemory checkpointers
│   ├── stream.py           # Bounded Redis Streams publisher (MAXLEN/EXPIRE) & async SSE reader
│   └── summarization.py    # Checkpoint compaction (300k -> <= 25k tokens, tool-pair safe)
├── services/
│   ├── __init__.py
│   └── chat.py             # Thread CRUD, submit_user_message(), decide_run_approval(), cancel orchestration
├── static/
│   └── agents/
│       ├── css/chat.css    # Safe Markdown typography, HITL approval cards, scrollbars & reduced-motion keyframes
│       └── js/
│           ├── chat.js           # Orchestration, EventSource SSE, F5/thread hydration & approval wiring
│           ├── chat_approval.js  # HITL approval/rejection card module (double-click lock, POST approve_url)
│           ├── chat_markdown.js  # XSS-safe pure-DOM Markdown renderer
│           └── chat_utils.js     # Labels, error sanitizer & pure helpers (window.SojaCopilot)
├── tasks.py                # Celery -Q ai tasks (execute_chat_run_task, execute_chat_resume_task)
├── templates/
│   └── agents/
│       └── chat.html       # Focus Mode AI Copilot UI with drawer nav, thread rail & composer
├── toolkits/
│   ├── __init__.py
│   ├── barter_orders.py    # BarterOrderToolkit (summary, list, get, cancel -> BarterOrder + invoices + links)
│   ├── base.py             # Permissive BaseDomainToolkit & security guardrails
│   ├── contracts.py        # TradingContractToolkit (summary, list, get, cancel -> TradingContract + barter/services)
│   ├── cprs.py             # CPRToolkit (summary, list, get, cancel -> CPR + registration/settlement links)
│   ├── dashboard.py        # DashboardToolkit (summary -> dashboard.services)
│   ├── geomonitoring.py    # GeomonitoringToolkit (summary, list_farms/plots, analysis, create/update farm)
│   └── producers.py        # ProducerToolkit (list, get, create, update -> participants + registration services)
├── docs/
│   ├── agent.md                      # BaseAgent, ChatAgent, prompts, checkpointers & 300k -> 25k compaction
│   ├── persistence_and_streaming.md  # Models, Celery -Q ai, Redis Streams, ASGI SSE & endpoints
│   ├── toolkit.md                    # Toolkit architecture, security guardrails & method return schemas
│   └── tools.md                      # LangGraph @tool wrappers, Pydantic input types & error contracts
├── skills/
│   ├── __init__.py
│   ├── loader.py           # Strict stdlib SKILL.md parser, allowlist, cache & <available_skills> index
│   ├── agronomy-crop-risk/SKILL.md
│   ├── barter-cpr-ccv-reconciliation/SKILL.md
│   ├── eudr-compliance-review/SKILL.md
│   ├── portfolio-triage/SKILL.md
│   └── producer-credit-dossier/SKILL.md
├── tools/
│   ├── __init__.py
│   ├── base.py             # StrictToolInput, RunnableConfig extraction, safe errors
│   ├── read_tools.py       # 19 thin read-only LangGraph @tool wrappers + READ_TOOLS
│   ├── skill_tools.py      # Read-only load_skill @tool wrapper + SKILL_TOOLS
│   ├── types.py            # 27 strict Pydantic input schemas (extra="forbid")
│   └── write_tools.py      # 7 HITL write @tool wrappers (interrupt()) + WRITE_TOOLS
├── tests/
│   ├── __init__.py
│   ├── test_barter_order_toolkit.py
│   ├── test_base_and_chat_agent.py
│   ├── test_chat_service_and_tasks.py
│   ├── test_contract_toolkit.py
│   ├── test_cpr_toolkit.py
│   ├── test_dashboard_toolkit.py
│   ├── test_geomonitoring_toolkit.py
│   ├── test_hitl_flow.py
│   ├── test_initial_config.py
│   ├── test_models_and_admin.py
│   ├── test_producer_toolkit.py
│   ├── test_read_tools.py
│   ├── test_runtime_llm.py
│   ├── test_runtime_stream.py
│   ├── test_skills.py
│   ├── test_summarization.py
│   ├── test_tool_foundation.py
│   ├── test_tool_types.py
│   ├── test_toolkit_writes.py
│   ├── test_views_and_sse.py
│   └── test_write_tools.py
├── urls.py                 # Mounted at /agents/ (app_name="agents")
└── views.py                # Page views, JSON APIs & async run_stream_view (SSE)
```

## Runtime Configuration (`config.settings` / `.env`)

All settings are read via `agents.conf.get_agent_runtime_config()`:

| Setting / Env Var | Default | Purpose |
| :--- | :--- | :--- |
| `OPENROUTER_API_KEY` | `""` | API key read into `AgentRuntimeConfig.api_key` |
| `OPENROUTER_CHAT_MODEL` | `""` | Default model identifier read into `AgentRuntimeConfig.chat_model` |
| `OPENROUTER_CHAT_FALLBACK_MODEL` | `""` | Optional secondary model for native OpenRouter `models` & pre-text failover |
| `AGENTS_REQUEST_TIMEOUT_SECONDS` | `25` | Scalar fallback timeout mapped to SDK `timeout_ms` |
| `AGENTS_CONNECT_TIMEOUT_SECONDS` | `8` | TCP/TLS/DNS connect timeout enforced per request |
| `AGENTS_READ_TIMEOUT_SECONDS` | `15` | Idle gap timeout between SSE chunks |
| `AGENTS_REASONING_EFFORT` | `"low"` | Reasoning tier (`minimal`/`low`/`medium`/`high` or `none` to disable) |
| `AGENTS_REASONING_EXCLUDE` | `1` | Hides internal reasoning scratchpad from user-facing answers |
| `AGENTS_OPENROUTER_PROVIDER_ORDER` | `""` | Optional CSV of OpenRouter endpoint tags (e.g. `deepinfra/fp8,inference-net/fp8,alibaba`) |
| `AGENTS_OPENROUTER_PROVIDER_IGNORE` | `""` | Optional CSV of OpenRouter endpoint tags to exclude |
| `AGENTS_OPENROUTER_PROVIDER_SORT` | `""` | Optional sort (`latency`, `throughput`, or `price`) |
| `AGENTS_OPENROUTER_ALLOW_FALLBACKS` | `1` | Allows OpenRouter host fallback when preferred tags fail |
| `AGENTS_OPENROUTER_NATIVE_MODEL_FALLBACK` | `1` | Enables native `models: [primary, fallback]` chain on primary client |
| `AGENTS_CELERY_QUEUE` | `"ai"` | Dedicated Celery queue for AI agent execution |
| `AGENTS_MAX_STEPS` | `12` | Recursion/step cap per agent run |
| `AGENTS_TOOL_DEFAULT_LIMIT` | `10` | Default list-tool page size |
| `AGENTS_TOOL_MAX_LIMIT` | `20` | Hard upper bound on list-tool query results |
| `AGENTS_SUMMARY_TRIGGER_TOKENS` | `300000` | Token threshold triggering conversation compaction |
| `AGENTS_SUMMARY_TARGET_TOKENS` | `25000` | Target token budget retained after summarization |
| `AGENTS_STREAM_MAXLEN` | `1000` | Max Redis Stream entries retained per run |
| `AGENTS_STREAM_TTL_SECONDS` | `1800` | Redis Stream TTL protecting `noeviction` memory limits |
| `AGENTS_MAX_ACTIVE_RUNS_PER_THREAD` | `1` | Active run concurrency cap per conversation thread |
| `AGENTS_MAX_ACTIVE_RUNS_PER_USER` | `2` | Active run concurrency cap per user across threads |
| `AGENTS_CHECKPOINTER_BACKEND` | `"postgres"` | Optional checkpointer backend (`"postgres"`, `"memory"`, or `"auto"`) |

## Agent Runtime, Prompts & Compaction (`[15.2]`)

See [`docs/agent.md`](docs/agent.md) for full details on `runtime/llm.py`, `prompts/`, `runtime/summarization.py`, `base.py`, and `chat.py`.

- **LLM & Checkpointer (`runtime/llm.py`):**
  - `build_chat_model()` creates a `ChatOpenRouter` client dynamically from `OPENROUTER_API_KEY` and `OPENROUTER_CHAT_MODEL` (supporting streaming and multi-turn `reasoning` preservation).
  - `open_checkpointer(backend=...)` yields either a durable PostgreSQL `PostgresSaver` (`"postgres"`, calling idempotent `setup()` when `setup=True`) or an `InMemorySaver` (`"memory"`) for isolated unit tests (`"auto"` picks PostgreSQL when configured, memory otherwise).
- **Prompts (`prompts/`):**
  - `_global_safety.md` enforces Brazilian Portuguese output, strict zero-fabrication grounding, multi-tenant anti-IDOR discipline, and prompt-injection/data-leakage safeguards.
  - `chat_agent.md` defines `ChatAgent` ERP and geomonitoring behavior.
  - `BaseAgent.build_system_prompt(ctx)` composes both files dynamically with minimal safe session metadata (date, workspace mode, visibility scope label, allowed capabilities) — never exposing raw tenant IDs, secrets, or cached permissions.
- **Context Compaction (`runtime/summarization.py`):**
  - `should_compact_state()` and `compact_state_if_needed()` trigger at `AGENTS_SUMMARY_TRIGGER_TOKENS` (`300000`) and compact older turns into `AgentState["summary"]` via `RemoveMessage`, reducing active context to `<= AGENTS_SUMMARY_TARGET_TOKENS` (`25000`).
  - `group_atomic_message_blocks()` guarantees `AIMessage(tool_calls)` and their corresponding `ToolMessage` responses are never split across compaction boundaries.
  - `sanitize_summary_text()` strips accidental API tokens or internal permission/identity metadata before persisting summaries. Compaction affects only LangGraph checkpoints, never durable `AgentMessage` history.
- **Base Contract & Concrete Agent (`base.py`, `chat.py`):**
  - `BaseAgent.resolve_tools(ctx)` filters `ToolSpec` declarations against live `ExecutionContext` permissions (`has_module_permission`, workspace mode, ownership admin) before `model.bind_tools(...)`.
  - `BaseAgent.build_graph()` compiles a conditional compaction + ReAct loop (`START -> should_compact -> summarize/model <-> _InThreadToolNode -> should_compact`) with `handle_tool_errors=True`, capped by `AGENTS_MAX_STEPS` (`recursion_limit`).
  - `ChatAgent` binds 19 read-only tools (`READ_TOOLS`), 7 HITL write tools (`WRITE_TOOLS`), and 1 progressive-disclosure skill loader tool (`SKILL_TOOLS` — `load_skill`) — **27 tools total** — filtered dynamically per `ExecutionContext` so read-only members never receive write tools.
  - **Agent Skills (`skills/`, `#37`):** `skills/loader.py` parses allowlisted `SKILL.md` playbooks (`name` + `description` frontmatter only, strict stdlib parser, symlink/path-traversal guards) and injects the compact, deterministically sorted `<available_skills>` index into the static prefix of `BaseAgent.build_system_prompt()` before `## Session Context` to preserve provider prefix caching. Full playbooks (`producer-credit-dossier`, `barter-cpr-ccv-reconciliation`, `agronomy-crop-risk`, `eudr-compliance-review`, `portfolio-triage`) are loaded on demand via `load_skill(skill_name)`.

```mermaid
flowchart TD
    Start(["START"]) --> check_in{">= 300k tokens?"}
    check_in -- "Yes" --> summarize["Summarize"]
    check_in -- "No" --> llm["LLM"]
    summarize --> llm
    llm -- "Tool calls" --> tools["Tools"]
    llm -- "Done" --> End(["END"])
    tools --> check_out{">= 300k tokens?"}
    check_out -- "Yes" --> summarize
    check_out -- "No" --> llm
```

## Persistence, Celery `-Q ai`, Redis Streams & ASGI SSE (`[15.3]`)

See [`docs/persistence_and_streaming.md`](docs/persistence_and_streaming.md) for the complete architecture, concurrency invariants, stream payload contract, and endpoint reference.

- **PostgreSQL Models (`models.py`, `admin.py`):** `AgentThread` (strictly `(company, user)` scoped with `checkpoint_thread_id`), `AgentRun` (atomic `acquire_queued()`, partial unique constraint `agents_one_active_run_per_thread`, and `pending_approval` JSONField cleared on state transitions), and durable `AgentMessage` transcript preserved independently of LangGraph checkpoint compaction.
- **Bounded Redis Streams (`runtime/stream.py`):** `RunStreamPublisher` caps `agent:run:{run_id}` with `MAXLEN ~ AGENTS_STREAM_MAXLEN` + `EXPIRE AGENTS_STREAM_TTL_SECONDS`, while `async_stream_sse_events()` supports `Last-Event-ID` replay, keepalives, and PostgreSQL terminal fallbacks.
- **Async Worker, Cancellation & HITL Resume (`services/chat.py`, `tasks.py`, `base.py`):** `submit_user_message()` dispatches `execute_chat_run_task` to `-Q ai`; `run_chat_execution()` reloads fresh PostgreSQL permissions, streams tokens/thinking/tool events via `bound_model.stream()` on the caller thread, handles LangGraph `__interrupt__` by persisting `AgentRun.pending_approval` (`WAITING_APPROVAL`) and emitting `approval_required`, and supports cooperative cancellation via PostgreSQL + Redis (`agent:cancel:{run_id}`). `decide_run_approval()` atomically records decisions (404 IDOR, 409 duplicate, 400 `interrupt_id` mismatch) and dispatches `execute_chat_resume_task` (`run_chat_resume()`), which reloads a fresh `ExecutionContext` and blocks execution with `error_code="permission_revoked"` if write permissions changed while paused.
- **ASGI & HTTP/SSE Endpoints (`config/asgi.py`, `views.py`, `urls.py`):** Served with `uvicorn` (`celery-ai` worker in Docker Compose), exposing multi-tenant page routes, JSON APIs (`/api/threads/`, `/api/chat/submit/`, `/api/runs/<run_id>/approve/`, `/api/runs/<run_id>/cancel/`), and async `run_stream_view` (`/api/runs/<run_id>/stream/`).
- **AI Copilot UI (`templates/base.html`, `agents/chat.html`, `static/agents/`):** Accessible Focus Mode workspace (main navigation tucked in an accessible `Menu` drawer), thread rail with creation/archiving, starter command cards, live `thinking` / `tool_start` / `tool_end` / `compacted` indicators, clean `#FFFFFF`/`#E2E5DE` HITL confirmation cards (`chat_approval.js`, `Antes → Depois` diffs, `Aprovar e salvar` / `Confirmar cancelamento` / `Cancelar`), cooperative `Parar` cancellation, reload `EventSource` reconnect with resume stream cursor (`?last_event_id=<cursor>`), and modular pure-DOM Markdown rendering (`chat_utils.js`, `chat_markdown.js`, `chat_approval.js`, `chat.js` — `textContent` / `createElement` only, zero `innerHTML`).

