"""Company-scoped views for Barter Orders, Trading Contracts, and CPRs."""

from __future__ import annotations

import logging
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

from django.contrib import messages
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db.models import Count, Q, Sum
from django.http import FileResponse, Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.generic import CreateView, DetailView, ListView, UpdateView, View
from httpx import RequestError
from openrouter.errors import OpenRouterError
from pydantic import ValidationError as OCRValidationError

from barter.forms import (
    BarterOrderForm,
    BarterOrderInvoiceForm,
    CPRDocumentForm,
    CPRForm,
    ThirdPartyCreditorForm,
    TradingCompanyForm,
    TradingContractAllocationForm,
    TradingContractForm,
    TradingDeliveryForm,
    TradingSettlementForm,
    TradingWarehouseForm,
)
from barter.models import (
    CPR,
    BarterOrder,
    BarterOrderInvoice,
    CPRDocument,
    Currency,
    ThirdPartyCreditor,
    TradingCompany,
    TradingContract,
    TradingContractAllocation,
    TradingDelivery,
    TradingSettlement,
    TradingWarehouse,
    kg_to_bags,
)
from barter.services import (
    add_cpr_document,
    build_cpr_order_metadata_map,
    cancel_barter_order,
    cancel_cpr,
    cancel_trading_contract,
    create_or_reuse_third_party_creditor,
    delete_cpr_document,
    delete_trading_contract_allocation,
    delete_trading_delivery,
    delete_trading_settlement,
    extract_barter_order_invoice_data,
    filter_company_cprs,
    get_barter_order_cancel_block_reason,
    get_cpr_cancel_block_reason,
    get_cpr_edit_block_reason,
    get_cpr_initial_contract,
    get_cpr_initial_order,
    get_cpr_list_kpis,
    get_trading_contract_cancel_block_reason,
    get_trading_delivery_delete_block_reason,
    get_trading_settlement_delete_block_reason,
    link_receipt_to_barter_order,
    recalculate_overdue_statuses,
    record_trading_delivery,
    record_trading_settlement,
    sync_trading_contract_status,
    update_trading_delivery,
    update_trading_settlement,
)
from companies.models import Unit
from companies.rules.company_access import ActiveCompanyRequiredMixin
from geomonitoring.models import (
    ComplianceCheck,
    FarmProperty,
    FieldPlot,
    PlotLandUseHistory,
)
from participants.models import Participant
from receipts.models import Receipt

logger = logging.getLogger(__name__)


def _is_htmx_request(request: HttpRequest) -> bool:
    """Return whether the incoming request expects an HTMX partial swap."""

    return request.headers.get("HX-Request", "").lower() == "true"


def _render_contract_allocations_card(
    request: HttpRequest,
    *,
    company: Any,
    contract: TradingContract,
    alloc_form: TradingContractAllocationForm,
    feedback_message: str = "",
    feedback_kind: str = "success",
) -> HttpResponse:
    """Render the HTMX partial card for a TradingContract's allocated BarterOrders."""

    return render(
        request,
        "barter/_contract_allocations_card.html",
        {
            "company": company,
            "contract": contract,
            "alloc_form": alloc_form,
            "alloc_producers": alloc_form.order_producers,
            "alloc_order_caps": alloc_form.order_available_caps,
            "alloc_feedback_message": feedback_message,
            "alloc_feedback_kind": feedback_kind,
        },
    )

_ORDER_DOC_CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}

_DELIVERY_DOC_CONTENT_TYPES = {
    **_ORDER_DOC_CONTENT_TYPES,
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".csv": "text/csv",
    ".xml": "application/xml",
}

_INLINE_DOC_EXTS = frozenset(_ORDER_DOC_CONTENT_TYPES.keys())


def _stream_private_document(
    file_field: Any,
    *,
    download_stem: str,
    content_types: dict[str, str],
    missing_message: str,
    unavailable_message: str,
) -> FileResponse:
    """Open a private FileField and stream it safely with private cache headers."""

    if not file_field:
        raise Http404(missing_message)

    try:
        doc_file = file_field.open("rb")
    except OSError as error:
        logger.exception("A private barter document is missing from storage.")
        raise Http404(unavailable_message) from error

    ext = Path(file_field.name).suffix.lower()
    content_type = content_types.get(ext, "application/octet-stream")
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "-", download_stem).strip("-") or "documento"
    response = FileResponse(
        doc_file,
        content_type=content_type,
        as_attachment=ext not in _INLINE_DOC_EXTS,
        filename=f"{safe_stem}{ext}",
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Frame-Options"] = "SAMEORIGIN"
    response["Content-Security-Policy"] = "frame-ancestors 'self'"
    response["Referrer-Policy"] = "no-referrer"
    return response


def _build_origin_farms_summary(contract: TradingContract) -> list[dict[str, Any]]:
    """Aggregate deduplicated origin farms, official CARs, plot compliance, and SICAR hits."""
    farms_by_id: dict[int, dict[str, Any]] = {}

    def _register(farm: FarmProperty | None, source_label: str) -> None:
        if farm is None:
            return
        entry = farms_by_id.setdefault(
            farm.pk,
            {
                "farm": farm,
                "sources": [],
                "plots_count": 0,
                "total_area_ha": Decimal("0"),
                "worst_status": "",
                "worst_status_label": "Sem análise de talhão",
                "last_checked_at": None,
                "ibama_overlap_ha": Decimal("0"),
                "prodes_overlap_ha": Decimal("0"),
                "indigenous_overlap_ha": Decimal("0"),
                "conservation_overlap_ha": Decimal("0"),
                "has_eudr_history": False,
                "eudr_alert_plots": 0,
                "max_post_2020_loss_pct": None,
                "car_hits": [],
                "plots": [],
            },
        )
        if source_label not in entry["sources"]:
            entry["sources"].append(source_label)

    for farm in contract.origin_farms.all():
        _register(farm, "Contrato (CCV)")
    
    for alloc in contract.allocations.all():
        _register(
            alloc.barter_order.farm_property,
            f"Pedido {alloc.barter_order.order_number}",
        )
    
    for delivery in contract.deliveries.all():
        ref_label = delivery.romaneio_number or delivery.delivered_at.strftime("%d/%m/%Y")
        _register(delivery.farm_property, f"Entrega {ref_label}")

    if not farms_by_id:
        return []

    farm_ids = list(farms_by_id.keys())
    plots = list(
        FieldPlot.objects.filter(farm_property_id__in=farm_ids)
        .only("id", "farm_property_id", "name", "area_ha")
        .order_by("name", "id")
    )
    plot_to_farm: dict[int, int] = {}
    for plot in plots:
        if plot.farm_property_id in farms_by_id:
            entry = farms_by_id[plot.farm_property_id]
            entry["plots_count"] += 1
            if plot.area_ha:
                entry["total_area_ha"] += plot.area_ha
            plot_to_farm[plot.id] = plot.farm_property_id

    latest_checks_by_plot: dict[int, ComplianceCheck] = {}
    latest_land_use_by_plot: dict[int, PlotLandUseHistory] = {}
    if plot_to_farm:
        plot_ids = list(plot_to_farm.keys())
        checks = (
            ComplianceCheck.objects.filter(field_plot_id__in=plot_ids)
            .order_by("field_plot_id", "-created_at", "-id")
        )
        for chk in checks:
            if chk.field_plot_id and chk.field_plot_id not in latest_checks_by_plot:
                latest_checks_by_plot[chk.field_plot_id] = chk

        land_use_rows = (
            PlotLandUseHistory.objects.filter(field_plot_id__in=plot_ids)
            .only(
                "field_plot_id",
                "year",
                "post_2020_native_veg_loss_pct",
                "eudr_conversion_alert",
                "created_at",
            )
            .order_by("field_plot_id", "-year", "-created_at")
        )
        for lu in land_use_rows:
            if lu.field_plot_id not in latest_land_use_by_plot:
                latest_land_use_by_plot[lu.field_plot_id] = lu

    severity = {
        ComplianceCheck.Status.CLEAN: 1,
        ComplianceCheck.Status.WARNING: 2,
        ComplianceCheck.Status.BLOCKED: 3,
    }
    status_labels = dict(ComplianceCheck.Status.choices)
    car_hits_by_farm: dict[int, dict[str, Decimal]] = {fid: {} for fid in farm_ids}

    for plot in plots:
        fid = plot_to_farm.get(plot.id)
        if fid is None:
            continue
        entry = farms_by_id[fid]
        chk = latest_checks_by_plot.get(plot.id)
        plot_car_map: dict[str, Decimal] = {}

        if chk is not None:
            cur = entry["worst_status"]
            if severity.get(chk.status, 0) > severity.get(cur, 0):
                entry["worst_status"] = chk.status
                entry["worst_status_label"] = status_labels.get(chk.status, chk.status)
            if entry["last_checked_at"] is None or chk.created_at > entry["last_checked_at"]:
                entry["last_checked_at"] = chk.created_at

            ibama_ha = chk.ibama_overlap_ha or Decimal("0")
            prodes_ha = chk.prodes_overlap_ha or Decimal("0")
            indigenous_ha = chk.indigenous_overlap_ha or Decimal("0")
            conservation_ha = chk.conservation_overlap_ha or Decimal("0")

            entry["ibama_overlap_ha"] += ibama_ha
            entry["prodes_overlap_ha"] += prodes_ha
            entry["indigenous_overlap_ha"] += indigenous_ha
            entry["conservation_overlap_ha"] += conservation_ha

            hits = (chk.details_json or {}).get("hits") or []
            for hit in hits:
                if hit.get("layer") != "car":
                    continue
                ext_id = str(hit.get("external_id") or "").strip()
                if not ext_id:
                    continue
                try:
                    ha = Decimal(str(hit.get("overlap_ha") or "0"))
                except Exception:
                    ha = Decimal("0")
                car_hits_by_farm[fid][ext_id] = car_hits_by_farm[fid].get(ext_id, Decimal("0")) + ha
                plot_car_map[ext_id] = plot_car_map.get(ext_id, Decimal("0")) + ha

            plot_status = chk.status
            plot_status_label = status_labels.get(chk.status, chk.status)
            checked_at = chk.created_at
        
        else:
            ibama_ha = Decimal("0")
            prodes_ha = Decimal("0")
            indigenous_ha = Decimal("0")
            conservation_ha = Decimal("0")
            plot_status = ""
            plot_status_label = "Sem análise"
            checked_at = None

        lu = latest_land_use_by_plot.get(plot.id)
        plot_eudr_alert = bool(lu.eudr_conversion_alert) if lu is not None else False
        plot_post_2020_loss_pct = (
            lu.post_2020_native_veg_loss_pct if lu is not None else None
        )
        if lu is not None:
            entry["has_eudr_history"] = True
        if plot_eudr_alert:
            entry["eudr_alert_plots"] += 1
            if plot_post_2020_loss_pct is not None and (
                entry["max_post_2020_loss_pct"] is None
                or plot_post_2020_loss_pct > entry["max_post_2020_loss_pct"]
            ):
                entry["max_post_2020_loss_pct"] = plot_post_2020_loss_pct

        entry["plots"].append(
            {
                "plot": plot,
                "status": plot_status,
                "status_label": plot_status_label,
                "checked_at": checked_at,
                "ibama_overlap_ha": ibama_ha,
                "prodes_overlap_ha": prodes_ha,
                "indigenous_overlap_ha": indigenous_ha,
                "conservation_overlap_ha": conservation_ha,
                "eudr_alert": plot_eudr_alert,
                "post_2020_loss_pct": plot_post_2020_loss_pct,
                "has_public_overlap": (
                    ibama_ha > 0 or prodes_ha > 0 or indigenous_ha > 0 or conservation_ha > 0
                ),
                "car_hits": [
                    {"car_code": code, "overlap_ha": ha}
                    for code, ha in sorted(plot_car_map.items(), key=lambda pair: pair[1], reverse=True)
                ],
            }
        )

    for fid, car_map in car_hits_by_farm.items():
        farms_by_id[fid]["car_hits"] = [
            {"car_code": code, "overlap_ha": ha}
            for code, ha in sorted(car_map.items(), key=lambda item: item[1], reverse=True)
        ]

    return list(farms_by_id.values())


def _pct(part: int, total: int) -> int:
    """Return bounded 0..100 integer percentage for progress bars."""

    if not total or total <= 0:
        return 0
    return min(100, max(0, round((part * 100) / total)))


def _attach_validation_errors(form: Any, exc: ValidationError) -> None:
    """Map Django ValidationError messages onto form fields or non-field errors."""

    if hasattr(exc, "message_dict"):
        for field, msgs in exc.message_dict.items():
            target = None if field == "__all__" or field not in form.fields else field
            for msg in msgs:
                form.add_error(target, msg)
    else:
        for msg in exc.messages:
            form.add_error(None, msg)


class BarterOrderListView(ActiveCompanyRequiredMixin, ListView):
    """List commercial barter orders with physical vs. financial KPIs."""

    model = BarterOrder
    template_name = "barter/orders_list.html"
    context_object_name = "orders"

    def get_queryset(self):
        qs = (
            BarterOrder.objects.filter(company=self.company)
            .select_related("participant", "farm_property", "delivery_unit")
            .order_by("-created_at", "-pk")
        )
        q = (self.request.GET.get("q") or "").strip()
        status = (self.request.GET.get("status") or "").strip()
        mode = (self.request.GET.get("delivery_mode") or "").strip()
        crop_year = (self.request.GET.get("crop_year") or "").strip()
        if q:
            qs = qs.filter(
                Q(order_number__icontains=q)
                | Q(participant__name__icontains=q)
                | Q(crop_year__icontains=q)
            )
        if status:
            qs = qs.filter(status=status)
        if mode:
            qs = qs.filter(delivery_mode=mode)
        if crop_year:
            qs = qs.filter(crop_year=crop_year)
        return qs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        all_orders = BarterOrder.objects.filter(company=self.company).exclude(
            status=BarterOrder.Status.CANCELED
        )
        agg = all_orders.aggregate(
            total_locked_kg=Sum("locked_kg"),
            total_physical_kg=Sum("delivered_physical_kg"),
            total_settled_kg=Sum("settled_financial_kg"),
            total_brl=Sum("package_value", filter=Q(currency=Currency.BRL)),
            total_usd=Sum("package_value", filter=Q(currency=Currency.USD)),
        )
        locked_kg = agg["total_locked_kg"] or 0
        physical_kg = agg["total_physical_kg"] or 0
        settled_kg = agg["total_settled_kg"] or 0
        defaulted_count = all_orders.filter(status=BarterOrder.Status.DEFAULTED).count()

        orders = list(ctx["orders"])
        for order in orders:
            order.physical_pct = _pct(order.delivered_physical_kg, order.locked_kg)
            order.financial_pct = _pct(order.settled_financial_kg, order.locked_kg)

        ctx.update(
            {
                "orders": orders,
                "status_choices": BarterOrder.Status.choices,
                "mode_choices": BarterOrder.DeliveryMode.choices,
                "crop_years": list(
                    BarterOrder.objects.filter(company=self.company)
                    .values_list("crop_year", flat=True)
                    .distinct()
                    .order_by("-crop_year")
                ),
                "filters": {
                    "q": self.request.GET.get("q", ""),
                    "status": self.request.GET.get("status", ""),
                    "delivery_mode": self.request.GET.get("delivery_mode", ""),
                    "crop_year": self.request.GET.get("crop_year", ""),
                },
                "kpis": {
                    "count": all_orders.count(),
                    "locked_bags": kg_to_bags(locked_kg),
                    "physical_bags": kg_to_bags(physical_kg),
                    "settled_bags": kg_to_bags(settled_kg),
                    "physical_pct": _pct(physical_kg, locked_kg),
                    "settled_pct": _pct(settled_kg, locked_kg),
                    "total_brl": agg["total_brl"] or 0,
                    "total_usd": agg["total_usd"] or 0,
                    "defaulted_count": defaulted_count,
                },
            }
        )
        return ctx


class _BarterOrderFormMixin(ActiveCompanyRequiredMixin):
    """Shared form wiring and company-scoped farm context for BarterOrder create/update views."""

    model = BarterOrder
    form_class = BarterOrderForm
    template_name = "barter/order_form.html"

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["company"] = self.company
        return kwargs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        farms = list(
            FarmProperty.objects.filter(company=self.company)
            .select_related("company", "participant")
            .order_by("name")
        )
        ctx["company_farms"] = farms
        ctx["farm_participant_map"] = {
            str(f.pk): str(f.participant_id or "") for f in farms
        }
        return ctx

    def get_success_url(self) -> str:
        return reverse(
            "barter:order_detail",
            kwargs={"company_id": self.company.pk, "order_id": self.object.pk},
        )


class BarterOrderCreateView(_BarterOrderFormMixin, CreateView):
    """Create a new BarterOrder for the active company."""

    def form_valid(self, form: BarterOrderForm) -> HttpResponse:
        form.instance.company = self.company
        form.instance.created_by = self.request.user
        response = super().form_valid(form)
        messages.success(self.request, _("Pedido em barter cadastrado com sucesso."))
        return response


class BarterOrderUpdateView(_BarterOrderFormMixin, UpdateView):
    """Update an existing BarterOrder while locking commercial fields after movements."""

    pk_url_kwarg = "order_id"

    def get_queryset(self):
        return BarterOrder.objects.filter(company=self.company)

    def _guard_immutable_order(self) -> HttpResponse | None:
        if self.object.status in (BarterOrder.Status.CANCELED, BarterOrder.Status.SETTLED):
            messages.error(
                self.request,
                _("Pedidos cancelados ou liquidados não podem ser editados."),
            )
            return redirect(
                "barter:order_detail",
                company_id=self.company.pk,
                order_id=self.object.pk,
            )
        return None

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        self.object = self.get_object()
        blocked = self._guard_immutable_order()
        if blocked is not None:
            return blocked
        return self.render_to_response(self.get_context_data())

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        self.object = self.get_object()
        blocked = self._guard_immutable_order()
        if blocked is not None:
            return blocked
        form = self.get_form()
        if form.is_valid():
            return self.form_valid(form)
        return self.form_invalid(form)

    def form_valid(self, form: BarterOrderForm) -> HttpResponse:
        response = super().form_valid(form)
        messages.success(self.request, _("Pedido em barter atualizado com sucesso."))
        return response


class BarterOrderDetailView(ActiveCompanyRequiredMixin, DetailView):
    """Inspect a BarterOrder, linked contracts, CPRs, and own-unit deliveries."""

    model = BarterOrder
    template_name = "barter/order_detail.html"
    context_object_name = "order"
    pk_url_kwarg = "order_id"

    def get_queryset(self):
        return (
            BarterOrder.objects.filter(company=self.company)
            .select_related("participant", "farm_property", "delivery_unit", "created_by")
            .prefetch_related(
                "cprs",
                "invoices__created_by",
                "trading_allocations__trading_contract",
                "own_unit_deliveries__receipt__weighing_ticket",
                "own_unit_deliveries__issuance_batch",
                "settlement_allocations__settlement__trading_contract",
            )
        )

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        self.object = self.get_object()
        action = request.POST.get("action")
        if action == "link_receipt":
            receipt_id = request.POST.get("receipt_id")
            if not receipt_id:
                messages.error(request, _("Selecione um recebimento para vincular."))
            else:
                receipt = get_object_or_404(
                    Receipt, pk=receipt_id, company=self.company
                )
                try:
                    link_receipt_to_barter_order(
                        barter_order=self.object,
                        receipt=receipt,
                    )
                    messages.success(
                        request, _("Recebimento vinculado ao pedido com sucesso.")
                    )
                except ValidationError as exc:
                    messages.error(request, "; ".join(exc.messages))
        elif action == "add_invoice":
            if self.object.status == BarterOrder.Status.CANCELED:
                messages.error(
                    request, _("Não é possível adicionar nota fiscal a pedido cancelado.")
                )
            else:
                invoice_form = BarterOrderInvoiceForm(
                    request.POST,
                    request.FILES,
                    barter_order=self.object,
                    created_by=request.user,
                )
                if invoice_form.is_valid():
                    invoice_form.save()
                    messages.success(
                        request, _("Nota fiscal adicionada ao pedido com sucesso.")
                    )
                else:
                    return self.render_to_response(
                        self.get_context_data(invoice_form=invoice_form)
                    )
        elif action == "delete_invoice":
            if self.object.status == BarterOrder.Status.CANCELED:
                messages.error(
                    request, _("Não é possível remover nota fiscal de pedido cancelado.")
                )
            else:
                invoice = get_object_or_404(
                    BarterOrderInvoice,
                    pk=request.POST.get("invoice_id"),
                    barter_order=self.object,
                )
                invoice.delete()
                messages.success(request, _("Nota fiscal removida do pedido."))
        return redirect(
            "barter:order_detail",
            company_id=self.company.pk,
            order_id=self.object.pk,
        )

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        order = self.object
        ctx.setdefault(
            "invoice_form",
            BarterOrderInvoiceForm(barter_order=order, created_by=self.request.user),
        )
        available_receipts = Receipt.objects.none()
        if order.delivery_mode == BarterOrder.DeliveryMode.OWN_UNIT and order.delivery_unit_id:
            linked_ids = order.own_unit_deliveries.values_list("receipt_id", flat=True)
            available_receipts = (
                Receipt.objects.filter(
                    company=self.company,
                    participant=order.participant,
                    unit=order.delivery_unit,
                    crop_year=order.crop_year,
                )
                .exclude(pk__in=linked_ids)
                .exclude(status=Receipt.Status.CANCELLED)
                .select_related("weighing_ticket")
                .order_by("-created_at")
            )
        ctx.update(
            {
                "physical_pct": _pct(order.delivered_physical_kg, order.locked_kg),
                "financial_pct": _pct(order.settled_financial_kg, order.locked_kg),
                "available_receipts": available_receipts,
                "can_manage_invoices": order.status != BarterOrder.Status.CANCELED,
                "cancel_block_reason": get_barter_order_cancel_block_reason(order),
                "can_edit_order": order.status
                not in (BarterOrder.Status.CANCELED, BarterOrder.Status.SETTLED),
            }
        )
        return ctx


class BarterOrderCancelView(ActiveCompanyRequiredMixin, View):
    """Cancel an open BarterOrder while preserving its historical record."""

    http_method_names = ["post"]

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        order_id: int,
    ) -> HttpResponse:
        order = get_object_or_404(BarterOrder, pk=order_id, company=self.company)
        try:
            cancel_barter_order(order=order)
            messages.success(
                request,
                _("Pedido em barter cancelado com sucesso (histórico preservado)."),
            )
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        return redirect(
            "barter:order_detail",
            company_id=self.company.pk,
            order_id=order.pk,
        )


class BarterOrderDocumentView(ActiveCompanyRequiredMixin, View):
    """Stream a private BarterOrder attachment inline for authorized company users."""

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        order_id: int,
    ) -> FileResponse:
        order = get_object_or_404(BarterOrder, pk=order_id, company=self.company)
        return _stream_private_document(
            order.order_document,
            download_stem=f"pedido-{order.order_number or order.pk}",
            content_types=_ORDER_DOC_CONTENT_TYPES,
            missing_message="Este pedido não possui documento anexado.",
            unavailable_message="O documento deste pedido não está disponível no armazenamento.",
        )


class BarterOrderInvoiceDocumentView(ActiveCompanyRequiredMixin, View):
    """Stream a private BarterOrderInvoice file (PDF, image, or XML) for authorized company users."""

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        order_id: int,
        invoice_id: int,
    ) -> FileResponse:
        invoice = get_object_or_404(
            BarterOrderInvoice,
            pk=invoice_id,
            barter_order_id=order_id,
            barter_order__company=self.company,
        )
        return _stream_private_document(
            invoice.document,
            download_stem=f"nfe-{invoice.invoice_number}",
            content_types=_DELIVERY_DOC_CONTENT_TYPES,
            missing_message="Esta nota fiscal não possui arquivo anexado.",
            unavailable_message="O arquivo desta nota fiscal não está disponível no armazenamento.",
        )


class BarterOrderInvoiceOCRView(ActiveCompanyRequiredMixin, View):
    """Extract NF-e fields from a PDF, image (OpenRouter OCR), or XML for a BarterOrder."""

    http_method_names = ["post"]

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        order_id: int,
    ) -> JsonResponse:
        if request.content_type != "multipart/form-data":
            return JsonResponse(
                {"error": _("Envie o arquivo usando multipart/form-data.")},
                status=415,
            )

        get_object_or_404(BarterOrder, pk=order_id, company=self.company)
        uploaded = request.FILES.get("document")
        if uploaded is None:
            return JsonResponse(
                {"error": _("Envie um arquivo no campo document.")},
                status=400,
            )

        try:
            data = extract_barter_order_invoice_data(uploaded)
        except ValidationError as error:
            return JsonResponse({"error": " ".join(error.messages)}, status=400)
        except ImproperlyConfigured:
            logger.error("Barter invoice OCR is not configured.")
            return JsonResponse(
                {"error": _("O serviço de leitura por IA está indisponível.")},
                status=503,
            )
        except (
            OpenRouterError,
            RequestError,
            OSError,
            RuntimeError,
            OCRValidationError,
            ValueError,
        ) as error:
            logger.warning("Barter invoice OCR failed (%s).", type(error).__name__)
            return JsonResponse(
                {"error": _("Não foi possível extrair os dados da nota fiscal.")},
                status=502,
            )

        return JsonResponse(data)


class TradingContractListView(ActiveCompanyRequiredMixin, ListView):
    """List external Trading contracts (CCV + assignment)."""

    model = TradingContract
    template_name = "barter/contracts_list.html"
    context_object_name = "contracts"

    def get_queryset(self):
        qs = (
            TradingContract.objects.filter(company=self.company)
            .select_related("participant")
            .annotate(deliveries_count=Count("deliveries", distinct=True))
            .order_by("-created_at", "-pk")
        )
        q = (self.request.GET.get("q") or "").strip()
        status = (self.request.GET.get("status") or "").strip()
        crop_year = (self.request.GET.get("crop_year") or "").strip()
        if q:
            qs = qs.filter(
                Q(contract_number__icontains=q)
                | Q(trading_name__icontains=q)
                | Q(participant__name__icontains=q)
                | Q(company__legal_name__icontains=q)
                | Q(company__trade_name__icontains=q)
            )
        if status:
            qs = qs.filter(status=status)
        if crop_year:
            qs = qs.filter(crop_year=crop_year)
        return qs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        all_contracts = TradingContract.objects.filter(company=self.company).exclude(
            status=TradingContract.Status.CANCELED
        )
        agg = all_contracts.aggregate(
            assigned_kg=Sum("assigned_to_revenda_kg"),
            delivered_kg=Sum("delivered_physical_kg"),
            settled_kg=Sum("settled_financial_kg"),
        )
        assigned_kg = agg["assigned_kg"] or 0
        delivered_kg = agg["delivered_kg"] or 0
        settled_kg = agg["settled_kg"] or 0
        assigned_brl = Decimal("0.00")
        assigned_usd = Decimal("0.00")
        for c in all_contracts.only("assigned_to_revenda_kg", "price_per_bag", "currency"):
            val = (Decimal(c.assigned_to_revenda_kg) / Decimal("60")) * (c.price_per_bag or Decimal("0.00"))
            if c.currency == Currency.USD:
                assigned_usd += val
            else:
                assigned_brl += val
        settled_brl = (
            TradingSettlement.objects.filter(
                trading_contract__company=self.company
            ).aggregate(total=Sum("net_received_brl"))["total"]
            or Decimal("0.00")
        )

        contracts = list(ctx["contracts"])
        for contract in contracts:
            contract.physical_pct = _pct(
                contract.delivered_physical_kg, contract.assigned_to_revenda_kg
            )
            contract.financial_pct = _pct(
                contract.settled_financial_kg, contract.assigned_to_revenda_kg
            )

        ctx.update(
            {
                "contracts": contracts,
                "status_choices": TradingContract.Status.choices,
                "crop_years": list(
                    TradingContract.objects.filter(company=self.company)
                    .values_list("crop_year", flat=True)
                    .distinct()
                    .order_by("-crop_year")
                ),
                "filters": {
                    "q": self.request.GET.get("q", ""),
                    "status": self.request.GET.get("status", ""),
                    "crop_year": self.request.GET.get("crop_year", ""),
                },
                "kpis": {
                    "count": all_contracts.count(),
                    "assigned_bags": kg_to_bags(assigned_kg),
                    "delivered_bags": kg_to_bags(delivered_kg),
                    "settled_bags": kg_to_bags(settled_kg),
                    "pending_financial_bags": kg_to_bags(max(0, assigned_kg - settled_kg)),
                    "assigned_brl": assigned_brl.quantize(Decimal("0.01")),
                    "assigned_usd": assigned_usd.quantize(Decimal("0.01")),
                    "settled_brl": settled_brl,
                },
            }
        )
        return ctx


class _TradingContractFormMixin(ActiveCompanyRequiredMixin):
    """Shared form and context wiring for creating and updating TradingContracts."""

    model = TradingContract
    form_class = TradingContractForm
    template_name = "barter/contract_form.html"

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["company"] = self.company
        return kwargs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        ctx["company_farms"] = (
            FarmProperty.objects.filter(company=self.company)
            .select_related("participant")
            .order_by("name")
        )
        ctx["company_participants"] = Participant.objects.filter(
            company=self.company
        ).order_by("name")
        ctx["company_tradings"] = TradingCompany.objects.filter(
            company=self.company, is_active=True
        ).order_by("name")
        ctx["company_warehouses"] = (
            TradingWarehouse.objects.filter(company=self.company, is_active=True)
            .select_related("trading_company")
            .order_by("name", "city")
        )
        ctx["warehouse_form_states"] = TradingWarehouseForm(
            trading_company=TradingCompany(company=self.company)
        ).fields["state"].choices
        ctx["selected_origin_farm_ids"] = {
            int(v) for v in (ctx["form"]["origin_farms"].value() or [])
        }
        return ctx

    def get_success_url(self) -> str:
        return reverse(
            "barter:contract_detail",
            kwargs={"company_id": self.company.pk, "contract_id": self.object.pk},
        )


class TradingContractCreateView(_TradingContractFormMixin, CreateView):
    """Create a new TradingContract (CCV + assignment) for the active company."""

    def form_valid(self, form: TradingContractForm) -> HttpResponse:
        form.instance.company = self.company
        form.instance.created_by = self.request.user
        response = super().form_valid(form)
        messages.success(self.request, _("Contrato na Trading cadastrado com sucesso."))
        return response


class TradingContractUpdateView(_TradingContractFormMixin, UpdateView):
    """Update an existing TradingContract while guarding settled or canceled contracts."""

    pk_url_kwarg = "contract_id"

    def get_queryset(self):
        return TradingContract.objects.filter(company=self.company)

    def _guard_immutable_contract(self) -> HttpResponse | None:
        if self.object.status in (
            TradingContract.Status.CANCELED,
            TradingContract.Status.SETTLED,
        ):
            messages.error(
                self.request,
                _("Contratos cancelados ou liquidados não podem ser editados."),
            )
            return redirect(
                "barter:contract_detail",
                company_id=self.company.pk,
                contract_id=self.object.pk,
            )
        return None

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        self.object = self.get_object()
        blocked = self._guard_immutable_contract()
        if blocked is not None:
            return blocked
        return self.render_to_response(self.get_context_data())

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        self.object = self.get_object()
        blocked = self._guard_immutable_contract()
        if blocked is not None:
            return blocked
        form = self.get_form()
        if form.is_valid():
            return self.form_valid(form)
        return self.form_invalid(form)

    def form_valid(self, form: TradingContractForm) -> HttpResponse:
        response = super().form_valid(form)
        sync_trading_contract_status(contract=self.object)
        messages.success(self.request, _("Contrato na Trading atualizado com sucesso."))
        return response


class TradingContractCancelView(ActiveCompanyRequiredMixin, View):
    """Cancel an open TradingContract while preserving its historical record."""

    http_method_names = ["post"]

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
    ) -> HttpResponse:
        contract = get_object_or_404(
            TradingContract, pk=contract_id, company=self.company
        )
        try:
            cancel_trading_contract(contract=contract)
            messages.success(
                request,
                _("Contrato na Trading cancelado com sucesso (histórico preservado)."),
            )
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        return redirect(
            "barter:contract_detail",
            company_id=self.company.pk,
            contract_id=contract.pk,
        )


class TradingContractDetailView(ActiveCompanyRequiredMixin, DetailView):
    """Grain-desk command center for one TradingContract (allocations, romaneios, NF-e, settlements)."""

    model = TradingContract
    template_name = "barter/contract_detail.html"
    context_object_name = "contract"
    pk_url_kwarg = "contract_id"

    def get_queryset(self):
        return (
            TradingContract.objects.filter(company=self.company)
            .select_related("company", "participant", "trading_company", "warehouse", "created_by")
            .prefetch_related(
                "origin_farms__participant",
                "allocations__barter_order__participant",
                "allocations__barter_order__farm_property__participant",
                "deliveries__farm_property__participant",
                "settlements__deliveries",
                "settlements__order_allocations__barter_order",
                "settlements__cpr_allocations__cpr",
            )
        )

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        self.object = self.get_object()
        action = request.POST.get("action")

        if action == "allocate_order":
            alloc_form = TradingContractAllocationForm(
                request.POST, trading_contract=self.object, auto_id="id_alloc_%s"
            )
            if alloc_form.is_valid():
                alloc_form.save()
                if _is_htmx_request(request):
                    refreshed = self.get_object()
                    fresh_form = TradingContractAllocationForm(
                        trading_contract=refreshed, auto_id="id_alloc_%s"
                    )
                    return _render_contract_allocations_card(
                        request,
                        company=self.company,
                        contract=refreshed,
                        alloc_form=fresh_form,
                        feedback_message=_("Pedido alocado ao contrato com sucesso."),
                        feedback_kind="success",
                    )
                messages.success(request, _("Pedido alocado ao contrato com sucesso."))
                return redirect(
                    "barter:contract_detail",
                    company_id=self.company.pk,
                    contract_id=self.object.pk,
                )
            if _is_htmx_request(request):
                return _render_contract_allocations_card(
                    request,
                    company=self.company,
                    contract=self.object,
                    alloc_form=alloc_form,
                )
            return self.render_to_response(self.get_context_data(alloc_form=alloc_form))

        if action == "record_delivery":
            delivery_form = TradingDeliveryForm(
                request.POST, request.FILES, trading_contract=self.object
            )
            if delivery_form.is_valid():
                cd = delivery_form.cleaned_data
                try:
                    record_trading_delivery(
                        trading_contract=self.object,
                        farm_property=cd.get("farm_property"),
                        romaneio_number=cd.get("romaneio_number", ""),
                        delivered_at=cd["delivered_at"],
                        net_weight_kg=cd["net_weight_kg"],
                        romaneio_document=cd.get("romaneio_document"),
                        nfe_number=cd.get("nfe_number", ""),
                        nfe_document=cd.get("nfe_document"),
                        notes=cd.get("notes", ""),
                        created_by=request.user,
                    )
                    messages.success(request, _("Entrega registrada com sucesso."))
                    return redirect(
                        "barter:contract_detail",
                        company_id=self.company.pk,
                        contract_id=self.object.pk,
                    )
                except ValidationError as exc:
                    _attach_validation_errors(delivery_form, exc)
            return self.render_to_response(
                self.get_context_data(delivery_form=delivery_form)
            )

        if action == "record_settlement":
            settlement_form = TradingSettlementForm(
                request.POST,
                request.FILES,
                trading_contract=self.object,
                auto_id="id_settlement_%s",
            )
            if settlement_form.is_valid():
                cd = settlement_form.cleaned_data
                try:
                    record_trading_settlement(
                        trading_contract=self.object,
                        settled_at=cd["settled_at"],
                        settled_kg=cd["settled_kg"],
                        net_received_brl=cd["net_received_brl"],
                        ptax_rate=cd.get("ptax_rate"),
                        deliveries=cd.get("deliveries") or (),
                        payment_proof=cd.get("payment_proof"),
                        notes=cd.get("notes", ""),
                        created_by=request.user,
                    )
                    messages.success(
                        request,
                        _("Liquidação financeira registrada e abatida nos pedidos/CPRs."),
                    )
                    return redirect(
                        "barter:contract_detail",
                        company_id=self.company.pk,
                        contract_id=self.object.pk,
                    )
                except ValidationError as exc:
                    _attach_validation_errors(settlement_form, exc)
            return self.render_to_response(
                self.get_context_data(settlement_form=settlement_form)
            )

        return redirect(
            "barter:contract_detail",
            company_id=self.company.pk,
            contract_id=self.object.pk,
        )

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        contract = self.object
        ctx.setdefault(
            "alloc_form",
            TradingContractAllocationForm(
                trading_contract=contract, auto_id="id_alloc_%s"
            ),
        )
        ctx.setdefault("delivery_form", TradingDeliveryForm(trading_contract=contract))
        ctx.setdefault(
            "settlement_form",
            TradingSettlementForm(
                trading_contract=contract, auto_id="id_settlement_%s"
            ),
        )
        currency_mismatch_orders = [
            alloc.barter_order
            for alloc in contract.allocations.all()
            if alloc.barter_order.currency != contract.currency
        ]
        settlements_list = list(contract.settlements.all())
        settlements_total_kg = sum(s.settled_kg for s in settlements_list)
        settlements_total_brl = sum(
            (s.net_received_brl for s in settlements_list), Decimal("0.00")
        )
        ctx.update(
            {
                "currency_mismatch_orders": currency_mismatch_orders,
                "origin_farms_summary": _build_origin_farms_summary(contract),
                "alloc_producers": ctx["alloc_form"].order_producers,
                "alloc_order_caps": ctx["alloc_form"].order_available_caps,
                "settlements_total_kg": settlements_total_kg,
                "settlements_total_bags": kg_to_bags(settlements_total_kg),
                "settlements_total_brl": settlements_total_brl,
                "cancel_block_reason": get_trading_contract_cancel_block_reason(contract),
                "can_edit_contract": contract.status
                not in (
                    TradingContract.Status.CANCELED,
                    TradingContract.Status.SETTLED,
                ),
                "physical_pct": _pct(
                    contract.delivered_physical_kg, contract.assigned_to_revenda_kg
                ),
                "financial_pct": _pct(
                    contract.settled_financial_kg, contract.assigned_to_revenda_kg
                ),
            }
        )
        return ctx


def _get_contract_and_delivery(
    company: Any, contract_id: int, delivery_id: int
) -> tuple[TradingContract, TradingDelivery]:
    contract = get_object_or_404(TradingContract, pk=contract_id, company=company)
    delivery = get_object_or_404(
        TradingDelivery.objects.select_related("farm_property"),
        pk=delivery_id,
        trading_contract=contract,
    )
    return contract, delivery


def _render_delivery_detail_modal(
    request: HttpRequest,
    *,
    company: Any,
    contract: TradingContract,
    delivery: TradingDelivery,
    delivery_form: TradingDeliveryForm,
    is_editing: bool,
) -> HttpResponse:
    return render(
        request,
        "barter/_delivery_detail_modal.html",
        {
            "company": company,
            "contract": contract,
            "delivery": delivery,
            "delivery_form": delivery_form,
            "is_editing": is_editing,
            "romaneio_filename": (
                Path(delivery.romaneio_document.name).name
                if delivery.romaneio_document
                else ""
            ),
            "nfe_filename": (
                Path(delivery.nfe_document.name).name
                if delivery.nfe_document
                else ""
            ),
        },
    )


class TradingDeliveryDetailView(ActiveCompanyRequiredMixin, View):
    """Render read-only modal with a TradingDelivery's fields on GET."""

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
        delivery_id: int,
    ) -> HttpResponse:
        contract, delivery = _get_contract_and_delivery(
            self.company, contract_id, delivery_id
        )
        delivery_form = TradingDeliveryForm(
            instance=delivery,
            trading_contract=contract,
            read_only=True,
            auto_id="id_delivery_view_%s",
        )
        return _render_delivery_detail_modal(
            request,
            company=self.company,
            contract=contract,
            delivery=delivery,
            delivery_form=delivery_form,
            is_editing=False,
        )


class TradingDeliveryUpdateView(ActiveCompanyRequiredMixin, View):
    """Switch delivery modal to edit mode on GET and persist updates via HTMX POST."""

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
        delivery_id: int,
    ) -> HttpResponse:
        contract, delivery = _get_contract_and_delivery(
            self.company, contract_id, delivery_id
        )
        can_edit = contract.status != TradingContract.Status.CANCELED
        delivery_form = TradingDeliveryForm(
            instance=delivery,
            trading_contract=contract,
            read_only=not can_edit,
            auto_id="id_delivery_edit_%s" if can_edit else "id_delivery_view_%s",
        )
        return _render_delivery_detail_modal(
            request,
            company=self.company,
            contract=contract,
            delivery=delivery,
            delivery_form=delivery_form,
            is_editing=can_edit,
        )

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
        delivery_id: int,
    ) -> HttpResponse:
        contract, delivery = _get_contract_and_delivery(
            self.company, contract_id, delivery_id
        )
        delivery_form = TradingDeliveryForm(
            request.POST,
            request.FILES,
            instance=delivery,
            trading_contract=contract,
            auto_id="id_delivery_edit_%s",
        )
        if delivery_form.is_valid():
            cd = delivery_form.cleaned_data
            try:
                update_trading_delivery(
                    delivery=delivery,
                    farm_property=cd.get("farm_property"),
                    romaneio_number=cd.get("romaneio_number", ""),
                    delivered_at=cd["delivered_at"],
                    net_weight_kg=cd["net_weight_kg"],
                    romaneio_document=request.FILES.get("romaneio_document"),
                    nfe_number=cd.get("nfe_number", ""),
                    nfe_document=request.FILES.get("nfe_document"),
                    notes=cd.get("notes", ""),
                )
                messages.success(request, _("Entrega atualizada com sucesso."))
                detail_url = reverse(
                    "barter:contract_detail",
                    kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
                )
                if _is_htmx_request(request):
                    resp = HttpResponse(status=204)
                    resp["HX-Redirect"] = detail_url
                    return resp
                return redirect(detail_url)
            except ValidationError as exc:
                _attach_validation_errors(delivery_form, exc)

        return _render_delivery_detail_modal(
            request,
            company=self.company,
            contract=contract,
            delivery=delivery,
            delivery_form=delivery_form,
            is_editing=True,
        )


class TradingDeliveryDeleteView(ActiveCompanyRequiredMixin, View):
    """Render HTMX confirmation modal on GET and delete TradingDelivery on POST."""

    def _render_confirm(
        self,
        request: HttpRequest,
        *,
        contract: TradingContract,
        delivery: TradingDelivery,
        block_reason: str | None = None,
    ) -> HttpResponse:
        reason = block_reason or get_trading_delivery_delete_block_reason(delivery)
        return render(
            request,
            "barter/_delivery_delete_confirm_modal.html",
            {
                "company": self.company,
                "contract": contract,
                "delivery": delivery,
                "block_reason": reason,
            },
        )

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
        delivery_id: int,
    ) -> HttpResponse:
        contract, delivery = _get_contract_and_delivery(
            self.company, contract_id, delivery_id
        )
        return self._render_confirm(request, contract=contract, delivery=delivery)

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
        delivery_id: int,
    ) -> HttpResponse:
        contract, delivery = _get_contract_and_delivery(
            self.company, contract_id, delivery_id
        )
        try:
            delete_trading_delivery(delivery=delivery)
        except ValidationError as exc:
            reason = exc.messages[0] if getattr(exc, "messages", None) else str(exc)
            return self._render_confirm(
                request,
                contract=contract,
                delivery=delivery,
                block_reason=reason,
            )

        messages.success(request, _("Entrega excluída com sucesso."))
        detail_url = reverse(
            "barter:contract_detail",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )
        if _is_htmx_request(request):
            resp = HttpResponse(status=204)
            resp["HX-Redirect"] = detail_url
            return resp
        return redirect(detail_url)


class TradingDeliveryDocumentView(ActiveCompanyRequiredMixin, View):
    """Serve a private TradingDelivery proof or NF-e attachment to company members."""

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
        delivery_id: int,
        doc_kind: str,
    ) -> FileResponse:
        contract = get_object_or_404(
            TradingContract, pk=contract_id, company=self.company
        )
        delivery = get_object_or_404(
            TradingDelivery, pk=delivery_id, trading_contract=contract
        )
        if doc_kind == "proof":
            file_field = delivery.romaneio_document
            stem = f"entrega-{delivery.romaneio_number or delivery.pk}"
        elif doc_kind == "nfe":
            file_field = delivery.nfe_document
            stem = f"nfe-{delivery.nfe_number or delivery.pk}"
        else:
            raise Http404("Tipo de documento inválido.")

        return _stream_private_document(
            file_field,
            download_stem=stem,
            content_types=_DELIVERY_DOC_CONTENT_TYPES,
            missing_message="Esta entrega não possui o documento solicitado.",
            unavailable_message="O documento desta entrega não está disponível no armazenamento.",
        )


class TradingSettlementDocumentView(ActiveCompanyRequiredMixin, View):
    """Serve a private TradingSettlement payment proof attachment to company members."""

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
        settlement_id: int,
    ) -> FileResponse:
        contract = get_object_or_404(
            TradingContract, pk=contract_id, company=self.company
        )
        settlement = get_object_or_404(
            TradingSettlement, pk=settlement_id, trading_contract=contract
        )
        return _stream_private_document(
            settlement.payment_proof,
            download_stem=f"liquidacao-{contract.contract_number}-{settlement.pk}",
            content_types=_ORDER_DOC_CONTENT_TYPES,
            missing_message="Esta liquidação não possui comprovante anexado.",
            unavailable_message="O comprovante desta liquidação não está disponível no armazenamento.",
        )


def _get_contract_and_settlement(
    company: Any, contract_id: int, settlement_id: int
) -> tuple[TradingContract, TradingSettlement]:
    contract = get_object_or_404(TradingContract, pk=contract_id, company=company)
    settlement = get_object_or_404(
        TradingSettlement.objects.prefetch_related("deliveries"),
        pk=settlement_id,
        trading_contract=contract,
    )
    return contract, settlement


def _render_settlement_detail_modal(
    request: HttpRequest,
    *,
    company: Any,
    contract: TradingContract,
    settlement: TradingSettlement,
    settlement_form: TradingSettlementForm,
    is_editing: bool,
) -> HttpResponse:
    return render(
        request,
        "barter/_settlement_detail_modal.html",
        {
            "company": company,
            "contract": contract,
            "settlement": settlement,
            "settlement_form": settlement_form,
            "is_editing": is_editing,
            "proof_filename": (
                Path(settlement.payment_proof.name).name
                if settlement.payment_proof
                else ""
            ),
        },
    )


def _htmx_contract_redirect(
    request: HttpRequest, *, company_id: int, contract_id: int
) -> HttpResponse:
    detail_url = reverse(
        "barter:contract_detail",
        kwargs={"company_id": company_id, "contract_id": contract_id},
    )
    if _is_htmx_request(request):
        resp = HttpResponse(status=204)
        resp["HX-Redirect"] = detail_url
        return resp
    return redirect(detail_url)


class TradingSettlementDetailView(ActiveCompanyRequiredMixin, View):
    """Render read-only modal with a TradingSettlement's fields on GET."""

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
        settlement_id: int,
    ) -> HttpResponse:
        contract, settlement = _get_contract_and_settlement(
            self.company, contract_id, settlement_id
        )
        settlement_form = TradingSettlementForm(
            instance=settlement,
            trading_contract=contract,
            read_only=True,
            auto_id="id_settlement_view_%s",
        )
        return _render_settlement_detail_modal(
            request,
            company=self.company,
            contract=contract,
            settlement=settlement,
            settlement_form=settlement_form,
            is_editing=False,
        )


class TradingSettlementUpdateView(ActiveCompanyRequiredMixin, View):
    """Switch settlement modal to edit mode on GET and persist updates via HTMX POST."""

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
        settlement_id: int,
    ) -> HttpResponse:
        contract, settlement = _get_contract_and_settlement(
            self.company, contract_id, settlement_id
        )
        can_edit = contract.status != TradingContract.Status.CANCELED
        settlement_form = TradingSettlementForm(
            instance=settlement,
            trading_contract=contract,
            read_only=not can_edit,
            auto_id="id_settlement_edit_%s" if can_edit else "id_settlement_view_%s",
        )
        return _render_settlement_detail_modal(
            request,
            company=self.company,
            contract=contract,
            settlement=settlement,
            settlement_form=settlement_form,
            is_editing=can_edit,
        )

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
        settlement_id: int,
    ) -> HttpResponse:
        contract, settlement = _get_contract_and_settlement(
            self.company, contract_id, settlement_id
        )
        settlement_form = TradingSettlementForm(
            request.POST,
            request.FILES,
            instance=settlement,
            trading_contract=contract,
            auto_id="id_settlement_edit_%s",
        )
        if settlement_form.is_valid():
            cd = settlement_form.cleaned_data
            try:
                update_trading_settlement(
                    settlement=settlement,
                    settled_at=cd["settled_at"],
                    settled_kg=cd["settled_kg"],
                    net_received_brl=cd["net_received_brl"],
                    ptax_rate=cd.get("ptax_rate"),
                    deliveries=cd.get("deliveries") or (),
                    payment_proof=request.FILES.get("payment_proof"),
                    notes=cd.get("notes", ""),
                )
                messages.success(request, _("Liquidação atualizada com sucesso."))
                return _htmx_contract_redirect(
                    request, company_id=self.company.pk, contract_id=contract.pk
                )
            except ValidationError as exc:
                _attach_validation_errors(settlement_form, exc)

        return _render_settlement_detail_modal(
            request,
            company=self.company,
            contract=contract,
            settlement=settlement,
            settlement_form=settlement_form,
            is_editing=True,
        )


class TradingSettlementDeleteView(ActiveCompanyRequiredMixin, View):
    """Render HTMX confirmation modal on GET and delete TradingSettlement on POST."""

    def _render_confirm(
        self,
        request: HttpRequest,
        *,
        contract: TradingContract,
        settlement: TradingSettlement,
        block_reason: str | None = None,
    ) -> HttpResponse:
        reason = block_reason or get_trading_settlement_delete_block_reason(settlement)
        return render(
            request,
            "barter/_settlement_delete_confirm_modal.html",
            {
                "company": self.company,
                "contract": contract,
                "settlement": settlement,
                "block_reason": reason,
            },
        )

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
        settlement_id: int,
    ) -> HttpResponse:
        contract, settlement = _get_contract_and_settlement(
            self.company, contract_id, settlement_id
        )
        return self._render_confirm(request, contract=contract, settlement=settlement)

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
        settlement_id: int,
    ) -> HttpResponse:
        contract, settlement = _get_contract_and_settlement(
            self.company, contract_id, settlement_id
        )
        try:
            delete_trading_settlement(settlement=settlement)
        except ValidationError as exc:
            reason = exc.messages[0] if getattr(exc, "messages", None) else str(exc)
            return self._render_confirm(
                request,
                contract=contract,
                settlement=settlement,
                block_reason=reason,
            )

        messages.success(request, _("Liquidação excluída com sucesso."))
        return _htmx_contract_redirect(
            request, company_id=self.company.pk, contract_id=contract.pk
        )


class TradingContractAllocationDeleteView(ActiveCompanyRequiredMixin, View):
    """Remove a BarterOrder allocation from a company-scoped TradingContract."""

    http_method_names = ["post"]

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
        allocation_id: int,
    ) -> HttpResponse:
        contract = get_object_or_404(
            TradingContract, pk=contract_id, company=self.company
        )
        allocation = get_object_or_404(
            TradingContractAllocation, pk=allocation_id, trading_contract=contract
        )
        try:
            delete_trading_contract_allocation(allocation=allocation)
            feedback_message = _("Alocação removida do contrato com sucesso.")
            feedback_kind = "success"
        except ValidationError as exc:
            feedback_message = "; ".join(exc.messages)
            feedback_kind = "error"

        if _is_htmx_request(request):
            refreshed = (
                TradingContract.objects.filter(pk=contract.pk, company=self.company)
                .prefetch_related("allocations__barter_order__participant")
                .get()
            )
            fresh_form = TradingContractAllocationForm(
                trading_contract=refreshed, auto_id="id_alloc_%s"
            )
            return _render_contract_allocations_card(
                request,
                company=self.company,
                contract=refreshed,
                alloc_form=fresh_form,
                feedback_message=feedback_message,
                feedback_kind=feedback_kind,
            )

        if feedback_kind == "error":
            messages.error(request, feedback_message)
        else:
            messages.success(request, feedback_message)
        return redirect(
            "barter:contract_detail",
            company_id=self.company.pk,
            contract_id=contract.pk,
        )


class CPRListView(ActiveCompanyRequiredMixin, ListView):
    """List CPR guarantees with priority, registry alert, and settlement progress."""

    model = CPR
    template_name = "barter/cprs_list.html"
    context_object_name = "cprs"

    def get_queryset(self):
        return filter_company_cprs(
            self.company,
            q=self.request.GET.get("q") or "",
            status=self.request.GET.get("status") or "",
            registration_status=self.request.GET.get("registration_status") or "",
            modality=self.request.GET.get("modality") or "",
            crop_year=self.request.GET.get("crop_year") or "",
        )

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        cprs = list(ctx["cprs"])
        for cpr in cprs:
            cpr.settled_pct = _pct(cpr.settled_kg, cpr.initial_kg)

        summary = get_cpr_list_kpis(self.company)
        ctx.update(
            {
                "cprs": cprs,
                "status_choices": CPR.Status.choices,
                "registration_status_choices": CPR.RegistrationStatus.choices,
                "modality_choices": CPR.Modality.choices,
                "crop_years": summary["crop_years"],
                "kpis": summary["kpis"],
                "filters": {
                    "q": self.request.GET.get("q", ""),
                    "status": self.request.GET.get("status", ""),
                    "registration_status": self.request.GET.get(
                        "registration_status", ""
                    ),
                    "modality": self.request.GET.get("modality", ""),
                    "crop_year": self.request.GET.get("crop_year", ""),
                },
            }
        )
        return ctx


class _CPRFormMixin(ActiveCompanyRequiredMixin):
    """Shared form wiring and inheritance metadata for CPR create/update views."""

    model = CPR
    form_class = CPRForm
    template_name = "barter/cpr_form.html"

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["company"] = self.company
        if getattr(self, "object", None) is None:
            kwargs["initial_order"] = get_cpr_initial_order(
                self.company,
                self.request.GET.get("order") or self.request.POST.get("order"),
            )
            kwargs["initial_contract"] = get_cpr_initial_contract(
                self.company,
                self.request.GET.get("contract") or self.request.POST.get("contract"),
            )
        return kwargs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        ctx["order_metadata_map"] = build_cpr_order_metadata_map(self.company)
        participants = list(
            Participant.objects.filter(company=self.company).only("id", "name", "document")
        )
        ctx["participant_name_map"] = {
            str(p.pk): p.name for p in participants
        }
        ctx["participant_document_map"] = {
            str(p.pk): p.formatted_document for p in participants
        }
        ctx["company_tradings"] = TradingCompany.objects.filter(
            company=self.company,
            is_active=True,
        ).order_by("name", "pk")
        ctx["creditor_category_choices"] = ThirdPartyCreditor.Category.choices
        ctx["delivery_address_map"] = {
            "warehouses": {
                str(wh.pk): wh.formatted_address
                for wh in TradingWarehouse.objects.filter(company=self.company).only(
                    "id", "address", "city", "state"
                )
            },
            "units": {
                str(u.pk): u.formatted_address
                for u in Unit.objects.filter(company=self.company).only(
                    "id",
                    "street_address",
                    "address_number",
                    "neighborhood",
                    "municipality",
                    "state",
                    "postal_code",
                )
            },
        }
        return ctx

    def get_success_url(self) -> str:
        return reverse(
            "barter:cpr_detail",
            kwargs={"company_id": self.company.pk, "cpr_id": self.object.pk},
        )


class CPRCreateView(_CPRFormMixin, CreateView):
    """Create a new CPR guarantee for the active company."""

    def form_valid(self, form: CPRForm) -> HttpResponse:
        form.instance.company = self.company
        form.instance.created_by = self.request.user
        response = super().form_valid(form)
        messages.success(self.request, _("CPR cadastrada com sucesso."))
        return response


class CPRUpdateView(_CPRFormMixin, UpdateView):
    """Update an open CPR (status progression, registration details, endorsement, PDFs)."""

    pk_url_kwarg = "cpr_id"

    def get_queryset(self):
        return CPR.objects.filter(company=self.company)

    def _guard_immutable_cpr(self) -> HttpResponse | None:
        reason = get_cpr_edit_block_reason(self.object)
        if reason is not None:
            messages.error(self.request, reason)
            return redirect(
                "barter:cpr_detail",
                company_id=self.company.pk,
                cpr_id=self.object.pk,
            )
        return None

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        self.object = self.get_object()
        blocked = self._guard_immutable_cpr()
        if blocked is not None:
            return blocked
        return self.render_to_response(self.get_context_data())

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        self.object = self.get_object()
        blocked = self._guard_immutable_cpr()
        if blocked is not None:
            return blocked
        form = self.get_form()
        if form.is_valid():
            return self.form_valid(form)
        return self.form_invalid(form)

    def form_valid(self, form: CPRForm) -> HttpResponse:
        response = super().form_valid(form)
        messages.success(self.request, _("CPR atualizada com sucesso."))
        return response


class CPRDetailView(ActiveCompanyRequiredMixin, DetailView):
    """Inspect a CPR guarantee, manage amendments/discharge PDFs, and view settlements."""

    model = CPR
    template_name = "barter/cpr_detail.html"
    context_object_name = "cpr"
    pk_url_kwarg = "cpr_id"

    def get_queryset(self):
        return (
            CPR.objects.filter(company=self.company)
            .select_related(
                "participant",
                "delivery_unit",
                "delivery_warehouse__trading_company",
                "created_by",
            )
            .prefetch_related(
                "orders",
                "documents__created_by",
                "settlement_allocations__settlement__trading_contract",
            )
        )

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        self.object = self.get_object()
        action = request.POST.get("action")

        if action == "add_document":
            return self._handle_add_document(request)
        if action == "delete_document":
            return self._handle_delete_document(request)

        return redirect(
            "barter:cpr_detail",
            company_id=self.company.pk,
            cpr_id=self.object.pk,
        )

    def _handle_add_document(self, request: HttpRequest) -> HttpResponse:
        doc_form = CPRDocumentForm(request.POST, request.FILES)
        if not doc_form.is_valid():
            return self.render_to_response(self.get_context_data(document_form=doc_form))
        try:
            add_cpr_document(
                cpr=self.object,
                kind=doc_form.cleaned_data["kind"],
                title=doc_form.cleaned_data["title"],
                document=doc_form.cleaned_data["document"],
                created_by=request.user,
            )
            messages.success(request, _("Anexo adicionado à CPR com sucesso."))
        except ValidationError as exc:
            _attach_validation_errors(doc_form, exc)
            return self.render_to_response(self.get_context_data(document_form=doc_form))
        return redirect(
            "barter:cpr_detail",
            company_id=self.company.pk,
            cpr_id=self.object.pk,
        )

    def _handle_delete_document(self, request: HttpRequest) -> HttpResponse:
        try:
            delete_cpr_document(
                cpr=self.object,
                document_id=request.POST.get("document_id"),
            )
            messages.success(request, _("Anexo removido da CPR."))
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        return redirect(
            "barter:cpr_detail",
            company_id=self.company.pk,
            cpr_id=self.object.pk,
        )

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        cpr = self.object
        ctx["settled_pct"] = _pct(cpr.settled_kg, cpr.initial_kg)
        ctx["document_form"] = kwargs.get("document_form") or CPRDocumentForm()
        ctx["can_edit_cpr"] = get_cpr_edit_block_reason(cpr) is None
        ctx["cancel_block_reason"] = get_cpr_cancel_block_reason(cpr)
        return ctx


class CPRCancelView(ActiveCompanyRequiredMixin, View):
    """Cancel an un-settled CPR while preserving its historical record."""

    http_method_names = ["post"]

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        cpr_id: int,
    ) -> HttpResponse:
        cpr = get_object_or_404(CPR, pk=cpr_id, company=self.company)
        try:
            cancel_cpr(cpr=cpr)
            messages.success(
                request, _("CPR cancelada com sucesso (histórico preservado).")
            )
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        return redirect(
            "barter:cpr_detail",
            company_id=self.company.pk,
            cpr_id=cpr.pk,
        )


_CPR_DOC_STREAM_SPEC = {
    "signed": (
        "signed_document",
        "assinada",
        "Esta CPR não possui PDF assinado anexado.",
        "O PDF assinado desta CPR não está disponível no armazenamento.",
    ),
    "certificate": (
        "registration_certificate",
        "certificado-registro",
        "Esta CPR não possui Certificado de Registro anexado.",
        "O Certificado de Registro não está disponível no armazenamento.",
    ),
}


class CPRDocumentDownloadView(ActiveCompanyRequiredMixin, View):
    """Stream private CPR signed or registry-certificate PDFs inline."""

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        cpr_id: int,
        doc_kind: str,
    ) -> FileResponse:
        spec = _CPR_DOC_STREAM_SPEC.get(doc_kind)
        if spec is None:
            raise Http404("Tipo de documento da CPR inválido.")
        cpr = get_object_or_404(CPR, pk=cpr_id, company=self.company)
        field_name, suffix, missing_msg, unavailable_msg = spec
        return _stream_private_document(
            getattr(cpr, field_name),
            download_stem=f"cpr-{cpr.cpr_number}-{suffix}",
            content_types=_ORDER_DOC_CONTENT_TYPES,
            missing_message=missing_msg,
            unavailable_message=unavailable_msg,
        )


class CPRAttachmentDocumentView(ActiveCompanyRequiredMixin, View):
    """Stream private CPRDocument attachments (amendments, discharge terms) inline."""

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        cpr_id: int,
        doc_id: int,
    ) -> FileResponse:
        cpr = get_object_or_404(CPR, pk=cpr_id, company=self.company)
        doc = get_object_or_404(CPRDocument, pk=doc_id, cpr=cpr)
        return _stream_private_document(
            doc.document,
            download_stem=f"cpr-{cpr.cpr_number}-{doc.kind}-{doc.pk}",
            content_types=_ORDER_DOC_CONTENT_TYPES,
            missing_message="Este anexo não possui arquivo PDF.",
            unavailable_message="O arquivo deste anexo não está disponível no armazenamento.",
        )



class TradingCompanyListView(ActiveCompanyRequiredMixin, ListView):
    """List external Trading counterparties and their warehouses for the active company."""

    model = TradingCompany
    template_name = "barter/tradings_list.html"
    context_object_name = "tradings"

    def get_queryset(self):
        qs = (
            TradingCompany.objects.filter(company=self.company)
            .annotate(
                warehouses_count=Count("warehouses", distinct=True),
                contracts_count=Count("contracts", distinct=True),
            )
            .order_by("name", "pk")
        )
        q = (self.request.GET.get("q") or "").strip()
        if q:
            qs = qs.filter(
                Q(name__icontains=q)
                | Q(cnpj__icontains=q)
                | Q(warehouses__name__icontains=q)
                | Q(warehouses__city__icontains=q)
            ).distinct()
        return qs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        all_tradings = TradingCompany.objects.filter(company=self.company)
        ctx.update(
            {
                "q": self.request.GET.get("q", ""),
                "kpis": {
                    "count": all_tradings.count(),
                    "active_count": all_tradings.filter(is_active=True).count(),
                    "warehouses_count": TradingWarehouse.objects.filter(
                        company=self.company
                    ).count(),
                    "contracts_count": TradingContract.objects.filter(
                        company=self.company, trading_company__isnull=False
                    ).count(),
                },
            }
        )
        return ctx


class TradingCompanyCreateView(ActiveCompanyRequiredMixin, CreateView):
    """Create a new external Trading counterparty for the active company."""

    model = TradingCompany
    form_class = TradingCompanyForm
    template_name = "barter/trading_form.html"

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["company"] = self.company
        return kwargs

    def form_valid(self, form: TradingCompanyForm) -> HttpResponse:
        form.instance.company = self.company
        form.instance.created_by = self.request.user
        response = super().form_valid(form)
        messages.success(
            self.request,
            _("Trading cadastrada! Agora você pode adicionar os armazéns de entrega."),
        )
        return response

    def get_success_url(self) -> str:
        return reverse(
            "barter:trading_detail",
            kwargs={"company_id": self.company.pk, "trading_id": self.object.pk},
        )


class TradingCompanyUpdateView(ActiveCompanyRequiredMixin, UpdateView):
    """Edit an existing Trading counterparty."""

    model = TradingCompany
    form_class = TradingCompanyForm
    template_name = "barter/trading_form.html"
    pk_url_kwarg = "trading_id"

    def get_queryset(self):
        return TradingCompany.objects.filter(company=self.company)

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["company"] = self.company
        return kwargs

    def form_valid(self, form: TradingCompanyForm) -> HttpResponse:
        response = super().form_valid(form)
        messages.success(self.request, _("Dados da Trading atualizados com sucesso."))
        return response

    def get_success_url(self) -> str:
        return reverse(
            "barter:trading_detail",
            kwargs={"company_id": self.company.pk, "trading_id": self.object.pk},
        )


class TradingCompanyDetailView(ActiveCompanyRequiredMixin, DetailView):
    """Inspect a Trading counterparty, manage its warehouses, and list linked contracts."""

    model = TradingCompany
    template_name = "barter/trading_detail.html"
    context_object_name = "trading"
    pk_url_kwarg = "trading_id"

    def get_queryset(self):
        return (
            TradingCompany.objects.filter(company=self.company)
            .select_related("created_by")
            .prefetch_related("warehouses", "contracts__participant")
        )

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        self.object = self.get_object()
        action = request.POST.get("action")

        if action == "create_warehouse":
            wh_form = TradingWarehouseForm(request.POST, trading_company=self.object)
            if wh_form.is_valid():
                wh_form.instance.company = self.company
                wh_form.instance.trading_company = self.object
                wh_form.instance.created_by = request.user
                wh_form.save()
                messages.success(request, _("Armazém cadastrado com sucesso."))
                return redirect(
                    "barter:trading_detail",
                    company_id=self.company.pk,
                    trading_id=self.object.pk,
                )
            return self.render_to_response(self.get_context_data(warehouse_form=wh_form))

        if action == "update_warehouse":
            wh = get_object_or_404(
                TradingWarehouse,
                pk=request.POST.get("warehouse_id"),
                trading_company=self.object,
                company=self.company,
            )
            wh_form = TradingWarehouseForm(
                request.POST,
                instance=wh,
                trading_company=self.object,
            )
            if wh_form.is_valid():
                wh_form.save()
                messages.success(request, _("Armazém atualizado com sucesso."))
                return redirect(
                    "barter:trading_detail",
                    company_id=self.company.pk,
                    trading_id=self.object.pk,
                )
            return self.render_to_response(
                self.get_context_data(warehouse_form=wh_form, editing_warehouse=wh)
            )

        if action == "toggle_warehouse":
            wh = get_object_or_404(
                TradingWarehouse,
                pk=request.POST.get("warehouse_id"),
                trading_company=self.object,
                company=self.company,
            )
            wh.is_active = not wh.is_active
            wh.save()
            messages.success(
                request,
                _("Armazém ativado.") if wh.is_active else _("Armazém inativado."),
            )
            return redirect(
                "barter:trading_detail",
                company_id=self.company.pk,
                trading_id=self.object.pk,
            )

        return redirect(
            "barter:trading_detail",
            company_id=self.company.pk,
            trading_id=self.object.pk,
        )

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        ctx["warehouse_form"] = kwargs.get(
            "warehouse_form"
        ) or TradingWarehouseForm(trading_company=self.object)
        ctx["editing_warehouse"] = kwargs.get("editing_warehouse")
        ctx["warehouses"] = self.object.warehouses.order_by("-is_active", "name", "city")
        ctx["contracts"] = self.object.contracts.select_related("participant", "warehouse").order_by("-created_at")
        return ctx


class TradingWarehouseUpdateView(ActiveCompanyRequiredMixin, UpdateView):
    """Edit one warehouse belonging to a TradingCompany."""

    model = TradingWarehouse
    form_class = TradingWarehouseForm
    template_name = "barter/warehouse_form.html"
    context_object_name = "warehouse"
    pk_url_kwarg = "warehouse_id"

    def get_queryset(self):
        return TradingWarehouse.objects.filter(
            company=self.company,
            trading_company_id=self.kwargs["trading_id"],
        ).select_related("trading_company")

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["trading_company"] = self.object.trading_company
        return kwargs

    def form_valid(self, form: TradingWarehouseForm) -> HttpResponse:
        response = super().form_valid(form)
        messages.success(self.request, _("Armazém atualizado com sucesso."))
        return response

    def get_success_url(self) -> str:
        return reverse(
            "barter:trading_detail",
            kwargs={
                "company_id": self.company.pk,
                "trading_id": self.object.trading_company_id,
            },
        )


class TradingQuickCreateView(ActiveCompanyRequiredMixin, View):
    """AJAX endpoint for quick-creating a TradingCompany directly from the contract form."""

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> JsonResponse:
        form = TradingCompanyForm(
            {
                "name": request.POST.get("name", ""),
                "cnpj": request.POST.get("cnpj", ""),
                "is_active": True,
            },
            company=self.company,
        )
        if not form.is_valid():
            return JsonResponse({"ok": False, "errors": form.errors}, status=400)
        form.instance.company = self.company
        form.instance.created_by = request.user
        trading = form.save()
        return JsonResponse(
            {
                "ok": True,
                "trading": {
                    "id": trading.pk,
                    "name": trading.name,
                    "cnpj": trading.cnpj,
                    "formatted_cnpj": trading.formatted_cnpj,
                    "label": str(trading),
                },
            },
            status=201,
        )


class ThirdPartyCreditorQuickCreateView(ActiveCompanyRequiredMixin, View):
    """AJAX endpoint for quick-creating a ThirdPartyCreditor from the CPR form modal."""

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> JsonResponse:
        form = ThirdPartyCreditorForm(
            {
                "category": request.POST.get("category", ""),
                "trading_company": request.POST.get("trading_company", "") or None,
                "name": request.POST.get("name", ""),
                "document": request.POST.get("document", ""),
                "phone": request.POST.get("phone", ""),
                "email": request.POST.get("email", ""),
                "notes": request.POST.get("notes", ""),
            },
            company=self.company,
            created_by=request.user,
        )
        if not form.is_valid():
            return JsonResponse({"ok": False, "errors": form.errors}, status=400)
        try:
            creditor = create_or_reuse_third_party_creditor(
                company=self.company,
                created_by=request.user,
                category=form.cleaned_data["category"],
                trading_company=form.cleaned_data.get("trading_company"),
                name=form.cleaned_data.get("name", ""),
                document=form.cleaned_data.get("document", ""),
                phone=form.cleaned_data.get("phone", ""),
                email=form.cleaned_data.get("email", ""),
                notes=form.cleaned_data.get("notes", ""),
            )
        except ValidationError as exc:
            errors = exc.message_dict if hasattr(exc, "message_dict") else {"__all__": exc.messages}
            return JsonResponse({"ok": False, "errors": errors}, status=400)
        return JsonResponse(
            {
                "ok": True,
                "creditor": {
                    "id": creditor.pk,
                    "name": creditor.name,
                    "document": creditor.formatted_document,
                    "category_label": creditor.get_category_display(),
                    "label": f"{creditor.name} — {creditor.formatted_document} ({creditor.get_category_display()})",
                },
            },
            status=201,
        )


class WarehouseQuickCreateView(ActiveCompanyRequiredMixin, View):
    """AJAX endpoint for quick-creating a TradingWarehouse directly from the contract form."""

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> JsonResponse:
        trading = TradingCompany.objects.filter(
            pk=request.POST.get("trading_company_id"),
            company=self.company,
            is_active=True,
        ).first()
        if trading is None:
            return JsonResponse(
                {"ok": False, "errors": {"trading_company": [_("Selecione uma trading válida.")]}},
                status=400,
            )
        form = TradingWarehouseForm(
            {
                "name": request.POST.get("name", ""),
                "city": request.POST.get("city", ""),
                "state": request.POST.get("state", ""),
                "cda_code": request.POST.get("cda_code", ""),
                "branch_cnpj": request.POST.get("branch_cnpj", ""),
                "state_registration": request.POST.get("state_registration", ""),
                "address": request.POST.get("address", ""),
                "latitude": request.POST.get("latitude") or None,
                "longitude": request.POST.get("longitude") or None,
                "contact_name": request.POST.get("contact_name", ""),
                "contact_phone": request.POST.get("contact_phone", ""),
                "contact_email": request.POST.get("contact_email", ""),
                "is_active": True,
            },
            trading_company=trading,
        )
        if not form.is_valid():
            return JsonResponse({"ok": False, "errors": form.errors}, status=400)
        form.instance.company = self.company
        form.instance.trading_company = trading
        form.instance.created_by = request.user
        wh = form.save()
        return JsonResponse(
            {
                "ok": True,
                "warehouse": {
                    "id": wh.pk,
                    "trading_id": wh.trading_company_id,
                    "name": wh.name,
                    "display_location": wh.display_location,
                    "city": wh.city,
                    "state": wh.state,
                },
            },
            status=201,
        )
