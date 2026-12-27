"""Tests for Celery Beat scheduler compatibility shims and PeriodicTask admin."""

from datetime import timedelta
from unittest.mock import patch

from celery import current_app
from celery.schedules import crontab, schedule
from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from django_celery_beat.models import CrontabSchedule, IntervalSchedule, PeriodicTask
from django_celery_beat.schedulers import DatabaseScheduler, ModelEntry

User = get_user_model()


class DjangoCeleryBeatEntryAndAdminTests(TestCase):
    """Verify ModelEntry schedule transitions and Portuguese PeriodicTask admin views."""

    def test_from_entry_switches_between_interval_and_crontab_and_clears_stale_expires(self) -> None:
        interval = IntervalSchedule.objects.create(every=7, period=IntervalSchedule.DAYS)
        stale_expires = timezone.now() + timedelta(hours=6)
        task = PeriodicTask.objects.create(
            name="geomonitoring-weekly-satellite",
            task="geomonitoring.tasks.collect_weekly_satellite_task",
            interval=interval,
            expires=stale_expires,
            enabled=True,
        )

        # Switching IntervalSchedule -> crontab must clear interval and stale expires.
        entry = ModelEntry.from_entry(
            task.name,
            app=current_app,
            task="geomonitoring.tasks.collect_weekly_satellite_task",
            schedule=crontab(day_of_week="sun", hour=3, minute=0),
            options={"expire_seconds": 43200},
        )
        task.refresh_from_db()
        self.assertIsNone(task.interval_id)
        self.assertIsNotNone(task.crontab_id)
        self.assertIsNone(task.expires)
        self.assertEqual(task.expire_seconds, 43200)
        self.assertEqual(entry.model.crontab.day_of_week, "sun")

        # Switching back CrontabSchedule -> interval must clear crontab as well.
        ModelEntry.from_entry(
            task.name,
            app=current_app,
            task="geomonitoring.tasks.collect_weekly_satellite_task",
            schedule=schedule(timedelta(days=7)),
        )
        task.refresh_from_db()
        self.assertIsNotNone(task.interval_id)
        self.assertIsNone(task.crontab_id)

    def test_friendly_periodic_task_admin_views_render(self) -> None:
        staff = User.objects.create_superuser(
            username="beat_admin",
            email="beat@example.com",
            password="secret",
        )
        self.client.force_login(staff)

        cron = CrontabSchedule.objects.create(minute="0", hour="3", day_of_week="sun")
        task = PeriodicTask.objects.create(
            name="geomonitoring-weekly-satellite",
            task="geomonitoring.tasks.collect_weekly_satellite_task",
            crontab=cron,
            enabled=True,
        )

        changelist_url = reverse("admin:django_celery_beat_periodictask_changelist")
        change_url = reverse("admin:django_celery_beat_periodictask_change", args=[task.pk])

        self.assertEqual(self.client.get(changelist_url).status_code, 200)
        self.assertEqual(self.client.get(change_url).status_code, 200)

        # Calling ready() again must remain idempotent and preserve exclusivity.
        from django.apps import apps

        apps.get_app_config("django_celery_beat").ready()
        task.interval = IntervalSchedule.objects.create(every=7, period=IntervalSchedule.DAYS)
        task.crontab = None
        task.save()
        ModelEntry.from_entry(
            task.name,
            app=current_app,
            task="geomonitoring.tasks.collect_weekly_satellite_task",
            schedule=crontab(day_of_week="sun", hour=3, minute=0),
        )
        task.refresh_from_db()
        self.assertIsNone(task.interval_id)
        self.assertIsNotNone(task.crontab_id)


class DjangoCeleryBeatSchedulerTests(TransactionTestCase):
    """Run DatabaseScheduler in autocommit mode because sync()/schedule_changed() calls close_old_connections."""

    def test_database_scheduler_migrates_legacy_interval_entries_and_ticks_due_task(self) -> None:
        legacy_interval = IntervalSchedule.objects.create(every=7, period=IntervalSchedule.DAYS)
        for name, task_path in (
            ("geomonitoring-weekly-satellite", "geomonitoring.tasks.collect_weekly_satellite_task"),
            ("geomonitoring-sync-geo-layers", "geomonitoring.tasks.sync_geo_layers_task"),
            ("celery.backend_cleanup", "celery.backend_cleanup"),
        ):
            PeriodicTask.objects.create(
                name=name,
                task=task_path,
                interval=legacy_interval,
                enabled=True,
            )

        scheduler = DatabaseScheduler(app=current_app)
        try:
            with patch("django_celery_beat.schedulers.logger.exception") as mocked_log_exc:
                scheduler.setup_schedule()
            mocked_log_exc.assert_not_called()

            weekly = PeriodicTask.objects.get(name="geomonitoring-weekly-satellite")
            layers = PeriodicTask.objects.get(name="geomonitoring-sync-geo-layers")
            cleanup = PeriodicTask.objects.get(name="celery.backend_cleanup")
            barter_overdue = PeriodicTask.objects.get(name="barter-daily-overdue-recalculation")

            self.assertIsNone(weekly.interval_id)
            self.assertIsNotNone(weekly.crontab_id)
            self.assertIsNone(layers.interval_id)
            self.assertIsNotNone(layers.crontab_id)
            self.assertIsNone(cleanup.interval_id)
            self.assertIsNotNone(cleanup.crontab_id)
            self.assertEqual(cleanup.expire_seconds, 43200)
            self.assertIsNone(barter_overdue.interval_id)
            self.assertIsNotNone(barter_overdue.crontab_id)

            # Force weekly entry overdue by 8 days so DatabaseScheduler dispatches and syncs it cleanly.
            PeriodicTask.objects.filter(pk=weekly.pk).update(
                last_run_at=timezone.now() - timedelta(days=8)
            )
            scheduler._schedule = scheduler.all_as_schedule()
            with patch.object(scheduler, "apply_async") as mocked_apply:
                scheduler.tick()
            mocked_apply.assert_called()
            dispatched_names = [call.args[0].name for call in mocked_apply.call_args_list]
            self.assertIn("geomonitoring-weekly-satellite", dispatched_names)

            scheduler.sync()
            weekly.refresh_from_db()
            self.assertGreaterEqual(weekly.total_run_count, 1)
            self.assertIsNotNone(weekly.last_run_at)
        finally:
            scheduler.close()
