"""PostGIS integration and edge-case tests for `services/compliance.py`."""

from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Polygon
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.test import TestCase, override_settings

from companies.models import Company, CompanyMembership, MembershipRole
from geomonitoring.models import (
    ComplianceCheck,
    FarmProperty,
    FieldPlot,
    ReferenceGeoLayerPolygon,
)
from geomonitoring.services.compliance import (
    build_compliance_overlaps_geojson,
    check_polygon_compliance,
    run_plot_compliance_check,
)
from geomonitoring.utils.geometry import normalize_to_multipolygon

User = get_user_model()


def _box(min_lon: float, min_lat: float, max_lon: float, max_lat: float) -> Polygon:
    return Polygon(
        (
            (min_lon, min_lat),
            (max_lon, min_lat),
            (max_lon, max_lat),
            (min_lon, max_lat),
            (min_lon, min_lat),
        ),
        srid=4326,
    )


class ComplianceServiceTests(TestCase):
    """Verify PostGIS intersections, union deduplication, tolerance, severities, and auth."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.granter = User.objects.create_user(username="comp_granter", password="secret")
        cls.standalone_owner = User.objects.create_user(username="comp_owner", password="secret")
        cls.other_user = User.objects.create_user(username="comp_other", password="secret")
        cls.auditor_user = User.objects.create_user(username="comp_auditor", password="secret")
        cls.outsider_user = User.objects.create_user(username="comp_outsider", password="secret")

        cls.company = Company.objects.create(legal_name="Compliance Agro", cnpj="12121212000112")
        m_aud = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.auditor_user,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
        )
        MembershipRole.objects.create(
            membership=m_aud,
            role=MembershipRole.Role.RECEIVING,
            granted_by=cls.granter,
        )

        # Base plot: 0.01 x 0.01 deg (~121 ha) in Mato Grosso
        cls.plot_geom = normalize_to_multipolygon(_box(-55.5000, -11.8100, -55.4900, -11.8000))
        cls.standalone_plot = FieldPlot.objects.create(
            created_by=cls.standalone_owner,
            name="Talhão Limpo",
            geom=cls.plot_geom,
        )
        cls.erp_farm = FarmProperty.objects.create(
            created_by=cls.granter,
            company=cls.company,
            name="Fazenda Compliance",
        )
        cls.erp_plot = FieldPlot.objects.create(
            created_by=cls.granter,
            farm_property=cls.erp_farm,
            name="Talhão ERP",
            geom=cls.plot_geom,
        )

    def test_clean_when_empty_and_ignores_border_touches_and_inactive_polygons(self) -> None:
        # 1. Adjacent polygon sharing exact eastern border (-55.4900) has 0 overlap area
        ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
            external_id="TAD-BORDER-TOUCH",
            name="Vizinho sem sobreposição",
            state_uf="MT",
            geom=normalize_to_multipolygon(_box(-55.4900, -11.8100, -55.4800, -11.8000)),
            is_active=True,
        )
        # 2. Overlapping polygon that was deactivated (desembargado)
        ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
            external_id="TAD-INACTIVE",
            name="Desembargado",
            state_uf="MT",
            geom=normalize_to_multipolygon(_box(-55.5000, -11.8100, -55.4900, -11.8000)),
            is_active=False,
        )
        # 3. Valid CAR covering the farm plot (should remain CLEAN)
        ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.CAR,
            external_id="MT-5107909-CAR1",
            name="Imóvel Regular",
            state_uf="MT",
            geom=normalize_to_multipolygon(_box(-55.5050, -11.8150, -55.4850, -11.7950)),
            is_active=True,
        )

        result = run_plot_compliance_check(self.standalone_owner, self.standalone_plot)
        self.assertEqual(result.status, ComplianceCheck.Status.CLEAN)
        self.assertTrue(result.is_clean)
        self.assertEqual(result.ibama_overlap_ha, Decimal("0.0000"))
        self.assertEqual(result.car_overlap_ha, result.checked_area_ha)
        self.assertEqual(len(result.hits), 1)
        self.assertEqual(result.hits[0].external_id, "MT-5107909-CAR1")
        self.assertIsNotNone(result.compliance_check)
        self.assertEqual(result.compliance_check.origin, ComplianceCheck.Origin.MANUAL)

    def test_deduplicates_overlapping_reference_polygons_in_same_layer(self) -> None:
        # Two IBAMA embargoes covering the EXACT SAME western half of the plot (~60 ha each)
        western_half = normalize_to_multipolygon(_box(-55.5000, -11.8100, -55.4950, -11.8000))
        ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
            external_id="TAD-DUP-1",
            name="Embargo 1",
            state_uf="MT",
            reference_date=date(2024, 1, 15),
            geom=western_half,
        )
        ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
            external_id="TAD-DUP-2",
            name="Embargo 2 (mesma área)",
            state_uf="MT",
            geom=western_half,
        )

        result = run_plot_compliance_check(self.standalone_owner, self.standalone_plot)
        self.assertEqual(result.status, ComplianceCheck.Status.BLOCKED)
        self.assertEqual(len(result.hits), 2)
        summed_individual_hits = sum(hit.overlap_ha for hit in result.hits)
        # Union deduplication ensures total overlap is ~half of plot (~60 ha), strictly < 2x sum (~120 ha)
        self.assertLess(result.ibama_overlap_ha, summed_individual_hits)
        self.assertLess(result.ibama_overlap_ha, result.checked_area_ha)

    def test_prodes_warning_vs_configurable_blocking_and_funai_icmbio_block(self) -> None:
        prodes_ref = ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.PRODES,
            external_id="PRODES-1",
            name="d2024",
            state_uf="MT",
            geom=normalize_to_multipolygon(_box(-55.5000, -11.8100, -55.4970, -11.8000)),
        )

        warn_res = run_plot_compliance_check(self.standalone_owner, self.standalone_plot)
        self.assertEqual(warn_res.status, ComplianceCheck.Status.WARNING)
        self.assertGreater(warn_res.prodes_overlap_ha, Decimal("0.0000"))

        with override_settings(GEOMONITORING_PRODES_BLOCKS_COMPLIANCE=True):
            block_prodes = run_plot_compliance_check(self.standalone_owner, self.standalone_plot, save=False)
            self.assertEqual(block_prodes.status, ComplianceCheck.Status.BLOCKED)
            self.assertIsNone(block_prodes.compliance_check)

        prodes_ref.delete()

        # FUNAI Indigenous Land blocks
        funai_ref = ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.INDIGENOUS_LAND,
            external_id="TI-100",
            name="TI Teste",
            state_uf="MT",
            geom=normalize_to_multipolygon(_box(-55.5000, -11.8100, -55.4980, -11.8000)),
        )
        ti_res = run_plot_compliance_check(self.standalone_owner, self.standalone_plot, save=False)
        self.assertEqual(ti_res.status, ComplianceCheck.Status.BLOCKED)
        self.assertGreater(ti_res.indigenous_overlap_ha, Decimal("0.0000"))
        funai_ref.delete()

        # ICMBio Conservation Unit blocks
        ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.CONSERVATION_UNIT,
            external_id="UC-100",
            name="PARNA Teste",
            state_uf="MT",
            geom=normalize_to_multipolygon(_box(-55.5000, -11.8100, -55.4980, -11.8000)),
        )
        uc_res = run_plot_compliance_check(self.standalone_owner, self.standalone_plot, save=False)
        self.assertEqual(uc_res.status, ComplianceCheck.Status.BLOCKED)
        self.assertGreater(uc_res.conservation_overlap_ha, Decimal("0.0000"))

    def test_authorization_and_public_landing_unlinked_check(self) -> None:
        # Auditor in ERP can inspect/run check on company plot; outsider gets 404
        aud_res = run_plot_compliance_check(self.auditor_user, self.erp_plot)
        self.assertEqual(aud_res.status, ComplianceCheck.Status.CLEAN)

        with self.assertRaises(Http404):
            run_plot_compliance_check(self.outsider_user, self.erp_plot)

        with self.assertRaises(PermissionDenied):
            run_plot_compliance_check(self.other_user, self.standalone_plot)

        # Public landing check with no user or plot persists safely
        pub_res = check_polygon_compliance(
            self.plot_geom,
            actor=None,
            field_plot=None,
            origin=ComplianceCheck.Origin.LANDING_PUBLIC,
        )
        self.assertIsNotNone(pub_res.compliance_check)
        self.assertIsNone(pub_res.compliance_check.field_plot)
        self.assertIsNone(pub_res.compliance_check.checked_by)
        self.assertEqual(pub_res.compliance_check.origin, ComplianceCheck.Origin.LANDING_PUBLIC)

    def test_build_compliance_overlaps_geojson_clips_polygons_by_severity(self) -> None:
        empty_fc = build_compliance_overlaps_geojson(self.erp_plot, None)
        self.assertEqual(empty_fc, {"type": "FeatureCollection", "features": []})

        ibama_ref = ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
            external_id="TAD-MAP-1",
            name="Embargo Mapa",
            state_uf="MT",
            geom=normalize_to_multipolygon(_box(-55.5020, -11.8120, -55.4950, -11.7980)),
        )
        prodes_ref = ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.PRODES,
            external_id="PRODES-MAP-1",
            name="Desmate PRODES",
            state_uf="MT",
            geom=normalize_to_multipolygon(_box(-55.4940, -11.8100, -55.4900, -11.8000)),
        )
        car_ref = ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.CAR,
            external_id="MT-CAR-1",
            name="Imovel CAR",
            state_uf="MT",
            geom=normalize_to_multipolygon(_box(-55.5000, -11.8100, -55.4900, -11.8000)),
        )

        result = run_plot_compliance_check(self.auditor_user, self.erp_plot)
        overlaps_fc = build_compliance_overlaps_geojson(self.erp_plot, result.compliance_check)
        self.assertEqual(overlaps_fc["type"], "FeatureCollection")
        self.assertEqual(len(overlaps_fc["features"]), 3)

        by_ext_id = {feat["properties"]["external_id"]: feat for feat in overlaps_fc["features"]}
        self.assertEqual(by_ext_id["TAD-MAP-1"]["properties"]["severity"], "blocked")
        self.assertEqual(by_ext_id["PRODES-MAP-1"]["properties"]["severity"], "warning")
        self.assertEqual(by_ext_id["MT-CAR-1"]["properties"]["severity"], "info")
        self.assertIn(by_ext_id["TAD-MAP-1"]["geometry"]["type"], ("Polygon", "MultiPolygon"))
        self.assertGreater(Decimal(by_ext_id["TAD-MAP-1"]["properties"]["overlap_ha"]), Decimal("0"))

        # Gracefully returns empty list if source reference polygon was later removed
        ibama_ref.delete()
        prodes_ref.delete()
        car_ref.delete()
        deleted_refs_fc = build_compliance_overlaps_geojson(self.erp_plot, result.compliance_check)
        self.assertEqual(deleted_refs_fc["features"], [])
