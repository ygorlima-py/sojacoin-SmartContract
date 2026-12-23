# Tradings & Warehouses (`TradingCompany` & `TradingWarehouse`)

The **Trading** module manages company-scoped external grain buyers (`TradingCompany`) and their physical delivery elevators / branches (`TradingWarehouse`), ensuring normalized tax identifiers (CNPJ, IE, CDA) and seamless reuse across `TradingContract` registration.

---

## 1. Data Models (`app/barter/models.py`)

### 1.1 `TradingCompany`
Represents an external commercial trading counterparty scoped to a `Company`.

- **Fields:**
  - `company` (`ForeignKey(Company, on_delete=CASCADE)`, `related_name="trading_companies"`): owning tenant company.
  - `name` (`CharField(max_length=200)`): legal or trade name (stripped on `clean()`).
  - `cnpj` (`CharField(max_length=18)`): normalized to 14 numeric digits (`normalize_cnpj`) and validated with `is_valid_cnpj`.
  - `is_active` (`BooleanField`, default `True`): controls visibility in new contract dropdowns without breaking historical contracts.
  - `created_by` (`ForeignKey(AUTH_USER_MODEL, on_delete=PROTECT)`).
- **Constraint & Ordering:**
  - `uniq_trading_company_cnpj_per_company` on `(company, cnpj)`.
  - Ordered by `("name", "pk")`.
- **Properties:**
  - `formatted_cnpj`: returns `XX.XXX.XXX/XXXX-XX` via `format_cnpj_display`.

### 1.2 `TradingWarehouse`
Represents a specific delivery elevator, moega, or branch belonging to a `TradingCompany`.

- **Fields:**
  - `company` (`ForeignKey(Company, on_delete=CASCADE)`, `related_name="trading_warehouses"`): automatically synced from `trading_company.company_id` if unset; validated to match `trading_company.company_id`.
  - `trading_company` (`ForeignKey(TradingCompany, on_delete=CASCADE)`, `related_name="warehouses"`).
  - `name` (`CharField(max_length=200)`): facility/unit name.
  - `cda_code` (`CharField(max_length=32)`, optional): CONAB CDA code (normalized uppercase).
  - `branch_cnpj` (`CharField(max_length=18)`): **required** in `clean()` and `TradingWarehouseForm`; normalized to 14 digits and validated with `is_valid_cnpj`.
  - `state_registration` (`CharField(max_length=32)`): **required** Inscrição Estadual (IE), normalized uppercase.
  - `city` (`CharField(max_length=120)`): **required** municipality name.
  - `state` (`CharField(max_length=2)`, `Unit.BrazilianState.choices`): **required** UF.
  - `address` (`CharField(max_length=255)`): **required** street/highway location.
  - `latitude` / `longitude` (`DecimalField(max_digits=9, decimal_places=6)`, optional): validated to `[-90, 90]` and `[-180, 180]` respectively.
  - `contact_name`, `contact_phone`, `contact_email` (optional; `contact_email` normalized via `.casefold()`).
  - `is_active` (`BooleanField`, default `True`).
  - `created_by` (`ForeignKey(AUTH_USER_MODEL, on_delete=PROTECT)`).
- **Constraint & Ordering:**
  - `uniq_warehouse_per_trading_location` on `(trading_company, name, city, state)`.
  - Ordered by `("name", "city", "pk")`.
- **Properties:**
  - `display_location`: `"<name> (<city>/<state>)"` when `city` and `state` are set.
  - `formatted_branch_cnpj`: `XX.XXX.XXX/XXXX-XX`.

---

## 2. Workflows & Business Rules

### 2.1 CRUD & Status Toggling
- **List (`TradingCompanyListView`):**
  - Displays KPIs across the company: total registered tradings, active count, total warehouses, and count of contracts linked to registered tradings (`trading_company__isnull=False`).
  - Search (`q`) filters across `name`, `cnpj`, `warehouses__name`, and `warehouses__city`.
- **Trading Create / Edit (`TradingCompanyCreateView`, `TradingCompanyUpdateView`):**
  - Uses `TradingCompanyForm`, enforcing unique valid CNPJ per company (`"Já existe uma trading cadastrada com este CNPJ."`).
  - Creating a trading redirects to `barter:trading_detail` so warehouses can be added immediately.
- **Trading Detail & Inline Warehouse Management (`TradingCompanyDetailView`):**
  - Lists all warehouses ordered by `("-is_active", "name", "city")` and all linked `TradingContract`s ordered by `("-created_at")`.
  - Handles three `POST` actions on the detail page:
    - `create_warehouse`: validates `TradingWarehouseForm` (with `is_active` omitted on create, defaulting to `True`).
    - `update_warehouse`: updates an existing warehouse belonging to `self.object`.
    - `toggle_warehouse`: flips `wh.is_active` between active and inactive instead of deleting warehouses referenced by historical contracts.
- **Dedicated Warehouse Edit (`TradingWarehouseUpdateView`):**
  - Standalone edit route (`barter:warehouse_edit`) scoped to `(company, trading_company)`.

### 2.2 Quick-Create AJAX Endpoints (From Contract Form)
To avoid forcing users to leave `contract_form.html` while creating a CCV, `contract_form.js` calls two JSON endpoints protected by `ActiveCompanyRequiredMixin`:

| Endpoint | View | Behavior | Responses |
| :--- | :--- | :--- | :--- |
| `barter:trading_quick_create` | `TradingQuickCreateView` | Accepts `POST` (`name`, `cnpj`), forces `is_active=True`, validates via `TradingCompanyForm`. | `201` `{ok: true, trading: {id, name, cnpj, formatted_cnpj, label}}` or `400` `{ok: false, errors}` |
| `barter:warehouse_quick_create` | `WarehouseQuickCreateView` | Requires active `trading_company_id` scoped to `self.company`, validates `TradingWarehouseForm`, forces `is_active=True`. | `201` `{ok: true, warehouse: {id, trading_id, name, display_location, city, state}}` or `400` `{ok: false, errors}` |

### 2.3 Synchronization with `TradingContract`
- `TradingContract.trading_company` and `TradingContract.warehouse` use `on_delete=models.PROTECT` to preserve contract history.
- Only `is_active=True` tradings and warehouses appear in `TradingContractForm` dropdowns.
- Selecting a `trading_company` automatically syncs `contract.trading_name` and `contract.trading_cnpj`; selecting a `warehouse` validates ownership under `trading_company` and populates `contract.delivery_location = warehouse.display_location`.

---

## 3. URLs, Views, Forms, Templates & Static JS

| Component | Files / Symbols |
| :--- | :--- |
| **Routes (`app/barter/urls.py`)** | `barter:tradings_list`, `barter:trading_create`, `barter:trading_detail`, `barter:trading_edit`, `barter:warehouse_edit`, `barter:trading_quick_create`, `barter:warehouse_quick_create` |
| **Views (`app/barter/views/tradings.py`)** | `TradingCompanyListView`, `TradingCompanyCreateView`, `TradingCompanyUpdateView`, `TradingCompanyDetailView`, `TradingWarehouseUpdateView`, `TradingQuickCreateView`, `WarehouseQuickCreateView` |
| **Forms (`app/barter/forms.py`)** | `TradingCompanyForm`, `TradingWarehouseForm` |
| **Templates (`app/barter/templates/barter/`)** | `tradings_list.html`, `trading_form.html`, `trading_detail.html`, `warehouse_form.html` |
| **Static JS (`app/barter/static/barter/`)** | `trading_detail.js` (warehouse create/edit modal handling), `contract_form.js` (AJAX quick-create handlers & dependent dropdown filtering) |
