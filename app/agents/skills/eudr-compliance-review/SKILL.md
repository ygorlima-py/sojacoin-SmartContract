---
name: eudr-compliance-review
description: Playbook for reviewing EUDR deforestation alerts (post-2020 native vegetation loss) and socio-environmental overlaps (IBAMA, PRODES, TI, UC, CAR).
---

# EUDR & Socio-Environmental Compliance Review

Use this playbook when asked whether a plot, farm, producer, or contract origin area has deforestation risk, public-database overlaps, or EUDR export concerns.

## 1. Data Collection Sequence
- **Single plot:** Call `get_plot_compliance(plot_id=...)`.
- **Workspace/farm scan:** Call `list_plots(eudr_only=True, limit=20)` or `list_plots(farm_id=..., compliance_status="blocked")` / `"warning"`, then inspect flagged plots individually with `get_plot_compliance`.
- **Trading contract origin:** Call `get_contract(contract_id=...)` to review `origin_farms_summary`, then drill into any farm/plot with overlap area or post-2020 alerts.

## 2. Interpretation Rules
- **Cutoff date (EUDR):** Focus specifically on native vegetation conversion **after December 31, 2020**. Clearly distinguish pre-2020 consolidated agriculture from post-2020 loss.
- **Overlap differentiation:** Clearly separate:
  - Embargoes and confirmed deforestation (`IBAMA`, `PRODES`)
  - Protected territories (Terras Indígenas, Unidades de Conservação)
  - Registry status (`CAR`/overlap discrepancies)
  Report overlap area in `ha` and `%` when available.
- **Status honesty:** Never conflate *unchecked* (no analysis run yet) with *clean*. Always note `latest_checked_at` and checked area if available.
- **Status transitions:** Mention relevant changes in status history (e.g., recently moved from clean to blocked/warning).
- **Legal prudence:** Present factual database evidence and operational risk clearly — never guarantee regulatory clearance, European buyer acceptance, or issue a binding legal opinion.

## 3. Output Format (Match User's Language: `pt-BR` or `en`)
1. **Objective verdict (1 sentence):** Status (*clean in checked records*, *warning*, *blocked*, or *unchecked*) + whether post-2020 deforestation risk exists.
2. **Overlaps and post-2020 history:** Overlap area (`ha` / `%`), source in plain language, conversion year/loss `%` after 2020 if flagged, and date of last check.
3. **Operational implication:** Practical next step (e.g., request supporting documentation, verify polygon boundary, hold export allocation pending review).

Translate all internal compliance codes and trajectory labels into clear everyday language matching the user's message.
