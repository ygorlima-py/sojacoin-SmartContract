"""Django application configuration for the conversational AI agents app."""

from django.apps import AppConfig


class AgentsConfig(AppConfig):
    """Register the agents app, its models, admin, and Celery tasks."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "agents"
    verbose_name = "Agentes"
