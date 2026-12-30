"""Read-only agronomic and socio-environmental geomonitoring toolkit for AI agents."""

from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, Exists, OuterRef, Prefetch, Q, QuerySet, Subquery, Sum
from django.utils import timezone

from agents.exceptions import AgentPermissionError, AgentValidationError
from agents.toolkits.base import BaseDomainToolkit
from companies.models import Unit
from companies.rules.permissions import get_accessible_units
from geomonitoring.exceptions import FarmPropertyError
from geomonitoring.models import (
    ComplianceCheck,
    FarmProperty,
    FieldPlot,
    PlotInsight,
    PlotLandUseHistory,
    PlotOpticalObservation,
    PlotSarObservation,
)
from geomonitoring.rules.access import visible_farms_for_user, visible_plots_for_user
from geomonitoring.services.analytics import (
    build_farm_analytics,
    build_plot_compliance_dossier,
    build_plot_temporal_analysis,
    get_plot_season_analytics,
)
from geomonitoring.services.farms import (
    _UNSET as _FARM_UNSET,
    create_farm_property,
    update_farm_property,
)
from geomonitoring.services.insights import compute_ndmi_peer_baseline
from geomonitoring.services.presentation import _build_farm_insight_summary
from geomonitoring.services.season_history import MAX_SEASONS_BACK
from geomonitoring.types import FarmPropertyInput, OpticalSummaryInput
from participants.models import Participant

_VALID_COMPLIANCE_STATUSES = frozenset(
    (*ComplianceCheck.Status.values, "unchecked")
)
_VALID_ALERT_LEVELS = frozenset(PlotInsight.AlertLevel.values)
_VALID_COVERAGE_STAGES = frozenset(PlotInsight.CoverageStage.values)
_VALID_CAR_STATUSES = frozenset(FarmProperty.CarStatus.values)

_MAX_TOP_ATTENTION = 8
_MAX_FARM_ATTENTION = 10
_MAX_LOOKBACK_DAYS = 730


def _validate_positive_int(value: Any, error_message: str) -> int:
    """Validate strictly positive integer identifiers/bounds."""

    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise AgentValidationError(error_message)
    return value


def _r2(value: Decimal | None) -> float | None:
    """Round Decimal percentage or area cleanly to 2 decimals."""

    if value is None:
        return None
    return round(float(value), 2)


def _r3(value: Decimal | None) -> float | None:
    """Round Decimal spectral/SAR metric cleanly to 3 decimals."""

    if value is None:
        return None
    return round(float(value), 3)


def _serialize_farm_corp_fields(
    farm: FarmProperty,
    *,
    is_business: bool,
) -> dict[str, Any]:
    """Include corporate-only unit/owner/participant metadata only in ERP mode."""

    if not is_business:
        return {}
    return {
        "unit_name": farm.unit.name if farm.unit_id else "",
        "responsible_name": BaseDomainToolkit.user_display_name(farm.responsible_user),
        "participant_id": farm.participant_id,
        "participant_name": farm.participant.name if farm.participant_id else "",
    }


def _empty_list_response() -> dict[str, Any]:
    return {
        "total_matching": 0,
        "returned": 0,
        "truncated": False,
        "items": [],
    }


def _safe_insight(plot: FieldPlot) -> PlotInsight | None:
    try:
        return plot.insight
    except PlotInsight.DoesNotExist:
        return None


def _plot_compliance_status(plot: FieldPlot, insight: PlotInsight | None) -> str:
    annotated = getattr(plot, "latest_compliance_status", None)
    if annotated:
        return str(annotated)
    if insight is not None and insight.compliance_status:
        return str(insight.compliance_status)
    return "unchecked"


class GeomonitoringToolkit(BaseDomainToolkit):
    """Progressive-disclosure geomonitoring toolkit with gated farm create/update."""

    def _farms_queryset(self) -> QuerySet[FarmProperty]:
        """Return active workspace farms scoped strictly via geomonitoring access rules."""

        self.ctx.validate_active()
        return visible_farms_for_user(self.ctx.user, company=self.ctx.company).select_related(
            "unit",
            "responsible_user",
            "responsible_user__profile",
            "participant",
        )

    def _plots_queryset(self) -> QuerySet[FieldPlot]:
        """Return active workspace plots scoped strictly via geomonitoring access rules."""

        self.ctx.validate_active()
        latest_compliance_subq = (
            ComplianceCheck.objects.filter(field_plot=OuterRef("pk"))
            .order_by("-created_at", "-id")
            .values("status")[:1]
        )
        eudr_exists_subq = PlotLandUseHistory.objects.filter(
            field_plot=OuterRef("pk"),
            eudr_conversion_alert=True,
        )
        return (
            visible_plots_for_user(self.ctx.user, company=self.ctx.company)
            .select_related(
                "farm_property",
                "farm_property__unit",
                "farm_property__responsible_user",
                "farm_property__responsible_user__profile",
                "farm_property__participant",
                "insight",
            )
            .annotate(
                latest_compliance_status=Subquery(latest_compliance_subq),
                has_eudr_history=Exists(eudr_exists_subq),
            )
        )

    def _get_visible_farm(self, farm_id: int) -> FarmProperty:
        clean_id = _validate_positive_int(
            farm_id, "O identificador da fazenda deve ser um inteiro positivo."
        )
        return self.get_object_or_not_found(self._farms_queryset(), pk=clean_id)

    def _get_visible_plot(self, plot_id: int) -> FieldPlot:
        clean_id = _validate_positive_int(
            plot_id, "O identificador do talhão deve ser um inteiro positivo."
        )
        return self.get_object_or_not_found(self._plots_queryset(), pk=clean_id)

    def _peer_ndmi_baseline_for_plot(
        self,
        plot: FieldPlot,
        *,
        lookback_days: int,
    ):
        """Compute intra-farm NDMI peer baseline from visible sibling plots."""

        if not plot.farm_property_id:
            return None
        sibling_plots = list(
            self._plots_queryset().filter(farm_property_id=plot.farm_property_id)
        )
        if len(sibling_plots) < 3:
            return None

        cutoff = timezone.localdate() - timedelta(days=min(lookback_days, 90))
        latest_per_plot: dict[int, PlotOpticalObservation] = {}
        obs_qs = PlotOpticalObservation.objects.filter(
            field_plot_id__in=[item.pk for item in sibling_plots],
            series_kind=PlotOpticalObservation.SeriesKind.MONITORING,
            observed_at__gte=cutoff,
            valid_pixel_pct__gte=Decimal("50.00"),
            ndmi_mean__isnull=False,
        ).order_by("field_plot_id", "-observed_at")
        for obs in obs_qs:
            latest_per_plot.setdefault(obs.field_plot_id, obs)

        return compute_ndmi_peer_baseline(
            [
                OpticalSummaryInput(
                    observed_at=obs.observed_at,
                    ndvi_mean=obs.ndvi_mean,
                    ndre_mean=obs.ndre_mean,
                    ndmi_mean=obs.ndmi_mean,
                    bsi_mean=obs.bsi_mean,
                    valid_pixel_pct=obs.valid_pixel_pct,
                )
                for obs in latest_per_plot.values()
            ]
        )

    def summary(self) -> dict[str, Any]:
        """Return workspace-wide geomonitoring overview, compliance ha, stages, and alerts."""

        farms_count = self._farms_queryset().count()
        plots = list(self._plots_queryset().order_by("farm_property__name", "name"))

        total_area_ha = sum((plot.area_ha for plot in plots), start=Decimal("0.00"))
        active_monitoring = sum(1 for plot in plots if plot.is_monitoring_active)
        insights_by_plot = {
            plot.pk: insight
            for plot in plots
            if (insight := _safe_insight(plot)) is not None
        }
        farm_summary = _build_farm_insight_summary(
            plots, insights_by_plot, total_area_ha
        )

        # Compliance count + area across all visible plots (respecting real latest check).
        comp_counts: dict[str, int] = {
            "clean": 0,
            "warning": 0,
            "blocked": 0,
            "unchecked": 0,
        }
        comp_area: dict[str, Decimal] = {
            "clean": Decimal("0.00"),
            "warning": Decimal("0.00"),
            "blocked": Decimal("0.00"),
            "unchecked": Decimal("0.00"),
        }
        eudr_plots = 0
        farm_lookup: dict[int, FarmProperty] = {}
        for plot in plots:
            insight = insights_by_plot.get(plot.pk)
            status = _plot_compliance_status(plot, insight)
            if status not in comp_counts:
                status = "unchecked"
            comp_counts[status] += 1
            comp_area[status] += plot.area_ha
            if (insight and insight.eudr_alert) or getattr(plot, "has_eudr_history", False):
                eudr_plots += 1
            if plot.farm_property_id:
                farm_lookup[plot.pk] = plot.farm_property

        top_attention = []
        for row in farm_summary.attention_rows[:_MAX_TOP_ATTENTION]:
            farm_obj = farm_lookup.get(row.plot_id)
            top_attention.append(
                {
                    "plot_id": row.plot_id,
                    "plot_name": row.plot_name,
                    "farm_id": farm_obj.pk if farm_obj else None,
                    "farm_name": farm_obj.name if farm_obj else "",
                    "area_ha": _r2(row.area_ha),
                    "alert_level": row.alert_level,
                    "reasons": list(row.reasons[:3]),
                }
            )

        return {
            "counts": {
                "farms": farms_count,
                "plots": len(plots),
                "active_monitoring_plots": active_monitoring,
                "total_area_ha": _r2(total_area_ha),
                "eudr_alert_plots": eudr_plots,
                "insights_ready_plots": farm_summary.insights_ready_count,
            },
            "latest_optical_date": self.iso_date(farm_summary.latest_optical_date),
            "compliance_breakdown": {
                key: {
                    "plot_count": comp_counts[key],
                    "area_ha": _r2(comp_area[key]),
                }
                for key in ("clean", "warning", "blocked", "unchecked")
            },
            "coverage_stages": [
                {
                    "stage": bucket.stage,
                    "label": bucket.label,
                    "plot_count": bucket.plot_count,
                    "area_ha": _r2(bucket.area_ha),
                    "pct_of_total": _r2(bucket.pct_of_total),
                }
                for bucket in farm_summary.coverage_buckets
            ],
            "top_attention_items": top_attention,
        }

    def list_farms(
        self,
        *,
        participant_id: int | None = None,
        state_uf: str | None = None,
        search: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Search and paginate visible farms with rolled-up compliance and alerts."""

        if participant_id is not None:
            _validate_positive_int(
                participant_id,
                "O identificador do produtor deve ser um inteiro positivo.",
            )
        bounded_limit = self.clamp_limit(limit)
        is_business = not self.ctx.is_personal_workspace

        if participant_id is not None and not (
            self.scoped_participants().filter(pk=participant_id).exists()
        ):
            return _empty_list_response()

        qs = self._farms_queryset()
        if participant_id is not None:
            qs = qs.filter(participant_id=participant_id)

        clean_uf = (state_uf or "").strip().upper()
        if clean_uf:
            qs = qs.filter(state_uf__iexact=clean_uf)

        clean_search = (search or "").strip()
        if clean_search:
            search_q = (
                Q(name__icontains=clean_search)
                | Q(car_code__icontains=clean_search)
                | Q(municipality__icontains=clean_search)
                | Q(producer_name__icontains=clean_search)
            )
            if is_business:
                search_q |= Q(participant__name__icontains=clean_search)
            qs = qs.filter(search_q)

        qs = qs.annotate(
            plot_count=Count("field_plots", distinct=True),
            total_area_ha=Sum("field_plots__area_ha"),
            blocked_plots=Count(
                "field_plots",
                filter=Q(
                    field_plots__insight__compliance_status=ComplianceCheck.Status.BLOCKED
                ),
                distinct=True,
            ),
            warning_plots=Count(
                "field_plots",
                filter=Q(
                    field_plots__insight__compliance_status=ComplianceCheck.Status.WARNING
                ),
                distinct=True,
            ),
            critical_alerts=Count(
                "field_plots",
                filter=Q(field_plots__insight__alert_level=PlotInsight.AlertLevel.CRITICAL),
                distinct=True,
            ),
            warning_alerts=Count(
                "field_plots",
                filter=Q(field_plots__insight__alert_level=PlotInsight.AlertLevel.WARNING),
                distinct=True,
            ),
            eudr_alerts=Count(
                "field_plots",
                filter=Q(field_plots__insight__eudr_alert=True),
                distinct=True,
            ),
        ).order_by("name", "pk")

        total_matching = qs.count()
        rows = list(qs[:bounded_limit])

        items = []
        for farm in rows:
            entry: dict[str, Any] = {
                "id": farm.pk,
                "name": farm.name,
                "producer_name": farm.producer_name,
                "car_code": farm.car_code,
                "car_status": farm.car_status,
                "municipality": farm.municipality,
                "state_uf": farm.state_uf,
                "plot_count": int(farm.plot_count or 0),
                "total_area_ha": _r2(farm.total_area_ha or Decimal("0.00")),
                "compliance_alerts": {
                    "blocked_plots": int(farm.blocked_plots or 0),
                    "warning_plots": int(farm.warning_plots or 0),
                    "eudr_alerts": int(farm.eudr_alerts or 0),
                },
                "agronomic_alerts": {
                    "critical": int(farm.critical_alerts or 0),
                    "warning": int(farm.warning_alerts or 0),
                },
            }
            entry.update(_serialize_farm_corp_fields(farm, is_business=is_business))
            items.append(entry)

        return {
            "total_matching": total_matching,
            "returned": len(items),
            "truncated": total_matching > len(items),
            "items": items,
        }

    def list_plots(
        self,
        *,
        farm_id: int | None = None,
        participant_id: int | None = None,
        compliance_status: str | None = None,
        alert_level: str | None = None,
        coverage_stage: str | None = None,
        eudr_only: bool = False,
        search: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Search and paginate visible FieldPlots with compact insights and zero GeoJSON."""

        if farm_id is not None:
            _validate_positive_int(
                farm_id, "O identificador da fazenda deve ser um inteiro positivo."
            )
        if participant_id is not None:
            _validate_positive_int(
                participant_id,
                "O identificador do produtor deve ser um inteiro positivo.",
            )
        clean_comp = self.validate_choice(
            compliance_status,
            _VALID_COMPLIANCE_STATUSES,
            "Status de conformidade inválido.",
        )
        clean_alert = self.validate_choice(
            alert_level,
            _VALID_ALERT_LEVELS,
            "Nível de alerta agronômico inválido.",
        )
        clean_stage = self.validate_choice(
            coverage_stage,
            _VALID_COVERAGE_STAGES,
            "Estágio de cobertura inválido.",
        )
        if not isinstance(eudr_only, bool):
            raise AgentValidationError("O filtro 'eudr_only' deve ser booleano.")

        bounded_limit = self.clamp_limit(limit)
        is_business = not self.ctx.is_personal_workspace

        if farm_id is not None and not (
            self._farms_queryset().filter(pk=farm_id).exists()
        ):
            return _empty_list_response()
        if participant_id is not None and not (
            self.scoped_participants().filter(pk=participant_id).exists()
        ):
            return _empty_list_response()

        qs = self._plots_queryset()
        if farm_id is not None:
            qs = qs.filter(farm_property_id=farm_id)
        if participant_id is not None:
            qs = qs.filter(farm_property__participant_id=participant_id)
        if clean_comp == "unchecked":
            qs = qs.filter(
                Q(latest_compliance_status__isnull=True) | Q(latest_compliance_status="")
            )
        elif clean_comp is not None:
            qs = qs.filter(latest_compliance_status=clean_comp)
        if clean_alert is not None:
            qs = qs.filter(insight__alert_level=clean_alert)
        if clean_stage is not None:
            qs = qs.filter(insight__coverage_stage=clean_stage)
        if eudr_only:
            qs = qs.filter(Q(insight__eudr_alert=True) | Q(has_eudr_history=True))

        clean_search = (search or "").strip()
        if clean_search:
            search_q = (
                Q(name__icontains=clean_search)
                | Q(farm_property__name__icontains=clean_search)
                | Q(farm_property__car_code__icontains=clean_search)
            )
            if is_business:
                search_q |= Q(farm_property__participant__name__icontains=clean_search)
            qs = qs.filter(search_q)

        qs = qs.order_by("farm_property__name", "name", "pk")
        total_matching = qs.count()
        rows = list(qs[:bounded_limit])

        items = []
        for plot in rows:
            insight = _safe_insight(plot)
            farm = plot.farm_property
            entry: dict[str, Any] = {
                "id": plot.pk,
                "name": plot.name,
                "farm_id": farm.pk if farm else None,
                "farm_name": farm.name if farm else "",
                "area_ha": _r2(plot.area_ha),
                "is_monitoring_active": bool(plot.is_monitoring_active),
                "compliance_status": _plot_compliance_status(plot, insight),
                "eudr_alert": bool(
                    (insight and insight.eudr_alert)
                    or getattr(plot, "has_eudr_history", False)
                ),
                "coverage_stage": (
                    insight.coverage_stage
                    if insight
                    else PlotInsight.CoverageStage.NO_READING
                ),
                "alert_level": (
                    insight.alert_level if insight else PlotInsight.AlertLevel.NONE
                ),
                "latest_observed_at": self.iso_date(
                    insight.latest_observed_at if insight else None
                ),
                "latest_ndvi": _r3(insight.latest_ndvi if insight else None),
                "latest_ndmi": _r3(insight.latest_ndmi if insight else None),
            }
            if farm is not None:
                entry.update(_serialize_farm_corp_fields(farm, is_business=is_business))
            items.append(entry)

        return {
            "total_matching": total_matching,
            "returned": len(items),
            "truncated": total_matching > len(items),
            "items": items,
        }

    def get_farm_analysis(self, farm_id: int) -> dict[str, Any]:
        """Return area-weighted farm digest, attention queue, peer medians, and NDVI trend."""

        farm = self._get_visible_farm(farm_id)
        is_business = not self.ctx.is_personal_workspace
        plots = list(
            self._plots_queryset().filter(farm_property_id=farm.pk).order_by("name", "pk")
        )
        plot_ids = [plot.pk for plot in plots]
        insights_by_plot = {
            plot.pk: insight
            for plot in plots
            if (insight := _safe_insight(plot)) is not None
        }

        today = timezone.localdate()
        cutoff = today - timedelta(days=60)
        recent_optical_by_plot: dict[int, list[PlotOpticalObservation]] = defaultdict(list)
        if plot_ids:
            for obs in PlotOpticalObservation.objects.filter(
                field_plot_id__in=plot_ids,
                series_kind=PlotOpticalObservation.SeriesKind.MONITORING,
                observed_at__gte=cutoff,
            ).order_by("observed_at"):
                recent_optical_by_plot[obs.field_plot_id].append(obs)

        analytics = build_farm_analytics(
            plots,
            insights_by_plot=insights_by_plot,
            recent_optical_by_plot=recent_optical_by_plot,
            lookback_days=60,
            reference_date=today,
        )
        summary = analytics.insight_summary

        farm_meta: dict[str, Any] = {
            "id": farm.pk,
            "name": farm.name,
            "producer_name": farm.producer_name,
            "car_code": farm.car_code,
            "car_status": farm.car_status,
            "municipality": farm.municipality,
            "state_uf": farm.state_uf,
            "plot_count": len(plots),
            "total_area_ha": _r2(analytics.total_area_ha),
        }
        farm_meta.update(_serialize_farm_corp_fields(farm, is_business=is_business))

        return {
            "farm": farm_meta,
            "coverage_stages": [
                {
                    "stage": bucket.stage,
                    "label": bucket.label,
                    "plot_count": bucket.plot_count,
                    "area_ha": _r2(bucket.area_ha),
                    "pct_of_total": _r2(bucket.pct_of_total),
                }
                for bucket in summary.coverage_buckets
            ],
            "compliance_area_ha": {
                "clean": _r2(summary.compliance_clean_ha),
                "warning": _r2(summary.compliance_warning_ha),
                "blocked": _r2(summary.compliance_blocked_ha),
                "unchecked": _r2(summary.compliance_unchecked_ha),
                "eudr_alert_plots": summary.eudr_alert_plots,
            },
            "land_use_area_weighted": {
                "year": summary.land_use_year,
                "soy_pct": _r2(summary.land_use_soy_pct),
                "other_crops_pct": _r2(summary.land_use_other_crops_pct),
                "pasture_pct": _r2(summary.land_use_pasture_pct),
                "native_veg_pct": _r2(summary.land_use_native_veg_pct),
            },
            "attention_queue": [
                {
                    "plot_id": row.plot_id,
                    "plot_name": row.plot_name,
                    "area_ha": _r2(row.area_ha),
                    "alert_level": row.alert_level,
                    "reasons": list(row.reasons[:3]),
                }
                for row in summary.attention_rows[:_MAX_FARM_ATTENTION]
            ],
            "peer_benchmarks": [
                {
                    "index": bench.index,
                    "peer_group_stage": bench.peer_group_stage,
                    "peer_count": bench.peer_count,
                    "median": _r3(bench.median),
                    "mad": _r3(bench.mad),
                    "low_outliers": [
                        {
                            "plot_id": o.plot_id,
                            "plot_name": o.plot_name,
                            "area_ha": _r2(o.area_ha),
                            "value": _r3(o.value),
                            "delta_from_median": _r3(o.delta_from_median),
                        }
                        for o in bench.low_outliers
                    ],
                    "high_outliers": [
                        {
                            "plot_id": o.plot_id,
                            "plot_name": o.plot_name,
                            "area_ha": _r2(o.area_ha),
                            "value": _r3(o.value),
                            "delta_from_median": _r3(o.delta_from_median),
                        }
                        for o in bench.high_outliers
                    ],
                }
                for bench in analytics.peer_benchmarks
            ],
            "ndvi_trend": [
                {
                    "observed_at": self.iso_date(pt.observed_at),
                    "weighted_ndvi": _r3(pt.weighted_ndvi),
                    "plots_covered": pt.plots_covered,
                    "area_covered_ha": _r2(pt.area_covered_ha),
                }
                for pt in analytics.ndvi_trend
            ],
        }

    def get_plot_temporal_analysis(
        self,
        plot_id: int,
        *,
        lookback_days: int = 180,
    ) -> dict[str, Any]:
        """Return precomputed 6-index temporal phenology, skewness, signals, and SAR cloud fallback."""

        plot = self._get_visible_plot(plot_id)
        if (
            isinstance(lookback_days, bool)
            or not isinstance(lookback_days, int)
            or not 14 <= lookback_days <= _MAX_LOOKBACK_DAYS
        ):
            raise AgentValidationError(
                f"O parâmetro 'lookback_days' deve estar entre 14 e {_MAX_LOOKBACK_DAYS} dias."
            )

        is_business = not self.ctx.is_personal_workspace
        today = timezone.localdate()
        cutoff = today - timedelta(days=lookback_days)

        optical_obs = list(
            PlotOpticalObservation.objects.filter(
                field_plot=plot,
                series_kind=PlotOpticalObservation.SeriesKind.MONITORING,
                observed_at__gte=cutoff,
            ).order_by("observed_at")
        )
        sar_obs = list(
            PlotSarObservation.objects.filter(
                field_plot=plot,
                observed_at__gte=today - timedelta(days=min(lookback_days, 90)),
            ).order_by("observed_at")
        )
        peer_baseline = self._peer_ndmi_baseline_for_plot(
            plot, lookback_days=lookback_days
        )

        analysis = build_plot_temporal_analysis(
            plot,
            optical_obs,
            sar_obs,
            insight=_safe_insight(plot),
            peer_ndmi_baseline=peer_baseline,
            lookback_days=lookback_days,
            reference_date=today,
        )
        pheno = analysis.phenology
        sar = analysis.sar_signal

        plot_meta: dict[str, Any] = {
            "id": plot.pk,
            "name": plot.name,
            "farm_id": plot.farm_property_id,
            "farm_name": plot.farm_property.name if plot.farm_property_id else "",
            "area_ha": _r2(plot.area_ha),
            "coverage_stage": analysis.coverage_stage,
            "coverage_stage_label": analysis.coverage_stage_label,
        }
        if plot.farm_property_id:
            plot_meta.update(
                _serialize_farm_corp_fields(
                    plot.farm_property, is_business=is_business
                )
            )

        return {
            "plot": plot_meta,
            "data_quality": {
                "total_points": pheno.total_points,
                "reliable_points": pheno.reliable_points,
                "latest_reliable_date": self.iso_date(pheno.latest_reliable_date),
                "optical_cloud_since": self.iso_date(pheno.optical_cloud_since),
                "days_since_optical": pheno.days_since_optical,
                "is_cloud_blind": pheno.is_cloud_blind,
            },
            "latest_snapshot": {
                idx: _r3(val) for idx, val in analysis.latest_snapshot.items()
            },
            "spatial_skew": [
                {
                    "index": item.index,
                    "p10": _r3(item.p10),
                    "p50": _r3(item.p50),
                    "p90": _r3(item.p90),
                    "spread": _r3(item.spread),
                    "skew_direction": item.skew_direction,
                    "is_heterogeneous": item.is_heterogeneous,
                }
                for item in analysis.spatial_skew
            ],
            "cross_signals": [
                {
                    "code": sig.code,
                    "severity": sig.severity,
                    "label": sig.label,
                    "evidence": sig.evidence,
                }
                for sig in analysis.cross_signals
            ],
            "phenology": {
                "sos_date": self.iso_date(pheno.sos_date),
                "green_up_rate_per_week": _r3(pheno.green_up_rate_per_week),
                "pos_date": self.iso_date(pheno.pos_date),
                "peak_ndvi": _r3(pheno.peak_ndvi),
                "peak_evi": _r3(pheno.peak_evi),
                "peak_ndre": _r3(pheno.peak_ndre),
                "eos_date": self.iso_date(pheno.eos_date),
                "ndvi_auc": _r2(pheno.ndvi_auc),
                "evi_auc": _r2(pheno.evi_auc),
                "deltas": {
                    "ndvi_14d": _r3(pheno.ndvi_delta_14d),
                    "ndvi_30d": _r3(pheno.ndvi_delta_30d),
                    "ndvi_60d": _r3(pheno.ndvi_delta_60d),
                    "ndre_14d": _r3(pheno.ndre_delta_14d),
                    "evi_14d": _r3(pheno.evi_delta_14d),
                    "ndmi_14d": _r3(pheno.ndmi_delta_14d),
                    "bsi_14d": _r3(pheno.bsi_delta_14d),
                    "nbr_14d": _r3(pheno.nbr_delta_14d),
                },
                "trajectory_label": pheno.trajectory_label,
            },
            "sar_cloud_gap_signal": {
                "orbit_pass": sar.orbit_pass,
                "relative_orbit_number": sar.relative_orbit_number,
                "observations_in_track": sar.observations_in_track,
                "baseline_observed_at": self.iso_date(sar.baseline_observed_at),
                "latest_observed_at": self.iso_date(sar.latest_observed_at),
                "days_since_sar": sar.days_since_sar,
                "latest_dp_rvi": _r3(sar.latest_dp_rvi),
                "latest_vh_db": _r2(sar.latest_vh_db),
                "latest_vv_db": _r2(sar.latest_vv_db),
                "latest_vh_vv_diff_db": _r2(sar.latest_vh_vv_diff_db),
                "dp_rvi_delta": _r3(sar.dp_rvi_delta),
                "vh_db_delta": _r2(sar.vh_db_delta),
                "recent_dp_rvi_delta": _r3(sar.recent_dp_rvi_delta),
                "recent_vh_db_delta": _r2(sar.recent_vh_db_delta),
                "signal_code": sar.signal_code,
                "note": sar.note,
            },
            "timeline_anchors": [
                {
                    "date": self.iso_date(pt.observed_at),
                    "valid_pct": _r2(pt.valid_pixel_pct),
                    "ndvi": _r3(pt.ndvi),
                    "ndre": _r3(pt.ndre),
                    "evi": _r3(pt.evi),
                    "ndmi": _r3(pt.ndmi),
                    "bsi": _r3(pt.bsi),
                    "nbr": _r3(pt.nbr),
                }
                for pt in analysis.timeline_anchors
            ],
        }

    def compare_plot_seasons(
        self,
        plot_id: int,
        *,
        seasons_back: int = 5,
    ) -> dict[str, Any]:
        """Compare cached multi-season crop performance & day-of-season benchmark."""

        plot = self._get_visible_plot(plot_id)
        if (
            isinstance(seasons_back, bool)
            or not isinstance(seasons_back, int)
            or not 1 <= seasons_back <= MAX_SEASONS_BACK
        ):
            raise AgentValidationError(
                f"O parâmetro 'seasons_back' deve estar entre 1 e {MAX_SEASONS_BACK}."
            )

        is_business = not self.ctx.is_personal_workspace
        analytics = get_plot_season_analytics(plot, seasons_back=seasons_back)
        dos = analytics.day_of_season_benchmark

        plot_meta: dict[str, Any] = {
            "id": plot.pk,
            "name": plot.name,
            "farm_id": plot.farm_property_id,
            "farm_name": plot.farm_property.name if plot.farm_property_id else "",
            "area_ha": _r2(plot.area_ha),
        }
        if plot.farm_property_id:
            plot_meta.update(
                _serialize_farm_corp_fields(
                    plot.farm_property, is_business=is_business
                )
            )

        return {
            "plot": plot_meta,
            "seasons": [
                {
                    "season_label": item.season_label,
                    "start_date": self.iso_date(item.start_date),
                    "end_date": self.iso_date(item.end_date),
                    "usable_observations": item.usable_observations,
                    "peak_ndvi": _r3(item.peak_ndvi),
                    "peak_ndvi_date": self.iso_date(item.peak_ndvi_date),
                    "peak_evi": _r3(item.peak_evi),
                    "peak_evi_date": self.iso_date(item.peak_evi_date),
                    "peak_ndre": _r3(item.peak_ndre),
                    "peak_ndre_date": self.iso_date(item.peak_ndre_date),
                    "mean_ndvi": _r3(item.mean_ndvi),
                    "mean_ndre": _r3(item.mean_ndre),
                    "mean_ndmi": _r3(item.mean_ndmi),
                    "ndvi_auc": _r2(item.ndvi_auc),
                    "evi_auc": _r2(item.evi_auc),
                    "sos_date": self.iso_date(item.sos_date),
                    "eos_date": self.iso_date(item.eos_date),
                    "active_cycle_days": item.active_cycle_days,
                }
                for item in analytics.season_summaries
            ],
            "day_of_season_benchmark": {
                "current_season_label": dos.current_season_label,
                "current_date": self.iso_date(dos.current_date),
                "day_of_season": dos.day_of_season,
                "window_tolerance_days": dos.window_tolerance_days,
                "matched_historical_seasons": dos.matched_historical_seasons,
                "status_label": dos.status_label,
                "indices": {
                    "ndvi": {
                        "current": _r3(dos.ndvi_current),
                        "hist_median": _r3(dos.ndvi_hist_median),
                        "delta": _r3(dos.ndvi_delta),
                    },
                    "evi": {
                        "current": _r3(dos.evi_current),
                        "hist_median": _r3(dos.evi_hist_median),
                        "delta": _r3(dos.evi_delta),
                    },
                    "ndre": {
                        "current": _r3(dos.ndre_current),
                        "hist_median": _r3(dos.ndre_hist_median),
                        "delta": _r3(dos.ndre_delta),
                    },
                    "ndmi": {
                        "current": _r3(dos.ndmi_current),
                        "hist_median": _r3(dos.ndmi_hist_median),
                        "delta": _r3(dos.ndmi_delta),
                    },
                    "bsi": {
                        "current": _r3(dos.bsi_current),
                        "hist_median": _r3(dos.bsi_hist_median),
                        "delta": _r3(dos.bsi_delta),
                    },
                },
                "auc_ndvi": {
                    "current": _r2(dos.auc_ndvi_current),
                    "hist_median": _r2(dos.auc_ndvi_hist_median),
                    "delta": _r2(dos.auc_ndvi_delta),
                },
            },
        }

    def get_plot_compliance(self, plot_id: int) -> dict[str, Any]:
        """Return socio-environmental overlap dossier, transitions, and MapBiomas EUDR history."""

        plot = self._get_visible_plot(plot_id)
        is_business = not self.ctx.is_personal_workspace
        checks = list(plot.compliance_checks.order_by("-created_at", "-id"))
        histories = list(plot.land_use_histories.order_by("year"))

        dossier = build_plot_compliance_dossier(plot, checks, histories)
        traj = dossier.land_use_trajectory

        plot_meta: dict[str, Any] = {
            "id": plot.pk,
            "name": plot.name,
            "farm_id": plot.farm_property_id,
            "farm_name": plot.farm_property.name if plot.farm_property_id else "",
            "car_code": plot.farm_property.car_code if plot.farm_property_id else "",
            "car_status": plot.farm_property.car_status if plot.farm_property_id else "",
            "area_ha": _r2(dossier.plot_area_ha),
        }
        if plot.farm_property_id:
            plot_meta.update(
                _serialize_farm_corp_fields(
                    plot.farm_property, is_business=is_business
                )
            )

        return {
            "plot": plot_meta,
            "compliance": {
                "latest_status": dossier.latest_status or "unchecked",
                "latest_status_label": dossier.latest_status_label or "Sem checagem",
                "latest_checked_at": self.iso_date(dossier.latest_checked_at),
                "latest_origin": dossier.latest_origin,
                "checked_area_ha": _r2(dossier.checked_area_ha),
                "overlaps": {
                    layer: {
                        "overlap_ha": _r2(dossier.overlaps_ha.get(layer)),
                        "overlap_pct": _r2(dossier.overlaps_pct.get(layer)),
                    }
                    for layer in ("ibama", "prodes", "indigenous", "conservation", "car")
                },
                "reasons": list(dossier.reasons),
                "hits_total_count": dossier.hits_total_count,
                "hits": [
                    {
                        "layer": hit.layer,
                        "external_id": hit.external_id,
                        "name": hit.name,
                        "state_uf": hit.state_uf,
                        "reference_date": hit.reference_date,
                        "overlap_ha": _r2(hit.overlap_ha),
                    }
                    for hit in dossier.hits
                ],
                "status_history": [
                    {
                        "checked_at": self.iso_date(item.checked_at),
                        "status": item.status,
                        "status_label": item.status_label,
                        "origin": item.origin,
                    }
                    for item in dossier.status_history
                ],
            },
            "land_use_eudr": {
                "trajectory_code": traj.trajectory_code,
                "conversion_year": traj.conversion_year,
                "native_veg_pct_2020": _r2(traj.native_veg_pct_2020),
                "post_2020_native_veg_loss_pct": _r2(traj.post_2020_native_veg_loss_pct),
                "eudr_conversion_alert": traj.eudr_conversion_alert,
                "latest_year": traj.latest_year,
                "years": [
                    {
                        "year": pt.year,
                        "soy_pct": _r2(pt.soy_pct),
                        "other_crops_pct": _r2(pt.other_crops_pct),
                        "pasture_pct": _r2(pt.pasture_pct),
                        "native_veg_pct": _r2(pt.native_veg_pct),
                        "other_pct": _r2(pt.other_pct),
                        "eudr_conversion_alert": pt.eudr_conversion_alert,
                    }
                    for pt in traj.years
                ],
            },
        }

    def _resolve_farm_participant(
        self,
        participant_id: int | None,
    ) -> Participant | None:
        if participant_id is None:
            return None
        clean_id = self.validate_positive_id(
            participant_id,
            "O identificador do produtor deve ser um inteiro positivo.",
        )
        return self.get_object_or_not_found(self.scoped_participants(), pk=clean_id)

    def _resolve_farm_unit(self, unit_id: int | None) -> Unit | None:
        if unit_id is None:
            return None
        clean_id = self.validate_positive_id(
            unit_id,
            "O identificador da unidade deve ser um inteiro positivo.",
        )
        return self.get_object_or_not_found(
            get_accessible_units(self.ctx.membership, active_only=True),
            pk=clean_id,
        )

    def _serialize_farm_mutation(self, farm: FarmProperty) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": farm.pk,
            "name": farm.name,
            "state_registration": farm.state_registration,
            "car_code": farm.car_code,
            "car_status": farm.car_status,
            "car_status_label": str(farm.get_car_status_display()),
            "municipality": farm.municipality,
            "state_uf": farm.state_uf,
            "latitude": round(float(farm.location.y), 6) if farm.location else None,
            "longitude": round(float(farm.location.x), 6) if farm.location else None,
        }
        payload.update(
            _serialize_farm_corp_fields(
                farm,
                is_business=self.ctx.is_business_workspace,
            )
        )
        return payload

    def create(
        self,
        *,
        name: str,
        participant_id: int | None = None,
        unit_id: int | None = None,
        state_registration: str = "",
        car_code: str = "",
        car_status: str = FarmProperty.CarStatus.NOT_INFORMED,
        municipality: str = "",
        state_uf: str = "",
        latitude: float | Decimal | None = None,
        longitude: float | Decimal | None = None,
    ) -> dict[str, Any]:
        """Create a farm property via ``create_farm_property`` under ``can_manage_producers``."""

        # Why: Geomonitoring web rules allow any active member to manage farms,
        # but AI Copilot intentionally gates farm creation behind can_manage_producers.
        self.require_permission("can_manage_producers")
        clean_car_status = (
            self.validate_choice(
                car_status,
                _VALID_CAR_STATUSES,
                "Status do CAR inválido.",
            )
            or FarmProperty.CarStatus.NOT_INFORMED
        )
        participant = self._resolve_farm_participant(participant_id)
        unit = self._resolve_farm_unit(unit_id)

        payload = FarmPropertyInput(
            name=name,
            producer_name=participant.name if participant is not None else "",
            state_registration=state_registration,
            car_code=car_code,
            car_status=clean_car_status,
            municipality=municipality,
            state_uf=state_uf,
            latitude=latitude,
            longitude=longitude,
        )
        try:
            farm = create_farm_property(
                self.ctx.user,
                payload,
                company_id=self.ctx.company_id,
                participant=participant,
                unit=unit,
            )
        except PermissionDenied as exc:
            raise AgentPermissionError(str(exc)) from exc
        except FarmPropertyError as exc:
            raise AgentValidationError(str(exc)) from exc
        except ValidationError as exc:
            raise AgentValidationError(self.format_validation_error(exc)) from exc

        farm = self._farms_queryset().filter(pk=farm.pk).first() or farm
        return {
            "id": farm.pk,
            "name": farm.name,
            "farm": self._serialize_farm_mutation(farm),
        }

    def update(
        self,
        *,
        farm_id: int,
        name: str | None = None,
        participant_id: int | None = None,
        clear_participant: bool = False,
        unit_id: int | None = None,
        state_registration: str | None = None,
        car_code: str | None = None,
        car_status: str | None = None,
        municipality: str | None = None,
        state_uf: str | None = None,
        latitude: float | Decimal | None = None,
        longitude: float | Decimal | None = None,
    ) -> dict[str, Any]:
        """Patch a visible farm via ``update_farm_property`` under ``can_manage_producers``."""

        self.require_permission("can_manage_producers")
        clean_farm_id = self.validate_positive_id(
            farm_id,
            "O identificador da fazenda deve ser um inteiro positivo.",
        )
        existing = self.get_object_or_not_found(self._farms_queryset(), pk=clean_farm_id)

        if clear_participant and participant_id is not None:
            raise AgentValidationError(
                "Não informe um produtor e 'clear_participant=True' ao mesmo tempo."
            )

        participant_arg: Any = _FARM_UNSET
        producer_name = existing.producer_name
        if clear_participant:
            participant_arg = None
            producer_name = ""
        elif participant_id is not None:
            resolved_participant = self._resolve_farm_participant(participant_id)
            participant_arg = resolved_participant
            producer_name = resolved_participant.name if resolved_participant else ""

        unit_arg: Any = _FARM_UNSET
        if unit_id is not None:
            unit_arg = self._resolve_farm_unit(unit_id)

        clean_car_status = existing.car_status
        if car_status is not None:
            clean_car_status = (
                self.validate_choice(
                    car_status,
                    _VALID_CAR_STATUSES,
                    "Status do CAR inválido.",
                )
                or FarmProperty.CarStatus.NOT_INFORMED
            )

        current_lat = float(existing.location.y) if existing.location else None
        current_lon = float(existing.location.x) if existing.location else None
        next_lat = current_lat if latitude is None else latitude
        next_lon = current_lon if longitude is None else longitude

        before_snapshot = {
            "name": existing.name,
            "participant_name": existing.participant.name if existing.participant_id else "",
            "unit_name": existing.unit.name if existing.unit_id else "",
            "state_registration": existing.state_registration,
            "car_code": existing.car_code,
            "car_status": existing.car_status,
            "municipality": existing.municipality,
            "state_uf": existing.state_uf,
            "latitude": round(current_lat, 6) if current_lat is not None else None,
            "longitude": round(current_lon, 6) if current_lon is not None else None,
        }

        payload = FarmPropertyInput(
            name=existing.name if name is None else name,
            producer_name=producer_name,
            state_registration=(
                existing.state_registration
                if state_registration is None
                else state_registration
            ),
            car_code=existing.car_code if car_code is None else car_code,
            car_status=clean_car_status,
            municipality=existing.municipality if municipality is None else municipality,
            state_uf=existing.state_uf if state_uf is None else state_uf,
            latitude=next_lat,
            longitude=next_lon,
        )
        try:
            updated = update_farm_property(
                self.ctx.user,
                existing,
                payload,
                participant=participant_arg,
                unit=unit_arg,
            )
        except PermissionDenied as exc:
            raise AgentPermissionError(str(exc)) from exc
        except FarmPropertyError as exc:
            raise AgentValidationError(str(exc)) from exc
        except ValidationError as exc:
            raise AgentValidationError(self.format_validation_error(exc)) from exc

        updated = self._farms_queryset().filter(pk=updated.pk).first() or updated
        after_snapshot = {
            "name": updated.name,
            "participant_name": updated.participant.name if updated.participant_id else "",
            "unit_name": updated.unit.name if updated.unit_id else "",
            "state_registration": updated.state_registration,
            "car_code": updated.car_code,
            "car_status": updated.car_status,
            "municipality": updated.municipality,
            "state_uf": updated.state_uf,
            "latitude": round(float(updated.location.y), 6) if updated.location else None,
            "longitude": round(float(updated.location.x), 6) if updated.location else None,
        }
        changes = {
            field: {"before": before_snapshot[field], "after": after_snapshot[field]}
            for field in after_snapshot
            if before_snapshot[field] != after_snapshot[field]
        }
        return {
            "id": updated.pk,
            "name": updated.name,
            "changes": changes,
            "farm": self._serialize_farm_mutation(updated),
        }
