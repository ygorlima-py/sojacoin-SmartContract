import io
import json
import zipfile

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Polygon
from django.test import TestCase
from django.urls import reverse

from companies.models import Company, CompanyMembership, MembershipRole
from geomonitoring.models import ComplianceCheck, FarmProperty, FieldPlot
from geomonitoring.utils.geometry import normalize_to_multipolygon
from participants.models import Participant


User = get_user_model()


class ErpFarmEudrExportViewTests(TestCase):
    """Tests for farm EUDR / TRACES export endpoint (.zip, .geojson, .pdf) and scoping."""

    @classmethod
    def setUpTestData(cls):
        cls.granter = User.objects.create_user(username="farm_granter", password="secret")
        cls.owner = User.objects.create_user(username="farm_owner", password="secret")
        cls.other_user = User.objects.create_user(username="farm_other", password="secret")
        cls.foreign_user = User.objects.create_user(username="farm_foreign", password="secret")

        cls.company = Company.objects.create(legal_name="Agro Export LTDA", cnpj="33444555000166")
        cls.foreign_company = Company.objects.create(legal_name="Outra Empresa", cnpj="44555666000177")

        m_owner = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.owner,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )
        MembershipRole.objects.create(
            membership=m_owner,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=cls.granter,
        )
        m_other = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.other_user,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            active=True,
        )
        MembershipRole.objects.create(
            membership=m_other,
            role=MembershipRole.Role.REGISTRATION,
            granted_by=cls.granter,
        )
        m_foreign = CompanyMembership.objects.create(
            company=cls.foreign_company,
            user=cls.foreign_user,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )
        MembershipRole.objects.create(
            membership=m_foreign,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=cls.granter,
        )

        cls.participant = Participant.objects.create(
            company=cls.company,
            name="Agricultor EUDR",
            created_by=cls.owner,
        )
        cls.farm = FarmProperty.objects.create(
            created_by=cls.owner,
            responsible_user=cls.owner,
            company=cls.company,
            participant=cls.participant,
            name="Fazenda Boa Vista",
            car_code="MT-5107909-BV1234",
            car_status=FarmProperty.CarStatus.ACTIVE,
            municipality="Sinop",
            state_uf="MT",
        )
        cls.plot = FieldPlot.objects.create(
            created_by=cls.owner,
            farm_property=cls.farm,
            name="Talhão A",
            geom=normalize_to_multipolygon(
                Polygon(
                    (
                        (-55.50, -11.86),
                        (-55.49, -11.86),
                        (-55.49, -11.87),
                        (-55.50, -11.87),
                        (-55.50, -11.86),
                    ),
                    srid=4326,
                )
            ),
        )
        ComplianceCheck.objects.create(
            field_plot=cls.plot,
            checked_by=cls.owner,
            origin=ComplianceCheck.Origin.PLOT_SAVE,
            checked_geom=cls.plot.geom,
            status=ComplianceCheck.Status.CLEAN,
        )

    def _export_url(self, company_id=None, farm_id=None):
        return reverse(
            "geomonitoring:erp_farm_eudr_export",
            kwargs={
                "company_id": company_id or self.company.pk,
                "farm_id": farm_id or self.farm.pk,
            },
        )

    def test_farm_detail_renders_friendly_eudr_dropdown(self):
        self.client.force_login(self.owner)
        resp = self.client.get(
            reverse(
                "geomonitoring:erp_farm_detail",
                kwargs={"company_id": self.company.pk, "farm_id": self.farm.pk},
            )
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Exportar EUDR")
        self.assertContains(resp, "Pacote completo (.zip)")
        self.assertContains(resp, "Arquivo do mapa (.geojson)")
        self.assertContains(resp, "Relatório em PDF (.pdf)")

    def test_downloads_zip_geojson_and_pdf_for_authorized_owner(self):
        self.client.force_login(self.owner)

        # 1. ZIP (default)
        zip_resp = self.client.get(self._export_url())
        self.assertEqual(zip_resp.status_code, 200)
        self.assertEqual(zip_resp["Content-Type"], "application/zip")
        self.assertIn("eudr-fazenda-boa-vista.zip", zip_resp["Content-Disposition"])
        with zipfile.ZipFile(io.BytesIO(zip_resp.content), "r") as zf:
            names = sorted(zf.namelist())
            self.assertEqual(
                names,
                [
                    "eudr-fazenda-boa-vista-mapa.geojson",
                    "eudr-fazenda-boa-vista-relatorio.pdf",
                    "eudr-fazenda-boa-vista-resumo-dds.json",
                ],
            )
            summary = json.loads(zf.read("eudr-fazenda-boa-vista-resumo-dds.json"))
            self.assertEqual(summary["scope"], "farm")
            self.assertIsNone(summary["contract"])

        # 2. GeoJSON
        geo_resp = self.client.get(self._export_url() + "?format=geojson")
        self.assertEqual(geo_resp.status_code, 200)
        self.assertIn("geo+json", geo_resp["Content-Type"])
        self.assertIn("eudr-fazenda-boa-vista.geojson", geo_resp["Content-Disposition"])
        parsed = json.loads(geo_resp.content.decode("utf-8"))
        self.assertEqual(parsed["type"], "FeatureCollection")
        self.assertEqual(len(parsed["features"]), 1)

        # 3. PDF
        pdf_resp = self.client.get(self._export_url() + "?format=pdf")
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp["Content-Type"], "application/pdf")
        self.assertIn("eudr-fazenda-boa-vista.pdf", pdf_resp["Content-Disposition"])
        self.assertTrue(pdf_resp.content.startswith(b"%PDF-"))

    def test_invalid_format_returns_400(self):
        self.client.force_login(self.owner)
        resp = self.client.get(self._export_url() + "?format=xml")
        self.assertEqual(resp.status_code, 400)

    def test_unauthorized_company_and_own_records_return_neutral_404(self):
        # Different company -> neutral 404
        self.client.force_login(self.foreign_user)
        resp_foreign = self.client.get(
            self._export_url(company_id=self.foreign_company.pk, farm_id=self.farm.pk)
        )
        self.assertEqual(resp_foreign.status_code, 404)

        # Same company, OWN_RECORDS member who doesn't own this farm -> neutral 404
        self.client.force_login(self.other_user)
        resp_other = self.client.get(self._export_url())
        self.assertEqual(resp_other.status_code, 404)
