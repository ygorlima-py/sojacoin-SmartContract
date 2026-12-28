"""Integration tests for `farms.py` and `plots.py` application services on PostGIS."""

from decimal import Decimal
import json
from pathlib import Path
import tempfile

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404
from django.test import TestCase, override_settings

from companies.models import Company, CompanyMembership, MembershipRole
from geomonitoring.exceptions import FarmPropertyError, FieldPlotError
from geomonitoring.models import FarmProperty, FieldPlot
from geomonitoring.services import (
    create_farm_property,
    create_field_plots_from_geojson,
    delete_farm_property,
    delete_field_plot,
    import_field_plots_from_file,
    set_plot_monitoring_active,
    update_farm_property,
    update_field_plot,
)
from geomonitoring.types import FarmPropertyInput
from participants.models import Participant

User = get_user_model()

RING_A = [
    [-55.5000, -11.8000],
    [-55.4900, -11.8000],
    [-55.4900, -11.8100],
    [-55.5000, -11.8100],
    [-55.5000, -11.8000],
]
RING_B = [
    [-55.4800, -11.8000],
    [-55.4750, -11.8000],
    [-55.4750, -11.8050],
    [-55.4800, -11.8050],
    [-55.4800, -11.8000],
]
RING_LARGE = [
    [-55.5200, -11.8000],
    [-55.5000, -11.8000],
    [-55.5000, -11.8200],
    [-55.5200, -11.8200],
    [-55.5200, -11.8000],
]


def _geojson_bytes(features: list[dict]) -> bytes:
    return json.dumps({"type": "FeatureCollection", "features": features}).encode("utf-8")


class FarmPropertyServiceTests(TestCase):
    """Covers creation, updates, deletion, coordinates, and isolation for `farms.py`."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.system_granter = User.objects.create_user(username="granter", password="secret")
        cls.standalone_user = User.objects.create_user(username="avulso", password="secret")
        cls.other_user = User.objects.create_user(username="outro", password="secret")
        cls.admin_a = User.objects.create_user(username="admin_farm_a", password="secret")
        cls.reg_a = User.objects.create_user(username="reg_farm_a", password="secret")
        cls.auditor_a = User.objects.create_user(username="auditor_farm_a", password="secret")

        cls.company_a = Company.objects.create(legal_name="Fazendas Alpha", cnpj="44444444000194")
        cls.company_b = Company.objects.create(legal_name="Fazendas Beta", cnpj="55555555000195")

        m_admin = CompanyMembership.objects.create(company=cls.company_a, user=cls.admin_a)
        MembershipRole.objects.create(
            membership=m_admin,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=cls.system_granter,
        )
        m_reg = CompanyMembership.objects.create(
            company=cls.company_a,
            user=cls.reg_a,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
        )
        MembershipRole.objects.create(
            membership=m_reg,
            role=MembershipRole.Role.REGISTRATION,
            granted_by=cls.system_granter,
        )
        m_aud = CompanyMembership.objects.create(
            company=cls.company_a,
            user=cls.auditor_a,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
        )
        MembershipRole.objects.create(
            membership=m_aud,
            role=MembershipRole.Role.RECEIVING,
            granted_by=cls.system_granter,
        )

        cls.participant_a = Participant.objects.create(
            company=cls.company_a,
            name="Produtor Alpha",
            wallet_address="0x1111111111111111111111111111111111111111",
            created_by=cls.admin_a,
        )
        cls.participant_a2 = Participant.objects.create(
            company=cls.company_a,
            name="Produtor Alpha 2",
            wallet_address="0x2222222222222222222222222222222222222222",
            created_by=cls.admin_a,
        )
        cls.participant_b = Participant.objects.create(
            company=cls.company_b,
            name="Produtor Beta",
            wallet_address="0x3333333333333333333333333333333333333333",
            created_by=cls.system_granter,
        )

    def test_create_and_update_standalone_farm_normalizes_fields_and_coordinates(self) -> None:
        farm = create_farm_property(
            self.standalone_user,
            FarmPropertyInput(
                name="  Fazenda Boa Esperança  ",
                producer_name=" Carlos Mendes ",
                state_registration=" 13.999.111-0 ",
                car_code="mt-5107909-999",
                car_status=FarmProperty.CarStatus.ACTIVE,
                municipality="Sorriso",
                state_uf="mt",
                latitude=-12.5425,
                longitude=-55.7211,
            ),
        )
        self.assertEqual(farm.created_by, self.standalone_user)
        self.assertIsNone(farm.company)
        self.assertIsNone(farm.participant)
        self.assertEqual(farm.producer_name, "Carlos Mendes")
        self.assertEqual(farm.state_uf, "MT")
        self.assertEqual(farm.car_code, "MT-5107909-999")
        self.assertIsNotNone(farm.location)
        self.assertAlmostEqual(farm.location.y, -12.5425, places=4)
        self.assertAlmostEqual(farm.location.x, -55.7211, places=4)

        updated = update_farm_property(
            self.standalone_user,
            farm,
            FarmPropertyInput(
                name="Fazenda Boa Esperança II",
                producer_name="Carlos Mendes",
                state_uf="go",
                latitude=None,
                longitude=None,
            ),
        )
        self.assertEqual(updated.name, "Fazenda Boa Esperança II")
        self.assertEqual(updated.state_uf, "GO")
        self.assertIsNone(updated.location)

        with self.assertRaises(PermissionDenied):
            update_farm_property(
                self.other_user,
                farm,
                FarmPropertyInput(name="Invasão"),
            )

    def test_create_erp_farm_validates_role_participant_and_coordinates(self) -> None:
        farm = create_farm_property(
            self.reg_a,
            FarmPropertyInput(name="Fazenda Coop Alpha", state_uf="MT"),
            company_id=self.company_a.pk,
            participant=self.participant_a,
        )
        self.assertEqual(farm.company, self.company_a)
        self.assertEqual(farm.participant, self.participant_a)

        # Update participant within same company succeeds; cross-company is blocked
        updated = update_farm_property(
            self.admin_a,
            farm,
            FarmPropertyInput(name="Fazenda Coop Alpha", state_uf="MT"),
            participant=self.participant_a2,
        )
        self.assertEqual(updated.participant, self.participant_a2)

        with self.assertRaises(PermissionDenied):
            update_farm_property(
                self.admin_a,
                farm,
                FarmPropertyInput(name="Fazenda Coop Alpha"),
                participant=self.participant_b,
            )

        # Member restricted to SELECTED_UNITS with no assigned units cannot create in company without unit
        m_restricted = self.auditor_a.company_memberships.get(company=self.company_a)
        m_restricted.visibility_scope = CompanyMembership.VisibilityScope.SELECTED_UNITS
        m_restricted.save(update_fields=["visibility_scope"])
        with self.assertRaises(FarmPropertyError):
            create_farm_property(
                self.auditor_a,
                FarmPropertyInput(name="Sem Filial Atribuida"),
                company_id=self.company_a.pk,
            )
        m_restricted.visibility_scope = CompanyMembership.VisibilityScope.OWN_RECORDS
        m_restricted.save(update_fields=["visibility_scope"])

        with self.assertRaises(Http404):
            create_farm_property(
                self.standalone_user,
                FarmPropertyInput(name="Fora da Empresa"),
                company_id=self.company_a.pk,
            )

        with self.assertRaises(FarmPropertyError) as ctx_coord:
            create_farm_property(
                self.standalone_user,
                FarmPropertyInput(name="Coordenada Incompleta", latitude=-12.5, longitude=None),
            )
        self.assertEqual(ctx_coord.exception.code, "incomplete_coordinates")

        with self.assertRaises(FarmPropertyError) as ctx_range:
            create_farm_property(
                self.standalone_user,
                FarmPropertyInput(name="Coordenada Inválida", latitude=-95.0, longitude=-55.0),
            )
        self.assertEqual(ctx_range.exception.code, "coordinates_out_of_range")

    def test_delete_farm_protects_linked_plots_per_mode(self) -> None:
        standalone_farm = create_farm_property(
            self.standalone_user,
            FarmPropertyInput(name="Fazenda Avulsa Delete", producer_name="João"),
        )
        plot_res = create_field_plots_from_geojson(
            self.standalone_user,
            {"type": "Polygon", "coordinates": [RING_A]},
            farm_property=standalone_farm,
            custom_name="Talhao Detach",
        )
        plot = plot_res.plots[0]

        with self.assertRaises(FarmPropertyError) as ctx_has:
            delete_farm_property(self.standalone_user, standalone_farm, unlink_plots=False)
        self.assertEqual(ctx_has.exception.code, "farm_has_plots")

        # Standalone farm can detach linked plots before deletion
        deleted = delete_farm_property(self.standalone_user, standalone_farm, unlink_plots=True)
        self.assertEqual(deleted.unlinked_plot_count, 1)
        plot.refresh_from_db()
        self.assertIsNone(plot.farm_property)

        # ERP farm refuses to leave plots orphaned without a farm
        erp_farm = create_farm_property(
            self.admin_a,
            FarmPropertyInput(name="Fazenda ERP Delete"),
            company_id=self.company_a.pk,
        )
        erp_plot = create_field_plots_from_geojson(
            self.admin_a,
            {"type": "Polygon", "coordinates": [RING_A]},
            farm_property=erp_farm,
            company_id=self.company_a.pk,
            custom_name="Talhao ERP",
        ).plots[0]
        with self.assertRaises(FarmPropertyError) as ctx_orphan:
            delete_farm_property(self.admin_a, erp_farm, unlink_plots=True)
        self.assertEqual(ctx_orphan.exception.code, "cannot_orphan_erp_plots")

        # Deleting the ERP plot first allows deleting the empty ERP farm
        delete_field_plot(self.admin_a, erp_plot)
        erp_deleted = delete_farm_property(self.admin_a, erp_farm)
        self.assertEqual(erp_deleted.unlinked_plot_count, 0)
        self.assertFalse(FarmProperty.objects.filter(pk=erp_farm.pk).exists())


class FieldPlotServiceTests(TestCase):
    """Covers file import (single/batch), drawn GeoJSON, updates, NDVI toggle, and deletion."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.system_granter = User.objects.create_user(username="plot_granter", password="secret")
        cls.standalone_user = User.objects.create_user(username="plot_avulso", password="secret")
        cls.other_user = User.objects.create_user(username="plot_outro", password="secret")
        cls.reg_a = User.objects.create_user(username="plot_reg_a", password="secret")
        cls.auditor_a = User.objects.create_user(username="plot_aud_a", password="secret")

        cls.company_a = Company.objects.create(legal_name="Talhoes Alpha", cnpj="66666666000196")
        cls.company_b = Company.objects.create(legal_name="Talhoes Beta", cnpj="77777777000197")

        m_reg = CompanyMembership.objects.create(
            company=cls.company_a,
            user=cls.reg_a,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
        )
        MembershipRole.objects.create(
            membership=m_reg,
            role=MembershipRole.Role.REGISTRATION,
            granted_by=cls.system_granter,
        )
        m_aud = CompanyMembership.objects.create(
            company=cls.company_a,
            user=cls.auditor_a,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
        )
        MembershipRole.objects.create(
            membership=m_aud,
            role=MembershipRole.Role.RECEIVING,
            granted_by=cls.system_granter,
        )

        cls.standalone_farm = create_farm_property(
            cls.standalone_user,
            FarmPropertyInput(name="Fazenda Avulsa Plots", producer_name="Marcos"),
        )
        cls.erp_farm_a1 = create_farm_property(
            cls.reg_a,
            FarmPropertyInput(name="Fazenda ERP 1"),
            company_id=cls.company_a.pk,
        )
        cls.erp_farm_a2 = create_farm_property(
            cls.reg_a,
            FarmPropertyInput(name="Fazenda ERP 2"),
            company_id=cls.company_a.pk,
        )
        cls.erp_farm_b = FarmProperty.objects.create(
            created_by=cls.system_granter,
            company=cls.company_b,
            name="Fazenda Beta",
        )

    def test_import_batch_geojson_stores_single_source_file_and_creates_multiple_plots(self) -> None:
        raw = _geojson_bytes(
            [
                {
                    "type": "Feature",
                    "properties": {"name": "Pivo Leste"},
                    "geometry": {"type": "Polygon", "coordinates": [RING_A]},
                },
                {
                    "type": "Feature",
                    "properties": {},
                    "geometry": {"type": "Polygon", "coordinates": [RING_B]},
                },
            ]
        )
        upload = SimpleUploadedFile("talhoes.geojson", raw, content_type="application/geo+json")

        with tempfile.TemporaryDirectory() as media_tmp:
            with override_settings(MEDIA_ROOT=media_tmp):
                result = import_field_plots_from_file(
                    self.standalone_user,
                    upload,
                    farm_property=self.standalone_farm,
                    custom_name="Bloco Sul",
                )

                self.assertEqual(result.created_count, 2)
                self.assertTrue(result.is_batch)
                self.assertEqual(result.source_format, FieldPlot.SourceFormat.GEOJSON)
                plot_1, plot_2 = result.plots
                self.assertEqual(plot_1.name, "Pivo Leste")
                self.assertEqual(plot_2.name, "Bloco Sul 2")
                self.assertEqual(plot_1.source_file.name, plot_2.source_file.name)
                self.assertTrue(Path(media_tmp, plot_1.source_file.name).exists())
                self.assertEqual(result.total_area_ha, plot_1.area_ha + plot_2.area_ha)

    def test_import_rejects_mismatched_plot_names_and_enforces_erp_farm_rules(self) -> None:
        raw = _geojson_bytes(
            [
                {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": [RING_A]}},
                {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": [RING_B]}},
            ]
        )
        with tempfile.TemporaryDirectory() as media_tmp:
            with override_settings(MEDIA_ROOT=media_tmp):
                with self.assertRaises(FieldPlotError) as ctx_mismatch:
                    import_field_plots_from_file(
                        self.reg_a,
                        SimpleUploadedFile("lote.geojson", raw),
                        farm_property=self.erp_farm_a1,
                        company_id=self.company_a.pk,
                        plot_names=["Apenas Um Nome"],
                    )
                self.assertEqual(ctx_mismatch.exception.code, "plot_names_count_mismatch")

                # Loose plot without farm is blocked in ERP mode
                with self.assertRaises(PermissionDenied):
                    import_field_plots_from_file(
                        self.reg_a,
                        SimpleUploadedFile("lote.geojson", raw),
                        farm_property=None,
                        company_id=self.company_a.pk,
                    )

                # Creator-only user cannot create plots in another user's farm
                with self.assertRaises(PermissionDenied):
                    import_field_plots_from_file(
                        self.auditor_a,
                        SimpleUploadedFile("lote.geojson", raw),
                        farm_property=self.erp_farm_a1,
                        company_id=self.company_a.pk,
                    )

    def test_create_drawn_plot_update_geometry_farm_transfer_and_toggle_ndvi(self) -> None:
        res = create_field_plots_from_geojson(
            self.reg_a,
            {"type": "Polygon", "coordinates": [RING_A]},
            farm_property=self.erp_farm_a1,
            company_id=self.company_a.pk,
            custom_name="Talhao Desenhado",
        )
        plot = res.plots[0]
        initial_area = plot.area_ha
        self.assertEqual(plot.source_format, FieldPlot.SourceFormat.DRAWN)
        self.assertFalse(bool(plot.source_file))

        # Cannot move ERP plot to another company's farm
        with self.assertRaises(PermissionDenied):
            update_field_plot(self.reg_a, plot, farm_property=self.erp_farm_b)

        # Cannot overwrite single plot with batch multi-feature GeoJSON
        with self.assertRaises(FieldPlotError) as ctx_multi:
            update_field_plot(
                self.reg_a,
                plot,
                geojson_payload=_geojson_bytes(
                    [
                        {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": [RING_A]}},
                        {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": [RING_B]}},
                    ]
                ),
            )
        self.assertEqual(ctx_multi.exception.code, "multiple_geometries_not_allowed")

        # Valid update: new larger geometry + transfer to another farm inside company_a
        updated = update_field_plot(
            self.reg_a,
            plot,
            name="Talhao Ampliado",
            farm_property=self.erp_farm_a2,
            geojson_payload={"type": "Polygon", "coordinates": [RING_LARGE]},
        )
        updated.refresh_from_db()
        self.assertEqual(updated.name, "Talhao Ampliado")
        self.assertEqual(updated.farm_property, self.erp_farm_a2)
        self.assertGreater(updated.area_ha, initial_area * Decimal("2"))

        paused = set_plot_monitoring_active(self.reg_a, updated, active=False)
        self.assertFalse(paused.is_monitoring_active)

        with self.assertRaises(Http404):
            delete_field_plot(self.other_user, updated)
        with self.assertRaises(PermissionDenied):
            delete_field_plot(self.auditor_a, updated)

        expected_pk = updated.pk
        deleted_pk = delete_field_plot(self.reg_a, updated)
        self.assertEqual(deleted_pk, expected_pk)
        self.assertIsNone(updated.pk)
        self.assertFalse(FieldPlot.objects.filter(pk=deleted_pk).exists())

    def test_auto_compliance_runs_on_plot_create_and_geometry_update(self) -> None:
        from django.contrib.gis.geos import Polygon as GeosPolygon

        from geomonitoring.models import ComplianceCheck, ReferenceGeoLayerPolygon
        from geomonitoring.utils.geometry import normalize_to_multipolygon

        ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
            external_id="AUTO-TAD-1",
            name="Embargo Auto Check",
            state_uf="MT",
            geom=normalize_to_multipolygon(
                GeosPolygon(
                    (
                        (-55.5000, -11.8000),
                        (-55.4950, -11.8000),
                        (-55.4950, -11.8100),
                        (-55.5000, -11.8100),
                        (-55.5000, -11.8000),
                    ),
                    srid=4326,
                )
            ),
        )

        # Creation automatically triggers PLOT_SAVE compliance checks
        batch_res = create_field_plots_from_geojson(
            self.reg_a,
            {
                "type": "FeatureCollection",
                "features": [
                    {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": [RING_A]}},
                    {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": [RING_B]}},
                ],
            },
            farm_property=self.erp_farm_a1,
            company_id=self.company_a.pk,
            custom_name="Talhao Auto",
        )
        self.assertEqual(len(batch_res.compliance_checks), 2)
        self.assertEqual(batch_res.blocked_count, 1)
        self.assertEqual(batch_res.clean_count, 1)
        self.assertEqual(batch_res.warning_count, 0)
        self.assertTrue(
            all(chk.origin == ComplianceCheck.Origin.PLOT_SAVE for chk in batch_res.compliance_checks)
        )

        clean_plot = batch_res.plots[1]
        self.assertEqual(clean_plot.compliance_checks.count(), 1)
        self.assertEqual(clean_plot.compliance_checks.first().status, ComplianceCheck.Status.CLEAN)

        # Updating metadata only on already-checked plot keeps existing check count
        update_field_plot(self.reg_a, clean_plot, name="Talhao Auto Renomeado")
        self.assertEqual(clean_plot.compliance_checks.count(), 1)

        # Redrawing geometry onto blocked area creates a new PLOT_SAVE check detecting the block
        update_field_plot(
            self.reg_a,
            clean_plot,
            geojson_payload={"type": "Polygon", "coordinates": [RING_A]},
        )
        self.assertEqual(clean_plot.compliance_checks.count(), 2)
        latest = clean_plot.compliance_checks.order_by("-created_at", "-pk").first()
        self.assertIsNotNone(latest)
        self.assertEqual(latest.origin, ComplianceCheck.Origin.PLOT_SAVE)
        self.assertEqual(latest.status, ComplianceCheck.Status.BLOCKED)
