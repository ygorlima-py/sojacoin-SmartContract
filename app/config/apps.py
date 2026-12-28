"""Custom AppConfig overrides for third-party apps."""

import datetime

from django_celery_beat.apps import BeatConfig


def _install_exclusive_schedule_patch(schedulers_module) -> None:
    """Ensure ModelEntry clears mutually exclusive schedule/expiry fields on update."""
    current_unpack = schedulers_module.ModelEntry._unpack_fields
    if getattr(current_unpack, "_sojacoin_exclusive_schedule", False):
        return

    orig_unpack_fields = current_unpack.__func__

    def _exclusive_schedule_unpack_fields(
        cls,
        schedule,
        args=None,
        kwargs=None,
        relative=None,
        options=None,
        **entry,
    ):
        fields = orig_unpack_fields(
            cls,
            schedule,
            args=args,
            kwargs=kwargs,
            relative=relative,
            options=options,
            **entry,
        )
        # PeriodicTask.validate_unique() rejects multiple non-null schedule FKs when switching types.
        for _schedule_type, _model_type, model_field in cls.model_schedules:
            fields.setdefault(model_field, None)
        if fields.get("expire_seconds") is not None:
            fields.setdefault("expires", None)
        elif fields.get("expires") is not None:
            fields["expire_seconds"] = None
        return fields

    _exclusive_schedule_unpack_fields._sojacoin_exclusive_schedule = True
    schedulers_module.ModelEntry._unpack_fields = classmethod(
        _exclusive_schedule_unpack_fields
    )


class DjangoCeleryBeatConfig(BeatConfig):
    """Preserve AutoField primary keys and Django 6.1 compatibility for django-celery-beat 2.1.0."""

    default_auto_field = "django.db.models.AutoField"

    def ready(self) -> None:
        """Apply TimeZoneField.CHOICES, zoneinfo, and schedule-switch shims for django-celery-beat 2.1.0."""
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
        _install_exclusive_schedule_patch(schedulers)

        import config.admin  # noqa: F401
