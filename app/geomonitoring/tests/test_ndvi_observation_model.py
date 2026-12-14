from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Polygon
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

from geomonitoring.models import FieldPlot, NdviObservation
from geomonitoring.utils.geometry import normalize_to_multipolygon


User = get_user_model()


class NdviObservationModelTests(TestCase):
    """Tests for NdviObservation time-series constraints and NDVI bounds validation."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="ndvi_user", password="secret")
        cls.plot = FieldPlot.objects.create(
            owner_user=cls.user,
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

    def test_create_valid_ndvi_observation_and_str(self):
        obs = NdviObservation.objects.create(
            field_plot=self.plot,
            acquired_date=date(2026, 12, 7),
            satellite="Sentinel-2",
            source=NdviObservation.Source.GEE,
            cloud_cover_pct=Decimal("4.50"),
            ndvi_mean=Decimal("0.7820"),
            ndvi_min=Decimal("0.6100"),
            ndvi_max=Decimal("0.8950"),
            scene_id="COPERNICUS/S2_SR_HARMONIZED/20261207T135111",
        )
        obs.full_clean()
        self.assertEqual(str(obs), "Talhão Soja 01 — 2026-12-07 (NDVI 0.7820)")

    def test_unique_plot_date_satellite_constraint(self):
        NdviObservation.objects.create(
            field_plot=self.plot,
            acquired_date=date(2026, 12, 1),
            satellite="Sentinel-2",
            ndvi_mean=Decimal("0.7100"),
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                NdviObservation.objects.create(
                    field_plot=self.plot,
                    acquired_date=date(2026, 12, 1),
                    satellite="Sentinel-2",
                    ndvi_mean=Decimal("0.7200"),
                )

        # Different satellite on the same date is allowed
        landsat = NdviObservation.objects.create(
            field_plot=self.plot,
            acquired_date=date(2026, 12, 1),
            satellite="Landsat-8",
            ndvi_mean=Decimal("0.7050"),
        )
        self.assertEqual(landsat.satellite, "Landsat-8")

    def test_ndvi_min_and_max_consistency_validation(self):
        invalid_min = NdviObservation(
            field_plot=self.plot,
            acquired_date=date(2026, 12, 10),
            ndvi_mean=Decimal("0.6000"),
            ndvi_min=Decimal("0.7000"),
        )
        with self.assertRaises(ValidationError) as ctx_min:
            invalid_min.full_clean()
        self.assertIn("ndvi_min", ctx_min.exception.message_dict)

        invalid_max = NdviObservation(
            field_plot=self.plot,
            acquired_date=date(2026, 12, 10),
            ndvi_mean=Decimal("0.6000"),
            ndvi_max=Decimal("0.5000"),
        )
        with self.assertRaises(ValidationError) as ctx_max:
            invalid_max.full_clean()
        self.assertIn("ndvi_max", ctx_max.exception.message_dict)
