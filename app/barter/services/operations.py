"""Transactional operations for triangular barter deliveries, NF-e matching, and settlements."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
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


def _sync_contract_orders_physical_delta(
    contract: TradingContract,
    *,
    old_contract_kg: int,
    new_contract_kg: int,
) -> None:
    """Propagate contract physical-delivery changes to allocated BarterOrders."""

    old_capped = min(old_contract_kg, contract.assigned_to_revenda_kg)
    new_capped = min(new_contract_kg, contract.assigned_to_revenda_kg)
    delta = new_capped - old_capped
    if delta == 0:
        return

    base_qs = (
        TradingContractAllocation.objects.select_for_update()
        .select_related("barter_order")
        .filter(trading_contract=contract)
    )
    if delta > 0:
        remaining = delta
        for alloc in base_qs.order_by("barter_order__due_date", "barter_order__pk"):
            if remaining <= 0:
                break
            order = BarterOrder.objects.select_for_update().get(pk=alloc.barter_order_id)
            order_cap = min(alloc.allocated_kg, order.pending_physical_kg)
            if order_cap <= 0:
                continue
            step = min(remaining, order_cap)
            order.delivered_physical_kg += step
            _sync_order_status(order)
            order.save()
            remaining -= step
        return

    remaining = -delta
    for alloc in base_qs.order_by("-barter_order__due_date", "-barter_order__pk"):
        if remaining <= 0:
            break
        order = BarterOrder.objects.select_for_update().get(pk=alloc.barter_order_id)
        reducible = min(alloc.allocated_kg, order.delivered_physical_kg)
        if reducible <= 0:
            continue
        step = min(remaining, reducible)
        order.delivered_physical_kg -= step
        _sync_order_status(order)
        order.save()
        remaining -= step


@transaction.atomic
def record_trading_delivery(
    *,
    trading_contract: TradingContract,
    delivered_at: datetime,
    net_weight_kg: int,
    created_by: Any,
    romaneio_number: str = "",
    farm_property: Any = None,
    romaneio_document: Any = None,
    nfe_number: str = "",
    nfe_document: Any = None,
    notes: str = "",
) -> TradingDelivery:
    """Record a Trading delivery/statement and update physical balances (without settling debt)."""

    contract = TradingContract.objects.select_for_update().get(pk=trading_contract.pk)
    if contract.status == TradingContract.Status.CANCELED:
        raise ValidationError(_("Não é possível registrar entrega em contrato cancelado."))

    delivery = TradingDelivery(
        trading_contract=contract,
        farm_property=farm_property,
        romaneio_number=romaneio_number,
        delivered_at=delivered_at,
        net_weight_kg=net_weight_kg,
        nfe_number=nfe_number,
        notes=notes,
        created_by=created_by,
    )
    if romaneio_document is not None:
        delivery.romaneio_document = romaneio_document
    if nfe_document is not None:
        delivery.nfe_document = nfe_document
    delivery.save()

    old_kg = contract.delivered_physical_kg
    contract.delivered_physical_kg = (
        contract.deliveries.aggregate(total=Sum("net_weight_kg"))["total"] or 0
    )
    _sync_contract_status(contract)
    contract.save()

    _sync_contract_orders_physical_delta(
        contract, old_contract_kg=old_kg, new_contract_kg=contract.delivered_physical_kg
    )

    return delivery


@transaction.atomic
def update_trading_delivery(
    *,
    delivery: TradingDelivery,
    delivered_at: datetime,
    net_weight_kg: int,
    romaneio_number: str = "",
    farm_property: Any = None,
    romaneio_document: Any = None,
    nfe_number: str = "",
    nfe_document: Any = None,
    notes: str = "",
) -> TradingDelivery:
    """Update a TradingDelivery and resynchronize contract and order physical balances."""

    contract = TradingContract.objects.select_for_update().get(
        pk=delivery.trading_contract_id
    )
    if contract.status == TradingContract.Status.CANCELED:
        raise ValidationError(_("Não é possível editar entrega em contrato cancelado."))

    locked_delivery = TradingDelivery.objects.select_for_update().get(pk=delivery.pk)
    locked_delivery.farm_property = farm_property
    locked_delivery.romaneio_number = romaneio_number
    locked_delivery.delivered_at = delivered_at
    locked_delivery.net_weight_kg = net_weight_kg
    locked_delivery.notes = notes
    if contract.contract_holder == TradingContract.ContractHolder.REVENDA:
        locked_delivery.nfe_number = nfe_number
    if romaneio_document is not None:
        locked_delivery.romaneio_document = romaneio_document
    if (
        nfe_document is not None
        and contract.contract_holder == TradingContract.ContractHolder.REVENDA
    ):
        locked_delivery.nfe_document = nfe_document
    locked_delivery.save()

    old_kg = contract.delivered_physical_kg
    contract.delivered_physical_kg = (
        contract.deliveries.aggregate(total=Sum("net_weight_kg"))["total"] or 0
    )
    _sync_contract_status(contract)
    contract.save()

    _sync_contract_orders_physical_delta(
        contract, old_contract_kg=old_kg, new_contract_kg=contract.delivered_physical_kg
    )

    return locked_delivery


def get_trading_delivery_delete_block_reason(
    delivery: TradingDelivery,
) -> str | None:
    """Return a user-facing reason blocking delivery deletion, or None if deletable."""

    contract = delivery.trading_contract
    if contract.status == TradingContract.Status.CANCELED:
        return _("Não é possível excluir entrega de contrato cancelado.")
    if delivery.settlements.exists():
        return _(
            "Não é possível excluir uma entrega já vinculada a uma liquidação financeira."
        )
    return None


@transaction.atomic
def delete_trading_delivery(*, delivery: TradingDelivery) -> None:
    """Delete a TradingDelivery if unlinked from settlements and resync physical balances."""

    contract = TradingContract.objects.select_for_update().get(
        pk=delivery.trading_contract_id
    )
    locked_delivery = (
        TradingDelivery.objects.select_for_update()
        .select_related("trading_contract")
        .get(pk=delivery.pk)
    )
    block_reason = get_trading_delivery_delete_block_reason(locked_delivery)
    if block_reason:
        raise ValidationError(block_reason)

    locked_delivery.delete()

    old_kg = contract.delivered_physical_kg
    contract.delivered_physical_kg = (
        contract.deliveries.aggregate(total=Sum("net_weight_kg"))["total"] or 0
    )
    _sync_contract_status(contract)
    contract.save()

    _sync_contract_orders_physical_delta(
        contract, old_contract_kg=old_kg, new_contract_kg=contract.delivered_physical_kg
    )


def _apply_cpr_settlement_for_orders(
    contract: TradingContract,
    settlement: TradingSettlement,
    *,
    settled_orders: list[tuple[BarterOrder, int]],
    settled_at: date,
) -> None:
    """Abate non-canceled CPRs scoped per settled BarterOrder and producer."""

    if not settled_orders:
        return

    cpr_deltas: dict[int, int] = {}
    locked_cprs: dict[int, CPR] = {}

    for order, order_delta in settled_orders:
        if order_delta <= 0:
            continue
        if contract.participant_id and order.participant_id != contract.participant_id:
            continue

        candidate_ids = list(
            CPR.objects.filter(
                company_id=contract.company_id,
                participant_id=order.participant_id,
                orders=order,
            )
            .exclude(status=CPR.Status.CANCELED)
            .distinct()
            .order_by("priority", "due_date", "pk")
            .values_list("pk", flat=True)
        )
        if not candidate_ids:
            continue

        unseen_ids = sorted(cid for cid in candidate_ids if cid not in locked_cprs)
        if unseen_ids:
            for locked_cpr in (
                CPR.objects.select_for_update().filter(pk__in=unseen_ids).order_by("pk")
            ):
                locked_cprs[locked_cpr.pk] = locked_cpr

        remaining_order_cpr_kg = order_delta
        for cid in candidate_ids:
            if remaining_order_cpr_kg <= 0:
                break
            cpr = locked_cprs[cid]
            pending_cpr = max(0, cpr.outstanding_kg - cpr_deltas.get(cid, 0))
            if pending_cpr <= 0:
                continue
            delta = min(remaining_order_cpr_kg, pending_cpr)
            cpr_deltas[cid] = cpr_deltas.get(cid, 0) + delta
            remaining_order_cpr_kg -= delta

    for cid, total_delta in cpr_deltas.items():
        if total_delta <= 0:
            continue
        cpr = locked_cprs[cid]
        SettlementCPRAllocation.objects.create(
            settlement=settlement,
            cpr=cpr,
            settled_kg=total_delta,
        )
        cpr.settled_kg += total_delta
        _sync_cpr_status(cpr, today=settled_at)
        cpr.save()


def _apply_settlement_allocations(
    contract: TradingContract,
    settlement: TradingSettlement,
    *,
    settled_kg: int,
    settled_at: date,
) -> None:
    """Apply a TradingSettlement's volume to allocated BarterOrders and priority-ordered CPRs."""

    allocations = (
        TradingContractAllocation.objects.select_for_update()
        .select_related("barter_order")
        .filter(trading_contract=contract)
        .order_by("barter_order__due_date", "barter_order__pk")
    )

    remaining_order_kg = settled_kg
    settled_orders: list[tuple[BarterOrder, int]] = []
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
        settled_orders.append((order, delta))
        remaining_order_kg -= delta

    _apply_cpr_settlement_for_orders(
        contract,
        settlement,
        settled_orders=settled_orders,
        settled_at=settled_at,
    )


def _revert_settlement_allocations(settlement: TradingSettlement) -> None:
    """Reverse all BarterOrder and CPR abatements created by a TradingSettlement."""

    for order_alloc in (
        settlement.order_allocations.select_for_update()
        .select_related("barter_order")
    ):
        order = BarterOrder.objects.select_for_update().get(pk=order_alloc.barter_order_id)
        order.settled_financial_kg = max(
            0, order.settled_financial_kg - order_alloc.settled_kg
        )
        _sync_order_status(order)
        order.save()
    settlement.order_allocations.all().delete()

    for cpr_alloc in (
        settlement.cpr_allocations.select_for_update().select_related("cpr")
    ):
        cpr = CPR.objects.select_for_update().get(pk=cpr_alloc.cpr_id)
        cpr.settled_kg = max(0, cpr.settled_kg - cpr_alloc.settled_kg)
        _sync_cpr_status(cpr)
        cpr.save()
    settlement.cpr_allocations.all().delete()


def _validate_settlement_deliveries(
    contract: TradingContract, deliveries: Iterable[TradingDelivery]
) -> list[TradingDelivery]:
    delivery_list = list(deliveries)
    for item in delivery_list:
        if item.trading_contract_id != contract.pk:
            raise ValidationError(
                _("Todos os romaneios vinculados à liquidação devem pertencer ao mesmo contrato.")
            )
    return delivery_list


@transaction.atomic
def record_trading_settlement(
    *,
    trading_contract: TradingContract,
    settled_at: date,
    settled_kg: int,
    net_received_brl: Decimal,
    created_by: Any,
    ptax_rate: Decimal | None = None,
    deliveries: Iterable[TradingDelivery] = (),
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

    delivery_list = _validate_settlement_deliveries(contract, deliveries)

    settlement = TradingSettlement(
        trading_contract=contract,
        settled_at=settled_at,
        settled_kg=settled_kg,
        net_received_brl=net_received_brl,
        ptax_rate=ptax_rate,
        notes=notes,
        created_by=created_by,
    )
    if payment_proof is not None:
        settlement.payment_proof = payment_proof
    settlement.save()
    if delivery_list:
        settlement.deliveries.set(delivery_list)

    _apply_settlement_allocations(
        contract, settlement, settled_kg=settled_kg, settled_at=settled_at
    )

    contract.settled_financial_kg = (
        contract.settlements.aggregate(total=Sum("settled_kg"))["total"] or 0
    )
    _sync_contract_status(contract)
    contract.save()

    return settlement


@transaction.atomic
def update_trading_settlement(
    *,
    settlement: TradingSettlement,
    settled_at: date,
    settled_kg: int,
    net_received_brl: Decimal,
    ptax_rate: Decimal | None = None,
    deliveries: Iterable[TradingDelivery] = (),
    payment_proof: Any = None,
    notes: str = "",
) -> TradingSettlement:
    """Update a TradingSettlement and resynchronize contract, order, and CPR balances."""

    contract = TradingContract.objects.select_for_update().get(
        pk=settlement.trading_contract_id
    )
    if contract.status == TradingContract.Status.CANCELED:
        raise ValidationError(_("Não é possível editar liquidação de contrato cancelado."))
    if settled_kg <= 0:
        raise ValidationError({"settled_kg": _("O volume liquidado em kg deve ser positivo.")})

    other_settled_kg = (
        contract.settlements.exclude(pk=settlement.pk).aggregate(
            total=Sum("settled_kg")
        )["total"]
        or 0
    )
    if other_settled_kg + settled_kg > contract.assigned_to_revenda_kg:
        raise ValidationError(
            {
                "settled_kg": _(
                    "O volume liquidado acumulado ultrapassa o volume cedido à revenda neste contrato."
                )
            }
        )

    delivery_list = _validate_settlement_deliveries(contract, deliveries)
    locked_settlement = TradingSettlement.objects.select_for_update().get(
        pk=settlement.pk
    )
    _revert_settlement_allocations(locked_settlement)

    locked_settlement.settled_at = settled_at
    locked_settlement.settled_kg = settled_kg
    locked_settlement.net_received_brl = net_received_brl
    locked_settlement.ptax_rate = ptax_rate
    locked_settlement.notes = notes
    if payment_proof is not None:
        locked_settlement.payment_proof = payment_proof
    locked_settlement.save()
    locked_settlement.deliveries.set(delivery_list)

    _apply_settlement_allocations(
        contract, locked_settlement, settled_kg=settled_kg, settled_at=settled_at
    )

    contract.settled_financial_kg = (
        contract.settlements.aggregate(total=Sum("settled_kg"))["total"] or 0
    )
    _sync_contract_status(contract)
    contract.save()

    return locked_settlement


def get_trading_settlement_delete_block_reason(
    settlement: TradingSettlement,
) -> str | None:
    """Return a user-facing reason blocking settlement deletion, or None if deletable."""

    if settlement.trading_contract.status == TradingContract.Status.CANCELED:
        return _("Não é possível excluir liquidação de contrato cancelado.")
    return None


@transaction.atomic
def delete_trading_settlement(*, settlement: TradingSettlement) -> None:
    """Delete a TradingSettlement and roll back contract, order, and CPR abatements."""

    contract = TradingContract.objects.select_for_update().get(
        pk=settlement.trading_contract_id
    )
    locked_settlement = (
        TradingSettlement.objects.select_for_update()
        .select_related("trading_contract")
        .get(pk=settlement.pk)
    )
    block_reason = get_trading_settlement_delete_block_reason(locked_settlement)
    if block_reason:
        raise ValidationError(block_reason)

    _revert_settlement_allocations(locked_settlement)
    locked_settlement.delete()

    contract.settled_financial_kg = (
        contract.settlements.aggregate(total=Sum("settled_kg"))["total"] or 0
    )
    _sync_contract_status(contract)
    contract.save()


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


def get_trading_contract_cancel_block_reason(
    contract: TradingContract,
) -> str | None:
    """Return a user-facing reason blocking contract cancellation, or None if cancelable."""

    if contract.status == TradingContract.Status.CANCELED:
        return _("Este contrato já está cancelado.")
    if contract.status == TradingContract.Status.SETTLED:
        return _("Contratos já liquidados não podem ser cancelados.")
    if (
        contract.delivered_physical_kg > 0
        or contract.deliveries.exists()
        or contract.settled_financial_kg > 0
        or contract.settlements.exists()
    ):
        return _(
            "Não é possível cancelar um contrato com entregas ou liquidações registradas."
        )
    if contract.allocations.exists():
        return _(
            "Este contrato possui pedidos em barter alocados. Remova as alocações primeiro."
        )
    return None


@transaction.atomic
def cancel_trading_contract(*, contract: TradingContract) -> TradingContract:
    """Cancel an open TradingContract while preserving its database record and history."""

    locked_contract = TradingContract.objects.select_for_update().get(pk=contract.pk)
    block_reason = get_trading_contract_cancel_block_reason(locked_contract)
    if block_reason:
        raise ValidationError(block_reason)
    locked_contract.status = TradingContract.Status.CANCELED
    locked_contract.save(update_fields=["status", "updated_at"])
    return locked_contract


@transaction.atomic
def sync_trading_contract_status(*, contract: TradingContract) -> TradingContract:
    """Recompute TradingContract status after edits without overwriting canceled state."""

    locked_contract = TradingContract.objects.select_for_update().get(pk=contract.pk)
    _sync_contract_status(locked_contract)
    locked_contract.save(update_fields=["status", "updated_at"])
    return locked_contract
