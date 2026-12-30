"""Database models for conversational AI agent threads, runs, and durable transcripts."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Max, Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from agents.conf import get_agent_runtime_config


class AgentThreadQuerySet(models.QuerySet):
    """QuerySet helpers scoping conversational threads strictly to ``(company, user)``."""

    def for_actor(self, *, company_id: int, user_id: int) -> AgentThreadQuerySet:
        """Restrict results to threads owned by ``user_id`` inside ``company_id``."""

        return self.filter(company_id=company_id, user_id=user_id)

    def active(self) -> AgentThreadQuerySet:
        """Exclude soft-archived threads."""

        return self.filter(is_archived=False)

    def archived(self) -> AgentThreadQuerySet:
        """Return only soft-archived threads."""

        return self.filter(is_archived=True)


class AgentThread(models.Model):
    """Conversational AI thread bound strictly to one ``(company, user)`` workspace actor."""

    class AgentKey(models.TextChoices):
        CHAT = "chat", _("Assistente SojaCoin")

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        related_name="agent_threads",
        verbose_name=_("Empresa / Workspace"),
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="agent_threads",
        verbose_name=_("Usuário"),
    )
    agent_key = models.CharField(
        _("Agente"),
        max_length=40,
        choices=AgentKey.choices,
        default=AgentKey.CHAT,
        db_index=True,
    )
    title = models.CharField(
        _("Título"),
        max_length=160,
        blank=True,
        default="",
    )
    is_archived = models.BooleanField(
        _("Arquivada"),
        default=False,
        db_index=True,
    )
    archived_at = models.DateTimeField(
        _("Arquivada em"),
        null=True,
        blank=True,
    )
    last_message_at = models.DateTimeField(
        _("Última mensagem em"),
        null=True,
        blank=True,
        db_index=True,
    )
    created_at = models.DateTimeField(_("Criada em"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Atualizada em"), auto_now=True)

    objects = AgentThreadQuerySet.as_manager()

    class Meta:
        ordering = ("-updated_at", "-created_at")
        verbose_name = _("Conversa do agente")
        verbose_name_plural = _("Conversas do agente")
        indexes = [
            models.Index(
                fields=("company", "user", "is_archived", "-last_message_at", "-created_at"),
                name="agents_thread_actor_idx",
            ),
            models.Index(
                fields=("company", "user", "agent_key"),
                name="agents_thread_actor_agent_idx",
            ),
        ]

    @property
    def checkpoint_thread_id(self) -> str:
        """Return a tenant- and user-namespaced identifier for LangGraph checkpoints."""

        return f"{self.agent_key}:{self.company_id}:{self.user_id}:{self.pk}"

    @property
    def display_title(self) -> str:
        """Return the trimmed thread title or a friendly fallback label."""

        return self.title.strip() or "Nova conversa"

    def _normalize_fields(self) -> None:
        self.title = (self.title or "").strip()[:160]
        self.agent_key = (self.agent_key or self.AgentKey.CHAT).strip().lower()
        if self.is_archived and self.archived_at is None:
            self.archived_at = timezone.now()
        elif not self.is_archived:
            self.archived_at = None

    def clean(self) -> None:
        """Validate actor ownership immutability and normalized thread metadata."""

        super().clean()
        self._normalize_fields()

        if not self._state.adding:
            persisted = (
                type(self)
                .objects.filter(pk=self.pk)
                .values("company_id", "user_id", "agent_key")
                .first()
            )
            if persisted is not None:
                if persisted["company_id"] != self.company_id:
                    raise ValidationError(
                        {"company": "O workspace de uma conversa não pode ser alterado."}
                    )
                if persisted["user_id"] != self.user_id:
                    raise ValidationError(
                        {"user": "O usuário proprietário de uma conversa não pode ser alterado."}
                    )
                if persisted["agent_key"] != self.agent_key:
                    raise ValidationError(
                        {"agent_key": "O tipo de agente da conversa não pode ser alterado."}
                    )

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Normalize and validate thread invariants before saving."""

        self._normalize_fields()
        self.full_clean()
        super().save(*args, **kwargs)

    def archive(self) -> None:
        """Soft-archive the thread while keeping its transcript accessible for audit."""

        if not self.is_archived:
            self.is_archived = True
            self.archived_at = timezone.now()
            self.save(update_fields=["is_archived", "archived_at", "updated_at"])

    def unarchive(self) -> None:
        """Restore a previously archived thread back to the active sidebar list."""

        if self.is_archived or self.archived_at is not None:
            self.is_archived = False
            self.archived_at = None
            self.save(update_fields=["is_archived", "archived_at", "updated_at"])

    def __str__(self) -> str:
        return f"{self.display_title} ({self.agent_key})"


class AgentRunQuerySet(models.QuerySet):
    """QuerySet helpers for filtering and counting active agent executions."""

    def active(self) -> AgentRunQuerySet:
        """Return runs currently queued, running, or awaiting HITL approval."""

        return self.filter(status__in=AgentRun.ACTIVE_STATUSES)

    def for_actor(self, *, company_id: int, user_id: int) -> AgentRunQuerySet:
        """Restrict runs to those owned by ``user_id`` inside ``company_id``."""

        return self.filter(company_id=company_id, user_id=user_id)


class AgentRun(models.Model):
    """Tracks one asynchronous Celery/LangGraph execution and enforces concurrency caps."""

    class Status(models.TextChoices):
        QUEUED = "queued", _("Na fila")
        RUNNING = "running", _("Em execução")
        WAITING_APPROVAL = "waiting_approval", _("Aguardando aprovação")
        SUCCEEDED = "succeeded", _("Concluída")
        FAILED = "failed", _("Falhou")
        CANCELLED = "cancelled", _("Cancelada")

    ACTIVE_STATUSES: tuple[str, ...] = (
        Status.QUEUED,
        Status.RUNNING,
        Status.WAITING_APPROVAL,
    )
    TERMINAL_STATUSES: tuple[str, ...] = (
        Status.SUCCEEDED,
        Status.FAILED,
        Status.CANCELLED,
    )

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    thread = models.ForeignKey(
        AgentThread,
        on_delete=models.CASCADE,
        related_name="runs",
        verbose_name=_("Conversa"),
    )
    # Denormalized actor ownership allows fast per-user concurrency queries/indexes
    # and is validated to match ``thread.company`` and ``thread.user`` on every save.
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        related_name="agent_runs",
        verbose_name=_("Empresa / Workspace"),
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="agent_runs",
        verbose_name=_("Usuário"),
    )
    status = models.CharField(
        _("Status"),
        max_length=24,
        choices=Status.choices,
        default=Status.QUEUED,
        db_index=True,
    )
    celery_task_id = models.CharField(
        _("Celery task ID"),
        max_length=255,
        blank=True,
        default="",
        db_index=True,
    )
    cancel_requested = models.BooleanField(
        _("Cancelamento solicitado"),
        default=False,
    )
    cancel_requested_at = models.DateTimeField(
        _("Cancelamento solicitado em"),
        null=True,
        blank=True,
    )
    started_at = models.DateTimeField(
        _("Iniciada em"),
        null=True,
        blank=True,
    )
    finished_at = models.DateTimeField(
        _("Finalizada em"),
        null=True,
        blank=True,
    )
    error_code = models.CharField(
        _("Código do erro"),
        max_length=64,
        blank=True,
        default="",
    )
    error_message = models.TextField(
        _("Mensagem de erro"),
        blank=True,
        default="",
    )
    error_metadata = models.JSONField(
        _("Metadados de erro"),
        default=dict,
        blank=True,
    )
    telemetry = models.JSONField(
        _("Telemetria interna"),
        default=dict,
        blank=True,
        help_text=_(
            "Métricas internas de execução (modelo/provedor servido, fallback, "
            "tokens, cache, custo estimado, TTFT e duração). Nunca exposto na UI."
        ),
    )
    pending_approval = models.JSONField(
        _("Aprovação pendente"),
        default=dict,
        blank=True,
        help_text=_(
            "Preview sanitizado da ação pausada via interrupt() aguardando "
            "confirmação explícita (Aprovar / Rejeitar)."
        ),
    )
    created_at = models.DateTimeField(_("Criada em"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Atualizada em"), auto_now=True)

    objects = AgentRunQuerySet.as_manager()

    class Meta:
        ordering = ("-created_at",)
        verbose_name = _("Execução do agente")
        verbose_name_plural = _("Execuções do agente")
        constraints = [
            # Why: LangGraph checkpoints are keyed by thread_id; allowing two
            # concurrent active runs on one thread would race/corrupt checkpoint state.
            models.UniqueConstraint(
                fields=("thread",),
                condition=Q(status__in=["queued", "running", "waiting_approval"]),
                name="agents_one_active_run_per_thread",
            ),
        ]
        indexes = [
            models.Index(
                fields=("thread", "status", "-created_at"),
                name="agents_run_thread_status_idx",
            ),
            models.Index(
                fields=("user", "status", "-created_at"),
                name="agents_run_user_status_idx",
            ),
            models.Index(
                fields=("company", "user", "-created_at"),
                name="agents_run_actor_idx",
            ),
        ]

    @property
    def stream_key(self) -> str:
        """Return the Redis Stream key carrying real-time SSE events for this run."""

        return f"agent:run:{self.pk}"

    @property
    def is_active(self) -> bool:
        """Return True when the run has not yet reached a terminal state."""

        return self.status in self.ACTIVE_STATUSES

    @property
    def is_terminal(self) -> bool:
        """Return True when the run has finished (succeeded, failed, or cancelled)."""

        return self.status in self.TERMINAL_STATUSES

    def _sync_actor_from_thread(self) -> None:
        if self.thread_id:
            if not self.company_id:
                self.company_id = self.thread.company_id
            if not self.user_id:
                self.user_id = self.thread.user_id

    @classmethod
    def validate_concurrency_caps(
        cls,
        *,
        thread_id: Any,
        user_id: int,
        exclude_run_id: Any = None,
        per_thread_limit: int | None = None,
        per_user_limit: int | None = None,
    ) -> None:
        """Verify that neither per-thread nor per-user active run limits are exceeded."""

        cfg = get_agent_runtime_config()
        thread_cap = max(
            1,
            int(
                cfg.max_active_runs_per_thread
                if per_thread_limit is None
                else per_thread_limit
            ),
        )
        user_cap = max(
            1,
            int(
                cfg.max_active_runs_per_user
                if per_user_limit is None
                else per_user_limit
            ),
        )

        active_qs = cls.objects.active()
        if exclude_run_id is not None:
            active_qs = active_qs.exclude(pk=exclude_run_id)

        if active_qs.filter(thread_id=thread_id).count() >= thread_cap:
            raise ValidationError(
                "Já existe uma execução ativa para esta conversa. "
                "Aguarde a conclusão ou cancele antes de enviar outra mensagem.",
                code="thread_concurrency_limit",
            )

        if active_qs.filter(user_id=user_id).count() >= user_cap:
            raise ValidationError(
                "Você atingiu o limite de execuções simultâneas do assistente. "
                "Aguarde uma execução terminar ou cancele antes de iniciar outra.",
                code="user_concurrency_limit",
            )

    @classmethod
    def acquire_queued(
        cls,
        *,
        thread: AgentThread,
        per_thread_limit: int | None = None,
        per_user_limit: int | None = None,
    ) -> AgentRun:
        """Atomically lock the actor + thread and create a new queued run within caps."""

        user_model = get_user_model()
        with transaction.atomic():
            # Why: Locking the user row serializes parallel submissions across tabs
            # so per-user active run limits cannot be bypassed by concurrent requests.
            user_model.objects.select_for_update().filter(pk=thread.user_id).exists()
            locked_thread = AgentThread.objects.select_for_update().get(pk=thread.pk)

            if locked_thread.is_archived:
                raise ValidationError(
                    "Não é possível iniciar uma execução em uma conversa arquivada.",
                    code="thread_archived",
                )

            cls.validate_concurrency_caps(
                thread_id=locked_thread.pk,
                user_id=locked_thread.user_id,
                per_thread_limit=per_thread_limit,
                per_user_limit=per_user_limit,
            )
            return cls.objects.create(
                thread=locked_thread,
                company_id=locked_thread.company_id,
                user_id=locked_thread.user_id,
                status=cls.Status.QUEUED,
            )

    def clean(self) -> None:
        """Validate actor consistency, error metadata shape, and active concurrency caps."""

        super().clean()
        self._sync_actor_from_thread()

        if self.thread_id:
            if self.company_id != self.thread.company_id:
                raise ValidationError(
                    {"company": "A execução deve pertencer ao mesmo workspace da conversa."}
                )
            if self.user_id != self.thread.user_id:
                raise ValidationError(
                    {"user": "A execução deve pertencer ao mesmo usuário da conversa."}
                )

        if self.error_metadata is None:
            self.error_metadata = {}
        if not isinstance(self.error_metadata, dict):
            raise ValidationError(
                {"error_metadata": "Os metadados de erro devem ser um objeto JSON."}
            )
        if self.telemetry is None:
            self.telemetry = {}
        if not isinstance(self.telemetry, dict):
            raise ValidationError(
                {"telemetry": "A telemetria interna deve ser um objeto JSON."}
            )
        if self.pending_approval is None:
            self.pending_approval = {}
        if not isinstance(self.pending_approval, dict):
            raise ValidationError(
                {"pending_approval": "Os dados de aprovação pendente devem ser um objeto JSON."}
            )

        if self.cancel_requested and self.cancel_requested_at is None:
            self.cancel_requested_at = timezone.now()

        if self.status in self.ACTIVE_STATUSES and self.thread_id and self.user_id:
            self.validate_concurrency_caps(
                thread_id=self.thread_id,
                user_id=self.user_id,
                exclude_run_id=self.pk,
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Keep denormalized actor fields synced and enforce invariants on every save."""

        self._sync_actor_from_thread()
        self.full_clean()
        super().save(*args, **kwargs)

    def mark_running(self, *, celery_task_id: str = "") -> None:
        """Transition a queued run to ``running`` and record execution metadata."""

        now = timezone.now()
        if celery_task_id:
            self.celery_task_id = str(celery_task_id).strip()[:255]
        self.status = self.Status.RUNNING
        self.pending_approval = {}
        if self.started_at is None:
            self.started_at = now
        self.save(
            update_fields=[
                "status",
                "celery_task_id",
                "pending_approval",
                "started_at",
                "updated_at",
            ]
        )

    def mark_waiting_approval(
        self,
        *,
        pending_approval: dict[str, Any] | None = None,
        telemetry: dict[str, Any] | None = None,
    ) -> None:
        """Transition a running execution to ``waiting_approval`` for Phase 2 HITL."""

        self.status = self.Status.WAITING_APPROVAL
        update_fields = ["status", "updated_at"]
        if pending_approval is not None:
            self.pending_approval = dict(pending_approval)
            update_fields.append("pending_approval")
        if telemetry is not None:
            self.telemetry = dict(telemetry)
            update_fields.append("telemetry")
        self.save(update_fields=update_fields)

    def mark_succeeded(self, *, telemetry: dict[str, Any] | None = None) -> None:
        """Mark the run as completed successfully while preserving internal telemetry."""

        now = timezone.now()
        self.status = self.Status.SUCCEEDED
        if self.started_at is None:
            self.started_at = now
        self.finished_at = now
        self.error_code = ""
        self.error_message = ""
        self.error_metadata = {}
        self.pending_approval = {}
        update_fields = [
            "status",
            "started_at",
            "finished_at",
            "error_code",
            "error_message",
            "error_metadata",
            "pending_approval",
            "updated_at",
        ]
        if telemetry is not None:
            self.telemetry = dict(telemetry)
            update_fields.append("telemetry")
        self.save(update_fields=update_fields)

    def mark_failed(
        self,
        *,
        error_code: str = "execution_error",
        error_message: str = "",
        error_metadata: dict[str, Any] | None = None,
        telemetry: dict[str, Any] | None = None,
    ) -> None:
        """Mark the run as failed with sanitized structured error metadata."""

        now = timezone.now()
        self.status = self.Status.FAILED
        if self.started_at is None:
            self.started_at = now
        self.finished_at = now
        self.error_code = (error_code or "execution_error").strip()[:64]
        self.error_message = (error_message or "").strip()
        self.error_metadata = dict(error_metadata or {})
        self.pending_approval = {}
        update_fields = [
            "status",
            "started_at",
            "finished_at",
            "error_code",
            "error_message",
            "error_metadata",
            "pending_approval",
            "updated_at",
        ]
        if telemetry is not None:
            self.telemetry = dict(telemetry)
            update_fields.append("telemetry")
        self.save(update_fields=update_fields)

    def request_cancel(self) -> None:
        """Record a cooperative cancellation request for an active run."""

        if self.is_terminal:
            return
        if not self.cancel_requested:
            self.cancel_requested = True
            self.cancel_requested_at = timezone.now()
            self.save(
                update_fields=["cancel_requested", "cancel_requested_at", "updated_at"]
            )

    def mark_cancelled(self, *, telemetry: dict[str, Any] | None = None) -> None:
        """Mark the run as cancelled cleanly."""

        now = timezone.now()
        self.status = self.Status.CANCELLED
        self.cancel_requested = True
        self.pending_approval = {}
        if self.cancel_requested_at is None:
            self.cancel_requested_at = now
        self.finished_at = now
        update_fields = [
            "status",
            "cancel_requested",
            "cancel_requested_at",
            "pending_approval",
            "finished_at",
            "updated_at",
        ]
        if telemetry is not None:
            self.telemetry = dict(telemetry)
            update_fields.append("telemetry")
        self.save(update_fields=update_fields)

    def __str__(self) -> str:
        return f"Run {self.pk} [{self.status}]"


class AgentMessage(models.Model):
    """Durable user-facing chat transcript preserved across LangGraph compactions."""

    class Role(models.TextChoices):
        USER = "user", _("Usuário")
        ASSISTANT = "assistant", _("Assistente")
        SYSTEM = "system", _("Sistema")
        TOOL = "tool", _("Ferramenta")

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    thread = models.ForeignKey(
        AgentThread,
        on_delete=models.CASCADE,
        related_name="messages",
        verbose_name=_("Conversa"),
    )
    run = models.ForeignKey(
        AgentRun,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="messages",
        verbose_name=_("Execução"),
    )
    role = models.CharField(
        _("Papel"),
        max_length=20,
        choices=Role.choices,
        db_index=True,
    )
    content = models.TextField(
        _("Conteúdo"),
        blank=True,
        default="",
    )
    metadata = models.JSONField(
        _("Metadados estruturados"),
        default=dict,
        blank=True,
        help_text=_(
            "Metadados de ferramentas, status e UI preservados independentemente "
            "da compactação do checkpoint LangGraph."
        ),
    )
    sequence = models.PositiveIntegerField(
        _("Sequência"),
        default=0,
    )
    created_at = models.DateTimeField(_("Criada em"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Atualizada em"), auto_now=True)

    class Meta:
        ordering = ("sequence", "created_at", "id")
        verbose_name = _("Mensagem do agente")
        verbose_name_plural = _("Mensagens do agente")
        constraints = [
            models.UniqueConstraint(
                fields=("thread", "sequence"),
                name="agents_msg_thread_seq_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=("thread", "sequence", "created_at"),
                name="agents_msg_thread_order_idx",
            ),
            models.Index(
                fields=("run", "created_at"),
                name="agents_msg_run_idx",
            ),
        ]

    def clean(self) -> None:
        """Validate run-to-thread alignment and structured metadata shape."""

        super().clean()
        if self.metadata is None:
            self.metadata = {}
        if not isinstance(self.metadata, dict):
            raise ValidationError(
                {"metadata": "Os metadados da mensagem devem ser um objeto JSON."}
            )
        if self.run_id and self.thread_id and self.run.thread_id != self.thread_id:
            raise ValidationError(
                {"run": "A execução informada pertence a outra conversa."}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Assign monotonic per-thread sequence on insert and sync ``last_message_at``."""

        is_adding = self._state.adding
        with transaction.atomic():
            if is_adding and self.thread_id and not self.sequence:
                # Lock parent thread row so concurrent appends receive distinct sequences.
                AgentThread.objects.select_for_update().filter(pk=self.thread_id).exists()
                max_seq = (
                    AgentMessage.objects.filter(thread_id=self.thread_id)
                    .aggregate(max_seq=Max("sequence"))
                    .get("max_seq")
                    or 0
                )
                self.sequence = int(max_seq) + 1

            self.full_clean()
            super().save(*args, **kwargs)

            if is_adding and self.thread_id:
                AgentThread.objects.filter(pk=self.thread_id).update(
                    last_message_at=self.created_at,
                    updated_at=timezone.now(),
                )

    def __str__(self) -> str:
        snippet = (self.content or "").strip().splitlines()[0][:50] if self.content else ""
        return f"[{self.role}] #{self.sequence}: {snippet or '(vazio)'}"
