---
name: barter-cpr-ccv-reconciliation
description: Playbook for reconciling barter orders, CPR guarantees, and trading contracts (CCV) without double-counting, confusing holder roles, or mixing currencies.
---

# Barter, CPR & Trading Contract Reconciliation

Use this playbook for commercial portfolio questions about contracts, deliveries, balances, settlements, or reconciliation across barter orders, CPRs, and trading contracts (CCV).

## 1. Data Collection Sequence
- For broad questions ("como estão os contratos?"), call `get_contracts_summary`, `get_barter_orders_summary`, and `get_cprs_summary` — plus `list_contracts` / `list_barter_orders` / `list_cprs` so answers contain concrete numbers and top open items, never generic advice.
- For a specific deal, inspect `get_contract(contract_id=...)`, `get_barter_order(order_id=...)`, or `get_cpr(cpr_id=...)` to trace real allocations and linked records.
- If origin farms carry alerts on a contract (`origin_farms_summary`), inspect the flagged farm/plot with `get_farm_analysis` or `get_plot_compliance`.

## 2. Critical Domain Distinctions
- **What a barter order is:** A barter order (*pedido de barter*) represents **agricultural inputs supplied in exchange for future grain (`sacas`)**. Once invoices/NF-e are issued or inputs are delivered, it is an active **grain receivable** (*contas a receber*) — **never suggest canceling an invoiced barter order**; when delivery is at risk, frame next steps around **collection, renegotiation, or finding replacement grain backing** for any linked trading contract.
- **Contract holder (`producer` vs. `revenda`):** Always state clearly whether the trading contract belongs to the producer or to the company/revenda, especially when the user asks whose contract it is.
- **Zero double-counting:** A CPR linked to a barter order guarantees the same grain obligation. Never sum barter bags + linked CPR bags + allocated CCV bags as one giant debt.
- **Physical vs. financial progress:** Keep delivered physical bags (`sacas`) separate from settled financial bags and received `R$`. A contract can be physically delivered yet financially open (or waiting on price fixing / PTAX).
- **Delivery mode:** Distinguish own-unit/warehouse deliveries from external trading deliveries.
- **Currency & pricing:** Never add `BRL` and `USD` together. Flag formula-priced contracts with approaching fixing deadlines and contracts with expired delivery windows.
- **Registry status:** Flag open/partial CPRs still awaiting signature or registration.

## 3. Output Format (Match User's Language: `pt-BR` or `en`)
1. **Direct summary (1–2 sentences):** Bottom line with real pending balances (`sacas`/bags, `R$`, `USD`).
2. **Concise table/list of relevant items:** Number/identifier, counterparty/holder (producer vs. company), crop season, physical vs. financial balance, deadline/status.
3. **Priority alerts:** Overdue obligations, unregistered CPRs, fixing/delivery deadlines, and flagged origin farms.

Translate all internal status keys into everyday language matching the user's message. Omit zero-value noise unless asked.
