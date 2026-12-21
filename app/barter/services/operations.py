"""Transactional operations for triangular barter deliveries, NF-e matching, and settlements."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from barter.models import (
    CPR,
    BarterOrder,
    SettlementCPRAllocation,
    SettlementOrderAllocation,
    TradingContract,
    TradingContractAllocation,
    TradingDelivery,
    TradingSettlement,
)


def _sync_order_status(order: BarterOrder) -> None:
    """Update BarterOrder status based on settled and physical progress."""

    if order.status in (BarterOrder.Status.CANCELED, BarterOrder.Status.DRAFT):
        return
    if order.settled_financial_kg >= order.locked_kg:
        order.status = BarterOrder.Status.SETTLED
    elif order.delivered_physical_kg > 0 or order.settled_financial_kg > 0:
        order.status = BarterOrder.Status.PARTIAL_DELIVERY
    else:
        order.status = BarterOrder.Status.ACTIVE


def _sync_cpr_status(cpr: CPR, *, today: date | None = None) -> None:
    """Update CPR status based on settled progress and due date."""

    if cpr.status == CPR.Status.CANCELED:
        return
    ref_date = today or timezone.localdate()
    if cpr.settled_kg >= cpr.initial_kg:
        cpr.status = CPR.Status.SETTLED
    elif cpr.due_date < ref_date:
        cpr.status = CPR.Status.OVERDUE
    elif cpr.settled_kg > 0:
        cpr.status = CPR.Status.PARTIAL
    else:
        cpr.status = CPR.Status.OPEN


def _sync_contract_status(contract: TradingContract) -> None:
    """Update TradingContract status based on financial and physical progress."""

    if contract.status == TradingContract.Status.CANCELED:
        return
    if contract.settled_financial_kg >= contract.assigned_to_revenda_kg:
        contract.status = TradingContract.Status.SETTLED
    elif contract.delivered_physical_kg >= contract.assigned_to_revenda_kg:
        contract.status = TradingContract.Status.DELIVERED
    elif contract.delivered_physical_kg > 0 or contract.settled_financial_kg > 0:
        contract.status = TradingContract.Status.PARTIAL_DELIVERY
    else:
        contract.status = TradingContract.Status.ACTIVE


@transaction.atomic
def record_trading_delivery(
    *,
    trading_contract: TradingContract,
    romaneio_number: str,
    delivered_at: datetime,
    gross_weight_kg: int,
    tare_kg: int,
    created_by: Any,
    barter_order: BarterOrder | None = None,
    farm_property: Any = None,
    truck_plate: str = "",
    moisture_deduction_kg: int = 0,
    impurity_deduction_kg: int = 0,
    damaged_deduction_kg: int = 0,
    other_deductions_kg: int = 0,
    romaneio_document: Any = None,
    nfe_operation_mode: str = TradingDelivery.NfeOperationMode.DIRECT,
    nfe_access_key: str = "",
    nfe_number: str = "",
    nfe_contract_ref: str = "",
    nfe_document: Any = None,
    secondary_nfe_access_key: str = "",
    secondary_nfe_number: str = "",
    secondary_nfe_document: Any = None,
    xml_document: Any = None,
) -> TradingDelivery:
    """Record a Trading weighing ticket and update physical balances (without settling debt)."""

    contract = TradingContract.objects.select_for_update().get(pk=trading_contract.pk)
    if contract.status == TradingContract.Status.CANCELED:
        raise ValidationError(_("Não é possível registrar entrega em contrato cancelado."))

    delivery = TradingDelivery(
        trading_contract=contract,
        barter_order=barter_order,
        farm_property=farm_property,
        romaneio_number=romaneio_number,
        delivered_at=delivered_at,
        truck_plate=truck_plate,
        gross_weight_kg=gross_weight_kg,
        tare_kg=tare_kg,
        moisture_deduction_kg=moisture_deduction_kg,
        impurity_deduction_kg=impurity_deduction_kg,
        damaged_deduction_kg=damaged_deduction_kg,
        other_deductions_kg=other_deductions_kg,
        nfe_operation_mode=nfe_operation_mode or TradingDelivery.NfeOperationMode.DIRECT,
        nfe_access_key=nfe_access_key,
        nfe_number=nfe_number,
        nfe_contract_ref=nfe_contract_ref,
        secondary_nfe_access_key=secondary_nfe_access_key,
        secondary_nfe_number=secondary_nfe_number,
        created_by=created_by,
    )
    if romaneio_document is not None:
        delivery.romaneio_document = romaneio_document
    if nfe_document is not None:
        delivery.nfe_document = nfe_document
    if secondary_nfe_document is not None:
        delivery.secondary_nfe_document = secondary_nfe_document
    if xml_document is not None:
        delivery.xml_document = xml_document
    delivery.save()

    # Track physical progress up to the assigned quota on allocated BarterOrders.
    remaining_for_revenda = max(
        0, contract.assigned_to_revenda_kg - contract.delivered_physical_kg
    )
    allocatable_kg = min(delivery.net_weight_kg, remaining_for_revenda)

    contract.delivered_physical_kg += delivery.net_weight_kg
    _sync_contract_status(contract)
    contract.save()

    if allocatable_kg > 0:
        allocations = (
            TradingContractAllocation.objects.select_for_update()
            .select_related("barter_order")
            .filter(trading_contract=contract)
            .order_by("barter_order__due_date", "barter_order__pk")
        )
        remaining_to_allocate = allocatable_kg
        for alloc in allocations:
            if remaining_to_allocate <= 0:
                break
            order = BarterOrder.objects.select_for_update().get(pk=alloc.barter_order_id)
            order_cap = min(alloc.allocated_kg, order.pending_physical_kg)
            if order_cap <= 0:
                continue
            delta = min(remaining_to_allocate, order_cap)
            order.delivered_physical_kg += delta
            _sync_order_status(order)
            order.save()
            remaining_to_allocate -= delta

    return delivery


@transaction.atomic
def attach_delivery_nfe(
    *,
    delivery: TradingDelivery,
    nfe_access_key: str,
    nfe_contract_ref: str,
    nfe_number: str = "",
    nfe_document: Any = None,
    xml_document: Any = None,
) -> TradingDelivery:
    """Attach or update NF-e metadata on an existing TradingDelivery and refresh fiscal status."""

    locked = TradingDelivery.objects.select_for_update().get(pk=delivery.pk)
    locked.nfe_access_key = nfe_access_key
    locked.nfe_contract_ref = nfe_contract_ref
    if nfe_number:
        locked.nfe_number = nfe_number
    if nfe_document is not None:
        locked.nfe_document = nfe_document
    if xml_document is not None:
        locked.xml_document = xml_document
    locked.save()
    return locked


@transaction.atomic
def record_trading_settlement(
    *,
    trading_contract: TradingContract,
    settled_at: date,
    settled_kg: int,
    gross_amount_brl: Decimal,
    created_by: Any,
    withholdings_brl: Decimal = Decimal("0.00"),
    ptax_rate: Decimal | None = None,
    deliveries: Iterable[TradingDelivery] = (),
    payment_reference: str = "",
    payment_proof: Any = None,
    notes: str = "",
) -> TradingSettlement:
    """Record a TED/PIX settlement from a Trading and abate allocated BarterOrders and CPRs."""

    contract = TradingContract.objects.select_for_update().get(pk=trading_contract.pk)
    if contract.status == TradingContract.Status.CANCELED:
        raise ValidationError(_("Não é possível liquidar um contrato cancelado."))
    if settled_kg <= 0:
        raise ValidationError({"settled_kg": _("O volume liquidado em kg deve ser positivo.")})
    if contract.settled_financial_kg + settled_kg > contract.assigned_to_revenda_kg:
        raise ValidationError(
            {
                "settled_kg": _(
                    "O volume liquidado acumulado ultrapassa o volume cedido à revenda neste contrato."
                )
            }
        )

    delivery_list = list(deliveries)
    for item in delivery_list:
        if item.trading_contract_id != contract.pk:
            raise ValidationError(
                _("Todos os romaneios vinculados à liquidação devem pertencer ao mesmo contrato.")
            )

    settlement = TradingSettlement(
        trading_contract=contract,
        settled_at=settled_at,
        settled_kg=settled_kg,
        gross_amount_brl=gross_amount_brl,
        withholdings_brl=withholdings_brl,
        ptax_rate=ptax_rate,
        payment_reference=payment_reference,
        notes=notes,
        created_by=created_by,
    )
    if payment_proof is not None:
        settlement.payment_proof = payment_proof
    settlement.save()
    if delivery_list:
        settlement.deliveries.set(delivery_list)

    allocations = (
        TradingContractAllocation.objects.select_for_update()
        .select_related("barter_order")
        .filter(trading_contract=contract)
        .order_by("barter_order__due_date", "barter_order__pk")
    )

    remaining_order_kg = settled_kg
    affected_order_ids: list[int] = []
    for alloc in allocations:
        if remaining_order_kg <= 0:
            break
        order = BarterOrder.objects.select_for_update().get(pk=alloc.barter_order_id)
        pending = order.pending_financial_kg
        if pending <= 0:
            continue
        delta = min(remaining_order_kg, alloc.allocated_kg, pending)
        if delta <= 0:
            continue
        SettlementOrderAllocation.objects.create(
            settlement=settlement,
            barter_order=order,
            settled_kg=delta,
        )
        order.settled_financial_kg += delta
        _sync_order_status(order)
        order.save()
        affected_order_ids.append(order.pk)
        remaining_order_kg -= delta

    # Abate linked CPRs in priority order (same priority-queue semantics as GuaranteesModule).
    if affected_order_ids:
        cpr_filters = {
            "company_id": contract.company_id,
            "orders__in": affected_order_ids,
        }
        if contract.participant_id:
            cpr_filters["participant_id"] = contract.participant_id
        cpr_ids = list(
            CPR.objects.filter(**cpr_filters)
            .exclude(status=CPR.Status.CANCELED)
            .distinct()
            .values_list("pk", flat=True)
        )
        cprs = (
            CPR.objects.select_for_update()
            .filter(pk__in=cpr_ids)
            .order_by("priority", "due_date", "pk")
        )
        remaining_cpr_kg = settled_kg
        for cpr in cprs:
            if remaining_cpr_kg <= 0:
                break
            pending_cpr = cpr.outstanding_kg
            if pending_cpr <= 0:
                continue
            delta = min(remaining_cpr_kg, pending_cpr)
            SettlementCPRAllocation.objects.create(
                settlement=settlement,
                cpr=cpr,
                settled_kg=delta,
            )
            cpr.settled_kg += delta
            _sync_cpr_status(cpr, today=settled_at)
            cpr.save()
            remaining_cpr_kg -= delta

    contract.settled_financial_kg += settled_kg
    _sync_contract_status(contract)
    contract.save()

    return settlement


@transaction.atomic
def recalculate_overdue_statuses(*, company_id: int, as_of: date | None = None) -> dict[str, int]:
    """Mark past-due open orders and CPRs as DEFAULTED / OVERDUE."""

    ref_date = as_of or timezone.localdate()
    orders_updated = 0
    for order in BarterOrder.objects.select_for_update().filter(
        company_id=company_id,
        due_date__lt=ref_date,
        status__in=(BarterOrder.Status.ACTIVE, BarterOrder.Status.PARTIAL_DELIVERY),
    ):
        if order.pending_financial_kg > 0:
            order.status = BarterOrder.Status.DEFAULTED
            order.save()
            orders_updated += 1

    cprs_updated = 0
    for cpr in CPR.objects.select_for_update().filter(
        company_id=company_id,
        due_date__lt=ref_date,
        status__in=(CPR.Status.OPEN, CPR.Status.PARTIAL),
    ):
        if cpr.outstanding_kg > 0:
            cpr.status = CPR.Status.OVERDUE
            cpr.save()
            cprs_updated += 1

    return {"orders_defaulted": orders_updated, "cprs_overdue": cprs_updated}


def get_barter_order_cancel_block_reason(order: BarterOrder) -> str | None:
    """Return a user-facing reason blocking cancellation, or None if cancelable."""

    if order.status == BarterOrder.Status.CANCELED:
        return _("Este pedido já está cancelado.")
    if order.status == BarterOrder.Status.SETTLED:
        return _("Pedidos já liquidados não podem ser cancelados.")
    if (
        order.delivered_physical_kg > 0
        or order.settled_financial_kg > 0
        or order.own_unit_deliveries.exists()
        or order.trading_deliveries.exists()
        or order.settlement_allocations.exists()
    ):
        return _("Não é possível cancelar um pedido com entregas ou liquidações registradas.")
    if order.trading_allocations.exists():
        return _("Este pedido está alocado em contrato na Trading e não pode ser cancelado.")
    return None


@transaction.atomic
def cancel_barter_order(*, order: BarterOrder) -> BarterOrder:
    """Cancel a BarterOrder while preserving its database record and history."""

    locked_order = BarterOrder.objects.select_for_update().get(pk=order.pk)
    block_reason = get_barter_order_cancel_block_reason(locked_order)
    if block_reason:
        raise ValidationError(block_reason)
    locked_order.status = BarterOrder.Status.CANCELED
    locked_order.save(update_fields=["status", "updated_at"])
    return locked_order


def get_contract_allocation_delete_block_reason(
    allocation: TradingContractAllocation,
) -> str | None:
    """Return a user-facing reason blocking allocation removal, or None if removable."""

    contract = allocation.trading_contract
    if contract.status == TradingContract.Status.CANCELED:
        return _("Não é possível remover a alocação de um contrato cancelado.")
    if contract.status == TradingContract.Status.SETTLED:
        return _(
            "Não é possível remover a alocação após o contrato ser liquidado."
        )
    if contract.status == TradingContract.Status.DELIVERED:
        return _(
            "Não é possível remover a alocação após a entrega física total do contrato."
        )
    if contract.delivered_physical_kg > 0 or contract.deliveries.exists():
        return _(
            "Não é possível remover a alocação porque o contrato já possui entregas registradas."
        )
    if contract.settled_financial_kg > 0 or contract.settlements.exists():
        return _(
            "Não é possível remover a alocação porque o contrato já possui liquidações registradas."
        )
    return None


@transaction.atomic
def delete_trading_contract_allocation(
    *, allocation: TradingContractAllocation
) -> None:
    """Remove a TradingContractAllocation only if the contract has not ended or moved."""

    TradingContract.objects.select_for_update().get(pk=allocation.trading_contract_id)
    locked_allocation = (
        TradingContractAllocation.objects.select_for_update()
        .select_related("trading_contract")
        .get(pk=allocation.pk)
    )
    block_reason = get_contract_allocation_delete_block_reason(locked_allocation)
    if block_reason:
        raise ValidationError(block_reason)
    locked_allocation.delete()
