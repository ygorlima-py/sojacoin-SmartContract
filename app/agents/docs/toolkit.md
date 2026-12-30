# Agents Toolkits Architecture & Method Schemas

Reference documentation for domain toolkits inside `app/agents/toolkits/`. Toolkits hold all database queries, multi-tenant visibility filters, business calculations, and authorization checks, returning clean JSON-serializable `dict` payloads.

---

## 1. Base Contract (`BaseDomainToolkit`)

Defined in `app/agents/toolkits/base.py` and backed by `ExecutionContext` (`app/agents/runtime/context.py`).

### Execution Entry Gate
Every toolkit instantiation validates `ExecutionContext` against PostgreSQL:
1. Active user account and profile (`accounts.rules.account_access.is_active_account(user)`).
2. Active `CompanyMembership` for `(user_id, company_id)`.
3. Active `Company` (`Personal` or `Business` workspace).

### Permissive Operation Hooks
`BaseDomainToolkit` defines standardized optional methods without `@abstractmethod`, so subclasses implement only the operations that fit their domain. Calling an unimplemented method raises `AgentUnsupportedOperationError` (subclass of `NotImplementedError` and `AgentError`):
- Read hooks: `list(**kwargs)`, `get(**kwargs)`, `summary(**kwargs)`
- Write hooks: `create(**kwargs)`, `update(**kwargs)`, `cancel(**kwargs)`

### Shared Security & Guardrail Helpers
| Helper | Purpose |
| :--- | :--- |
| `scoped_queryset(qs, company_field="company_id", unit_field="unit_id", owner_field="responsible_user_id")` | Filters `qs` to `ctx.company_id`, then applies `visible_queryset_for_membership` (`ALL_UNITS`, `SELECTED_UNITS`, or `OWN_RECORDS` via `responsible_user_id`). |
| `scoped_participants(qs=None)` | Filters `Participant` records via `visible_participants_for_membership` (M2M `units` for `SELECTED_UNITS`, `responsible_user_id` for `OWN_RECORDS`). |
| `require_permission(flag_name)` | Checks `has_module_permission(ctx.membership, flag_name)` and raises `AgentPermissionError` on denial. |
| `require_business_workspace()` | Rejects `Company.WorkspaceType.PERSONAL` workspaces with `AgentPermissionError`. |
| `require_corporate_ownership_admin()` | Requires active `ADMINISTRATOR` in a `WorkspaceType.COMPANY` Business Account. |
| `clamp_limit(limit=None)` | Uses `AGENTS_TOOL_DEFAULT_LIMIT` (`10`) when omitted and bounds integers to `[1, AGENTS_TOOL_MAX_LIMIT]` (`20`), rejecting booleans/non-integers. |
| `validate_positive_id(value, error_message)` | Validates a strictly positive integer primary key (rejecting `bool`/non-integers) or raises `AgentValidationError`. |
| `format_validation_error(error)` | Flattens a Django `ValidationError` into a safe user-facing Portuguese string. |
| `not_found(message=None)` / `get_object_or_not_found(qs, **lookup)` | Raises neutral `AgentNotFoundError("Registro não encontrado ou indisponível.")` without confirming out-of-scope existence. |

---

## 2. `DashboardToolkit` (`app/agents/toolkits/dashboard.py`)

**Implemented methods:** `summary`

Reuses `dashboard.services.build_operational_summary(company, membership)` and strips HTML UI metadata (icons, URLs, quick links).

### `DashboardToolkit.summary()`
- **Parameters:** None.
- **Authorization & Scoping:** All metrics respect `effective_visibility_scope` (`ALL_UNITS` / `SELECTED_UNITS` / `OWN_RECORDS`). Warehouse `receipts` data is populated only when `can_browse_receipts` or `is_company_administrator` is true; otherwise `"receipts": null`.
- **Return Schema:**
```json
{
  "workspace": {
    "name": "string",
    "workspace_type": "personal | company",
    "visibility_scope": "all_units | selected_units | own_records",
    "is_admin": "boolean"
  },
  "counts": {
    "producers": "integer",
    "active_orders": "integer",
    "overdue_orders": "integer",
    "open_cprs": "integer",
    "overdue_cprs": "integer",
    "active_contracts": "integer"
  },
  "alerts": [
    {
      "code": "overdue_orders | overdue_cprs | receipts_needs_review | receipts_pending",
      "label": "string",
      "count": "integer (> 0)",
      "severity": "high | medium"
    }
  ],
  "receipts": {
    "confirmed": "integer",
    "pending": "integer",
    "needs_review": "integer",
    "recent": [
      {
        "id": "integer",
        "participant_name": "string",
        "unit_name": "string",
        "crop_year": "string",
        "status": "string",
        "status_label": "string",
        "net_weight_kg": "integer | null",
        "created_at": "YYYY-MM-DD"
      }
    ]
  },
  "capabilities": {
    "can_browse_receipts": "boolean",
    "can_receive_grains": "boolean",
    "can_manage_team": "boolean"
  }
}
```
> Note: `"receipts"` is `null` when the member lacks unit/warehouse receipt access and is not an administrator.

---

## 3. `ProducerToolkit` (`app/agents/toolkits/producers.py`)

**Implemented methods:** `list`, `get`, `create`, `update`

### `ProducerToolkit.list(...)`
- **Parameters:**
  | Parameter | Type | Default | Validation / Behavior |
  | :--- | :--- | :--- | :--- |
  | `search` | `str \| null` | `null` | Case-insensitive match against `name`, `trade_name`, `city`, `email`, and normalized CPF/CNPJ `document`. |
  | `status` | `str` | `"active"` | Allowed: `"active"`, `"inactive"`, `"all"`. |
  | `person_type` | `str \| null` | `null` | Allowed: `"PF"`, `"PJ"` (case-insensitive). |
  | `state_uf` | `str \| null` | `null` | Valid Brazilian 2-letter UF (`Unit.BrazilianState`). |
  | `unit_id` | `int \| null` | `null` | Positive integer. Under `SELECTED_UNITS`, passing an unassigned `unit_id` returns an empty result set to prevent M2M probing. |
  | `limit` | `int \| null` | `null` | Clamped via `clamp_limit` (`1..20`, default `10`). |
- **Ordering:** `("name", "pk")`.
- **Return Schema:**
```json
{
  "total_matching": "integer",
  "returned": "integer",
  "truncated": "boolean",
  "items": [
    {
      "id": "integer",
      "name": "string",
      "trade_name": "string",
      "person_type": "PF | PJ",
      "person_type_label": "string",
      "document": "string (formatted CPF/CNPJ or empty)",
      "city": "string",
      "state_uf": "string (2-letter UF or empty)",
      "active": "boolean",
      "unit_names": ["string (Business Account only; masked to assigned units under SELECTED_UNITS)"],
      "responsible_name": "string (Business Account only)"
    }
  ]
}
```
> Note: `"unit_names"` and `"responsible_name"` are omitted in Personal Accounts (`WorkspaceType.PERSONAL`).

### `ProducerToolkit.get(participant_id=...)`
- **Parameters:**
  | Parameter | Type | Default | Validation / Behavior |
  | :--- | :--- | :--- | :--- |
  | `participant_id` | `int` | required | Positive integer (`AgentValidationError` otherwise). Raises `AgentNotFoundError` if outside workspace/unit/owner scope. |
- **Scoping:** `farms_summary` uses `geomonitoring.services.get_participant_farms_summary` (scoped by `visible_farms_for_user`, capped at 10 items) and `operations_summary` counts Barter records via `self.scoped_queryset(...)`.
- **Return Schema:**
```json
{
  "id": "integer",
  "name": "string",
  "trade_name": "string",
  "person_type": "PF | PJ",
  "person_type_label": "string",
  "document": "string",
  "city": "string",
  "state_uf": "string",
  "active": "boolean",
  "unit_names": ["string (Business Account only)"],
  "responsible_name": "string (Business Account only)",
  "phone": "string",
  "email": "string",
  "postal_code": "string (formatted CEP or empty)",
  "street_address": "string",
  "address_number": "string",
  "neighborhood": "string",
  "notes": "string",
  "has_wallet": "boolean",
  "farms_summary": {
    "count": "integer",
    "total_area_ha": "number",
    "truncated": "boolean",
    "items": [
      {
        "id": "integer",
        "name": "string",
        "car_status": "string",
        "car_status_label": "string",
        "plot_count": "integer",
        "area_ha": "number"
      }
    ]
  },
  "operations_summary": {
    "active_orders": "integer",
    "open_cprs": "integer",
    "active_contracts": "integer"
  }
}
```

### `ProducerToolkit.create(...)`
- **Authorization:** Requires `can_manage_producers` (`self.require_permission("can_manage_producers")`).
- **Delegates to:** `participants.services.registration.create_participant(...)`.
- **Required parameters:** `name`, `document`, `postal_code`, `street_address`, `address_number`, `neighborhood`, `city`, `state_uf`.
- **Optional parameters:** `person_type` (default `PF`), `trade_name`, `phone`, `email`, `notes`, `active` (default `True`), `unit_ids` (`list[int] | None`).
- **Error mapping:** Django `PermissionDenied` -> `AgentPermissionError`; `ValidationError` -> `AgentValidationError` via `format_validation_error`.
- **Return Schema:** `{"id": int, "name": str, "document": str, "producer": <summary dict>}`.

### `ProducerToolkit.update(participant_id=..., ...)`
- **Authorization & Scoping:** Requires `can_manage_producers`; fetches target via `self.get_object_or_not_found(self._base_queryset(), pk=clean_id)` so cross-tenant or out-of-scope IDs raise neutral `AgentNotFoundError`.
- **Delegates to:** `participants.services.registration.update_participant(...)` (patch-merging omitted fields and preserving existing `wallet_address`).
- **Optional patch parameters:** `person_type`, `name`, `trade_name`, `document`, `phone`, `email`, `postal_code`, `street_address`, `address_number`, `neighborhood`, `city`, `state_uf`, `notes`, `active`, `unit_ids`.
- **Return Schema:** `{"id": int, "name": str, "document": str, "changes": {<field>: {"before": any, "after": any}}, "producer": <summary dict>}`.

---

## 4. `TradingContractToolkit` (`app/agents/toolkits/contracts.py`)

**Implemented methods:** `summary`, `list`, `get`, `cancel`

### `TradingContractToolkit.summary(...)`
- **Parameters:**
  | Parameter | Type | Default | Validation / Behavior |
  | :--- | :--- | :--- | :--- |
  | `crop_year` | `str \| null` | `null` | Case-insensitive exact crop year filter (e.g. `"2025/2026"`). |
  | `status` | `str \| null` | `null` | Allowed `TradingContract.Status`: `"active"`, `"partial_delivery"`, `"delivered"`, `"settled"`, `"canceled"`. |
- **Return Schema:**
```json
{
  "filters": {
    "crop_year": "string | null",
    "status": "string | null"
  },
  "counts": {
    "total": "integer",
    "non_canceled": "integer",
    "by_status": {
      "active": "integer",
      "partial_delivery": "integer",
      "delivered": "integer",
      "settled": "integer",
      "canceled": "integer"
    }
  },
  "volumes": {
    "assigned_kg": "integer",
    "assigned_bags": "number",
    "delivered_physical_kg": "integer",
    "delivered_physical_bags": "number",
    "pending_physical_kg": "integer",
    "pending_physical_bags": "number",
    "settled_financial_kg": "integer",
    "settled_financial_bags": "number",
    "pending_financial_kg": "integer",
    "pending_financial_bags": "number",
    "physical_progress_pct": "integer (0..100)",
    "financial_progress_pct": "integer (0..100)"
  },
  "financials": {
    "assigned_fixed_brl": "number",
    "assigned_fixed_usd": "number",
    "settled_received_brl": "number"
  },
  "alerts": {
    "formula_fixing_due_count": "integer",
    "delivery_window_expired_count": "integer"
  }
}
```
> Note: `volumes`, `financials` (`assigned_fixed_*`), and `alerts` exclude `canceled` contracts. `settled_received_brl` sums all `TradingSettlement.net_received_brl` within the filtered contract queryset.

### `TradingContractToolkit.list(...)`
- **Parameters:**
  | Parameter | Type | Default | Validation / Behavior |
  | :--- | :--- | :--- | :--- |
  | `search` | `str \| null` | `null` | Matches `contract_number`, `trading_name`, `delivery_location`, `participant__name`, company legal/trade name, or normalized `trading_cnpj`. |
  | `status` | `str \| null` | `null` | Allowed `TradingContract.Status`. |
  | `crop_year` | `str \| null` | `null` | Case-insensitive crop year filter. |
  | `contract_holder` | `str \| null` | `null` | Allowed: `"producer"`, `"revenda"`. |
  | `participant_id` | `int \| null` | `null` | Positive integer. If not visible via `scoped_participants()`, returns an empty result set without probing. |
  | `currency` | `str \| null` | `null` | Allowed: `"BRL"`, `"USD"` (case-insensitive). |
  | `limit` | `int \| null` | `null` | Clamped via `clamp_limit` (`1..20`, default `10`). |
- **Ordering:** `("-created_at", "-pk")`.
- **Return Schema:**
```json
{
  "total_matching": "integer",
  "returned": "integer",
  "truncated": "boolean",
  "items": [
    {
      "id": "integer",
      "contract_number": "string",
      "crop_year": "string",
      "trading_name": "string",
      "delivery_location": "string",
      "contract_holder": "producer | revenda",
      "holder_display": "string",
      "status": "string",
      "status_label": "string",
      "currency": "BRL | USD",
      "pricing_type": "fixed | formula",
      "price_per_bag": "number | null",
      "fixing_deadline": "YYYY-MM-DD | null",
      "delivery_start_date": "YYYY-MM-DD | null",
      "delivery_end_date": "YYYY-MM-DD | null",
      "assigned_bags": "number",
      "delivered_physical_bags": "number",
      "settled_financial_bags": "number",
      "pending_physical_bags": "number",
      "pending_financial_bags": "number",
      "physical_pct": "integer (0..100)",
      "financial_pct": "integer (0..100)",
      "unit_name": "string (Business Account only)",
      "responsible_name": "string (Business Account only)"
    }
  ]
}
```
> Note: `"unit_name"` and `"responsible_name"` are omitted in Personal Accounts.

### `TradingContractToolkit.get(contract_id=...)`
- **Parameters:**
  | Parameter | Type | Default | Validation / Behavior |
  | :--- | :--- | :--- | :--- |
  | `contract_id` | `int` | required | Positive integer (`AgentValidationError` otherwise). Raises `AgentNotFoundError` if outside workspace/unit/owner scope. |
- **Nested Isolation:** Even on shared `revenda` contracts, `allocations` only includes `BarterOrder` rows inside `self.scoped_queryset(...)`, `origin_farms_summary` only includes farms inside `visible_farms_for_user(...)`, and `recent_deliveries[].farm_name` is masked to `""` when the farm is outside the caller's scope.
- **Return Schema:**
```json
{
  "...all TradingContractToolkit.list item fields...": "...",
  "trading_cnpj": "string",
  "participant_id": "integer | null",
  "total_contract_kg": "integer",
  "total_contract_bags": "number",
  "assigned_to_revenda_kg": "integer",
  "delivered_physical_kg": "integer",
  "settled_financial_kg": "integer",
  "producer_surplus_kg": "integer",
  "total_contract_value": "number | null",
  "pricing_type_label": "string",
  "freight_mode": "CIF | CIF_REV | FOB",
  "freight_mode_label": "string",
  "ptax_rule": "string",
  "pricing_formula_template": "string",
  "pricing_formula_notes": "string",
  "assignment_type": "string",
  "withholding_notes": "string",
  "has_ccv_document": "boolean",
  "has_assignment_document": "boolean",
  "allocations": [
    {
      "allocation_id": "integer",
      "barter_order_id": "integer",
      "order_number": "string",
      "producer_name": "string",
      "allocated_kg": "integer",
      "allocated_bags": "number"
    }
  ],
  "recent_deliveries": [
    {
      "id": "integer",
      "delivered_at": "YYYY-MM-DD",
      "romaneio_number": "string",
      "nfe_number": "string (populated only for revenda contracts)",
      "net_weight_kg": "integer",
      "net_bags": "number",
      "farm_name": "string (empty if out of farm visibility scope)"
    }
  ],
  "recent_settlements": [
    {
      "id": "integer",
      "settled_at": "YYYY-MM-DD",
      "settled_kg": "integer",
      "settled_bags": "number",
      "net_received_brl": "number",
      "ptax_rate": "number | null (USD contracts only)"
    }
  ],
  "origin_farms_summary": [
    {
      "farm_id": "integer",
      "farm_name": "string",
      "sources": ["string"],
      "plots_count": "integer",
      "total_area_ha": "number",
      "worst_status": "clean | warning | blocked | null",
      "worst_status_label": "string",
      "has_public_overlap": "boolean",
      "ibama_overlap_ha": "number",
      "prodes_overlap_ha": "number",
      "indigenous_overlap_ha": "number",
      "conservation_overlap_ha": "number",
      "eudr_alert_plots": "integer",
      "car_codes": ["string"]
    }
  ]
}
```
> Caps: `allocations` is capped at 20 rows, and `recent_deliveries`, `recent_settlements`, and `origin_farms_summary` are capped at 10 rows each (`car_codes` up to 5 per farm).

### `TradingContractToolkit.cancel(contract_id=...)`
- **Authorization & Scoping:** Requires `can_manage_contracts`; fetches target via `self.get_object_or_not_found(self._base_queryset(), pk=clean_id)` (neutral `AgentNotFoundError` if out of scope).
- **Delegates to:** `barter.services.operations.cancel_trading_contract(contract=...)` (Django `ValidationError` -> `AgentValidationError`).
- **Return Schema:** `{"id": int, "contract_number": str, "status": str, "status_label": str, "trading_name": str, "assigned_bags": float}`.

---

## 5. `BarterOrderToolkit` (`app/agents/toolkits/barter_orders.py`)

**Implemented methods:** `summary`, `list`, `get`, `cancel`

Supports both `external_trading` and `own_unit` barter workflows, precomputing kg/60 kg bag balances, physical/financial percentages, overdue status/days, and invoiced NF-e totals. Private file paths (`order_document`, invoice `document`) are never exposed.

### `BarterOrderToolkit.summary(...)`
- **Parameters:**
  | Parameter | Type | Default | Validation / Behavior |
  | :--- | :--- | :--- | :--- |
  | `crop_year` | `str \| null` | `null` | Case-insensitive crop year filter (e.g. `"2025/2026"`). |
  | `status` | `str \| null` | `null` | Allowed `BarterOrder.Status`: `"draft"`, `"active"`, `"partial_delivery"`, `"settled"`, `"defaulted"`, `"canceled"`. |
  | `delivery_mode` | `str \| null` | `null` | Allowed: `"own_unit"`, `"external_trading"`. |
- **Return Schema:**
```json
{
  "filters": {
    "crop_year": "string | null",
    "status": "string | null",
    "delivery_mode": "string | null"
  },
  "counts": {
    "total": "integer",
    "non_canceled": "integer",
    "by_status": {
      "draft": "integer",
      "active": "integer",
      "partial_delivery": "integer",
      "settled": "integer",
      "defaulted": "integer",
      "canceled": "integer"
    }
  },
  "volumes": {
    "locked_kg": "integer",
    "locked_bags": "number",
    "delivered_physical_kg": "integer",
    "delivered_physical_bags": "number",
    "pending_physical_kg": "integer",
    "pending_physical_bags": "number",
    "settled_financial_kg": "integer",
    "settled_financial_bags": "number",
    "pending_financial_kg": "integer",
    "pending_financial_bags": "number",
    "physical_progress_pct": "integer (0..100)",
    "financial_progress_pct": "integer (0..100)"
  },
  "financials": {
    "total_brl": "number",
    "total_usd": "number",
    "invoiced_brl": "number",
    "invoiced_usd": "number"
  },
  "alerts": {
    "defaulted_count": "integer",
    "overdue_open_count": "integer"
  }
}
```
> Note: `volumes`, `financials`, and `overdue_open_count` exclude `canceled` orders.

### `BarterOrderToolkit.list(...)`
- **Parameters:**
  | Parameter | Type | Default | Validation / Behavior |
  | :--- | :--- | :--- | :--- |
  | `search` | `str \| null` | `null` | Matches `order_number`, `participant__name`, `crop_year`, or `package_description`. |
  | `status` | `str \| null` | `null` | Allowed `BarterOrder.Status`. |
  | `delivery_mode` | `str \| null` | `null` | Allowed: `"own_unit"`, `"external_trading"`. |
  | `crop_year` | `str \| null` | `null` | Case-insensitive crop year filter. |
  | `participant_id` | `int \| null` | `null` | Positive integer. If outside `scoped_participants()`, returns an empty result set without probing. |
  | `currency` | `str \| null` | `null` | Allowed: `"BRL"`, `"USD"` (case-insensitive). |
  | `overdue_only` | `bool` | `false` | When `true`, returns `defaulted` orders or active/partial orders past `due_date`. |
  | `limit` | `int \| null` | `null` | Clamped via `clamp_limit` (`1..20`, default `10`). |
- **Ordering:** `("-created_at", "-pk")`.
- **Return Schema:**
```json
{
  "total_matching": "integer",
  "returned": "integer",
  "truncated": "boolean",
  "items": [
    {
      "id": "integer",
      "order_number": "string",
      "crop_year": "string",
      "producer_name": "string",
      "delivery_mode": "own_unit | external_trading",
      "delivery_mode_label": "string",
      "status": "string",
      "status_label": "string",
      "currency": "BRL | USD",
      "package_value": "number",
      "locked_price_per_bag": "number",
      "due_date": "YYYY-MM-DD",
      "is_overdue": "boolean",
      "days_overdue": "integer",
      "locked_kg": "integer",
      "locked_bags": "number",
      "delivered_physical_kg": "integer",
      "delivered_physical_bags": "number",
      "settled_financial_kg": "integer",
      "settled_financial_bags": "number",
      "pending_physical_bags": "number",
      "pending_financial_bags": "number",
      "physical_pct": "integer (0..100)",
      "financial_pct": "integer (0..100)",
      "invoiced_total": "number",
      "unit_name": "string (Business Account only)",
      "responsible_name": "string (Business Account only)"
    }
  ]
}
```
> Note: `"unit_name"` and `"responsible_name"` are omitted in Personal Accounts.

### `BarterOrderToolkit.get(order_id=...)`
- **Parameters:**
  | Parameter | Type | Default | Validation / Behavior |
  | :--- | :--- | :--- | :--- |
  | `order_id` | `int` | required | Positive integer (`AgentValidationError` otherwise). Raises `AgentNotFoundError` if outside workspace/unit/owner scope. |
- **Nested Isolation:** `farm_name` is masked to `""` when the linked farm is outside `visible_farms_for_user(...)`, and `trading_allocations`, `cprs`, and `own_unit_deliveries` include only linked entities inside the member's `scoped_queryset(...)`.
- **Return Schema:**
```json
{
  "...all BarterOrderToolkit.list item fields...": "...",
  "participant_id": "integer",
  "package_description": "string",
  "farm_name": "string (empty if absent or out of farm visibility scope)",
  "delivery_unit_name": "string",
  "has_order_document": "boolean",
  "trading_allocations": [
    {
      "allocation_id": "integer",
      "contract_id": "integer",
      "contract_number": "string",
      "trading_name": "string",
      "contract_status": "string",
      "allocated_kg": "integer",
      "allocated_bags": "number"
    }
  ],
  "cprs": [
    {
      "id": "integer",
      "cpr_number": "string",
      "status": "string",
      "status_label": "string",
      "due_date": "YYYY-MM-DD",
      "initial_bags": "number",
      "outstanding_bags": "number"
    }
  ],
  "invoices": [
    {
      "id": "integer",
      "invoice_number": "string",
      "issued_at": "YYYY-MM-DD",
      "invoice_value": "number | null",
      "notes": "string",
      "has_document": "boolean"
    }
  ],
  "own_unit_deliveries": [
    {
      "id": "integer",
      "receipt_id": "integer",
      "unit_name": "string",
      "receipt_status": "string",
      "allocated_kg": "integer",
      "allocated_bags": "number",
      "physical_applied": "boolean",
      "financial_settled": "boolean"
    }
  ]
}
```
> Caps: `trading_allocations` and `cprs` are capped at 20 rows each; `invoices` and `own_unit_deliveries` are capped at 10 rows each (`own_unit_deliveries` is `[]` for `external_trading` orders).

### `BarterOrderToolkit.cancel(order_id=...)`
- **Authorization & Scoping:** Requires `can_manage_orders`; fetches target via `self.get_object_or_not_found(self._base_queryset(), pk=clean_id)` (neutral `AgentNotFoundError` if out of scope).
- **Delegates to:** `barter.services.operations.cancel_barter_order(order=...)` (Django `ValidationError` -> `AgentValidationError`).
- **Return Schema:** `{"id": int, "order_number": str, "status": str, "status_label": str, "producer_name": str, "locked_bags": float}`.

---

## 6. `CPRToolkit` (`app/agents/toolkits/cprs.py`)

**Implemented methods:** `summary`, `list`, `get`, `cancel`

Covers both Physical CPRs and Financial CPR-F guarantees, precomputing kg/60 kg bag balances, settlement progress (`settled_pct`), registration compliance alerts (`needs_registration_alert`), and overdue indicators. Private PDF paths (`signed_document`, `registration_certificate`, `CPRDocument.document`) are never returned.

### `CPRToolkit.summary(...)`
- **Parameters:**
  | Parameter | Type | Default | Validation / Behavior |
  | :--- | :--- | :--- | :--- |
  | `crop_year` | `str \| null` | `null` | Case-insensitive crop year filter (e.g. `"2025/2026"`). |
  | `status` | `str \| null` | `null` | Allowed `CPR.Status`: `"open"`, `"partial"`, `"settled"`, `"overdue"`, `"canceled"`. |
- **Return Schema:**
```json
{
  "filters": {
    "crop_year": "string | null",
    "status": "string | null"
  },
  "counts": {
    "total": "integer",
    "non_canceled": "integer",
    "by_status": {
      "open": "integer",
      "partial": "integer",
      "settled": "integer",
      "overdue": "integer",
      "canceled": "integer"
    },
    "by_modality": {
      "physical": "integer (excludes canceled)",
      "financial": "integer (excludes canceled)"
    }
  },
  "volumes": {
    "initial_kg": "integer",
    "initial_bags": "number",
    "settled_kg": "integer",
    "settled_bags": "number",
    "outstanding_kg": "integer",
    "outstanding_bags": "number",
    "settled_pct": "integer (0..100)"
  },
  "financials": {
    "reference_brl": "number",
    "reference_usd": "number"
  },
  "alerts": {
    "overdue_count": "integer",
    "past_due_open_count": "integer (open/partial CPRs with due_date < today)",
    "unregistered_count": "integer (non-canceled, non-settled needing signature/registration)",
    "endorsed_count": "integer"
  }
}
```
> Note: `by_modality`, `volumes`, `financials`, and `alerts` exclude `canceled` CPRs.

### `CPRToolkit.list(...)`
- **Parameters:**
  | Parameter | Type | Default | Validation / Behavior |
  | :--- | :--- | :--- | :--- |
  | `search` | `str \| null` | `null` | Matches `cpr_number`, `participant__name`, `issuer_name`, `crop_year`, `registry_asset_code`, `registry_entity`, or original/endorsed creditor names. |
  | `status` | `str \| null` | `null` | Allowed `CPR.Status`. |
  | `modality` | `str \| null` | `null` | Allowed `CPR.Modality`: `"physical"`, `"financial"`. |
  | `crop_year` | `str \| null` | `null` | Case-insensitive crop year filter. |
  | `unregistered_only` | `bool` | `false` | When `true`, excludes `settled`/`canceled` and returns CPRs needing signature or registration (`needs_registration_alert`). |
  | `participant_id` | `int \| null` | `null` | Positive integer. If outside `scoped_participants()`, returns an empty result set without probing. |
  | `limit` | `int \| null` | `null` | Clamped via `clamp_limit` (`1..20`, default `10`). |
- **Ordering:** `("priority", "due_date", "pk")`.
- **Return Schema:**
```json
{
  "total_matching": "integer",
  "returned": "integer",
  "truncated": "boolean",
  "items": [
    {
      "id": "integer",
      "cpr_number": "string",
      "crop_year": "string",
      "commodity": "string",
      "producer_name": "string",
      "issuer_name": "string",
      "modality": "physical | financial",
      "modality_label": "string",
      "status": "string",
      "status_label": "string",
      "priority": "integer",
      "issue_date": "YYYY-MM-DD | null",
      "due_date": "YYYY-MM-DD",
      "is_overdue": "boolean",
      "days_overdue": "integer",
      "registration_status": "awaiting_signature | signed | registered",
      "registration_status_label": "string",
      "registry_entity": "unregistered | B3 | CERC | CRDC",
      "registry_entity_label": "string",
      "registry_asset_code": "string",
      "needs_registration_alert": "boolean",
      "holder_status": "in_portfolio | endorsed",
      "holder_status_label": "string",
      "initial_kg": "integer",
      "initial_bags": "number",
      "settled_kg": "integer",
      "settled_bags": "number",
      "outstanding_kg": "integer",
      "outstanding_bags": "number",
      "settled_pct": "integer (0..100)",
      "currency": "BRL | USD",
      "reference_value": "number | null",
      "unit_name": "string (Business Account only)",
      "responsible_name": "string (Business Account only)"
    }
  ]
}
```
> Note: `"unit_name"` and `"responsible_name"` are omitted in Personal Accounts.

### `CPRToolkit.get(cpr_id=...)`
- **Parameters:**
  | Parameter | Type | Default | Validation / Behavior |
  | :--- | :--- | :--- | :--- |
  | `cpr_id` | `int` | required | Positive integer (`AgentValidationError` otherwise). Raises `AgentNotFoundError` if outside workspace/unit/owner scope. |
- **Nested Isolation:** Linked `orders` only include `BarterOrder` rows inside `self.scoped_queryset(...)`. `settlement_allocations` keeps the CPR's settlement date/volume math while masking `contract_id`, `contract_number`, and `trading_name` if the source `TradingContract` is outside `self.scoped_queryset(...)`.
- **Return Schema:**
```json
{
  "...all CPRToolkit.list item fields...": "...",
  "participant_id": "integer",
  "issuer_document": "string (formatted CPF/CNPJ or empty)",
  "original_creditor_type": "own_company | third_party",
  "original_creditor_type_label": "string",
  "original_creditor_name": "string",
  "endorsed_to_name": "string",
  "financial_index": "string",
  "registered_at": "YYYY-MM-DD | null",
  "delivery_unit_name": "string",
  "delivery_warehouse_name": "string",
  "delivery_location": "string",
  "has_signed_document": "boolean",
  "has_registration_certificate": "boolean",
  "orders": [
    {
      "id": "integer",
      "order_number": "string",
      "crop_year": "string",
      "status": "string",
      "status_label": "string",
      "locked_bags": "number",
      "pending_financial_bags": "number"
    }
  ],
  "settlement_allocations": [
    {
      "allocation_id": "integer",
      "settled_at": "YYYY-MM-DD",
      "settled_kg": "integer",
      "settled_bags": "number",
      "contract_id": "integer | null (null if contract outside scope)",
      "contract_number": "string (empty if contract outside scope)",
      "trading_name": "string (empty if contract outside scope)"
    }
  ],
  "documents": [
    {
      "id": "integer",
      "kind": "amendment | discharge_term | other",
      "kind_label": "string",
      "title": "string",
      "created_at": "YYYY-MM-DD",
      "has_document": "boolean"
    }
  ]
}
```
> Caps: `orders` and `settlement_allocations` are capped at 20 rows each; `documents` is capped at 10 rows.

### `CPRToolkit.cancel(cpr_id=...)`
- **Authorization & Scoping:** Requires `can_manage_cprs`; fetches target via `self.get_object_or_not_found(self._base_queryset(), pk=clean_id)` (neutral `AgentNotFoundError` if out of scope).
- **Delegates to:** `barter.services.cpr.cancel_cpr(cpr=...)` (Django `ValidationError` -> `AgentValidationError`).
- **Return Schema:** `{"id": int, "cpr_number": str, "status": str, "status_label": str, "producer_name": str, "initial_bags": float}`.

---

## 7. `GeomonitoringToolkit` (`agents.toolkits.geomonitoring`)

Progressive-disclosure toolkit backed by `geomonitoring.rules.access` (`visible_farms_for_user`, `visible_plots_for_user`), `geomonitoring.services.farms` (`create_farm_property`, `update_farm_property`), and pure agronomic/geospatial analytics in `geomonitoring.services.analytics` ("Compute in Python/PostGIS, Reason in LLM").

- **Supported operations:** `summary()`, `list_farms(...)`, `list_plots(...)`, `get_farm_analysis(farm_id)`, `get_plot_temporal_analysis(plot_id, lookback_days=180)`, `compare_plot_seasons(plot_id, seasons_back=5)`, `get_plot_compliance(plot_id)`, `create(...)` (farm property), `update(...)` (farm property)
- **Unsupported operations (raise `AgentUnsupportedOperationError`):** `cancel()` (and plot mutations are not exposed)
- **Workspace & Isolation Rules:**
  - Always scoped to `ctx.company` via `visible_farms_for_user` / `visible_plots_for_user` (never mixes legacy standalone `company=None` records into workspace context; enforces `ALL_UNITS`, `SELECTED_UNITS`, and `OWN_RECORDS` / `responsible_user`, updating seamlessly on `transfer_user_portfolio`).
  - **Personal Workspace Masking (`ctx.is_personal_workspace`):** omits corporate-only fields (`unit_name`, `responsible_name`, `participant_id`, `participant_name`) cleanly.
  - **Anti-Probing & Token Discipline:** zero GeoJSON polygons, zero raw 48-row optical/SAR dumps; out-of-scope `farm_id` / `plot_id` raises `AgentNotFoundError("Registro não encontrado ou indisponível.")`. Out-of-scope `farm_id` / `participant_id` filters in list methods return an empty paginated envelope.
  - **Scientific Calibration:** uses classic `NBR = (B8 - B12) / (B8 + B12)` strictly for fire/disturbance/senescence shifts (never residue tonnage) and compares Sentinel-1 `dp_rvi`/`vh_db`/`vv_db` strictly within identical `(orbit_pass, relative_orbit_number)`.

### `GeomonitoringToolkit.summary()`
- **Return Schema:**
```json
{
  "counts": {
    "farms": "integer",
    "plots": "integer",
    "active_monitoring_plots": "integer",
    "total_area_ha": "number",
    "eudr_alert_plots": "integer",
    "insights_ready_plots": "integer"
  },
  "latest_optical_date": "YYYY-MM-DD | null",
  "compliance_breakdown": {
    "clean|warning|blocked|unchecked": {"plot_count": "integer", "area_ha": "number"}
  },
  "coverage_stages": [
    {"stage": "string", "label": "string", "plot_count": "integer", "area_ha": "number", "pct_of_total": "number"}
  ],
  "top_attention_items": [
    {"plot_id": "integer", "plot_name": "string", "farm_id": "integer | null", "farm_name": "string", "area_ha": "number", "alert_level": "string", "reasons": ["string"]}
  ]
}
```
> Cap: `top_attention_items` capped at 8 rows.

### `GeomonitoringToolkit.list_farms(...)`
- **Arguments:** `participant_id: int | None = None`, `state_uf: str | None = None`, `search: str | None = None`, `limit: int | None = None` (clamped by `clamp_limit`).
- **Return Schema:** `total_matching`, `returned`, `truncated`, `items[]` with `id`, `name`, `producer_name`, `car_code`, `car_status`, `municipality`, `state_uf`, `plot_count`, `total_area_ha`, `compliance_alerts` (`blocked_plots`, `warning_plots`, `eudr_alerts`), `agronomic_alerts` (`critical`, `warning`), plus corporate-only `unit_name`, `responsible_name`, `participant_id`, `participant_name` in Business mode.

### `GeomonitoringToolkit.list_plots(...)`
- **Arguments:** `farm_id`, `participant_id`, `compliance_status` (`clean|warning|blocked|unchecked`), `alert_level` (`none|info|warning|critical`), `coverage_stage` (`no_reading|bare_soil|emergence|vegetative|dense_canopy`), `eudr_only: bool = False`, `search`, `limit`.
- **Return Schema:** `total_matching`, `returned`, `truncated`, `items[]` with `id`, `name`, `farm_id`, `farm_name`, `area_ha`, `is_monitoring_active`, `compliance_status`, `eudr_alert`, `coverage_stage`, `alert_level`, `latest_observed_at`, `latest_ndvi`, `latest_ndmi`, plus corporate-only farm fields in Business mode.

### `GeomonitoringToolkit.get_farm_analysis(farm_id)`
- **Return Schema:**
```json
{
  "farm": {"id": "int", "name": "string", "producer_name": "string", "car_code": "string", "car_status": "string", "municipality": "string", "state_uf": "string", "plot_count": "int", "total_area_ha": "number", "...corporate fields in Business mode...": "..."},
  "coverage_stages": [{"stage": "string", "label": "string", "plot_count": "int", "area_ha": "number", "pct_of_total": "number"}],
  "compliance_area_ha": {"clean": "number", "warning": "number", "blocked": "number", "unchecked": "number", "eudr_alert_plots": "int"},
  "land_use_area_weighted": {"year": "int | null", "soy_pct": "number | null", "other_crops_pct": "number | null", "pasture_pct": "number | null", "native_veg_pct": "number | null"},
  "attention_queue": [{"plot_id": "int", "plot_name": "string", "area_ha": "number", "alert_level": "string", "reasons": ["string"]}],
  "peer_benchmarks": [{"index": "ndvi|ndre|evi|ndmi|bsi", "peer_group_stage": "string", "peer_count": "int", "median": "number", "mad": "number", "low_outliers": [], "high_outliers": []}],
  "ndvi_trend": [{"observed_at": "YYYY-MM-DD", "weighted_ndvi": "number", "plots_covered": "int", "area_covered_ha": "number"}]
}
```
> Caps: `attention_queue` <= 10, `low_outliers`/`high_outliers` <= 5 each, `ndvi_trend` <= 8 anchor dates.

### `GeomonitoringToolkit.get_plot_temporal_analysis(plot_id, lookback_days=180)`
- **Arguments:** `plot_id: int` (> 0), `lookback_days: int = 180` (`14..730`).
- **Return Schema:** `plot`, `data_quality` (`total_points`, `reliable_points`, `latest_reliable_date`, `optical_cloud_since`, `days_since_optical`, `is_cloud_blind`), `latest_snapshot` (6 index means rounded to 3 decimals), `spatial_skew` (`ndvi`, `ndmi`, `bsi` with `p10/p50/p90`, `spread`, `skew_direction`, `is_heterogeneous`), `cross_signals[]`, `phenology` (`sos_date`, `green_up_rate_per_week`, `pos_date`, `peak_ndvi/evi/ndre`, `eos_date`, `ndvi_auc`, `evi_auc`, `deltas`, `trajectory_label`), `sar_cloud_gap_signal` (single same-orbit `(orbit_pass, relative_orbit_number)` track), `timeline_anchors` (<= 10 downsampled reliable points).

### `GeomonitoringToolkit.compare_plot_seasons(plot_id, seasons_back=5)`
- **Arguments:** `plot_id: int` (> 0), `seasons_back: int = 5` (`1..MAX_SEASONS_BACK`, pure Postgres cache read).
- **Return Schema:** `plot`, `seasons[]` (`season_label`, `start_date`, `end_date`, `usable_observations`, `peak_ndvi/evi/ndre` + dates, `mean_ndvi/ndre/ndmi`, `ndvi_auc`, `evi_auc`, `sos_date`, `eos_date`, `active_cycle_days`), `day_of_season_benchmark` (`current_season_label`, `current_date`, `day_of_season`, `window_tolerance_days`, `matched_historical_seasons`, `status_label` [`ahead|on_track|delayed|insufficient_history`], `indices` [`ndvi|evi|ndre|ndmi|bsi` current/hist_median/delta], `auc_ndvi` current/hist_median/delta).

### `GeomonitoringToolkit.get_plot_compliance(plot_id)`
- **Return Schema:** `plot`, `compliance` (`latest_status`, `latest_status_label`, `latest_checked_at`, `latest_origin`, `checked_area_ha`, `overlaps` [`ibama|prodes|indigenous|conservation|car` with `overlap_ha` & `overlap_pct`], `reasons[]`, `hits_total_count`, `hits[]` capped at 10 with zero GeoJSON, `status_history[]` collapsed transitions capped at 8), `land_use_eudr` (`trajectory_code`, `conversion_year`, `native_veg_pct_2020`, `post_2020_native_veg_loss_pct`, `eudr_conversion_alert`, `latest_year`, `years[]`).

### `GeomonitoringToolkit.create(...)` (Farm Property)
- **Authorization:** Intentionally gated by `can_manage_producers` (`self.require_permission("can_manage_producers")`), which is stricter than the web geomonitoring rule allowing any active member to manage farms.
- **Delegates to:** `geomonitoring.services.farms.create_farm_property(...)` via `FarmPropertyInput`.
- **Parameters:** `name` (required), `participant_id`, `unit_id`, `state_registration`, `car_code`, `car_status` (default `not_informed`), `municipality`, `state_uf`, `latitude`, `longitude`.
- **Scoping:** Resolves `participant_id` via `_resolve_farm_participant(...)` and `unit_id` via `_resolve_farm_unit(...)` inside the caller's workspace visibility scope.
- **Return Schema:** `{"id": int, "name": str, "farm": <serialized farm mutation dict>}`.

### `GeomonitoringToolkit.update(farm_id=..., ...)` (Farm Property)
- **Authorization & Scoping:** Requires `can_manage_producers`; fetches target via `self.get_object_or_not_found(self._farms_queryset(), pk=clean_farm_id)`. Rejects passing `participant_id` together with `clear_participant=True`.
- **Delegates to:** `geomonitoring.services.farms.update_farm_property(...)`, reusing `geomonitoring.services.farms._UNSET` (aliased as `_FARM_UNSET`) so omitted `participant` / `unit` fields remain unchanged instead of failing sentinel identity checks.
- **Optional patch parameters:** `name`, `participant_id`, `clear_participant` (default `False`), `unit_id`, `state_registration`, `car_code`, `car_status`, `municipality`, `state_uf`, `latitude`, `longitude`.
- **Return Schema:** `{"id": int, "name": str, "changes": {<field>: {"before": any, "after": any}}, "farm": <serialized farm mutation dict>}`.

