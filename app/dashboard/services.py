"""Build a permission-scoped, read-only snapshot for the company home page."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from django.db.models import Count, Q, QuerySet
from django.urls import reverse
from django.utils.translation import gettext

from barter.models import CPR, BarterOrder, TradingContract
from blockchain.models import (
    BlockchainTransaction,
    ContractInstance,
    Network,
    UnitRegistrationAttempt,
    UNIT_REGISTRATION_OPERATION_TYPE,
)
from companies.models import Company, CompanyMembership, MembershipRole, Unit, UnitAccess
from companies.rules.permissions import (
    effective_visibility_scope,
    has_module_permission,
    is_company_admin,
    visible_participants_for_membership,
    visible_queryset_for_membership,
)
from participants.models import Participant
from receipts.models import Receipt


Tone = Literal["neutral", "success", "warning", "danger"]
WalletNetworkState = Literal["ready", "missing", "ambiguous"]


def resolve_wallet_onboarding_network(
    membership: CompanyMembership,
) -> tuple[Network | None, WalletNetworkState]:
    """Find the one active network used by units assigned to this member.

    Only confirmed unit registrations count. A missing or mixed network is
    returned as an explicit state so the browser never guesses which chain to
    ask the employee to sign on.
    """

    assigned_unit_ids = UnitAccess.objects.filter(
        membership=membership,
        active=True,
        unit__active=True,
    ).values_list("unit_id", flat=True)
    network_ids = (
        UnitRegistrationAttempt.objects.filter(
            unit_id__in=assigned_unit_ids,
            unit__company_id=membership.company_id,
            unit__chain_unit_id__isnull=False,
            transaction__company_id=membership.company_id,
            transaction__operation_type=UNIT_REGISTRATION_OPERATION_TYPE,
            transaction__status=BlockchainTransaction.Status.CONFIRMED,
            transaction__network__active=True,
            transaction__contract__active=True,
            transaction__contract__kind=ContractInstance.Kind.UNIT_REGISTRY,
        )
        .values_list("transaction__network_id", flat=True)
        .distinct()
    )
    networks = list(Network.objects.filter(pk__in=network_ids, active=True))

    if len(networks) == 1:
        return networks[0], "ready"
    if not networks:
        return None, "missing"
    return None, "ambiguous"


@dataclass(frozen=True)
class HomeMetric:
    """A compact number and destination shown in the home summary."""

    label: str
    value: int
    icon: str
    url: str | None


@dataclass(frozen=True)
class HomeTask:
    """A pending count, optionally linked to an authorized workflow page."""

    label: str
    count: int
    icon: str
    tone: Tone
    url: str | None
    help_text: str = ""


@dataclass(frozen=True)
class HomeQuickLink:
    """A navigation link the current company member can open."""

    label: str
    icon: str
    url: str


@dataclass(frozen=True)
class HomeIssuance:
    """A confirmed batch row with its exact, display-ready SJC amount."""

    chain_batch_id: int | None
    participant_name: str
    unit_name: str
    net_weight_kg: int
    issued_amount_sjc: str | None


@dataclass(frozen=True)
class HomeSnapshot:
    """All company-scoped values required by the home template."""

    metrics: tuple[HomeMetric, ...]
    tasks: tuple[HomeTask, ...]
    recent_receipts: tuple[Receipt, ...]
    recent_issuances: tuple[HomeIssuance, ...]
    quick_links: tuple[HomeQuickLink, ...]
    can_browse_receipts: bool
    can_view_issuance_summary: bool
    can_receive: bool
    can_issue: bool
    can_manage_team: bool


def _company_url(route_name: str, company_id: int, query: str = "") -> str:
    """Build a local company URL, optionally preserving one dashboard filter."""

    path = reverse(route_name, kwargs={"company_id": company_id})
    return f"{path}?{query}" if query else path


def _receipt_status_presentation(receipt: Receipt) -> tuple[str, Tone]:
    """Return a short translated status for the recent-receipt table."""

    presentation: dict[str, tuple[str, Tone]] = {
        Receipt.Status.READY_FOR_BLOCKCHAIN: (gettext("Aguardando confirmação"), "warning"),
        Receipt.Status.BLOCKCHAIN_IN_PROGRESS: (gettext("Em andamento"), "warning"),
        Receipt.Status.CONFIRMED: (gettext("Confirmado"), "success"),
        Receipt.Status.BLOCKCHAIN_CONFIRMED: (gettext("Confirmado"), "success"),
        Receipt.Status.NEEDS_REVIEW: (gettext("Precisa de conferência"), "danger"),
        Receipt.Status.CANCELLED: (gettext("Cancelado"), "neutral"),
    }
    return presentation.get(receipt.status, (gettext("Em andamento"), "neutral"))


def _accessible_units(
    company: Company,
    membership: CompanyMembership,
) -> tuple[set[int], set[int]]:
    """Return unit IDs the member may browse through receiving or issuance."""

    if not company.active:
        return set(), set()

    if (
        is_company_admin(membership)
        or (
            has_module_permission(membership, "can_receive_grains")
            and effective_visibility_scope(membership) == CompanyMembership.VisibilityScope.ALL_UNITS
        )
    ):
        all_unit_ids = set(
            Unit.objects.filter(
                company_id=company.pk,
                active=True,
                is_warehouse=True,
            ).values_list("pk", flat=True)
        )
        return all_unit_ids, set()

    active_roles = set(
        membership.roles.filter(active=True).values_list("role", flat=True)
    )
    grants = UnitAccess.objects.filter(
        membership=membership,
        active=True,
        unit__company_id=company.pk,
        unit__active=True,
    )

    receiving_unit_ids: set[int] = set()
    issuance_unit_ids: set[int] = set()
    if has_module_permission(membership, "can_receive_grains"):
        receiving_unit_ids = set(
            grants.filter(can_receive=True).values_list("unit_id", flat=True)
        )
    if MembershipRole.Role.ISSUANCE in active_roles:
        issuance_unit_ids = set(
            grants.filter(can_issue=True).values_list("unit_id", flat=True)
        )
    return receiving_unit_ids, issuance_unit_ids


def _metric_cards(
    *,
    company: Company,
    membership: CompanyMembership,
    barter_counts: dict[str, int],
    receipt_counts: dict[str, int],
    can_browse_receipts: bool,
) -> tuple[HomeMetric, ...]:
    """Select concise summary numbers aligned with Barter and company operations."""

    company_id = company.pk
    metrics: list[HomeMetric] = [
        HomeMetric(
            label=gettext("Pedidos em barter ativos"),
            value=barter_counts["active_orders"],
            icon="fa-solid fa-boxes-packing",
            url=_company_url("barter:orders_list", company_id),
        ),
        HomeMetric(
            label=gettext("CPRs em aberto"),
            value=barter_counts["open_cprs"],
            icon="fa-solid fa-file-lines",
            url=_company_url("barter:cprs_list", company_id),
        ),
    ]
    if can_browse_receipts:
        metrics.extend(
            (
                HomeMetric(
                    label=gettext("Recebimentos confirmados"),
                    value=receipt_counts["confirmed"],
                    icon="fa-solid fa-circle-check",
                    url=_company_url("receipts:list", company_id),
                ),
                HomeMetric(
                    label=gettext("Recebimentos em andamento"),
                    value=receipt_counts["pending"],
                    icon="fa-solid fa-truck-ramp-box",
                    url=_company_url("receipts:list", company_id),
                ),
            )
        )
    else:
        metrics.extend(
            (
                HomeMetric(
                    label=gettext("Contratos Trading ativos"),
                    value=barter_counts["active_contracts"],
                    icon="fa-solid fa-file-signature",
                    url=_company_url("barter:contracts_list", company_id),
                ),
                HomeMetric(
                    label=gettext("Participantes cadastrados"),
                    value=visible_participants_for_membership(membership).count(),
                    icon="fa-solid fa-users",
                    url=_company_url("participants:list", company_id),
                ),
            )
        )
    return tuple(metrics)


def _pending_tasks(
    *,
    company: Company,
    barter_counts: dict[str, int],
    receipt_counts: dict[str, int],
    can_browse_receipts: bool,
    is_company_administrator: bool,
) -> tuple[HomeTask, ...]:
    """Summarize pending operational work without SJC token batch prompts."""

    tasks: list[HomeTask] = []
    company_id = company.pk

    if barter_counts["overdue_orders"]:
        tasks.append(
            HomeTask(
                label=gettext("Pedidos em barter vencidos"),
                count=barter_counts["overdue_orders"],
                icon="fa-solid fa-triangle-exclamation",
                tone="danger",
                url=_company_url("barter:orders_list", company_id),
            )
        )
    if barter_counts["overdue_cprs"]:
        tasks.append(
            HomeTask(
                label=gettext("CPRs vencidas / em execução"),
                count=barter_counts["overdue_cprs"],
                icon="fa-solid fa-triangle-exclamation",
                tone="danger",
                url=_company_url("barter:cprs_list", company_id),
            )
        )

    if can_browse_receipts or is_company_administrator:
        receipt_url = (
            _company_url("receipts:list", company_id)
            if can_browse_receipts
            else None
        )
        if receipt_counts["needs_review"]:
            tasks.append(
                HomeTask(
                    label=gettext("Recebimentos para conferência"),
                    count=receipt_counts["needs_review"],
                    icon="fa-solid fa-triangle-exclamation",
                    tone="danger",
                    url=receipt_url,
                )
            )
        if receipt_counts["pending"]:
            tasks.append(
                HomeTask(
                    label=gettext("Recebimentos aguardando confirmação"),
                    count=receipt_counts["pending"],
                    icon="fa-solid fa-truck-ramp-box",
                    tone="warning",
                    url=receipt_url,
                )
            )
    return tuple(tasks)


def build_home_snapshot(
    company: Company,
    membership: CompanyMembership,
) -> HomeSnapshot:
    """Gather company-scoped Barter, registration, and receipt summary data."""

    receiving_unit_ids, issuance_unit_ids = _accessible_units(company, membership)
    readable_unit_ids = receiving_unit_ids | issuance_unit_ids
    can_browse_receipts = bool(readable_unit_ids)
    can_receive = bool(receiving_unit_ids)
    active_roles = set(
        membership.roles.filter(active=True).values_list("role", flat=True)
    )
    is_company_administrator = is_company_admin(membership)

    scoped_orders = visible_queryset_for_membership(
        BarterOrder.objects.filter(company=company),
        membership,
    )
    scoped_cprs = visible_queryset_for_membership(
        CPR.objects.filter(company=company),
        membership,
    )
    scoped_contracts = visible_queryset_for_membership(
        TradingContract.objects.filter(company=company),
        membership,
    )

    order_summary = scoped_orders.aggregate(
        active_orders=Count(
            "pk",
            filter=Q(
                status__in=(
                    BarterOrder.Status.ACTIVE,
                    BarterOrder.Status.PARTIAL_DELIVERY,
                    BarterOrder.Status.DEFAULTED,
                )
            ),
        ),
        overdue_orders=Count("pk", filter=Q(status=BarterOrder.Status.DEFAULTED)),
    )
    cpr_summary = scoped_cprs.aggregate(
        open_cprs=Count(
            "pk",
            filter=Q(status__in=(CPR.Status.OPEN, CPR.Status.PARTIAL, CPR.Status.OVERDUE)),
        ),
        overdue_cprs=Count("pk", filter=Q(status=CPR.Status.OVERDUE)),
    )
    active_contracts = scoped_contracts.filter(
        status__in=(
            TradingContract.Status.ACTIVE,
            TradingContract.Status.PARTIAL_DELIVERY,
            TradingContract.Status.DELIVERED,
        ),
    ).count()
    barter_counts = {
        "active_orders": int(order_summary["active_orders"] or 0),
        "overdue_orders": int(order_summary["overdue_orders"] or 0),
        "open_cprs": int(cpr_summary["open_cprs"] or 0),
        "overdue_cprs": int(cpr_summary["overdue_cprs"] or 0),
        "active_contracts": active_contracts,
    }

    receipt_counts = {"confirmed": 0, "pending": 0, "needs_review": 0}
    recent_receipts: tuple[Receipt, ...] = ()
    if can_browse_receipts or is_company_administrator:
        receipt_queryset: QuerySet[Receipt] = Receipt.objects.filter(company=company)
        if not is_company_administrator:
            receipt_queryset = visible_queryset_for_membership(
                receipt_queryset.filter(unit_id__in=readable_unit_ids),
                membership,
            )
        receipt_summary = receipt_queryset.aggregate(
            confirmed=Count(
                "pk",
                filter=Q(
                    status__in=(
                        Receipt.Status.CONFIRMED,
                        Receipt.Status.BLOCKCHAIN_CONFIRMED,
                    )
                ),
            ),
            pending=Count(
                "pk",
                filter=Q(
                    status__in=(
                        Receipt.Status.READY_FOR_BLOCKCHAIN,
                        Receipt.Status.BLOCKCHAIN_IN_PROGRESS,
                    )
                ),
            ),
            needs_review=Count("pk", filter=Q(status=Receipt.Status.NEEDS_REVIEW)),
        )
        receipt_counts = {key: int(value or 0) for key, value in receipt_summary.items()}
        if can_browse_receipts:
            recent_queryset = visible_queryset_for_membership(
                Receipt.objects.filter(
                    company=company,
                    unit_id__in=readable_unit_ids,
                ),
                membership,
            )
            recent_rows = list(
                recent_queryset.select_related(
                    "participant", "unit", "weighing_ticket"
                ).order_by("-created_at", "-pk")[:5]
            )
            for receipt in recent_rows:
                receipt.dashboard_status_label, receipt.dashboard_status_tone = (
                    _receipt_status_presentation(receipt)
                )
            recent_receipts = tuple(recent_rows)

    metrics = _metric_cards(
        company=company,
        membership=membership,
        barter_counts=barter_counts,
        receipt_counts=receipt_counts,
        can_browse_receipts=can_browse_receipts,
    )
    tasks = _pending_tasks(
        company=company,
        barter_counts=barter_counts,
        receipt_counts=receipt_counts,
        can_browse_receipts=can_browse_receipts,
        is_company_administrator=is_company_administrator,
    )

    quick_links = [
        HomeQuickLink(
            label=gettext("Pedidos em barter"),
            icon="fa-solid fa-boxes-packing",
            url=_company_url("barter:orders_list", company.pk),
        ),
        HomeQuickLink(
            label=gettext("Contratos Trading"),
            icon="fa-solid fa-file-signature",
            url=_company_url("barter:contracts_list", company.pk),
        ),
        HomeQuickLink(
            label=gettext("CPRs"),
            icon="fa-solid fa-file-lines",
            url=_company_url("barter:cprs_list", company.pk),
        ),
        HomeQuickLink(
            label=gettext("Participantes"),
            icon="fa-solid fa-users",
            url=_company_url("participants:list", company.pk),
        ),
        HomeQuickLink(
            label=gettext("Fazendas e Talhões"),
            icon="fa-solid fa-draw-polygon",
            url=_company_url("geomonitoring:erp_dashboard", company.pk),
        ),
        HomeQuickLink(
            label=gettext("Unidades"),
            icon="fa-solid fa-warehouse",
            url=_company_url("companies:unit_list", company.pk),
        ),
    ]
    if can_receive:
        quick_links.insert(
            0,
            HomeQuickLink(
                label=gettext("Novo recebimento"),
                icon="fa-solid fa-truck-ramp-box",
                url=_company_url("receipts:create", company.pk),
            ),
        )

    return HomeSnapshot(
        metrics=metrics,
        tasks=tasks,
        recent_receipts=recent_receipts,
        recent_issuances=(),
        quick_links=tuple(quick_links),
        can_browse_receipts=can_browse_receipts,
        can_view_issuance_summary=False,
        can_receive=can_receive,
        can_issue=False,
        can_manage_team=(
            company.active
            and MembershipRole.Role.ADMINISTRATOR in active_roles
        ),
    )
