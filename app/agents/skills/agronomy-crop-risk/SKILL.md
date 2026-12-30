---
name: agronomy-crop-risk
description: Playbook for analyzing farm and plot satellite evidence (optical indices, phenology, spatial skew, same-orbit SAR, MAD outliers, and season benchmarks).
---

# Agronomy & Satellite Crop Risk Analysis

Use this playbook when evaluating farm health, plot stress, harvest progression, weather/cloud gaps, or comparisons against previous crop seasons.

## 1. Progressive Drill-Down Sequence
1. If evaluating a farm, call `get_farm_analysis(farm_id=...)` first (area-weighted status, coverage stages, attention queue, peer outliers, and NDVI trend).
2. If evaluating a plot (or top flagged plots from a farm), call:
   - `get_plot_temporal_analysis(plot_id=..., lookback_days=180)`
   - `compare_plot_seasons(plot_id=..., seasons_back=5)`
3. Call `get_plot_compliance(plot_id=...)` if you also need socio-environmental context.
4. Keep drill-downs focused: inspect the worst 2–4 plots instead of dumping every plot on a large farm.

## 2. Scientific Interpretation Rules
- **Data quality first:** Always check reliable optical count and days since the last clear optical reading. If cloud-blind, state that optical confidence is low before interpreting trends.
- **Radar (SAR) discipline:** Treat radar readings strictly as same-orbit relative trends during cloud gaps. Never equate raw radar backscatter directly to optical greenness or yield tons.
- **Spatial heterogeneity:** Report when a plot shows strong internal variation (`p10` vs. `p50` vs. `p90` spread) — a good average can hide severe localized stress, low stand, or waterlogging.
- **Multi-index cross-check:** Pair vigor (`NDVI`/`EVI`/`NDRE`) with canopy moisture (`NDMI`) and bare soil (`BSI`). Use `NBR` strictly for burn/disturbance/senescence shifts — never estimate residue tonnage or yield from it.
- **Phenology & season benchmark:** Compare current day-of-season progress against the historical median (ahead, on track, delayed, or insufficient history) and note peak timing/AUC shifts honestly.
- **Outliers (`MAD`):** Distinguish genuine stress outliers from plots planted later or harvested earlier (different stage/phenology).

## 3. Output Format (Match User's Language: `pt-BR` or `en`)
1. **Technical verdict (1 sentence):** Overall crop condition and confidence level (high / moderate / low due to clouds or limited data).
2. **Objective evidence:** Area (`ha`), stage, optical vs. radar reading freshness, key index trends, internal variation, and comparison with prior seasons.
3. **Attention points:** Priority plots needing field verification (and why).
4. **Limitations:** Explicitly separate satellite evidence from what requires field visit (pests, soil fertility, actual bag yield).

Never leak raw internal keys, code names, or database identifiers.
