---
name: portfolio-triage
description: Playbook for generating a prioritized executive briefing of overdue orders, unregistered CPRs, contract deadlines, and blocked/critical farms.
---

# Portfolio Risk & Operations Triage

Use this playbook for broad executive questions such as "o que merece minha atenção hoje?", "me dê um briefing da carteira", or "onde estão os maiores riscos agora?".

## 1. Data Collection Sequence
Call overview tools in parallel first:
- `get_dashboard_summary`
- `get_barter_orders_summary`
- `get_cprs_summary`
- `get_contracts_summary`
- `get_geomonitoring_summary`

Then pull only the concrete top-priority lists where counts > 0:
- `list_barter_orders(overdue_only=True, limit=10)`
- `list_cprs(unregistered_only=True, limit=10)`
- `list_plots(eudr_only=True, limit=10)` or `list_plots(compliance_status="blocked", limit=10)`
- `list_contracts(limit=10)` when fixing deadlines or expired delivery windows exist.

## 2. Prioritization Order
Rank items strictly by financial/operational urgency:
1. **Crítico / imediato:** Overdue barter orders or defaulted orders, overdue CPRs, blocked plots / post-2020 deforestation alerts linked to active deliveries.
2. **Alto:** Unregistered/unsigned open CPRs, trading contracts with expired delivery windows or imminent price-fixing deadlines.
3. **Monitoramento:** Critical agronomic alerts across large monitored areas, pending warehouse receipts needing review (only when present in dashboard data).

## 3. Rules & Output Format (Match User's Language: `pt-BR` or `en`)
- **Zero fluff:** Open with a 1-sentence pulse summary of the portfolio.
- **Prioritized short list:** Group by urgency (Urgent / Attention / Monitoring) with real names, counts, `sacas`/bags, `R$` / `USD` (kept separate), and dates.
- **No double-counting:** Never add linked CPR bags on top of barter order bags in headline totals.
- **Quiet when clean:** Skip categories with zero alerts instead of listing empty sections.

Never leak internal field names, raw codes, or system/infrastructure terms.
