# Frontend development

Run these commands from the `app` directory. Install the JavaScript dependencies
with `npm ci`, and install the Python dependencies with `uv sync`.

Generate the Tailwind CSS once:

```bash
npm run css:build
```

During frontend development, keep the following command running in a separate
terminal to rebuild the CSS when templates change:

```bash
npm run css:watch
```

The source is `static/src/input.css`; the generated file is
`static/css/app.css`. Tailwind scans the Django application directory, including
templates inside individual apps. The generated CSS is not committed, so run
the build after installing dependencies and before deploying.

With `DEBUG=True`, Django's development server serves the static files. For
deployment, build the CSS first, then gather all static files:

```bash
npm run css:build
uv run python manage.py collectstatic --noinput
```

The collected output is `staticfiles/`. Configure the deployment's web server
or static-file service to serve that directory at `STATIC_URL`. Uploaded user
documents are separate from these static files.

## Environment variables

Optional settings read from `app/.env` during local development:

- `OPENROUTER_API_KEY`, `OPENROUTER_OCR_MODEL`, and `OPENROUTER_CHAT_MODEL`: enable structured PDF OCR extraction for NF-e invoices and weighing tickets via `integrations.ocr`, and configure the LLM chat model in `agents.conf` (alongside `AGENTS_*` runtime settings documented in [`agents/README.md`](agents/README.md)).
- `GEE_SERVICE_ACCOUNT_EMAIL` and `GEE_PRIVATE_KEY_PATH`: enable Google Earth Engine satellite ingestion and vigor tile maps via `integrations.satellite`.
- `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_HOST`, `POSTGRES_PORT`: enable PostGIS persistence (`geomonitoring` spatial layers); when `POSTGRES_HOST` is unset, Django falls back to local `db.sqlite3`.
- `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND`, `REDIS_CACHE_URL`: configure Redis for Celery workers, OCR Claim-Check tracking, and Beat schedules.

## Interface languages

The interface supports Brazilian Portuguese (`pt-br`, the default) and English
(`en`). Use the language selector in the page header; the choice is stored in a
browser cookie and does not change URLs or account data. Uploaded PDFs remain in
the form and language in which they were created.

When adding user-facing text, mark Django templates with `{% translate %}` and
Python strings with `gettext` or `gettext_lazy`. Mark browser messages with
`gettext()` from Django's JavaScript catalog. Keep model values, permissions,
and stored documents unchanged.

From this directory, refresh the catalogs with Django's GNU gettext commands:

```bash
uv run django-admin makemessages -l en -d django
uv run django-admin makemessages -l pt_BR -d django
uv run django-admin makemessages -l en -d djangojs
uv run django-admin makemessages -l pt_BR -d djangojs
uv run django-admin compilemessages
```

Review the `msgstr` values in `locale/`, then compile again. GNU gettext must
be installed for `makemessages` and `compilemessages`.

## Django apps

- `accounts`: authentication, self-service signup (`/accounts/signup/`), user profile, and password workflows. See [`accounts/README.md`](accounts/README.md).
- `agents`: conversational LangGraph AI assistant, fresh PostgreSQL `ExecutionContext`, 6 read-only domain toolkits, 19 strict Pydantic LangGraph `@tool` wrappers (`READ_TOOLS`), durable chat persistence, Celery `-Q ai` execution, and bounded Redis Streams + ASGI SSE endpoints:
  - [`agents/README.md`](agents/README.md) — App overview, runtime configuration, and architecture summary.
  - [`agents/docs/toolkit.md`](agents/docs/toolkit.md) — Domain toolkits, visibility filters, and output payload schemas.
  - [`agents/docs/tools.md`](agents/docs/tools.md) — Pydantic input types and `@tool` wrapper contracts.
  - [`agents/docs/agent.md`](agents/docs/agent.md) — `BaseAgent`/`ChatAgent`, OpenRouter client, checkpointers, prompts, and `300k -> <= 25k` compaction.
  - [`agents/docs/persistence_and_streaming.md`](agents/docs/persistence_and_streaming.md) — Models, concurrency caps, Celery `-Q ai`, Redis Streams, ASGI SSE endpoints, and cooperative cancellation.
- `barter`: barter orders, multi-NF-e invoices, CPR guarantees, Trading contracts, deliveries, settlements, and overdue Beat jobs. See [`barter/README.md`](barter/README.md).
- `blockchain`: contract registry and transaction reconciliation metadata. See [`blockchain/README.md`](blockchain/README.md).
- `companies`: Personal & Business workspaces, units/warehouses, invitations, 2-axis permissions, portfolio ownership & transfers, member activation controls, and immutable access history. See [`companies/docs/overview.md`](companies/docs/overview.md).
- `dashboard`: workspace-scoped operational metrics and permission-filtered shortcuts. See [`dashboard/README.md`](dashboard/README.md).
- `geomonitoring`: PostGIS farm/plot mapping, socioenvironmental compliance, Sentinel-2/SAR monitoring, MapBiomas/EUDR, and GEE vigor maps. See [`geomonitoring/README.md`](geomonitoring/README.md).
- `integrations`: OpenRouter structured PDF OCR (`-Q ocr` Claim-Check pipeline) and Google Earth Engine satellite connectors.
- `participants`: company-scoped producer and counterparty registry. See [`participants/README.md`](participants/README.md).
- `receipts`: warehouse soybean load receiving, weighing tickets, private PDFs, and Barter settlement. See [`receipts/README.md`](receipts/README.md).
