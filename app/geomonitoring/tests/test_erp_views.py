"""End-to-end tests for ERP geomonitoring views, forms, templates, and permissions."""

import json
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from companies.models import Company, CompanyMembership, MembershipRole
from geomonitoring.models import (
    ComplianceCheck,
    FarmProperty,
    FieldPlot,
    ReferenceGeoLayerPolygon,
)
from geomonitoring.services import create_farm_property, create_field_plots_from_geojson
from geomonitoring.types import FarmPropertyInput
from geomonitoring.utils.geometry import normalize_to_multipolygon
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


def _geojson_bytes(features: list[dict]) -> bytes:
    return json.dumps({"type": "FeatureCollection", "features": features}).encode("utf-8")


class ErpGeomonitoringViewsTests(TestCase):
    """Covers ERP dashboard, farm CRUD, plot upload/draw/edit/download, and tenant isolation."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.granter = User.objects.create_user(username="ui_granter", password="secret")
        cls.reg_user = User.objects.create_user(username="ui_reg", password="secret")
        cls.auditor_user = User.objects.create_user(username="ui_auditor", password="secret")
        cls.outsider_user = User.objects.create_user(username="ui_outsider", password="secret")

        cls.company_a = Company.objects.create(legal_name="Cooperativa Alpha", cnpj="88888888000198")
        cls.company_b = Company.objects.create(legal_name="Cooperativa Beta", cnpj="99999999000199")

        m_reg = CompanyMembership.objects.create(
            company=cls.company_a,
            user=cls.reg_user,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
        )
        MembershipRole.objects.create(
            membership=m_reg,
            role=MembershipRole.Role.REGISTRATION,
            granted_by=cls.granter,
        )
        m_aud = CompanyMembership.objects.create(
            company=cls.company_a,
            user=cls.auditor_user,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
        )
        MembershipRole.objects.create(
            membership=m_aud,
            role=MembershipRole.Role.RECEIVING,
            granted_by=cls.granter,
        )
        m_out = CompanyMembership.objects.create(company=cls.company_b, user=cls.outsider_user)
        MembershipRole.objects.create(
            membership=m_out,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=cls.granter,
        )

        cls.participant_a = Participant.objects.create(
            company=cls.company_a,
            name="Produtor Josué",
            wallet_address="0x4444444444444444444444444444444444444444",
            created_by=cls.reg_user,
        )

        cls.farm_a = create_farm_property(
            cls.reg_user,
            FarmPropertyInput(
                name="Fazenda Primavera",
                state_uf="MT",
                municipality="Sinop",
                car_code="MT-5107909-123",
            ),
            company_id=cls.company_a.pk,
            participant=cls.participant_a,
        )
        cls.plot_a = create_field_plots_from_geojson(
            cls.reg_user,
            {"type": "Polygon", "coordinates": [RING_A]},
            farm_property=cls.farm_a,
            company_id=cls.company_a.pk,
            custom_name="Talhão Pivô 01",
        ).plots[0]

    def test_dashboard_allows_auditor_read_filters_and_blocks_outsider(self) -> None:
        url = reverse("geomonitoring:erp_dashboard", kwargs={"company_id": self.company_a.pk})

        self.client.force_login(self.outsider_user)
        self.assertEqual(self.client.get(url).status_code, 404)

        self.client.force_login(self.auditor_user)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Fazenda Primavera")
        self.assertContains(resp, "Fazendas e Talhões")
        self.assertContains(resp, "Sinop / MT")
        self.assertContains(resp, "MT-5107909-123")
        self.assertNotContains(resp, "data-geo-display-map")
        # Geomonitoring is open to any active member without needing extra permissions
        self.assertContains(resp, "Nova fazenda")
        self.assertContains(resp, f'aria-label="Editar fazenda {self.farm_a.name}"')

        # Search and participant filtering work cleanly
        filtered = self.client.get(url, {"q": "Sinop", "participant": str(self.participant_a.pk)})
        self.assertEqual(filtered.status_code, 200)
        self.assertContains(filtered, "Fazenda Primavera")

        empty_filter = self.client.get(url, {"q": "Inexistente"})
        self.assertEqual(empty_filter.status_code, 200)
        self.assertContains(empty_filter, "Nenhuma fazenda encontrada")

    def test_sidebar_hides_erp_geomonitoring_when_no_company_context(self) -> None:
        standalone_only = User.objects.create_user(username="ui_standalone_only", password="secret")
        self.client.force_login(standalone_only)
        profile_resp = self.client.get(reverse("accounts:profile"))
        self.assertEqual(profile_resp.status_code, 200)
        self.assertNotContains(profile_resp, "/geomonitoring/")

    def test_farm_crud_views_and_participant_detail_integration(self) -> None:
        create_url = reverse("geomonitoring:erp_farm_create", kwargs={"company_id": self.company_a.pk})

        # Creator-only member without unit cannot open another member's farm; member with ALL_UNITS can create
        self.client.force_login(self.auditor_user)
        self.assertEqual(self.client.get(create_url).status_code, 200)

        self.client.force_login(self.reg_user)
        # Participant detail links to farm and offers preselected farm creation
        participant_url = reverse(
            "participants:detail",
            kwargs={"company_id": self.company_a.pk, "participant_id": self.participant_a.pk},
        )
        p_resp = self.client.get(participant_url)
        self.assertEqual(p_resp.status_code, 200)
        self.assertContains(p_resp, "Fazendas e talhões vinculados")
        self.assertContains(p_resp, f"?participant={self.participant_a.pk}")

        # Invalid coordinate half-pair returns 400 with focusable error summary
        bad_resp = self.client.post(
            create_url,
            {
                "name": "Fazenda Incompleta",
                "car_status": FarmProperty.CarStatus.NOT_INFORMED,
                "latitude": "-12.500000",
            },
        )
        self.assertEqual(bad_resp.status_code, 400)
        self.assertContains(bad_resp, "data-error-summary", status_code=400)

        # Valid farm creation
        ok_resp = self.client.post(
            create_url,
            {
                "name": "Fazenda Nova Aurora",
                "participant": str(self.participant_a.pk),
                "state_registration": "13.000.111-9",
                "car_code": "mt-5107909-nova",
                "car_status": FarmProperty.CarStatus.ACTIVE,
                "state_uf": "MT",
                "municipality": "Sorriso",
                "latitude": "-12.542500",
                "longitude": "-55.721100",
            },
        )
        created_farm = FarmProperty.objects.get(name="Fazenda Nova Aurora")
        self.assertRedirects(
            ok_resp,
            reverse(
                "geomonitoring:erp_farm_detail",
                kwargs={"company_id": self.company_a.pk, "farm_id": created_farm.pk},
            ),
        )

        # Edit farm
        edit_url = reverse(
            "geomonitoring:erp_farm_edit",
            kwargs={"company_id": self.company_a.pk, "farm_id": created_farm.pk},
        )
        edit_resp = self.client.post(
            edit_url,
            {
                "name": "Fazenda Nova Aurora II",
                "participant": str(self.participant_a.pk),
                "car_status": FarmProperty.CarStatus.PENDING,
                "state_uf": "MT",
                "municipality": "Sorriso",
            },
        )
        created_farm.refresh_from_db()
        self.assertEqual(created_farm.name, "Fazenda Nova Aurora II")
        self.assertIsNone(created_farm.location)
        self.assertEqual(edit_resp.status_code, 302)

        # Delete empty farm
        del_url = reverse(
            "geomonitoring:erp_farm_delete",
            kwargs={"company_id": self.company_a.pk, "farm_id": created_farm.pk},
        )
        del_resp = self.client.post(del_url)
        self.assertRedirects(
            del_resp,
            reverse("geomonitoring:erp_dashboard", kwargs={"company_id": self.company_a.pk}),
        )
        self.assertFalse(FarmProperty.objects.filter(pk=created_farm.pk).exists())

    def test_plot_upload_batch_draw_edit_toggle_download_and_delete_views(self) -> None:
        self.client.force_login(self.reg_user)
        create_plot_url = reverse(
            "geomonitoring:erp_plot_create",
            kwargs={"company_id": self.company_a.pk, "farm_id": self.farm_a.pk},
        )
        self.assertEqual(self.client.get(create_plot_url).status_code, 200)

        # Invalid extension upload shows 400 error summary
        bad_upload = SimpleUploadedFile("bad.csv", b"a,b\n1,2\n")
        bad_resp = self.client.post(
            create_plot_url,
            {"mode": "upload", "geo_file": bad_upload},
        )
        self.assertEqual(bad_resp.status_code, 400)
        self.assertContains(bad_resp, "data-error-summary", status_code=400)

        # Unrepairable degenerate geometry returns 400 error summary (never HTTP 500)
        degenerate_geojson = _geojson_bytes(
            [
                {
                    "type": "Feature",
                    "properties": {"name": "Degenerado"},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[
                            [-63.17, -9.25],
                            [-63.16, -9.25],
                            [-63.15, -9.25],
                            [-63.17, -9.25],
                        ]],
                    },
                }
            ]
        )
        degenerate_resp = self.client.post(
            create_plot_url,
            {"mode": "upload", "geo_file": SimpleUploadedFile("degenerate.geojson", degenerate_geojson)},
        )
        self.assertEqual(degenerate_resp.status_code, 400)
        self.assertContains(degenerate_resp, "data-error-summary", status_code=400)

        # Batch upload creates multiple plots and serves stored file cleanly
        batch_geojson = _geojson_bytes(
            [
                {"type": "Feature", "properties": {"name": "Lote A"}, "geometry": {"type": "Polygon", "coordinates": [RING_A]}},
                {"type": "Feature", "properties": {"name": "Lote B"}, "geometry": {"type": "Polygon", "coordinates": [RING_B]}},
            ]
        )
        with tempfile.TemporaryDirectory() as media_tmp:
            with override_settings(MEDIA_ROOT=media_tmp):
                batch_resp = self.client.post(
                    create_plot_url,
                    {
                        "mode": "upload",
                        "geo_file": SimpleUploadedFile("lote.geojson", batch_geojson),
                        "is_monitoring_active": "on",
                    },
                )
                self.assertRedirects(
                    batch_resp,
                    reverse(
                        "geomonitoring:erp_farm_detail",
                        kwargs={"company_id": self.company_a.pk, "farm_id": self.farm_a.pk},
                    ),
                )
                plot_lote_a = FieldPlot.objects.get(name="Lote A")
                self.assertTrue(FieldPlot.objects.filter(name="Lote B").exists())

                download_url = reverse(
                    "geomonitoring:erp_plot_source_file",
                    kwargs={"company_id": self.company_a.pk, "plot_id": plot_lote_a.pk},
                )
                dl_resp = self.client.get(download_url)
                self.assertEqual(dl_resp.status_code, 200)
                self.assertIn("attachment;", dl_resp["Content-Disposition"])

                # Outsider cannot download company plot file
                self.client.force_login(self.outsider_user)
                self.assertEqual(self.client.get(download_url).status_code, 404)

        # Draw tab creates single plot and supports edit/toggle/delete
        self.client.force_login(self.reg_user)
        draw_resp = self.client.post(
            create_plot_url,
            {
                "mode": "draw",
                "custom_name": "Talhão Desenhado UI",
                "geojson_payload": json.dumps({"type": "Polygon", "coordinates": [RING_B]}),
                "is_monitoring_active": "on",
            },
        )
        drawn_plot = FieldPlot.objects.get(name="Talhão Desenhado UI")
        self.assertRedirects(
            draw_resp,
            reverse(
                "geomonitoring:erp_plot_detail",
                kwargs={"company_id": self.company_a.pk, "plot_id": drawn_plot.pk},
            ),
        )

        # Toggle NDVI active -> paused
        toggle_url = reverse(
            "geomonitoring:erp_plot_toggle_monitoring",
            kwargs={"company_id": self.company_a.pk, "plot_id": drawn_plot.pk},
        )
        self.client.post(toggle_url)
        drawn_plot.refresh_from_db()
        self.assertFalse(drawn_plot.is_monitoring_active)

        # Edit metadata without replacing geometry
        edit_plot_url = reverse(
            "geomonitoring:erp_plot_edit",
            kwargs={"company_id": self.company_a.pk, "plot_id": drawn_plot.pk},
        )
        self.client.post(
            edit_plot_url,
            {
                "name": "Talhão Renomeado UI",
                "farm_property": str(self.farm_a.pk),
                "is_monitoring_active": "on",
                "geojson_payload": "",
            },
        )
        drawn_plot.refresh_from_db()
        self.assertEqual(drawn_plot.name, "Talhão Renomeado UI")
        self.assertTrue(drawn_plot.is_monitoring_active)

        # Plot detail renders the confirmation modal instead of navigating away first
        detail_plot_url = reverse(
            "geomonitoring:erp_plot_detail",
            kwargs={"company_id": self.company_a.pk, "plot_id": drawn_plot.pk},
        )
        detail_plot_resp = self.client.get(detail_plot_url)
        self.assertContains(detail_plot_resp, 'data-geo-open-modal="plot-delete-modal"')
        self.assertContains(detail_plot_resp, 'id="plot-delete-modal"')

        # Delete plot
        del_plot_url = reverse(
            "geomonitoring:erp_plot_delete",
            kwargs={"company_id": self.company_a.pk, "plot_id": drawn_plot.pk},
        )
        del_plot_resp = self.client.post(del_plot_url)
        self.assertRedirects(
            del_plot_resp,
            reverse(
                "geomonitoring:erp_farm_detail",
                kwargs={"company_id": self.company_a.pk, "farm_id": self.farm_a.pk},
            ),
        )
        self.assertFalse(FieldPlot.objects.filter(pk=drawn_plot.pk).exists())

    def test_run_compliance_button_on_erp_plot_detail(self) -> None:
        from django.contrib.gis.geos import Polygon as GeosPolygon

        ReferenceGeoLayerPolygon.objects.create(
            layer=ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
            external_id="UI-TAD-55",
            name="Embargo Sobreposto UI",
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
        check_url = reverse(
            "geomonitoring:erp_plot_run_compliance",
            kwargs={"company_id": self.company_a.pk, "plot_id": self.plot_a.pk},
        )
        detail_url = reverse(
            "geomonitoring:erp_plot_detail",
            kwargs={"company_id": self.company_a.pk, "plot_id": self.plot_a.pk},
        )

        # Outsider blocked
        self.client.force_login(self.outsider_user)
        self.assertEqual(self.client.post(check_url).status_code, 404)

        # Auditor can run check and see detailed hits
        self.client.force_login(self.auditor_user)
        resp = self.client.post(check_url, follow=True)
        self.assertRedirects(resp, detail_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Irregular / Bloqueado")
        self.assertContains(resp, "Embargo Sobreposto UI")
        self.assertContains(resp, "UI-TAD-55")
        # Overlap GeoJSON payload & map legend appear in plot detail response
        self.assertContains(resp, 'id="erp-plot-overlaps-geojson"')
        self.assertContains(resp, 'data-overlaps-id="erp-plot-overlaps-geojson"')
        self.assertContains(resp, "Perímetro do talhão")
        self.assertContains(resp, "UI-TAD-55")
        self.assertEqual(
            ComplianceCheck.objects.filter(field_plot=self.plot_a, status=ComplianceCheck.Status.BLOCKED).count(),
            1,
        )

        # Dashboard and Farm detail show compliance status badges and map feature status
        dash_url = reverse("geomonitoring:erp_dashboard", kwargs={"company_id": self.company_a.pk})
        dash_resp = self.client.get(dash_url)
        self.assertEqual(dash_resp.status_code, 200)
        self.assertContains(dash_resp, "talhão bloqueado")
        self.assertContains(dash_resp, "Bloqueado")

        farm_url = reverse(
            "geomonitoring:erp_farm_detail",
            kwargs={"company_id": self.company_a.pk, "farm_id": self.farm_a.pk},
        )
        farm_resp = self.client.get(farm_url)
        self.assertEqual(farm_resp.status_code, 200)
        self.assertContains(farm_resp, "Bloqueado")
        self.assertContains(farm_resp, '"compliance_status": "blocked"')

    def test_erp_views_render_english_translations(self) -> None:
        from django.utils import translation

        self.client.force_login(self.auditor_user)
        with translation.override("en"):
            dash_resp = self.client.get(
                reverse("geomonitoring:erp_dashboard", kwargs={"company_id": self.company_a.pk}),
                HTTP_ACCEPT_LANGUAGE="en",
            )
            self.assertEqual(dash_resp.status_code, 200)
            self.assertContains(dash_resp, "Farms and Plots")
            self.assertContains(dash_resp, "Registered farms")

            plot_resp = self.client.get(
                reverse(
                    "geomonitoring:erp_plot_detail",
                    kwargs={"company_id": self.company_a.pk, "plot_id": self.plot_a.pk},
                ),
                HTTP_ACCEPT_LANGUAGE="en",
            )
            self.assertEqual(plot_resp.status_code, 200)
            self.assertContains(plot_resp, "Socio-environmental compliance")
            self.assertContains(plot_resp, "Re-evaluate")
            self.assertContains(plot_resp, "Compliant")
