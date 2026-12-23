"""Custom AppConfig overrides for third-party apps."""

import datetime

from django_celery_beat.apps import BeatConfig


class DjangoCeleryBeatConfig(BeatConfig):
    """Preserve AutoField primary keys and Django 6.1 compatibility for django-celery-beat 2.1.0."""

    default_auto_field = "django.db.models.AutoField"

    def ready(self) -> None:
        """Apply TimeZoneField.CHOICES and zoneinfo compatibility shims for django-celery-beat 2.1.0."""
        super().ready()
        from django.conf import settings
        from django_celery_beat import schedulers, tzcrontab
        from timezone_field import TimeZoneField

        if not hasattr(TimeZoneField, "CHOICES") and hasattr(TimeZoneField, "default_choices"):
            TimeZoneField.CHOICES = TimeZoneField.default_choices

        def _zoneinfo_safe_default_now(entry_self):
            if getattr(settings, "DJANGO_CELERY_BEAT_TZ_AWARE", True):
                now = entry_self.app.now()
                if hasattr(now.tzinfo, "localize"):
                    return now.tzinfo.localize(now.replace(tzinfo=None))
                return now
            return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)

        def _zoneinfo_safe_crontab_now(crontab_self):
            utc_now = datetime.datetime.now(datetime.timezone.utc)
            if hasattr(crontab_self.tz, "normalize"):
                return crontab_self.tz.normalize(utc_now)
            return utc_now.astimezone(crontab_self.tz)

        schedulers.ModelEntry._default_now = _zoneinfo_safe_default_now
        tzcrontab.TzAwareCrontab.nowfunc = _zoneinfo_safe_crontab_now

        import config.admin  # noqa: F401
