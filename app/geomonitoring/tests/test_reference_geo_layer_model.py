from datetime import date

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Polygon
from django.db import IntegrityError, transaction
from django.test import TestCase

from geomonitoring.models import FieldPlot, ReferenceGeoLayerPolygon
from geomonitoring.utils.geometry import normalize_to_multipolygon


User = get_user_model()


class ReferenceGeoLayerPolygonModelTests(TestCase):
    """Tests for ReferenceGeoLayerPolygon uniqueness, normalization, and PostGIS intersections."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="geo_tester", password="secret")
        cls.plot_geom = normalize_to_multipolygon(
            Polygon(
                (
                    (-55.5000, -11.8600),
                    (-55.4900, -11.8600),
                    (-55.4900, -11.8700),
                    (-55.5000, -11.8700),
                    (-55.5000, -11.8600),
                ),
                srid=4326,
            )
        )
        cls.overlapping_embargo_geom = normalize_to_multipolygon(
            Polygon(
                (
                    (-55.4950, -11.8620),
                    (-55.4850, -11.8620),
                    (-55.4850, -11.8680),
                    (-55.4950, -11.8680),
                    (-55.4950, -11.8620),
                ),
                srid=4326,
            )
        )
        cls.distant_prodes_geom = normalize_to_multipolygon(
            Polygon(
                (
                    (-56.2000, -12.2000),
                    (-56.1900, -12.2000),
                    (-56.1900, -12.2100),
                    (-56.2000, -12.2100),
                    (-56.2000, -12.2000),
                ),
                srid=4326,
            )
        )

    def test_create_reference_polygon_normalizes_uf_and_str(self):
        ref = ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
            external_id="TAD-998877",
            name="Fazenda Embargada Teste",
            state_uf="mt",
            reference_date=date(2025, 8, 15),
            attributes_json={"bioma": "Amazônia", "autuado": "Exemplo LTDA"},
            geom=self.overlapping_embargo_geom,
        )
        ref.refresh_from_db()
        self.assertEqual(ref.state_uf, "MT")
        self.assertTrue(ref.is_active)
        self.assertEqual(ref.attributes_json["bioma"], "Amazônia")
        self.assertIn("IBAMA", str(ref))
        self.assertIn("Fazenda Embargada Teste", str(ref))

    def test_unique_layer_and_external_id_constraint(self):
        ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.CAR,
            external_id="MT-5107909-ABC123",
            state_uf="MT",
            geom=self.plot_geom,
        )

        # Same external_id in the same layer must fail
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReferenceGeoLayerPolygon.objects.create(
                    layer=ReferenceGeoLayerPolygon.LayerType.CAR,
                    external_id="MT-5107909-ABC123",
                    state_uf="MT",
                    geom=self.plot_geom,
                )

        # Same external_id in a different layer is allowed
        other_layer = ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.PRODES,
            external_id="MT-5107909-ABC123",
            state_uf="MT",
            geom=self.distant_prodes_geom,
        )
        self.assertEqual(other_layer.layer, ReferenceGeoLayerPolygon.LayerType.PRODES)

    def test_postgis_intersection_between_field_plot_and_active_reference_layers(self):
        plot = FieldPlot.objects.create(
            created_by=self.user,
            name="Talhão Cruzamento",
            geom=self.plot_geom,
        )
        active_embargo = ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
            external_id="IBAMA-ACTIVE-1",
            geom=self.overlapping_embargo_geom,
            is_active=True,
        )
        ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
            external_id="IBAMA-REVOKED-2",
            geom=self.overlapping_embargo_geom,
            is_active=False,
        )
        ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.PRODES,
            external_id="PRODES-DISTANT-3",
            geom=self.distant_prodes_geom,
            is_active=True,
        )

        hits = list(
            ReferenceGeoLayerPolygon.objects.filter(
                is_active=True,
                geom__intersects=plot.geom,
            )
        )
        self.assertEqual(hits, [active_embargo])
