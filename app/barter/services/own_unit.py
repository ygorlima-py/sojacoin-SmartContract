"""Integration services linking own-warehouse receipts and issuance batches to BarterOrders."""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from barter.models import CPR, BarterOrder, OwnUnitOrderDelivery
from barter.services.operations import _sync_cpr_status, _sync_order_status
from issuance_batches.models import IssuanceBatch, IssuanceBatchReceipt
from receipts.models import Receipt


def _apply_physical_delivery_to_order(delivery: OwnUnitOrderDelivery) -> None:
    """Increment delivered_physical_kg on the linked BarterOrder once per delivery."""

    if delivery.physical_applied:
        return
    order = BarterOrder.objects.select_for_update().get(pk=delivery.barter_order_id)
    order.delivered_physical_kg += delivery.allocated_kg
    _sync_order_status(order)
    order.save()
    delivery.physical_applied = True
    delivery.save(update_fields=("physical_applied", "updated_at"))


def _apply_financial_settlement_to_order_and_cprs(
    delivery: OwnUnitOrderDelivery,
    *,
    batch: IssuanceBatch | None = None,
) -> None:
    """Increment settled_financial_kg on BarterOrder and abate linked CPRs by priority."""

    if delivery.financial_settled:
        return
    if not delivery.physical_applied:
        _apply_physical_delivery_to_order(delivery)

    order = BarterOrder.objects.select_for_update().get(pk=delivery.barter_order_id)
    settled_delta = min(delivery.allocated_kg, order.pending_financial_kg)
    if settled_delta > 0:
        order.settled_financial_kg += settled_delta
        _sync_order_status(order)
        order.save()

        cpr_ids = list(
            CPR.objects.filter(
                company_id=order.company_id,
                participant_id=order.participant_id,
                orders=order,
            )
            .exclude(status=CPR.Status.CANCELED)
            .distinct()
            .values_list("pk", flat=True)
        )
        cprs = (
            CPR.objects.select_for_update()
            .filter(pk__in=cpr_ids)
            .order_by("priority", "due_date", "pk")
        )
        remaining_cpr_kg = settled_delta
        for cpr in cprs:
            if remaining_cpr_kg <= 0:
                break
            pending_cpr = cpr.outstanding_kg
            if pending_cpr <= 0:
                continue
            cpr_delta = min(remaining_cpr_kg, pending_cpr)
            cpr.settled_kg += cpr_delta
            _sync_cpr_status(cpr)
            cpr.save()
            remaining_cpr_kg -= cpr_delta

    delivery.financial_settled = True
    if batch is not None:
        delivery.issuance_batch = batch
        delivery.save(update_fields=("financial_settled", "issuance_batch", "updated_at"))
    else:
        delivery.save(update_fields=("financial_settled", "updated_at"))


@transaction.atomic
def sync_confirmed_receipt_to_barter(receipt: Receipt) -> int:
    """Apply physical delivery and Barter/CPR settlement when a Receipt confirms."""

    if not receipt.is_confirmed:
        return 0
    deliveries = (
        OwnUnitOrderDelivery.objects.select_for_update()
        .filter(receipt_id=receipt.pk)
        .filter(Q(physical_applied=False) | Q(financial_settled=False))
        .order_by("pk")
    )
    applied = 0
    for delivery in deliveries:
        if not delivery.physical_applied:
            _apply_physical_delivery_to_order(delivery)
        if not delivery.financial_settled:
            _apply_financial_settlement_to_order_and_cprs(delivery)
        applied += 1
    return applied


@transaction.atomic
def sync_completed_batch_to_barter(batch: IssuanceBatch) -> int:
    """Settle linked OwnUnitOrderDelivery records when an IssuanceBatch completes."""

    if batch.status != IssuanceBatch.Status.COMPLETED:
        return 0
    receipt_ids = list(
        IssuanceBatchReceipt.objects.filter(batch_id=batch.pk).values_list(
            "receipt_id", flat=True
        )
    )
    if not receipt_ids:
        return 0
    deliveries = (
        OwnUnitOrderDelivery.objects.select_for_update()
        .filter(receipt_id__in=receipt_ids, financial_settled=False)
        .order_by("pk")
    )
    settled = 0
    for delivery in deliveries:
        _apply_financial_settlement_to_order_and_cprs(delivery, batch=batch)
        settled += 1
    return settled


@transaction.atomic
def link_receipt_to_barter_order(
    *,
    barter_order: BarterOrder,
    receipt: Receipt,
    allocated_kg: int | None = None,
) -> OwnUnitOrderDelivery:
    """Link an own-warehouse Receipt to an OWN_UNIT BarterOrder and sync current state."""

    order = BarterOrder.objects.select_for_update().get(pk=barter_order.pk)
    if order.status == BarterOrder.Status.CANCELED:
        raise ValidationError(_("Não é possível vincular recebimento a pedido cancelado."))
    if receipt.status == Receipt.Status.CANCELLED:
        raise ValidationError(_("Não é possível vincular um recebimento cancelado."))

    ticket = getattr(receipt, "weighing_ticket", None)
    if allocated_kg is None:
        if ticket is None:
            raise ValidationError(
                {"allocated_kg": _("Informe o volume em kg quando o recebimento ainda não tem romaneio.")}
            )
        already_allocated = (
            OwnUnitOrderDelivery.objects.filter(receipt_id=receipt.pk).aggregate(
                total=models.Sum("allocated_kg")
            )["total"]
            or 0
        )
        available_receipt_kg = max(0, ticket.net_weight_kg - already_allocated)
        target_kg = min(available_receipt_kg, order.pending_physical_kg or available_receipt_kg)
        if target_kg <= 0:
            raise ValidationError(
                {"allocated_kg": _("Este recebimento não possui saldo disponível para alocação.")}
            )
        allocated_kg = target_kg

    delivery = OwnUnitOrderDelivery(
        barter_order=order,
        receipt=receipt,
        allocated_kg=allocated_kg,
    )
    delivery.save()

    if receipt.is_confirmed:
        _apply_physical_delivery_to_order(delivery)
        _apply_financial_settlement_to_order_and_cprs(delivery)
        return delivery

    completed_link = (
        IssuanceBatchReceipt.objects.select_related("batch")
        .filter(receipt_id=receipt.pk, batch__status=IssuanceBatch.Status.COMPLETED)
        .first()
    )
    if completed_link is not None:
        _apply_financial_settlement_to_order_and_cprs(delivery, batch=completed_link.batch)

    return delivery
