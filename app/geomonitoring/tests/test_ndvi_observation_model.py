from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Point, Polygon
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

from geomonitoring.models import (
    FarmClimateObservation,
    FarmProperty,
    FieldPlot,
    PlotLandUseHistory,
    PlotOpticalObservation,
    PlotSarObservation,
)
from geomonitoring.utils.geometry import normalize_to_multipolygon


User = get_user_model()


class SatelliteObservationModelsTests(TestCase):
    """Tests for PlotOpticalObservation, PlotSarObservation, PlotLandUseHistory, and FarmClimateObservation."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="sat_models_user", password="secret")
        cls.farm = FarmProperty.objects.create(
            created_by=cls.user,
            name="Fazenda Modelo Satélite",
            producer_name="Produtor Teste",
            location=Point(-63.1679, -9.2467, srid=4326),
        )
        cls.plot = FieldPlot.objects.create(
            created_by=cls.user,
            farm_property=cls.farm,
            name="Talhão Soja 01",
            geom=normalize_to_multipolygon(
                Polygon(
                    (
                        (-55.5000, -11.8600),
                        (-55.4908, -11.8600),
                        (-55.4908, -11.8690),
                        (-55.5000, -11.8690),
                        (-55.5000, -11.8600),
                    ),
                    srid=4326,
                )
            ),
        )

    def test_plot_optical_observation_create_and_validations(self):
        obs = PlotOpticalObservation.objects.create(
            field_plot=self.plot,
            observed_at=date(2026, 8, 12),
            window_start=date(2026, 8, 1),
            window_end=date(2026, 8, 15),
            satellite="Sentinel-2",
            source=PlotOpticalObservation.Source.GEE,
            total_pixels=1064,
            valid_pixels=1064,
            valid_pixel_pct=Decimal("100.00"),
            cloud_score_threshold=Decimal("0.65"),
            scale_m=20,
            buffer_applied_m=Decimal("-15.00"),
            ndvi_mean=Decimal("0.2092"),
            ndvi_std_dev=Decimal("0.0500"),
            ndvi_p10=Decimal("0.1852"),
            ndvi_p50=Decimal("0.2050"),
            ndvi_p90=Decimal("0.2321"),
            ndre_mean=Decimal("0.1164"),
            evi_mean=Decimal("0.1398"),
            ndmi_mean=Decimal("-0.2726"),
            bsi_mean=Decimal("0.2724"),
            nbr_mean=Decimal("-0.1316"),
            scene_id="COPERNICUS/S2_SR_HARMONIZED/20260812T135111",
        )
        obs.full_clean()
        self.assertEqual(str(obs), "Talhão Soja 01 — 2026-08-12 (NDVI 0.2092)")

        # Unique constraint per plot + date + satellite
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PlotOpticalObservation.objects.create(
                    field_plot=self.plot,
                    observed_at=date(2026, 8, 12),
                    satellite="Sentinel-2",
                )

        # Percentile ordering validation
        bad_p10 = PlotOpticalObservation(
            field_plot=self.plot,
            observed_at=date(2026, 8, 19),
            ndvi_p10=Decimal("0.5000"),
            ndvi_p50=Decimal("0.4000"),
        )
        with self.assertRaises(ValidationError) as ctx:
            bad_p10.full_clean()
        self.assertIn("ndvi_p10", ctx.exception.message_dict)

    def test_plot_sar_observation_orbit_uniqueness(self):
        sar_desc = PlotSarObservation.objects.create(
            field_plot=self.plot,
            observed_at=date(2026, 12, 2),
            orbit_pass=PlotSarObservation.OrbitPass.DESCENDING,
            relative_orbit_number=83,
            valid_pixels=1036,
            vv_db=Decimal("-12.7342"),
            vh_db=Decimal("-21.1925"),
            vh_vv_diff_db=Decimal("-8.4583"),
            dp_rvi=Decimal("0.4993"),
        )
        sar_desc.full_clean()
        self.assertEqual(str(sar_desc), "Talhão Soja 01 — 2026-12-02 (DESCENDING)")

        # Same date with ASCENDING orbit is allowed
        sar_asc = PlotSarObservation.objects.create(
            field_plot=self.plot,
            observed_at=date(2026, 12, 2),
            orbit_pass=PlotSarObservation.OrbitPass.ASCENDING,
            relative_orbit_number=10,
            vv_db=Decimal("-11.9000"),
        )
        self.assertEqual(sar_asc.orbit_pass, PlotSarObservation.OrbitPass.ASCENDING)

        # Duplicate orbit on same date raises IntegrityError
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PlotSarObservation.objects.create(
                    field_plot=self.plot,
                    observed_at=date(2026, 12, 2),
                    orbit_pass=PlotSarObservation.OrbitPass.DESCENDING,
                    relative_orbit_number=83,
                )

    def test_plot_land_use_history_and_eudr_flag(self):
        hist = PlotLandUseHistory.objects.create(
            field_plot=self.plot,
            mapbiomas_collection="collection9",
            year=2023,
            total_area_ha=Decimal("100.5000"),
            native_veg_ha=Decimal("0.8000"),
            native_veg_pct=Decimal("0.80"),
            agriculture_pct=Decimal("99.20"),
            pasture_pct=Decimal("0.00"),
            other_pct=Decimal("0.00"),
            class_breakdown_json={"pct": {"39": 97.95, "3": 0.8}},
            native_veg_pct_2020=Decimal("0.80"),
            post_2020_native_veg_loss_pct=Decimal("0.00"),
            eudr_conversion_alert=False,
        )
        hist.full_clean()
        self.assertEqual(str(hist), "Talhão Soja 01 — 2023 (collection9)")

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PlotLandUseHistory.objects.create(
                    field_plot=self.plot,
                    mapbiomas_collection="collection9",
                    year=2023,
                    total_area_ha=Decimal("100.5000"),
                )

    def test_farm_climate_observation_and_validations(self):
        climate = FarmClimateObservation.objects.create(
            farm_property=self.farm,
            period_start=date(2026, 11, 25),
            period_end=date(2026, 12, 12),
            source=FarmClimateObservation.Source.GEE,
            rain_chirps_mm=None,
            rain_era5_mm=Decimal("178.74"),
            temp_mean_c=Decimal("27.00"),
            temp_min_c=Decimal("22.50"),
            temp_max_c=Decimal("32.10"),
            evaporation_era5_mm=Decimal("48.84"),
        )
        climate.full_clean()
        self.assertEqual(
            str(climate),
            "Fazenda Modelo Satélite — 2026-11-25 a 2026-12-12 (gee)",
        )

        bad_dates = FarmClimateObservation(
            farm_property=self.farm,
            period_start=date(2026, 12, 12),
            period_end=date(2026, 12, 1),
            source=FarmClimateObservation.Source.CHIRPS,
        )
        with self.assertRaises(ValidationError) as ctx:
            bad_dates.full_clean()
        self.assertIn("period_end", ctx.exception.message_dict)
