import io
import json
import zipfile
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Polygon
from django.test import TestCase

from companies.models import Company
from geomonitoring.models import ComplianceCheck, FarmProperty, FieldPlot, PlotLandUseHistory
from geomonitoring.services.eudr_export import build_dds_summary, build_traces_geojson
from geomonitoring.services.eudr_pdf import build_eudr_dossier_pdf, build_eudr_zip_bytes
from geomonitoring.utils.geometry import normalize_to_multipolygon
from participants.models import Participant


User = get_user_model()


class EudrPdfAndZipTests(TestCase):
    """Tests for ReportLab PDF dossier rendering and ZIP package bundling."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="pdf_user", password="secret")
        cls.company = Company.objects.create(legal_name="Agro PDF LTDA", cnpj="22333444000155")
        cls.participant = Participant.objects.create(
            company=cls.company,
            name="João Agricultor",
            created_by=cls.user,
        )
        cls.poly = normalize_to_multipolygon(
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
        )

    def test_generates_valid_pdf_and_zip_bundle_with_contract_and_warnings(self):
        farm = FarmProperty.objects.create(
            created_by=self.user,
            company=self.company,
            participant=self.participant,
            name="Fazenda Santa Maria",
            car_code="MT-5107909-ABC999",
            car_status=FarmProperty.CarStatus.ACTIVE,
            municipality="Sinop",
            state_uf="MT",
        )
        plot_ok = FieldPlot.objects.create(
            created_by=self.user,
            farm_property=farm,
            name="Talhão Norte",
            geom=self.poly,
        )
        ComplianceCheck.objects.create(
            field_plot=plot_ok,
            checked_by=self.user,
            origin=ComplianceCheck.Origin.PLOT_SAVE,
            checked_geom=plot_ok.geom,
            status=ComplianceCheck.Status.CLEAN,
        )
        plot_alert = FieldPlot.objects.create(
            created_by=self.user,
            farm_property=farm,
            name="Talhão Sul",
            geom=self.poly,
        )
        ComplianceCheck.objects.create(
            field_plot=plot_alert,
            checked_by=self.user,
            origin=ComplianceCheck.Origin.MANUAL,
            checked_geom=plot_alert.geom,
            status=ComplianceCheck.Status.WARNING,
            prodes_overlap_ha=Decimal("3.2500"),
        )
        PlotLandUseHistory.objects.create(
            field_plot=plot_alert,
            year=2024,
            total_area_ha=plot_alert.area_ha,
            native_veg_pct_2020=Decimal("40.00"),
            post_2020_native_veg_loss_pct=Decimal("4.20"),
            eudr_conversion_alert=True,
        )

        geo_bundle = build_traces_geojson([farm])
        summary = build_dds_summary(
            [farm],
            scope_type="trading_contract",
            reference_label="CCV-2026-042",
            contract_info={
                "contract_number": "CCV-2026-042",
                "trading_name": "Bunge Alimentos S.A.",
                "crop_year": "2025/2026",
                "contracted_bags": 10000,
                "contracted_kg": 600000,
                "delivered_bags": 4500,
                "delivered_kg": 270000,
            },
            geojson_result=geo_bundle,
        )

        pdf_bytes = build_eudr_dossier_pdf(summary)
        self.assertTrue(pdf_bytes.startswith(b"%PDF-"))
        self.assertGreater(len(pdf_bytes), 2000)

        zip_bytes = build_eudr_zip_bytes(
            geojson_bytes=geo_bundle.geojson_bytes,
            summary=summary,
            pdf_bytes=pdf_bytes,
            base_slug="CCV-2026-042",
        )
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            names = sorted(zf.namelist())
            self.assertEqual(
                names,
                [
                    "eudr-ccv-2026-042-mapa.geojson",
                    "eudr-ccv-2026-042-relatorio.pdf",
                    "eudr-ccv-2026-042-resumo-dds.json",
                ],
            )
            self.assertTrue(zf.read("eudr-ccv-2026-042-relatorio.pdf").startswith(b"%PDF-"))
            parsed_summary = json.loads(zf.read("eudr-ccv-2026-042-resumo-dds.json"))
            self.assertEqual(parsed_summary["contract"]["contract_number"], "CCV-2026-042")
