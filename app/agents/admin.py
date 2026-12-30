"""Django admin registrations for ``agents`` models."""

from __future__ import annotations

from django.contrib import admin
from django.http import HttpRequest

from agents.models import AgentMessage, AgentRun, AgentThread


@admin.register(AgentThread)
class AgentThreadAdmin(admin.ModelAdmin):
    """Admin interface for tenant- and user-scoped AI conversation threads."""

    list_display = (
        "id",
        "display_title",
        "agent_key",
        "company",
        "user",
        "is_archived",
        "last_message_at",
        "created_at",
    )
    list_filter = ("agent_key", "is_archived", "company")
    list_select_related = ("company", "user")
    search_fields = (
        "id",
        "title",
        "user__username",
        "user__email",
        "company__legal_name",
        "company__trade_name",
    )
    readonly_fields = (
        "id",
        "archived_at",
        "last_message_at",
        "created_at",
        "updated_at",
    )
    raw_id_fields = ("company", "user")

    def get_readonly_fields(
        self,
        request: HttpRequest,
        obj: AgentThread | None = None,
    ) -> tuple[str, ...]:
        """Keep a thread's company, user, and agent binding immutable after creation."""

        if obj is not None:
            return (*self.readonly_fields, "company", "user", "agent_key")
        return self.readonly_fields


@admin.register(AgentRun)
class AgentRunAdmin(admin.ModelAdmin):
    """Admin interface for tracking asynchronous AI agent runs and cancellations."""

    list_display = (
        "id",
        "thread",
        "user",
        "company",
        "status",
        "cancel_requested",
        "celery_task_id",
        "started_at",
        "finished_at",
        "created_at",
    )
    list_filter = ("status", "cancel_requested", "company")
    list_select_related = ("thread", "company", "user")
    search_fields = (
        "id",
        "celery_task_id",
        "thread__id",
        "thread__title",
        "user__username",
        "user__email",
        "error_code",
    )
    readonly_fields = (
        "id",
        "cancel_requested_at",
        "started_at",
        "finished_at",
        "telemetry",
        "pending_approval",
        "created_at",
        "updated_at",
    )
    raw_id_fields = ("thread", "company", "user")

    def get_readonly_fields(
        self,
        request: HttpRequest,
        obj: AgentRun | None = None,
    ) -> tuple[str, ...]:
        """Keep run-to-thread and actor bindings immutable once persisted."""

        if obj is not None:
            return (*self.readonly_fields, "thread", "company", "user")
        return self.readonly_fields


@admin.register(AgentMessage)
class AgentMessageAdmin(admin.ModelAdmin):
    """Admin interface for durable user-facing agent conversation transcripts."""

    list_display = (
        "id",
        "thread",
        "sequence",
        "role",
        "short_content",
        "run",
        "created_at",
    )
    list_filter = ("role",)
    list_select_related = ("thread", "run")
    search_fields = (
        "id",
        "content",
        "thread__id",
        "thread__title",
        "run__id",
    )
    readonly_fields = (
        "id",
        "created_at",
        "updated_at",
    )
    raw_id_fields = ("thread", "run")

    @admin.display(description="Conteúdo")
    def short_content(self, obj: AgentMessage) -> str:
        """Return a concise one-line preview of the stored message body."""

        text = (obj.content or "").strip().replace("\n", " ")
        if len(text) > 70:
            return f"{text[:67]}..."
        return text or "(vazio)"

    def get_readonly_fields(
        self,
        request: HttpRequest,
        obj: AgentMessage | None = None,
    ) -> tuple[str, ...]:
        """Keep message thread and run associations immutable after creation."""

        if obj is not None:
            return (*self.readonly_fields, "thread", "run")
        return self.readonly_fields
