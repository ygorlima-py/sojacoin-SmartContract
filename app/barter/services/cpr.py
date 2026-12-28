"""Domain services for CPR queries, inheritance defaults, lifecycle guards, and attachments."""

from __future__ import annotations

from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, QuerySet, Sum
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _

from barter.models import (
    CPR,
    BarterOrder,
    CPRDocument,
    ThirdPartyCreditor,
    TradingContract,
    kg_to_bags,
)
from companies.models import Company, CompanyMembership
from companies.rules.permissions import visible_queryset_for_membership


def filter_company_cprs(
    company: Company,
    *,
    membership: CompanyMembership | None = None,
    q: str = "",
    status: str = "",
    registration_status: str = "",
    modality: str = "",
    crop_year: str = "",
) -> QuerySet[CPR]:
    """Return company-scoped CPRs filtered by visibility, search text, statuses, and crop year."""

    qs = (
        CPR.objects.filter(company=company)
        .select_related(
            "participant",
            "unit",
            "delivery_unit",
            "delivery_warehouse__trading_company",
        )
        .prefetch_related("orders", "documents")
        .order_by("priority", "due_date", "pk")
    )
    if membership is not None:
        qs = visible_queryset_for_membership(qs, membership)
    q_clean = q.strip()
    if q_clean:
        qs = qs.filter(
            Q(cpr_number__icontains=q_clean)
            | Q(participant__name__icontains=q_clean)
            | Q(issuer_name__icontains=q_clean)
            | Q(crop_year__icontains=q_clean)
            | Q(registry_asset_code__icontains=q_clean)
        )
    if status.strip():
        qs = qs.filter(status=status.strip())
    if registration_status.strip():
        qs = qs.filter(registration_status=registration_status.strip())
    if modality.strip():
        qs = qs.filter(modality=modality.strip())
    if crop_year.strip():
        qs = qs.filter(crop_year=crop_year.strip())
    return qs


def get_cpr_list_kpis(
    company: Company,
    *,
    membership: CompanyMembership | None = None,
) -> dict[str, Any]:
    """Compute aggregate KPI totals, registration alerts, and distinct crop years for CPRs."""

    scoped_cprs = CPR.objects.filter(company=company)
    if membership is not None:
        scoped_cprs = visible_queryset_for_membership(scoped_cprs, membership)
    all_cprs = scoped_cprs.exclude(status=CPR.Status.CANCELED)
    agg = all_cprs.aggregate(
        initial_kg=Sum("initial_kg"),
        settled_kg=Sum("settled_kg"),
    )
    initial_kg = agg["initial_kg"] or 0
    settled_kg = agg["settled_kg"] or 0
    unregistered_count = (
        all_cprs.exclude(status=CPR.Status.SETTLED)
        .filter(
            Q(registry_entity=CPR.RegistryEntity.UNREGISTERED)
            | ~Q(registration_status=CPR.RegistrationStatus.REGISTERED)
        )
        .count()
    )
    crop_years = list(
        scoped_cprs
        .values_list("crop_year", flat=True)
        .distinct()
        .order_by("-crop_year")
    )
    return {
        "crop_years": crop_years,
        "kpis": {
            "count": all_cprs.count(),
            "initial_bags": kg_to_bags(initial_kg),
            "settled_bags": kg_to_bags(settled_kg),
            "outstanding_bags": kg_to_bags(max(0, initial_kg - settled_kg)),
            "overdue_count": all_cprs.filter(status=CPR.Status.OVERDUE).count(),
            "unregistered_count": unregistered_count,
        },
    }


def get_cpr_initial_order(
    company: Company,
    raw_order_id: Any,
    *,
    membership: CompanyMembership | None = None,
) -> BarterOrder | None:
    """Resolve an optional company-scoped BarterOrder ID for CPR form prefill."""

    if not raw_order_id or not str(raw_order_id).isdigit():
        return None
    qs = BarterOrder.objects.filter(pk=int(raw_order_id), company=company)
    if membership is not None:
        qs = visible_queryset_for_membership(qs, membership)
    return qs.select_related("participant", "delivery_unit").first()


def get_cpr_initial_contract(
    company: Company,
    raw_contract_id: Any,
    *,
    membership: CompanyMembership | None = None,
) -> TradingContract | None:
    """Resolve an optional company-scoped TradingContract ID for CPR form prefill."""

    if not raw_contract_id or not str(raw_contract_id).isdigit():
        return None
    qs = TradingContract.objects.filter(pk=int(raw_contract_id), company=company)
    if membership is not None:
        qs = visible_queryset_for_membership(qs, membership)
    return qs.select_related("participant", "warehouse").first()


def resolve_order_cpr_defaults(
    order: BarterOrder,
    *,
    initial_contract: TradingContract | None = None,
) -> dict[str, Any]:
    """Derive producer, crop year, suggested bags, and delivery destination from a BarterOrder."""

    contract = initial_contract
    if contract is None and order.delivery_mode != BarterOrder.DeliveryMode.OWN_UNIT:
        alloc = (
            order.trading_allocations.select_related("trading_contract__warehouse")
            .order_by("-created_at")
            .first()
        )
        contract = alloc.trading_contract if alloc else None

    delivery_unit_id = (
        str(order.delivery_unit_id)
        if order.delivery_mode == BarterOrder.DeliveryMode.OWN_UNIT
        and order.delivery_unit_id
        else ""
    )
    delivery_warehouse_id = (
        str(contract.warehouse_id)
        if contract is not None and contract.warehouse_id
        else ""
    )
    if delivery_unit_id:
        delivery_location = order.delivery_unit.formatted_address
    elif contract is not None and contract.warehouse_id:
        delivery_location = contract.warehouse.formatted_address
    elif contract is not None:
        delivery_location = contract.delivery_location
    else:
        delivery_location = ""

    return {
        "participant_id": str(order.participant_id),
        "participant_name": order.participant.name,
        "participant_document": order.participant.formatted_document,
        "crop_year": order.crop_year,
        "currency": order.currency,
        "suggested_bags": str(kg_to_bags(order.pending_financial_kg or order.locked_kg)),
        "delivery_unit_id": delivery_unit_id,
        "delivery_warehouse_id": delivery_warehouse_id,
        "delivery_location": delivery_location,
    }


def build_cpr_order_metadata_map(
    company: Company,
    *,
    membership: CompanyMembership | None = None,
) -> dict[str, dict[str, Any]]:
    """Build per-order inheritance metadata for CPR create/edit client-side autofill."""

    orders_qs = (
        BarterOrder.objects.filter(company=company)
        .exclude(status=BarterOrder.Status.CANCELED)
        .select_related("participant", "delivery_unit")
        .prefetch_related("trading_allocations__trading_contract__warehouse")
        .order_by("-created_at", "-pk")
    )
    if membership is not None:
        orders_qs = visible_queryset_for_membership(orders_qs, membership)
    return {
        str(order.pk): resolve_order_cpr_defaults(order)
        for order in orders_qs
    }


def get_cpr_edit_block_reason(cpr: CPR) -> str | None:
    """Return a user-facing reason blocking CPR editing, or None if editable."""

    if cpr.status in (CPR.Status.CANCELED, CPR.Status.SETTLED):
        return _("CPRs canceladas ou quitadas não podem ser editadas.")
    return None


def get_cpr_cancel_block_reason(cpr: CPR) -> str | None:
    """Return a user-facing reason blocking CPR cancellation, or None if cancelable."""

    if cpr.status == CPR.Status.CANCELED:
        return _("Esta CPR já está cancelada.")
    if cpr.status == CPR.Status.SETTLED:
        return _("CPRs já quitadas não podem ser canceladas.")
    if cpr.settled_kg > 0 or cpr.settlement_allocations.exists():
        return _("Não é possível cancelar uma CPR que já possui baixas registradas.")
    return None


@transaction.atomic
def cancel_cpr(*, cpr: CPR) -> CPR:
    """Cancel an un-settled CPR while preserving its database record and history."""

    locked_cpr = CPR.objects.select_for_update().get(pk=cpr.pk)
    block_reason = get_cpr_cancel_block_reason(locked_cpr)
    if block_reason:
        raise ValidationError(block_reason)
    locked_cpr.status = CPR.Status.CANCELED
    locked_cpr.save(update_fields=["status", "updated_at"])
    return locked_cpr


def get_cpr_document_edit_block_reason(cpr: CPR) -> str | None:
    """Return a user-facing reason blocking CPR attachment changes, or None if allowed."""

    if cpr.status == CPR.Status.CANCELED:
        return _("Não é possível alterar anexos em CPR cancelada.")
    return None


@transaction.atomic
def add_cpr_document(
    *,
    cpr: CPR,
    kind: str,
    title: str,
    document: Any,
    created_by: Any,
) -> CPRDocument:
    """Attach an amendment, discharge term, or supporting PDF to an active CPR."""

    locked_cpr = CPR.objects.select_for_update().get(pk=cpr.pk)
    block_reason = get_cpr_document_edit_block_reason(locked_cpr)
    if block_reason:
        raise ValidationError(block_reason)
    doc = CPRDocument(
        cpr=locked_cpr,
        kind=kind,
        title=title,
        document=document,
        created_by=created_by,
    )
    doc.save()
    return doc


@transaction.atomic
def delete_cpr_document(*, cpr: CPR, document_id: Any) -> None:
    """Delete a CPRDocument attachment from a non-canceled CPR."""

    locked_cpr = CPR.objects.select_for_update().get(pk=cpr.pk)
    block_reason = get_cpr_document_edit_block_reason(locked_cpr)
    if block_reason:
        raise ValidationError(block_reason)
    doc = get_object_or_404(CPRDocument, pk=document_id, cpr=locked_cpr)
    doc.delete()


@transaction.atomic
def create_or_reuse_third_party_creditor(
    *,
    company: Company,
    created_by: Any,
    category: str,
    trading_company: Any = None,
    name: str = "",
    document: str = "",
    phone: str = "",
    email: str = "",
    notes: str = "",
) -> ThirdPartyCreditor:
    """Create a ThirdPartyCreditor or reuse an existing Trading-linked creditor for the company."""

    if category == ThirdPartyCreditor.Category.TRADING and trading_company is not None:
        existing = ThirdPartyCreditor.objects.filter(
            company=company,
            document=trading_company.cnpj,
        ).first()
        if existing is not None:
            if existing.trading_company_id == trading_company.pk:
                if not existing.is_active:
                    existing.is_active = True
                    existing.save(update_fields=["is_active", "updated_at"])
                return existing
            raise ValidationError(
                {"trading_company": _("Já existe um credor cadastrado com o CNPJ desta trading.")}
            )

    creditor = ThirdPartyCreditor(
        company=company,
        category=category,
        trading_company=trading_company,
        name=name,
        document=document,
        phone=phone,
        email=email,
        notes=notes,
        created_by=created_by,
    )
    creditor.save()
    return creditor
