# Agents Runtime, LangGraph Graph & Summarization Reference

Technical documentation for the LangGraph agent runtime, OpenRouter LLM client, checkpointers, versioned prompts, context compaction, and `BaseAgent` / `ChatAgent` architecture under `app/agents/`. For underlying domain queries see [`toolkit.md`](./toolkit.md), and for `@tool` schemas and wrappers see [`tools.md`](./tools.md).

---

## 1. Architecture Overview & Package Layout

Issue `#30` (`[15.2]`) builds the conversational agent runtime on top of `ExecutionContext` (`runtime/context.py`) and the 19 read-only `READ_TOOLS` (`tools/read_tools.py`), keeping transport concerns (Celery `-Q ai`, Redis Streams/SSE, HTTP endpoints, and UI) cleanly separated for Issue `#31` (`[15.3]`):

```text
app/agents/
├── base.py                    # AgentSpec, ToolSpec, AgentState, _InThreadToolNode, BaseAgent (ABC)
├── chat.py                    # ChatAgent(BaseAgent) binding READ_TOOLS
├── prompts/
│   ├── _global_safety.md      # Shared PT-BR safety, anti-leak, and anti-IDOR instructions
│   └── chat_agent.md          # ChatAgent domain scope and agronomic/ERP usage rules
└── runtime/
    ├── __init__.py            # Public runtime exports
    ├── context.py             # Fresh PostgreSQL ExecutionContext (three-gate validation)
    ├── llm.py                 # ChatOpenRouter client & PostgresSaver / InMemorySaver checkpointers
    └── summarization.py       # Token estimation, atomic block splitting & 300k -> 25k compaction
```

---

## 2. OpenRouter Client & Checkpointers (`runtime/llm.py`)

### LLM Client (`build_chat_model`)
`build_chat_model(...)` instantiates `langchain_openrouter.ChatOpenRouter` dynamically from `get_agent_runtime_config()` (`settings.OPENROUTER_API_KEY` and `settings.OPENROUTER_CHAT_MODEL`):

- **Dynamic reads:** Settings are resolved at call time so `@override_settings` in tests and runtime configuration updates apply without module reloads.
- **Fail-closed configuration:** Missing `OPENROUTER_API_KEY` or `OPENROUTER_CHAT_MODEL` immediately raises `AgentContextError` instead of falling back to insecure defaults.
- **Defaults & multi-turn reasoning:** Enables `streaming=True`, `stream_usage=True`, `max_retries=2`, `request_timeout=60.0`, `temperature=0.2`, `app_title="SojaCoin"`, and optional `reasoning` config (`langchain-openrouter` natively preserves `reasoning_content` / `reasoning_details` across multi-turn tool-calling loops).

### Checkpointer Factory (`open_checkpointer`)
`open_checkpointer(backend=..., ...)` provides a single context-manager interface supporting both durable production checkpoints and fast isolated tests:

| Backend | Underlying Class | Intended Use | Behavior |
| :--- | :--- | :--- | :--- |
| `"postgres"` *(default)* | `PostgresSaver` | Production / Celery `-Q ai` / DB integration tests | Builds PostgreSQL URI dynamically via `build_postgres_conninfo()` (URL-encoding credentials and `sslmode`), opens `PostgresSaver.from_conn_string(...)`, runs idempotent `setup()` when `setup=True`, and closes the connection on exit. |
| `"memory"` | `InMemorySaver` | Fast unit tests without DB setup | Yields a volatile in-memory saver (`create_memory_checkpointer()` or a caller-provided `memory_saver` reused across turns). |
| `"auto"` | `PostgresSaver` or `InMemorySaver` | Environment-agnostic helpers | Uses `"postgres"` when `settings.DATABASES[alias]` uses PostgreSQL/PostGIS (`is_postgres_configured()`), falling back to `"memory"` (e.g. SQLite). |

Optional Django setting `AGENTS_CHECKPOINTER_BACKEND` (default `"postgres"`) controls the default when `backend=None`. `ensure_postgres_checkpointer_tables()` provides a one-shot helper to run `PostgresSaver.setup()`.

---

## 3. Versioned Prompts & Dynamic System Context

Prompts are stored as version-controlled Markdown under `app/agents/prompts/`:

1. **`_global_safety.md`:** Mandatory baseline across all agents—Brazilian Portuguese (`pt-BR`) responses, zero fabrication of financial/agronomic metrics, multi-tenant isolation & neutral handling of `"Registro não encontrado ou indisponível."`, prompt-injection resistance, secret/ID non-disclosure, and read-only action boundaries.
2. **`chat_agent.md`:** Domain instructions for `ChatAgent` covering Dashboard, Producers, Trading Contracts (`CCV`), Barter Orders, CPRs, and Geomonitoring/Compliance (distinguishing optical indices vs. `SAR` radar and reporting cloud gaps transparently).

### Why `SystemMessage` Is Never Checkpointed
`BaseAgent.build_system_prompt(ctx, summary=...)` runs **fresh inside `model_node`** on every invocation rather than saving a `SystemMessage` into `AgentState["messages"]`:
- Prompt updates take effect immediately even on long-lived threads.
- Session metadata (`Current date`, `Workspace mode`, `Visibility scope` label, and `Active capabilities`) reflects the member's **live** PostgreSQL permissions (`ExecutionContext`), never stale checkpoint state.
- Raw tenant/user identifiers (`user_id`, `company_id`, `membership_id`, `unit_id`s), credentials, and third-party DB records are **never** injected into the prompt.
- When `AgentState["summary"]` is non-empty, it is appended inside `<conversation_summary>...</conversation_summary>`.

---

## 4. Context Compaction (`runtime/summarization.py`)

`runtime/summarization.py` implements a **Rolling Summary + Recent Window** policy triggered at `AGENTS_SUMMARY_TRIGGER_TOKENS` (`300000`) and compacting down to `<= AGENTS_SUMMARY_TARGET_TOKENS` (`25000`).

### Compaction Mechanics

```text
Incoming AgentState (messages + existing summary)
  │
  ├─ total_tokens < trigger_tokens (300,000) ──► return {} (no-op, zero LLM cost)
  │
  └─ total_tokens >= trigger_tokens
       1. group_atomic_message_blocks(messages)
          └─ Keeps [AIMessage(tool_calls), ToolMessage, ...] together as 1 unbreakable unit
       2. select_compaction_split(...)
          ├─ Reserves summary_budget = min(4000, max(256, target_tokens // 5))  (4,000 for 25k)
          ├─ Retained window = target_tokens - summary_budget                    (21,000 for 25k)
          └─ Walks newest -> oldest atomic blocks, keeping recent turns inside 21,000 tokens
       3. summarize_messages_with_model(model, evicted, existing_summary)
          └─ Generates updated PT-BR factual summary (capped at summary_budget chars)
       4. sanitize_summary_text(summary)
          └─ Redacts API keys / Bearer tokens and internal metadata (user_id, company_id, etc.)
       5. Returns {"summary": sanitized_summary, "messages": [RemoveMessage(id=...) for m in evicted]}
```

### Key Safety & Structural Invariants
- **No split tool-call pairs:** `AIMessage`s carrying `tool_calls` or `invalid_tool_calls` are always grouped with all immediately following `ToolMessage`s, preventing provider HTTP 400 errors on orphaned tool responses.
- **Checkpoint-only eviction:** `RemoveMessage` prunes only LangGraph checkpoint history (`PostgresSaver` / `InMemorySaver`); durable user-facing `AgentMessage` records (Issue `#31`) remain untouched.
- **Zero-privilege summaries:** Both the compaction system prompt and `sanitize_summary_text()` prevent credentials, API tokens, permission flags, roles, visibility scopes, or tenant IDs from leaking into `AgentState["summary"]`.
- **Pluggable token counting:** Defaults to a deterministic 4-chars/token estimator (`estimate_messages_tokens`, accounting for text, `tool_calls`, `tool_call_id`, and `reasoning_content`), while accepting an optional `token_counter` callable.

---

## 5. `BaseAgent` Contract & LangGraph Topology (`base.py`, `chat.py`)

### Core Types
- **`ToolSpec`:** Attaches security metadata to a `BaseTool` (`required_permission`, `is_write_action`, `requires_business_workspace`, `requires_ownership_admin`).
- **`AgentSpec`:** Declarative configuration (`key`, `name`, `description`, `prompt_filename`, `max_steps`, `temperature`, `streaming`).
- **`AgentState`:** `TypedDict` containing only `messages: Annotated[list[AnyMessage], add_messages]` and `summary: str`. Never stores cached permissions or unit IDs.

### Graph Topology (`BaseAgent.build_graph`)

```text
  [START] ──(should_compact)──┬──(>= trigger)──► [summarize] ──┐
                              │                               ▼
                              └──────(< trigger)───────────► [model] ◄──┐
                                                                │       │
  [_InThreadToolNode] ──(should_compact)──┬──(< trigger)────────┘       │
          ▲                               └──(>= trigger)──► [summarize]┘
          │                                                             
          └────(tools_condition)────────────────────────────────────────
```
*(When `resolve_tools(ctx)` returns an empty list, the `tools` node is omitted and `model` routes directly to `END`. Below `trigger_tokens`, `should_compact` skips `summarize` completely, avoiding extra steps and keeping observation traces clean on normal turns.)*

### Architectural Decisions in `base.py`
1. **Pre-binding permission filtering (`resolve_tools`):** Unauthorized tools are excluded before `model.bind_tools(...)`, so restricted operations are never exposed to the LLM schema at all.
2. **Caller-thread tool execution (`_InThreadToolNode`):** LangGraph's default `ToolNode` executes tools inside `ContextThreadPoolExecutor`, causing spawned worker threads to open separate thread-local Django PostgreSQL connections (which cannot see uncommitted `TestCase` transactions and can leave open DB sessions on teardown). `_InThreadToolNode` preserves LangGraph's `ToolRuntime`, `wrap_tool_call`, and `handle_tool_errors=True` while running tools directly on the caller thread.
3. **Fresh PostgreSQL reload per turn (`stream` / `invoke`):** `BaseAgent.stream(..., reload_context=True)` calls `ctx.reload()` before running, re-validating the three-gate check (active user/profile, active company, active membership) and re-resolving permitted tools even across resumed checkpoints.
4. **Step cap (`recursion_limit`):** `build_run_config()` binds `recursion_limit = max(3, max_steps)` (defaulting to `AGENTS_MAX_STEPS = 12`) alongside server-only `configurable` keys (`execution_context`, `user_id`, `company_id`, `thread_id`).
5. **Structured runtime events:** `stream()` emits lifecycle dictionaries (`status`, `tool_start`, `tool_end`, `token`, `done`) to an optional `emitter` callback, ready for Redis Streams publishing in Issue `#31`.

### `ChatAgent` (`app/agents/chat.py`)
`ChatAgent(BaseAgent)` registers `spec.key = "chat"` with `chat_agent.md` and exposes all 19 Phase 1 read-only tools via `list_read_tool_specs()` (`required_permission=None`, `is_write_action=False`, since read access is scoped uniformly by Axis 1 visibility inside each toolkit). Phase 2 (`#32`) will register `WRITE_TOOLS` with explicit `can_manage_*` flags and `is_write_action=True`.

---

## 6. Verification & Tests

Runtime behavior, security invariants, and compaction boundaries are covered across three dedicated test suites (mocking LLM completions while testing real LangGraph execution, PostgreSQL checkpoints, and Django models):

| Test Module | Scope Covered |
| :--- | :--- |
| `agents/tests/test_runtime_llm.py` | `build_chat_model()` settings/overrides/errors, `InMemorySaver` cross-turn persistence, `"auto"` fallback outside PostgreSQL, credential-encoded `build_postgres_conninfo()`, and real `PostgresSaver` round-trip. |
| `agents/tests/test_summarization.py` | Threshold behavior (`< 300k` no-op vs. `300k -> <= 25k` compaction), atomic `tool_calls`/`ToolMessage` grouping, `RemoveMessage` checkpoint updates in `StateGraph`, and secret/metadata sanitization. |
| `agents/tests/test_base_and_chat_agent.py` | 19-tool binding on `ChatAgent`, dynamic `ToolSpec` permission & Personal/Business filtering, prompt non-leakage checks, end-to-end tool calls + `handle_tool_errors=True` recovery against PostgreSQL, `GraphRecursionError` step limits, and `PostgresSaver` turn-to-turn permission revocation reload. |

Verified with:
```bash
docker compose exec -T web python manage.py check && docker compose exec -T web python manage.py test agents -v 2
```
*(66 tests passing cleanly.)*
