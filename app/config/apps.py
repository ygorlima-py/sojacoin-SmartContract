"""Custom AppConfig overrides for third-party apps."""

from django_celery_beat.apps import BeatConfig


class DjangoCeleryBeatConfig(BeatConfig):
    """Preserve AutoField primary keys and TimeZoneField.CHOICES for django-celery-beat 2.1.0."""

    default_auto_field = "django.db.models.AutoField"

    def ready(self) -> None:
        """Expose `TimeZoneField.CHOICES` expected by `django-celery-beat` 2.1.0."""
        super().ready()
        from timezone_field import TimeZoneField

        if not hasattr(TimeZoneField, "CHOICES") and hasattr(TimeZoneField, "default_choices"):
            TimeZoneField.CHOICES = TimeZoneField.default_choices

        import config.admin  # noqa: F401
