"""Tests for Stage 4.1 ERP plot/farm satellite UI views, presentation, and endpoints."""

from datetime import date
from decimal import Decimal
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from companies.models import Company, CompanyMembership, MembershipRole
from geomonitoring.models import (
    FarmClimateObservation,
    PlotLandUseHistory,
    PlotOpticalObservation,
    PlotSarObservation,
)
from geomonitoring.services import create_farm_property, create_field_plots_from_geojson
from geomonitoring.types import FarmPropertyInput, SeasonCurve, SeasonComparisonResult, SeasonRange

User = get_user_model()

RING_A = [
    [-55.5000, -11.8000],
    [-55.4900, -11.8000],
    [-55.4900, -11.8100],
    [-55.5000, -11.8100],
    [-55.5000, -11.8000],
]


class ErpSatelliteUiTests(TestCase):
    """Verify enriched ERP plot/farm detail screens and on-demand endpoints."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.granter = User.objects.create_user(username="sat_ui_granter", password="secret")
        cls.user = User.objects.create_user(username="sat_ui_user", password="secret")
        cls.company = Company.objects.create(
            legal_name="Sat UI Agro Ltda",
            trade_name="Sat UI Agro",
            cnpj="99111222000188",
        )
        membership = CompanyMembership.objects.create(
            user=cls.user,
            company=cls.company,
        )
        MembershipRole.objects.create(
            membership=membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=cls.granter,
        )
        cls.farm = create_farm_property(
            cls.user,
            FarmPropertyInput(name="Fazenda Modelo", municipality="Sorriso", state_uf="MT"),
            company_id=cls.company.pk,
        )
        geojson = json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"name": "Talhão 01"},
                        "geometry": {"type": "Polygon", "coordinates": [RING_A]},
                    }
                ],
            }
        )
        result = create_field_plots_from_geojson(
            cls.user,
            geojson,
            farm_property=cls.farm,
            collect_initial_satellite=False,
        )
        cls.plot = result.plots[0]

        PlotOpticalObservation.objects.create(
            field_plot=cls.plot,
            observed_at=date(2026, 12, 10),
            window_start=date(2026, 12, 3),
            window_end=date(2026, 12, 10),
            satellite="COPERNICUS/S2_SR_HARMONIZED",
            valid_pixel_pct=Decimal("94.00"),
            ndvi_mean=Decimal("0.78"),
            ndvi_std_dev=Decimal("0.14"),
            ndre_mean=Decimal("0.51"),
            evi_mean=Decimal("0.62"),
            ndmi_mean=Decimal("0.34"),
            bsi_mean=Decimal("-0.18"),
        )
        PlotSarObservation.objects.create(
            field_plot=cls.plot,
            observed_at=date(2026, 12, 11),
            orbit_pass=PlotSarObservation.OrbitPass.ASCENDING,
            relative_orbit_number=110,
            vv_db=Decimal("-8.40"),
            vh_db=Decimal("-14.20"),
            vh_vv_diff_db=Decimal("-5.80"),
        )
        PlotLandUseHistory.objects.create(
            field_plot=cls.plot,
            mapbiomas_collection="9.0",
            year=2024,
            total_area_ha=Decimal("100.0000"),
            native_veg_ha=Decimal("4.0000"),
            native_veg_pct=Decimal("4.00"),
            agriculture_pct=Decimal("96.00"),
            pasture_pct=Decimal("0.00"),
            other_pct=Decimal("0.00"),
            native_veg_pct_2020=Decimal("4.00"),
            post_2020_native_veg_loss_pct=Decimal("0.00"),
            eudr_conversion_alert=False,
        )
        FarmClimateObservation.objects.create(
            farm_property=cls.farm,
            period_start=date(2026, 12, 1),
            period_end=date(2026, 12, 8),
            source=FarmClimateObservation.Source.GEE,
            rain_chirps_mm=Decimal("48.50"),
            temp_max_c=Decimal("32.4"),
            evaporation_era5_mm=Decimal("24.10"),
        )

    def setUp(self) -> None:
        self.client.force_login(self.user)

    def test_erp_plot_detail_renders_satellite_sections(self) -> None:
        url = reverse(
            "geomonitoring:erp_plot_detail",
            kwargs={"company_id": self.company.pk, "plot_id": self.plot.pk},
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "0,78")
        self.assertContains(response, "Dossel fechado / Pico vegetativo")
        self.assertContains(response, "Heterogeneidade espacial elevada")
        self.assertContains(response, "Lavoura consolidada")
        self.assertContains(response, "optical-chart-payload")
        self.assertContains(response, "sar-chart-payload")
        self.assertContains(response, "Comparar safras anteriores")

    def test_erp_farm_detail_renders_climate_and_plot_ndvi(self) -> None:
        url = reverse(
            "geomonitoring:erp_farm_detail",
            kwargs={"company_id": self.company.pk, "farm_id": self.farm.pk},
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "NDVI 0,78")
        self.assertContains(response, "48,5")
        self.assertContains(response, "32,4")
        self.assertContains(response, "farm-climate-chart-payload")

    def test_season_comparison_endpoint_returns_json_and_validates_params(self) -> None:
        url = reverse(
            "geomonitoring:erp_plot_season_comparison",
            kwargs={"company_id": self.company.pk, "plot_id": self.plot.pk},
        )
        fake_result = SeasonComparisonResult(
            plot_id=self.plot.pk,
            seasons=[
                SeasonCurve(
                    season=SeasonRange(
                        label="2026/2027",
                        start_date=date(2026, 9, 1),
                        end_date=date(2026, 12, 15),
                    ),
                    observations=list(self.plot.optical_observations.all()),
                    peak_ndvi=Decimal("0.78"),
                    peak_ndvi_date=date(2026, 12, 10),
                    mean_ndvi=Decimal("0.78"),
                    usable_observations=1,
                )
            ],
        )
        with patch(
            "geomonitoring.views.erp_plots.compare_previous_seasons",
            return_value=fake_result,
        ):
            response = self.client.get(url, {"seasons_back": "3", "season_start": "09-01", "season_end": "04-30"})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["plot_id"], self.plot.pk)
        self.assertEqual(len(payload["seasons"]), 1)
        self.assertEqual(payload["seasons"][0]["label"], "2026/2027")

        bad_resp = self.client.get(url, {"season_start": "99-99", "season_end": "04-30"})
        self.assertEqual(bad_resp.status_code, 400)

    def test_farm_climate_refresh_endpoint_redirects(self) -> None:
        url = reverse(
            "geomonitoring:erp_farm_climate_refresh",
            kwargs={"company_id": self.company.pk, "farm_id": self.farm.pk},
        )
        with patch(
            "geomonitoring.views.erp_farms.sync_farms_climate",
            return_value=(1, 0),
        ) as mocked_sync:
            response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        mocked_sync.assert_called_once()
