"""Unit and integration tests for pure agronomic & geospatial analytics services."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Polygon
from django.test import SimpleTestCase, TestCase

from companies.models import Company
from geomonitoring.models import (
    ComplianceCheck,
    FarmProperty,
    FieldPlot,
    PlotInsight,
    PlotLandUseHistory,
    PlotOpticalObservation,
    PlotSarObservation,
)
from geomonitoring.services.analytics import (
    analyze_sar_same_orbit,
    build_farm_analytics,
    build_plot_compliance_dossier,
    build_plot_temporal_analysis,
    classify_land_use_trajectory,
    compute_day_of_season_benchmark,
    compute_index_spatial_distribution,
    compute_trapezoidal_auc,
    downsample_optical_timeline,
    evaluate_multi_index_signals,
    extract_plot_phenology,
    filter_reliable_optical,
    get_plot_season_analytics,
    summarize_season_curve,
)
from geomonitoring.types import NdmiPeerBaseline, SeasonCurve, SeasonRange, SeasonWindowConfig
from geomonitoring.utils.geometry import normalize_to_multipolygon

UserModel = get_user_model()


def _make_optical(
    observed_at: date,
    *,
    valid_pixel_pct: str = "92.00",
    ndvi: str = "0.72",
    ndre: str = "0.45",
    evi: str = "0.60",
    ndmi: str = "0.18",
    bsi: str = "-0.18",
    nbr: str = "0.52",
    ndvi_p10: str | None = None,
    ndvi_p50: str | None = None,
    ndvi_p90: str | None = None,
    ndmi_p10: str | None = None,
    ndmi_p50: str | None = None,
    ndmi_p90: str | None = None,
    bsi_p10: str | None = None,
    bsi_p50: str | None = None,
    bsi_p90: str | None = None,
) -> PlotOpticalObservation:
    """Build an unsaved PlotOpticalObservation for fast pure analytics testing."""

    return PlotOpticalObservation(
        observed_at=observed_at,
        window_start=observed_at - timedelta(days=6),
        window_end=observed_at,
        valid_pixel_pct=Decimal(valid_pixel_pct),
        ndvi_mean=Decimal(ndvi) if ndvi is not None else None,
        ndre_mean=Decimal(ndre) if ndre is not None else None,
        evi_mean=Decimal(evi) if evi is not None else None,
        ndmi_mean=Decimal(ndmi) if ndmi is not None else None,
        bsi_mean=Decimal(bsi) if bsi is not None else None,
        nbr_mean=Decimal(nbr) if nbr is not None else None,
        ndvi_p10=Decimal(ndvi_p10) if ndvi_p10 is not None else None,
        ndvi_p50=Decimal(ndvi_p50) if ndvi_p50 is not None else None,
        ndvi_p90=Decimal(ndvi_p90) if ndvi_p90 is not None else None,
        ndmi_p10=Decimal(ndmi_p10) if ndmi_p10 is not None else None,
        ndmi_p50=Decimal(ndmi_p50) if ndmi_p50 is not None else None,
        ndmi_p90=Decimal(ndmi_p90) if ndmi_p90 is not None else None,
        bsi_p10=Decimal(bsi_p10) if bsi_p10 is not None else None,
        bsi_p50=Decimal(bsi_p50) if bsi_p50 is not None else None,
        bsi_p90=Decimal(bsi_p90) if bsi_p90 is not None else None,
    )


def _make_sar(
    observed_at: date,
    *,
    orbit_pass: str = PlotSarObservation.OrbitPass.ASCENDING,
    relative_orbit_number: int | None = 12,
    dp_rvi: str = "0.52",
    vh_db: str = "-14.0",
    vv_db: str = "-8.5",
) -> PlotSarObservation:
    """Build an unsaved PlotSarObservation for orbit-invariant testing."""

    return PlotSarObservation(
        observed_at=observed_at,
        orbit_pass=orbit_pass,
        relative_orbit_number=relative_orbit_number,
        dp_rvi=Decimal(dp_rvi),
        vh_db=Decimal(vh_db),
        vv_db=Decimal(vv_db),
        vh_vv_diff_db=Decimal(vh_db) - Decimal(vv_db),
    )


class PureAgronomicAnalyticsTests(SimpleTestCase):
    """Verify scientific calibration, mathematical formulas, and edge-case guards."""

    def test_spatial_distribution_detects_negative_ndmi_skew_and_uneven_bsi_skew(self) -> None:
        obs = _make_optical(
            date(2026, 12, 10),
            ndvi="0.42",
            ndmi="0.06",
            bsi="0.02",
            ndmi_p10="-0.14",
            ndmi_p50="0.09",
            ndmi_p90="0.11",
            bsi_p10="-0.08",
            bsi_p50="-0.05",
            bsi_p90="0.19",
        )
        ndmi_dist = compute_index_spatial_distribution(obs, "ndmi")
        bsi_dist = compute_index_spatial_distribution(obs, "bsi")

        self.assertEqual(ndmi_dist.skew_direction, "negative_localized_stress")
        self.assertTrue(ndmi_dist.is_heterogeneous)
        self.assertEqual(bsi_dist.skew_direction, "positive_localized_peak")
        self.assertTrue(bsi_dist.is_heterogeneous)

        signals = evaluate_multi_index_signals(
            obs, spatial_metrics=(ndmi_dist, bsi_dist)
        )
        codes = {sig.code for sig in signals}
        self.assertIn("localized_water_stress_p10", codes)
        self.assertIn("uneven_emergence", codes)

    def test_cross_signals_detect_saturation_ndre_drop_water_stress_and_nbr_disturbance(self) -> None:
        t0 = _make_optical(date(2026, 11, 20), ndvi="0.80", ndre="0.54", evi="0.72", ndmi="0.22", nbr="0.55")
        t1 = _make_optical(date(2026, 12, 4), ndvi="0.78", ndre="0.44", evi="0.68", ndmi="0.10", nbr="0.25")
        pheno = extract_plot_phenology([t0, t1], as_of=date(2026, 12, 6))
        baseline = NdmiPeerBaseline(
            peer_count=4,
            median_ndmi=Decimal("0.21"),
            mad_sigma=Decimal("0.02"),
            threshold=Decimal("0.15"),
        )
        signals = evaluate_multi_index_signals(
            t1, phenology=pheno, recent_obs=[t0, t1], peer_ndmi_baseline=baseline
        )
        codes = {sig.code for sig in signals}
        self.assertIn("saturation_ndre_divergence", codes)
        self.assertIn("early_water_stress", codes)
        self.assertIn("abrupt_nbr_disturbance", codes)

    def test_phenology_auc_cloud_gap_and_timeline_downsampling(self) -> None:
        start = date(2026, 10, 1)
        series = [
            _make_optical(start, valid_pixel_pct="95", ndvi="0.18", bsi="0.16"),
            _make_optical(start + timedelta(days=14), valid_pixel_pct="90", ndvi="0.32", bsi="0.04"),
            _make_optical(start + timedelta(days=28), valid_pixel_pct="95", ndvi="0.62", bsi="-0.15"),
            _make_optical(start + timedelta(days=42), valid_pixel_pct="96", ndvi="0.84", bsi="-0.25"),
            _make_optical(start + timedelta(days=56), valid_pixel_pct="94", ndvi="0.78", bsi="-0.20"),
            _make_optical(start + timedelta(days=70), valid_pixel_pct="22", ndvi="0.12", bsi="0.10"),  # cloudy!
        ]
        # Pure AUC test: 14 days * (0.2 + 0.6)/2 = 5.6
        self.assertEqual(
            compute_trapezoidal_auc(
                [(date(2026, 10, 1), Decimal("0.2")), (date(2026, 10, 15), Decimal("0.6"))]
            ),
            Decimal("5.6000"),
        )

        pheno = extract_plot_phenology(series, as_of=start + timedelta(days=80))
        self.assertEqual(pheno.total_points, 6)
        self.assertEqual(pheno.reliable_points, 5)
        self.assertEqual(pheno.latest_reliable_date, start + timedelta(days=56))
        self.assertEqual(pheno.optical_cloud_since, start + timedelta(days=70))
        self.assertEqual(pheno.days_since_optical, 24)
        self.assertTrue(pheno.is_cloud_blind)
        self.assertEqual(pheno.sos_date, start + timedelta(days=14))
        self.assertEqual(pheno.pos_date, start + timedelta(days=42))
        self.assertEqual(pheno.peak_ndvi, Decimal("0.84"))
        self.assertEqual(pheno.ndvi_delta_14d, Decimal("-0.0600"))

        # Downsampling caps cleanly and retains peak NDVI
        long_series = [
            _make_optical(start + timedelta(days=i * 7), ndvi=f"{0.2 + (0.6 if i == 9 else 0.03 * i):.2f}")
            for i in range(20)
        ]
        anchors = downsample_optical_timeline(filter_reliable_optical(long_series), max_anchors=8)
        self.assertEqual(len(anchors), 8)
        self.assertIn(start + timedelta(days=9 * 7), {a.observed_at for a in anchors})

    def test_sar_same_orbit_never_mixes_ascending_and_descending_passes(self) -> None:
        ref = date(2026, 12, 20)
        sar_obs = [
            _make_sar(ref - timedelta(days=24), orbit_pass="ASCENDING", relative_orbit_number=12, dp_rvi="0.62", vh_db="-12.5"),
            _make_sar(ref - timedelta(days=12), orbit_pass="ASCENDING", relative_orbit_number=12, dp_rvi="0.60", vh_db="-12.7"),
            # Different relative orbit or pass — must never contaminate ASCENDING 12!
            _make_sar(ref - timedelta(days=4), orbit_pass="DESCENDING", relative_orbit_number=85, dp_rvi="0.20", vh_db="-19.0"),
            _make_sar(ref - timedelta(days=1), orbit_pass="ASCENDING", relative_orbit_number=12, dp_rvi="0.41", vh_db="-16.2"),
        ]
        signal = analyze_sar_same_orbit(sar_obs, days_since_optical=21, reference_date=ref)
        self.assertEqual(signal.orbit_pass, "ASCENDING")
        self.assertEqual(signal.relative_orbit_number, 12)
        self.assertEqual(signal.observations_in_track, 3)
        self.assertEqual(signal.latest_observed_at, ref - timedelta(days=1))
        self.assertEqual(signal.recent_dp_rvi_delta, Decimal("-0.1900"))
        self.assertEqual(signal.signal_code, "abrupt_structural_drop")

    def test_day_of_season_benchmark_matches_within_tolerance_window(self) -> None:
        def _curve(label: str, start_year: int, vals: list[tuple[int, str, str]]) -> SeasonCurve:
            s_date = date(start_year, 10, 1)
            obs = [
                _make_optical(s_date + timedelta(days=dos), ndvi=ndvi, evi=evi, ndre="0.42", ndmi="0.16", bsi="-0.10")
                for dos, ndvi, evi in vals
            ]
            return SeasonCurve(
                season=SeasonRange(label=label, start_date=s_date, end_date=date(start_year + 1, 3, 31)),
                observations=obs,
                usable_observations=len(obs),
            )

        hist_1 = _curve("2024/2025", 2024, [(15, "0.24", "0.20"), (45, "0.52", "0.42"), (75, "0.70", "0.58")])
        hist_2 = _curve("2025/2026", 2025, [(15, "0.26", "0.21"), (47, "0.56", "0.45"), (76, "0.74", "0.60")])
        curr = _curve("2026/2027", 2026, [(15, "0.30", "0.25"), (46, "0.68", "0.56")])

        benchmark = compute_day_of_season_benchmark([hist_1, hist_2, curr], tolerance_days=7)
        self.assertEqual(benchmark.day_of_season, 46)
        self.assertEqual(benchmark.matched_historical_seasons, 2)
        self.assertEqual(benchmark.ndvi_hist_median, Decimal("0.5400"))
        self.assertEqual(benchmark.ndvi_delta, Decimal("0.1400"))
        self.assertEqual(benchmark.status_label, "ahead")

        summary = summarize_season_curve(hist_2)
        self.assertEqual(summary.peak_ndvi, Decimal("0.74"))
        self.assertIsNotNone(summary.ndvi_auc)

    def test_classify_land_use_trajectory_detects_pasture_conversion_and_eudr(self) -> None:
        histories_conv = [
            PlotLandUseHistory(year=2018, total_area_ha=Decimal("100"), pasture_pct=Decimal("82.00"), agriculture_pct=Decimal("10.00"), native_veg_pct=Decimal("8.00"), other_pct=Decimal("0.00"), class_breakdown_json={"pct": {"15": 82, "39": 10, "3": 8}}),
            PlotLandUseHistory(year=2022, total_area_ha=Decimal("100"), pasture_pct=Decimal("20.00"), agriculture_pct=Decimal("72.00"), native_veg_pct=Decimal("8.00"), other_pct=Decimal("0.00"), class_breakdown_json={"pct": {"15": 20, "39": 72, "3": 8}}, native_veg_pct_2020=Decimal("8.00"), post_2020_native_veg_loss_pct=Decimal("0.00"), eudr_conversion_alert=False),
        ]
        traj = classify_land_use_trajectory(histories_conv)
        self.assertEqual(traj.trajectory_code, "pasture_to_crop_conversion")
        self.assertEqual(traj.conversion_year, 2022)
        self.assertFalse(traj.eudr_conversion_alert)

        histories_conv.append(
            PlotLandUseHistory(year=2024, total_area_ha=Decimal("100"), pasture_pct=Decimal("10.00"), agriculture_pct=Decimal("88.00"), native_veg_pct=Decimal("2.00"), other_pct=Decimal("0.00"), class_breakdown_json={"pct": {"39": 88, "15": 10, "3": 2}}, native_veg_pct_2020=Decimal("8.00"), post_2020_native_veg_loss_pct=Decimal("6.00"), eudr_conversion_alert=True)
        )
        traj_eudr = classify_land_use_trajectory(histories_conv)
        self.assertEqual(traj_eudr.trajectory_code, "native_veg_loss_post_2020")
        self.assertTrue(traj_eudr.eudr_conversion_alert)


class GeomonitoringAnalyticsIntegrationTests(TestCase):
    """DB-backed verification for farm peer benchmarking, compliance dossier, and cached seasons."""

    def setUp(self) -> None:
        self.user = UserModel.objects.create_user(username="geo_analytics_u", password="secret")
        self.company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Fazenda Analytics S.A.",
            cnpj="99888777000166",
            active=True,
        )
        self.farm = FarmProperty.objects.create(
            company=self.company,
            created_by=self.user,
            responsible_user=self.user,
            name="Fazenda Modelo",
            state_uf="MT",
        )
        self.plots = []
        for idx in range(4):
            poly = normalize_to_multipolygon(
                Polygon(((-55.7 + idx * 0.01, -12.5), (-55.695 + idx * 0.01, -12.5), (-55.695 + idx * 0.01, -12.495), (-55.7 + idx * 0.01, -12.495), (-55.7 + idx * 0.01, -12.5)))
            )
            self.plots.append(
                FieldPlot.objects.create(
                    farm_property=self.farm,
                    created_by=self.user,
                    name=f"Talhão {idx + 1}",
                    geom=poly,
                    area_ha=Decimal("100.00") if idx < 3 else Decimal("200.00"),
                )
            )

    def test_farm_analytics_peer_benchmarks_and_compliance_dossier(self) -> None:
        today = date(2026, 12, 15)
        ndvi_vals = ["0.78", "0.79", "0.77", "0.51"]  # Plot 4 is a clear negative outlier
        recent_optical: dict[int, list[PlotOpticalObservation]] = {}
        insights_map: dict[int, PlotInsight] = {}
        for plot, ndvi in zip(self.plots, ndvi_vals):
            obs = PlotOpticalObservation.objects.create(
                field_plot=plot,
                series_kind=PlotOpticalObservation.SeriesKind.MONITORING,
                observed_at=today,
                window_start=today - timedelta(days=6),
                window_end=today,
                valid_pixel_pct=Decimal("94.00"),
                ndvi_mean=Decimal(ndvi),
                ndre_mean=Decimal("0.44"),
                evi_mean=Decimal("0.60"),
                ndmi_mean=Decimal("0.18"),
                bsi_mean=Decimal("-0.18"),
                nbr_mean=Decimal("0.50"),
            )
            recent_optical[plot.pk] = [obs]
            insights_map[plot.pk] = PlotInsight.objects.create(
                field_plot=plot,
                coverage_stage=PlotInsight.CoverageStage.DENSE_CANOPY,
                latest_observed_at=today,
                latest_ndvi=Decimal(ndvi),
                alert_level=PlotInsight.AlertLevel.WARNING if plot == self.plots[3] else PlotInsight.AlertLevel.NONE,
                computed_at=datetime(2026, 12, 15, 12, 0, tzinfo=UTC),
            )

        farm_summary = build_farm_analytics(
            self.plots,
            insights_by_plot=insights_map,
            recent_optical_by_plot=recent_optical,
            reference_date=today,
        )
        self.assertEqual(farm_summary.total_area_ha, Decimal("500.00"))
        ndvi_bench = next(b for b in farm_summary.peer_benchmarks if b.index == "ndvi")
        self.assertEqual(ndvi_bench.peer_count, 4)
        self.assertEqual([o.plot_id for o in ndvi_bench.low_outliers], [self.plots[3].pk])
        self.assertEqual(len(farm_summary.ndvi_trend), 1)
        # Weighted NDVI = (100*0.78 + 100*0.79 + 100*0.77 + 200*0.51) / 500 = 0.6720
        self.assertEqual(farm_summary.ndvi_trend[0].weighted_ndvi, Decimal("0.6720"))

        # Cached season comparison + compliance dossier
        p0 = self.plots[0]
        PlotOpticalObservation.objects.create(
            field_plot=p0,
            series_kind=PlotOpticalObservation.SeriesKind.SEASON_HISTORY,
            observed_at=date(2025, 11, 15),
            window_start=date(2025, 11, 1),
            window_end=date(2025, 11, 15),
            valid_pixel_pct=Decimal("90.00"),
            ndvi_mean=Decimal("0.66"),
            evi_mean=Decimal("0.55"),
            ndre_mean=Decimal("0.40"),
            ndmi_mean=Decimal("0.15"),
            bsi_mean=Decimal("-0.10"),
        )
        PlotOpticalObservation.objects.create(
            field_plot=p0,
            series_kind=PlotOpticalObservation.SeriesKind.SEASON_HISTORY,
            observed_at=date(2026, 11, 15),
            window_start=date(2026, 11, 1),
            window_end=date(2026, 11, 15),
            valid_pixel_pct=Decimal("92.00"),
            ndvi_mean=Decimal("0.74"),
            evi_mean=Decimal("0.62"),
            ndre_mean=Decimal("0.47"),
            ndmi_mean=Decimal("0.20"),
            bsi_mean=Decimal("-0.15"),
        )
        season_analytics = get_plot_season_analytics(
            p0,
            seasons_back=2,
            window=SeasonWindowConfig.from_strings("10-01", "03-31"),
            reference_date=today,
        )
        self.assertEqual(season_analytics.day_of_season_benchmark.status_label, "ahead")
        self.assertEqual(season_analytics.day_of_season_benchmark.ndvi_delta, Decimal("0.0800"))

        chk_old = ComplianceCheck.objects.create(
            field_plot=p0,
            origin=ComplianceCheck.Origin.PLOT_SAVE,
            checked_geom=p0.geom,
            checked_area_ha=Decimal("100.0000"),
            status=ComplianceCheck.Status.CLEAN,
            details_json={"reasons": ["Limpo"], "hits": []},
        )
        chk_new = ComplianceCheck.objects.create(
            field_plot=p0,
            origin=ComplianceCheck.Origin.MANUAL,
            checked_geom=p0.geom,
            checked_area_ha=Decimal("100.0000"),
            status=ComplianceCheck.Status.BLOCKED,
            ibama_overlap_ha=Decimal("12.5000"),
            details_json={
                "reasons": ["Embargo IBAMA"],
                "hits": [
                    {
                        "layer": "ibama",
                        "external_id": "AUT-1",
                        "name": "Embargo A",
                        "state_uf": "MT",
                        "reference_date": "2024-05-01",
                        "overlap_ha": "12.5000",
                    }
                ],
            },
        )
        dossier = build_plot_compliance_dossier(p0, [chk_old, chk_new], [])
        self.assertEqual(dossier.latest_status, ComplianceCheck.Status.BLOCKED)
        self.assertEqual(dossier.overlaps_ha["ibama"], Decimal("12.5000"))
        self.assertEqual(dossier.overlaps_pct["ibama"], Decimal("12.50"))
        self.assertEqual(len(dossier.status_history), 2)
        self.assertEqual(dossier.hits[0].external_id, "AUT-1")

        # Sanity check build_plot_temporal_analysis integration
        temporal = build_plot_temporal_analysis(
            self.plots[3], recent_optical[self.plots[3].pk], [], reference_date=today
        )
        self.assertEqual(temporal.plot_id, self.plots[3].pk)
        self.assertEqual(temporal.latest_snapshot["ndvi"], Decimal("0.51"))
