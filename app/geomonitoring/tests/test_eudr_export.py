import json
import re
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import LineString, MultiPolygon, Point, Polygon
from django.test import TestCase

from companies.models import Company
from geomonitoring.models import ComplianceCheck, FarmProperty, FieldPlot, PlotLandUseHistory
from geomonitoring.services.eudr_export import (
    EUDR_COMMODITY_SOYBEAN_HS,
    build_dds_summary,
    build_traces_geojson,
    validate_and_normalize_traces_geometry,
)
from geomonitoring.utils.geometry import normalize_to_multipolygon
from participants.models import Participant


User = get_user_model()


class EudrExportServiceTests(TestCase):
    """Unit tests for TRACES NT GeoJSON validation/serialization and DDS summary."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="eudr_user", password="secret")
        cls.company = Company.objects.create(legal_name="Trading Test LTDA", cnpj="11222333000181")
        cls.participant = Participant.objects.create(
            company=cls.company,
            name="Fazendeiro Teste",
            created_by=cls.user,
        )
        # ~100 ha square polygon in Sinop/MT with round values to test 6-decimal formatting.
        cls.valid_poly = Polygon(
            (
                (-55.5, -11.86),
                (-55.49, -11.86),
                (-55.49, -11.87),
                (-55.5, -11.87),
                (-55.5, -11.86),
            ),
            srid=4326,
        )

    def _make_farm(self, *, name="Fazenda Alpha", car_code="MT-5107909-ABC123", participant=None):
        return FarmProperty.objects.create(
            created_by=self.user,
            company=self.company,
            participant=participant,
            producer_name="Produtor Livre" if participant is None else "",
            name=name,
            car_code=car_code,
            car_status=FarmProperty.CarStatus.ACTIVE if car_code else FarmProperty.CarStatus.NOT_INFORMED,
            municipality="Sinop",
            state_uf="MT",
        )

    def test_traces_geojson_uses_official_keys_and_fixed_six_decimals(self):
        farm = self._make_farm(participant=self.participant)
        plot = FieldPlot.objects.create(
            created_by=self.user,
            farm_property=farm,
            name="Talhão 01",
            geom=normalize_to_multipolygon(self.valid_poly),
        )
        ComplianceCheck.objects.create(
            field_plot=plot,
            checked_by=self.user,
            origin=ComplianceCheck.Origin.PLOT_SAVE,
            checked_geom=plot.geom,
            status=ComplianceCheck.Status.CLEAN,
        )

        result = build_traces_geojson([farm])
        raw_text = result.geojson_bytes.decode("utf-8")
        parsed = json.loads(raw_text)

        self.assertEqual(parsed["type"], "FeatureCollection")
        self.assertEqual(len(parsed["features"]), 1)

        feature = parsed["features"][0]
        # Exact case-sensitive TRACES NT keys only.
        self.assertEqual(
            set(feature["properties"].keys()),
            {"ProducerCountry", "ProducerName", "ProductionPlace", "Area"},
        )
        self.assertEqual(feature["properties"]["ProducerCountry"], "BR")
        self.assertEqual(feature["properties"]["ProducerName"], "Fazendeiro Teste")
        self.assertEqual(feature["properties"]["ProductionPlace"], "Fazenda Alpha - Talhão 01")
        self.assertGreater(feature["properties"]["Area"], 0)
        # Single-part MultiPolygon cleanly unwrapped to Polygon.
        self.assertEqual(feature["geometry"]["type"], "Polygon")
        # Every coordinate literal must contain >= 6 decimal digits (e.g. -55.500000, -11.860000).
        lon_lat_literals = re.findall(r"-?\d+\.\d+", raw_text.split('"geometry"')[1])
        self.assertGreaterEqual(len(lon_lat_literals), 10)
        for literal in lon_lat_literals:
            decimals = literal.split(".")[1]
            self.assertGreaterEqual(len(decimals), 6, f"Expected >= 6 decimals in {literal}")

    def test_rejects_linestring_and_point_over_four_hectares_and_allows_small_point(self):
        line = LineString((-55.5, -11.86), (-55.49, -11.87), srid=4326)
        line_res = validate_and_normalize_traces_geometry(line)
        self.assertFalse(line_res.is_valid)
        self.assertTrue(any("LineString" in err for err in line_res.errors))

        pt = Point(-55.5, -11.86, srid=4326)
        big_pt_res = validate_and_normalize_traces_geometry(pt, area_ha=Decimal("4.50"))
        self.assertFalse(big_pt_res.is_valid)
        self.assertTrue(any("4 ha" in err for err in big_pt_res.errors))

        small_pt_res = validate_and_normalize_traces_geometry(pt, area_ha=Decimal("3.20"))
        self.assertTrue(small_pt_res.is_valid)
        self.assertEqual(small_pt_res.geometry_type, "Point")

    def test_rejects_self_intersecting_polygon(self):
        bowtie = {
            "type": "Polygon",
            "coordinates": [
                [
                    [-55.50, -11.86],
                    [-55.49, -11.87],
                    [-55.49, -11.86],
                    [-55.50, -11.87],
                    [-55.50, -11.86],
                ]
            ],
        }
        res = validate_and_normalize_traces_geometry(bowtie)
        self.assertFalse(res.is_valid)
        self.assertTrue(res.errors)

    def test_auto_closes_unclosed_polygon_ring_with_warning(self):
        unclosed = {
            "type": "Polygon",
            "coordinates": [
                [
                    [-55.50, -11.86],
                    [-55.49, -11.86],
                    [-55.49, -11.87],
                    [-55.50, -11.87],
                ]
            ],
        }
        res = validate_and_normalize_traces_geometry(unclosed)
        self.assertTrue(res.is_valid)
        ring = res.geometry["coordinates"][0]
        self.assertEqual(ring[0], ring[-1])
        self.assertTrue(any("fechado automaticamente" in w for w in res.warnings))

    def test_dds_summary_rolls_up_compliance_eudr_alerts_missing_car_and_contract_info(self):
        farm_clean = self._make_farm(name="Fazenda Clean", participant=self.participant)
        farm_empty = self._make_farm(name="Fazenda Sem Talhão", car_code="")

        plot_blocked = FieldPlot.objects.create(
            created_by=self.user,
            farm_property=farm_clean,
            name="Talhão Alerta",
            geom=MultiPolygon(self.valid_poly, srid=4326),
        )
        ComplianceCheck.objects.create(
            field_plot=plot_blocked,
            checked_by=self.user,
            origin=ComplianceCheck.Origin.MANUAL,
            checked_geom=plot_blocked.geom,
            status=ComplianceCheck.Status.BLOCKED,
            prodes_overlap_ha=Decimal("12.5000"),
        )
        PlotLandUseHistory.objects.create(
            field_plot=plot_blocked,
            year=2024,
            total_area_ha=plot_blocked.area_ha,
            native_veg_pct_2020=Decimal("45.00"),
            post_2020_native_veg_loss_pct=Decimal("8.50"),
            eudr_conversion_alert=True,
        )

        contract_meta = {
            "contract_number": "CCV-2026-001",
            "trading_name": "Exportadora Teste",
            "crop_year": "2025/2026",
            "contracted_kg": 600000,
        }
        summary = build_dds_summary(
            [farm_clean, farm_empty],
            scope_type="trading_contract",
            reference_label="CCV-2026-001",
            contract_info=contract_meta,
        )

        self.assertEqual(summary["commodity"]["hs_code"], EUDR_COMMODITY_SOYBEAN_HS)
        self.assertEqual(summary["cutoff_date"], "2020-12-31")
        self.assertEqual(summary["contract"]["contract_number"], "CCV-2026-001")
        self.assertEqual(summary["totals"]["farm_count"], 2)
        self.assertEqual(summary["totals"]["plot_count"], 1)
        self.assertEqual(summary["totals"]["exported_feature_count"], 1)
        self.assertEqual(summary["totals"]["compliance_counts"]["blocked"], 1)
        self.assertEqual(summary["totals"]["eudr_post_2020_alert_count"], 1)
        self.assertTrue(summary["ready_for_traces_upload"])

        joined_warnings = " ".join(summary["warnings"])
        self.assertIn("sem código CAR", joined_warnings)
        self.assertIn("não possui talhões mapeados", joined_warnings)
        self.assertIn("bloqueado", joined_warnings)
        self.assertIn("pós-2020", joined_warnings)
