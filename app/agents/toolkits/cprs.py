"""Read-only CPR guarantee toolkit for AI agents."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from django.core.exceptions import ValidationError
from django.db.models import Count, Q, QuerySet, Sum
from django.utils import timezone

from agents.exceptions import AgentValidationError
from agents.toolkits.base import BaseDomainToolkit
from barter.models import (
    CPR,
    BarterOrder,
    Currency,
    TradingContract,
    kg_to_bags,
)
from barter.services.cpr import cancel_cpr
from barter.views.common import pct

_VALID_STATUSES = frozenset(CPR.Status.values)
_VALID_MODALITIES = frozenset(CPR.Modality.values)
_MAX_RELATED_ROWS = 20
_MAX_CHILD_DOCS = 10
_UNREGISTERED_FILTER = Q(registry_entity=CPR.RegistryEntity.UNREGISTERED) | ~Q(
    registration_status=CPR.RegistrationStatus.REGISTERED
)


def _cpr_overdue_info(cpr: CPR, *, today: date) -> tuple[bool, int]:
    """Return ``(is_overdue, days_overdue)`` for a CPR against ``today``."""

    is_past_due = bool(
        cpr.due_date
        and cpr.due_date < today
        and cpr.status in (CPR.Status.OPEN, CPR.Status.PARTIAL)
    )
    is_overdue = cpr.status == CPR.Status.OVERDUE or is_past_due
    if not is_overdue or not cpr.due_date or cpr.due_date >= today:
        return is_overdue, 0
    return True, (today - cpr.due_date).days


def _serialize_cpr_item(
    cpr: CPR,
    *,
    is_business: bool,
    today: date,
) -> dict[str, Any]:
    """Serialize a CPR into a concise summary row with precomputed bag balances."""

    is_overdue, days_overdue = _cpr_overdue_info(cpr, today=today)
    settled_kg = int(cpr.settled_kg or 0)
    initial_kg = int(cpr.initial_kg or 0)

    item: dict[str, Any] = {
        "id": cpr.pk,
        "cpr_number": cpr.cpr_number,
        "crop_year": cpr.crop_year,
        "commodity": cpr.commodity,
        "producer_name": cpr.participant.name,
        "issuer_name": cpr.issuer_name or cpr.participant.name,
        "modality": cpr.modality,
        "modality_label": str(cpr.get_modality_display()),
        "status": cpr.status,
        "status_label": str(cpr.get_status_display()),
        "priority": int(cpr.priority),
        "issue_date": BaseDomainToolkit.iso_date(cpr.issue_date),
        "due_date": BaseDomainToolkit.iso_date(cpr.due_date),
        "is_overdue": is_overdue,
        "days_overdue": days_overdue,
        "registration_status": cpr.registration_status,
        "registration_status_label": str(cpr.get_registration_status_display()),
        "registry_entity": cpr.registry_entity,
        "registry_entity_label": str(cpr.get_registry_entity_display()),
        "registry_asset_code": cpr.registry_asset_code,
        "needs_registration_alert": bool(cpr.needs_registration_alert),
        "holder_status": cpr.holder_status,
        "holder_status_label": str(cpr.get_holder_status_display()),
        "initial_kg": initial_kg,
        "initial_bags": float(cpr.initial_bags),
        "settled_kg": settled_kg,
        "settled_bags": float(kg_to_bags(settled_kg)),
        "outstanding_kg": int(cpr.outstanding_kg),
        "outstanding_bags": float(cpr.outstanding_bags),
        "settled_pct": pct(settled_kg, initial_kg),
        "currency": cpr.currency,
        "reference_value": (
            float(cpr.reference_value) if cpr.reference_value is not None else None
        ),
    }
    if is_business:
        item["unit_name"] = cpr.unit.name if cpr.unit_id else ""
        item["responsible_name"] = BaseDomainToolkit.user_display_name(
            cpr.responsible_user
        )
    return item


class CPRToolkit(BaseDomainToolkit):
    """Permissive toolkit exposing ``summary()``, ``list()``, and ``get()`` for CPRs."""

    def _base_queryset(self) -> QuerySet[CPR]:
        qs = CPR.objects.select_related(
            "company",
            "unit",
            "participant",
            "delivery_unit",
            "delivery_warehouse__trading_company",
            "original_creditor",
            "endorsed_to_creditor",
            "responsible_user",
            "responsible_user__profile",
        )
        return self.scoped_queryset(qs)

    def summary(
        self,
        *,
        crop_year: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        """Return aggregated CPR balances, modality breakdown, and formalization alerts."""

        clean_status = self.validate_choice(
            status, _VALID_STATUSES, "Status inválido para CPR."
        )
        clean_crop_year = (crop_year or "").strip()

        qs = self._base_queryset()
        if clean_crop_year:
            qs = qs.filter(crop_year__iexact=clean_crop_year)
        if clean_status is not None:
            qs = qs.filter(status=clean_status)

        status_rows = qs.values("status").annotate(total=Count("pk"))
        counts_by_status = {key: 0 for key in CPR.Status.values}
        for row in status_rows:
            counts_by_status[row["status"]] = int(row["total"])

        non_canceled = qs.exclude(status=CPR.Status.CANCELED)
        agg = non_canceled.aggregate(
            initial_kg=Sum("initial_kg"),
            settled_kg=Sum("settled_kg"),
            reference_brl=Sum("reference_value", filter=Q(currency=Currency.BRL)),
            reference_usd=Sum("reference_value", filter=Q(currency=Currency.USD)),
            physical_count=Count("pk", filter=Q(modality=CPR.Modality.PHYSICAL)),
            financial_count=Count("pk", filter=Q(modality=CPR.Modality.FINANCIAL)),
        )

        initial_kg = int(agg["initial_kg"] or 0)
        settled_kg = int(agg["settled_kg"] or 0)
        outstanding_kg = max(0, initial_kg - settled_kg)

        today = timezone.localdate()
        past_due_open_count = non_canceled.filter(
            due_date__lt=today,
            status__in=(CPR.Status.OPEN, CPR.Status.PARTIAL),
        ).count()
        unregistered_count = (
            non_canceled.exclude(status=CPR.Status.SETTLED)
            .filter(_UNREGISTERED_FILTER)
            .count()
        )
        endorsed_count = non_canceled.filter(
            holder_status=CPR.HolderStatus.ENDORSED
        ).count()

        return {
            "filters": {
                "crop_year": clean_crop_year or None,
                "status": clean_status,
            },
            "counts": {
                "total": sum(counts_by_status.values()),
                "non_canceled": non_canceled.count(),
                "by_status": counts_by_status,
                "by_modality": {
                    CPR.Modality.PHYSICAL: int(agg["physical_count"] or 0),
                    CPR.Modality.FINANCIAL: int(agg["financial_count"] or 0),
                },
            },
            "volumes": {
                "initial_kg": initial_kg,
                "initial_bags": float(kg_to_bags(initial_kg)),
                "settled_kg": settled_kg,
                "settled_bags": float(kg_to_bags(settled_kg)),
                "outstanding_kg": outstanding_kg,
                "outstanding_bags": float(kg_to_bags(outstanding_kg)),
                "settled_pct": pct(settled_kg, initial_kg),
            },
            "financials": {
                "reference_brl": float(
                    Decimal(agg["reference_brl"] or Decimal("0.00")).quantize(
                        Decimal("0.01")
                    )
                ),
                "reference_usd": float(
                    Decimal(agg["reference_usd"] or Decimal("0.00")).quantize(
                        Decimal("0.01")
                    )
                ),
            },
            "alerts": {
                "overdue_count": counts_by_status[CPR.Status.OVERDUE],
                "past_due_open_count": past_due_open_count,
                "unregistered_count": unregistered_count,
                "endorsed_count": endorsed_count,
            },
        }

    def list(
        self,
        *,
        search: str | None = None,
        status: str | None = None,
        modality: str | None = None,
        crop_year: str | None = None,
        unregistered_only: bool = False,
        participant_id: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Search and paginate visible CPRs with precomputed bag balances and alerts."""

        clean_status = self.validate_choice(
            status, _VALID_STATUSES, "Status inválido para CPR."
        )
        clean_modality = self.validate_choice(
            modality,
            _VALID_MODALITIES,
            "Modalidade inválida para CPR. Use 'physical' ou 'financial'.",
        )
        if participant_id is not None and (
            isinstance(participant_id, bool)
            or not isinstance(participant_id, int)
            or participant_id < 1
        ):
            raise AgentValidationError(
                "O identificador do produtor deve ser um inteiro positivo."
            )
        if not isinstance(unregistered_only, bool):
            raise AgentValidationError(
                "O filtro 'unregistered_only' deve ser booleano."
            )

        bounded_limit = self.clamp_limit(limit)

        if participant_id is not None and not (
            self.scoped_participants().filter(pk=participant_id).exists()
        ):
            # Prevent probing whether an out-of-scope producer holds CPRs.
            return {
                "total_matching": 0,
                "returned": 0,
                "truncated": False,
                "items": [],
            }

        qs = self._base_queryset()
        if clean_status is not None:
            qs = qs.filter(status=clean_status)
        if clean_modality is not None:
            qs = qs.filter(modality=clean_modality)
        if participant_id is not None:
            qs = qs.filter(participant_id=participant_id)

        clean_crop_year = (crop_year or "").strip()
        if clean_crop_year:
            qs = qs.filter(crop_year__iexact=clean_crop_year)

        if unregistered_only:
            qs = qs.exclude(
                status__in=(CPR.Status.CANCELED, CPR.Status.SETTLED)
            ).filter(_UNREGISTERED_FILTER)

        clean_search = (search or "").strip()
        if clean_search:
            qs = qs.filter(
                Q(cpr_number__icontains=clean_search)
                | Q(participant__name__icontains=clean_search)
                | Q(issuer_name__icontains=clean_search)
                | Q(crop_year__icontains=clean_search)
                | Q(registry_asset_code__icontains=clean_search)
                | Q(registry_entity__icontains=clean_search)
                | Q(original_creditor_name__icontains=clean_search)
                | Q(original_creditor__name__icontains=clean_search)
                | Q(endorsed_to_name__icontains=clean_search)
                | Q(endorsed_to_creditor__name__icontains=clean_search)
            )

        total_matching = qs.count()
        rows = list(qs.order_by("priority", "due_date", "pk")[:bounded_limit])
        is_business = self.ctx.is_business_workspace
        today = timezone.localdate()
        items = [
            _serialize_cpr_item(row, is_business=is_business, today=today)
            for row in rows
        ]
        return {
            "total_matching": total_matching,
            "returned": len(items),
            "truncated": total_matching > len(items),
            "items": items,
        }

    def get(self, *, cpr_id: int) -> dict[str, Any]:
        """Return a scoped detailed dossier for one CPR guarantee."""

        if (
            isinstance(cpr_id, bool)
            or not isinstance(cpr_id, int)
            or cpr_id < 1
        ):
            raise AgentValidationError(
                "O identificador da CPR deve ser um inteiro positivo."
            )

        scoped_qs = self._base_queryset().prefetch_related(
            "orders",
            "documents",
            "settlement_allocations__settlement__trading_contract",
        )
        cpr = self.get_object_or_not_found(scoped_qs, pk=cpr_id)
        today = timezone.localdate()

        visible_order_ids = set(
            self.scoped_queryset(BarterOrder.objects.all()).values_list(
                "pk", flat=True
            )
        )
        visible_contract_ids = set(
            self.scoped_queryset(TradingContract.objects.all()).values_list(
                "pk", flat=True
            )
        )

        delivery_warehouse_name = (
            f"{cpr.delivery_warehouse.trading_company.name} — {cpr.delivery_warehouse.name}"
            if cpr.delivery_warehouse_id
            else ""
        )

        allocations_payload = []
        for alloc in sorted(
            cpr.settlement_allocations.all(),
            key=lambda a: (a.settlement.settled_at, a.pk),
            reverse=True,
        )[:_MAX_RELATED_ROWS]:
            contract = alloc.settlement.trading_contract
            contract_visible = contract.pk in visible_contract_ids
            # Preserve the CPR's settlement math while masking out-of-scope contract IDs/names.
            allocations_payload.append(
                {
                    "allocation_id": alloc.pk,
                    "settled_at": self.iso_date(alloc.settlement.settled_at),
                    "settled_kg": int(alloc.settled_kg),
                    "settled_bags": float(kg_to_bags(alloc.settled_kg)),
                    "contract_id": contract.pk if contract_visible else None,
                    "contract_number": (
                        contract.contract_number if contract_visible else ""
                    ),
                    "trading_name": contract.trading_name if contract_visible else "",
                }
            )

        data = _serialize_cpr_item(
            cpr, is_business=self.ctx.is_business_workspace, today=today
        )
        data.update(
            {
                "participant_id": cpr.participant_id,
                "issuer_document": cpr.formatted_issuer_document,
                "original_creditor_type": cpr.original_creditor_type,
                "original_creditor_type_label": str(
                    cpr.get_original_creditor_type_display()
                ),
                "original_creditor_name": str(cpr.original_creditor_display),
                "endorsed_to_name": str(cpr.endorsed_to_display),
                "financial_index": cpr.financial_index,
                "registered_at": self.iso_date(cpr.registered_at),
                "delivery_unit_name": (
                    cpr.delivery_unit.name if cpr.delivery_unit_id else ""
                ),
                "delivery_warehouse_name": delivery_warehouse_name,
                "delivery_location": cpr.delivery_location,
                "has_signed_document": bool(cpr.signed_document),
                "has_registration_certificate": bool(cpr.registration_certificate),
                "orders": [
                    {
                        "id": order.pk,
                        "order_number": order.order_number,
                        "crop_year": order.crop_year,
                        "status": order.status,
                        "status_label": str(order.get_status_display()),
                        "locked_bags": float(order.locked_bags),
                        "pending_financial_bags": float(
                            kg_to_bags(order.pending_financial_kg)
                        ),
                    }
                    for order in sorted(
                        cpr.orders.all(),
                        key=lambda o: (o.created_at, o.pk),
                        reverse=True,
                    )
                    if order.pk in visible_order_ids
                ][:_MAX_RELATED_ROWS],
                "settlement_allocations": allocations_payload,
                "documents": [
                    {
                        "id": doc.pk,
                        "kind": doc.kind,
                        "kind_label": str(doc.get_kind_display()),
                        "title": doc.title,
                        "created_at": self.iso_date(doc.created_at.date()),
                        "has_document": bool(doc.document),
                    }
                    for doc in list(cpr.documents.all())[:_MAX_CHILD_DOCS]
                ],
            }
        )
        return data

    def cancel(self, *, cpr_id: int) -> dict[str, Any]:
        """Cancel a visible CPR via ``cancel_cpr`` under ``can_manage_cprs``."""

        self.require_permission("can_manage_cprs")
        clean_id = self.validate_positive_id(
            cpr_id,
            "O identificador da CPR deve ser um inteiro positivo.",
        )
        cpr = self.get_object_or_not_found(self._base_queryset(), pk=clean_id)
        try:
            canceled = cancel_cpr(cpr=cpr)
        except ValidationError as exc:
            raise AgentValidationError(self.format_validation_error(exc)) from exc

        return {
            "id": canceled.pk,
            "cpr_number": canceled.cpr_number,
            "status": canceled.status,
            "status_label": str(canceled.get_status_display()),
            "producer_name": cpr.participant.name,
            "initial_bags": float(canceled.initial_bags),
        }
