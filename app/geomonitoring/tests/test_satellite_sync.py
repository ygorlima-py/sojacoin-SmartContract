from datetime import date
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Point, Polygon
from django.core.management import CommandError, call_command
from django.test import TestCase

from geomonitoring.models import (
    FarmClimateObservation,
    FarmProperty,
    FieldPlot,
    PlotLandUseHistory,
    PlotOpticalObservation,
    PlotSarObservation,
)
from geomonitoring.services.plots import (
    create_field_plots_from_geojson,
    update_field_plot,
)
from geomonitoring.services.satellite_sync import (
    resolve_farm_climate_target,
    run_scheduled_satellite_collection,
    sync_farms_climate,
    sync_plot_bundle,
    trigger_initial_plot_collection,
)
from geomonitoring.utils.geometry import normalize_to_multipolygon
from integrations.satellite_types import (
    FarmClimatePayload,
    IndexSummaryStats,
    LandUseYearPayload,
    OpticalObservationPayload,
    PlotLandUseHistoryPayload,
    SarObservationPayload,
    SatelliteDateRange,
    SatelliteUnavailableError,
)

User = get_user_model()


class FakeSatelliteProvider:
    """In-memory SatelliteProvider stub returning deterministic payloads."""

    provider_name = "fake"

    def __init__(self) -> None:
        self.optical_calls = 0
        self.sar_calls = 0
        self.land_use_calls = 0
        self.climate_calls = 0
        self.ndvi_value = Decimal("0.7500")

    def fetch_optical_observations(self, targets, window, *, cloud_score_threshold=None):
        self.optical_calls += 1
        return [
            OpticalObservationPayload(
                plot_id=target.plot_id,
                window_start=window.start_date,
                window_end=window.end_date,
                acquired_date=date(2026, 8, 12),
                total_pixels=100,
                valid_pixels=95,
                valid_pixel_pct=Decimal("95.00"),
                cloud_score_threshold=Decimal("0.65"),
                scale_m=20,
                buffer_applied_m=Decimal("-15.00"),
                ndvi=IndexSummaryStats(
                    mean=self.ndvi_value,
                    std_dev=Decimal("0.0400"),
                    p10=Decimal("0.6800"),
                    p50=self.ndvi_value,
                    p90=Decimal("0.8100"),
                ),
            )
            for target in targets
        ]

    def fetch_sar_observations(self, targets, window):
        self.sar_calls += 1
        return [
            SarObservationPayload(
                plot_id=target.plot_id,
                acquired_date=date(2026, 12, 2),
                orbit_pass="DESCENDING",
                relative_orbit_number=83,
                valid_pixels=120,
                vv_db=Decimal("-12.5000"),
                vh_db=Decimal("-20.5000"),
                vh_vv_diff_db=Decimal("-8.0000"),
                dp_rvi=Decimal("0.5100"),
            )
            for target in targets
        ]

    def fetch_land_use_history(self, targets, *, years=None):
        self.land_use_calls += 1
        return [
            PlotLandUseHistoryPayload(
                plot_id=target.plot_id,
                collection="collection9",
                asset_id="fake/mapbiomas",
                years=[
                    LandUseYearPayload(
                        year=2020,
                        total_area_ha=Decimal("100.00"),
                        native_veg_ha=Decimal("10.00"),
                        native_veg_pct=Decimal("10.00"),
                        agriculture_pct=Decimal("90.00"),
                        pasture_pct=Decimal("0.00"),
                        other_pct=Decimal("0.00"),
                        class_breakdown_ha={"39": 90.0, "3": 10.0},
                        class_breakdown_pct={"39": 90.0, "3": 10.0},
                    ),
                    LandUseYearPayload(
                        year=2023,
                        total_area_ha=Decimal("100.00"),
                        native_veg_ha=Decimal("2.00"),
                        native_veg_pct=Decimal("2.00"),
                        agriculture_pct=Decimal("98.00"),
                        pasture_pct=Decimal("0.00"),
                        other_pct=Decimal("0.00"),
                        class_breakdown_ha={"39": 98.0, "3": 2.0},
                        class_breakdown_pct={"39": 98.0, "3": 2.0},
                    ),
                ],
                native_veg_pct_2020=Decimal("10.00"),
                latest_year=2023,
                latest_native_veg_pct=Decimal("2.00"),
                post_2020_native_veg_loss_pct=Decimal("8.00"),
                eudr_conversion_alert=True,
            )
            for target in targets
        ]

    def fetch_farm_climate(self, targets, window):
        self.climate_calls += 1
        return [
            FarmClimatePayload(
                farm_id=target.farm_id,
                period_start=window.start_date,
                period_end=window.end_date,
                source="gee",
                rain_chirps_mm=Decimal("42.50"),
                rain_era5_mm=Decimal("45.10"),
                temp_mean_c=Decimal("26.40"),
                temp_min_c=Decimal("21.10"),
                temp_max_c=Decimal("31.90"),
                evaporation_era5_mm=Decimal("19.80"),
            )
            for target in targets
        ]


class SatelliteSyncServiceTests(TestCase):
    """Tests for idempotent upserts, standalone/ERP compatibility, and centroid fallback."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="sync_user", password="secret")
        cls.plot_polygon = normalize_to_multipolygon(
            Polygon(
                (
                    (-63.1700, -9.2450),
                    (-63.1650, -9.2450),
                    (-63.1650, -9.2500),
                    (-63.1700, -9.2500),
                    (-63.1700, -9.2450),
                ),
                srid=4326,
            )
        )
        cls.farm_with_point = FarmProperty.objects.create(
            created_by=cls.user,
            name="Fazenda Ponto Exato",
            location=Point(-63.1679, -9.2467, srid=4326),
        )
        cls.farm_without_point = FarmProperty.objects.create(
            created_by=cls.user,
            name="Fazenda Sem Ponto",
            location=None,
        )
        cls.farm_empty = FarmProperty.objects.create(
            created_by=cls.user,
            name="Fazenda Sem Talhoes",
            location=None,
        )
        cls.plot_with_farm = FieldPlot.objects.create(
            created_by=cls.user,
            farm_property=cls.farm_without_point,
            name="Talhão Centroide",
            geom=cls.plot_polygon,
        )
        cls.standalone_plot = FieldPlot.objects.create(
            created_by=cls.user,
            farm_property=None,
            name="Talhão Avulso Sem Fazenda",
            geom=cls.plot_polygon,
        )

    def test_resolve_farm_climate_target_uses_location_or_plot_centroid_fallback(self):
        exact = resolve_farm_climate_target(self.farm_with_point)
        self.assertIsNotNone(exact)
        self.assertAlmostEqual(exact.latitude, -9.2467, places=4)
        self.assertAlmostEqual(exact.longitude, -63.1679, places=4)

        fallback = resolve_farm_climate_target(self.farm_without_point)
        self.assertIsNotNone(fallback)
        self.assertAlmostEqual(fallback.latitude, -9.2475, places=4)
        self.assertAlmostEqual(fallback.longitude, -63.1675, places=4)

        self.assertIsNone(resolve_farm_climate_target(self.farm_empty))

    def test_sync_plot_bundle_idempotent_upsert_and_eudr_latest_year_only(self):
        provider = FakeSatelliteProvider()
        window = SatelliteDateRange(start_date=date(2026, 8, 5), end_date=date(2026, 8, 12))

        first = sync_plot_bundle(self.plot_with_farm, window, provider=provider)
        self.assertEqual(first.optical_saved, 1)
        self.assertEqual(first.sar_saved, 1)
        self.assertEqual(first.land_use_saved, 2)
        self.assertEqual(first.climate_saved, 1)
        self.assertEqual(first.skipped_farms_without_coords, 0)

        # Second run with updated NDVI should update existing rows instead of duplicating
        provider.ndvi_value = Decimal("0.8123")
        sync_plot_bundle(self.plot_with_farm, window, provider=provider)

        self.assertEqual(PlotOpticalObservation.objects.filter(field_plot=self.plot_with_farm).count(), 1)
        self.assertEqual(
            PlotOpticalObservation.objects.get(field_plot=self.plot_with_farm).ndvi_mean,
            Decimal("0.8123"),
        )
        self.assertEqual(PlotSarObservation.objects.filter(field_plot=self.plot_with_farm).count(), 1)
        self.assertEqual(FarmClimateObservation.objects.filter(farm_property=self.farm_without_point).count(), 1)

        hist_2020 = PlotLandUseHistory.objects.get(field_plot=self.plot_with_farm, year=2020)
        hist_2023 = PlotLandUseHistory.objects.get(field_plot=self.plot_with_farm, year=2023)
        self.assertFalse(hist_2020.eudr_conversion_alert)
        self.assertTrue(hist_2023.eudr_conversion_alert)
        self.assertEqual(hist_2023.post_2020_native_veg_loss_pct, Decimal("8.00"))

    def test_standalone_plot_without_farm_syncs_without_climate(self):
        provider = FakeSatelliteProvider()
        window = SatelliteDateRange(start_date=date(2026, 8, 5), end_date=date(2026, 8, 12))

        summary = sync_plot_bundle(self.standalone_plot, window, provider=provider)
        self.assertEqual(summary.optical_saved, 1)
        self.assertEqual(summary.sar_saved, 1)
        self.assertEqual(summary.land_use_saved, 2)
        self.assertEqual(summary.climate_saved, 0)
        self.assertEqual(provider.climate_calls, 0)

    def test_sync_farms_climate_reports_skipped_farms_without_coords(self):
        provider = FakeSatelliteProvider()
        window = SatelliteDateRange(start_date=date(2026, 8, 5), end_date=date(2026, 8, 12))

        saved, skipped = sync_farms_climate(
            [self.farm_with_point, self.farm_empty],
            window,
            provider=provider,
        )
        self.assertEqual(saved, 1)
        self.assertEqual(skipped, 1)

    def test_sync_farms_climate_weekly_split_replaces_partial_current_week(self):
        provider = FakeSatelliteProvider()
        # First sync through Tuesday 2026-12-15 covers partial week Dec 14-15.
        sync_farms_climate(
            [self.farm_with_point],
            SatelliteDateRange(start_date=date(2026, 12, 14), end_date=date(2026, 12, 15)),
            split_weekly=True,
            provider=provider,
        )
        # Re-syncing through Wednesday 2026-12-16 replaces the earlier partial week snapshot.
        saved, _ = sync_farms_climate(
            [self.farm_with_point],
            SatelliteDateRange(start_date=date(2026, 12, 7), end_date=date(2026, 12, 16)),
            split_weekly=True,
            provider=provider,
        )
        self.assertEqual(saved, 2)
        rows = list(
            FarmClimateObservation.objects.filter(farm_property=self.farm_with_point)
            .order_by("period_start")
            .values_list("period_start", "period_end")
        )
        self.assertEqual(
            rows,
            [
                (date(2026, 12, 7), date(2026, 12, 13)),
                (date(2026, 12, 14), date(2026, 12, 16)),
            ],
        )

    def test_create_and_update_plot_trigger_initial_satellite_collection(self):
        provider = FakeSatelliteProvider()
        geojson = {
            "type": "Feature",
            "properties": {"name": "Talhão Inicial"},
            "geometry": {
                "type": "Polygon",
                "coordinates": [[
                    [-63.1700, -9.2450],
                    [-63.1650, -9.2450],
                    [-63.1650, -9.2500],
                    [-63.1700, -9.2500],
                    [-63.1700, -9.2450],
                ]],
            },
        }
        result = create_field_plots_from_geojson(
            self.user,
            geojson,
            farm_property=self.farm_with_point,
            satellite_provider=provider,
        )
        plot = result.plots[0]
        self.assertEqual(provider.optical_calls, 1)
        self.assertEqual(provider.sar_calls, 1)
        self.assertEqual(provider.land_use_calls, 1)
        self.assertEqual(provider.climate_calls, 1)
        self.assertEqual(PlotOpticalObservation.objects.filter(field_plot=plot).count(), 1)
        self.assertEqual(PlotSarObservation.objects.filter(field_plot=plot).count(), 1)
        self.assertEqual(PlotLandUseHistory.objects.filter(field_plot=plot).count(), 2)

        # Metadata-only rename does not re-trigger satellite calls
        update_field_plot(
            self.user,
            plot,
            name="Talhão Inicial Renomeado",
            satellite_provider=provider,
        )
        self.assertEqual(provider.optical_calls, 1)

        # Geometry change re-triggers initial collection
        updated_geojson = {
            "type": "Polygon",
            "coordinates": [[
                [-63.1710, -9.2450],
                [-63.1650, -9.2450],
                [-63.1650, -9.2500],
                [-63.1710, -9.2500],
                [-63.1710, -9.2450],
            ]],
        }
        update_field_plot(
            self.user,
            plot,
            geojson_payload=updated_geojson,
            satellite_provider=provider,
        )
        self.assertEqual(provider.optical_calls, 2)

    def test_trigger_initial_collection_skips_inactive_and_swallows_provider_errors(self):
        inactive_plot = FieldPlot.objects.create(
            created_by=self.user,
            farm_property=None,
            name="Talhão Pausado",
            geom=self.plot_polygon,
            is_monitoring_active=False,
        )
        provider = FakeSatelliteProvider()
        summary = trigger_initial_plot_collection([inactive_plot], provider=provider)
        self.assertEqual(summary.optical_saved, 0)
        self.assertEqual(provider.optical_calls, 0)

        class FailingProvider(FakeSatelliteProvider):
            def fetch_optical_observations(self, targets, window, *, cloud_score_threshold=None):
                raise SatelliteUnavailableError("GEE temporarily down", provider="gee")

        result = create_field_plots_from_geojson(
            self.user,
            {
                "type": "Polygon",
                "coordinates": [[
                    [-63.1700, -9.2450],
                    [-63.1650, -9.2450],
                    [-63.1650, -9.2500],
                    [-63.1700, -9.2500],
                    [-63.1700, -9.2450],
                ]],
            },
            custom_name="Talhão Resiliente",
            satellite_provider=FailingProvider(),
        )
        self.assertEqual(len(result.plots), 1)
        self.assertEqual(result.plots[0].name, "Talhão Resiliente")

    def test_trigger_initial_collection_splits_90_day_optical_into_subwindows(self):
        class WindowDatedProvider(FakeSatelliteProvider):
            def fetch_optical_observations(self, targets, window, *, cloud_score_threshold=None):
                payloads = super().fetch_optical_observations(
                    targets,
                    window,
                    cloud_score_threshold=cloud_score_threshold,
                )
                return [
                    payload.model_copy(update={"acquired_date": window.end_date})
                    for payload in payloads
                ]

        plot = FieldPlot.objects.create(
            created_by=self.user,
            farm_property=self.farm_with_point,
            name="Talhão Subjanelas",
            geom=self.plot_polygon,
        )
        provider = WindowDatedProvider()
        summary = trigger_initial_plot_collection(
            [plot],
            reference_date=date(2026, 12, 16),
            window_days=90,
            optical_step_days=15,
            provider=provider,
        )
        self.assertEqual(provider.optical_calls, 6)
        self.assertEqual(summary.optical_saved, 6)
        self.assertEqual(plot.optical_observations.count(), 6)

    def test_run_scheduled_satellite_collection_batches_and_deduplicates_farms(self):
        FieldPlot.objects.create(
            created_by=self.user,
            farm_property=self.farm_without_point,
            name="Talhão Irmão Mesma Fazenda",
            geom=self.plot_polygon,
        )
        FieldPlot.objects.create(
            created_by=self.user,
            farm_property=self.farm_with_point,
            name="Talhão Desativado",
            geom=self.plot_polygon,
            is_monitoring_active=False,
        )

        provider = FakeSatelliteProvider()
        result = run_scheduled_satellite_collection(
            window=SatelliteDateRange(start_date=date(2026, 8, 5), end_date=date(2026, 8, 12)),
            batch_size=2,
            include_land_use=True,
            provider=provider,
        )
        # Active plots: plot_with_farm, standalone_plot, and sibling plot = 3 plots
        self.assertEqual(result.plots_processed, 3)
        self.assertEqual(result.farms_processed, 1)
        self.assertEqual(result.optical_saved, 3)
        self.assertEqual(result.sar_saved, 3)
        self.assertEqual(result.land_use_saved, 6)
        self.assertEqual(result.climate_saved, 1)
        self.assertEqual(result.failed_batches, 0)
        # 3 plots with batch_size=2 -> 2 optical calls; 1 farm -> 1 climate call
        self.assertEqual(provider.optical_calls, 2)
        self.assertEqual(provider.climate_calls, 1)

    def test_collect_satellite_management_command(self):
        provider = FakeSatelliteProvider()
        out = StringIO()
        with patch(
            "geomonitoring.services.satellite_sync.get_default_satellite_provider",
            return_value=provider,
        ):
            call_command(
                "collect_satellite",
                "--start-date",
                "2026-08-05",
                "--end-date",
                "2026-08-12",
                "--batch-size",
                "5",
                stdout=out,
            )

        output = out.getvalue()
        self.assertIn("Satellite sync finished:", output)
        self.assertIn("plots=2", output)
        self.assertIn("optical=2", output)

        with self.assertRaises(CommandError):
            call_command("collect_satellite", "--start-date", "2026-08-05")
