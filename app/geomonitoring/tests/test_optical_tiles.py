"""Tests for on-demand Sentinel-2 optical tile service and cache."""

from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Polygon
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from companies.models import Company, CompanyMembership, MembershipRole
from geomonitoring.models import FarmProperty, FieldPlot, PlotOpticalObservation
from geomonitoring.services.optical_tiles import (
    get_active_optical_tile_task_id,
    get_plot_optical_tile_layer,
    list_plot_clean_optical_dates,
    resolve_optical_tile_window,
)
from geomonitoring.tasks import fetch_optical_tile_layer_task
from geomonitoring.utils.geometry import normalize_to_multipolygon
from integrations.satellite_types import OpticalTileLayerPayload, SatellitePayloadError

User = get_user_model()


class OpticalTileServiceTests(TestCase):
    """Verify date listing, window resolution, GEE delegation, and Redis cache reuse."""

    def setUp(self) -> None:
        cache.clear()
        self.user = User.objects.create_user(
            username="tiles_user",
            email="tiles@sojacoin.test",
            password="test-password-123",
        )
        self.company = Company.objects.create(
            legal_name="Fazenda Tiles Ltda",
            trade_name="Fazenda Tiles",
            cnpj="11222333000181",
        )
        self.grantor = User.objects.create_user(
            username="tiles_grantor",
            email="tiles-grantor@sojacoin.test",
            password="test-password-123",
        )
        membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.user,
        )
        MembershipRole.objects.create(
            membership=membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=self.grantor,
        )
        self.farm = FarmProperty.objects.create(
            company=self.company,
            created_by=self.user,
            name="Fazenda Modelo",
        )
        self.geom = normalize_to_multipolygon(
            Polygon(
                (
                    (-55.72, -12.54),
                    (-55.71, -12.54),
                    (-55.71, -12.55),
                    (-55.72, -12.55),
                    (-55.72, -12.54),
                )
            )
        )
        self.plot = FieldPlot.objects.create(
            farm_property=self.farm,
            created_by=self.user,
            name="Talhão 01",
            geom=self.geom,
            area_ha=Decimal("100.0000"),
            is_monitoring_active=True,
        )

    def tearDown(self) -> None:
        cache.clear()

    def test_list_plot_clean_optical_dates_filters_cloudy_and_deduplicates(self) -> None:
        PlotOpticalObservation.objects.create(
            field_plot=self.plot,
            series_kind=PlotOpticalObservation.SeriesKind.MONITORING,
            observed_at=date(2026, 12, 1),
            window_start=date(2026, 11, 25),
            window_end=date(2026, 12, 1),
            valid_pixel_pct=Decimal("0.00"),
            ndvi_mean=None,
        )
        PlotOpticalObservation.objects.create(
            field_plot=self.plot,
            series_kind=PlotOpticalObservation.SeriesKind.MONITORING,
            observed_at=date(2026, 12, 8),
            window_start=date(2026, 12, 2),
            window_end=date(2026, 12, 8),
            valid_pixel_pct=Decimal("88.50"),
            ndvi_mean=Decimal("0.7420"),
        )
        PlotOpticalObservation.objects.create(
            field_plot=self.plot,
            series_kind=PlotOpticalObservation.SeriesKind.SEASON_HISTORY,
            observed_at=date(2026, 12, 8),
            window_start=date(2026, 12, 2),
            window_end=date(2026, 12, 8),
            valid_pixel_pct=Decimal("88.50"),
            ndvi_mean=Decimal("0.7420"),
        )

        dates = list_plot_clean_optical_dates(self.plot)
        self.assertEqual(len(dates), 1)
        self.assertEqual(dates[0]["date"], "2026-12-08")
        self.assertEqual(dates[0]["valid_pixel_pct"], 88.5)
        self.assertAlmostEqual(dates[0]["ndvi_mean"], 0.742, places=3)

    def test_resolve_window_uses_stored_bounds_or_7_day_fallback(self) -> None:
        PlotOpticalObservation.objects.create(
            field_plot=self.plot,
            series_kind=PlotOpticalObservation.SeriesKind.MONITORING,
            observed_at=date(2026, 12, 8),
            window_start=date(2026, 12, 2),
            window_end=date(2026, 12, 8),
            valid_pixel_pct=Decimal("90.00"),
            ndvi_mean=Decimal("0.7500"),
        )

        stored_window = resolve_optical_tile_window(self.plot, date(2026, 12, 8))
        self.assertEqual(stored_window.start_date, date(2026, 12, 2))
        self.assertEqual(stored_window.end_date, date(2026, 12, 8))

        fallback_window = resolve_optical_tile_window(self.plot, date(2026, 12, 15))
        self.assertEqual(fallback_window.start_date, date(2026, 12, 9))
        self.assertEqual(fallback_window.end_date, date(2026, 12, 15))

    def test_get_plot_optical_tile_layer_caches_provider_result(self) -> None:
        payload = OpticalTileLayerPayload(
            plot_id=str(self.plot.pk),
            index_name="ndvi",
            window_start=date(2026, 12, 9),
            window_end=date(2026, 12, 15),
            tile_url="https://earthengine.googleapis.com/v1/maps/abc/tiles/{z}/{x}/{y}",
            scene_count=2,
            latest_scene_id="S2A_MSIL2A_20261214",
            min_value=-0.1,
            max_value=0.9,
            palette=["#991b1b", "#16a34a"],
        )
        provider = MagicMock()
        provider.fetch_optical_tile_layer.return_value = payload

        first = get_plot_optical_tile_layer(
            self.plot,
            observation_date=date(2026, 12, 15),
            index_name="ndvi",
            provider=provider,
        )
        second = get_plot_optical_tile_layer(
            self.plot,
            observation_date=date(2026, 12, 15),
            index_name="ndvi",
            provider=provider,
        )

        self.assertEqual(first, payload)
        self.assertEqual(second, payload)
        provider.fetch_optical_tile_layer.assert_called_once()

    def test_get_plot_optical_tile_layer_rejects_invalid_index(self) -> None:
        with self.assertRaises(SatellitePayloadError):
            get_plot_optical_tile_layer(
                self.plot,
                observation_date=date(2026, 12, 15),
                index_name="invalid",  # type: ignore[arg-type]
            )

    def test_erp_plot_optical_tiles_view_and_detail_tabs(self) -> None:
        PlotOpticalObservation.objects.create(
            field_plot=self.plot,
            series_kind=PlotOpticalObservation.SeriesKind.MONITORING,
            observed_at=date(2026, 12, 8),
            window_start=date(2026, 12, 2),
            window_end=date(2026, 12, 8),
            valid_pixel_pct=Decimal("92.00"),
            ndvi_mean=Decimal("0.7600"),
        )
        self.client.force_login(self.user)

        detail_url = reverse(
            "geomonitoring:erp_plot_detail",
            kwargs={"company_id": self.company.pk, "plot_id": self.plot.pk},
        )
        detail_resp = self.client.get(detail_url)
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, "data-plot-map-panel")
        self.assertContains(detail_resp, 'data-map-tab="compliance"')
        self.assertContains(detail_resp, 'data-map-tab="vigor"')
        self.assertContains(detail_resp, "data-vigor-modal")
        self.assertContains(detail_resp, "data-vigor-modal-map")
        self.assertContains(detail_resp, "data-vigor-modal-index")
        self.assertContains(detail_resp, "2026-12-08")

        tiles_url = reverse(
            "geomonitoring:erp_plot_optical_tiles",
            kwargs={"company_id": self.company.pk, "plot_id": self.plot.pk},
        )
        bad_index = self.client.get(tiles_url, {"index": "unknown", "date": "2026-12-08"})
        self.assertEqual(bad_index.status_code, 400)

        bad_date = self.client.get(tiles_url, {"index": "ndvi", "date": "invalid-date"})
        self.assertEqual(bad_date.status_code, 400)

        expected = OpticalTileLayerPayload(
            plot_id=str(self.plot.pk),
            index_name="ndvi",
            window_start=date(2026, 12, 2),
            window_end=date(2026, 12, 8),
            tile_url="https://earthengine.googleapis.com/v1/maps/xyz/tiles/{z}/{x}/{y}",
            scene_count=1,
            latest_scene_id="S2A_MSIL2A_20261206",
            min_value=-0.1,
            max_value=0.9,
            palette=["#991b1b", "#16a34a"],
        )
        with patch(
            "geomonitoring.views.erp_plots.get_plot_optical_tile_layer",
            return_value=expected,
        ) as mocked_tiles, override_settings(CELERY_TASK_ALWAYS_EAGER=True):
            ok_resp = self.client.get(tiles_url, {"index": "ndvi", "date": "2026-12-08"})

        self.assertEqual(ok_resp.status_code, 200)
        body = ok_resp.json()
        self.assertEqual(body["tile_url"], expected.tile_url)
        self.assertEqual(body["index_name"], "ndvi")
        mocked_tiles.assert_called_once()

        with (
            patch(
                "geomonitoring.views.erp_plots.fetch_optical_tile_layer_task.delay",
                return_value=MagicMock(id="optical-tile-task-1"),
            ) as mocked_delay,
            patch("geomonitoring.views.erp_plots.AsyncResult") as mocked_async,
            override_settings(CELERY_TASK_ALWAYS_EAGER=False),
        ):
            mocked_async.return_value.state = "PENDING"
            queued_resp = self.client.get(tiles_url, {"index": "ndvi", "date": "2026-12-08"})
            reused_resp = self.client.get(tiles_url, {"index": "ndvi", "date": "2026-12-08"})

        self.assertEqual(queued_resp.status_code, 202)
        self.assertEqual(queued_resp.json()["task_id"], "optical-tile-task-1")
        self.assertIn("/tasks/optical-tile-task-1/", queued_resp.json()["status_url"])
        self.assertEqual(reused_resp.status_code, 202)
        self.assertEqual(reused_resp.json()["task_id"], "optical-tile-task-1")
        mocked_delay.assert_called_once()

        with patch(
            "geomonitoring.tasks.get_plot_optical_tile_layer",
            return_value=expected,
        ):
            task_result = fetch_optical_tile_layer_task(
                self.plot.pk,
                observation_date_iso="2026-12-08",
                index_name="ndvi",
                company_id=self.company.pk,
            )
        self.assertTrue(task_result["found"])
        self.assertEqual(task_result["tile_url"], expected.tile_url)
        window = resolve_optical_tile_window(self.plot, date(2026, 12, 8))
        self.assertIsNone(get_active_optical_tile_task_id(self.plot.pk, window, "ndvi"))
