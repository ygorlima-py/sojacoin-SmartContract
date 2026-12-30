"""Read-only BarterOrder toolkit for AI agents."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from django.core.exceptions import ValidationError
from django.db.models import Count, Q, QuerySet, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from agents.exceptions import AgentValidationError
from agents.toolkits.base import BaseDomainToolkit
from barter.models import (
    CPR,
    BarterOrder,
    BarterOrderInvoice,
    Currency,
    TradingContract,
    kg_to_bags,
)
from barter.services.operations import cancel_barter_order
from barter.views.common import pct
from geomonitoring.rules import visible_farms_for_user
from receipts.models import Receipt

_VALID_STATUSES = frozenset(BarterOrder.Status.values)
_VALID_DELIVERY_MODES = frozenset(BarterOrder.DeliveryMode.values)
_VALID_CURRENCIES = frozenset(Currency.values)
_MAX_RELATED_ROWS = 20
_MAX_CHILD_DOCS = 10


def _order_overdue_info(order: BarterOrder, *, today: date) -> tuple[bool, int]:
    """Return ``(is_overdue, days_overdue)`` for an order against ``today``."""

    terminal_or_draft = (
        BarterOrder.Status.DRAFT,
        BarterOrder.Status.SETTLED,
        BarterOrder.Status.CANCELED,
    )
    is_past_due = bool(
        order.due_date
        and order.due_date < today
        and order.pending_financial_kg > 0
        and order.status not in terminal_or_draft
    )
    is_overdue = order.status == BarterOrder.Status.DEFAULTED or is_past_due
    if not is_overdue or not order.due_date:
        return False, 0
    return True, max(0, (today - order.due_date).days)


def _serialize_order_item(
    order: BarterOrder,
    *,
    is_business: bool,
    today: date,
) -> dict[str, Any]:
    """Serialize a BarterOrder into a concise table item with precomputed balances."""

    is_overdue, days_overdue = _order_overdue_info(order, today=today)
    invoiced_total = getattr(order, "invoiced_total", None)
    if invoiced_total is None:
        invoiced_total = Decimal("0.00")

    item: dict[str, Any] = {
        "id": order.pk,
        "order_number": order.order_number,
        "crop_year": order.crop_year,
        "producer_name": order.participant.name,
        "delivery_mode": order.delivery_mode,
        "delivery_mode_label": str(order.get_delivery_mode_display()),
        "status": order.status,
        "status_label": str(order.get_status_display()),
        "currency": order.currency,
        "package_value": float(order.package_value),
        "locked_price_per_bag": float(order.locked_price_per_bag),
        "due_date": BaseDomainToolkit.iso_date(order.due_date),
        "is_overdue": is_overdue,
        "days_overdue": days_overdue,
        "locked_kg": int(order.locked_kg),
        "locked_bags": float(order.locked_bags),
        "delivered_physical_kg": int(order.delivered_physical_kg),
        "delivered_physical_bags": float(order.delivered_physical_bags),
        "settled_financial_kg": int(order.settled_financial_kg),
        "settled_financial_bags": float(order.settled_financial_bags),
        "pending_physical_bags": float(kg_to_bags(order.pending_physical_kg)),
        "pending_financial_bags": float(kg_to_bags(order.pending_financial_kg)),
        "physical_pct": pct(order.delivered_physical_kg, order.locked_kg),
        "financial_pct": pct(order.settled_financial_kg, order.locked_kg),
        "invoiced_total": float(Decimal(invoiced_total).quantize(Decimal("0.01"))),
    }
    if is_business:
        item["unit_name"] = order.unit.name if order.unit_id else ""
        item["responsible_name"] = BaseDomainToolkit.user_display_name(
            order.responsible_user
        )
    return item


class BarterOrderToolkit(BaseDomainToolkit):
    """Permissive toolkit exposing ``summary()``, ``list()``, and ``get()`` for BarterOrders."""

    def _base_queryset(self) -> QuerySet[BarterOrder]:
        qs = BarterOrder.objects.select_related(
            "unit",
            "participant",
            "farm_property",
            "delivery_unit",
            "responsible_user",
            "responsible_user__profile",
        )
        return self.scoped_queryset(qs)

    def summary(
        self,
        *,
        crop_year: str | None = None,
        status: str | None = None,
        delivery_mode: str | None = None,
    ) -> dict[str, Any]:
        """Return aggregated BarterOrder volumes, invoiced totals, and overdue alerts."""

        clean_status = self.validate_choice(
            status, _VALID_STATUSES, "Status inválido para pedido em barter."
        )
        clean_mode = self.validate_choice(
            delivery_mode,
            _VALID_DELIVERY_MODES,
            "Modalidade de entrega inválida. Use 'own_unit' ou 'external_trading'.",
        )
        clean_crop_year = (crop_year or "").strip()

        qs = self._base_queryset()
        if clean_crop_year:
            qs = qs.filter(crop_year__iexact=clean_crop_year)
        if clean_status is not None:
            qs = qs.filter(status=clean_status)
        if clean_mode is not None:
            qs = qs.filter(delivery_mode=clean_mode)

        status_rows = qs.values("status").annotate(total=Count("pk"))
        counts_by_status = {key: 0 for key in BarterOrder.Status.values}
        for row in status_rows:
            counts_by_status[row["status"]] = int(row["total"])

        non_canceled = qs.exclude(status=BarterOrder.Status.CANCELED)
        agg = non_canceled.aggregate(
            locked_kg=Sum("locked_kg"),
            delivered_kg=Sum("delivered_physical_kg"),
            settled_kg=Sum("settled_financial_kg"),
            total_brl=Sum("package_value", filter=Q(currency=Currency.BRL)),
            total_usd=Sum("package_value", filter=Q(currency=Currency.USD)),
        )
        invoice_agg = BarterOrderInvoice.objects.filter(
            barter_order__in=non_canceled
        ).aggregate(
            invoiced_brl=Sum(
                "invoice_value", filter=Q(barter_order__currency=Currency.BRL)
            ),
            invoiced_usd=Sum(
                "invoice_value", filter=Q(barter_order__currency=Currency.USD)
            ),
        )

        locked_kg = int(agg["locked_kg"] or 0)
        delivered_kg = int(agg["delivered_kg"] or 0)
        settled_kg = int(agg["settled_kg"] or 0)
        pending_physical_kg = max(0, locked_kg - delivered_kg)
        pending_financial_kg = max(0, locked_kg - settled_kg)

        today = timezone.localdate()
        overdue_open_count = non_canceled.filter(
            due_date__lt=today,
            status__in=(
                BarterOrder.Status.ACTIVE,
                BarterOrder.Status.PARTIAL_DELIVERY,
                BarterOrder.Status.DEFAULTED,
            ),
        ).count()

        return {
            "filters": {
                "crop_year": clean_crop_year or None,
                "status": clean_status,
                "delivery_mode": clean_mode,
            },
            "counts": {
                "total": sum(counts_by_status.values()),
                "non_canceled": non_canceled.count(),
                "by_status": counts_by_status,
            },
            "volumes": {
                "locked_kg": locked_kg,
                "locked_bags": float(kg_to_bags(locked_kg)),
                "delivered_physical_kg": delivered_kg,
                "delivered_physical_bags": float(kg_to_bags(delivered_kg)),
                "pending_physical_kg": pending_physical_kg,
                "pending_physical_bags": float(kg_to_bags(pending_physical_kg)),
                "settled_financial_kg": settled_kg,
                "settled_financial_bags": float(kg_to_bags(settled_kg)),
                "pending_financial_kg": pending_financial_kg,
                "pending_financial_bags": float(kg_to_bags(pending_financial_kg)),
                "physical_progress_pct": pct(delivered_kg, locked_kg),
                "financial_progress_pct": pct(settled_kg, locked_kg),
            },
            "financials": {
                "total_brl": float(
                    Decimal(agg["total_brl"] or Decimal("0.00")).quantize(
                        Decimal("0.01")
                    )
                ),
                "total_usd": float(
                    Decimal(agg["total_usd"] or Decimal("0.00")).quantize(
                        Decimal("0.01")
                    )
                ),
                "invoiced_brl": float(
                    Decimal(invoice_agg["invoiced_brl"] or Decimal("0.00")).quantize(
                        Decimal("0.01")
                    )
                ),
                "invoiced_usd": float(
                    Decimal(invoice_agg["invoiced_usd"] or Decimal("0.00")).quantize(
                        Decimal("0.01")
                    )
                ),
            },
            "alerts": {
                "defaulted_count": counts_by_status[BarterOrder.Status.DEFAULTED],
                "overdue_open_count": overdue_open_count,
            },
        }

    def list(
        self,
        *,
        search: str | None = None,
        status: str | None = None,
        delivery_mode: str | None = None,
        crop_year: str | None = None,
        participant_id: int | None = None,
        currency: str | None = None,
        overdue_only: bool = False,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Search and paginate visible BarterOrders with precomputed balances and overdue flags."""

        clean_status = self.validate_choice(
            status, _VALID_STATUSES, "Status inválido para pedido em barter."
        )
        clean_mode = self.validate_choice(
            delivery_mode,
            _VALID_DELIVERY_MODES,
            "Modalidade de entrega inválida. Use 'own_unit' ou 'external_trading'.",
        )
        clean_currency = self.validate_choice(
            currency,
            _VALID_CURRENCIES,
            "Moeda inválida. Use 'BRL' ou 'USD'.",
            uppercase=True,
        )
        if participant_id is not None and (
            isinstance(participant_id, bool)
            or not isinstance(participant_id, int)
            or participant_id < 1
        ):
            raise AgentValidationError(
                "O identificador do produtor deve ser um inteiro positivo."
            )
        if not isinstance(overdue_only, bool):
            raise AgentValidationError("O filtro 'overdue_only' deve ser booleano.")

        bounded_limit = self.clamp_limit(limit)

        if participant_id is not None and not (
            self.scoped_participants().filter(pk=participant_id).exists()
        ):
            # Prevent probing whether an out-of-scope producer has orders.
            return {
                "total_matching": 0,
                "returned": 0,
                "truncated": False,
                "items": [],
            }

        qs = self._base_queryset().annotate(
            invoiced_total=Coalesce(Sum("invoices__invoice_value"), Decimal("0.00"))
        )
        if clean_status is not None:
            qs = qs.filter(status=clean_status)
        if clean_mode is not None:
            qs = qs.filter(delivery_mode=clean_mode)
        if clean_currency is not None:
            qs = qs.filter(currency=clean_currency)
        if participant_id is not None:
            qs = qs.filter(participant_id=participant_id)

        clean_crop_year = (crop_year or "").strip()
        if clean_crop_year:
            qs = qs.filter(crop_year__iexact=clean_crop_year)

        clean_search = (search or "").strip()
        if clean_search:
            qs = qs.filter(
                Q(order_number__icontains=clean_search)
                | Q(participant__name__icontains=clean_search)
                | Q(crop_year__icontains=clean_search)
                | Q(package_description__icontains=clean_search)
            )

        today = timezone.localdate()
        if overdue_only:
            qs = qs.filter(
                Q(status=BarterOrder.Status.DEFAULTED)
                | Q(
                    due_date__lt=today,
                    status__in=(
                        BarterOrder.Status.ACTIVE,
                        BarterOrder.Status.PARTIAL_DELIVERY,
                    ),
                )
            )

        total_matching = qs.count()
        rows = list(qs.order_by("-created_at", "-pk")[:bounded_limit])
        is_business = self.ctx.is_business_workspace
        items = [
            _serialize_order_item(row, is_business=is_business, today=today)
            for row in rows
        ]
        return {
            "total_matching": total_matching,
            "returned": len(items),
            "truncated": total_matching > len(items),
            "items": items,
        }

    def get(self, *, order_id: int) -> dict[str, Any]:
        """Return a scoped detailed dossier for one BarterOrder."""

        if (
            isinstance(order_id, bool)
            or not isinstance(order_id, int)
            or order_id < 1
        ):
            raise AgentValidationError(
                "O identificador do pedido deve ser um inteiro positivo."
            )

        scoped_qs = (
            self._base_queryset()
            .annotate(
                invoiced_total=Coalesce(Sum("invoices__invoice_value"), Decimal("0.00"))
            )
            .prefetch_related(
                "invoices",
                "trading_allocations__trading_contract",
                "cprs",
                "own_unit_deliveries__receipt__unit",
            )
        )
        order = self.get_object_or_not_found(scoped_qs, pk=order_id)
        today = timezone.localdate()

        visible_farm_ids = set(
            visible_farms_for_user(self.ctx.user, company=self.ctx.company).values_list(
                "pk", flat=True
            )
        )
        visible_contract_ids = set(
            self.scoped_queryset(TradingContract.objects.all()).values_list(
                "pk", flat=True
            )
        )
        visible_cpr_ids = set(
            self.scoped_queryset(CPR.objects.all()).values_list("pk", flat=True)
        )
        visible_receipt_ids = set(
            self.scoped_queryset(Receipt.objects.all()).values_list("pk", flat=True)
        )

        data = _serialize_order_item(
            order, is_business=self.ctx.is_business_workspace, today=today
        )
        data.update(
            {
                "participant_id": order.participant_id,
                "package_description": order.package_description,
                "farm_name": (
                    order.farm_property.name
                    if order.farm_property_id
                    and order.farm_property_id in visible_farm_ids
                    else ""
                ),
                "delivery_unit_name": (
                    order.delivery_unit.name if order.delivery_unit_id else ""
                ),
                "has_order_document": bool(order.order_document),
                "trading_allocations": [
                    {
                        "allocation_id": alloc.pk,
                        "contract_id": alloc.trading_contract_id,
                        "contract_number": alloc.trading_contract.contract_number,
                        "trading_name": alloc.trading_contract.trading_name,
                        "contract_status": alloc.trading_contract.status,
                        "allocated_kg": int(alloc.allocated_kg),
                        "allocated_bags": float(kg_to_bags(alloc.allocated_kg)),
                    }
                    for alloc in sorted(
                        order.trading_allocations.all(), key=lambda a: a.pk
                    )
                    if alloc.trading_contract_id in visible_contract_ids
                ][:_MAX_RELATED_ROWS],
                "cprs": [
                    {
                        "id": cpr.pk,
                        "cpr_number": cpr.cpr_number,
                        "status": cpr.status,
                        "status_label": str(cpr.get_status_display()),
                        "due_date": self.iso_date(cpr.due_date),
                        "initial_bags": float(cpr.initial_bags),
                        "outstanding_bags": float(cpr.outstanding_bags),
                    }
                    for cpr in sorted(
                        order.cprs.all(),
                        key=lambda c: (c.priority, c.due_date, c.pk),
                    )
                    if cpr.pk in visible_cpr_ids
                ][:_MAX_RELATED_ROWS],
                "invoices": [
                    {
                        "id": inv.pk,
                        "invoice_number": inv.invoice_number,
                        "issued_at": self.iso_date(inv.issued_at),
                        "invoice_value": (
                            float(inv.invoice_value)
                            if inv.invoice_value is not None
                            else None
                        ),
                        "notes": inv.notes,
                        "has_document": bool(inv.document),
                    }
                    for inv in list(order.invoices.all())[:_MAX_CHILD_DOCS]
                ],
                "own_unit_deliveries": (
                    [
                        {
                            "id": link.pk,
                            "receipt_id": link.receipt_id,
                            "unit_name": link.receipt.unit.name,
                            "receipt_status": link.receipt.status,
                            "allocated_kg": int(link.allocated_kg),
                            "allocated_bags": float(kg_to_bags(link.allocated_kg)),
                            "physical_applied": bool(link.physical_applied),
                            "financial_settled": bool(link.financial_settled),
                        }
                        for link in list(order.own_unit_deliveries.all())
                        if link.receipt_id in visible_receipt_ids
                    ][:_MAX_CHILD_DOCS]
                    if order.delivery_mode == BarterOrder.DeliveryMode.OWN_UNIT
                    else []
                ),
            }
        )
        return data

    def cancel(self, *, order_id: int) -> dict[str, Any]:
        """Cancel a visible BarterOrder via ``cancel_barter_order`` under ``can_manage_orders``."""

        self.require_permission("can_manage_orders")
        clean_id = self.validate_positive_id(
            order_id,
            "O identificador do pedido deve ser um inteiro positivo.",
        )
        order = self.get_object_or_not_found(self._base_queryset(), pk=clean_id)
        try:
            canceled = cancel_barter_order(order=order)
        except ValidationError as exc:
            raise AgentValidationError(self.format_validation_error(exc)) from exc

        return {
            "id": canceled.pk,
            "order_number": canceled.order_number,
            "status": canceled.status,
            "status_label": str(canceled.get_status_display()),
            "producer_name": order.participant.name,
            "locked_bags": float(canceled.locked_bags),
        }
