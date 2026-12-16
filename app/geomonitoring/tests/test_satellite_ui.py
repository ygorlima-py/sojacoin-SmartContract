"""Tests for Stage 4.1 ERP plot/farm satellite UI views, presentation, and endpoints."""

from datetime import date
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from companies.models import Company, CompanyMembership, MembershipRole
from geomonitoring.models import (
    FarmClimateObservation,
    PlotLandUseHistory,
    PlotOpticalObservation,
    PlotSarObservation,
)
from geomonitoring.services import (
    clear_active_season_job,
    create_farm_property,
    create_field_plots_from_geojson,
    get_active_season_job,
    record_season_comparison_preference,
    set_active_season_job,
    update_field_plot,
)
from geomonitoring.types import (
    ActiveSeasonJob,
    FarmPropertyInput,
    SeasonComparisonResult,
    SeasonCurve,
    SeasonRange,
)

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
        self.assertContains(response, "03/12 a 10/12")
        self.assertContains(response, "Óptico:")
        self.assertContains(response, "Radar:")
        self.assertContains(response, 'data-sat-range="30"')
        self.assertContains(response, 'data-sat-range="90"')
        self.assertContains(response, 'data-sat-range="180"')

    def test_season_history_rows_never_contaminate_monitoring_chart(self) -> None:
        PlotOpticalObservation.objects.create(
            field_plot=self.plot,
            series_kind=PlotOpticalObservation.SeriesKind.SEASON_HISTORY,
            observed_at=date(2026, 12, 13),
            window_start=date(2026, 11, 24),
            window_end=date(2026, 12, 14),
            satellite="Sentinel-2",
            valid_pixel_pct=Decimal("95.00"),
            ndvi_mean=Decimal("0.11"),
        )
        url = reverse(
            "geomonitoring:erp_plot_detail",
            kwargs={"company_id": self.company.pk, "plot_id": self.plot.pk},
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "0,78")
        self.assertNotContains(response, "13/12/26")
        self.assertEqual(response.context["detail"].ndvi_observation_count, 1)

    def test_erp_plot_detail_shows_cloudy_since_date_when_newer_windows_fail(self) -> None:
        PlotOpticalObservation.objects.create(
            field_plot=self.plot,
            observed_at=date(2026, 12, 15),
            window_start=date(2026, 12, 11),
            window_end=date(2026, 12, 15),
            satellite="Sentinel-2",
            valid_pixel_pct=Decimal("0.00"),
            ndvi_mean=None,
        )
        url = reverse(
            "geomonitoring:erp_plot_detail",
            kwargs={"company_id": self.company.pk, "plot_id": self.plot.pk},
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "nublado desde 11/12")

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
        self.assertContains(response, "Sem 01/12")
        self.assertContains(response, "(01/12 a 08/12)")

    def test_erp_farm_detail_drops_overlapping_wide_climate_blocks(self) -> None:
        FarmClimateObservation.objects.create(
            farm_property=self.farm,
            period_start=date(2026, 9, 17),
            period_end=date(2026, 12, 16),
            source=FarmClimateObservation.Source.GEE,
            rain_chirps_mm=Decimal("300.00"),
            temp_max_c=Decimal("36.0"),
            evaporation_era5_mm=Decimal("400.00"),
        )
        url = reverse(
            "geomonitoring:erp_farm_detail",
            kwargs={"company_id": self.company.pk, "farm_id": self.farm.pk},
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["detail"].recent_rain_mm, Decimal("48.50"))
        self.assertEqual(len(response.context["detail"].climate_observations), 1)
        self.assertNotContains(response, "17/09")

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
        with (
            patch(
                "geomonitoring.views.erp_plots.has_missing_season_windows",
                return_value=False,
            ),
            patch(
                "geomonitoring.views.erp_plots.compare_previous_seasons",
                return_value=fake_result,
            ),
        ):
            response = self.client.get(url, {"seasons_back": "3", "season_start": "09-01", "season_end": "04-30"})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "SUCCESS")
        self.assertEqual(payload["plot_id"], self.plot.pk)
        self.assertEqual(len(payload["seasons"]), 1)
        self.assertEqual(payload["seasons"][0]["label"], "2026/2027")

        with (
            patch(
                "geomonitoring.views.erp_plots.has_missing_season_windows",
                return_value=True,
            ),
            patch(
                "geomonitoring.views.erp_plots.compare_previous_seasons_task.delay",
                return_value=SimpleNamespace(id="task-seasons-123"),
            ) as mocked_delay,
        ):
            queued_resp = self.client.get(
                url,
                {"seasons_back": "3", "season_start": "09-01", "season_end": "04-30"},
            )
        self.assertEqual(queued_resp.status_code, 202)
        queued_payload = queued_resp.json()
        self.assertEqual(queued_payload["status"], "PENDING")
        self.assertEqual(queued_payload["task_id"], "task-seasons-123")
        self.assertTrue(queued_payload["status_url"].endswith("/tasks/task-seasons-123/"))
        mocked_delay.assert_called_once()

        # Second click while job is still running reuses the active task_id without duplicate delay.
        with (
            patch(
                "geomonitoring.services.season_history.AsyncResult",
                return_value=SimpleNamespace(state="STARTED", result=None),
            ),
            patch(
                "geomonitoring.views.erp_plots.compare_previous_seasons_task.delay",
            ) as mocked_second_delay,
        ):
            deduped_resp = self.client.get(
                url,
                {"seasons_back": "3", "season_start": "09-01", "season_end": "04-30"},
            )
        self.assertEqual(deduped_resp.status_code, 202)
        self.assertEqual(deduped_resp.json()["task_id"], "task-seasons-123")
        mocked_second_delay.assert_not_called()
        clear_active_season_job(self.plot.pk)

        bad_resp = self.client.get(url, {"season_start": "99-99", "season_end": "04-30"})
        self.assertEqual(bad_resp.status_code, 400)

    def test_erp_plot_detail_recovers_active_job_and_clears_failed_job_on_reload(self) -> None:
        cache.clear()
        url = reverse(
            "geomonitoring:erp_plot_detail",
            kwargs={"company_id": self.company.pk, "plot_id": self.plot.pk},
        )
        set_active_season_job(
            self.plot.pk,
            ActiveSeasonJob(
                task_id="task-running-f5",
                company_id=self.company.pk,
                seasons_back=5,
                season_start="09-01",
                season_end="04-30",
            ),
        )
        with patch(
            "geomonitoring.services.season_history.AsyncResult",
            return_value=SimpleNamespace(state="STARTED", result=None),
        ):
            running_resp = self.client.get(url)
        self.assertEqual(running_resp.status_code, 200)
        self.assertContains(
            running_resp,
            '<span id="compare-seasons-label">Processando safras...</span>',
            html=True,
        )
        self.assertContains(running_resp, 'data-active-status="STARTED"')
        self.assertContains(running_resp, "/tasks/task-running-f5/")

        with patch(
            "geomonitoring.services.season_history.AsyncResult",
            return_value=SimpleNamespace(state="FAILURE", result=RuntimeError("GEE indisponível")),
        ):
            failed_resp = self.client.get(url)
        self.assertEqual(failed_resp.status_code, 200)
        self.assertContains(failed_resp, "GEE indisponível")
        self.assertContains(
            failed_resp,
            '<span id="compare-seasons-label">Comparar safras anteriores</span>',
            html=True,
        )
        self.assertIsNone(get_active_season_job(self.plot.pk))

    def test_erp_plot_detail_preloads_saved_comparison_and_resets_on_geometry_edit(self) -> None:
        url = reverse(
            "geomonitoring:erp_plot_detail",
            kwargs={"company_id": self.company.pk, "plot_id": self.plot.pk},
        )
        initial_resp = self.client.get(url)
        self.assertEqual(initial_resp.status_code, 200)
        self.assertNotContains(initial_resp, "initial-season-comparison-payload")

        record_season_comparison_preference(
            self.plot.pk,
            seasons_back=3,
            season_start="08-01",
            season_end="03-31",
        )
        # Saved preference without cached season_history rows must not emit an empty chart payload.
        empty_cache_resp = self.client.get(url)
        self.assertEqual(empty_cache_resp.status_code, 200)
        self.assertNotContains(empty_cache_resp, "initial-season-comparison-payload")

        PlotOpticalObservation.objects.create(
            field_plot=self.plot,
            series_kind=PlotOpticalObservation.SeriesKind.SEASON_HISTORY,
            observed_at=date(2026, 12, 10),
            window_start=date(2026, 11, 20),
            window_end=date(2026, 12, 10),
            satellite="Sentinel-2",
            valid_pixel_pct=Decimal("92.00"),
            ndvi_mean=Decimal("0.74"),
        )
        with patch(
            "geomonitoring.services.season_history.get_default_satellite_provider"
        ) as mocked_provider:
            saved_resp = self.client.get(url)
        mocked_provider.assert_not_called()
        self.assertEqual(saved_resp.status_code, 200)
        self.assertContains(saved_resp, 'data-saved-seasons="3"')
        self.assertContains(saved_resp, 'data-saved-start="08-01"')
        self.assertContains(saved_resp, 'data-saved-end="03-31"')
        self.assertContains(saved_resp, "initial-season-comparison-payload")

        # Switching back from 8 to 3 stores the latest user query cleanly.
        record_season_comparison_preference(
            self.plot.pk,
            seasons_back=8,
            season_start="09-01",
            season_end="04-30",
        )
        record_season_comparison_preference(
            self.plot.pk,
            seasons_back=3,
            season_start="09-01",
            season_end="04-30",
        )
        self.plot.refresh_from_db()
        self.assertEqual(self.plot.season_comparison_cycles, 3)

        # Redrawing plot geometry clears stale saved season comparison preference.
        new_ring = [
            [-55.5000, -11.8000],
            [-55.4920, -11.8000],
            [-55.4920, -11.8120],
            [-55.5000, -11.8120],
            [-55.5000, -11.8000],
        ]
        updated = update_field_plot(
            self.user,
            self.plot,
            geojson_payload={"type": "Polygon", "coordinates": [new_ring]},
            collect_initial_satellite=False,
        )
        self.assertIsNone(updated.season_comparison_cycles)
        self.assertEqual(updated.season_comparison_start, "")
        self.assertEqual(updated.season_comparison_end, "")

    def test_task_status_endpoint_handles_states_and_company_isolation(self) -> None:
        url = reverse(
            "geomonitoring:erp_task_status",
            kwargs={"company_id": self.company.pk, "task_id": "task-abc-1"},
        )

        with patch("geomonitoring.views.erp_plots.AsyncResult") as async_cls:
            async_cls.return_value = SimpleNamespace(state="STARTED", result=None)
            resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "STARTED")

        with patch("geomonitoring.views.erp_plots.AsyncResult") as async_cls:
            async_cls.return_value = SimpleNamespace(
                state="FAILURE",
                result=RuntimeError("GEE timeout"),
            )
            resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "FAILURE")
        self.assertIn("GEE timeout", resp.json()["error"])

        with patch("geomonitoring.views.erp_plots.AsyncResult") as async_cls:
            async_cls.return_value = SimpleNamespace(
                state="SUCCESS",
                result={"company_id": self.company.pk + 999, "plot_id": self.plot.pk},
            )
            resp = self.client.get(url)
        self.assertEqual(resp.status_code, 404)

        with patch("geomonitoring.views.erp_plots.AsyncResult") as async_cls:
            async_cls.return_value = SimpleNamespace(
                state="SUCCESS",
                result={"company_id": self.company.pk, "plot_id": self.plot.pk, "seasons": []},
            )
            resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "SUCCESS")
        self.assertEqual(resp.json()["result"]["plot_id"], self.plot.pk)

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
