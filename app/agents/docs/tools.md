# Agents LangGraph `@tool` Layer Architecture & Reference

Technical documentation for the LangGraph `@tool` adapters, strict Pydantic input schemas, and server-side context bridge under `app/agents/tools/`. For underlying domain queries, multi-tenant visibility rules, and full `"data"` payload schemas, see [`toolkit.md`](./toolkit.md).

---

## 1. Design Philosophy & Layer Boundaries

`app/agents/tools/` implements the thin outer adapter layer of the two-layer tool architecture (Issue `#22`):

| Layer | Directory / File | Responsibility | Forbidden |
| :--- | :--- | :--- | :--- |
| **Domain Toolkits** | `app/agents/toolkits/*.py` | Django ORM queries, `ExecutionContext` enforcement, RBAC/visibility filtering, calculations, JSON-safe `dict` serialization | LangGraph `@tool` decorators, LLM framework coupling |
| **Tool Schemas (`types`)** | `app/agents/tools/types.py` | Strict LLM-facing Pydantic input contracts (`StrictToolInput`), enum normalization, bounds validation, concise English descriptions | Database access, tenant/user ID fields |
| **Execution Bridge (`base`)** | `app/agents/tools/base.py` | `RunnableConfig` extraction, fresh DB context loading, standardized `execute_toolkit_action`, safe exception mapping | Domain-specific queries |
| **Read Tools (`@tool`)** | `app/agents/tools/read_tools.py` | Thin `5–10` line LangGraph wrappers delegating 1:1 to read-only toolkit methods and exporting `READ_TOOLS` | Raw ORM queries, permission bypasses, write mutations |
| **Write Tools (Phase 2)** | `app/agents/tools/write_tools.py` | Thin HITL LangGraph wrappers (`create`, `update`, `cancel`) with pre-checks, masked previews, and `interrupt()` before mutation | Unconfirmed side effects, calling `interrupt()` inside `try/except` |

### Package Layout

```text
app/agents/tools/
├── __init__.py      # Exports READ_TOOLS, WRITE_TOOLS, SKILL_TOOLS, all 27 @tool functions, schemas, and helpers
├── base.py          # StrictToolInput, get_execution_context_from_config, execute_toolkit_action, format_tool_error
├── types.py         # 27 StrictToolInput Pydantic schemas and normalized Literal / bounded int aliases
├── read_tools.py    # 19 thin read-only LangGraph @tool wrappers + READ_TOOLS tuple
├── skill_tools.py   # Read-only load_skill @tool wrapper + SKILL_TOOLS tuple
└── write_tools.py   # 7 HITL write LangGraph @tool wrappers + WRITE_TOOLS tuple + is_approval_granted()
```

---

## 2. Execution & Validation Lifecycle

Every tool invocation flows through five deterministic stages:

```text
LLM Tool Call (JSON args)
  │
  ▼
1. LangGraph StructuredTool._to_args_and_kwargs / _parse_input
   ├─ Zero-arg tools (args_schema has 0 fields): ignores any extra keys cleanly -> (), {}
   └─ Parameterized tools: validates args via StrictToolInput (extra="forbid")
        └─ Invalid types/enums/extra keys -> Pydantic ValidationError
  │
  ▼
2. @tool wrapper in read_tools.py
   └─ Receives validated Python kwargs + server-injected config: RunnableConfig
  │
  ▼
3. execute_toolkit_action(config, ToolkitCls, lambda tk: tk.<method>(...))
   ├─ get_execution_context_from_config(config) -> PostgreSQL three-gate validation
   ├─ toolkit = ToolkitCls(ctx)
   └─ data = action(toolkit)
  │
  ▼
4. Normalized Envelope
   ├─ Success: {"ok": True, "data": <dict>}
   └─ Error:   format_tool_error(exc) -> {"ok": False, "error_code": "...", "error": "..."}
```

### Why `lambda tk: ...` Is Used in `read_tools.py`
`execute_toolkit_action` must:
1. Extract and validate `ExecutionContext` from PostgreSQL,
2. Instantiate `toolkit = ToolkitCls(ctx)`, and
3. Guard both steps and the domain call inside the same `try/except` block.

Passing `lambda tk: tk.<method>(...)` defers invoking the bound method until `tk` is safely constructed inside that `try/except`, while keeping static type checking and named-argument clarity without duplicating error-handling boilerplate across 19 tools.

---

## 3. Server Context Injection & Security Invariants

### Server-Only `RunnableConfig` Keys (`app/agents/tools/base.py`)
Identity and tenant scope are **never** exposed in any tool's JSON Schema (`args_schema`). Instead, the agent runtime passes them inside `RunnableConfig["configurable"]`:

| Constant | Config Key | Accepted Value | Behavior |
| :--- | :--- | :--- | :--- |
| `EXECUTION_CONTEXT_CONFIG_KEY` | `"execution_context"` | `ExecutionContext` | Re-runs `preloaded.validate_active()` before execution. |
| `USER_ID_CONFIG_KEY` | `"user_id"` | `int` (non-`bool`) | Combined with `company_id` to load fresh `ExecutionContext` from PostgreSQL via `load_execution_context(...)`. |
| `COMPANY_ID_CONFIG_KEY` | `"company_id"` | `int` (non-`bool`) | Combined with `user_id`; verified against active `Company` and active `CompanyMembership`. |

> Passing `bool` values (`True`/`False`) for `user_id` or `company_id` is explicitly rejected with `AgentContextError`.

### Three-Gate Entry Check (`agents.runtime.context`)
Before any toolkit method touches domain models, `ExecutionContext` verifies in PostgreSQL:
1. Active user account & profile (`accounts.rules.account_access.is_active_account(user)`).
2. Active `CompanyMembership` matching `(user_id, company_id)`.
3. Active `Company` (`Personal` or `Business` workspace).

### Standardized Response & Error Contract
Every tool returns a JSON-serializable `dict` envelope:

**Success:**
```json
{
  "ok": true,
  "data": { ... }
}
```

**Failure (`format_tool_error`):**
```json
{
  "ok": false,
  "error_code": "not_found",
  "error": "Registro não encontrado ou indisponível."
}
```

| Exception Class (`agents.exceptions`) | `error_code` | Returned Message Behavior |
| :--- | :--- | :--- |
| `AgentContextError` | `"context_error"` | Safe Portuguese context availability message (e.g., inactive user/membership/company or missing config). |
| `AgentPermissionError` | `"permission_denied"` | Explains missing module permission or Business Account admin restriction. |
| `AgentNotFoundError` | `"not_found"` | Always neutral `"Registro não encontrado ou indisponível."` to prevent IDOR enumeration. |
| `AgentUnsupportedOperationError` | `"unsupported_operation"` | Returned if an unimplemented optional verb is invoked on a toolkit. |
| `AgentValidationError` | `"validation_error"` | Safe domain validation message (invalid choice, ID, or range). |
| Unhandled `Exception` | `"internal_error"` | Logs full traceback server-side via `logger.exception`; returns generic `"Não foi possível concluir a consulta no momento."` with zero stack/SQL leakage. |

### LangGraph Integration Recommendations
- **Schema recovery:** Configure the graph's `ToolNode` with `handle_tool_error=True` so any Pydantic `ValidationError` (for example, when an LLM sends an out-of-range integer or unexpected argument under `extra="forbid"`) is surfaced back as a tool error message allowing self-correction on the next turn.
- **Zero-argument tools (`get_dashboard_summary`, `get_geomonitoring_summary`):** LangChain Core's `BaseTool._to_args_and_kwargs` short-circuits zero-field `BaseModel` schemas to `(), {}`, meaning any stray arguments sent by an LLM are discarded prior to execution while direct `model_validate(...)` on `DashboardSummaryInput` / `GeomonitoringSummaryInput` still rejects unknown fields.
- **Parallel tool calls:** All 19 read tools are stateless and side-effect free, making them safe for parallel execution when supported by the model/provider (e.g., DeepSeek V4 Flash via OpenRouter).

---

## 4. Shared Schema Types & Normalizers (`app/agents/tools/types.py`)

All 19 input classes inherit from `StrictToolInput`:
```python
class StrictToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
```

### Reusable Type Aliases

| Alias | Underlying Constraint / Normalization | Purpose |
| :--- | :--- | :--- |
| `OptionalCleanStr` | `Annotated[str, Field(max_length=120)] \| None`; strips whitespace and coerces `""` -> `None` | Free-text `search` filters |
| `OptionalCropYearStr` | `Annotated[str, Field(max_length=32)] \| None`; strips whitespace and coerces `""` -> `None` | Brazilian crop season strings (e.g., `"2025/2026"`) |
| `PositiveStrictInt` | `StrictInt` with `ge=1` (rejects `bool`, `float`, `str`, `<= 0`) | Entity primary keys (`participant_id`, `contract_id`, `order_id`, `cpr_id`, `farm_id`, `plot_id`, `unit_id`) |
| `ToolLimitInt` | `StrictInt` with `ge=1` (upper bound enforced dynamically by `BaseDomainToolkit.clamp_limit`) | Pagination `limit` clamped against `AGENTS_TOOL_MAX_LIMIT` (default `20`, fallback `AGENTS_TOOL_DEFAULT_LIMIT=10`) |
| `LookbackDaysInt` | `StrictInt` with `ge=14, le=730` | Spectral/SAR lookback window in `get_plot_temporal_analysis` |
| `SeasonsBackInt` | `StrictInt` with `ge=1, le=10` | Historical seasons window in `compare_plot_seasons` |

### Normalized `Literal` Filter Types
Choice validators strip whitespace and normalize case prior to `Literal` validation (empty strings normalize to `None` on optional fields):

| Type Alias | Normalized Case | Allowed Values |
| :--- | :--- | :--- |
| `ProducerStatusFilter` | lowercase | `"active"`, `"inactive"`, `"all"` |
| `PersonTypeFilter` | uppercase | `"PF"`, `"PJ"` |
| `StateUFFilter` | uppercase | All 27 Brazilian states (`"AC"`..`"TO"`, `Unit.BrazilianState`) |
| `CurrencyFilter` | uppercase | `"BRL"`, `"USD"` |
| `ContractStatusFilter` | lowercase | `"active"`, `"partial_delivery"`, `"delivered"`, `"settled"`, `"canceled"` |
| `ContractHolderFilter` | lowercase | `"producer"`, `"revenda"` |
| `BarterOrderStatusFilter` | lowercase | `"draft"`, `"active"`, `"partial_delivery"`, `"settled"`, `"defaulted"`, `"canceled"` |
| `DeliveryModeFilter` | lowercase | `"own_unit"`, `"external_trading"` |
| `CPRStatusFilter` | lowercase | `"open"`, `"partial"`, `"settled"`, `"overdue"`, `"canceled"` |
| `CPRModalityFilter` | lowercase | `"physical"`, `"financial"` |
| `ComplianceStatusFilter` | lowercase | `"clean"`, `"warning"`, `"blocked"`, `"unchecked"` |
| `PlotAlertLevelFilter` | lowercase | `"none"`, `"info"`, `"warning"`, `"critical"` |
| `PlotCoverageStageFilter` | lowercase | `"no_reading"`, `"bare_soil"`, `"emergence"`, `"vegetative"`, `"dense_canopy"` |

---

## 5. Complete Catalog of Read-Only Tools (`READ_TOOLS`)

`agents.tools.read_tools.READ_TOOLS` exports **19 tools** across **6 domains**, paired 1:1 with schemas in `agents.tools.types` and methods in `agents.toolkits`:

| # | Domain | `@tool` Name | Input Schema (`types.py`) | Delegates To (`toolkits/`) |
| :-: | :--- | :--- | :--- | :--- |
| 1 | Dashboard | `get_dashboard_summary` | `DashboardSummaryInput` | `DashboardToolkit.summary()` |
| 2 | Producers | `list_producers` | `ProducerListInput` | `ProducerToolkit.list(...)` |
| 3 | Producers | `get_producer` | `ProducerDetailInput` | `ProducerToolkit.get(...)` |
| 4 | Contracts | `get_contracts_summary` | `ContractSummaryInput` | `TradingContractToolkit.summary(...)` |
| 5 | Contracts | `list_contracts` | `ContractListInput` | `TradingContractToolkit.list(...)` |
| 6 | Contracts | `get_contract` | `ContractDetailInput` | `TradingContractToolkit.get(...)` |
| 7 | Barter Orders | `get_barter_orders_summary` | `BarterOrderSummaryInput` | `BarterOrderToolkit.summary(...)` |
| 8 | Barter Orders | `list_barter_orders` | `BarterOrderListInput` | `BarterOrderToolkit.list(...)` |
| 9 | Barter Orders | `get_barter_order` | `BarterOrderDetailInput` | `BarterOrderToolkit.get(...)` |
| 10 | CPRs | `get_cprs_summary` | `CPRSummaryInput` | `CPRToolkit.summary(...)` |
| 11 | CPRs | `list_cprs` | `CPRListInput` | `CPRToolkit.list(...)` |
| 12 | CPRs | `get_cpr` | `CPRDetailInput` | `CPRToolkit.get(...)` |
| 13 | Geomonitoring | `get_geomonitoring_summary` | `GeomonitoringSummaryInput` | `GeomonitoringToolkit.summary()` |
| 14 | Geomonitoring | `list_farms` | `GeomonitoringFarmListInput` | `GeomonitoringToolkit.list_farms(...)` |
| 15 | Geomonitoring | `list_plots` | `GeomonitoringPlotListInput` | `GeomonitoringToolkit.list_plots(...)` |
| 16 | Geomonitoring | `get_farm_analysis` | `GeomonitoringFarmAnalysisInput` | `GeomonitoringToolkit.get_farm_analysis(...)` |
| 17 | Geomonitoring | `get_plot_temporal_analysis` | `GeomonitoringPlotTemporalInput` | `GeomonitoringToolkit.get_plot_temporal_analysis(...)` |
| 18 | Geomonitoring | `compare_plot_seasons` | `GeomonitoringPlotSeasonsInput` | `GeomonitoringToolkit.compare_plot_seasons(...)` |
| 19 | Geomonitoring | `get_plot_compliance` | `GeomonitoringPlotComplianceInput` | `GeomonitoringToolkit.get_plot_compliance(...)` |

---

### 5.1 Dashboard

#### `get_dashboard_summary`
- **Schema:** `DashboardSummaryInput` (no arguments)
- **Delegates to:** `DashboardToolkit.summary()`
- **Description:** Return workspace operational summary: KPIs for producers, barter orders, CPRs, contracts, and permitted receipts.
- **Permission & Scoping:** Respects `effective_visibility_scope`; `"receipts"` is `null` unless the member is an active Administrator or holds unit/receiving receipt permission.

---

### 5.2 Producers (`participants.Participant`)

#### `list_producers`
- **Schema:** `ProducerListInput`
- **Delegates to:** `ProducerToolkit.list(...)`
- **Parameters:**

| Parameter | Type | Default | Constraint / Notes |
| :--- | :--- | :--- | :--- |
| `search` | `OptionalCleanStr` | `None` | Matches name, trade name, city, email, or normalized CPF/CNPJ. |
| `status` | `ProducerStatusFilter` | `"active"` | `"active"`, `"inactive"`, or `"all"`. |
| `person_type` | `PersonTypeFilter \| None` | `None` | `"PF"` or `"PJ"`. |
| `state_uf` | `StateUFFilter \| None` | `None` | Valid 2-letter Brazilian UF. |
| `unit_id` | `PositiveStrictInt \| None` | `None` | Filters linked branch unit (returns empty under `SELECTED_UNITS` if `unit_id` is unassigned). |
| `limit` | `ToolLimitInt \| None` | `None` | Integer `>= 1`; clamped to `AGENTS_TOOL_MAX_LIMIT`. |

#### `get_producer`
- **Schema:** `ProducerDetailInput`
- **Delegates to:** `ProducerToolkit.get(participant_id=...)`
- **Parameters:**

| Parameter | Type | Default | Constraint / Notes |
| :--- | :--- | :--- | :--- |
| `participant_id` | `PositiveStrictInt` | *(required)* | Positive integer producer ID; returns neutral `not_found` if out of scope. |

---

### 5.3 Trading Contracts (`barter.TradingContract`)

#### `get_contracts_summary`
- **Schema:** `ContractSummaryInput`
- **Delegates to:** `TradingContractToolkit.summary(...)`
- **Parameters:**

| Parameter | Type | Default | Constraint / Notes |
| :--- | :--- | :--- | :--- |
| `crop_year` | `OptionalCropYearStr` | `None` | Optional crop season filter (e.g., `"2025/2026"`). |
| `status` | `ContractStatusFilter \| None` | `None` | `"active"`, `"partial_delivery"`, `"delivered"`, `"settled"`, or `"canceled"`. |

#### `list_contracts`
- **Schema:** `ContractListInput`
- **Delegates to:** `TradingContractToolkit.list(...)`
- **Parameters:**

| Parameter | Type | Default | Constraint / Notes |
| :--- | :--- | :--- | :--- |
| `search` | `OptionalCleanStr` | `None` | Matches contract number, crop season, producer name/CPF/CNPJ, or buyer trading company. |
| `status` | `ContractStatusFilter \| None` | `None` | `"active"`, `"partial_delivery"`, `"delivered"`, `"settled"`, or `"canceled"`. |
| `crop_year` | `OptionalCropYearStr` | `None` | Crop season filter. |
| `contract_holder` | `ContractHolderFilter \| None` | `None` | `"producer"` or `"revenda"`. |
| `participant_id` | `PositiveStrictInt \| None` | `None` | Filters contracts linked to a visible producer. |
| `currency` | `CurrencyFilter \| None` | `None` | `"BRL"` or `"USD"`. |
| `limit` | `ToolLimitInt \| None` | `None` | Integer `>= 1`; clamped to `AGENTS_TOOL_MAX_LIMIT`. |

#### `get_contract`
- **Schema:** `ContractDetailInput`
- **Delegates to:** `TradingContractToolkit.get(contract_id=...)`
- **Parameters:**

| Parameter | Type | Default | Constraint / Notes |
| :--- | :--- | :--- | :--- |
| `contract_id` | `PositiveStrictInt` | *(required)* | Positive integer contract ID; masks out-of-scope nested farms/orders. |

---

### 5.4 Barter Orders (`barter.BarterOrder`)

#### `get_barter_orders_summary`
- **Schema:** `BarterOrderSummaryInput`
- **Delegates to:** `BarterOrderToolkit.summary(...)`
- **Parameters:**

| Parameter | Type | Default | Constraint / Notes |
| :--- | :--- | :--- | :--- |
| `crop_year` | `OptionalCropYearStr` | `None` | Optional crop season filter. |
| `status` | `BarterOrderStatusFilter \| None` | `None` | `"draft"`, `"active"`, `"partial_delivery"`, `"settled"`, `"defaulted"`, or `"canceled"`. |
| `delivery_mode` | `DeliveryModeFilter \| None` | `None` | `"own_unit"` or `"external_trading"`. |

#### `list_barter_orders`
- **Schema:** `BarterOrderListInput`
- **Delegates to:** `BarterOrderToolkit.list(...)`
- **Parameters:**

| Parameter | Type | Default | Constraint / Notes |
| :--- | :--- | :--- | :--- |
| `search` | `OptionalCleanStr` | `None` | Matches order number, crop season, or producer name. |
| `status` | `BarterOrderStatusFilter \| None` | `None` | `"draft"`, `"active"`, `"partial_delivery"`, `"settled"`, `"defaulted"`, or `"canceled"`. |
| `delivery_mode` | `DeliveryModeFilter \| None` | `None` | `"own_unit"` or `"external_trading"`. |
| `crop_year` | `OptionalCropYearStr` | `None` | Crop season filter. |
| `participant_id` | `PositiveStrictInt \| None` | `None` | Filters orders linked to a visible producer. |
| `currency` | `CurrencyFilter \| None` | `None` | `"BRL"` or `"USD"`. |
| `overdue_only` | `StrictBool` | `False` | When `True`, restricts results to overdue or defaulted orders. |
| `limit` | `ToolLimitInt \| None` | `None` | Integer `>= 1`; clamped to `AGENTS_TOOL_MAX_LIMIT`. |

#### `get_barter_order`
- **Schema:** `BarterOrderDetailInput`
- **Delegates to:** `BarterOrderToolkit.get(order_id=...)`
- **Parameters:**

| Parameter | Type | Default | Constraint / Notes |
| :--- | :--- | :--- | :--- |
| `order_id` | `PositiveStrictInt` | *(required)* | Positive integer barter order ID; masks out-of-scope linked contracts/CPRs/receipts. |

---

### 5.5 CPR Guarantees (`barter.CPR`)

#### `get_cprs_summary`
- **Schema:** `CPRSummaryInput`
- **Delegates to:** `CPRToolkit.summary(...)`
- **Parameters:**

| Parameter | Type | Default | Constraint / Notes |
| :--- | :--- | :--- | :--- |
| `crop_year` | `OptionalCropYearStr` | `None` | Optional crop season filter. |
| `status` | `CPRStatusFilter \| None` | `None` | `"open"`, `"partial"`, `"settled"`, `"overdue"`, or `"canceled"`. |

#### `list_cprs`
- **Schema:** `CPRListInput`
- **Delegates to:** `CPRToolkit.list(...)`
- **Parameters:**

| Parameter | Type | Default | Constraint / Notes |
| :--- | :--- | :--- | :--- |
| `search` | `OptionalCleanStr` | `None` | Matches CPR number, crop season, or issuer name. |
| `status` | `CPRStatusFilter \| None` | `None` | `"open"`, `"partial"`, `"settled"`, `"overdue"`, or `"canceled"`. |
| `modality` | `CPRModalityFilter \| None` | `None` | `"physical"` or `"financial"`. |
| `crop_year` | `OptionalCropYearStr` | `None` | Crop season filter. |
| `unregistered_only` | `StrictBool` | `False` | When `True`, restricts to CPRs pending registry formalization. |
| `participant_id` | `PositiveStrictInt \| None` | `None` | Filters CPRs linked to a visible producer. |
| `limit` | `ToolLimitInt \| None` | `None` | Integer `>= 1`; clamped to `AGENTS_TOOL_MAX_LIMIT`. |

#### `get_cpr`
- **Schema:** `CPRDetailInput`
- **Delegates to:** `CPRToolkit.get(cpr_id=...)`
- **Parameters:**

| Parameter | Type | Default | Constraint / Notes |
| :--- | :--- | :--- | :--- |
| `cpr_id` | `PositiveStrictInt` | *(required)* | Positive integer CPR ID; masks out-of-scope linked orders/settlement contracts. |

---

### 5.6 Geomonitoring & Agronomic Analytics (`geomonitoring`)

All Geomonitoring tools enforce tenant isolation (`company_id == ctx.company_id`, never mixing standalone `company=None` records into workspace queries) and strip raw GeoJSON polygon coordinates to preserve token budgets.

#### `get_geomonitoring_summary`
- **Schema:** `GeomonitoringSummaryInput` (no arguments)
- **Delegates to:** `GeomonitoringToolkit.summary()`

#### `list_farms`
- **Schema:** `GeomonitoringFarmListInput`
- **Delegates to:** `GeomonitoringToolkit.list_farms(...)`
- **Parameters:**

| Parameter | Type | Default | Constraint / Notes |
| :--- | :--- | :--- | :--- |
| `participant_id` | `PositiveStrictInt \| None` | `None` | Filters farms linked to a visible producer. |
| `state_uf` | `StateUFFilter \| None` | `None` | Valid 2-letter Brazilian UF. |
| `search` | `OptionalCleanStr` | `None` | Matches farm name, CAR code, municipality, or producer. |
| `limit` | `ToolLimitInt \| None` | `None` | Integer `>= 1`; clamped to `AGENTS_TOOL_MAX_LIMIT`. |

#### `list_plots`
- **Schema:** `GeomonitoringPlotListInput`
- **Delegates to:** `GeomonitoringToolkit.list_plots(...)`
- **Parameters:**

| Parameter | Type | Default | Constraint / Notes |
| :--- | :--- | :--- | :--- |
| `farm_id` | `PositiveStrictInt \| None` | `None` | Filters plots inside a visible farm. |
| `participant_id` | `PositiveStrictInt \| None` | `None` | Filters plots across a visible producer's farms. |
| `compliance_status` | `ComplianceStatusFilter \| None` | `None` | `"clean"`, `"warning"`, `"blocked"`, or `"unchecked"`. |
| `alert_level` | `PlotAlertLevelFilter \| None` | `None` | `"none"`, `"info"`, `"warning"`, or `"critical"`. |
| `coverage_stage` | `PlotCoverageStageFilter \| None` | `None` | `"no_reading"`, `"bare_soil"`, `"emergence"`, `"vegetative"`, or `"dense_canopy"`. |
| `eudr_only` | `StrictBool` | `False` | When `True`, returns only plots with post-2020 deforestation alerts (EUDR). |
| `search` | `OptionalCleanStr` | `None` | Matches plot name, crop, crop season, or farm name. |
| `limit` | `ToolLimitInt \| None` | `None` | Integer `>= 1`; clamped to `AGENTS_TOOL_MAX_LIMIT`. |

#### `get_farm_analysis`
- **Schema:** `GeomonitoringFarmAnalysisInput`
- **Delegates to:** `GeomonitoringToolkit.get_farm_analysis(farm_id=...)`
- **Parameters:**

| Parameter | Type | Default | Constraint / Notes |
| :--- | :--- | :--- | :--- |
| `farm_id` | `PositiveStrictInt` | *(required)* | Positive integer farm ID; returns weighted compliance, attention queue, MAD outliers, and NDVI trend. |

#### `get_plot_temporal_analysis`
- **Schema:** `GeomonitoringPlotTemporalInput`
- **Delegates to:** `GeomonitoringToolkit.get_plot_temporal_analysis(...)`
- **Parameters:**

| Parameter | Type | Default | Constraint / Notes |
| :--- | :--- | :--- | :--- |
| `plot_id` | `PositiveStrictInt` | *(required)* | Positive integer plot ID. |
| `lookback_days` | `LookbackDaysInt` | `180` | Temporal lookback window (`14..730` days). |

#### `compare_plot_seasons`
- **Schema:** `GeomonitoringPlotSeasonsInput`
- **Delegates to:** `GeomonitoringToolkit.compare_plot_seasons(...)`
- **Parameters:**

| Parameter | Type | Default | Constraint / Notes |
| :--- | :--- | :--- | :--- |
| `plot_id` | `PositiveStrictInt` | *(required)* | Positive integer plot ID. |
| `seasons_back` | `SeasonsBackInt` | `5` | Number of historical crop seasons (`1..10`). |

#### `get_plot_compliance`
- **Schema:** `GeomonitoringPlotComplianceInput`
- **Delegates to:** `GeomonitoringToolkit.get_plot_compliance(plot_id=...)`
- **Parameters:**

| Parameter | Type | Default | Constraint / Notes |
| :--- | :--- | :--- | :--- |
| `plot_id` | `PositiveStrictInt` | *(required)* | Positive integer plot ID; returns overlap dossier and post-2020 MapBiomas/EUDR land-use trajectory. |

---

## 6. Human-in-the-Loop Write Tools (`WRITE_TOOLS`)

`agents.tools.write_tools.WRITE_TOOLS` exports **7 write tools** gated by explicit module permissions (`BaseAgent.list_write_tool_specs()` with `is_write_action=True`) and LangGraph `interrupt()` confirmation:

| # | `@tool` Name | Input Schema (`types.py`) | Required Permission | Delegates To (`toolkits/`) |
| :-: | :--- | :--- | :--- | :--- |
| 1 | `create_producer` | `ProducerCreateInput` | `can_manage_producers` | `ProducerToolkit.create(...)` |
| 2 | `update_producer` | `ProducerUpdateInput` | `can_manage_producers` | `ProducerToolkit.update(...)` |
| 3 | `create_farm` | `FarmCreateInput` | `can_manage_producers` | `GeomonitoringToolkit.create(...)` |
| 4 | `update_farm` | `FarmUpdateInput` | `can_manage_producers` | `GeomonitoringToolkit.update(...)` |
| 5 | `cancel_barter_order` | `BarterOrderCancelInput` | `can_manage_orders` | `BarterOrderToolkit.cancel(...)` |
| 6 | `cancel_cpr` | `CPRCancelInput` | `can_manage_cprs` | `CPRToolkit.cancel(...)` |
| 7 | `cancel_trading_contract` | `ContractCancelInput` | `can_manage_contracts` | `TradingContractToolkit.cancel(...)` |

### Additional Shared Aliases (`types.py`)
- `OptionalShortText`: optional `str` (`max_length=200`), strips whitespace and coerces `""` -> `None`.
- `OptionalNotesText`: optional `str` (`max_length=2000`), strips whitespace and coerces `""` -> `None`.
- `CarStatusFilter`: lowercase `Literal["not_informed", "active", "pending", "suspended", "canceled"]`.

### Mandatory Security & LangGraph Invariants
1. **First-parameter `config: RunnableConfig` (never `| None = None`):** All `@tool` wrappers declare `config: RunnableConfig` as their first parameter without a default or `None` union so `langchain-core` reliably injects server-side execution context (especially with `from __future__ import annotations`).
2. **Pre-check before `interrupt()`:** Each wrapper checks live module permission, record visibility scope (returning neutral `not_found` for IDOR targets), diff non-emptiness (for updates), and domain cancel block reasons (`get_barter_order_cancel_block_reason`, `get_cpr_cancel_block_reason`, `get_trading_contract_cancel_block_reason`) inside `try/except Exception` *before* pausing.
3. **`interrupt(preview)` outside `try/except Exception`:** Calling `interrupt(preview)` outside exception handling ensures LangGraph's `GraphInterrupt` is never swallowed. Previews mask CPF/CNPJ digits and render `Antes → Depois` diffs on updates.
4. **Strict resume interpretation (`is_approval_granted`):** Only `True` or `{"approved": True}` authorizes execution; any other payload returns `{"ok": False, "cancelled": True, "error_code": "approval_rejected", "error": "Ação cancelada pelo usuário. Nenhuma alteração foi realizada."}` with zero DB mutation.
5. **Fresh permission revalidation on resume:** After `interrupt()` resumes, mutations always run through `execute_toolkit_action(...)` against a fresh PostgreSQL `ExecutionContext` (and `run_chat_resume()` verifies `_ACTION_REQUIRED_PERMISSIONS` before resuming the graph), blocking execution with `error_code="permission_revoked"` if access was removed while awaiting approval.

---

## 7. Progressive-Disclosure Skill Tool (`SKILL_TOOLS`)

`agents.tools.skill_tools.SKILL_TOOLS` exports **1 read-only tool** (`load_skill`) backed by `agents.skills.loader`:
- **Schema:** `LoadSkillInput` (`extra="forbid"`, `skill_name: str` `1..64` chars).
- **Execution:** Re-validates `ExecutionContext` via `get_execution_context_from_config(config)`, checks the allowlisted in-memory registry (`app/agents/skills/<name>/SKILL.md`), and returns `{"ok": True, "data": {"name", "description", "instructions"}}` or neutral `not_found` (`"Roteiro de análise não encontrado ou indisponível."`).
- **Scope:** Strictly task-specific Markdown playbooks — does **not** filter or hide domain tools.

---

## 8. Automated Test Coverage & Verification

Tool-layer and HITL tests live alongside toolkit tests inside `app/agents/tests/`:

| Test Module | Coverage |
| :--- | :--- |
| `test_tool_foundation.py` | Three-gate `ExecutionContext` enforcement, `RunnableConfig` extraction, safe error formatting, permissive base hooks, and scope helpers. |
| `test_tool_types.py` | Field-by-field signature parity with every toolkit method, `extra="forbid"` rejection across schemas, zero identity/tenant properties in JSON schemas, enum normalization, strict integer/bool typing, and length/range bounds. |
| `test_read_tools.py` | `READ_TOOLS` catalog completeness (19 tools), end-to-end `tool.invoke(...)` execution with JSON-serializability checks, missing/deactivated context error envelopes, Personal vs. Business isolation, neutral IDOR (`not_found`), and `@override_settings(AGENTS_TOOL_MAX_LIMIT=1)` clamping. |
| `test_toolkit_writes.py` | Permission gating, cross-tenant/out-of-scope neutral `AgentNotFoundError`, patch merge + `changes` diff, farm coordinate/sentinel updates (`farms._UNSET`), and cancel delegation on all 5 writable toolkits. |
| `test_write_tools.py` | `WRITE_TOOLS` catalog (7 tools), `extra="forbid"` + zero identity fields, `RunnableConfig` injection, pre-check blocking (IDOR/ineligible cancels) before `interrupt()`, masked CPF/CNPJ previews, `is_approval_granted`, rejection without mutation, and approved execution. |
| `test_hitl_flow.py` | End-to-end `interrupt()` -> `WAITING_APPROVAL` persistence -> `approval_required` SSE -> `decide_run_approval()` idempotency/400/404/409 checks -> reject vs. approve resume cursor + fresh permission revocation blocking (`permission_revoked`). |
| `test_skills.py` | Strict `SKILL.md` frontmatter parser, symlink/path-traversal guards, deterministic `<available_skills>` ordering, `LoadSkillInput` + `load_skill` tool execution, prefix-caching prompt placement, and validation of all 5 built-in playbooks. |

Run the full validation suite with:

```bash
docker compose exec -T web python manage.py check && \
docker compose exec -T web python manage.py test agents -v 2
```
