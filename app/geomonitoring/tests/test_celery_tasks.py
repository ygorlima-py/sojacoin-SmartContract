"""Tests for geomonitoring Celery tasks, Beat schedules, and post-commit queuing."""

from datetime import date
from decimal import Decimal
import json
from unittest.mock import patch

from celery.schedules import crontab
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings

from companies.models import Company, CompanyMembership, MembershipRole
from geomonitoring.services import (
    clear_active_season_job,
    create_farm_property,
    create_field_plots_from_geojson,
    get_active_season_job,
    set_active_season_job,
    update_field_plot,
)
from geomonitoring.tasks import (
    collect_initial_plot_satellite_task,
    collect_weekly_satellite_task,
    compare_previous_seasons_task,
    sync_geo_layers_task,
)
from geomonitoring.types import (
    ActiveSeasonJob,
    FarmPropertyInput,
    GeoLayerBatchSyncResult,
    GeoLayerSyncResult,
    SatelliteSyncSummary,
    ScheduledCollectionResult,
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


class GeomonitoringCeleryTasksTests(TestCase):
    """Verify Celery task wrappers, Beat schedule definitions, and on_commit queuing."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.granter = User.objects.create_user(username="celery_granter", password="secret")
        cls.user = User.objects.create_user(username="celery_user", password="secret")
        cls.company = Company.objects.create(
            legal_name="Celery Agro Ltda",
            trade_name="Celery Agro",
            cnpj="88111222000177",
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
            FarmPropertyInput(name="Fazenda Celery", municipality="Sorriso", state_uf="MT"),
            company_id=cls.company.pk,
        )

    def test_beat_schedule_contains_crontab_entries(self) -> None:
        schedule = settings.CELERY_BEAT_SCHEDULE
        self.assertIn("geomonitoring-weekly-satellite", schedule)
        self.assertIn("geomonitoring-sync-geo-layers", schedule)
        self.assertEqual(
            schedule["geomonitoring-weekly-satellite"]["task"],
            "geomonitoring.tasks.collect_weekly_satellite_task",
        )
        self.assertIsInstance(schedule["geomonitoring-weekly-satellite"]["schedule"], crontab)
        self.assertEqual(
            schedule["geomonitoring-sync-geo-layers"]["task"],
            "geomonitoring.tasks.sync_geo_layers_task",
        )
        self.assertIsInstance(schedule["geomonitoring-sync-geo-layers"]["schedule"], crontab)

    def test_collect_weekly_satellite_task_delegates_and_summarizes(self) -> None:
        fake = ScheduledCollectionResult(
            plots_processed=4,
            farms_processed=2,
            optical_saved=4,
            sar_saved=8,
            land_use_saved=0,
            climate_saved=2,
            failed_batches=0,
        )
        with patch(
            "geomonitoring.tasks.run_scheduled_satellite_collection",
            return_value=fake,
        ) as mocked_run:
            summary = collect_weekly_satellite_task()

        mocked_run.assert_called_once_with()
        self.assertEqual(summary["plots_processed"], 4)
        self.assertEqual(summary["optical_saved"], 4)
        self.assertEqual(summary["climate_saved"], 2)

    def test_sync_geo_layers_task_delegates_and_summarizes(self) -> None:
        fake = GeoLayerBatchSyncResult(
            results=(
                GeoLayerSyncResult(
                    layer="car",
                    fetched_count=8,
                    created_count=5,
                    updated_count=2,
                    deactivated_count=1,
                ),
            ),
            failures=(),
            skipped_layers=("prodes",),
        )
        with patch(
            "geomonitoring.tasks.sync_all_reference_layers",
            return_value=fake,
        ) as mocked_sync:
            summary = sync_geo_layers_task()

        mocked_sync.assert_called_once_with()
        self.assertEqual(summary["layers_succeeded"], 1)
        self.assertEqual(summary["layers_skipped"], 1)
        self.assertEqual(summary["created"], 5)
        self.assertEqual(summary["updated"], 2)
        self.assertEqual(summary["deactivated"], 1)

    def test_collect_initial_plot_satellite_task_runs_for_plot_ids(self) -> None:
        geojson = json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"name": "Talhão Task 1"},
                        "geometry": {"type": "Polygon", "coordinates": [RING_A]},
                    }
                ],
            }
        )
        plot = create_field_plots_from_geojson(
            self.user,
            geojson,
            farm_property=self.farm,
            collect_initial_satellite=False,
        ).plots[0]

        with patch(
            "geomonitoring.tasks.trigger_initial_plot_collection",
            return_value=SatelliteSyncSummary(
                optical_saved=3,
                sar_saved=2,
                land_use_saved=5,
                climate_saved=1,
            ),
        ) as mocked_trigger:
            summary = collect_initial_plot_satellite_task([plot.pk], window_days=90)

        mocked_trigger.assert_called_once()
        self.assertEqual(summary["plots_found"], 1)
        self.assertEqual(summary["optical_saved"], 3)
        self.assertEqual(summary["land_use_saved"], 5)

    def test_compare_previous_seasons_task_serializes_with_company_id(self) -> None:
        geojson = json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"name": "Talhão Safra Task"},
                        "geometry": {"type": "Polygon", "coordinates": [RING_A]},
                    }
                ],
            }
        )
        plot = create_field_plots_from_geojson(
            self.user,
            geojson,
            farm_property=self.farm,
            collect_initial_satellite=False,
        ).plots[0]

        fake = SeasonComparisonResult(
            plot_id=plot.pk,
            windows_total=5,
            windows_cached=2,
            windows_fetched=3,
            seasons=[
                SeasonCurve(
                    season=SeasonRange(
                        label="2025/2026",
                        start_date=date(2025, 9, 1),
                        end_date=date(2026, 4, 30),
                    ),
                    observations=[],
                    peak_ndvi=Decimal("0.8100"),
                    peak_ndvi_date=date(2026, 1, 15),
                    mean_ndvi=Decimal("0.6400"),
                    usable_observations=8,
                )
            ],
        )
        with patch(
            "geomonitoring.tasks.compare_previous_seasons",
            return_value=fake,
        ) as mocked_compare:
            payload = compare_previous_seasons_task(
                plot.pk,
                seasons_back=2,
                season_start="09-01",
                season_end="04-30",
            )

        mocked_compare.assert_called_once()
        self.assertEqual(payload["plot_id"], plot.pk)
        self.assertEqual(payload["company_id"], self.company.pk)
        self.assertEqual(payload["seasons"][0]["label"], "2025/2026")
        plot.refresh_from_db()
        self.assertEqual(plot.season_comparison_cycles, 2)
        self.assertEqual(plot.season_comparison_start, "09-01")
        self.assertEqual(plot.season_comparison_end, "04-30")

        with patch("geomonitoring.tasks.compare_previous_seasons", return_value=fake):
            compare_previous_seasons_task(
                plot.pk,
                seasons_back=5,
                season_start="10-01",
                season_end="05-31",
            )
        plot.refresh_from_db()
        self.assertEqual(plot.season_comparison_cycles, 5)
        self.assertEqual(plot.season_comparison_start, "10-01")
        self.assertEqual(plot.season_comparison_end, "05-31")

    def test_compare_previous_seasons_task_clears_lock_on_error_and_mismatch(self) -> None:
        cache.clear()
        geojson = json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"name": "Talhão Lock"},
                        "geometry": {"type": "Polygon", "coordinates": [RING_A]},
                    }
                ],
            }
        )
        plot = create_field_plots_from_geojson(
            self.user,
            geojson,
            farm_property=self.farm,
            collect_initial_satellite=False,
        ).plots[0]

        set_active_season_job(
            plot.pk,
            ActiveSeasonJob(
                task_id="other-task-id",
                company_id=self.company.pk,
                seasons_back=5,
                season_start="09-01",
                season_end="04-30",
            ),
        )
        # Mismatched task_id must not clear a newer active job.
        clear_active_season_job(plot.pk, task_id="stale-task-id")
        self.assertIsNotNone(get_active_season_job(plot.pk))

        set_active_season_job(
            plot.pk,
            ActiveSeasonJob(
                task_id="failing-task-id",
                company_id=self.company.pk,
                seasons_back=3,
                season_start="09-01",
                season_end="04-30",
            ),
        )
        with patch.object(
            compare_previous_seasons_task.request,
            "id",
            "failing-task-id",
            create=True,
        ):
            with patch(
                "geomonitoring.tasks.compare_previous_seasons",
                side_effect=RuntimeError("boom"),
            ):
                with self.assertRaises(RuntimeError):
                    compare_previous_seasons_task(plot.pk, seasons_back=3)

        self.assertIsNone(get_active_season_job(plot.pk))

    @override_settings(GEOMONITORING_AUTO_COLLECT_ON_SAVE=True)
    def test_plot_save_and_update_queue_initial_celery_task_on_commit(self) -> None:
        geojson = json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"name": "Talhão Auto Enqueue"},
                        "geometry": {"type": "Polygon", "coordinates": [RING_A]},
                    }
                ],
            }
        )

        with patch("geomonitoring.tasks.collect_initial_plot_satellite_task.delay") as mocked_delay:
            with self.captureOnCommitCallbacks(execute=True):
                created = create_field_plots_from_geojson(
                    self.user,
                    geojson,
                    farm_property=self.farm,
                ).plots[0]

        mocked_delay.assert_called_once_with([created.pk], window_days=90)

        with patch("geomonitoring.tasks.collect_initial_plot_satellite_task.delay") as mocked_delay:
            with self.captureOnCommitCallbacks(execute=True):
                update_field_plot(
                    self.user,
                    created,
                    name="Talhão Auto Atualizado",
                )

        mocked_delay.assert_called_once_with([created.pk], window_days=90)

        with patch(
            "geomonitoring.tasks.collect_initial_plot_satellite_task.delay",
            side_effect=RuntimeError("redis offline"),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                # Broker outage must not abort plot creation/update.
                updated = update_field_plot(self.user, created, name="Talhão Sem Broker")

        self.assertEqual(updated.name, "Talhão Sem Broker")
