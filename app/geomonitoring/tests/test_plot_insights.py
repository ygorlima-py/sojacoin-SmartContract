from datetime import UTC, date, datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Polygon
from django.db import IntegrityError
from django.test import SimpleTestCase, TestCase

from geomonitoring.models import ComplianceCheck, FarmProperty, FieldPlot, PlotInsight
from geomonitoring.services.insights import (
    classify_coverage_stage,
    compute_farm_plot_insights,
    compute_ndmi_peer_baseline,
    compute_plot_insight,
    extract_land_use_breakdown,
)
from geomonitoring.types import (
    LandUseSummaryInput,
    OpticalSummaryInput,
    PlotInsightComputationInput,
)
from geomonitoring.utils.geometry import normalize_to_multipolygon

User = get_user_model()


class PurePlotInsightCalculationTests(SimpleTestCase):
    """Unit tests for pure PlotInsight rules and false-positive guards."""

    NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)

    def test_classify_coverage_stage_matches_canonical_thresholds(self) -> None:
        self.assertEqual(classify_coverage_stage(None)[0], PlotInsight.CoverageStage.NO_READING)
        self.assertEqual(classify_coverage_stage(Decimal("0.24"))[0], PlotInsight.CoverageStage.BARE_SOIL)
        self.assertEqual(classify_coverage_stage(Decimal("0.25"))[0], PlotInsight.CoverageStage.EMERGENCE)
        self.assertEqual(classify_coverage_stage(Decimal("0.45"))[0], PlotInsight.CoverageStage.VEGETATIVE)
        self.assertEqual(classify_coverage_stage(Decimal("0.70"))[0], PlotInsight.CoverageStage.DENSE_CANOPY)

    def test_extract_land_use_breakdown_separates_soy_from_other_crops(self) -> None:
        breakdown = extract_land_use_breakdown(
            LandUseSummaryInput(
                year=2024,
                native_veg_pct=Decimal("8.00"),
                agriculture_pct=Decimal("82.00"),
                pasture_pct=Decimal("10.00"),
                other_pct=Decimal("0.00"),
                class_breakdown_json={"pct": {"39": 67.5, "41": 14.5, "15": 10.0, "3": 8.0}},
                post_2020_native_veg_loss_pct=Decimal("3.20"),
                eudr_conversion_alert=True,
            )
        )
        self.assertEqual(breakdown.year, 2024)
        self.assertEqual(breakdown.soy_pct, Decimal("67.50"))
        self.assertEqual(breakdown.other_crops_pct, Decimal("14.50"))
        self.assertEqual(breakdown.pasture_pct, Decimal("10.00"))
        self.assertEqual(breakdown.native_veg_pct, Decimal("8.00"))
        self.assertTrue(breakdown.eudr_alert)

        fallback = extract_land_use_breakdown(
            LandUseSummaryInput(
                year=2023,
                agriculture_pct=Decimal("90.00"),
                pasture_pct=Decimal("5.00"),
                native_veg_pct=Decimal("5.00"),
                other_pct=Decimal("0.00"),
                class_breakdown_json={},
            )
        )
        self.assertIsNone(fallback.soy_pct)
        self.assertEqual(fallback.other_crops_pct, Decimal("90.00"))

    def test_ndmi_peer_baseline_requires_dense_canopy_and_resists_tight_variance(self) -> None:
        insufficient = compute_ndmi_peer_baseline(
            [
                OpticalSummaryInput(ndvi_mean=Decimal("0.78"), ndmi_mean=Decimal("0.30")),
                OpticalSummaryInput(ndvi_mean=Decimal("0.75"), ndmi_mean=Decimal("0.31")),
                # Bare soil / early plots must be ignored for foliar moisture baseline.
                OpticalSummaryInput(ndvi_mean=Decimal("0.20"), ndmi_mean=Decimal("-0.18")),
                OpticalSummaryInput(ndvi_mean=Decimal("0.40"), ndmi_mean=Decimal("-0.05")),
            ]
        )
        self.assertIsNone(insufficient)

        farm_inputs = [
            PlotInsightComputationInput(
                plot_id=1,
                optical=OpticalSummaryInput(
                    observed_at=date(2026, 12, 14),
                    ndvi_mean=Decimal("0.78"),
                    ndmi_mean=Decimal("0.30"),
                ),
            ),
            PlotInsightComputationInput(
                plot_id=2,
                optical=OpticalSummaryInput(
                    observed_at=date(2026, 12, 14),
                    ndvi_mean=Decimal("0.76"),
                    ndmi_mean=Decimal("0.31"),
                ),
            ),
            PlotInsightComputationInput(
                plot_id=3,
                optical=OpticalSummaryInput(
                    observed_at=date(2026, 12, 14),
                    ndvi_mean=Decimal("0.80"),
                    ndmi_mean=Decimal("0.31"),
                ),
            ),
            PlotInsightComputationInput(
                plot_id=4,
                optical=OpticalSummaryInput(
                    observed_at=date(2026, 12, 14),
                    ndvi_mean=Decimal("0.75"),
                    ndmi_mean=Decimal("0.28"),
                ),
            ),
            # Water-stressed dense canopy plot
            PlotInsightComputationInput(
                plot_id=5,
                optical=OpticalSummaryInput(
                    observed_at=date(2026, 12, 14),
                    ndvi_mean=Decimal("0.74"),
                    ndmi_mean=Decimal("0.08"),
                ),
            ),
            # Bare soil plot with low NDMI must NOT trigger foliar moisture warning
            PlotInsightComputationInput(
                plot_id=6,
                optical=OpticalSummaryInput(
                    observed_at=date(2026, 12, 14),
                    ndvi_mean=Decimal("0.18"),
                    ndmi_mean=Decimal("-0.22"),
                ),
            ),
        ]
        results = compute_farm_plot_insights(farm_inputs, reference_at=self.NOW)
        self.assertEqual(results[1].alert_level, PlotInsight.AlertLevel.NONE)
        self.assertEqual(results[4].alert_level, PlotInsight.AlertLevel.NONE)
        self.assertIn("low_ndmi_vs_peers", results[5].alert_codes)
        self.assertEqual(results[5].alert_level, PlotInsight.AlertLevel.WARNING)
        self.assertEqual(results[6].alert_level, PlotInsight.AlertLevel.NONE)

    def test_patchy_canopy_and_stale_optical_false_positive_guards(self) -> None:
        bare_noisy = compute_plot_insight(
            PlotInsightComputationInput(
                plot_id=10,
                optical=OpticalSummaryInput(
                    observed_at=date(2026, 12, 15),
                    ndvi_mean=Decimal("0.22"),
                    ndvi_std_dev=Decimal("0.19"),
                    ndvi_p10=Decimal("0.05"),
                    ndvi_p90=Decimal("0.42"),
                ),
            ),
            reference_at=self.NOW,
        )
        self.assertEqual(bare_noisy.alert_level, PlotInsight.AlertLevel.NONE)

        active_patchy = compute_plot_insight(
            PlotInsightComputationInput(
                plot_id=11,
                optical=OpticalSummaryInput(
                    observed_at=date(2026, 12, 15),
                    ndvi_mean=Decimal("0.62"),
                    ndvi_std_dev=Decimal("0.15"),
                    ndvi_p10=Decimal("0.38"),
                    ndvi_p90=Decimal("0.74"),
                ),
            ),
            reference_at=self.NOW,
        )
        self.assertEqual(active_patchy.alert_level, PlotInsight.AlertLevel.WARNING)
        self.assertEqual(active_patchy.ndvi_spread, Decimal("0.3600"))
        self.assertIn("patchy_canopy", active_patchy.alert_codes)

        paused_old = compute_plot_insight(
            PlotInsightComputationInput(
                plot_id=12,
                is_monitoring_active=False,
                optical=OpticalSummaryInput(observed_at=date(2026, 10, 1), ndvi_mean=Decimal("0.50")),
            ),
            reference_at=self.NOW,
        )
        self.assertEqual(paused_old.alert_level, PlotInsight.AlertLevel.NONE)

        active_stale = compute_plot_insight(
            PlotInsightComputationInput(
                plot_id=13,
                is_monitoring_active=True,
                optical=OpticalSummaryInput(observed_at=date(2026, 11, 1), ndvi_mean=Decimal("0.65")),
                compliance_status=ComplianceCheck.Status.BLOCKED,
                land_use=LandUseSummaryInput(
                    year=2024,
                    post_2020_native_veg_loss_pct=Decimal("4.50"),
                    eudr_conversion_alert=True,
                ),
            ),
            reference_at=self.NOW,
        )
        self.assertEqual(active_stale.alert_level, PlotInsight.AlertLevel.CRITICAL)
        self.assertEqual(
            active_stale.alert_codes,
            ("compliance_blocked", "eudr_alert", "stale_optical"),
        )


class PlotInsightModelTests(TestCase):
    """Database tests for `PlotInsight` OneToOne constraints and defaults."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = User.objects.create_user(username="insight_model_user", password="secret")
        cls.farm = FarmProperty.objects.create(created_by=cls.user, name="Fazenda Insight")
        cls.plot = FieldPlot.objects.create(
            created_by=cls.user,
            farm_property=cls.farm,
            name="Talhão Insight 01",
            geom=normalize_to_multipolygon(
                Polygon(
                    (
                        (-55.5000, -11.8600),
                        (-55.4908, -11.8600),
                        (-55.4908, -11.8690),
                        (-55.5000, -11.8690),
                        (-55.5000, -11.8600),
                    )
                )
            ),
        )

    def test_plot_insight_one_to_one_persistence_and_str(self) -> None:
        insight = PlotInsight.objects.create(
            field_plot=self.plot,
            coverage_stage=PlotInsight.CoverageStage.DENSE_CANOPY,
            latest_observed_at=date(2026, 12, 15),
            latest_ndvi=Decimal("0.7900"),
            soy_pct=Decimal("88.50"),
            alert_level=PlotInsight.AlertLevel.WARNING,
            alert_codes=["patchy_canopy"],
            alert_reasons=[{"code": "patchy_canopy", "level": "warning", "message": "Teste"}],
            computed_at=datetime(2026, 12, 17, 6, 0, tzinfo=UTC),
        )
        insight.full_clean()
        self.assertIn("Talhão Insight 01", str(insight))

        with self.assertRaises(IntegrityError):
            PlotInsight.objects.create(
                field_plot=self.plot,
                computed_at=datetime(2026, 12, 17, 7, 0, tzinfo=UTC),
            )
