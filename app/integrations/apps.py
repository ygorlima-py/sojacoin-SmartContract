"""App configuration for shared external integrations and Celery OCR autodiscovery."""

from django.apps import AppConfig


class IntegrationsConfig(AppConfig):
    """Register the integrations app so Celery discovers its background tasks."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "integrations"
