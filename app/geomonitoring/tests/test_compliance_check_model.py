from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import MultiPolygon, Polygon
from django.test import TestCase

from geomonitoring.models import ComplianceCheck, FieldPlot
from geomonitoring.utils.geometry import normalize_to_multipolygon


User = get_user_model()


class ComplianceCheckModelTests(TestCase):
    """Tests for ComplianceCheck snapshots (public landing and FieldPlot-linked)."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="compliance_user", password="secret")
        cls.geom = normalize_to_multipolygon(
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
        )
        cls.plot = FieldPlot.objects.create(
            owner_user=cls.user,
            name="Talhão Conformidade",
            geom=cls.geom,
        )

    def test_public_landing_check_allows_null_plot_and_user_and_calculates_area(self):
        check = ComplianceCheck.objects.create(
            origin=ComplianceCheck.Origin.LANDING_PUBLIC,
            checked_geom=self.geom,
            status=ComplianceCheck.Status.CLEAN,
        )
        check.refresh_from_db()
        self.assertIsNone(check.field_plot)
        self.assertIsNone(check.checked_by)
        self.assertIsInstance(check.checked_geom, MultiPolygon)
        self.assertGreater(check.checked_area_ha, Decimal("95.0000"))
        self.assertEqual(check.ibama_overlap_ha, Decimal("0.0000"))
        self.assertIn("Consulta pública", str(check))

    def test_plot_linked_check_stores_overlap_metrics_and_details(self):
        check = ComplianceCheck.objects.create(
            field_plot=self.plot,
            checked_by=self.user,
            origin=ComplianceCheck.Origin.PLOT_SAVE,
            checked_geom=self.geom,
            status=ComplianceCheck.Status.BLOCKED,
            ibama_overlap_ha=Decimal("12.4500"),
            details_json={
                "hits": [
                    {
                        "layer": "ibama_embargo",
                        "external_id": "TAD-123",
                        "overlap_ha": "12.4500",
                    }
                ]
            },
        )
        check.refresh_from_db()
        self.assertEqual(check.field_plot, self.plot)
        self.assertEqual(check.ibama_overlap_ha, Decimal("12.4500"))
        self.assertEqual(check.details_json["hits"][0]["external_id"], "TAD-123")
        self.assertIn("Talhão Conformidade", str(check))
        self.assertIn("Irregular / Bloqueado", str(check))
