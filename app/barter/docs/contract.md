# Trading Contracts (`TradingContract`)

The **Trading Contract** module tracks grain purchase/sale contracts (**CCV — Contrato de Compra e Venda de Grãos**) signed with external agricultural tradings (e.g., Amaggi, Bunge, Cargill), along with order allocations, physical scale deliveries, optional Revenda NF-e invoices, and bank financial settlements (`TED/PIX`).

> **Architectural rule (Option B — External Trading):** Grain delivered to an external trading is **off-chain** and **never mints SJC**. Financial abatement of allocated `BarterOrder`s and `CPR`s happens only when the Revenda receives `TED/PIX` settlement (`TradingSettlement`), not upon scale weighing (`TradingDelivery`).

---

## 1. Contract Holder Modalities (`ContractHolder`)

Configured via `TradingContract.ContractHolder` (`app/barter/models.py`):

| Modality | Choice Key | Ownership & Legal Flow | System Behavior |
| :--- | :--- | :--- | :--- |
| **Produtor (com cessão de crédito)** | `producer` | CCV is in the **producer's CPF/CNPJ**, paired with an irrevocable credit assignment / payment order directing proceeds to the Revenda. | `participant` is **required**; `assigned_to_revenda_kg <= total_contract_kg`; `assignment_type` defaults to `irrevocable_payment_order`; order allocations and farm choices on deliveries are scoped to `contract.participant`; NF-e fields on deliveries are hidden. |
| **Própria Revenda (CNPJ da empresa)** | `revenda` | CCV is **100% in the Revenda's own CNPJ** (re-selling grain consolidated from one or multiple producers). | `participant` is cleared to `None`; `assigned_to_revenda_kg` is automatically equal to `total_contract_kg`; `assignment_type`, `withholding_notes`, and `assignment_document` are cleared in `TradingContractForm`; orders from **multiple producers** can be allocated to the contract; **optional NF-e fields (`nfe_number`, `nfe_document`)** are enabled on `TradingDelivery`. |

---

## 2. Data Model (`app/barter/models.py`)

### 2.1 `TradingContract`
- **Company & Counterparty links:** `company` (`PROTECT`), `unit` (`PROTECT`, nullable), `created_by`, transferable `responsible_user`, optional `trading_company` (`TradingCompany`, `PROTECT`), optional `warehouse` (`TradingWarehouse`, `PROTECT`), denormalized `trading_name`, `trading_cnpj`, `delivery_location`, `contract_number`, `crop_year`.
  - When `trading_company` is selected, `clean()` automatically synchronizes `trading_name` and `trading_cnpj`.
  - When `warehouse` is selected, `clean()` verifies `warehouse.trading_company == trading_company` and populates `delivery_location = warehouse.display_location`.
- **Holder & Origin:** `contract_holder` (`producer` | `revenda`), `participant` (`Participant`, `PROTECT`, nullable), `origin_farms` (`M2M` to `geomonitoring.FarmProperty`).
- **Volumes & Counters (stored in integer `kg`, displayed in 60 kg `sc` via `KG_PER_BAG = 60` / `kg_to_bags`):**
  - `total_contract_kg`, `assigned_to_revenda_kg`, `delivered_physical_kg`, `settled_financial_kg`.
  - Computed properties: `total_contract_bags`, `assigned_to_revenda_bags`, `delivered_physical_bags`, `settled_financial_bags`, `pending_physical_kg`, `pending_financial_kg`, `pending_financial_bags`, `producer_surplus_kg` (`max(0, delivered_physical_kg - assigned_to_revenda_kg)`), `holder_display`, `currency_symbol`, `total_contract_value`.
- **Pricing, Currency & Freight:**
  - `currency`: `BRL` (`R$`) or `USD` (`US$`).
  - `pricing_type`: `fixed` (`Preço fixo`) or `formula` (`A fixar (fórmula / bolsa)`).
  - `price_per_bag`: required `> 0` when `fixed`; `None` on formula contracts (`total_contract_value` returns `None`).
  - `ptax_rule`: currency conversion rule (required in `TradingContractForm` when `currency == USD`, supporting presets like `PTAX venda D-1` or custom `ptax_other`).
  - `fixing_deadline`: optional date limit for price fixing.
  - `pricing_formula_template`: `cbot_premium`, `market_index`, `trading_desk`, or `other`.
  - `pricing_formula_params` (`JSONField`) and `pricing_formula_notes` (`TextField`, required when `pricing_type == formula`).
  - `freight_mode`: `CIF`, `CIF_REV` (Coleta pela revenda na fazenda), or `FOB`.
  - `delivery_start_date`, `delivery_end_date` (`delivery_end_date >= delivery_start_date` enforced).
- **Legal & Documents (`FileField`, `max_length=300`, private UUID path via `barter_document_upload_path`):**
  - `assignment_type`: `irrevocable_payment_order`, `cpr_endorsement`, `fiduciary_assignment`.
  - `withholding_notes`, `ccv_document`, `assignment_document`.
- **Constraint:** `uniq_trading_contract_per_company` on `(company, trading_cnpj, contract_number)`.

### 2.2 Supporting Entities
| Model | Purpose | Key Constraints / Fields |
| :--- | :--- | :--- |
| `TradingContractAllocation` | Reserves a bag/kg quota of a `BarterOrder` against a `TradingContract`. | Unique `(trading_contract, barter_order)` (`uniq_trading_contract_barter_order_allocation`). Sum on contract `<= assigned_to_revenda_kg`; sum for order across non-canceled contracts `<= order.locked_kg`. |
| `TradingDelivery` | Scale delivery / consolidated trading statement + optional Revenda NF-e. | `delivered_at`, `net_weight_kg`, optional `farm_property`, optional `romaneio_number` (unique per contract when non-empty via `uniq_romaneio_per_trading_contract`), `romaneio_document`, `nfe_number`, `nfe_document`, `notes` (max 500 chars). |
| `TradingSettlement` | Bank `TED/PIX` receipt from Trading to Revenda. | `settled_at`, `settled_kg`, `net_received_brl`, optional `ptax_rate` (shown only for `USD` contracts), optional `payment_proof`, optional M2M `deliveries`, `notes`. |
| `SettlementOrderAllocation` | Auditable link recording how much of a settlement abated each `BarterOrder`. | Unique `(settlement, barter_order)`; `settled_kg > 0`. |
| `SettlementCPRAllocation` | Auditable link recording how much of a settlement abated each `CPR`. | Unique `(settlement, cpr)`; `settled_kg > 0`. |

---

## 3. Contract Status Lifecycle

Status is automatically maintained by `_sync_contract_status` (`app/barter/services/operations.py`):

1. `canceled` (`Cancelado`): Terminal manual status; never overwritten by `_sync_contract_status`.
2. `settled` (`Liquidado financeiro`): `settled_financial_kg >= assigned_to_revenda_kg`. Shows the **`Contrato liquidado`** green badge in the `header_actions` block of `contract_detail.html`.
3. `delivered` (`Entregue físico`): `delivered_physical_kg >= assigned_to_revenda_kg`.
4. `partial_delivery` (`Entrega parcial`): `delivered_physical_kg > 0` or `settled_financial_kg > 0`.
5. `active` (`Ativo`): Initial state with zero deliveries and settlements.

---

## 4. Core Business Rules & Services (`app/barter/services/operations.py`)

### 4.1 Contract Create, Edit & Cancel
- **Create (`TradingContractCreateView`):** Supports entering volumes in either `sc` or `kg` (`volume_unit`), converting `sc` using `ROUND_HALF_UP` (`* 60`), plus inline quick-creation of `TradingCompany` and `TradingWarehouse` via AJAX (`contract_form.js`).
- **Update (`TradingContractUpdateView`):**
  - Blocked when `contract.status` is `CANCELED` or `SETTLED` (redirects back to `contract_detail` with error).
  - `TradingContractForm` pre-populates `total_contract_kg` and `assigned_to_revenda_kg` in `sc`, preserves selected `origin_farms`, and prevents lowering `assigned_to_revenda_kg` below `max(allocated_total, delivered_physical_kg, settled_financial_kg)`.
  - Calls `sync_trading_contract_status(contract=self.object)` after saving.
- **Cancel (`TradingContractCancelView`, POST only):**
  - Confirmed via `#cancel-contract-modal` (`"Tem certeza que deseja cancelar este contrato?"`) in `contract_detail.html`.
  - Guarded by `get_trading_contract_cancel_block_reason(contract)` and `cancel_trading_contract(contract=...)` inside `transaction.atomic()` + `select_for_update()`.
  - Blocked if already `CANCELED`, `SETTLED`, has any deliveries (`delivered_physical_kg > 0` or `deliveries.exists()`), has any settlements (`settled_financial_kg > 0` or `settlements.exists()`), or still has `allocations.exists()`. Preserves the database record when canceled.

### 4.2 Origin Farms & CAR Socio-Environmental Compliance (`_build_origin_farms_summary`)
In `TradingContractDetailView`, `_build_origin_farms_summary(contract)` aggregates a deduplicated list of `FarmProperty` records across three sources:
1. `contract.origin_farms` (`Contrato (CCV)`)
2. `contract.allocations` (`Pedido <order_number>`)
3. `contract.deliveries` (`Entrega <romaneio_number or dd/mm/yyyy>`)

For each farm, it loads all `FieldPlot`s and each plot's latest `ComplianceCheck` to compute total monitored hectares, worst compliance severity (`clean` < `warning` < `blocked`), public database overlaps (**IBAMA**, **PRODES**, **FUNAI Indigenous Lands**, **ICMBio Conservation Units**), and crossed SICAR CAR polygons extracted from `details_json["hits"]`.

### 4.3 Order Allocations (`TradingContractAllocation`)
- `TradingContractAllocationForm` filters orders by `company`, `delivery_mode=EXTERNAL_TRADING`, excluding `CANCELED`, and filtered by `contract.participant` when `contract_holder == PRODUCER`.
- `order_available_caps` computes each order's remaining allocatable capacity: `min(order_unallocated_kg, order.pending_financial_kg, contract_remaining_kg)`.
- Removing an allocation (`TradingContractAllocationDeleteView`, supporting HTMX swap of `_contract_allocations_card.html`) is blocked by `get_contract_allocation_delete_block_reason` if the contract is `CANCELED`, `SETTLED`, `DELIVERED`, or already has deliveries/settlements.

### 4.4 Physical Deliveries (`TradingDelivery`)
- **Creation (`record_trading_delivery`):** Saves delivery (accepting `delivered_bags` or `net_weight_kg`), recomputes `contract.delivered_physical_kg`, syncs contract status, and propagates the capped physical delta (`min(kg, assigned_to_revenda_kg)`) to allocated `BarterOrder.delivered_physical_kg` via `_sync_contract_orders_physical_delta` (oldest `due_date` first on increase, newest first on decrease).
- **Allowed uploads (`TradingDeliveryForm`):**
  - `romaneio_document`: `.pdf`, `.xlsx`, `.xls`, `.csv`, `.jpg`, `.jpeg`, `.png`, `.webp`.
  - `nfe_document` (only `revenda` holder): `.pdf`, `.xml`.
- **HTMX Modals (`contract_detail.js` + `utils.js`):**
  - `TradingDeliveryDetailView` (`GET`): renders `_delivery_detail_modal.html` with `read_only=True`.
  - `TradingDeliveryUpdateView` (`GET`/`POST`): unlocks fields on `GET`, runs `update_trading_delivery` on `POST`, returns `HX-Redirect` to `contract_detail`.
  - `TradingDeliveryDeleteView` (`GET`/`POST`): renders `_delivery_delete_confirm_modal.html` (`"Tem certeza que deseja excluir esta entrega?"`) and executes `delete_trading_delivery`. Deletion is blocked if the contract is `CANCELED` or the delivery is linked to any `TradingSettlement` (`delivery.settlements.exists()`).
  - `TradingDeliveryDocumentView`: streams private `romaneio` or `nfe` files via `_stream_private_document` (`Cache-Control: private, no-store`, `X-Content-Type-Options: nosniff`).

### 4.5 Financial Settlements (`TradingSettlement`)
- **Creation (`record_trading_settlement`):**
  - Blocked if contract is `CANCELED`, `settled_kg <= 0`, or cumulative `settled_financial_kg + settled_kg > assigned_to_revenda_kg`.
  - Executes `_apply_settlement_allocations`:
    1. Abates `TradingContractAllocation` rows ordered by `barter_order__due_date, barter_order__pk`, creating `SettlementOrderAllocation` rows, updating `BarterOrder.settled_financial_kg`, calling `_sync_order_status`, and collecting `(order, order_delta)` pairs.
    2. Via `_apply_cpr_settlement_for_orders`, abates non-canceled `CPR`s **per `(order, order_delta)`** (filtering by `company_id`, `participant_id=order.participant_id`, and `orders=order`, ordered by `priority, due_date, pk`). Deltas across multiple settled orders sharing the same CPR are aggregated into a single `SettlementCPRAllocation` (`uniq_settlement_cpr`), ensuring neither another producer's payment nor unallocated contract excess over-settles a CPR.
- **Allowed uploads (`TradingSettlementForm`):** `payment_proof` accepts `.pdf`, `.jpg`, `.jpeg`, `.png`, `.webp`. `net_received_brl` uses BRL currency masking (`BarterUI.bindCurrencyMask` in `utils.js`).
- **HTMX Modals & Totals:**
  - `TradingSettlementDetailView`, `TradingSettlementUpdateView` (`update_trading_settlement`), `TradingSettlementDeleteView` (`delete_trading_settlement`), and `TradingSettlementDocumentView` mirror the delivery HTMX modal workflow (`_settlement_detail_modal.html`, `_settlement_delete_confirm_modal.html`).
  - Updating or deleting a settlement calls `_revert_settlement_allocations` inside `transaction.atomic()` to roll back `SettlementOrderAllocation` / `SettlementCPRAllocation` before reapplying or recalculating contract totals.
  - `contract_detail.html` renders a `<tfoot>` summary row totaling `settlements_total_kg`, `settlements_total_bags`, and `settlements_total_brl`.

---

## 5. URLs, Views, Templates & Frontend Assets

| Component | Files / Symbols |
| :--- | :--- |
| **Routes (`app/barter/urls.py`)** | `barter:contracts_list`, `barter:contract_create`, `barter:contract_detail`, `barter:contract_edit`, `barter:contract_cancel`, `barter:contract_allocation_delete`, `barter:contract_delivery_detail`, `barter:contract_delivery_edit`, `barter:contract_delivery_delete`, `barter:contract_delivery_document`, `barter:contract_settlement_detail`, `barter:contract_settlement_edit`, `barter:contract_settlement_delete`, `barter:contract_settlement_document` |
| **Views (`app/barter/views/`)** | `contracts.py` (`TradingContractListView`, `TradingContractCreateView`, `TradingContractUpdateView`, `TradingContractCancelView`, `TradingContractDetailView`, `TradingContractAllocationDeleteView`), `contract_deliveries.py` (`TradingDeliveryDetailView`, `TradingDeliveryUpdateView`, `TradingDeliveryDeleteView`, `TradingDeliveryDocumentView`), `contract_settlements.py` (`TradingSettlementDetailView`, `TradingSettlementUpdateView`, `TradingSettlementDeleteView`, `TradingSettlementDocumentView`) |
| **Forms (`app/barter/forms.py`)** | `TradingContractForm`, `TradingContractAllocationForm`, `TradingDeliveryForm`, `TradingSettlementForm` |
| **Templates (`app/barter/templates/barter/`)** | `contracts_list.html`, `contract_form.html`, `contract_detail.html`, `_contract_allocations_card.html`, `_delivery_detail_modal.html`, `_delivery_delete_confirm_modal.html`, `_settlement_detail_modal.html`, `_settlement_delete_confirm_modal.html` |
| **Static JS (`app/barter/static/barter/`)** | `contract_form.js`, `contract_detail.js`, `utils.js` |
