# SojaCoin

[**English**](README.md) | [Português](README.pt-BR.md)

SojaCoin is an agribusiness SaaS platform designed for agricultural dealers (*revendas*), independent originators/hedgers, and rural operations in Brazil. It unifies **Barter commercial management**, **CPR Física guarantees**, **Trading grain contracts and settlements**, **warehouse soybean receiving**, and **geospatial/satellite compliance monitoring** inside a multi-tenant workspace architecture.

---

## Core Capabilities

1. **Accounts & Workspaces (`accounts`, `companies`):**
   - Self-service registration (`/accounts/signup/`) automatically provisions a **Personal Account** so independent users can manage producers, farms, plots, barter orders, CPRs, and trading contracts.
   - Users can create **Business Accounts** (`/companies/new/`) or migrate a Personal Account to a Business Account (`/companies/<company_id>/migrate/`) while keeping all existing records, unlocking branch/warehouse units and tokenized team invitations.
2. **Role & Visibility Access Control (`companies`):**
   - Two-axis team permissions controlling **record visibility** (all company records, assigned units only, or records under the member's `responsible_user` responsibility) alongside granular **module permissions** (producers, barter orders, CPRs, trading contracts, and warehouse receiving).
   - Business Account administrators can assign `responsible_user`, transfer a departing or reassigned member's portfolio atomically (preserving `created_by` audit trails and branch `unit`), and deactivate or reactivate memberships without affecting Personal Accounts.
   - Immutable access history auditing membership, permission, unit, portfolio-transfer, and workspace changes.
3. **Producer Registry (`participants`):**
   - Company-scoped rural producer and counterparty directory (`PF`/`PJ`, CPF/CNPJ normalization and validation, CEP address lookup, and branch/farm linking).
4. **Geospatial & Satellite Monitoring (`geomonitoring`):**
   - PostGIS farm and field-plot management supporting `.kml`, `.kmz`, `.geojson`, and `.zip` Shapefile imports plus interactive Leaflet map editing.
   - Local socioenvironmental compliance checks against IBAMA, SICAR/CAR, PRODES, FUNAI, and ICMBio layers.
   - Automated weekly Sentinel-2 optical indices (`NDVI`, `NDMI`, `NDRE`, `EVI`, `BSI`, `NBR`), Sentinel-1 SAR radar, annual MapBiomas / EUDR land-use history, multi-season comparisons, and on-demand Google Earth Engine vigor tile maps processed asynchronously with Celery and Redis.
5. **Barter, CPR Física & Trading Contracts (`barter`):**
   - **Barter Orders:** input packages converted to soybean bags (`60 kg/sc`), supporting multiple NF-e attachments per order via XML parsing or asynchronous OpenRouter PDF OCR.
   - **CPR Física:** guarantee titles linked to barter orders, origin farms (including EUDR alerts), and third-party creditors.
   - **Trading Contracts & Settlements:** grain purchase/sale contracts (`CCV` + credit assignment), delivery weighing tickets/statements, financial settlement allocations, and automatic abatement from confirmed warehouse receipts.
   - Daily overdue status recalculation via Celery Beat.
6. **Warehouse Soybean Receiving (`receipts`):**
   - Load receiving for Business Accounts with warehouse units, recording weighing data, quality deductions, private NF-e and weighing ticket PDFs (with optional OCR extraction), confirmation, and Barter abatement.
7. **Conversational AI Agent & Multi-Tenant Runtime (`agents`):**
   - Multi-tenant read-only tool and LangGraph runtime built on fresh PostgreSQL three-gate `ExecutionContext` checks (active user/profile, active company, active membership), mirroring Personal vs. Business Account isolation, `ALL_UNITS`/`SELECTED_UNITS`/`OWN_RECORDS` visibility, and module permissions.
   - Provides 6 domain toolkits (`Dashboard`, `Producers`, `TradingContracts`, `BarterOrders`, `CPRs`, `Geomonitoring` with spectral/SAR/phenology/EUDR analytics), 19 strict Pydantic-validated LangGraph `@tool` adapters (`READ_TOOLS`), `ChatAgent` with `PostgresSaver`/`InMemorySaver` checkpointers, `300k -> <= 25k` context compaction, durable PostgreSQL transcripts (`AgentThread`, `AgentRun`, `AgentMessage`), Celery `-Q ai` execution, and bounded Redis Streams delivered over ASGI `uvicorn` SSE.

Private user documents (invoices, CPRs, weighing tickets, and geospatial files) are stored outside public static directories in `app/private_media/`.

---

## Requirements

- **Docker & Docker Compose** (recommended: runs PostGIS 17, Redis 7, Django web server, Celery worker, OCR Celery worker, and Celery Beat).
- **For local execution without Docker:**
  - Python **3.14+** and [uv](https://docs.astral.sh/uv/getting-started/installation/).
  - Node.js and npm for the Tailwind CSS v4 build (`app/package.json`).
  - PostgreSQL + PostGIS and Redis (SQLite fallback works when `POSTGRES_HOST` is unset, without PostGIS spatial layers).
- **Optional environment variables (`app/.env`):**
  - `OPENROUTER_API_KEY`, `OPENROUTER_OCR_MODEL`, and `OPENROUTER_CHAT_MODEL`: enable structured PDF OCR extraction for NF-e invoices/weighing tickets and configure the OpenRouter chat model in `agents.conf` (alongside `AGENTS_*` runtime settings).
  - `GEE_SERVICE_ACCOUNT_EMAIL` and `GEE_PRIVATE_KEY_PATH`: enables Google Earth Engine satellite ingestion and vigor tile maps.

---

## Run with Docker Compose

From the repository root:

```bash
git clone https://github.com/ygorlima-py/sojacoin-SmartContract.git
cd sojacoin-SmartContract
docker compose up -d --build
docker compose exec web python manage.py migrate
docker compose exec web python manage.py createsuperuser
```

Services exposed by Docker Compose:
- **Web application (ASGI):** `http://127.0.0.1:8001/` via `uvicorn` (login at `/accounts/login/`, signup at `/accounts/signup/`, admin at `/admin/`)
- **PostgreSQL / PostGIS:** `127.0.0.1:5433` (configurable via `POSTGRES_HOST_PORT`)
- **Workers & scheduler:** `redis`, `celery-worker`, `celery-ocr` (`-Q ocr`), `celery-ai` (`-Q ai`), and `celery-beat` (`DatabaseScheduler`)

### Local Python Setup (Without Docker)

```bash
cd sojacoin-SmartContract/app
uv sync
npm ci
npm run css:build
uv run python manage.py migrate
uv run python manage.py createsuperuser
uv run python manage.py runserver 127.0.0.1:8001
```

Run `npm run css:build` inside `app/` whenever template styles change; the compiled `app/static/css/app.css` file is not committed.

---

## Scheduled Background Tasks (`CELERY_BEAT_SCHEDULE`)

Configured in [`app/config/settings.py`](app/config/settings.py):

- `geomonitoring-weekly-satellite` — Weekly Sentinel-2 / SAR collection (Sunday `03:00 UTC`)
- `geomonitoring-sync-geo-layers` — Weekly compliance layer synchronization (Monday `04:00 UTC`)
- `barter-daily-overdue-recalculation` — Daily overdue status updates for Barter orders and CPRs (`03:15 UTC`)
- `integrations-cleanup-ocr-temp` — Daily temporary OCR file cleanup (`03:30 UTC`)

---

## Project Structure & Documentation

- [`app/`](app/) — Django 6.1 application, Tailwind CSS v4 build, and EN / PT-BR i18n catalogs ([`app/README.md`](app/README.md)).
- [`app/accounts/`](app/accounts/README.md) — Authentication, self-service signup, password workflows, and user profile.
- **AI Agents (`app/agents/`)** — Conversational LangGraph assistant, multi-tenant tooling, persistence, and real-time streaming:
  - [`app/agents/README.md`](app/agents/README.md) — Module overview, directory layout, runtime configuration (`AGENTS_*`), and execution graph.
  - [`app/agents/docs/toolkit.md`](app/agents/docs/toolkit.md) — 6 domain toolkits, PostgreSQL `ExecutionContext`, visibility guardrails, and output schemas.
  - [`app/agents/docs/tools.md`](app/agents/docs/tools.md) — 19 strict Pydantic LangGraph `@tool` schemas (`READ_TOOLS`) and error contracts.
  - [`app/agents/docs/agent.md`](app/agents/docs/agent.md) — `BaseAgent`/`ChatAgent`, OpenRouter LLM client, `PostgresSaver`/`InMemorySaver` checkpointers, versioned prompts, and `300k -> <= 25k` context compaction.
  - [`app/agents/docs/persistence_and_streaming.md`](app/agents/docs/persistence_and_streaming.md) — PostgreSQL thread/run/message models, concurrency limits, Celery `-Q ai` orchestration, bounded Redis Streams, ASGI `uvicorn` SSE endpoints, and cooperative cancellation.
- [`app/companies/`](app/companies/docs/overview.md) — Workspaces, units/warehouses, invitations, permissions, and access history ([`docs/`](app/companies/docs/overview.md)).
- [`app/participants/`](app/participants/README.md) — Rural producer and counterparty registry.
- [`app/geomonitoring/`](app/geomonitoring/README.md) — PostGIS farm/plot mapping, socioenvironmental compliance, Sentinel-2/SAR, MapBiomas/EUDR, and GEE vigor maps.
- [`app/barter/`](app/barter/README.md) — Barter orders, NF-e invoices, CPR Física, Trading contracts, deliveries, settlements, and specs in [`app/barter/docs/`](app/barter/docs/contract.md).
- [`app/receipts/`](app/receipts/README.md) — Warehouse soybean receiving, weighing tickets, documents, and Barter settlement.
- [`app/integrations/`](app/integrations/) — OpenRouter PDF OCR (`-Q ocr`) and Google Earth Engine connectors.
- [`app/dashboard/`](app/dashboard/README.md) — Workspace metrics and permission-scoped navigation shortcuts.
- [`app/blockchain/`](app/blockchain/README.md) & [`contracts/`](contracts/README.md) — Solidity contracts, Foundry suite, and Django contract registry metadata ([Português](contracts/README.pt-BR.md), [architecture](contracts/docs/arquitetura.md)).

The interface supports Brazilian Portuguese (`pt-br`, default) and English (`en`). See [`app/README.md`](app/README.md) for CSS builds and translation commands.

## License

SojaCoin is available under the [MIT License](LICENSE).
