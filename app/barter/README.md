# Barter (`barter`)

> **Status:** Implemented (Phases 1–2 off-chain & direct-warehouse integration live, plus daily Celery Beat overdue recalculation; Phase 3 Grain-Desk consolidated dashboard and Phase 4 smart-contract integration remain planned). See [order.md](docs/order.md), [order_invoice.md](docs/order_invoice.md), [contract.md](docs/contract.md), and [trading.md](docs/trading.md) for detailed implementation specs.

The `barter` app manages commercial barter operations (**Pacotes de Insumos / Pedidos em Barter**), physical guarantees (**CPR Física**), triangular grain contracts with external tradings (**CCV + Cessão de Crédito / Ordem Irrevogável de Pagamento**), and physical/financial settlement tracking tailored to Brazilian agribusiness practices (especially **Mato Grosso** and **Rondônia**).

---

## 1. Architectural Decision: Option B (External Trading)

In SojaCoin, **1 SJC = 60 kg (1 bag) of physical soybeans stored in an audited `Unit`**.

Under **Option B**:

- **Delivery at the Revenda's own warehouse (`companies.Unit`) — Direct Barter:**
  - Uses the existing [`receipts`](../receipts/) (`Receipt`, `WeighingTicket`, `TaxInvoice`) and [`issuance_batches`](../issuance_batches/) flows.
  - Physical grain enters the `Unit`, generates **SJC** on-chain, and automatically abates compatible CPRs in [`GuaranteesModule.sol`](../../contracts/src/contracts/modules/GuaranteesModule.sol).
- **Delivery at an external Trading (Amaggi, Bunge, Cargill, etc.) — Triangular Barter:**
  - The Trading is treated as an **external off-chain agent**.
  - **No SJC is minted** for grain delivered at an external Trading silo (because that grain is not physically custodied or audited inside a SojaCoin `Unit`).
  - The platform tracks the complete document and financial chain: **Barter Order (Pacote) → CPR → Trading Contract (CCV + Assignment) → Weighing Ticket (Romaneio) + NF-e → TED/PIX Settlement → CPR Closure**.

---

## 2. Core Domain Concepts (Real-World Separation)

| Concept | Parties | Role in the Operation |
| :--- | :--- | :--- |
| **Pedido em Barter / Pacote (`BarterOrder`)** | Revenda × Produtor | Input package sale converted into **soybean bags** at the agreed parity price for a specific crop year and farm. |
| **CPR Física (`CPR`)** | Produtor → Revenda | Extrajudicial guarantee title (extraconcursal protection in RJ, critical in MT/RO) backing the barter order(s). |
| **Contrato na Trading (`TradingContract`)** | Produtor × Trading *(with Assignment to Revenda)* | Grain purchase/sale contract (CCV) typically issued in the **producer's CPF/CNPJ** (for NF-e issuance, ICMS deferral, Funrural, FETHAB/MT, and FITHA/RO), paired with an **Irrevocable Payment Order / Credit Assignment** directing proceeds to the Revenda. |
| **Entrega & Liquidação (`TradingDelivery` / `TradingSettlement`)** | Trading → Revenda | Tracks each truck's weighing ticket (`romaneio`), NF-e contract-number matching, and actual **R$ (TED/PIX)** bank settlement to the Revenda. |

### Two-Stage Abatement Rule (Why Physical Delivery ≠ Paid Debt)

1. **Physical Abatement (Scale / Romaneio):**
   - `Net Clean & Dry Weight (kg) = Gross Weight − Tare − Moisture/Impurity/Damaged Deductions`
   - `Bags Delivered = Net Weight (kg) / 60`
   - Updates the **pending physical delivery balance** on the `TradingContract` and `BarterOrder`.
2. **Financial Settlement (NF-e + TED/PIX):**
   - The producer must issue the **NF-e** against the Trading referencing the **exact CCV contract number** in additional data (`dados adicionais`).
   - Only after the Trading pays the Revenda in **R$** (net of contractual withholdings such as Funrural, FETHAB, or FITHA) are the **`BarterOrder` and `CPR` definitively settled/closed**.

---

## 3. Integration with Existing Apps

- **`companies` (`Company`, `Unit`):** Identifies the Revenda (`Company`) and its own warehouses (`Unit`) when delivery is direct.
- **`participants` (`Participant`):** Identifies the rural producer and wallet address.
- **`geomonitoring` (`FarmProperty`):** Links barter orders to the monitored farm/plots (supporting harvest/yield risk alerts).
- **`receipts` (`Receipt`, `WeighingTicket`, `TaxInvoice`):** Handles physical deliveries made into the Revenda's own `Unit`.
- **`blockchain` (`GuaranteesModule.sol` / `sojacoin_cpr`):** Stores on-chain CPR registration, assignment (`assignCPR`), alternative unit authorization (`authorizeAlternativeCPRUnit`), and closure (`closeCPRByAgreement` or future external-settlement extension).
- **Navigation & Access (`templates/base.html`):** Unlike `receipts`, `issuance_batches`, and `redemptions` (which require `company_has_units`), `barter` sidebar links (`Pedidos`, `Contratos Trading`, `CPRs`) and views must require **only `nav_company_id` / active company membership** (like `geomonitoring`), because a Revenda without its own warehouse (`Unit`) operates triangular barter delivering directly to external Tradings.

---

## 4. Domain Data Model & Guard Rules

### 4.1 `BarterOrder` (Pacote / Pedido em Barter)
- Links: `company` (Revenda), `participant` (Produtor), `farm_property` (optional `geomonitoring.FarmProperty`).
- Commercial terms: `crop_year`, `package_value_brl`, `locked_price_per_bag_brl`, `locked_bags` / `locked_kg`, `delivery_mode` (`OWN_UNIT` | `EXTERNAL_TRADING`), `due_date`.
- Progress counters: `delivered_physical_kg`, `settled_financial_kg`, `status` (`DRAFT`, `ACTIVE`, `PARTIAL_DELIVERY`, `SETTLED`, `DEFAULTED`, `CANCELED`).

### 4.2 `CPR` (Garantia)
- Links: `company`, `participant`, `delivery_unit` (optional `companies.Unit`), `orders` (M2M or FK from `BarterOrder`).
- Terms: `cpr_number`, `crop_year`, `initial_bags` / `outstanding_bags`, `due_date`, `priority`, `signed_document` (PDF + Keccak-256 hash).
- On-chain sync fields: `onchain_cpr_id`, `tx_hash`, `onchain_status`.

### 4.3 `TradingContract` (Contrato na Trading + Cessão)
- Links: `company`, `participant`, `orders` (allocation of bags per `BarterOrder`).
- Contract data: `trading_name`, `trading_cnpj`, `contract_number` (CCV), `delivery_location`, `crop_year`, `total_contract_kg`, `assigned_to_revenda_kg`, `price_per_bag_brl`.
- Legal & fiscal: `assignment_type` (`IRREVOCABLE_PAYMENT_ORDER` | `CPR_ENDORSEMENT`), `withholding_notes` (Funrural, FETHAB/MT, FITHA/RO), `assignment_document` (PDF).

#### Allocation Limits & Removal Guard Rules (`TradingContractAllocation`)
- **Allocation capacity invariants (`TradingContractAllocation.clean` in `models.py`):**
  - **Contract cap:** The sum of `allocated_kg` across all allocations on a `TradingContract` cannot exceed `trading_contract.assigned_to_revenda_kg`.
  - **Order cap across contracts:** An order may be split across multiple contracts (uniqueness is enforced per `(trading_contract, barter_order)`), and the sum of `allocated_kg` for the same `BarterOrder` across non-canceled contracts cannot exceed `barter_order.locked_kg`.
  - **Bag entry & HTMX (`TradingContractAllocationForm`, `TradingContractDetailView`):** Users allocate in bags (`sc`, converted to `kg` at `60 kg/sc` with `ROUND_HALF_UP`), auto-filled from the remaining available balance, updating `#contract-allocations-card` via HTMX (`_contract_allocations_card.html`).
- **Allocation deletion access & business lock (`TradingContractAllocationDeleteView` in `views/contracts.py`, `get_contract_allocation_delete_block_reason` & `delete_trading_contract_allocation` in `services/operations.py`):**
  - **Access & isolation:** Accepts `POST` only (`405` on `GET`), protected by `ActiveCompanyRequiredMixin` (active authenticated user, active `CompanyMembership` for `company_id`, active `Company`) and company-scoped `get_object_or_404` checks on both `TradingContract` and `TradingContractAllocation` (returning `404` across companies). Only the `TradingContractAllocation` link row is deleted; `BarterOrder` and `TradingContract` records are preserved.
  - **Transactional guard (`transaction.atomic()` + `select_for_update()` on `TradingContract` and `TradingContractAllocation`):** Removal is blocked with `ValidationError` whenever the contract has ended or already has operational movements:
    1. `contract.status == TradingContract.Status.CANCELED` (`canceled`)
    2. `contract.status == TradingContract.Status.SETTLED` (`settled`)
    3. `contract.status == TradingContract.Status.DELIVERED` (`delivered`)
    4. `contract.delivered_physical_kg > 0` or `contract.deliveries.exists()` (physical deliveries/romaneios already recorded)
    5. `contract.settled_financial_kg > 0` or `contract.settlements.exists()` (financial settlements already recorded)
  - On rejection, HTMX requests re-render `#contract-allocations-card` with the localized error message (`alloc_feedback_kind="error"`); standard POST requests flash `messages.error` and redirect to `barter:contract_detail`.

### 4.4 `TradingDelivery` (Entregas & Extratos na Trading)
- Links: `trading_contract`, optional `farm_property`.
- Delivery / statement: `romaneio_number` (optional, unique per trading/contract when provided), `delivered_at`, `net_weight_kg`, `romaneio_document` (PDF, Excel/CSV, or image).
- Optional Revenda NF-e fields (shown only when `contract_holder == REVENDA`): `nfe_number`, `nfe_document`.

### 4.5 `TradingSettlement` (Liquidação Financeira TED/PIX)
- Links: `trading_contract`, `deliveries` (M2M to `TradingDelivery` batch), `barter_order` / `cpr` allocations.
- Financial data: `settled_at`, `net_received_brl`, `settled_kg`, `payment_proof` (PDF/image).

---

## 5. Implementation Roadmap

1. **Phase 1 — Off-chain Domain & Validations (`barter`) — Implemented:**
   - Core models (`BarterOrder`, `BarterOrderInvoice`, `OwnUnitOrderDelivery`, `CPR`, `CPRDocument`, `ThirdPartyCreditor`, `TradingCompany`, `TradingWarehouse`, `TradingContract`, `TradingContractAllocation`, `TradingDelivery`, `TradingSettlement`, `SettlementOrderAllocation`, `SettlementCPRAllocation`), forms, views, services, and XML/OpenRouter OCR invoice extraction.
   - Daily Celery Beat overdue task (`barter.tasks.recalculate_all_companies_overdue_statuses_task`, scheduled at `03:15 UTC` via `CELERY_BEAT_SCHEDULE`) marking past-due open orders and CPRs as `defaulted` / `overdue`.
2. **Phase 2 — Direct Warehouse Integration (`receipts` / `issuance_batches` → `barter`) — Implemented:**
   - Confirmed `Receipt` (`sync_confirmed_receipt_to_barter`) and completed `IssuanceBatch` (`sync_completed_batch_to_barter`) records linked via `OwnUnitOrderDelivery` update `BarterOrder` delivery/settlement balances and abate priority-ordered `CPR`s.
3. **Phase 3 — Revenda Grain-Desk Dashboard & Alerts — Planned:**
   - Unified pipeline view per crop year & producer: `Locked → Invoiced → Delivered (Scale) → NF-e Linked → Paid by Trading → CPR Closed`.
   - Operational alerts: missing NF-e on delivered loads, contract-number mismatch on scale/NF-e, and harvest gap alerts cross-referenced with `geomonitoring`.
4. **Phase 4 — Smart Contract Integration (`GuaranteesModule.sol`) — Planned:**
   - Build Django blockchain services calling `registerCPR`, `authorizeAlternativeCPRUnit`, `assignCPR`, and `closeCPRByAgreement` via `sojacoin_cpr.json`.
   - Evaluate extending `GuaranteesModule.sol` with an audited external-delivery settlement method that anchors `romaneio`, NF-e, and bank-settlement hashes on-chain without minting SJC.
