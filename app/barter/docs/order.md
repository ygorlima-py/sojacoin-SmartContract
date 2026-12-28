# Barter Orders & Guarantees (`BarterOrder`, `OwnUnitOrderDelivery` & `CPR`)

The **Order** module represents commercial agricultural input packages (`BarterOrder`) sold to a producer and locked in soybean bags (`60 kg/sc`), supporting both **external trading triangular barter** and **own-warehouse (`Unit`) direct barter**, backed by physical **CPR** guarantees (`CPR`).

---

## 1. Data Models (`app/barter/models.py`)

### 1.1 `BarterOrder`
Represents an input package agreement between the Revenda (`Company`) and a Producer (`Participant`).

- **Delivery Modes (`DeliveryMode`):**
  - `external_trading` (`Trading externa (triangular)` — default): grain is delivered to an external trading under `TradingContract`s; no SJC is minted.
  - `own_unit` (`Armazém próprio (gera SJC)`): grain enters a company-owned `Unit` via `receipts.Receipt` and settles when `issuance_batches.IssuanceBatch` completes (minting SJC). `delivery_unit` is **required** when `delivery_mode == own_unit`.
- **Statuses (`Status`):**
  - `draft` (`Rascunho`), `active` (`Ativo` — default), `partial_delivery` (`Entrega parcial`), `settled` (`Liquidado`), `defaulted` (`Inadimplente`), `canceled` (`Cancelado`).
- **Core Fields:**
  - `company` (`PROTECT`), `participant` (`Participant`, `PROTECT`), optional `farm_property` (`FarmProperty`, `PROTECT`).
  - `order_number` (`CharField(max_length=64)`), `crop_year` (`CharField(max_length=32)`), `package_description` (`max_length=500`, optional), `order_document` (`FileField`, `max_length=300`, optional PDF/image).
  - `currency` (`BRL` | `USD`, default `BRL`), `package_value` (`DecimalField(14, 2)`), `locked_price_per_bag` (`DecimalField(12, 2)`), `locked_kg` (`PositiveBigIntegerField`).
  - `delivery_mode`, optional `delivery_unit` (`companies.Unit`), `due_date` (`DateField`).
  - Progress counters: `delivered_physical_kg` (default `0`), `settled_financial_kg` (default `0`), `created_by`, and transferable `responsible_user` (auto-defaulted from `created_by`).
- **Computed Properties:**
  - `currency_symbol` (`US$` or `R$`), `locked_bags`, `delivered_physical_bags`, `settled_financial_bags`, `pending_physical_kg`, `pending_financial_kg`.
- **Constraint & Indexes:**
  - `uniq_barter_order_number_per_company` on `(company, order_number)`.
  - Indexes on `(company, status, crop_year)` and `(company, participant)`.

### 1.2 `OwnUnitOrderDelivery`
Links a physical `receipts.Receipt` at the Revenda's own warehouse (`Unit`) to an `OWN_UNIT` `BarterOrder`.

- **Fields:** `barter_order` (`PROTECT`), `receipt` (`PROTECT`), optional `issuance_batch` (`IssuanceBatch`, `PROTECT`), `allocated_kg` (`PositiveBigIntegerField`), `physical_applied` (`BooleanField`, `editable=False`), `financial_settled` (`BooleanField`, `editable=False`).
- **Constraint:** `uniq_own_unit_order_receipt` on `(barter_order, receipt)`.
- **Validation invariants (`clean()`):**
  - Order must use `delivery_mode == OWN_UNIT`.
  - Receipt and order must share the same `company`, `participant`, `unit` (`receipt.unit == order.delivery_unit`), and `crop_year`.
  - If `receipt.weighing_ticket` exists, cumulative `allocated_kg` across orders for that receipt cannot exceed `weighing_ticket.net_weight_kg`.

### 1.3 `CPR` (Physical Guarantee Linked to Orders)
Tracks physical CPR guarantees issued by a producer (`participant`) backing one or more `BarterOrder`s (`orders` `ManyToManyField`).

- **Statuses (`CPR.Status`):** `open`, `partial`, `settled`, `overdue`, `canceled`.
- **Key Fields:** `company`, `participant`, `orders`, `cpr_number` (unique per company via `uniq_cpr_number_per_company`), `crop_year`, optional `delivery_unit`, `initial_kg`, `settled_kg`, `due_date`, `priority` (lower number settles first; ordered `("priority", "due_date", "pk")`), `signed_document` (`FileField`, `max_length=300`), `document_hash`, `created_by`, `responsible_user`, and optional on-chain fields (`onchain_cpr_id`, `tx_hash`, `onchain_status`).

---

## 2. Bag Calculation, Editing & Locking (`BarterOrderForm`)

- **Auto-calculation:** Users input `locked_bags` (`sc`) and `locked_price_per_bag`. On validation, `BarterOrderForm.clean()` sets:
  - `locked_kg = round_half_up(locked_bags * 60)`
  - `package_value = round_half_up(locked_bags * locked_price_per_bag, 0.01)`
- **Allowed upload (`order_document`):** `.pdf`, `.jpg`, `.jpeg`, `.png`, `.webp` (streamed privately inline by `BarterOrderDocumentView` using `_stream_private_document`).
- **Commercial Field Locking (`BarterOrderForm.commercial_fields_locked`):**
  - When updating an order that already has movements or contract links (`delivered_physical_kg > 0`, `settled_financial_kg > 0`, `own_unit_deliveries`, `settlement_allocations`, or `trading_allocations`), the fields `participant`, `delivery_mode`, `delivery_unit`, `currency`, `locked_bags`, and `locked_price_per_bag` are disabled to preserve balance integrity.
  - Orders with status `CANCELED` or `SETTLED` cannot be opened or submitted for editing in `BarterOrderUpdateView` (redirects to `barter:order_detail` with an error message).

---

## 3. Physical & Financial Delivery Flows

### 3.1 Own-Warehouse Flow (`own_unit` — `app/barter/services/own_unit.py`)
1. **Linking a Receipt (`link_receipt_to_barter_order`):**
   - Triggered from `BarterOrderDetailView` (`POST` action `link_receipt`) using eligible company receipts matching `(participant, delivery_unit, crop_year)` and not `CANCELLED`.
   - If `allocated_kg` is omitted, auto-allocates `min(available_receipt_kg, order.pending_physical_kg or available_receipt_kg)` from `weighing_ticket.net_weight_kg`.
   - Immediately applies physical delivery if `receipt.status == BLOCKCHAIN_CONFIRMED`, and immediately applies financial settlement if the receipt already belongs to a `COMPLETED` `IssuanceBatch`.
2. **Receipt Confirmation Sync (`sync_confirmed_receipt_to_barter`):**
   - Finds `OwnUnitOrderDelivery` rows for the confirmed `Receipt` where `physical_applied=False`, increments `order.delivered_physical_kg`, updates status (`_sync_order_status`), and marks `physical_applied=True`.
3. **SJC Batch Completion Sync (`sync_completed_batch_to_barter`):**
   - Finds `OwnUnitOrderDelivery` rows linked to receipts in the `COMPLETED` `IssuanceBatch` where `financial_settled=False`.
   - Ensures physical delivery was applied, increments `order.settled_financial_kg` by `min(allocated_kg, order.pending_financial_kg)`, syncs order status, and abates compatible non-canceled `CPR`s (`company, participant=order.participant, orders=order`) ordered by `("priority", "due_date", "pk")`.

### 3.2 External Trading Flow (`external_trading` — `app/barter/services/operations.py`)
- Order volume is allocated (split across one or more `TradingContract`s) via `TradingContractAllocation`.
- `TradingDelivery` creates/edits/deletes update `order.delivered_physical_kg` via `_sync_contract_orders_physical_delta` (capped by `contract.assigned_to_revenda_kg` and each order's `alloc.allocated_kg` / `pending_physical_kg`).
- `TradingSettlement` creates/edits/deletes update `order.settled_financial_kg` (`SettlementOrderAllocation`) and linked `CPR.settled_kg` (`SettlementCPRAllocation`) via `_apply_settlement_allocations` and `_revert_settlement_allocations`.

---

## 4. Cancellation & Overdue Statuses (`app/barter/services/operations.py`)

### 4.1 Order Cancellation (`BarterOrderCancelView`, POST only)
- Confirmed via `#cancel-order-modal` in `order_detail.html` (`order_detail.js`).
- Guarded by `get_barter_order_cancel_block_reason` and `cancel_barter_order` (`transaction.atomic()` + `select_for_update()`):
  - Blocked if `CANCELED`, `SETTLED`, has `delivered_physical_kg > 0` or `settled_financial_kg > 0`, has `own_unit_deliveries`, has `settlement_allocations`, or is allocated to any `TradingContract` (`trading_allocations.exists()`).
  - Sets `status = BarterOrder.Status.CANCELED` while keeping the record intact.

### 4.2 Overdue Recalculation (`recalculate_overdue_statuses` & Celery Beat)
- Executed daily at `03:15 UTC` across active companies by `barter.tasks.recalculate_all_companies_overdue_statuses_task` (`CELERY_BEAT_SCHEDULE["barter-daily-overdue-recalculation"]`):
- For a given `company_id` and reference date `as_of` (defaults to `timezone.localdate()`):
  - Marks `ACTIVE` or `PARTIAL_DELIVERY` orders past `due_date` with `pending_financial_kg > 0` as `BarterOrder.Status.DEFAULTED`.
  - Marks `OPEN` or `PARTIAL` CPRs past `due_date` with `outstanding_kg > 0` as `CPR.Status.OVERDUE`.

---

## 5. URLs, Views, Templates & Frontend Assets

| Component | Files / Symbols |
| :--- | :--- |
| **Routes (`app/barter/urls.py`)** | `barter:orders_list`, `barter:order_create`, `barter:order_detail`, `barter:order_edit`, `barter:order_cancel`, `barter:order_document`, `barter:cprs_list`, `barter:cpr_create`, `barter:cpr_detail` |
| **Views (`app/barter/views/`)** | `orders.py` (`BarterOrderListView`, `BarterOrderCreateView`, `BarterOrderUpdateView`, `BarterOrderDetailView`, `BarterOrderDocumentView`, `BarterOrderCancelView`), `cprs.py` (`CPRListView`, `CPRCreateView`, `CPRDetailView`) |
| **Forms (`app/barter/forms.py`)** | `BarterOrderForm`, `CPRForm` |
| **Templates (`app/barter/templates/barter/`)** | `orders_list.html`, `order_form.html`, `order_detail.html`, `cprs_list.html`, `cpr_form.html`, `cpr_detail.html` |
| **Static JS (`app/barter/static/barter/`)** | `order_form.js` (farm filtering by producer, live kg/value calculation, own-unit toggle, dropzone), `order_detail.js` (cancel confirmation modal), `utils.js` |
