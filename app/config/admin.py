"""Simplified Portuguese Django Admin customization for `django-celery-beat`."""

from __future__ import annotations

from django.contrib import admin
from django_celery_beat.admin import PeriodicTaskAdmin, PeriodicTaskForm
from django_celery_beat.models import PeriodicTask

FRIENDLY_TASK_LABELS: dict[str, str] = {
    "geomonitoring.tasks.collect_weekly_satellite_task": (
        "Coleta semanal de satélite (NDVI, Radar SAR e MapBiomas)"
    ),
    "geomonitoring.tasks.sync_geo_layers_task": (
        "Sincronização de camadas geoespaciais (CAR, FUNAI, IBAMA, ICMBio, PRODES)"
    ),
    "geomonitoring.tasks.collect_initial_plot_satellite_task": (
        "Coleta inicial de satélite por talhão"
    ),
    "geomonitoring.tasks.compare_previous_seasons_task": (
        "Comparação de safras anteriores"
    ),
    "geomonitoring.tasks.fetch_optical_tile_layer_task": (
        "Geração de mapa de vigor (tiles Sentinel-2)"
    ),
    "barter.tasks.recalculate_all_companies_overdue_statuses_task": (
        "Recálculo diário de pedidos e CPRs vencidos (Barter)"
    ),
    "celery.backend_cleanup": "Limpeza automática de resultados antigos (Celery)",
}


class FriendlyPeriodicTaskForm(PeriodicTaskForm):
    """PeriodicTaskForm with Portuguese labels and human-readable task names."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)

        if "regtask" in self.fields:
            regtask_field = self.fields["regtask"]
            regtask_field.label = "Tarefa do sistema"
            regtask_field.help_text = (
                "Escolha a rotina automática que deseja agendar."
            )
            mapped_choices = []
            for value, label in regtask_field.choices:
                if not value:
                    mapped_choices.append((value, "--------- Selecione uma tarefa ---------"))
                else:
                    friendly = FRIENDLY_TASK_LABELS.get(value, label)
                    mapped_choices.append((value, friendly))
            regtask_field.choices = mapped_choices

        field_overrides = {
            "name": (
                "Nome do agendamento",
                "Ex.: Coleta semanal de satélite aos domingos.",
            ),
            "task": (
                "Identificador técnico da tarefa",
                "Preenchido automaticamente ao escolher a tarefa do sistema.",
            ),
            "enabled": (
                "Ativa",
                "Marque para executar automaticamente no agendamento.",
            ),
            "description": (
                "Descrição",
                "Observação opcional para a equipe administrativa.",
            ),
            "interval": (
                "Repetir a cada (Intervalo simples)",
                "Ex.: a cada 7 dias. Preencha APENAS Intervalo OU Horário fixo (deixe o outro vazio).",
            ),
            "crontab": (
                "Horário fixo (Crontab)",
                "Ex.: todo domingo às 03:00. Preencha APENAS Horário fixo OU Intervalo (deixe o outro vazio).",
            ),
            "start_time": (
                "Iniciar a partir de",
                "Opcional: data/hora de início da vigência.",
            ),
            "last_run_at": ("Última execução", ""),
            "one_off": (
                "Executar apenas uma vez",
                "Se marcado, desativa automaticamente após a primeira execução.",
            ),
        }
        for field_name, (label, help_text) in field_overrides.items():
            if field_name in self.fields:
                self.fields[field_name].label = label
                self.fields[field_name].help_text = help_text


class FriendlyPeriodicTaskAdmin(PeriodicTaskAdmin):
    """Cleaner Portuguese PeriodicTaskAdmin hiding low-level Celery routing fields."""

    form = FriendlyPeriodicTaskForm
    list_display = (
        "friendly_task_name",
        "enabled",
        "schedule_summary",
        "last_run_at",
        "one_off",
    )
    fieldsets = (
        (
            None,
            {
                "fields": ("name", "regtask", "enabled", "description"),
                "classes": ("extrapretty", "wide"),
            },
        ),
        (
            "Quando executar (preencha apenas Intervalo OU Horário fixo)",
            {
                "fields": ("interval", "crontab"),
                "classes": ("extrapretty", "wide"),
            },
        ),
        (
            "Opções avançadas",
            {
                "fields": (
                    "task",
                    "solar",
                    "clocked",
                    "start_time",
                    "last_run_at",
                    "one_off",
                    "args",
                    "kwargs",
                    "expires",
                    "expire_seconds",
                    "queue",
                    "exchange",
                    "routing_key",
                    "priority",
                    "headers",
                ),
                "classes": ("extrapretty", "wide", "collapse"),
            },
        ),
    )

    @admin.display(description="Tarefa agendada", ordering="name")
    def friendly_task_name(self, obj: PeriodicTask) -> str:
        task_label = FRIENDLY_TASK_LABELS.get(obj.task)
        if task_label:
            return f"{obj.name} — {task_label}"
        return obj.name

    @admin.display(description="Frequência / Horário")
    def schedule_summary(self, obj: PeriodicTask) -> str:
        if obj.interval_id:
            return f"Intervalo: {obj.interval}"
        if obj.crontab_id:
            return f"Horário fixo: {obj.crontab}"
        if obj.clocked_id:
            return f"Data única: {obj.clocked}"
        if obj.solar_id:
            return f"Solar: {obj.solar}"
        return "Sem agendamento"


if admin.site.is_registered(PeriodicTask):
    admin.site.unregister(PeriodicTask)
admin.site.register(PeriodicTask, FriendlyPeriodicTaskAdmin)
