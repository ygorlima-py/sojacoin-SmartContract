# Agents Persistence, Celery Execution, Redis Streams & ASGI SSE Reference

Technical documentation for the asynchronous persistence, queueing, real-time streaming, and multi-tenant HTTP/SSE transport implemented for Issue `#31` (`[15.3]`) under `app/agents/`. For underlying LangGraph execution and `300k -> 25k` compaction see [`agent.md`](./agent.md); for domain toolkits and `@tool` adapters see [`toolkit.md`](./toolkit.md) and [`tools.md`](./tools.md).

---

## 1. End-to-End Execution & Streaming Architecture

User prompts never execute LangGraph inside an HTTP request handler. Submissions are persisted atomically in PostgreSQL, dispatched to a dedicated Celery `-Q ai` worker, streamed through bounded Redis Streams, and delivered to browsers over an async ASGI `uvicorn` SSE endpoint:

```text
app/agents/
├── admin.py                    # AgentThreadAdmin, AgentRunAdmin, AgentMessageAdmin
├── base.py                     # Caller-thread bound_model.stream(), thinking/token/cancel hooks
├── conf.py                     # Runtime limits (stream maxlen/TTL, concurrency caps, -Q ai)
├── exceptions.py               # AgentConcurrencyError, AgentCancelledError, AgentQueueError
├── migrations/                 # 0001_initial .. 0003_agentrun_pending_approval
├── models.py                   # Tenant-scoped threads, concurrency-capped runs (+ pending_approval), durable transcript
├── runtime/
│   └── stream.py               # Bounded Redis Streams publisher & async SSE frame reader
├── services/
│   └── chat.py                 # Thread CRUD, submit_user_message(), decide_run_approval(), cancel orchestration
├── tasks.py                    # Celery -Q ai tasks (execute_chat_run_task, execute_chat_resume_task)
├── urls.py                     # /agents/... page, JSON API, and SSE stream routes
└── views.py                    # Django CBVs + async run_stream_view (StreamingHttpResponse)
```

```mermaid
sequenceDiagram
    actor User as Browser
    participant Web as Django ASGI (uvicorn)
    participant PG as PostgreSQL
    participant Redis as Redis (Streams / Cancel / Broker)
    participant AI as Celery Worker (-Q ai)

    User->>Web: POST /agents/{company_id}/api/chat/submit/
    Web->>PG: Save user AgentMessage + AgentRun (status=queued)
    Web->>Redis: XADD agent:run:{run_id} (status=queued)
    Web->>Redis: Enqueue execute_chat_run_task (-Q ai)
    Web-->>User: 202 Accepted (thread, run, stream_url)

    User->>Web: GET /agents/{company_id}/api/runs/{run_id}/stream/ (EventSource)
    AI->>PG: Mark AgentRun running + reload ExecutionContext
    loop LangGraph Model & Tool Steps
        AI->>Redis: Check agent:cancel:{run_id} & XADD thinking/tool/token/status
        Redis-->>Web: XREAD / async_stream_sse_events
        Web-->>User: SSE frames (id, event, data) + keepalive
    end
    AI->>PG: Persist assistant AgentMessage + mark AgentRun succeeded/cancelled/failed
    AI->>Redis: XADD done / error / status:cancelled
    Web-->>User: Terminal SSE event -> close stream
```

---

## 2. Database Persistence & Concurrency Control (`models.py`, `admin.py`)

Three models keep user-facing chat history and execution state isolated from LangGraph's internal checkpointer tables (`checkpoints`):

### `AgentThread`
- Strictly bound to `(company, user)` and `agent_key` (`AgentKey.CHAT = "chat"`).
- Key fields: UUID `id`, `title` (max 160 chars), `is_archived`, `archived_at`, `last_message_at`, `created_at`, `updated_at`.
- **`checkpoint_thread_id`:** Namespaced as `"{agent_key}:{company_id}:{user_id}:{pk}"` so LangGraph checkpoints are partitioned by agent type, workspace, and user.
- **Actor immutability:** `clean()` prevents changing `company_id`, `user_id`, or `agent_key` after creation.
- **`archive()` / `unarchive()`:** Soft-archives conversations while preserving transcripts for audit; `archive_thread()` blocks archiving while a run is active.

### `AgentRun`
- Tracks each asynchronous Celery + LangGraph execution with denormalized `company` and `user` validated to match `thread` on every `save()`.
- **Lifecycle states (`Status`):**
  - `ACTIVE_STATUSES`: `queued`, `running`, `waiting_approval`
  - `TERMINAL_STATUSES`: `succeeded`, `failed`, `cancelled`
- **Cancellation & error metadata:** `cancel_requested`, `cancel_requested_at`, `started_at`, `finished_at`, `error_code`, `error_message`, and `error_metadata`.
- **Two-layer concurrency enforcement:**
  - PostgreSQL partial `UniqueConstraint` (`agents_one_active_run_per_thread`) permits at most one active run per thread at the database level.
  - `AgentRun.acquire_queued()` locks both the actor's user row and `AgentThread` via `select_for_update()` inside `transaction.atomic()`, validating `AGENTS_MAX_ACTIVE_RUNS_PER_THREAD` (default `1`) and `AGENTS_MAX_ACTIVE_RUNS_PER_USER` (default `2`) across tabs before inserting a `queued` row.

### `AgentMessage`
- Durable user-facing transcript preserved intact in PostgreSQL even after LangGraph checkpoints are compacted from `300k` down to `<= 25k` tokens.
- Key fields: UUID `id`, `thread`, nullable `run` (`SET_NULL`), `role` (`user`, `assistant`, `system`, `tool`), `content`, JSON `metadata` (recording `status`, executed `tools`, `compacted`, and `has_thinking`), and monotonic per-thread `sequence` enforced by `UniqueConstraint(fields=("thread", "sequence"), name="agents_msg_thread_seq_uniq")`.
- Registered in Django Admin via `AgentThreadAdmin`, `AgentRunAdmin`, and `AgentMessageAdmin` (`admin.py`).

---

## 3. Bounded Redis Streams & Async SSE Reader (`runtime/stream.py`)

Docker Redis operates under `maxmemory 128mb` with `--maxmemory-policy noeviction`. Unbounded streams would eventually exhaust Redis memory and stall Celery broker and cache operations.

### Memory-Bounded Publishing (`RunStreamPublisher`)
- Stream key: `agent:run:{run_id}` (`build_run_stream_key`).
- Cancel signal key: `agent:cancel:{run_id}` (`build_run_cancel_key`).
- Every `RunStreamPublisher.publish()` executes a transactional pipeline:
  1. `XADD agent:run:{run_id}` with `maxlen=AGENTS_STREAM_MAXLEN` (`1000`, `approximate=True`).
  2. `EXPIRE agent:run:{run_id}` with `AGENTS_STREAM_TTL_SECONDS` (`1800` seconds).
- `publish_cancel_signal()` writes `agent:cancel:{run_id} = "1"` with `EXPIRE` (`AGENTS_STREAM_TTL_SECONDS`).

### Event Protocol & Replay
Allowed event types (`ALLOWED_STREAM_EVENTS`):
- Non-terminal: `status` (`queued`, `running`, `compacting`, `compacted`), `thinking`, `tool_start`, `tool_end`, `token`.
- Terminal (`TERMINAL_STREAM_EVENTS` + terminal `status` stages `cancelled`, `done`, `failed`): `done`, `error`, `approval_required` (Phase 2 HITL pause event).

`async_stream_sse_events()` supports:
- **`Last-Event-ID` replay:** `normalize_stream_cursor()` validates incoming stream IDs (`^\d+-\d+$`) and defaults to `"0-0"` on initial connection or malformed IDs so page reloads replay buffered stream entries cleanly.
- **Keepalives & terminal fallback:** Emits `": keepalive\n\n"` during idle `XREAD` polls and calls an async `check_terminal` callback so clients connecting after stream expiration still receive the persisted terminal result from PostgreSQL.

---

## 4. Service Orchestration, Celery `-Q ai` & Cooperative Cancellation (`services/chat.py`, `tasks.py`, `base.py`)

### Message Submission (`submit_user_message`)
1. Re-validates `ctx.validate_active()` and prompt bounds (`DEFAULT_MAX_PROMPT_CHARS = 20000`).
2. Inside `transaction.atomic()`, resolves or creates the owned `AgentThread`, acquires an `AgentRun` via `AgentRun.acquire_queued()`, assigns a `celery_task_id`, and persists the `user` `AgentMessage`.
3. Outside the transaction, emits an initial `status: queued` stream event to Redis so SSE listeners connecting immediately see the first frame.
4. Enqueues `execute_chat_run_task` onto `AGENTS_CELERY_QUEUE` (`"ai"`). If broker dispatch fails, the run is marked `failed` (`queue_dispatch_failed`) and `AgentQueueError` is raised (`503`).

### Worker Execution (`run_chat_execution` & `execute_chat_run_task`)
1. Locks the `AgentRun`, exits early if already terminal, honours pre-start `cancel_requested`, and transitions `queued -> running`.
2. Reloads a fresh PostgreSQL `ExecutionContext` (`load_execution_context`) before touching tools or LLMs.
3. Opens `open_checkpointer(backend="postgres")` and invokes `ChatAgent.stream(..., stream_tokens=True, should_cancel=..., emit_done=False)`.
4. **Caller-thread streaming (`base.py`):** Instead of LangGraph `stream_mode="messages"` (which uses a background thread pool and creates orphaned thread-local Django DB connections), `BaseAgent.stream()` runs LangGraph `stream_mode=["updates", "values"]` on the caller thread while `model_node` iterates `bound_model.stream(...)`, emitting incremental `thinking` and `token` chunks directly and polling `should_cancel()` mid-generation.
5. **Outcome persistence:**
   - **Success:** Persists the `assistant` `AgentMessage` (content + metadata `{status, tools, compacted, has_thinking}`), marks `AgentRun` `succeeded`, and emits `done`.
   - **Cooperative cancellation (`AgentCancelledError`):** If partial streamed text was generated, persists it with `metadata.status = "cancelled"`, marks `AgentRun` `cancelled`, and emits `status: cancelled`.
   - **Failures:** Maps `GraphRecursionError` (`recursion_limit`), `AgentError`, and unexpected exceptions to sanitized error codes/messages, marks `AgentRun` `failed`, and emits `error`.

### Cooperative Cancellation (`request_run_cancellation`)
- Sets `cancel_requested=True` in PostgreSQL (and immediately transitions `queued` runs to `cancelled` without waiting for worker pickup).
- Writes `agent:cancel:{run_id}` in Redis.
- `is_run_cancellation_requested()` checks Redis first and falls back periodically to PostgreSQL so cancellation remains reliable even during transient Redis unavailability.

---

## 5. ASGI (`uvicorn`) & Docker Services

Streaming SSE over long-lived connections would exhaust synchronous WSGI workers, so the web tier now runs asynchronously:
- **Dependencies (`app/pyproject.toml`, `app/uv.lock`):** Added `uvicorn>=0.34.0`.
- **ASGI entrypoint (`app/config/asgi.py`):** `build_asgi_application()` configures Django and wraps `ASGIStaticFilesHandler` when `settings.DEBUG` is `True`.
- **Containers (`app/Dockerfile`, `docker-compose.yml`):**
  - `web` runs `uvicorn config.asgi:application --host 0.0.0.0 --port 8000 --reload`.
  - Added dedicated `celery-ai` service running `celery -A config worker -Q ${AGENTS_CELERY_QUEUE:-ai} --loglevel=info --concurrency=${AGENTS_CELERY_CONCURRENCY:-2}`.

---

## 6. HTTP, JSON API & Async SSE Endpoints (`views.py`, `urls.py`)

Mounted under `/agents/` (`app_name = "agents"`):

| Name | Method & Path | Handler | Purpose |
| :--- | :--- | :--- | :--- |
| `agents:index` | `GET /agents/` | `AgentWorkspaceRedirectView` | Redirects to selected active workspace chat (`companies:list` if none). |
| `agents:chat` | `GET /agents/<company_id>/` | `AgentChatPageView` | Renders chat workspace with active thread list and `initial_state` JSON. |
| `agents:thread_page` | `GET /agents/<company_id>/threads/<thread_id>/` | `AgentChatPageView` | Opens a specific owned thread (raises `404` for foreign/missing threads). |
| `agents:thread_list` | `GET, POST /agents/<company_id>/api/threads/` | `AgentThreadListCreateView` | Lists active/archived owned threads or creates an empty thread (`201`). |
| `agents:thread_detail` | `GET /agents/<company_id>/api/threads/<thread_id>/` | `AgentThreadDetailView` | Returns thread metadata, active run (if any), and ordered messages. |
| `agents:thread_archive` | `POST /agents/<company_id>/api/threads/<thread_id>/archive/` | `AgentThreadArchiveView` | Soft-archives an idle owned thread. |
| `agents:chat_submit` | `POST /agents/<company_id>/api/chat/submit/` | `AgentChatSubmitView` | Validates input, persists message/run, enqueues `-Q ai`, returns `202`. |
| `agents:run_stream` | `GET /agents/<company_id>/api/runs/<run_id>/stream/` | `run_stream_view` *(async)* | Streams `text/event-stream` frames from Redis Streams with `Last-Event-ID`. |
| `agents:run_approve` | `POST /agents/<company_id>/api/runs/<run_id>/approve/` | `AgentRunApproveView` | Approves/rejects a `WAITING_APPROVAL` run (`404` IDOR, `409` duplicate, `400` mismatch), enqueues resume task (`-Q ai`), returns `202` with `stream_url` containing `?last_event_id=<cursor>`. |
| `agents:run_cancel` | `POST /agents/<company_id>/api/runs/<run_id>/cancel/` | `AgentRunCancelView` | Requests cooperative cancellation on an owned active run. |

### Security & Tenant Enforcement
- `AgentAPIActorMixin` validates session auth (`401`), active user profile & workspace membership (`403`), syncs active company selection, maps domain exceptions cleanly (`404` for IDOR/missing resources, `409` for concurrency limits, `400` for validation errors, `503` for queue dispatch failures).
- `run_stream_view` authorizes the user, active company, and run ownership inside `@sync_to_async(thread_sensitive=True)` before returning `StreamingHttpResponse` (`Cache-Control: no-cache, no-transform`, `X-Accel-Buffering: no`).

---

## 7. Interactive `AI Copilot` UI (`chat.html`, `static/agents/`, `base.html`)

- **Navigation & Focus Mode (`app/templates/base.html`, `app/templates/includes/page_category_icon.html`):** Adds the `AI Copilot` navigation entry directly under `Início` and switches `<aside>` on `/agents/.../` into an accessible `Menu` overlay drawer (`#app-sidebar-backdrop`, `Escape` dismissal, focus restoration), leaving full horizontal width for the conversation rail and message stage.
- **Responsive Workspace (`agents/templates/agents/chat.html`, `agents/static/agents/css/chat.css`):** Docked thread sidebar (`lg+`) and slide-over drawer (`< lg`), `Voltar ao Início` shortcut, structured starter prompt cards, live execution badge, tool activity pills, collapsible thinking disclosure, compacted-context pill, and auto-resizing composer with `Parar` cancellation.
- **XSS-Safe Client, HITL Cards & Reconnect (`agents/static/agents/js/`):** Split into 4 classic `defer` scripts on `window.SojaCopilot` (`chat_utils.js`, `chat_markdown.js`, `chat_approval.js`, `chat.js`). Hydrates `initial_state`, switches threads via `fetch` + `history.pushState`, renders clean `#FFFFFF`/`#E2E5DE` HITL approval cards (`Antes → Depois` diffs, double-click lock, `POST run.approve_url`), consumes `EventSource` events (`status`, `thinking`, `tool_start`, `tool_end`, `token`, `done`, `error`, `approval_required`) with `Last-Event-ID` cursor recovery (resetting `state.lastEventId` before following the resume cursor so the old `approval_required` is never replayed), and renders Markdown (headings, lists, code blocks with copy button, tables, links restricted strictly to `http:`/`https:`) purely via `document.createElement` and `textContent` with zero `innerHTML`.

---

## 8. Verification Status

All deliverables for Issue `#31` (`[15.3]`) have dedicated test suites:

| Test Suite | Covered Behavior |
| :--- | :--- |
| `agents/tests/test_models_and_admin.py` | Thread ownership immutability, `checkpoint_thread_id`, monotonic message `sequence`, `acquire_queued()` per-thread/per-user limits, DB unique constraint, admin setup. |
| `agents/tests/test_runtime_stream.py` | `RunStreamPublisher` `MAXLEN`/`EXPIRE` bounds (including live Redis test), SSE formatting, cursor sanitization, `Last-Event-ID` replay, keepalives, terminal stop. |
| `agents/tests/test_chat_service_and_tasks.py` | `submit_user_message()` transaction + `-Q ai` dispatch, queue failure marking, `run_chat_execution()` streaming/tool metadata/compaction persistence, pre-start and mid-stream cooperative cancellation. |
| `agents/tests/test_initial_config.py` | Runtime config defaults, `AGENTS_MAX_ACTIVE_RUNS_*`, `build_asgi_application()` debug vs non-debug `ASGIStaticFilesHandler` wrapping. |
| `agents/tests/test_views_and_sse.py` | HTML page context/`initial_state`, Focus Mode drawer & sidebar navigation links, XSS-safe JS/CSS static asset checks, multi-tenant IDOR `404` isolation, `409` concurrency cap response, `202` submit, cancellation endpoint, async `run_stream_view` SSE replay & terminal DB fallback. |

---

## 9. OpenRouter Provider Routing, Timeouts, SSE Hardening & Telemetry (`[15.3.1]`)

Follow-up hardening under Issue `#34` (`6eccdd4`, `ff7a2e3`) addresses intermittent upstream OpenRouter `ReadTimeout` stalls, suboptimal default host routing, mid-stream error handling, and backend-only cost/cache observability.

### Configuration (`config.settings`, `agents/conf.py`, `app/.env.example`)

| Setting / Env Var | Default | Purpose |
| :--- | :--- | :--- |
| `OPENROUTER_CHAT_FALLBACK_MODEL` | `""` | Secondary model slug used for both native `models` fallback and pre-text client failover |
| `AGENTS_REQUEST_TIMEOUT_SECONDS` | `25` | Scalar fallback timeout mapped to SDK `timeout_ms` |
| `AGENTS_CONNECT_TIMEOUT_SECONDS` | `8` | TCP/TLS/DNS connect timeout enforced by `_GranularTimeoutHTTPClient` |
| `AGENTS_READ_TIMEOUT_SECONDS` | `15` | Idle gap timeout between SSE chunks (aborts dead streams faster without capping healthy runs) |
| `AGENTS_REASONING_EFFORT` | `"low"` | Reasoning budget (`minimal`, `low`, `medium`, `high`, or `none`/`off` to disable) |
| `AGENTS_REASONING_EXCLUDE` | `1` | Keeps internal scratchpad reasoning hidden from user-facing output |
| `AGENTS_OPENROUTER_PROVIDER_ORDER` | `""` | Optional CSV of OpenRouter endpoint tags (e.g. `deepinfra/fp8,inference-net/fp8,alibaba`) |
| `AGENTS_OPENROUTER_PROVIDER_IGNORE` | `""` | Optional CSV of endpoint tags to exclude (e.g. `relace/fp8,wafer/us`) |
| `AGENTS_OPENROUTER_PROVIDER_SORT` | `""` | Optional sort strategy: `latency`, `throughput`, or `price` |
| `AGENTS_OPENROUTER_ALLOW_FALLBACKS` | `1` | Allows OpenRouter to fall back to another host if preferred tags fail |
| `AGENTS_OPENROUTER_NATIVE_MODEL_FALLBACK` | `1` | Sends `model_kwargs={"models": [primary, fallback]}` on the primary client |

### Live Benchmark Summary (`deepseek/deepseek-v4.1-flash`, 3 streaming runs/provider)
Using exact tags from `GET /api/v1/models/deepseek/deepseek-v4.1-flash/endpoints` (~2,480-token static prefix):
- **Automatic prefix caching works on all 6 tested providers** without explicit `cache_control` markers (`98.2%` cache hits on `deepinfra/fp8`, `alibaba`, and `inference-net/fp8`, reducing tool-turn cost by up to ~10×).
- Recommended balanced `.env` order: `AGENTS_OPENROUTER_PROVIDER_ORDER=deepinfra/fp8,inference-net/fp8,alibaba` (pinning `deepinfra/fp8` explicitly avoids `deepinfra/fp8/flex`) with `AGENTS_OPENROUTER_PROVIDER_IGNORE=relace/fp8,wafer/us`.
- `build_fallback_chat_model()` intentionally disables `openrouter_provider` and `models` inheritance so secondary model families (e.g. `google/gemini-2.5-flash-lite`) never receive incompatible primary provider tags, and defaults to `reasoning={"enabled": False, "exclude": cfg.reasoning_exclude}` so emergency failover responds quickly without hidden thinking delay.

### Two-Layer Fallback & SSE Hardening (`runtime/llm.py`, `base.py`, `tasks.py`, `exceptions.py`)
- **`max_retries=0` default:** Prevents `ChatOpenRouter` from silently converting `max_retries >= 1` into a `150_000ms` retry loop inside Celery `-Q ai` workers.
- **Granular HTTP timeouts:** `_GranularTimeoutHTTPClient(httpx.Client)` applies `httpx.Timeout(connect, read, write, pool)` per request so the SDK's single `timeout_ms` parameter does not overwrite separate connect vs idle-read budgets.
- **Layer 1 (OpenRouter native):** Optional `models: [primary, fallback]` handles pre-HTTP-200 router failover in a single round-trip.
- **Layer 2 (client-side in `base.py`):** Handles timeouts, network errors, chunk-level OpenRouter `ValueError` payloads, and `finish_reason == "error"` **strictly when no visible text tokens have been emitted yet** (`nonlocal emitted_any_text`), preventing glued duplicate responses.
- **Mid-stream & edge outcomes (`tasks.py`):**
  - Partial text emitted before timeout or `AgentUpstreamStreamError` is preserved with `metadata.status` (`"timeout"` or `"error"`).
  - `finish_reason == "length"` appends a concise PT-BR truncation notice and sets `metadata.truncated = True`.
  - Empty final output persists a clear PT-BR message with `metadata.status = "empty"` instead of an empty bubble.
- **Leak protection:** `_INTERNAL_ERROR_LEAK_RE` masks provider hostnames (`deepinfra`, `alibaba`, `inference-net`, `wafer`, `relace`, `fireworks`, `together`, `siliconflow`, `reka`) alongside infrastructure/env tokens.

### Prompt Prefix Caching Invariant & Internal Telemetry (`models.py`, `0002_agentrun_telemetry.py`, `admin.py`)
- **`BaseAgent.build_system_prompt()`** keeps static markdown rules (`_global_safety.md` + `chat_agent.md`) strictly before dynamic per-turn/session metadata (`Session Context`, `<conversation_summary>`), and `resolve_tools()` preserves deterministic tuple ordering so provider prefix caches stay warm.
- **`AgentRun.telemetry` (`JSONField`, read-only in Django Admin):** Persisted across `mark_succeeded()`, `mark_failed()`, and `mark_cancelled()` with: `model_requested`, `model_served`, `provider_served`, `generation_ids`, `used_fallback`, `model_calls`, `prompt_tokens`, `cached_tokens`, `completion_tokens`, `reasoning_tokens`, `estimated_cost_usd`, `ttft_ms`, `duration_ms`, `finish_reason`, `native_finish_reason`, `truncated`, and `error_code`. Also emitted as structured worker log `agent_run_telemetry`.
- **Never exposed to end users:** `views._serialize_run()` and SSE payloads exclude `telemetry` and all internal metrics.
- **SDK caveat (`openrouter==1.3.253`):** `ChatStreamChunk` drops the `provider` field from streamed chunks, so `generation_ids` (`gen-...`) are recorded to enable exact upstream lookup whenever `provider_served` is empty.
- **Decoupling:** All OpenRouter-specific client wiring remains isolated in `agents/runtime/llm.py` so migrating to direct official APIs later requires changing only that module and settings.
