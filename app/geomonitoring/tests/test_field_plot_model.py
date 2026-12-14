from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.core.exceptions import ValidationError
from django.test import TestCase

from companies.models import Company
from geomonitoring.models import FieldPlot
from geomonitoring.services.geometry import calculate_area_ha, normalize_to_multipolygon
from participants.models import Participant


User = get_user_model()


class FieldPlotModelTests(TestCase):
    """Tests for the FieldPlot model and PostGIS geometry/area helpers."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="produtor_geo", password="secret")
        cls.company_a = Company.objects.create(legal_name="Armazém Sinop LTDA", cnpj="12345678000190")
        cls.company_b = Company.objects.create(legal_name="Armazém Sorriso LTDA", cnpj="98765432000110")
        cls.participant_a = Participant.objects.create(
            company=cls.company_a,
            name="Produtor Sinop",
            wallet_address="0x1111111111111111111111111111111111111111",
            wallet_address_normalized="0x1111111111111111111111111111111111111111",
            created_by=cls.user,
        )
        # ~1 km x ~1 km square in Sinop/MT (~100 ha)
        cls.sinop_polygon = Polygon(
            (
                (-55.5000, -11.8600),
                (-55.4908, -11.8600),
                (-55.4908, -11.8690),
                (-55.5000, -11.8690),
                (-55.5000, -11.8600),
            ),
            srid=4326,
        )
        cls.sinop_multipolygon = normalize_to_multipolygon(cls.sinop_polygon)

    def test_standalone_plot_normalizes_polygon_and_calculates_area_ha(self):
        plot = FieldPlot.objects.create(
            owner_user=self.user,
            name="Talhão 01 - Avulso",
            crop_season="2026/2027",
            geom=self.sinop_multipolygon,
        )

        plot.refresh_from_db()
        self.assertIsNone(plot.company)
        self.assertIsNone(plot.participant)
        self.assertIsInstance(plot.geom, MultiPolygon)
        self.assertEqual(plot.geom.srid, 4326)
        self.assertEqual(plot.source_format, FieldPlot.SourceFormat.DRAWN)
        self.assertTrue(plot.is_monitoring_active)
        # ~0.0092 deg lon x 0.0090 deg lat at -11.86° is roughly ~99-101 ha
        self.assertGreater(plot.area_ha, Decimal("95.0000"))
        self.assertLess(plot.area_ha, Decimal("105.0000"))
        self.assertEqual(str(plot), f"Talhão 01 - Avulso ({plot.area_ha} ha)")

    def test_erp_plot_with_matching_company_and_participant_is_valid(self):
        plot = FieldPlot(
            owner_user=self.user,
            company=self.company_a,
            participant=self.participant_a,
            name="Talhão 02 - Pivô Sul",
            source_format=FieldPlot.SourceFormat.GEOJSON,
            geom=self.sinop_multipolygon,
        )
        plot.full_clean()
        plot.save()

        self.assertEqual(plot.company, self.company_a)
        self.assertEqual(plot.participant, self.participant_a)

    def test_participant_from_different_company_fails_validation(self):
        plot = FieldPlot(
            owner_user=self.user,
            company=self.company_b,
            participant=self.participant_a,
            name="Talhão Inválido",
            geom=self.sinop_multipolygon,
        )
        with self.assertRaises(ValidationError) as ctx:
            plot.full_clean()
        self.assertIn("participant", ctx.exception.message_dict)

    def test_participant_without_company_fails_validation(self):
        plot = FieldPlot(
            owner_user=self.user,
            company=None,
            participant=self.participant_a,
            name="Talhão Sem Empresa",
            geom=self.sinop_multipolygon,
        )
        with self.assertRaises(ValidationError) as ctx:
            plot.full_clean()
        self.assertIn("participant", ctx.exception.message_dict)

    def test_3d_kml_polygon_strips_z_dimension_and_saves_to_postgis(self):
        poly_3d = Polygon(
            (
                (-55.5000, -11.8600, 380.0),
                (-55.4950, -11.8600, 382.0),
                (-55.4950, -11.8650, 379.0),
                (-55.5000, -11.8650, 381.0),
                (-55.5000, -11.8600, 380.0),
            ),
            srid=4326,
        )
        normalized = normalize_to_multipolygon(poly_3d)
        self.assertFalse(normalized.hasz)

        plot = FieldPlot.objects.create(
            owner_user=self.user,
            name="Talhão KML 3D",
            source_format=FieldPlot.SourceFormat.KML,
            geom=normalized,
        )
        plot.refresh_from_db()
        self.assertFalse(plot.geom.hasz)
        self.assertGreater(plot.area_ha, Decimal("25.0000"))

    def test_invalid_and_non_polygon_geometries_raise_validation_error(self):
        bowtie = Polygon(
            (
                (0.0, 0.0),
                (1.0, 1.0),
                (1.0, 0.0),
                (0.0, 1.0),
                (0.0, 0.0),
            ),
            srid=4326,
        )
        with self.assertRaises(ValidationError):
            normalize_to_multipolygon(bowtie)

        with self.assertRaises(ValidationError):
            normalize_to_multipolygon(Point(-55.5, -11.86, srid=4326))

        with self.assertRaises(ValidationError):
            calculate_area_ha(Point(-55.5, -11.86, srid=4326))

    def test_postgis_spatial_intersects_query_finds_plot(self):
        plot = FieldPlot.objects.create(
            owner_user=self.user,
            name="Talhão Spatial Query",
            geom=self.sinop_multipolygon,
        )
        inside_point = Point(-55.4950, -11.8645, srid=4326)
        outside_point = Point(-56.0000, -12.0000, srid=4326)

        self.assertTrue(FieldPlot.objects.filter(pk=plot.pk, geom__intersects=inside_point).exists())
        self.assertFalse(FieldPlot.objects.filter(pk=plot.pk, geom__intersects=outside_point).exists())
