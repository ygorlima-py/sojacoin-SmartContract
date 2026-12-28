"""Corporate portfolio ownership assignment and atomic transfer services."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from accounts.rules.account_access import is_active_account

from ..models import AccessChange, Company, CompanyMembership
from ..rules.company_access import has_administrator_role
from .access_history import record_access_change

if TYPE_CHECKING:
    from participants.models import Participant


UserModel = get_user_model()

RESPONSIBLE_SELECT_CLASSES = (
    "h-[38px] w-full rounded-lg border border-[#D4DDD6] bg-white px-3 py-2 text-sm "
    "text-[#18241C] transition focus:border-[#1E6B3C] focus:outline-none "
    "focus:ring-2 focus:ring-[#1E6B3C]/20"
)


def _portfolio_model_specs() -> tuple[tuple[str, str, type[Any]], ...]:
    """Return all company-scoped models governed by ``responsible_user``."""

    from barter.models import CPR, BarterOrder, TradingContract
    from geomonitoring.models import FarmProperty
    from participants.models import Participant
    from receipts.models import Receipt

    return (
        ("participants", str(_("Produtores")), Participant),
        ("farms", str(_("Fazendas")), FarmProperty),
        ("orders", str(_("Pedidos em barter")), BarterOrder),
        ("cprs", str(_("CPRs")), CPR),
        ("contracts", str(_("Contratos Trading")), TradingContract),
        ("receipts", str(_("Recebimentos")), Receipt),
    )


def _require_corporate_administrator(
    actor: AbstractBaseUser | None,
    company: Company,
) -> CompanyMembership:
    """Ensure ``actor`` is an active Administrator in an active Business Account."""

    if not is_active_account(actor):
        raise PermissionDenied("É necessário estar autenticado com uma conta ativa.")
    if not company.active:
        raise PermissionDenied("A empresa selecionada está inativa.")
    if company.workspace_type != Company.WorkspaceType.COMPANY:
        raise PermissionDenied(
            "A atribuição e transferência de carteiras está disponível apenas para Contas Empresariais."
        )

    assert actor is not None
    membership = (
        CompanyMembership.objects.select_related("company", "user")
        .filter(company=company, user=actor, active=True)
        .first()
    )
    if membership is None or not has_administrator_role(membership):
        raise PermissionDenied(
            "Apenas administradores ativos da empresa podem atribuir ou transferir carteiras."
        )
    return membership


def _resolve_target_active_membership(
    company: Company,
    target_user: AbstractBaseUser,
) -> CompanyMembership:
    """Ensure the destination owner is an active member with an active account."""

    if not is_active_account(target_user):
        raise ValidationError(
            "O novo responsável selecionado precisa estar com a conta de usuário ativa."
        )

    membership = (
        CompanyMembership.objects.select_related("user", "user__profile")
        .filter(company=company, user=target_user, active=True)
        .first()
    )
    if membership is None:
        raise ValidationError(
            "O novo responsável deve ser um membro ativo desta empresa."
        )
    return membership


def _resolve_source_company_membership(
    company: Company,
    source_user: AbstractBaseUser,
) -> CompanyMembership:
    """Load the source member inside ``company`` (active or offboarded/inactive)."""

    membership = (
        CompanyMembership.objects.select_related("user", "user__profile")
        .filter(company=company, user=source_user)
        .first()
    )
    if membership is None:
        raise ValidationError(
            "O membro de origem não pertence a esta empresa."
        )
    return membership


def _user_display_label(user: Any) -> str:
    """Format a user label with full name when present and @username."""

    profile = getattr(user, "profile", None)
    full_name = (getattr(profile, "full_name", "") or "").strip() if profile else ""
    if full_name:
        return f"{full_name} (@{user.username})"
    return f"@{user.username}"


def active_company_responsible_users_queryset(
    company: Company,
    *,
    include_user_id: int | None = None,
):
    """Return active company users eligible to own records inside ``company``."""

    active_ids = list(
        CompanyMembership.objects.filter(
            company=company,
            active=True,
            user__is_active=True,
        ).values_list("user_id", flat=True)
    )
    if include_user_id is not None and include_user_id not in active_ids:
        # Preserve an already-assigned offboarded owner on existing rows so edit
        # forms render cleanly until an administrator transfers the record.
        if CompanyMembership.objects.filter(
            company=company,
            user_id=include_user_id,
        ).exists():
            active_ids.append(include_user_id)

    return (
        UserModel.objects.filter(pk__in=active_ids)
        .select_related("profile")
        .order_by("username", "pk")
    )


def can_manage_company_ownership(
    company: Company | None,
    membership: CompanyMembership | None,
) -> bool:
    """Return whether ``membership`` can assign or transfer ``responsible_user``."""

    if company is None or membership is None:
        return False
    return (
        company.active
        and company.workspace_type == Company.WorkspaceType.COMPANY
        and membership.active
        and membership.company_id == company.pk
        and has_administrator_role(membership)
    )


def configure_responsible_user_field(
    form: forms.BaseForm,
    *,
    company: Company,
    membership: CompanyMembership | None,
    current_user_id: int | None = None,
    actor_user_id: int | None = None,
    field_class: str = RESPONSIBLE_SELECT_CLASSES,
) -> bool:
    """Expose ``responsible_user`` strictly to Business Account Administrators.

    Non-administrators and Personal Account workspaces do not get the field at
    all, preventing UI clutter and client-side assignment tampering.
    """

    can_assign = can_manage_company_ownership(company, membership)
    if not can_assign:
        form.fields.pop("responsible_user", None)
        return False

    initial_user_id = current_user_id or actor_user_id or (membership.user_id if membership else None)
    field = form.fields.get("responsible_user")
    if field is None:
        field = forms.ModelChoiceField(
            queryset=UserModel.objects.none(),
            required=False,
            label=_("Responsável"),
            help_text=_("Membro responsável por este registro na empresa."),
        )
        form.fields["responsible_user"] = field

    field.queryset = active_company_responsible_users_queryset(
        company,
        include_user_id=current_user_id,
    )
    field.required = False
    field.empty_label = None
    field.label = _("Responsável")
    field.help_text = _("Membro responsável por este registro na empresa.")
    field.label_from_instance = _user_display_label
    if field_class:
        field.widget.attrs["class"] = field_class
    if initial_user_id is not None and not form.is_bound:
        form.initial.setdefault("responsible_user", initial_user_id)
    return True


def resolve_assigned_responsible_user(
    *,
    company: Company,
    actor: AbstractBaseUser,
    submitted_user: AbstractBaseUser | None = None,
    current_user: AbstractBaseUser | None = None,
) -> AbstractBaseUser:
    """Authorize and resolve ``responsible_user`` cleanly across create/update flows.

    Why:
        Non-administrators and Personal Account requests must never be able to
        reassign records to another user via tampered POST payloads.
    """

    baseline_user = current_user if current_user is not None else actor
    if submitted_user is None or submitted_user.pk == baseline_user.pk:
        return baseline_user

    _require_corporate_administrator(actor, company)
    _resolve_target_active_membership(company, submitted_user)
    return submitted_user


def resolve_form_responsible_user(
    *,
    company: Company,
    actor: AbstractBaseUser,
    form: forms.BaseForm,
    raw_post_value: str | None = None,
    current_user: AbstractBaseUser | None = None,
) -> AbstractBaseUser:
    """Resolve ``responsible_user`` from a bound form and block non-admin POST tampering."""

    baseline = current_user if current_user is not None else actor
    if "responsible_user" in form.fields:
        submitted = form.cleaned_data.get("responsible_user")
        return resolve_assigned_responsible_user(
            company=company,
            actor=actor,
            submitted_user=submitted,
            current_user=current_user,
        )

    raw_clean = (raw_post_value or "").strip()
    if raw_clean and raw_clean != str(baseline.pk):
        raise PermissionDenied(
            "Apenas administradores da Conta Empresarial podem definir ou alterar o responsável."
        )
    return baseline


def get_portfolio_summary_for_company(company: Company) -> dict[int, dict[str, Any]]:
    """Aggregate per-user record counts for every company member."""

    counts_by_user: dict[int, dict[str, Any]] = {}
    for key, _label, model_cls in _portfolio_model_specs():
        rows = (
            model_cls.objects.filter(company=company)
            .values("responsible_user_id")
            .annotate(total=Count("pk"))
        )
        for row in rows:
            uid = row["responsible_user_id"]
            if uid is None:
                continue
            bucket = counts_by_user.setdefault(
                uid,
                {
                    "participants": 0,
                    "farms": 0,
                    "orders": 0,
                    "cprs": 0,
                    "contracts": 0,
                    "receipts": 0,
                    "total": 0,
                },
            )
            count = int(row["total"])
            bucket[key] = count
            bucket["total"] += count
    return counts_by_user


def get_portfolio_summary_for_user(company: Company, user_id: int) -> dict[str, int]:
    """Return per-model and total counts currently owned by ``user_id`` in ``company``."""

    summary = {key: 0 for key, _label, _model in _portfolio_model_specs()}
    total = 0
    for key, _label, model_cls in _portfolio_model_specs():
        count = model_cls.objects.filter(
            company=company,
            responsible_user_id=user_id,
        ).count()
        summary[key] = count
        total += count
    summary["total"] = total
    return summary


def transfer_user_portfolio(
    *,
    company: Company,
    actor: AbstractBaseUser,
    source_user: AbstractBaseUser,
    target_user: AbstractBaseUser,
) -> dict[str, Any]:
    """Atomically transfer every company record owned by ``source_user`` to ``target_user``.

    Preserves immutable ``created_by`` audit metadata and branch ``unit`` values.
    """

    _require_corporate_administrator(actor, company)
    if source_user.pk == target_user.pk:
        raise ValidationError(
            "Selecione um membro de destino diferente do membro de origem."
        )

    with transaction.atomic():
        locked_company = Company.objects.select_for_update().get(pk=company.pk)
        source_membership = _resolve_source_company_membership(locked_company, source_user)
        target_membership = _resolve_target_active_membership(locked_company, target_user)

        counts: dict[str, int] = {}
        total_transferred = 0
        now = timezone.now()
        for key, _label, model_cls in _portfolio_model_specs():
            updated = model_cls.objects.filter(
                company=locked_company,
                responsible_user_id=source_user.pk,
            ).update(responsible_user_id=target_user.pk, updated_at=now)
            counts[key] = updated
            total_transferred += updated

        if total_transferred == 0:
            raise ValidationError(
                "O membro de origem não possui registros sob sua responsabilidade nesta empresa."
            )

        record_access_change(
            company_id=locked_company.pk,
            membership=target_membership,
            actor=actor,
            action=AccessChange.Action.PORTFOLIO_TRANSFERRED,
            previous_value={
                "scope": "user_portfolio",
                "from_user_id": source_user.pk,
                "from_membership_id": source_membership.pk,
                "from_user_label": _user_display_label(source_membership.user),
            },
            new_value={
                "scope": "user_portfolio",
                "to_user_id": target_user.pk,
                "to_membership_id": target_membership.pk,
                "to_user_label": _user_display_label(target_membership.user),
                "counts": counts,
                "total": total_transferred,
            },
        )
        return {
            "source_membership": source_membership,
            "target_membership": target_membership,
            "counts": counts,
            "total": total_transferred,
        }


def transfer_participant_portfolio(
    *,
    participant: Participant,
    actor: AbstractBaseUser,
    target_user: AbstractBaseUser,
    cascade_related: bool = True,
) -> dict[str, Any]:
    """Reassign a ``Participant`` (and optionally linked domain records) to ``target_user``.

    Preserves ``created_by`` audit data and branch ``unit`` values across all
    reassigned records.
    """

    from barter.models import CPR, BarterOrder, TradingContract
    from geomonitoring.models import FarmProperty
    from participants.models import Participant as ParticipantModel
    from receipts.models import Receipt

    _require_corporate_administrator(actor, participant.company)

    with transaction.atomic():
        locked_participant = (
            ParticipantModel.objects.select_for_update(of=("self",))
            .select_related("company", "responsible_user", "responsible_user__profile")
            .get(pk=participant.pk)
        )
        locked_company = locked_participant.company
        previous_owner = locked_participant.responsible_user
        target_membership = _resolve_target_active_membership(locked_company, target_user)

        counts: dict[str, int] = {
            "participants": 0,
            "farms": 0,
            "orders": 0,
            "cprs": 0,
            "contracts": 0,
            "receipts": 0,
        }

        now = timezone.now()
        if locked_participant.responsible_user_id != target_user.pk:
            ParticipantModel.objects.filter(pk=locked_participant.pk).update(
                responsible_user_id=target_user.pk,
                updated_at=now,
            )
            locked_participant.responsible_user = target_user
            counts["participants"] = 1

        if cascade_related:
            related_models: tuple[tuple[str, type[Any]], ...] = (
                ("farms", FarmProperty),
                ("orders", BarterOrder),
                ("cprs", CPR),
                ("contracts", TradingContract),
                ("receipts", Receipt),
            )
            for key, model_cls in related_models:
                updated = (
                    model_cls.objects.filter(
                        company=locked_company,
                        participant_id=locked_participant.pk,
                    )
                    .exclude(responsible_user_id=target_user.pk)
                    .update(responsible_user_id=target_user.pk, updated_at=now)
                )
                counts[key] = updated

        total_transferred = sum(counts.values())
        if total_transferred > 0:
            record_access_change(
                company_id=locked_company.pk,
                membership=target_membership,
                actor=actor,
                action=AccessChange.Action.PORTFOLIO_TRANSFERRED,
                previous_value={
                    "scope": "participant",
                    "participant_id": locked_participant.pk,
                    "participant_name": locked_participant.name,
                    "from_user_id": previous_owner.pk,
                    "from_user_label": _user_display_label(previous_owner),
                },
                new_value={
                    "scope": "participant",
                    "participant_id": locked_participant.pk,
                    "participant_name": locked_participant.name,
                    "to_user_id": target_user.pk,
                    "to_user_label": _user_display_label(target_membership.user),
                    "cascade_related": cascade_related,
                    "counts": counts,
                    "total": total_transferred,
                },
            )

        return {
            "participant": locked_participant,
            "target_membership": target_membership,
            "counts": counts,
            "total": total_transferred,
        }
