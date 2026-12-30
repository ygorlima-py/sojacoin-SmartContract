import io
import json
import zipfile
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Polygon
from django.test import TestCase
from django.urls import reverse

from barter.models import Currency, TradingContract
from companies.models import Company, CompanyMembership, MembershipRole
from geomonitoring.models import ComplianceCheck, FarmProperty, FieldPlot
from geomonitoring.utils.geometry import normalize_to_multipolygon
from participants.models import Participant


User = get_user_model()


class TradingContractEudrExportViewTests(TestCase):
    """Tests for CCV EUDR / TRACES export endpoint (.zip, .geojson, .pdf) and scoping."""

    @classmethod
    def setUpTestData(cls):
        cls.granter = User.objects.create_user(username="ccv_granter", password="secret")
        cls.owner = User.objects.create_user(username="ccv_owner", password="secret")
        cls.other_user = User.objects.create_user(username="ccv_other", password="secret")
        cls.foreign_user = User.objects.create_user(username="ccv_foreign", password="secret")

        cls.company = Company.objects.create(legal_name="Exportadora CCV LTDA", cnpj="55666777000188")
        cls.foreign_company = Company.objects.create(legal_name="Outra Trading LTDA", cnpj="66777888000199")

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
            name="Agricultor CCV",
            created_by=cls.owner,
        )
        cls.farm = FarmProperty.objects.create(
            created_by=cls.owner,
            responsible_user=cls.owner,
            company=cls.company,
            participant=cls.participant,
            name="Fazenda Origem CCV",
            car_code="MT-5107909-CCV001",
            car_status=FarmProperty.CarStatus.ACTIVE,
            municipality="Sorriso",
            state_uf="MT",
        )
        cls.plot = FieldPlot.objects.create(
            created_by=cls.owner,
            farm_property=cls.farm,
            name="Talhão Contrato 01",
            geom=normalize_to_multipolygon(
                Polygon(
                    (
                        (-55.70, -12.50),
                        (-55.69, -12.50),
                        (-55.69, -12.51),
                        (-55.70, -12.51),
                        (-55.70, -12.50),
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

        cls.contract = TradingContract.objects.create(
            company=cls.company,
            participant=cls.participant,
            created_by=cls.owner,
            responsible_user=cls.owner,
            contract_number="2026-EUDR-01",
            trading_name="Bunge Alimentos",
            trading_cnpj="84046101000193",
            delivery_location="Fazenda Origem CCV - MT",
            freight_mode=TradingContract.FreightMode.FOB,
            crop_year="2025/2026",
            currency=Currency.BRL,
            total_contract_kg=600000,
            assigned_to_revenda_kg=600000,
            price_per_bag=Decimal("120.00"),
            pricing_type=TradingContract.PricingType.FIXED,
        )
        cls.contract.origin_farms.add(cls.farm)

    def _export_url(self, company_id=None, contract_id=None):
        return reverse(
            "barter:contract_eudr_export",
            kwargs={
                "company_id": company_id or self.company.pk,
                "contract_id": contract_id or self.contract.pk,
            },
        )

    def test_contract_detail_renders_eudr_dropdown(self):
        self.client.force_login(self.owner)
        resp = self.client.get(
            reverse(
                "barter:contract_detail",
                kwargs={"company_id": self.company.pk, "contract_id": self.contract.pk},
            )
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Exportar EUDR")
        self.assertContains(resp, "Pacote completo (.zip)")
        self.assertContains(resp, "Arquivo do mapa (.geojson)")
        self.assertContains(resp, "Relatório em PDF (.pdf)")

    def test_downloads_zip_geojson_and_pdf_with_contract_metadata(self):
        self.client.force_login(self.owner)

        zip_resp = self.client.get(self._export_url())
        self.assertEqual(zip_resp.status_code, 200)
        self.assertEqual(zip_resp["Content-Type"], "application/zip")
        self.assertIn("eudr-ccv-2026-eudr-01.zip", zip_resp["Content-Disposition"])
        with zipfile.ZipFile(io.BytesIO(zip_resp.content), "r") as zf:
            names = sorted(zf.namelist())
            self.assertEqual(
                names,
                [
                    "eudr-ccv-2026-eudr-01-mapa.geojson",
                    "eudr-ccv-2026-eudr-01-relatorio.pdf",
                    "eudr-ccv-2026-eudr-01-resumo-dds.json",
                ],
            )
            summary = json.loads(zf.read("eudr-ccv-2026-eudr-01-resumo-dds.json"))
            self.assertEqual(summary["scope"], "trading_contract")
            self.assertEqual(summary["commodity"]["hs_code"], "1201")
            self.assertEqual(summary["contract"]["contract_number"], "2026-EUDR-01")
            self.assertEqual(summary["contract"]["contracted_kg"], 600000)
            self.assertEqual(summary["totals"]["exported_feature_count"], 1)

        geo_resp = self.client.get(self._export_url() + "?format=geojson")
        self.assertEqual(geo_resp.status_code, 200)
        self.assertIn("geo+json", geo_resp["Content-Type"])

        pdf_resp = self.client.get(self._export_url() + "?format=pdf")
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp["Content-Type"], "application/pdf")
        self.assertTrue(pdf_resp.content.startswith(b"%PDF-"))

    def test_cross_company_and_own_records_return_neutral_404(self):
        self.client.force_login(self.foreign_user)
        resp_foreign = self.client.get(
            self._export_url(company_id=self.foreign_company.pk, contract_id=self.contract.pk)
        )
        self.assertEqual(resp_foreign.status_code, 404)

        self.client.force_login(self.other_user)
        resp_other = self.client.get(self._export_url())
        self.assertEqual(resp_other.status_code, 404)
