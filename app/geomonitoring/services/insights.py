"""Pure agronomic, compliance, and MapBiomas insight calculations per FieldPlot.

All functions in this module are side-effect free (no ORM writes, no Celery, no
Earth Engine calls) so rules can be verified exhaustively against edge cases
and false-positive traps such as bare soil, cloud gaps, or tight peer variance.
"""

from collections import defaultdict
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from statistics import median

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from geomonitoring.models import (
    ComplianceCheck,
    FieldPlot,
    PlotInsight,
    PlotLandUseHistory,
    PlotOpticalObservation,
)
from geomonitoring.types import (
    InsightThresholds,
    LandUseBreakdown,
    LandUseSummaryInput,
    NdmiPeerBaseline,
    OpticalSummaryInput,
    PlotAlertReason,
    PlotInsightComputationInput,
    PlotInsightValues,
)
from integrations.satellite import MAPBIOMAS_AGRICULTURE_CODES

MAPBIOMAS_SOYBEAN_CODE = 39
MAPBIOMAS_OTHER_AGRI_CODES: frozenset[int] = MAPBIOMAS_AGRICULTURE_CODES - {MAPBIOMAS_SOYBEAN_CODE}

QUANT_2 = Decimal("0.01")
QUANT_4 = Decimal("0.0001")
MAD_CONSISTENCY_FACTOR = Decimal("1.4826")


_SEVERITY_RANK: dict[str, int] = {
    PlotInsight.AlertLevel.NONE: 0,
    PlotInsight.AlertLevel.INFO: 1,
    PlotInsight.AlertLevel.WARNING: 2,
    PlotInsight.AlertLevel.CRITICAL: 3,
}


def _clamp_pct(value: Decimal | float | int | None) -> Decimal | None:
    """Quantize a percentage into `[0.00, 100.00]`."""
    if value is None:
        return None
    dec = Decimal(str(value))
    clamped = max(Decimal("0.00"), min(Decimal("100.00"), dec))
    return clamped.quantize(QUANT_2, rounding=ROUND_HALF_UP)


def _format_pt_decimal(value: Decimal, places: int = 2) -> str:
    """Format a decimal using Portuguese comma separator for user-facing alerts."""
    q = Decimal(10) ** -places
    rounded = value.quantize(q, rounding=ROUND_HALF_UP)
    return f"{rounded:.{places}f}".replace(".", ",")


def classify_coverage_stage(
    ndvi_mean: Decimal | None,
    *,
    thresholds: InsightThresholds | None = None,
) -> tuple[str, str]:
    """Return `(CoverageStage choice, human label)` using the canonical NDVI thresholds."""
    cfg = thresholds or InsightThresholds()
    if ndvi_mean is None:
        return PlotInsight.CoverageStage.NO_READING, str(_("Sem leitura"))
    if ndvi_mean < cfg.bare_soil_max_ndvi:
        return PlotInsight.CoverageStage.BARE_SOIL, str(_("Solo exposto / Pré-plantio"))
    if ndvi_mean < cfg.emergence_max_ndvi:
        return PlotInsight.CoverageStage.EMERGENCE, str(_("Emergência / Desenvolvimento inicial"))
    if ndvi_mean < cfg.vegetative_max_ndvi:
        return PlotInsight.CoverageStage.VEGETATIVE, str(_("Crescimento vegetativo"))
    return PlotInsight.CoverageStage.DENSE_CANOPY, str(_("Dossel fechado / Pico vegetativo"))


def extract_land_use_breakdown(land_use: LandUseSummaryInput | None) -> LandUseBreakdown:
    """Split MapBiomas classes into Soy (code 39), other crops, pasture, native, and other."""
    if land_use is None:
        return LandUseBreakdown()

    raw_pct = (
        land_use.class_breakdown_json.get("pct")
        if isinstance(land_use.class_breakdown_json, dict)
        else None
    )
    pct_by_code: dict[int, Decimal] = {}
    if isinstance(raw_pct, dict):
        for raw_code, raw_val in raw_pct.items():
            try:
                code = int(float(raw_code))
                val = Decimal(str(raw_val))
            except (TypeError, ValueError, ArithmeticError):
                continue
            if val >= 0:
                pct_by_code[code] = pct_by_code.get(code, Decimal("0")) + val

    if pct_by_code:
        soy_pct = _clamp_pct(pct_by_code.get(MAPBIOMAS_SOYBEAN_CODE, Decimal("0")))
        other_crops_raw = sum(
            (val for code, val in pct_by_code.items() if code in MAPBIOMAS_OTHER_AGRI_CODES),
            start=Decimal("0"),
        )
        other_crops_pct = _clamp_pct(other_crops_raw)
    else:
        soy_pct = None
        other_crops_pct = _clamp_pct(land_use.agriculture_pct)

    return LandUseBreakdown(
        year=land_use.year,
        soy_pct=soy_pct,
        other_crops_pct=other_crops_pct,
        pasture_pct=_clamp_pct(land_use.pasture_pct),
        native_veg_pct=_clamp_pct(land_use.native_veg_pct),
        other_pct=_clamp_pct(land_use.other_pct),
        post_2020_loss_pct=_clamp_pct(land_use.post_2020_native_veg_loss_pct),
        eudr_alert=bool(land_use.eudr_conversion_alert),
    )


def compute_ndmi_peer_baseline(
    observations: Sequence[OpticalSummaryInput],
    *,
    thresholds: InsightThresholds | None = None,
) -> NdmiPeerBaseline | None:
    """Compute robust median/MAD NDMI baseline only across dense-canopy farm peers."""
    cfg = thresholds or InsightThresholds()
    eligible = [
        obs.ndmi_mean
        for obs in observations
        if obs.ndvi_mean is not None
        and obs.ndvi_mean >= cfg.canopy_min_ndvi_for_ndmi
        and obs.ndmi_mean is not None
    ]
    if len(eligible) < cfg.ndmi_min_peers:
        return None

    med_val = Decimal(str(median(eligible))).quantize(QUANT_4, rounding=ROUND_HALF_UP)
    deviations = [abs(val - med_val) for val in eligible]
    raw_mad = Decimal(str(median(deviations)))
    mad_sigma = (raw_mad * MAD_CONSISTENCY_FACTOR).quantize(QUANT_4, rounding=ROUND_HALF_UP)
    margin = max(cfg.ndmi_min_delta, cfg.ndmi_z_threshold * mad_sigma)
    threshold = (med_val - margin).quantize(QUANT_4, rounding=ROUND_HALF_UP)

    return NdmiPeerBaseline(
        peer_count=len(eligible),
        median_ndmi=med_val,
        mad_sigma=mad_sigma,
        threshold=threshold,
    )


def _compute_ndvi_spread(optical: OpticalSummaryInput | None) -> Decimal | None:
    """Compute `p90 - p10` spatial spread when both percentiles are present."""
    if optical is None or optical.ndvi_p90 is None or optical.ndvi_p10 is None:
        return None
    spread = optical.ndvi_p90 - optical.ndvi_p10
    return max(Decimal("0.0000"), spread).quantize(QUANT_4, rounding=ROUND_HALF_UP)


def evaluate_plot_alerts(
    plot_input: PlotInsightComputationInput,
    *,
    land_use: LandUseBreakdown,
    ndvi_spread: Decimal | None,
    ndmi_baseline: NdmiPeerBaseline | None,
    reference_date: date,
    thresholds: InsightThresholds,
) -> tuple[str, tuple[PlotAlertReason, ...]]:
    """Evaluate factual, low-false-positive alerts ordered from highest to lowest severity."""
    reasons: list[PlotAlertReason] = []
    optical = plot_input.optical

    if plot_input.compliance_status == ComplianceCheck.Status.BLOCKED:
        reasons.append(
            PlotAlertReason(
                code="compliance_blocked",
                level=PlotInsight.AlertLevel.CRITICAL,
                message=str(_("Compliance bloqueado (embargo ou sobreposição socioambiental)")),
            )
        )

    if land_use.eudr_alert:
        if land_use.post_2020_loss_pct is not None and land_use.post_2020_loss_pct > 0:
            msg = str(
                _("Alerta EUDR: redução de %(pct)s%% de vegetação nativa pós-2020")
                % {"pct": _format_pt_decimal(land_use.post_2020_loss_pct, 1)}
            )
        else:
            msg = str(_("Alerta EUDR: perda de vegetação nativa pós-2020 detectada"))
        reasons.append(
            PlotAlertReason(
                code="eudr_alert",
                level=PlotInsight.AlertLevel.CRITICAL,
                message=msg,
            )
        )

    if plot_input.compliance_status == ComplianceCheck.Status.WARNING:
        reasons.append(
            PlotAlertReason(
                code="compliance_warning",
                level=PlotInsight.AlertLevel.WARNING,
                message=str(_("Compliance em atenção (verificar sobreposição)")),
            )
        )

    if (
        optical is not None
        and optical.ndvi_mean is not None
        and optical.ndvi_mean >= thresholds.canopy_min_ndvi_for_ndmi
        and optical.ndmi_mean is not None
        and ndmi_baseline is not None
        and optical.ndmi_mean <= ndmi_baseline.threshold
    ):
        reasons.append(
            PlotAlertReason(
                code="low_ndmi_vs_peers",
                level=PlotInsight.AlertLevel.WARNING,
                message=str(
                    _("Água na folha abaixo dos demais talhões fechados (NDMI %(val)s vs. mediana %(med)s)")
                    % {
                        "val": _format_pt_decimal(optical.ndmi_mean),
                        "med": _format_pt_decimal(ndmi_baseline.median_ndmi),
                    }
                ),
            )
        )

    if (
        optical is not None
        and optical.ndvi_mean is not None
        and optical.ndvi_mean >= thresholds.active_min_ndvi_for_uniformity
        and (
            (optical.ndvi_std_dev is not None and optical.ndvi_std_dev >= thresholds.ndvi_std_dev_alert)
            or (ndvi_spread is not None and ndvi_spread >= thresholds.ndvi_spread_alert)
        )
    ):
        reasons.append(
            PlotAlertReason(
                code="patchy_canopy",
                level=PlotInsight.AlertLevel.WARNING,
                message=str(_("Lavoura manchada / desuniforme dentro do talhão")),
            )
        )

    if plot_input.is_monitoring_active:
        if optical is not None and optical.observed_at is not None:
            age_days = (reference_date - optical.observed_at).days
            if age_days > thresholds.stale_optical_days:
                reasons.append(
                    PlotAlertReason(
                        code="stale_optical",
                        level=PlotInsight.AlertLevel.INFO,
                        message=str(
                            _("Sem imagem óptica limpa há %(days)d dias (cobertura de nuvens)")
                            % {"days": age_days}
                        ),
                    )
                )
        elif (
            plot_input.created_date is not None
            and (reference_date - plot_input.created_date).days > thresholds.missing_optical_grace_days
        ):
            reasons.append(
                PlotAlertReason(
                    code="stale_optical",
                    level=PlotInsight.AlertLevel.INFO,
                    message=str(_("Sem imagem óptica limpa registrada ainda")),
                )
            )

    if not reasons:
        return PlotInsight.AlertLevel.NONE, ()

    reasons.sort(key=lambda item: -_SEVERITY_RANK[item.level])
    top_level = reasons[0].level
    return top_level, tuple(reasons)


def compute_plot_insight(
    plot_input: PlotInsightComputationInput,
    *,
    ndmi_baseline: NdmiPeerBaseline | None = None,
    reference_at: datetime | None = None,
    thresholds: InsightThresholds | None = None,
) -> PlotInsightValues:
    """Compute a complete `PlotInsightValues` snapshot for one `FieldPlot`."""
    cfg = thresholds or InsightThresholds.from_settings()
    now_dt = reference_at or timezone.now()
    ref_date = timezone.localdate(now_dt) if timezone.is_aware(now_dt) else now_dt.date()

    optical = plot_input.optical
    stage, _label = classify_coverage_stage(
        optical.ndvi_mean if optical is not None else None,
        thresholds=cfg,
    )
    ndvi_spread = _compute_ndvi_spread(optical)
    land_use = extract_land_use_breakdown(plot_input.land_use)

    days_since_optical: int | None = None
    if optical is not None and optical.observed_at is not None:
        days_since_optical = max(0, (ref_date - optical.observed_at).days)

    alert_level, alert_reasons = evaluate_plot_alerts(
        plot_input,
        land_use=land_use,
        ndvi_spread=ndvi_spread,
        ndmi_baseline=ndmi_baseline,
        reference_date=ref_date,
        thresholds=cfg,
    )

    return PlotInsightValues(
        plot_id=plot_input.plot_id,
        coverage_stage=stage,
        latest_observed_at=optical.observed_at if optical is not None else None,
        days_since_optical=days_since_optical,
        latest_ndvi=optical.ndvi_mean if optical is not None else None,
        latest_ndre=optical.ndre_mean if optical is not None else None,
        latest_ndmi=optical.ndmi_mean if optical is not None else None,
        latest_bsi=optical.bsi_mean if optical is not None else None,
        ndvi_std_dev=optical.ndvi_std_dev if optical is not None else None,
        ndvi_spread=ndvi_spread,
        compliance_status=plot_input.compliance_status,
        eudr_alert=land_use.eudr_alert,
        land_use_year=land_use.year,
        soy_pct=land_use.soy_pct,
        other_crops_pct=land_use.other_crops_pct,
        pasture_pct=land_use.pasture_pct,
        native_veg_pct=land_use.native_veg_pct,
        other_land_use_pct=land_use.other_pct,
        alert_level=alert_level,
        alert_codes=tuple(item.code for item in alert_reasons),
        alert_reasons=alert_reasons,
        computed_at=now_dt,
    )


def compute_farm_plot_insights(
    plot_inputs: Sequence[PlotInsightComputationInput],
    *,
    reference_at: datetime | None = None,
    thresholds: InsightThresholds | None = None,
) -> dict[int, PlotInsightValues]:
    """Compute insights for a farm's plots together so NDMI uses farm peer context."""
    cfg = thresholds or InsightThresholds.from_settings()
    now_dt = reference_at or timezone.now()
    peer_observations = [item.optical for item in plot_inputs if item.optical is not None]
    ndmi_baseline = compute_ndmi_peer_baseline(peer_observations, thresholds=cfg)

    return {
        item.plot_id: compute_plot_insight(
            item,
            ndmi_baseline=ndmi_baseline,
            reference_at=now_dt,
            thresholds=cfg,
        )
        for item in plot_inputs
    }


def _load_plot_computation_inputs(plots: Sequence[FieldPlot]) -> list[PlotInsightComputationInput]:
    """Load latest valid optical, compliance, and MapBiomas snapshots for `plots`."""
    plot_ids = [plot.pk for plot in plots if plot.pk is not None]
    if not plot_ids:
        return []

    latest_optical_by_plot: dict[int, OpticalSummaryInput] = {}
    optical_qs = (
        PlotOpticalObservation.objects.filter(
            field_plot_id__in=plot_ids,
            series_kind=PlotOpticalObservation.SeriesKind.MONITORING,
            ndvi_mean__isnull=False,
        )
        .order_by("field_plot_id", "-observed_at", "-created_at")
        .distinct("field_plot_id")
    )
    for obs in optical_qs:
        latest_optical_by_plot[obs.field_plot_id] = OpticalSummaryInput(
            observed_at=obs.observed_at,
            ndvi_mean=obs.ndvi_mean,
            ndre_mean=obs.ndre_mean,
            ndmi_mean=obs.ndmi_mean,
            bsi_mean=obs.bsi_mean,
            ndvi_std_dev=obs.ndvi_std_dev,
            ndvi_p10=obs.ndvi_p10,
            ndvi_p90=obs.ndvi_p90,
            valid_pixel_pct=obs.valid_pixel_pct,
        )

    latest_compliance_by_plot: dict[int, str] = {
        chk.field_plot_id: chk.status
        for chk in ComplianceCheck.objects.filter(field_plot_id__in=plot_ids)
        .order_by("field_plot_id", "-created_at")
        .distinct("field_plot_id")
        if chk.field_plot_id is not None
    }

    latest_land_use_by_plot: dict[int, LandUseSummaryInput] = {}
    for lu in (
        PlotLandUseHistory.objects.filter(field_plot_id__in=plot_ids)
        .order_by("field_plot_id", "-year", "-created_at")
        .distinct("field_plot_id")
    ):
        latest_land_use_by_plot[lu.field_plot_id] = LandUseSummaryInput(
            year=lu.year,
            native_veg_pct=lu.native_veg_pct,
            agriculture_pct=lu.agriculture_pct,
            pasture_pct=lu.pasture_pct,
            other_pct=lu.other_pct,
            class_breakdown_json=lu.class_breakdown_json or {},
            post_2020_native_veg_loss_pct=lu.post_2020_native_veg_loss_pct,
            eudr_conversion_alert=lu.eudr_conversion_alert,
        )

    inputs: list[PlotInsightComputationInput] = []
    for plot in plots:
        if plot.pk is None:
            continue
        created_date = (
            timezone.localdate(plot.created_at)
            if timezone.is_aware(plot.created_at)
            else plot.created_at.date()
        )
        inputs.append(
            PlotInsightComputationInput(
                plot_id=plot.pk,
                is_monitoring_active=plot.is_monitoring_active,
                created_date=created_date,
                optical=latest_optical_by_plot.get(plot.pk),
                compliance_status=latest_compliance_by_plot.get(plot.pk, ""),
                land_use=latest_land_use_by_plot.get(plot.pk),
            )
        )
    return inputs


def recompute_plot_insights(
    plots: Sequence[FieldPlot],
    *,
    reference_at: datetime | None = None,
) -> int:
    """Recompute and upsert `PlotInsight` rows for `plots` (including farm peer context)."""
    saved_plots = [plot for plot in plots if plot.pk is not None]
    if not saved_plots:
        return 0

    farm_ids = {plot.farm_property_id for plot in saved_plots if plot.farm_property_id is not None}
    standalone_ids = {plot.pk for plot in saved_plots if plot.farm_property_id is None}

    farm_plots_by_farm: dict[int, list[FieldPlot]] = defaultdict(list)
    if farm_ids:
        for plot in FieldPlot.objects.filter(farm_property_id__in=farm_ids).order_by("pk"):
            if plot.farm_property_id is not None:
                farm_plots_by_farm[plot.farm_property_id].append(plot)

    standalone_plots = (
        list(FieldPlot.objects.filter(pk__in=standalone_ids).order_by("pk"))
        if standalone_ids
        else []
    )

    now_dt = reference_at or timezone.now()
    cfg = InsightThresholds.from_settings()
    computed: dict[int, PlotInsightValues] = {}

    for farm_plot_list in farm_plots_by_farm.values():
        inputs = _load_plot_computation_inputs(farm_plot_list)
        computed.update(
            compute_farm_plot_insights(inputs, reference_at=now_dt, thresholds=cfg)
        )

    for item in _load_plot_computation_inputs(standalone_plots):
        computed[item.plot_id] = compute_plot_insight(
            item,
            ndmi_baseline=None,
            reference_at=now_dt,
            thresholds=cfg,
        )

    with transaction.atomic():
        for plot_id, values in computed.items():
            PlotInsight.objects.update_or_create(
                field_plot_id=plot_id,
                defaults={
                    "coverage_stage": values.coverage_stage,
                    "latest_observed_at": values.latest_observed_at,
                    "days_since_optical": values.days_since_optical,
                    "latest_ndvi": values.latest_ndvi,
                    "latest_ndre": values.latest_ndre,
                    "latest_ndmi": values.latest_ndmi,
                    "latest_bsi": values.latest_bsi,
                    "ndvi_std_dev": values.ndvi_std_dev,
                    "ndvi_spread": values.ndvi_spread,
                    "compliance_status": values.compliance_status,
                    "eudr_alert": values.eudr_alert,
                    "land_use_year": values.land_use_year,
                    "soy_pct": values.soy_pct,
                    "other_crops_pct": values.other_crops_pct,
                    "pasture_pct": values.pasture_pct,
                    "native_veg_pct": values.native_veg_pct,
                    "other_land_use_pct": values.other_land_use_pct,
                    "alert_level": values.alert_level,
                    "alert_codes": list(values.alert_codes),
                    "alert_reasons": [reason.to_dict() for reason in values.alert_reasons],
                    "computed_at": values.computed_at,
                },
            )
    return len(computed)
