"""Read-only TradingContract (CCV) toolkit for AI agents."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.core.exceptions import ValidationError
from django.db.models import Count, Q, QuerySet, Sum
from django.utils import timezone

from agents.exceptions import AgentValidationError
from agents.toolkits.base import BaseDomainToolkit
from barter.models import (
    BarterOrder,
    Currency,
    TradingContract,
    TradingSettlement,
    kg_to_bags,
)
from barter.services import build_origin_farms_summary
from barter.services.operations import cancel_trading_contract
from barter.views.common import pct
from geomonitoring.rules import visible_farms_for_user
from utils.identifiers import normalize_cnpj

_VALID_STATUSES = frozenset(TradingContract.Status.values)
_VALID_HOLDERS = frozenset(TradingContract.ContractHolder.values)
_VALID_CURRENCIES = frozenset(Currency.values)
_MAX_DETAIL_ROWS = 10
_MAX_ALLOCATION_ROWS = 20


def _user_display_name(user: Any) -> str:
    if user is None:
        return ""
    profile = getattr(user, "profile", None)
    full_name = (getattr(profile, "full_name", "") or "").strip() if profile else ""
    if full_name:
        return f"{full_name} (@{user.username})"
    return f"@{user.username}"


def _iso_date(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "date"):
        return value.date().isoformat()
    return value.isoformat()


def _serialize_contract_item(
    contract: TradingContract,
    *,
    is_business: bool,
) -> dict[str, Any]:
    """Serialize one TradingContract into a compact table item with precomputed balances."""

    item: dict[str, Any] = {
        "id": contract.pk,
        "contract_number": contract.contract_number,
        "crop_year": contract.crop_year,
        "trading_name": contract.trading_name,
        "delivery_location": contract.delivery_location,
        "contract_holder": contract.contract_holder,
        "holder_display": contract.holder_display,
        "status": contract.status,
        "status_label": str(contract.get_status_display()),
        "currency": contract.currency,
        "pricing_type": contract.pricing_type,
        "price_per_bag": (
            float(contract.price_per_bag)
            if contract.price_per_bag is not None
            else None
        ),
        "fixing_deadline": _iso_date(contract.fixing_deadline),
        "delivery_start_date": _iso_date(contract.delivery_start_date),
        "delivery_end_date": _iso_date(contract.delivery_end_date),
        "assigned_bags": float(contract.assigned_to_revenda_bags),
        "delivered_physical_bags": float(contract.delivered_physical_bags),
        "settled_financial_bags": float(contract.settled_financial_bags),
        "pending_physical_bags": float(kg_to_bags(contract.pending_physical_kg)),
        "pending_financial_bags": float(contract.pending_financial_bags),
        "physical_pct": pct(
            contract.delivered_physical_kg, contract.assigned_to_revenda_kg
        ),
        "financial_pct": pct(
            contract.settled_financial_kg, contract.assigned_to_revenda_kg
        ),
    }
    if is_business:
        item["unit_name"] = contract.unit.name if contract.unit_id else ""
        item["responsible_name"] = _user_display_name(contract.responsible_user)
    return item


def _serialize_origin_farms(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert rich origin-farm compliance rows into concise JSON summaries."""

    items: list[dict[str, Any]] = []
    for row in rows[:_MAX_DETAIL_ROWS]:
        farm = row["farm"]
        ibama = row["ibama_overlap_ha"]
        prodes = row["prodes_overlap_ha"]
        indigenous = row["indigenous_overlap_ha"]
        conservation = row["conservation_overlap_ha"]
        items.append(
            {
                "farm_id": farm.pk,
                "farm_name": farm.name,
                "sources": list(row["sources"]),
                "plots_count": row["plots_count"],
                "total_area_ha": float(row["total_area_ha"]),
                "worst_status": row["worst_status"] or None,
                "worst_status_label": str(row["worst_status_label"]),
                "has_public_overlap": bool(
                    ibama > 0 or prodes > 0 or indigenous > 0 or conservation > 0
                ),
                "ibama_overlap_ha": float(ibama),
                "prodes_overlap_ha": float(prodes),
                "indigenous_overlap_ha": float(indigenous),
                "conservation_overlap_ha": float(conservation),
                "eudr_alert_plots": row["eudr_alert_plots"],
                "car_codes": [hit["car_code"] for hit in row["car_hits"][:5]],
            }
        )
    return items


class TradingContractToolkit(BaseDomainToolkit):
    """Permissive toolkit exposing ``summary()``, ``list()``, and ``get()`` for CCVs."""

    def _base_queryset(self) -> QuerySet[TradingContract]:
        qs = TradingContract.objects.select_related(
            "company",
            "unit",
            "participant",
            "responsible_user",
            "responsible_user__profile",
            "trading_company",
            "warehouse",
        )
        return self.scoped_queryset(qs)

    def summary(
        self,
        *,
        crop_year: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        """Return pre-aggregated contract volumes, currency totals, and deadline alerts."""

        clean_status = self._validate_optional_choice(
            status, _VALID_STATUSES, "Status inválido para contrato na trading."
        )
        qs = self._base_queryset()
        clean_crop_year = (crop_year or "").strip()
        if clean_crop_year:
            qs = qs.filter(crop_year__iexact=clean_crop_year)
        if clean_status is not None:
            qs = qs.filter(status=clean_status)

        status_rows = qs.values("status").annotate(total=Count("pk"))
        counts_by_status = {key: 0 for key in TradingContract.Status.values}
        for row in status_rows:
            counts_by_status[row["status"]] = int(row["total"])

        non_canceled = qs.exclude(status=TradingContract.Status.CANCELED)
        vol_agg = non_canceled.aggregate(
            assigned_kg=Sum("assigned_to_revenda_kg"),
            delivered_kg=Sum("delivered_physical_kg"),
            settled_kg=Sum("settled_financial_kg"),
        )
        assigned_kg = int(vol_agg["assigned_kg"] or 0)
        delivered_kg = int(vol_agg["delivered_kg"] or 0)
        settled_kg = int(vol_agg["settled_kg"] or 0)
        pending_physical_kg = max(0, assigned_kg - delivered_kg)
        pending_financial_kg = max(0, assigned_kg - settled_kg)

        assigned_brl = Decimal("0.00")
        assigned_usd = Decimal("0.00")
        for assigned_val_kg, price_per_bag, row_currency in non_canceled.values_list(
            "assigned_to_revenda_kg", "price_per_bag", "currency"
        ):
            if price_per_bag is None:
                continue
            val = (Decimal(assigned_val_kg) / Decimal("60")) * price_per_bag
            if row_currency == Currency.USD:
                assigned_usd += val
            else:
                assigned_brl += val

        settled_received_brl = (
            TradingSettlement.objects.filter(trading_contract__in=qs).aggregate(
                total=Sum("net_received_brl")
            )["total"]
            or Decimal("0.00")
        )

        today = timezone.localdate()
        formula_fixing_due_count = non_canceled.filter(
            pricing_type=TradingContract.PricingType.FORMULA,
            fixing_deadline__isnull=False,
            fixing_deadline__lte=today,
        ).count()
        delivery_window_expired_count = (
            non_canceled.filter(
                delivery_end_date__isnull=False,
                delivery_end_date__lt=today,
            )
            .exclude(
                status__in=(
                    TradingContract.Status.DELIVERED,
                    TradingContract.Status.SETTLED,
                )
            )
            .count()
        )

        return {
            "filters": {
                "crop_year": clean_crop_year or None,
                "status": clean_status,
            },
            "counts": {
                "total": sum(counts_by_status.values()),
                "non_canceled": non_canceled.count(),
                "by_status": counts_by_status,
            },
            "volumes": {
                "assigned_kg": assigned_kg,
                "assigned_bags": float(kg_to_bags(assigned_kg)),
                "delivered_physical_kg": delivered_kg,
                "delivered_physical_bags": float(kg_to_bags(delivered_kg)),
                "pending_physical_kg": pending_physical_kg,
                "pending_physical_bags": float(kg_to_bags(pending_physical_kg)),
                "settled_financial_kg": settled_kg,
                "settled_financial_bags": float(kg_to_bags(settled_kg)),
                "pending_financial_kg": pending_financial_kg,
                "pending_financial_bags": float(kg_to_bags(pending_financial_kg)),
                "physical_progress_pct": pct(delivered_kg, assigned_kg),
                "financial_progress_pct": pct(settled_kg, assigned_kg),
            },
            "financials": {
                "assigned_fixed_brl": float(assigned_brl.quantize(Decimal("0.01"))),
                "assigned_fixed_usd": float(assigned_usd.quantize(Decimal("0.01"))),
                "settled_received_brl": float(
                    Decimal(settled_received_brl).quantize(Decimal("0.01"))
                ),
            },
            "alerts": {
                "formula_fixing_due_count": formula_fixing_due_count,
                "delivery_window_expired_count": delivery_window_expired_count,
            },
        }

    def list(
        self,
        *,
        search: str | None = None,
        status: str | None = None,
        crop_year: str | None = None,
        contract_holder: str | None = None,
        participant_id: int | None = None,
        currency: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Search and paginate visible TradingContracts with precomputed progress."""

        clean_status = self._validate_optional_choice(
            status, _VALID_STATUSES, "Status inválido para contrato na trading."
        )
        clean_holder = self._validate_optional_choice(
            contract_holder, _VALID_HOLDERS, "Titularidade inválida. Use 'producer' ou 'revenda'."
        )
        clean_currency = self._validate_optional_choice(
            currency, _VALID_CURRENCIES, "Moeda inválida. Use 'BRL' ou 'USD'.", uppercase=True
        )
        if participant_id is not None and (
            isinstance(participant_id, bool)
            or not isinstance(participant_id, int)
            or participant_id < 1
        ):
            raise AgentValidationError(
                "O identificador do produtor deve ser um inteiro positivo."
            )

        bounded_limit = self.clamp_limit(limit)

        if participant_id is not None and not (
            self.scoped_participants().filter(pk=participant_id).exists()
        ):
            # Prevent probing whether an out-of-scope producer has contracts.
            return {
                "total_matching": 0,
                "returned": 0,
                "truncated": False,
                "items": [],
            }

        qs = self._base_queryset()
        if clean_status is not None:
            qs = qs.filter(status=clean_status)
        if clean_holder is not None:
            qs = qs.filter(contract_holder=clean_holder)
        if clean_currency is not None:
            qs = qs.filter(currency=clean_currency)
        if participant_id is not None:
            qs = qs.filter(participant_id=participant_id)

        clean_crop_year = (crop_year or "").strip()
        if clean_crop_year:
            qs = qs.filter(crop_year__iexact=clean_crop_year)

        clean_search = (search or "").strip()
        if clean_search:
            cnpj_query = normalize_cnpj(clean_search)
            filters = (
                Q(contract_number__icontains=clean_search)
                | Q(trading_name__icontains=clean_search)
                | Q(delivery_location__icontains=clean_search)
                | Q(participant__name__icontains=clean_search)
                | Q(company__legal_name__icontains=clean_search)
                | Q(company__trade_name__icontains=clean_search)
            )
            if cnpj_query:
                filters = filters | Q(trading_cnpj__icontains=cnpj_query)
            qs = qs.filter(filters)

        total_matching = qs.count()
        rows = list(qs.order_by("-created_at", "-pk")[:bounded_limit])
        is_business = self.ctx.is_business_workspace
        items = [
            _serialize_contract_item(row, is_business=is_business)
            for row in rows
        ]
        return {
            "total_matching": total_matching,
            "returned": len(items),
            "truncated": total_matching > len(items),
            "items": items,
        }

    def get(self, *, contract_id: int) -> dict[str, Any]:
        """Return a scoped detailed dossier for a single TradingContract."""

        if (
            isinstance(contract_id, bool)
            or not isinstance(contract_id, int)
            or contract_id < 1
        ):
            raise AgentValidationError(
                "O identificador do contrato deve ser um inteiro positivo."
            )

        scoped_qs = self._base_queryset().prefetch_related(
            "origin_farms",
            "allocations__barter_order__participant",
            "allocations__barter_order__farm_property",
            "deliveries__farm_property",
            "settlements",
        )
        contract = self.get_object_or_not_found(scoped_qs, pk=contract_id)

        visible_farm_ids = set(
            visible_farms_for_user(self.ctx.user, company=self.ctx.company).values_list(
                "pk", flat=True
            )
        )
        visible_order_ids = set(
            self.scoped_queryset(BarterOrder.objects.all()).values_list("pk", flat=True)
        )

        data = _serialize_contract_item(
            contract, is_business=self.ctx.is_business_workspace
        )
        data.update(
            {
                "trading_cnpj": contract.trading_cnpj,
                "participant_id": contract.participant_id,
                "total_contract_kg": int(contract.total_contract_kg),
                "total_contract_bags": float(contract.total_contract_bags),
                "assigned_to_revenda_kg": int(contract.assigned_to_revenda_kg),
                "delivered_physical_kg": int(contract.delivered_physical_kg),
                "settled_financial_kg": int(contract.settled_financial_kg),
                "producer_surplus_kg": int(contract.producer_surplus_kg),
                "total_contract_value": (
                    float(contract.total_contract_value)
                    if contract.total_contract_value is not None
                    else None
                ),
                "pricing_type_label": str(contract.get_pricing_type_display()),
                "freight_mode": contract.freight_mode,
                "freight_mode_label": str(contract.get_freight_mode_display()),
                "ptax_rule": contract.ptax_rule,
                "pricing_formula_template": contract.pricing_formula_template,
                "pricing_formula_notes": contract.pricing_formula_notes,
                "assignment_type": contract.assignment_type,
                "withholding_notes": contract.withholding_notes,
                "has_ccv_document": bool(contract.ccv_document),
                "has_assignment_document": bool(contract.assignment_document),
                "allocations": [
                    {
                        "allocation_id": alloc.pk,
                        "barter_order_id": alloc.barter_order_id,
                        "order_number": alloc.barter_order.order_number,
                        "producer_name": alloc.barter_order.participant.name,
                        "allocated_kg": int(alloc.allocated_kg),
                        "allocated_bags": float(kg_to_bags(alloc.allocated_kg)),
                    }
                    for alloc in sorted(
                        contract.allocations.all(),
                        key=lambda a: (a.barter_order.due_date, a.pk),
                    )
                    if alloc.barter_order_id in visible_order_ids
                ][:_MAX_ALLOCATION_ROWS],
                "recent_deliveries": [
                    {
                        "id": delivery.pk,
                        "delivered_at": _iso_date(delivery.delivered_at),
                        "romaneio_number": delivery.romaneio_number,
                        "nfe_number": (
                            delivery.nfe_number
                            if contract.contract_holder
                            == TradingContract.ContractHolder.REVENDA
                            else ""
                        ),
                        "net_weight_kg": int(delivery.net_weight_kg),
                        "net_bags": float(delivery.net_bags),
                        "farm_name": (
                            delivery.farm_property.name
                            if delivery.farm_property_id
                            and delivery.farm_property_id in visible_farm_ids
                            else ""
                        ),
                    }
                    for delivery in list(contract.deliveries.all())[:_MAX_DETAIL_ROWS]
                ],
                "recent_settlements": [
                    {
                        "id": settlement.pk,
                        "settled_at": _iso_date(settlement.settled_at),
                        "settled_kg": int(settlement.settled_kg),
                        "settled_bags": float(settlement.settled_bags),
                        "net_received_brl": float(settlement.net_received_brl),
                        "ptax_rate": (
                            float(settlement.ptax_rate)
                            if contract.currency == Currency.USD
                            and settlement.ptax_rate is not None
                            else None
                        ),
                    }
                    for settlement in list(contract.settlements.all())[
                        :_MAX_DETAIL_ROWS
                    ]
                ],
                "origin_farms_summary": _serialize_origin_farms(
                    build_origin_farms_summary(
                        contract, visible_farm_ids=visible_farm_ids
                    )
                ),
            }
        )
        return data

    def cancel(self, *, contract_id: int) -> dict[str, Any]:
        """Cancel a visible TradingContract via ``cancel_trading_contract``."""

        self.require_permission("can_manage_contracts")
        clean_id = self.validate_positive_id(
            contract_id,
            "O identificador do contrato deve ser um inteiro positivo.",
        )
        contract = self.get_object_or_not_found(self._base_queryset(), pk=clean_id)
        try:
            canceled = cancel_trading_contract(contract=contract)
        except ValidationError as exc:
            raise AgentValidationError(self.format_validation_error(exc)) from exc

        return {
            "id": canceled.pk,
            "contract_number": canceled.contract_number,
            "status": canceled.status,
            "status_label": str(canceled.get_status_display()),
            "trading_name": contract.trading_name,
            "assigned_bags": float(canceled.assigned_to_revenda_bags),
        }

    @staticmethod
    def _validate_optional_choice(
        raw: str | None,
        valid_values: frozenset[str],
        error_message: str,
        *,
        uppercase: bool = False,
    ) -> str | None:
        if raw is None or not str(raw).strip():
            return None
        cleaned = str(raw).strip()
        cleaned = cleaned.upper() if uppercase else cleaned.lower()
        if cleaned not in valid_values:
            raise AgentValidationError(error_message)
        return cleaned
