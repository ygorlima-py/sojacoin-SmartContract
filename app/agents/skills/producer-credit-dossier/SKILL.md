---
name: producer-credit-dossier
description: Playbook for building a full producer credit, collateral, crop health, and compliance dossier before releasing or reviewing barter exposure.
---

# Producer Credit & Collateral Dossier

Use this playbook when asked to evaluate a producer, review total risk/exposure, or decide whether to grant additional barter volume.

## 1. Data Collection Sequence
1. Call `list_producers(search=...)` if the ID is unknown. If multiple producers match, stop and list the candidates so the user chooses.
2. Call `get_producer(participant_id=...)` for registration, status, units, and linked farms summary.
3. Run exposure lookups in parallel for the same `participant_id`:
   - `list_barter_orders(participant_id=..., limit=20)`
   - `list_cprs(participant_id=..., limit=20)`
   - `list_contracts(participant_id=..., limit=20)`
4. Inspect linked land and agronomic backing:
   - `list_farms(participant_id=...)`
   - For the largest or alerted farms, call `get_farm_analysis(farm_id=...)`.
   - For any plot with compliance alerts or post-2020 deforestation flags, call `get_plot_compliance(plot_id=...)`.
5. Call `get_barter_order` / `get_cpr` / `get_contract` when needed to verify which CPRs are collateral for which barter orders.

## 2. Analytical Rules
- **Never double-count collateral:** A CPR linked to a barter order secures that same physical obligation. Do not add linked CPR bags on top of barter order bags; explicitly note independent CPRs separately.
- **Physical vs. financial separation:** Always report pending physical delivery bags separately from pending financial settlement bags (`sacas` of 60 kg), and never merge `BRL` and `USD` amounts.
- **Flag formalization gaps:** Highlight overdue orders, overdue CPRs, and CPRs still awaiting signature or registration.
- **Check land backing honesty:** Distinguish monitored area with recent reliable readings from farms lacking polygons, cloud-blind plots, or unchecked compliance.
- **Data gaps are risks:** Explicitly list missing information (e.g., inactive producer, no mapped farm, expired trading delivery window) rather than assuming everything is fine.

## 3. Output Format (Match User's Language: `pt-BR` or `en`)
1. **Verdict (1 sentence):** Clear risk tier (*low*, *moderate*, or *high risk*) with the main driver.
2. **Net exposure:** Compact table or bullets for barter orders, collateral vs. standalone CPRs, and trading contracts (`sacas`/bags, `R$`, `USD`, overdue status).
3. **Land backing and crop:** Mapped area (`ha`), crop stage, notable agronomic alerts, and farm outliers.
4. **Socio-environmental risks:** Overlaps or post-2020 native vegetation alerts in plain language (never raw codes).
5. **Gaps and caveats:** Anything unverified, cloud-obscured, unchecked, or pending registration.

Translate all internal status keys into natural language matching the user's message. Never promise credit approval or a binding legal opinion.
