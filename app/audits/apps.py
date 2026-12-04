from django.apps import AppConfig


class AuditsConfig(AppConfig):
    """Configure audit status, auditor assignment, and report workflows."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "audits"
