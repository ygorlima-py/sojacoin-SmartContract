from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Polygon
from django.test import TestCase

from geomonitoring.models import FieldPlot, PlotOpticalObservation
from geomonitoring.services.season_history import (
    SeasonWindowConfig,
    build_season_ranges,
    compare_previous_seasons,
    split_into_windows,
)
from geomonitoring.utils.geometry import normalize_to_multipolygon
from integrations.satellite_types import IndexSummaryStats, OpticalObservationPayload

User = get_user_model()


class WindowEchoProvider:
    """Stub provider returning one valid scene per requested window."""

    provider_name = "echo"

    def __init__(self, ndvi: Decimal = Decimal("0.7000")) -> None:
        self.calls: list[tuple[date, date]] = []
        self.ndvi = ndvi

    def fetch_optical_observations(self, targets, window, *, cloud_score_threshold=None):
        self.calls.append((window.start_date, window.end_date))
        return [
            OpticalObservationPayload(
                plot_id=target.plot_id,
                window_start=window.start_date,
                window_end=window.end_date,
                acquired_date=window.end_date - timedelta(days=1)
                if window.end_date > window.start_date
                else window.end_date,
                total_pixels=100,
                valid_pixels=90,
                valid_pixel_pct=Decimal("90.00"),
                cloud_score_threshold=Decimal("0.65"),
                scale_m=20,
                buffer_applied_m=Decimal("-15.00"),
                ndvi=IndexSummaryStats(mean=self.ndvi),
            )
            for target in targets
        ]

    def fetch_sar_observations(self, targets, window):
        return []

    def fetch_land_use_history(self, targets, *, years=None):
        return []

    def fetch_farm_climate(self, targets, window):
        return []


class SeasonRangeTests(TestCase):
    def test_season_config_validation_and_year_crossing(self):
        crossing = SeasonWindowConfig.from_strings("09-01", "04-30")
        self.assertTrue(crossing.crosses_year)
        self.assertFalse(SeasonWindowConfig.from_strings("01-01", "12-31").crosses_year)
        with self.assertRaises(ValueError):
            SeasonWindowConfig.from_strings("13-01", "04-30")
        with self.assertRaises(ValueError):
            SeasonWindowConfig.from_strings("9/1", "04-30")

    def test_build_season_ranges_clips_ongoing_and_respects_custom_window(self):
        ranges = build_season_ranges(
            SeasonWindowConfig.from_strings("09-01", "04-30"),
            reference_date=date(2026, 12, 15),
            seasons_back=5,
        )
        self.assertEqual([r.label for r in ranges], ["2022/2023", "2023/2024", "2024/2025", "2025/2026", "2026/2027"])
        self.assertEqual(ranges[-1].end_date, date(2026, 12, 15))
        self.assertEqual(ranges[0].end_date, date(2023, 4, 30))

        # Reference in March: season starting in Sep of the same year has not begun yet.
        march = build_season_ranges(
            SeasonWindowConfig.from_strings("09-01", "04-30"),
            reference_date=date(2026, 3, 10),
            seasons_back=2,
        )
        self.assertEqual([r.label for r in march], ["2024/2025", "2025/2026"])
        self.assertEqual(march[-1].end_date, date(2026, 3, 10))

        # A custom same-year window (e.g. Oct-Feb crossing is also custom; here Nov-Mar).
        custom = build_season_ranges(
            SeasonWindowConfig.from_strings("11-15", "03-15"),
            reference_date=date(2026, 12, 15),
            seasons_back=1,
        )
        self.assertEqual(custom[0].start_date, date(2026, 11, 15))

    def test_split_into_windows_is_contiguous_and_non_overlapping(self):
        ranges = build_season_ranges(
            SeasonWindowConfig.from_strings("09-01", "09-30"),
            reference_date=date(2026, 12, 15),
            seasons_back=1,
        )
        windows = split_into_windows(ranges[0], step_days=15)
        self.assertEqual(len(windows), 2)
        self.assertEqual(windows[0].start_date, date(2026, 9, 1))
        self.assertEqual(windows[0].end_date, date(2026, 9, 15))
        self.assertEqual(windows[1].start_date, date(2026, 9, 16))
        self.assertEqual(windows[1].end_date, date(2026, 9, 30))


class CompareSeasonsServiceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="season_user", password="secret")
        cls.plot = FieldPlot.objects.create(
            created_by=cls.user,
            name="Talhão Histórico",
            geom=normalize_to_multipolygon(
                Polygon(
                    (
                        (-63.1700, -9.2450),
                        (-63.1650, -9.2450),
                        (-63.1650, -9.2500),
                        (-63.1700, -9.2500),
                        (-63.1700, -9.2450),
                    ),
                    srid=4326,
                )
            ),
        )

    def test_fetches_missing_windows_once_and_uses_cache_afterwards(self):
        provider = WindowEchoProvider()
        config = SeasonWindowConfig.from_strings("10-01", "11-29")
        kwargs = dict(
            seasons_back=2,
            window=config,
            step_days=30,
            reference_date=date(2026, 12, 15),
            provider=provider,
        )
        first = compare_previous_seasons(self.plot, **kwargs)
        self.assertEqual(first.windows_total, 4)
        self.assertEqual(first.windows_fetched, 4)
        self.assertEqual(first.windows_cached, 0)
        self.assertEqual(len(first.seasons), 2)
        self.assertEqual(first.seasons[-1].peak_ndvi, Decimal("0.7000"))
        self.assertEqual(first.seasons[-1].usable_observations, 2)
        self.assertEqual(
            PlotOpticalObservation.objects.filter(
                field_plot=self.plot,
                series_kind=PlotOpticalObservation.SeriesKind.SEASON_HISTORY,
            ).count(),
            4,
        )
        self.assertEqual(
            PlotOpticalObservation.objects.filter(
                field_plot=self.plot,
                series_kind=PlotOpticalObservation.SeriesKind.MONITORING,
            ).count(),
            0,
        )

        provider.calls.clear()
        second = compare_previous_seasons(self.plot, **kwargs)
        self.assertEqual(second.windows_cached, 4)
        self.assertEqual(second.windows_fetched, 0)
        self.assertEqual(provider.calls, [])

        forced = compare_previous_seasons(self.plot, force_refresh=True, **kwargs)
        self.assertEqual(forced.windows_fetched, 4)

    def test_rejects_invalid_parameters(self):
        with self.assertRaises(ValueError):
            compare_previous_seasons(self.plot, seasons_back=0, provider=WindowEchoProvider())
        with self.assertRaises(ValueError):
            compare_previous_seasons(self.plot, step_days=1, provider=WindowEchoProvider())
