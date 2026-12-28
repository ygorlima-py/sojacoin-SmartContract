"""Pure, side-effect-free agronomic, spectral, SAR, phenology, and compliance analytics.

Built on top of persisted Sentinel-2 optical composites, orbit-separated Sentinel-1
SAR observations, MapBiomas annual land-use histories, PostGIS compliance checks,
and precomputed ``PlotInsight`` rows. Never triggers remote GEE/WFS/Celery calls.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
import statistics
from typing import Any

from django.utils import timezone

from geomonitoring.models import (
    ComplianceCheck,
    FieldPlot,
    PlotInsight,
    PlotLandUseHistory,
    PlotOpticalObservation,
    PlotSarObservation,
)
from geomonitoring.services.insights import (
    classify_coverage_stage,
    compute_ndmi_peer_baseline,
    extract_land_use_breakdown,
)
from geomonitoring.services.presentation import _build_farm_insight_summary
from geomonitoring.services.season_history import get_cached_season_comparison
from geomonitoring.types import (
    ComplianceHitSummary,
    ComplianceStatusTransition,
    DayOfSeasonBenchmark,
    FarmAnalyticsSummary,
    FarmIndexPeerBenchmark,
    FarmNdviTrendPoint,
    FarmPeerOutlier,
    IndexSpatialDistribution,
    InsightThresholds,
    LandUseSummaryInput,
    LandUseTrajectory,
    LandUseYearPoint,
    MultiIndexCrossSignal,
    NdmiPeerBaseline,
    OpticalSummaryInput,
    OpticalTimelineAnchor,
    PlotComplianceDossier,
    PlotPhenologyMetrics,
    PlotSeasonAnalytics,
    PlotTemporalAnalysis,
    SarCloudGapSignal,
    SeasonCurve,
    SeasonIndexSummary,
    SeasonWindowConfig,
)

MIN_RELIABLE_VALID_PIXEL_PCT = Decimal("50.00")
CLOUD_GAP_ALERT_DAYS = 14
OPTICAL_INDEX_FIELDS: tuple[str, ...] = ("ndvi", "ndre", "evi", "ndmi", "bsi", "nbr")
SKEW_INDEX_FIELDS: tuple[str, ...] = ("ndvi", "ndmi", "bsi")
FARM_BENCHMARK_INDICES: tuple[str, ...] = ("ndvi", "ndre", "evi", "ndmi", "bsi")

QUANT_2 = Decimal("0.01")
QUANT_4 = Decimal("0.0001")
_TWO = Decimal("2")
_MIN_HETEROGENEOUS_SPREAD = Decimal("0.20")
_SKEW_RATIO = Decimal("1.75")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(QUANT_2)


def _q4(value: Decimal) -> Decimal:
    return value.quantize(QUANT_4)


def _decimal_median(values: Sequence[Decimal]) -> Decimal:
    """Compute exact Decimal median over non-empty Decimal sequence."""

    return Decimal(str(statistics.median(values))).quantize(QUANT_4)


def _obs_index_value(obs: PlotOpticalObservation, index_name: str, stat: str = "mean") -> Decimal | None:
    return getattr(obs, f"{index_name}_{stat}", None)


def _extract_optical_snapshot(obs: PlotOpticalObservation | None) -> dict[str, Decimal | None]:
    """Return latest 6-index mean snapshot from one optical composite."""

    if obs is None:
        return {idx: None for idx in OPTICAL_INDEX_FIELDS}
    return {idx: _obs_index_value(obs, idx, "mean") for idx in OPTICAL_INDEX_FIELDS}


def _select_evenly_spaced_indices(total: int, target_count: int) -> list[int]:
    """Select sorted distinct indices uniformly covering ``[0, total - 1]``."""

    if total <= target_count:
        return list(range(total))
    if target_count <= 1:
        return [total - 1]
    selected: list[int] = []
    for step in range(target_count):
        pos = round(step * (total - 1) / (target_count - 1))
        if not selected or pos > selected[-1]:
            selected.append(pos)
    return selected


# ---------------------------------------------------------------------------
# 1. Optical reliability filtering, spatial skewness & trapezoidal AUC
# ---------------------------------------------------------------------------


def filter_reliable_optical(
    observations: Sequence[PlotOpticalObservation],
    *,
    min_valid_pixel_pct: Decimal = MIN_RELIABLE_VALID_PIXEL_PCT,
) -> list[PlotOpticalObservation]:
    """Return optical observations ordered ascending meeting valid-pixel minimum."""

    reliable = [
        obs
        for obs in observations
        if obs.ndvi_mean is not None
        and obs.valid_pixel_pct is not None
        and obs.valid_pixel_pct >= min_valid_pixel_pct
    ]
    return sorted(reliable, key=lambda item: item.observed_at)


def compute_index_spatial_distribution(
    obs: PlotOpticalObservation,
    index_name: str,
    *,
    heterogeneous_spread: Decimal = _MIN_HETEROGENEOUS_SPREAD,
    skew_ratio: Decimal = _SKEW_RATIO,
) -> IndexSpatialDistribution:
    """Measure intra-plot spatial spread (p90 - p10) and tail asymmetry."""

    mean = _obs_index_value(obs, index_name, "mean")
    std_dev = _obs_index_value(obs, index_name, "std_dev")
    p10 = _obs_index_value(obs, index_name, "p10")
    p50 = _obs_index_value(obs, index_name, "p50")
    p90 = _obs_index_value(obs, index_name, "p90")

    if p10 is None or p50 is None or p90 is None:
        return IndexSpatialDistribution(
            index=index_name,
            mean=mean,
            std_dev=std_dev,
            p10=p10,
            p50=p50,
            p90=p90,
            spread=None,
            upper_tail=None,
            lower_tail=None,
            skew_direction="insufficient_data",
            is_heterogeneous=False,
        )

    spread = _q4(max(Decimal("0"), p90 - p10))
    upper_tail = _q4(max(Decimal("0"), p90 - p50))
    lower_tail = _q4(max(Decimal("0"), p50 - p10))

    min_significant_tail = Decimal("0.04")
    tiny_opposite_tail = Decimal("0.005")
    skew_direction = "symmetric"
    if lower_tail >= min_significant_tail and (
        upper_tail <= tiny_opposite_tail or lower_tail >= upper_tail * skew_ratio
    ):
        skew_direction = "negative_localized_stress"
    elif upper_tail >= min_significant_tail and (
        lower_tail <= tiny_opposite_tail or upper_tail >= lower_tail * skew_ratio
    ):
        skew_direction = "positive_localized_peak"

    is_heterogeneous = spread >= heterogeneous_spread or (
        std_dev is not None and std_dev >= Decimal("0.10")
    )

    return IndexSpatialDistribution(
        index=index_name,
        mean=mean,
        std_dev=std_dev,
        p10=p10,
        p50=p50,
        p90=p90,
        spread=spread,
        upper_tail=upper_tail,
        lower_tail=lower_tail,
        skew_direction=skew_direction,
        is_heterogeneous=is_heterogeneous,
    )


def compute_trapezoidal_auc(points: Sequence[tuple[date, Decimal]]) -> Decimal | None:
    """Integrate ordered ``(date, value)`` series using exact day-step trapezoids."""

    if not points:
        return None
    if len(points) == 1:
        return Decimal("0.0000")

    ordered = sorted(points, key=lambda item: item[0])
    total = Decimal("0")
    for (prev_date, prev_val), (curr_date, curr_val) in zip(ordered, ordered[1:]):
        delta_days = (curr_date - prev_date).days
        if delta_days <= 0:
            continue
        total += Decimal(delta_days) * ((prev_val + curr_val) / _TWO)
    return _q4(total)


# ---------------------------------------------------------------------------
# 2. Phenology, deltas, and downsampled timeline extraction
# ---------------------------------------------------------------------------


def _delta_near_days(
    reliable: Sequence[PlotOpticalObservation],
    index_name: str,
    target_days: int,
    *,
    max_tolerance_days: int,
) -> Decimal | None:
    """Compute value change vs the reliable observation closest to ``latest - target_days``."""

    if len(reliable) < 2:
        return None
    latest = reliable[-1]
    latest_val = _obs_index_value(latest, index_name, "mean")
    if latest_val is None:
        return None

    target_date = latest.observed_at - timedelta(days=target_days)
    best_obs: PlotOpticalObservation | None = None
    best_distance: int | None = None
    for candidate in reliable[:-1]:
        cand_val = _obs_index_value(candidate, index_name, "mean")
        if cand_val is None or candidate.observed_at >= latest.observed_at:
            continue
        distance = abs((candidate.observed_at - target_date).days)
        if distance <= max_tolerance_days and (
            best_distance is None or distance < best_distance
        ):
            best_obs = candidate
            best_distance = distance

    if best_obs is None:
        return None
    base_val = _obs_index_value(best_obs, index_name, "mean")
    if base_val is None:
        return None
    return _q4(latest_val - base_val)


def _find_cycle_milestones(
    reliable: Sequence[PlotOpticalObservation],
    *,
    sos_ndvi_threshold: Decimal = Decimal("0.25"),
    eos_ndvi_threshold: Decimal = Decimal("0.35"),
) -> tuple[date | None, Decimal | None, date | None, date | None]:
    """Identify approximate SOS date, green-up rate/week, POS date, and EOS date."""

    if not reliable:
        return None, None, None, None

    peak_idx = max(range(len(reliable)), key=lambda idx: reliable[idx].ndvi_mean or Decimal("-1"))
    peak_obs = reliable[peak_idx]
    pos_date = peak_obs.observed_at

    # SOS: look backward from peak for last local bare/low trough or BSI peak, then forward crossing.
    bsi_candidates = [
        idx for idx in range(peak_idx + 1) if reliable[idx].bsi_mean is not None
    ]
    search_start = 0
    if bsi_candidates:
        bsi_peak_idx = max(bsi_candidates, key=lambda idx: reliable[idx].bsi_mean or Decimal("-1"))
        if (reliable[bsi_peak_idx].ndvi_mean or Decimal("0")) < sos_ndvi_threshold:
            search_start = bsi_peak_idx

    sos_obs: PlotOpticalObservation | None = None
    for idx in range(search_start, peak_idx + 1):
        val = reliable[idx].ndvi_mean
        if val is not None and val >= sos_ndvi_threshold:
            sos_obs = reliable[idx]
            break

    sos_date = sos_obs.observed_at if sos_obs is not None else None
    green_up_rate: Decimal | None = None
    if (
        sos_obs is not None
        and sos_obs.ndvi_mean is not None
        and peak_obs.ndvi_mean is not None
        and peak_obs.observed_at > sos_obs.observed_at
    ):
        weeks = Decimal((peak_obs.observed_at - sos_obs.observed_at).days) / Decimal("7")
        if weeks > Decimal("0"):
            green_up_rate = _q4((peak_obs.ndvi_mean - sos_obs.ndvi_mean) / weeks)

    # EOS: first reliable observation after POS where canopy drops to senescence/bare level.
    eos_date: date | None = None
    peak_ndvi = peak_obs.ndvi_mean or Decimal("0")
    dynamic_drop_floor = peak_ndvi * Decimal("0.65")
    for obs in reliable[peak_idx + 1 :]:
        if obs.ndvi_mean is None:
            continue
        if obs.ndvi_mean <= eos_ndvi_threshold or (
            peak_ndvi >= Decimal("0.55") and obs.ndvi_mean <= dynamic_drop_floor
        ):
            eos_date = obs.observed_at
            break

    return sos_date, green_up_rate, pos_date, eos_date


def _classify_trajectory_label(
    reliable: Sequence[PlotOpticalObservation],
    *,
    ndvi_delta_14d: Decimal | None,
    ndvi_delta_30d: Decimal | None,
) -> str:
    """Assign an objective short trajectory label from recent NDVI movement."""

    if not reliable:
        return "insufficient_data"
    latest_ndvi = reliable[-1].ndvi_mean
    if latest_ndvi is None:
        return "insufficient_data"

    if len(reliable) == 1:
        return "bare_soil_fallow" if latest_ndvi < Decimal("0.22") else "single_reading"

    ref_delta = ndvi_delta_14d if ndvi_delta_14d is not None else ndvi_delta_30d
    if ref_delta is not None:
        if ref_delta >= Decimal("0.06"):
            return "green_up"
        if ref_delta <= Decimal("-0.06"):
            return "senescence_or_harvest"

    if latest_ndvi >= Decimal("0.70"):
        return "peak_plateau"
    if latest_ndvi < Decimal("0.22"):
        return "bare_soil_fallow"
    return "stable"


def extract_plot_phenology(
    observations: Sequence[PlotOpticalObservation],
    *,
    as_of: date | None = None,
    min_valid_pixel_pct: Decimal = MIN_RELIABLE_VALID_PIXEL_PCT,
) -> PlotPhenologyMetrics:
    """Compute phenological milestones, trapezoidal AUC, cloud gaps, and recent deltas."""

    ordered_all = sorted(observations, key=lambda item: item.observed_at)
    reliable = filter_reliable_optical(
        ordered_all, min_valid_pixel_pct=min_valid_pixel_pct
    )

    ref_date = as_of or timezone.localdate()
    latest_reliable_date = reliable[-1].observed_at if reliable else None
    days_since_optical = (
        max(0, (ref_date - latest_reliable_date).days)
        if latest_reliable_date is not None
        else None
    )

    optical_cloud_since: date | None = None
    if ordered_all:
        trailing_cloudy = [
            obs
            for obs in ordered_all
            if latest_reliable_date is None or obs.observed_at > latest_reliable_date
        ]
        if trailing_cloudy:
            optical_cloud_since = trailing_cloudy[0].observed_at

    is_cloud_blind = bool(
        days_since_optical is not None and days_since_optical > CLOUD_GAP_ALERT_DAYS
    ) or (len(ordered_all) > 0 and len(reliable) == 0)

    sos_date, green_up_rate, pos_date, eos_date = _find_cycle_milestones(reliable)

    ndvi_points = [
        (obs.observed_at, obs.ndvi_mean)
        for obs in reliable
        if obs.ndvi_mean is not None
    ]
    evi_points = [
        (obs.observed_at, obs.evi_mean)
        for obs in reliable
        if obs.evi_mean is not None
    ]
    ndre_values = [obs.ndre_mean for obs in reliable if obs.ndre_mean is not None]
    evi_values = [val for _, val in evi_points]
    ndvi_values = [val for _, val in ndvi_points]

    ndvi_delta_14d = _delta_near_days(reliable, "ndvi", 14, max_tolerance_days=10)
    ndvi_delta_30d = _delta_near_days(reliable, "ndvi", 30, max_tolerance_days=12)
    ndvi_delta_60d = _delta_near_days(reliable, "ndvi", 60, max_tolerance_days=15)

    return PlotPhenologyMetrics(
        total_points=len(ordered_all),
        reliable_points=len(reliable),
        latest_reliable_date=latest_reliable_date,
        optical_cloud_since=optical_cloud_since,
        days_since_optical=days_since_optical,
        is_cloud_blind=is_cloud_blind,
        sos_date=sos_date,
        green_up_rate_per_week=green_up_rate,
        pos_date=pos_date,
        peak_ndvi=max(ndvi_values) if ndvi_values else None,
        peak_evi=max(evi_values) if evi_values else None,
        peak_ndre=max(ndre_values) if ndre_values else None,
        eos_date=eos_date,
        ndvi_auc=compute_trapezoidal_auc(ndvi_points),
        evi_auc=compute_trapezoidal_auc(evi_points),
        ndvi_delta_14d=ndvi_delta_14d,
        ndvi_delta_30d=ndvi_delta_30d,
        ndvi_delta_60d=ndvi_delta_60d,
        ndre_delta_14d=_delta_near_days(reliable, "ndre", 14, max_tolerance_days=10),
        evi_delta_14d=_delta_near_days(reliable, "evi", 14, max_tolerance_days=10),
        ndmi_delta_14d=_delta_near_days(reliable, "ndmi", 14, max_tolerance_days=10),
        bsi_delta_14d=_delta_near_days(reliable, "bsi", 14, max_tolerance_days=10),
        nbr_delta_14d=_delta_near_days(reliable, "nbr", 14, max_tolerance_days=10),
        trajectory_label=_classify_trajectory_label(
            reliable, ndvi_delta_14d=ndvi_delta_14d, ndvi_delta_30d=ndvi_delta_30d
        ),
    )


def downsample_optical_timeline(
    reliable_obs: Sequence[PlotOpticalObservation],
    *,
    max_anchors: int = 10,
) -> tuple[OpticalTimelineAnchor, ...]:
    """Select <= ``max_anchors`` representative composites preserving endpoints and peak NDVI."""

    if not reliable_obs:
        return ()
    ordered = sorted(reliable_obs, key=lambda item: item.observed_at)
    if len(ordered) <= max_anchors:
        chosen = ordered
    else:
        picked = set(_select_evenly_spaced_indices(len(ordered), max_anchors))
        peak_idx = max(
            range(len(ordered)), key=lambda idx: ordered[idx].ndvi_mean or Decimal("-1")
        )
        if peak_idx not in picked:
            # Replace the closest interior anchor so total never exceeds max_anchors.
            interior = [idx for idx in picked if idx not in (0, len(ordered) - 1)]
            if interior:
                closest = min(interior, key=lambda idx: abs(idx - peak_idx))
                picked.remove(closest)
            picked.add(peak_idx)
        chosen = [ordered[idx] for idx in sorted(picked)]

    return tuple(
        OpticalTimelineAnchor(
            observed_at=obs.observed_at,
            valid_pixel_pct=obs.valid_pixel_pct,
            ndvi=obs.ndvi_mean,
            ndre=obs.ndre_mean,
            evi=obs.evi_mean,
            ndmi=obs.ndmi_mean,
            bsi=obs.bsi_mean,
            nbr=obs.nbr_mean,
        )
        for obs in chosen
    )


# ---------------------------------------------------------------------------
# 3. Multi-index cross-signals (grounded in Sentinel-2 physics)
# ---------------------------------------------------------------------------


def evaluate_multi_index_signals(
    latest_obs: PlotOpticalObservation | None,
    *,
    phenology: PlotPhenologyMetrics | None = None,
    recent_obs: Sequence[PlotOpticalObservation] = (),
    peer_ndmi_baseline: NdmiPeerBaseline | None = None,
    spatial_metrics: Sequence[IndexSpatialDistribution] = (),
    thresholds: InsightThresholds | None = None,
) -> tuple[MultiIndexCrossSignal, ...]:
    """Synthesize multi-index agronomic signals beyond standalone NDVI."""

    if latest_obs is None:
        return ()

    cfg = thresholds or InsightThresholds.from_settings()
    signals: list[MultiIndexCrossSignal] = []

    ndvi = latest_obs.ndvi_mean
    ndre = latest_obs.ndre_mean
    evi = latest_obs.evi_mean
    ndmi = latest_obs.ndmi_mean
    bsi = latest_obs.bsi_mean
    nbr = latest_obs.nbr_mean

    ndre_delta_14d = phenology.ndre_delta_14d if phenology else None
    ndmi_delta_14d = phenology.ndmi_delta_14d if phenology else None
    ndvi_delta_14d = phenology.ndvi_delta_14d if phenology else None
    bsi_delta_14d = phenology.bsi_delta_14d if phenology else None
    nbr_delta_14d = phenology.nbr_delta_14d if phenology else None

    # 1) NDVI saturation masking chlorophyll / reproductive senescence via NDRE
    peak_ndre = phenology.peak_ndre if phenology else None
    ndre_drop_from_peak = (
        _q4(ndre - peak_ndre)
        if ndre is not None and peak_ndre is not None and phenology and phenology.pos_date
        else None
    )
    if ndvi is not None and ndvi >= Decimal("0.70") and ndre is not None:
        if (ndre_delta_14d is not None and ndre_delta_14d <= Decimal("-0.04")) or (
            ndre_drop_from_peak is not None and ndre_drop_from_peak <= Decimal("-0.06")
        ):
            evi_note = f" EVI atual em {evi}." if evi is not None else ""
            signals.append(
                MultiIndexCrossSignal(
                    code="saturation_ndre_divergence",
                    severity="warning",
                    label="NDVI saturado com queda de clorofila no NDRE",
                    evidence=(
                        f"NDVI permanece alto ({ndvi}), mas NDRE caiu para {ndre}"
                        f" (delta_14d={ndre_delta_14d}, pico={peak_ndre}).{evi_note}"
                    ),
                )
            )
        elif evi is not None and evi >= Decimal("0.65"):
            signals.append(
                MultiIndexCrossSignal(
                    code="high_active_biomass",
                    severity="info",
                    label="Dossel denso com alta biomassa ativa (EVI + NDRE)",
                    evidence=f"NDVI={ndvi}, EVI={evi} e NDRE={ndre} sustentados.",
                )
            )

    # 2) Early canopy water stress (NDMI dropping, below peer baseline, or dry <= -0.05 while NDVI active)
    if ndvi is not None and ndvi >= cfg.emergence_max_ndvi and ndmi is not None:
        peer_breach = bool(
            peer_ndmi_baseline is not None and ndmi < peer_ndmi_baseline.threshold
        )
        rapid_ndmi_drop = bool(
            ndmi_delta_14d is not None and ndmi_delta_14d <= Decimal("-0.05")
        )
        severe_dry_canopy = ndmi <= Decimal("-0.05")
        if peer_breach or rapid_ndmi_drop or severe_dry_canopy:
            baseline_note = (
                f" (mediana da fazenda={peer_ndmi_baseline.median_ndmi}, limite={peer_ndmi_baseline.threshold})"
                if peer_ndmi_baseline is not None
                else ""
            )
            signals.append(
                MultiIndexCrossSignal(
                    code="early_water_stress",
                    severity="warning",
                    label="Sinal precoce de estresse hídrico no dossel (NDMI)",
                    evidence=f"NDMI em {ndmi} (delta_14d={ndmi_delta_14d}) com NDVI ainda em {ndvi}{baseline_note}.",
                )
            )

    # 3) Localized sub-field stress detected by negative spatial skew (p10 << p50)
    skew_by_idx = {item.index: item for item in spatial_metrics}
    ndmi_skew = skew_by_idx.get("ndmi")
    if (
        ndmi_skew is not None
        and ndmi_skew.skew_direction == "negative_localized_stress"
        and ndmi_skew.p10 is not None
        and ndmi_skew.p50 is not None
    ):
        signals.append(
            MultiIndexCrossSignal(
                code="localized_water_stress_p10",
                severity="warning",
                label="Estresse hídrico em manchas localizadas (NDMI p10 << p50)",
                evidence=(
                    f"Mediana p50={ndmi_skew.p50}, mas p10={ndmi_skew.p10}"
                    f" (cauda inferior={ndmi_skew.lower_tail})."
                ),
            )
        )

    # 4) Bare soil / uneven emergence / R7-R8 dry-down / abrupt NBR disturbance
    if bsi is not None and ndvi is not None:
        bsi_skew = skew_by_idx.get("bsi")
        if bsi >= Decimal("0.08") and ndvi < Decimal("0.25"):
            signals.append(
                MultiIndexCrossSignal(
                    code="bare_soil_or_planting",
                    severity="info",
                    label="Solo exposto ou janela de pré-plantio/pós-colheita",
                    evidence=f"BSI={bsi} e NDVI={ndvi}.",
                )
            )
        elif (
            bsi_skew is not None
            and bsi_skew.skew_direction == "positive_localized_peak"
            and ndvi < Decimal("0.50")
        ):
            signals.append(
                MultiIndexCrossSignal(
                    code="uneven_emergence",
                    severity="warning",
                    label="Desuniformidade espacial de emergência/fechamento (BSI p90 elevado)",
                    evidence=f"BSI p50={bsi_skew.p50} vs p90={bsi_skew.p90} com NDVI={ndvi}.",
                )
            )

    if (
        ndvi_delta_14d is not None
        and ndvi_delta_14d <= Decimal("-0.08")
        and ((bsi_delta_14d is not None and bsi_delta_14d >= Decimal("0.04")) or (ndmi_delta_14d is not None and ndmi_delta_14d <= Decimal("-0.04")))
    ):
        signals.append(
            MultiIndexCrossSignal(
                code="senescence_drydown",
                severity="info",
                label="Transição de maturação/seca ou colheita (NDVI/NDMI em queda, BSI em alta)",
                evidence=f"Delta 14d: NDVI={ndvi_delta_14d}, NDMI={ndmi_delta_14d}, BSI={bsi_delta_14d}.",
            )
        )

    # Grounded NBR check: B8/B12 burn scar / severe canopy disturbance (NEVER residue tonnage).
    prior_high_nbr = any(
        obs.nbr_mean is not None and obs.nbr_mean >= Decimal("0.20")
        for obs in recent_obs[:-1]
    )
    if nbr is not None and (
        (nbr_delta_14d is not None and nbr_delta_14d <= Decimal("-0.18"))
        or (prior_high_nbr and nbr <= Decimal("-0.10"))
    ):
        signals.append(
            MultiIndexCrossSignal(
                code="abrupt_nbr_disturbance",
                severity="critical",
                label="Queda severa em NBR (cicatriz de queimada ou distúrbio agudo)",
                evidence=(
                    f"NBR (B8/B12) atual={nbr} (delta_14d={nbr_delta_14d});"
                    " requer checagem de foco de calor, queimada ou dano severo."
                ),
            )
        )

    return tuple(signals)


# ---------------------------------------------------------------------------
# 4. Same-orbit Sentinel-1 SAR cloud-gap analysis (strict orbit separation)
# ---------------------------------------------------------------------------


def analyze_sar_same_orbit(
    sar_observations: Sequence[PlotSarObservation],
    *,
    days_since_optical: int | None = None,
    lookback_days: int = 60,
    reference_date: date | None = None,
) -> SarCloudGapSignal:
    """Evaluate Sentinel-1 structural change strictly within a single orbit track."""

    ref_date = reference_date or timezone.localdate()
    cutoff = ref_date - timedelta(days=lookback_days)
    window_obs = [obs for obs in sar_observations if obs.observed_at >= cutoff]
    if not window_obs:
        window_obs = list(sar_observations)

    if not window_obs:
        return SarCloudGapSignal(
            orbit_pass=None,
            relative_orbit_number=None,
            observations_in_track=0,
            baseline_observed_at=None,
            latest_observed_at=None,
            days_since_sar=None,
            latest_dp_rvi=None,
            latest_vh_db=None,
            latest_vv_db=None,
            latest_vh_vv_diff_db=None,
            dp_rvi_delta=None,
            vh_db_delta=None,
            recent_dp_rvi_delta=None,
            recent_vh_db_delta=None,
            signal_code="no_sar_data",
            note="Nenhuma passagem Sentinel-1 SAR disponível para o talhão.",
        )

    grouped: dict[tuple[str, int | None], list[PlotSarObservation]] = defaultdict(list)
    for obs in window_obs:
        grouped[(obs.orbit_pass, obs.relative_orbit_number)].append(obs)

    # Prefer the most recent track that actually has >= 2 passes for valid same-orbit deltas.
    best_key = max(
        grouped.keys(),
        key=lambda key: (
            len(grouped[key]) >= 2,
            max(item.observed_at for item in grouped[key]),
            len(grouped[key]),
        ),
    )
    track = sorted(grouped[best_key], key=lambda item: item.observed_at)
    first_obs = track[0]
    latest_obs = track[-1]
    prev_obs = track[-2] if len(track) >= 2 else None

    dp_rvi_delta = (
        _q4(latest_obs.dp_rvi - first_obs.dp_rvi)
        if len(track) >= 2 and latest_obs.dp_rvi is not None and first_obs.dp_rvi is not None
        else None
    )
    vh_db_delta = (
        _q4(latest_obs.vh_db - first_obs.vh_db)
        if len(track) >= 2 and latest_obs.vh_db is not None and first_obs.vh_db is not None
        else None
    )
    recent_dp_rvi_delta = (
        _q4(latest_obs.dp_rvi - prev_obs.dp_rvi)
        if prev_obs is not None and latest_obs.dp_rvi is not None and prev_obs.dp_rvi is not None
        else None
    )
    recent_vh_db_delta = (
        _q4(latest_obs.vh_db - prev_obs.vh_db)
        if prev_obs is not None and latest_obs.vh_db is not None and prev_obs.vh_db is not None
        else None
    )

    orbit_desc = f"{best_key[0]} rel={best_key[1] if best_key[1] is not None else 'N/A'}"
    cloud_note = (
        f" (janela óptica sem leitura há {days_since_optical}d)"
        if days_since_optical is not None and days_since_optical > CLOUD_GAP_ALERT_DAYS
        else ""
    )

    if len(track) < 2:
        signal_code = "single_pass_only"
        note = f"Apenas 1 passagem SAR na órbita {orbit_desc}; aguardando segunda passagem para delta."
    elif (recent_dp_rvi_delta is not None and recent_dp_rvi_delta <= Decimal("-0.10")) or (
        recent_vh_db_delta is not None and recent_vh_db_delta <= Decimal("-2.50")
    ) or (
        dp_rvi_delta is not None and dp_rvi_delta <= Decimal("-0.12")
    ):
        signal_code = "abrupt_structural_drop"
        note = (
            f"Queda estrutural abrupta na órbita {orbit_desc}{cloud_note};"
            " compatível com colheita ou acamamento severo."
        )
    elif (dp_rvi_delta is not None and dp_rvi_delta >= Decimal("0.08")) or (
        vh_db_delta is not None and vh_db_delta >= Decimal("1.50")
    ):
        signal_code = "rising_biomass_under_clouds"
        note = f"Ganho estrutural contínuo na órbita {orbit_desc}{cloud_note}."
    else:
        signal_code = "stable_canopy"
        note = f"Estrutura do dossel estável na órbita {orbit_desc}{cloud_note}."

    return SarCloudGapSignal(
        orbit_pass=best_key[0],
        relative_orbit_number=best_key[1],
        observations_in_track=len(track),
        baseline_observed_at=first_obs.observed_at if len(track) >= 2 else None,
        latest_observed_at=latest_obs.observed_at,
        days_since_sar=max(0, (ref_date - latest_obs.observed_at).days),
        latest_dp_rvi=latest_obs.dp_rvi,
        latest_vh_db=latest_obs.vh_db,
        latest_vv_db=latest_obs.vv_db,
        latest_vh_vv_diff_db=latest_obs.vh_vv_diff_db,
        dp_rvi_delta=dp_rvi_delta,
        vh_db_delta=vh_db_delta,
        recent_dp_rvi_delta=recent_dp_rvi_delta,
        recent_vh_db_delta=recent_vh_db_delta,
        signal_code=signal_code,
        note=note,
    )


# ---------------------------------------------------------------------------
# 5. Integrated temporal plot builder
# ---------------------------------------------------------------------------


def build_plot_temporal_analysis(
    plot: FieldPlot,
    optical_observations: Sequence[PlotOpticalObservation],
    sar_observations: Sequence[PlotSarObservation],
    *,
    insight: PlotInsight | None = None,
    peer_ndmi_baseline: NdmiPeerBaseline | None = None,
    lookback_days: int = 180,
    reference_date: date | None = None,
    max_anchors: int = 10,
) -> PlotTemporalAnalysis:
    """Build complete temporal optical + skewness + cross-signal + SAR plot digest."""

    ref_date = reference_date or timezone.localdate()
    cutoff = ref_date - timedelta(days=lookback_days)
    scoped_optical = sorted(
        [obs for obs in optical_observations if obs.observed_at >= cutoff],
        key=lambda item: item.observed_at,
    )
    reliable = filter_reliable_optical(scoped_optical)
    latest_reliable = reliable[-1] if reliable else None

    phenology = extract_plot_phenology(scoped_optical, as_of=ref_date)

    spatial_skew = (
        tuple(
            compute_index_spatial_distribution(latest_reliable, idx)
            for idx in SKEW_INDEX_FIELDS
        )
        if latest_reliable is not None
        else ()
    )
    cross_signals = evaluate_multi_index_signals(
        latest_reliable,
        phenology=phenology,
        recent_obs=reliable,
        peer_ndmi_baseline=peer_ndmi_baseline,
        spatial_metrics=spatial_skew,
    )
    sar_signal = analyze_sar_same_orbit(
        sar_observations,
        days_since_optical=phenology.days_since_optical,
        lookback_days=min(lookback_days, 90),
        reference_date=ref_date,
    )

    if insight is not None:
        coverage_stage = insight.coverage_stage
        coverage_stage_label = str(insight.get_coverage_stage_display())
    else:
        coverage_stage, coverage_stage_label = classify_coverage_stage(
            latest_reliable.ndvi_mean if latest_reliable else None
        )

    return PlotTemporalAnalysis(
        plot_id=plot.pk,
        coverage_stage=coverage_stage,
        coverage_stage_label=coverage_stage_label,
        latest_reliable_date=phenology.latest_reliable_date,
        latest_snapshot=_extract_optical_snapshot(latest_reliable),
        spatial_skew=spatial_skew,
        cross_signals=cross_signals,
        phenology=phenology,
        sar_signal=sar_signal,
        timeline_anchors=downsample_optical_timeline(reliable, max_anchors=max_anchors),
    )


# ---------------------------------------------------------------------------
# 6. Multi-season comparison & day-of-season benchmark (DB cache only)
# ---------------------------------------------------------------------------


def _peak_and_date(
    observations: Sequence[PlotOpticalObservation],
    index_name: str,
) -> tuple[Decimal | None, date | None]:
    candidates = [
        obs for obs in observations if _obs_index_value(obs, index_name, "mean") is not None
    ]
    if not candidates:
        return None, None
    best = max(
        candidates,
        key=lambda obs: _obs_index_value(obs, index_name, "mean") or Decimal("-1"),
    )
    return _obs_index_value(best, index_name, "mean"), best.observed_at


def _mean_index(
    observations: Sequence[PlotOpticalObservation],
    index_name: str,
) -> Decimal | None:
    vals = [
        val
        for obs in observations
        if (val := _obs_index_value(obs, index_name, "mean")) is not None
    ]
    if not vals:
        return None
    return _q4(sum(vals, start=Decimal("0")) / Decimal(len(vals)))


def summarize_season_curve(
    curve: SeasonCurve,
    *,
    min_valid_pixel_pct: Decimal = MIN_RELIABLE_VALID_PIXEL_PCT,
) -> SeasonIndexSummary:
    """Summarize all persisted indices, AUC, SOS/EOS, and cycle days for one season."""

    reliable = filter_reliable_optical(
        curve.observations, min_valid_pixel_pct=min_valid_pixel_pct
    )
    peak_ndvi, peak_ndvi_date = _peak_and_date(reliable, "ndvi")
    peak_evi, peak_evi_date = _peak_and_date(reliable, "evi")
    peak_ndre, peak_ndre_date = _peak_and_date(reliable, "ndre")
    sos_date, _, _, eos_date = _find_cycle_milestones(reliable)

    ndvi_auc = compute_trapezoidal_auc(
        [(obs.observed_at, obs.ndvi_mean) for obs in reliable if obs.ndvi_mean is not None]
    )
    evi_auc = compute_trapezoidal_auc(
        [(obs.observed_at, obs.evi_mean) for obs in reliable if obs.evi_mean is not None]
    )

    active_cycle_days: int | None = None
    if sos_date is not None:
        end_ref = eos_date or (reliable[-1].observed_at if reliable else None)
        if end_ref is not None and end_ref >= sos_date:
            active_cycle_days = (end_ref - sos_date).days

    return SeasonIndexSummary(
        season_label=curve.season.label,
        start_date=curve.season.start_date,
        end_date=curve.season.end_date,
        total_observations=len(curve.observations),
        usable_observations=len(reliable),
        peak_ndvi=peak_ndvi,
        peak_ndvi_date=peak_ndvi_date,
        peak_evi=peak_evi,
        peak_evi_date=peak_evi_date,
        peak_ndre=peak_ndre,
        peak_ndre_date=peak_ndre_date,
        mean_ndvi=_mean_index(reliable, "ndvi"),
        mean_ndre=_mean_index(reliable, "ndre"),
        mean_ndmi=_mean_index(reliable, "ndmi"),
        ndvi_auc=ndvi_auc,
        evi_auc=evi_auc,
        sos_date=sos_date,
        eos_date=eos_date,
        active_cycle_days=active_cycle_days,
    )


def compute_day_of_season_benchmark(
    season_curves: Sequence[SeasonCurve],
    *,
    min_valid_pixel_pct: Decimal = MIN_RELIABLE_VALID_PIXEL_PCT,
    tolerance_days: int = 7,
) -> DayOfSeasonBenchmark:
    """Compare the latest season's active observation against historical seasons at matching DOS."""

    empty = DayOfSeasonBenchmark(
        current_season_label=None,
        current_date=None,
        day_of_season=None,
        window_tolerance_days=tolerance_days,
        matched_historical_seasons=0,
        ndvi_current=None,
        ndvi_hist_median=None,
        ndvi_delta=None,
        evi_current=None,
        evi_hist_median=None,
        evi_delta=None,
        ndre_current=None,
        ndre_hist_median=None,
        ndre_delta=None,
        ndmi_current=None,
        ndmi_hist_median=None,
        ndmi_delta=None,
        bsi_current=None,
        bsi_hist_median=None,
        bsi_delta=None,
        auc_ndvi_current=None,
        auc_ndvi_hist_median=None,
        auc_ndvi_delta=None,
        status_label="insufficient_history",
    )
    if not season_curves:
        return empty

    ordered_curves = sorted(season_curves, key=lambda item: item.season.start_date)
    current_curve = ordered_curves[-1]
    current_reliable = filter_reliable_optical(
        current_curve.observations, min_valid_pixel_pct=min_valid_pixel_pct
    )
    if not current_reliable:
        return empty

    latest_current = current_reliable[-1]
    day_of_season = (latest_current.observed_at - current_curve.season.start_date).days
    current_auc = compute_trapezoidal_auc(
        [
            (obs.observed_at, obs.ndvi_mean)
            for obs in current_reliable
            if obs.ndvi_mean is not None
        ]
    )

    matched_obs: list[PlotOpticalObservation] = []
    hist_aucs: list[Decimal] = []
    for hist_curve in ordered_curves[:-1]:
        hist_reliable = filter_reliable_optical(
            hist_curve.observations, min_valid_pixel_pct=min_valid_pixel_pct
        )
        if not hist_reliable:
            continue
        target_date = hist_curve.season.start_date + timedelta(days=day_of_season)
        closest = min(hist_reliable, key=lambda obs: abs((obs.observed_at - target_date).days))
        if abs((closest.observed_at - target_date).days) > tolerance_days:
            continue
        matched_obs.append(closest)
        auc_to_dos = compute_trapezoidal_auc(
            [
                (obs.observed_at, obs.ndvi_mean)
                for obs in hist_reliable
                if obs.ndvi_mean is not None and obs.observed_at <= target_date + timedelta(days=tolerance_days)
            ]
        )
        if auc_to_dos is not None:
            hist_aucs.append(auc_to_dos)

    def _compare(index_name: str) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
        curr_val = _obs_index_value(latest_current, index_name, "mean")
        hist_vals = [
            val
            for obs in matched_obs
            if (val := _obs_index_value(obs, index_name, "mean")) is not None
        ]
        if curr_val is None or not hist_vals:
            return curr_val, None, None
        med = _decimal_median(hist_vals)
        return curr_val, med, _q4(curr_val - med)

    ndvi_c, ndvi_m, ndvi_d = _compare("ndvi")
    evi_c, evi_m, evi_d = _compare("evi")
    ndre_c, ndre_m, ndre_d = _compare("ndre")
    ndmi_c, ndmi_m, ndmi_d = _compare("ndmi")
    bsi_c, bsi_m, bsi_d = _compare("bsi")

    auc_med = _decimal_median(hist_aucs) if hist_aucs else None
    auc_delta = (
        _q4(current_auc - auc_med)
        if current_auc is not None and auc_med is not None
        else None
    )

    if not matched_obs or ndvi_d is None:
        status_label = "insufficient_history"
    elif ndvi_d >= Decimal("0.08") or (
        ndvi_d >= Decimal("0.05") and (auc_delta is None or auc_delta >= Decimal("0"))
    ):
        status_label = "ahead"
    elif ndvi_d <= Decimal("-0.05"):
        status_label = "delayed"
    else:
        status_label = "on_track"

    return DayOfSeasonBenchmark(
        current_season_label=current_curve.season.label,
        current_date=latest_current.observed_at,
        day_of_season=day_of_season,
        window_tolerance_days=tolerance_days,
        matched_historical_seasons=len(matched_obs),
        ndvi_current=ndvi_c,
        ndvi_hist_median=ndvi_m,
        ndvi_delta=ndvi_d,
        evi_current=evi_c,
        evi_hist_median=evi_m,
        evi_delta=evi_d,
        ndre_current=ndre_c,
        ndre_hist_median=ndre_m,
        ndre_delta=ndre_d,
        ndmi_current=ndmi_c,
        ndmi_hist_median=ndmi_m,
        ndmi_delta=ndmi_d,
        bsi_current=bsi_c,
        bsi_hist_median=bsi_m,
        bsi_delta=bsi_d,
        auc_ndvi_current=current_auc,
        auc_ndvi_hist_median=auc_med,
        auc_ndvi_delta=auc_delta,
        status_label=status_label,
    )


def get_plot_season_analytics(
    plot: FieldPlot,
    *,
    seasons_back: int = 5,
    window: SeasonWindowConfig | None = None,
    reference_date: date | None = None,
    min_valid_pixel_pct: Decimal = MIN_RELIABLE_VALID_PIXEL_PCT,
) -> PlotSeasonAnalytics:
    """Read cached ``season_history`` rows from Postgres and build multi-season analytics."""

    comparison = get_cached_season_comparison(
        plot,
        seasons_back=seasons_back,
        window=window,
        reference_date=reference_date,
        min_valid_pixel_pct=min_valid_pixel_pct,
    )
    summaries = tuple(
        summarize_season_curve(curve, min_valid_pixel_pct=min_valid_pixel_pct)
        for curve in comparison.seasons
    )
    dos_benchmark = compute_day_of_season_benchmark(
        comparison.seasons, min_valid_pixel_pct=min_valid_pixel_pct
    )
    return PlotSeasonAnalytics(
        plot_id=plot.pk,
        season_summaries=summaries,
        day_of_season_benchmark=dos_benchmark,
    )


# ---------------------------------------------------------------------------
# 7. MapBiomas trajectory & socio-environmental compliance dossier
# ---------------------------------------------------------------------------


def classify_land_use_trajectory(
    histories: Sequence[PlotLandUseHistory],
) -> LandUseTrajectory:
    """Classify multi-year MapBiomas transitions using existing insight breakdowns."""

    ordered = sorted(histories, key=lambda item: item.year)
    if not ordered:
        return LandUseTrajectory(
            trajectory_code="mixed_or_unknown",
            conversion_year=None,
            native_veg_pct_2020=None,
            post_2020_native_veg_loss_pct=None,
            eudr_conversion_alert=False,
            latest_year=None,
            years=(),
        )

    year_points: list[LandUseYearPoint] = []
    for row in ordered:
        breakdown = extract_land_use_breakdown(
            LandUseSummaryInput(
                year=row.year,
                native_veg_pct=row.native_veg_pct,
                agriculture_pct=row.agriculture_pct,
                pasture_pct=row.pasture_pct,
                other_pct=row.other_pct,
                class_breakdown_json=row.class_breakdown_json or {},
                post_2020_native_veg_loss_pct=row.post_2020_native_veg_loss_pct,
                eudr_conversion_alert=row.eudr_conversion_alert,
            )
        )
        year_points.append(
            LandUseYearPoint(
                year=row.year,
                soy_pct=breakdown.soy_pct or Decimal("0.00"),
                other_crops_pct=breakdown.other_crops_pct or Decimal("0.00"),
                pasture_pct=breakdown.pasture_pct or row.pasture_pct,
                native_veg_pct=breakdown.native_veg_pct or row.native_veg_pct,
                other_pct=breakdown.other_pct or row.other_pct,
                eudr_conversion_alert=bool(row.eudr_conversion_alert),
            )
        )

    latest_row = ordered[-1]
    eudr_alert = any(row.eudr_conversion_alert for row in ordered)
    baseline_2020 = next(
        (row.native_veg_pct_2020 for row in reversed(ordered) if row.native_veg_pct_2020 is not None),
        next((row.native_veg_pct for row in ordered if row.year == 2020), None),
    )
    loss_post_2020 = next(
        (
            row.post_2020_native_veg_loss_pct
            for row in reversed(ordered)
            if row.post_2020_native_veg_loss_pct is not None
        ),
        None,
    )

    conversion_year: int | None = None
    saw_pasture_phase = False
    for pt in year_points:
        crop_total = pt.soy_pct + pt.other_crops_pct
        if pt.pasture_pct >= Decimal("50.00") and crop_total < Decimal("30.00"):
            saw_pasture_phase = True
        elif saw_pasture_phase and crop_total >= Decimal("50.00") and conversion_year is None:
            conversion_year = pt.year

    latest_pt = year_points[-1]
    latest_crops = latest_pt.soy_pct + latest_pt.other_crops_pct
    if eudr_alert:
        trajectory_code = "native_veg_loss_post_2020"
    elif conversion_year is not None:
        trajectory_code = "pasture_to_crop_conversion"
    elif sum(1 for pt in year_points if (pt.soy_pct + pt.other_crops_pct) >= Decimal("60.00")) >= min(
        3, len(year_points)
    ) and latest_crops >= Decimal("50.00"):
        trajectory_code = "consolidated_agriculture"
    elif latest_pt.pasture_pct >= Decimal("50.00"):
        trajectory_code = "predominantly_pasture"
    elif latest_pt.native_veg_pct >= Decimal("50.00"):
        trajectory_code = "predominantly_native"
    else:
        trajectory_code = "mixed_or_unknown"

    return LandUseTrajectory(
        trajectory_code=trajectory_code,
        conversion_year=conversion_year,
        native_veg_pct_2020=baseline_2020,
        post_2020_native_veg_loss_pct=loss_post_2020,
        eudr_conversion_alert=eudr_alert,
        latest_year=latest_row.year,
        years=tuple(year_points),
    )


def build_plot_compliance_dossier(
    plot: FieldPlot,
    checks: Sequence[ComplianceCheck],
    land_use_histories: Sequence[PlotLandUseHistory],
    *,
    max_hits: int = 10,
    max_transitions: int = 8,
) -> PlotComplianceDossier:
    """Summarize latest PostGIS overlaps (% & ha), status history, and EUDR/MapBiomas."""

    ordered_desc = sorted(checks, key=lambda item: item.created_at, reverse=True)
    latest = ordered_desc[0] if ordered_desc else None
    trajectory = classify_land_use_trajectory(land_use_histories)

    overlaps_ha: dict[str, Decimal] = {}
    overlaps_pct: dict[str, Decimal] = {}
    reasons: tuple[str, ...] = ()
    hits: tuple[ComplianceHitSummary, ...] = ()
    hits_total_count = 0

    if latest is not None:
        denom = latest.checked_area_ha or plot.area_ha or Decimal("0")
        layer_fields = (
            ("ibama", latest.ibama_overlap_ha),
            ("prodes", latest.prodes_overlap_ha),
            ("indigenous", latest.indigenous_overlap_ha),
            ("conservation", latest.conservation_overlap_ha),
            ("car", latest.car_overlap_ha),
        )
        for key, ha_val in layer_fields:
            clean_ha = _q4(ha_val or Decimal("0"))
            overlaps_ha[key] = clean_ha
            overlaps_pct[key] = (
                _q2(min(Decimal("100"), (clean_ha / denom) * Decimal("100")))
                if denom > Decimal("0")
                else Decimal("0.00")
            )

        details = latest.details_json if isinstance(latest.details_json, dict) else {}
        raw_reasons = details.get("reasons") or ()
        reasons = tuple(str(item) for item in raw_reasons[:max_hits])

        raw_hits = details.get("hits") or ()
        hits_total_count = len(raw_hits)
        parsed_hits = []
        for raw_hit in raw_hits[:max_hits]:
            try:
                overlap_dec = Decimal(str(raw_hit.get("overlap_ha", "0")))
            except Exception:
                overlap_dec = Decimal("0")
            parsed_hits.append(
                ComplianceHitSummary(
                    layer=str(raw_hit.get("layer") or ""),
                    external_id=str(raw_hit.get("external_id") or ""),
                    name=str(raw_hit.get("name") or ""),
                    state_uf=str(raw_hit.get("state_uf") or ""),
                    reference_date=(
                        str(raw_hit["reference_date"])
                        if raw_hit.get("reference_date")
                        else None
                    ),
                    overlap_ha=_q4(overlap_dec),
                )
            )
        hits = tuple(parsed_hits)

    # Collapse consecutive identical statuses chronologically.
    transitions: list[ComplianceStatusTransition] = []
    for chk in reversed(ordered_desc):
        if transitions and transitions[-1].status == chk.status:
            continue
        transitions.append(
            ComplianceStatusTransition(
                checked_at=chk.created_at.date(),
                status=chk.status,
                status_label=str(chk.get_status_display()),
                origin=chk.origin,
            )
        )
    if len(transitions) > max_transitions:
        transitions = transitions[-max_transitions:]

    return PlotComplianceDossier(
        plot_id=plot.pk,
        plot_area_ha=plot.area_ha,
        latest_status=latest.status if latest is not None else None,
        latest_status_label=str(latest.get_status_display()) if latest is not None else None,
        latest_checked_at=latest.created_at.date() if latest is not None else None,
        latest_origin=latest.origin if latest is not None else None,
        checked_area_ha=latest.checked_area_ha if latest is not None else None,
        overlaps_ha=overlaps_ha,
        overlaps_pct=overlaps_pct,
        reasons=reasons,
        hits=hits,
        hits_total_count=hits_total_count,
        status_history=tuple(transitions),
        land_use_trajectory=trajectory,
    )


# ---------------------------------------------------------------------------
# 8. Area-weighted multi-plot farm intelligence & peer benchmarking
# ---------------------------------------------------------------------------


def compute_farm_peer_benchmarks(
    plots: Sequence[FieldPlot],
    observations_by_plot: dict[int, PlotOpticalObservation | None],
    insights_by_plot: dict[int, PlotInsight],
    *,
    indices: Sequence[str] = FARM_BENCHMARK_INDICES,
) -> tuple[FarmIndexPeerBenchmark, ...]:
    """Compute intra-farm median/MAD across same-stage peers and flag outliers."""

    plots_with_obs = [
        (plot, observations_by_plot.get(plot.pk))
        for plot in plots
        if observations_by_plot.get(plot.pk) is not None
    ]
    if len(plots_with_obs) < 3:
        return ()

    # Prefer largest cohort of same-stage peers (>= 3); otherwise benchmark all monitored plots.
    stage_groups: dict[str, list[tuple[FieldPlot, PlotOpticalObservation]]] = defaultdict(list)
    for plot, obs in plots_with_obs:
        assert obs is not None
        insight = insights_by_plot.get(plot.pk)
        stage = insight.coverage_stage if insight else classify_coverage_stage(obs.ndvi_mean)[0]
        stage_groups[stage].append((plot, obs))

    dominant_stage, peer_rows = max(
        stage_groups.items(), key=lambda entry: len(entry[1])
    )
    if len(peer_rows) < 3:
        dominant_stage = "all_active"
        peer_rows = [(plot, obs) for plot, obs in plots_with_obs if obs is not None]

    benchmarks: list[FarmIndexPeerBenchmark] = []
    for idx_name in indices:
        samples: list[tuple[FieldPlot, Decimal]] = []
        for plot, obs in peer_rows:
            val = _obs_index_value(obs, idx_name, "mean")
            if val is not None:
                samples.append((plot, val))
        if len(samples) < 3:
            continue

        values = [val for _, val in samples]
        med = _decimal_median(values)
        mad = _decimal_median([abs(val - med) for val in values])
        threshold = max(Decimal("0.08"), Decimal("2.0") * mad)

        low_outliers: list[FarmPeerOutlier] = []
        high_outliers: list[FarmPeerOutlier] = []
        for plot, val in samples:
            diff = _q4(val - med)
            if diff <= -threshold:
                low_outliers.append(
                    FarmPeerOutlier(
                        plot_id=plot.pk,
                        plot_name=plot.name,
                        area_ha=plot.area_ha,
                        value=val,
                        delta_from_median=diff,
                        direction="low",
                    )
                )
            elif diff >= threshold:
                high_outliers.append(
                    FarmPeerOutlier(
                        plot_id=plot.pk,
                        plot_name=plot.name,
                        area_ha=plot.area_ha,
                        value=val,
                        delta_from_median=diff,
                        direction="high",
                    )
                )

        low_outliers.sort(key=lambda item: item.delta_from_median)
        high_outliers.sort(key=lambda item: item.delta_from_median, reverse=True)

        benchmarks.append(
            FarmIndexPeerBenchmark(
                index=idx_name,
                peer_group_stage=dominant_stage,
                peer_count=len(samples),
                median=med,
                mad=mad,
                low_outliers=tuple(low_outliers[:5]),
                high_outliers=tuple(high_outliers[:5]),
            )
        )

    return tuple(benchmarks)


def build_farm_analytics(
    plots: Sequence[FieldPlot],
    *,
    insights_by_plot: dict[int, PlotInsight] | None = None,
    recent_optical_by_plot: dict[int, list[PlotOpticalObservation]] | None = None,
    lookback_days: int = 60,
    reference_date: date | None = None,
    max_trend_points: int = 8,
) -> FarmAnalyticsSummary:
    """Aggregate area-weighted farm insights, peer benchmarks, and weekly NDVI trend."""

    plot_list = list(plots)
    total_area_ha = sum((plot.area_ha for plot in plot_list), start=Decimal("0.00"))
    insight_map = insights_by_plot if insights_by_plot is not None else {}

    insight_summary = _build_farm_insight_summary(
        plot_list, insight_map, total_area_ha
    )

    ref_date = reference_date or timezone.localdate()
    cutoff = ref_date - timedelta(days=lookback_days)
    optical_map = recent_optical_by_plot if recent_optical_by_plot is not None else {}

    latest_by_plot: dict[int, PlotOpticalObservation | None] = {}
    date_buckets: dict[date, list[tuple[Decimal, Decimal]]] = defaultdict(list)

    for plot in plot_list:
        reliable = filter_reliable_optical(
            [obs for obs in optical_map.get(plot.pk, ()) if obs.observed_at >= cutoff]
        )
        latest_by_plot[plot.pk] = reliable[-1] if reliable else None
        for obs in reliable:
            if obs.ndvi_mean is not None and plot.area_ha > Decimal("0"):
                date_buckets[obs.observed_at].append((plot.area_ha, obs.ndvi_mean))

    # Also compute NDMI peer baseline via existing insights helper when farm has peers.
    _ = compute_ndmi_peer_baseline(
        [
            OpticalSummaryInput(
                observed_at=obs.observed_at,
                ndvi_mean=obs.ndvi_mean,
                ndre_mean=obs.ndre_mean,
                ndmi_mean=obs.ndmi_mean,
                bsi_mean=obs.bsi_mean,
                valid_pixel_pct=obs.valid_pixel_pct,
            )
            for obs in latest_by_plot.values()
            if obs is not None
        ]
    )

    peer_benchmarks = compute_farm_peer_benchmarks(
        plot_list, latest_by_plot, insight_map
    )

    ordered_dates = sorted(date_buckets.keys())
    selected_positions = _select_evenly_spaced_indices(
        len(ordered_dates), max_trend_points
    )
    trend_points: list[FarmNdviTrendPoint] = []
    for pos in selected_positions:
        obs_date = ordered_dates[pos]
        entries = date_buckets[obs_date]
        area_sum = sum((area for area, _ in entries), start=Decimal("0"))
        if area_sum <= Decimal("0"):
            continue
        weighted_sum = sum((area * val for area, val in entries), start=Decimal("0"))
        trend_points.append(
            FarmNdviTrendPoint(
                observed_at=obs_date,
                weighted_ndvi=_q4(weighted_sum / area_sum),
                plots_covered=len(entries),
                area_covered_ha=_q2(area_sum),
            )
        )

    return FarmAnalyticsSummary(
        insight_summary=insight_summary,
        total_area_ha=_q2(total_area_ha),
        peer_benchmarks=peer_benchmarks,
        ndvi_trend=tuple(trend_points),
    )
