"""Company-scoped views for BarterOrder CRUD, documents, and NF-e invoice attachments."""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

from django.contrib import messages
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db.models import Q, Sum
from django.http import FileResponse, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.generic import CreateView, DetailView, ListView, UpdateView, View
from httpx import RequestError
from openrouter.errors import OpenRouterError
from pydantic import ValidationError as OCRValidationError

from barter.forms import BarterOrderForm, BarterOrderInvoiceForm
from barter.models import BarterOrder, BarterOrderInvoice, Currency, kg_to_bags
from barter.services import (
    cancel_barter_order,
    delete_barter_order_invoice,
    get_barter_order_cancel_block_reason,
    get_barter_order_invoice_add_block_reason,
    get_barter_order_invoice_delete_block_reason,
    link_receipt_to_barter_order,
    start_barter_order_invoice_extraction,
)
from integrations.ocr_queue import OCRExtractionJob
from barter.views.common import (
    DELIVERY_DOC_CONTENT_TYPES,
    ORDER_DOC_CONTENT_TYPES,
    BarterPermissionMixin,
    pct,
    stream_private_document,
)
from companies.rules.company_access import ActiveCompanyRequiredMixin
from companies.rules.permissions import (
    has_module_permission,
    require_module_permission,
    visible_queryset_for_membership,
)
from companies.services.ownership import resolve_form_responsible_user
from geomonitoring.models import FarmProperty
from geomonitoring.rules import visible_farms_for_user
from receipts.models import Receipt

logger = logging.getLogger(__name__)


class BarterOrderListView(BarterPermissionMixin, ListView):
    """List commercial barter orders with physical vs. financial KPIs."""

    model = BarterOrder
    template_name = "barter/orders_list.html"
    context_object_name = "orders"
    barter_permission_flag = "can_manage_orders"

    def get_queryset(self):
        qs = visible_queryset_for_membership(
            BarterOrder.objects.filter(company=self.company),
            self.membership,
        )
        qs = (
            qs.select_related("participant", "unit", "farm_property", "delivery_unit")
            .annotate(invoiced_total=Sum("invoices__invoice_value"))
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
        scoped_orders = visible_queryset_for_membership(
            BarterOrder.objects.filter(company=self.company),
            self.membership,
        )
        all_orders = scoped_orders.exclude(status=BarterOrder.Status.CANCELED)
        agg = all_orders.aggregate(
            total_locked_kg=Sum("locked_kg"),
            total_physical_kg=Sum("delivered_physical_kg"),
            total_brl=Sum("package_value", filter=Q(currency=Currency.BRL)),
            total_usd=Sum("package_value", filter=Q(currency=Currency.USD)),
        )
        invoice_agg = (
            BarterOrderInvoice.objects.filter(barter_order__in=all_orders)
            .aggregate(
                invoiced_brl=Sum(
                    "invoice_value",
                    filter=Q(barter_order__currency=Currency.BRL),
                ),
                invoiced_usd=Sum(
                    "invoice_value",
                    filter=Q(barter_order__currency=Currency.USD),
                ),
            )
        )
        locked_kg = agg["total_locked_kg"] or 0
        physical_kg = agg["total_physical_kg"] or 0
        total_brl = agg["total_brl"] or Decimal("0.00")
        total_usd = agg["total_usd"] or Decimal("0.00")
        invoiced_brl = invoice_agg["invoiced_brl"] or Decimal("0.00")
        invoiced_usd = invoice_agg["invoiced_usd"] or Decimal("0.00")
        invoiced_pct = (
            pct(invoiced_brl, total_brl)
            if total_brl > 0
            else pct(invoiced_usd, total_usd)
        )
        defaulted_count = all_orders.filter(status=BarterOrder.Status.DEFAULTED).count()

        orders = list(ctx["orders"])
        for order in orders:
            order.invoiced_value = order.invoiced_total or Decimal("0.00")
            order.invoiced_pct = pct(order.invoiced_value, order.package_value)
            # "Pago" in the listing is measured in physically delivered grains.
            order.physical_pct = pct(order.delivered_physical_kg, order.locked_kg)

        ctx.update(
            {
                "orders": orders,
                "can_manage_orders": self.has_barter_permission(),
                "status_choices": BarterOrder.Status.choices,
                "mode_choices": BarterOrder.DeliveryMode.choices,
                "crop_years": list(
                    scoped_orders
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
                    "physical_pct": pct(physical_kg, locked_kg),
                    "invoiced_brl": invoiced_brl,
                    "invoiced_usd": invoiced_usd,
                    "invoiced_pct": invoiced_pct,
                    "total_brl": total_brl,
                    "total_usd": total_usd,
                    "defaulted_count": defaulted_count,
                },
            }
        )
        return ctx


class _BarterOrderFormMixin(BarterPermissionMixin):
    """Shared form wiring and company-scoped farm context for BarterOrder create/update views."""

    model = BarterOrder
    form_class = BarterOrderForm
    template_name = "barter/order_form.html"
    barter_permission_flag = "can_manage_orders"
    require_write_permission = True

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["company"] = self.company
        kwargs["membership"] = self.membership
        return kwargs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        farms = list(
            visible_farms_for_user(self.request.user, company=self.company)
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
        form.instance.responsible_user = resolve_form_responsible_user(
            company=self.company,
            actor=self.request.user,
            form=form,
            raw_post_value=self.request.POST.get("responsible_user"),
        )
        response = super().form_valid(form)
        messages.success(self.request, _("Pedido em barter cadastrado com sucesso."))
        return response


class BarterOrderUpdateView(_BarterOrderFormMixin, UpdateView):
    """Update an existing BarterOrder while locking commercial fields after movements."""

    pk_url_kwarg = "order_id"

    def get_queryset(self):
        return visible_queryset_for_membership(
            BarterOrder.objects.filter(company=self.company),
            self.membership,
        )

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
        previous_owner = self.get_object().responsible_user
        form.instance.responsible_user = resolve_form_responsible_user(
            company=self.company,
            actor=self.request.user,
            form=form,
            raw_post_value=self.request.POST.get("responsible_user"),
            current_user=previous_owner,
        )
        response = super().form_valid(form)
        messages.success(self.request, _("Pedido em barter atualizado com sucesso."))
        return response


class BarterOrderDetailView(BarterPermissionMixin, DetailView):
    """Inspect a BarterOrder, linked contracts, CPRs, and own-unit deliveries."""

    model = BarterOrder
    template_name = "barter/order_detail.html"
    context_object_name = "order"
    pk_url_kwarg = "order_id"
    barter_permission_flag = "can_manage_orders"

    def get_queryset(self):
        return (
            visible_queryset_for_membership(
                BarterOrder.objects.filter(company=self.company),
                self.membership,
            )
            .select_related(
                "participant",
                "unit",
                "farm_property",
                "delivery_unit",
                "created_by",
                "responsible_user",
                "responsible_user__profile",
            )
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
        require_module_permission(request.user, self.company.pk, "can_manage_orders")
        self.object = self.get_object()
        action = request.POST.get("action")
        if action == "link_receipt":
            receipt_id = request.POST.get("receipt_id")
            if not receipt_id:
                messages.error(request, _("Selecione um recebimento para vincular."))
            else:
                receipt = get_object_or_404(
                    visible_queryset_for_membership(
                        Receipt.objects.filter(company=self.company),
                        self.membership,
                    ),
                    pk=receipt_id,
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
            add_block_reason = get_barter_order_invoice_add_block_reason(self.object)
            if add_block_reason:
                messages.error(request, add_block_reason)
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
            try:
                delete_barter_order_invoice(
                    order=self.object,
                    invoice_id=request.POST.get("invoice_id"),
                )
                messages.success(request, _("Nota fiscal removida do pedido."))
            except ValidationError as exc:
                messages.error(request, "; ".join(exc.messages))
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
                .exclude(status__in=(Receipt.Status.DRAFT, Receipt.Status.CANCELLED))
                .select_related("weighing_ticket")
                .order_by("-created_at")
            )
        add_invoice_block_reason = get_barter_order_invoice_add_block_reason(order)
        delete_invoice_block_reason = get_barter_order_invoice_delete_block_reason(order)
        invoiced_total_value = sum(
            ((inv.invoice_value or Decimal("0.00")) for inv in order.invoices.all()),
            Decimal("0.00"),
        )
        can_manage_orders = self.has_barter_permission()
        ctx.update(
            {
                "can_manage_orders": can_manage_orders,
                "physical_pct": pct(order.delivered_physical_kg, order.locked_kg),
                "invoiced_total_value": invoiced_total_value,
                "invoiced_pct": pct(invoiced_total_value, order.package_value),
                "available_receipts": available_receipts,
                "can_add_invoices": can_manage_orders and add_invoice_block_reason is None,
                "add_invoice_block_reason": add_invoice_block_reason,
                "can_delete_invoices": can_manage_orders and delete_invoice_block_reason is None,
                "delete_invoice_block_reason": delete_invoice_block_reason,
                "cancel_block_reason": get_barter_order_cancel_block_reason(order),
                "can_edit_order": can_manage_orders
                and order.status
                not in (BarterOrder.Status.CANCELED, BarterOrder.Status.SETTLED),
            }
        )
        return ctx


class BarterOrderCancelView(BarterPermissionMixin, View):
    """Cancel an open BarterOrder while preserving its historical record."""

    http_method_names = ["post"]
    barter_permission_flag = "can_manage_orders"
    require_write_permission = True

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        order_id: int,
    ) -> HttpResponse:
        order = get_object_or_404(
            visible_queryset_for_membership(
                BarterOrder.objects.filter(company=self.company),
                self.membership,
            ),
            pk=order_id,
        )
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
        order = get_object_or_404(
            visible_queryset_for_membership(
                BarterOrder.objects.filter(company=self.company),
                self.membership,
            ),
            pk=order_id,
        )
        return stream_private_document(
            order.order_document,
            download_stem=f"pedido-{order.order_number or order.pk}",
            content_types=ORDER_DOC_CONTENT_TYPES,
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
        visible_orders = visible_queryset_for_membership(
            BarterOrder.objects.filter(company=self.company),
            self.membership,
        )
        invoice = get_object_or_404(
            BarterOrderInvoice,
            pk=invoice_id,
            barter_order_id=order_id,
            barter_order__in=visible_orders,
        )
        return stream_private_document(
            invoice.document,
            download_stem=f"nfe-{invoice.invoice_number}",
            content_types=DELIVERY_DOC_CONTENT_TYPES,
            missing_message="Esta nota fiscal não possui arquivo anexado.",
            unavailable_message="O arquivo desta nota fiscal não está disponível no armazenamento.",
        )


class BarterOrderInvoiceOCRView(BarterPermissionMixin, View):
    """Extract NF-e fields from a PDF, image (OpenRouter OCR), or XML for a BarterOrder."""

    http_method_names = ["post"]
    barter_permission_flag = "can_manage_orders"
    require_write_permission = True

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

        get_object_or_404(
            visible_queryset_for_membership(
                BarterOrder.objects.filter(company=self.company),
                self.membership,
            ),
            pk=order_id,
        )
        uploaded = request.FILES.get("document")
        if uploaded is None:
            return JsonResponse(
                {"error": _("Envie um arquivo no campo document.")},
                status=400,
            )

        try:
            result = start_barter_order_invoice_extraction(
                uploaded,
                user_id=request.user.pk,
                company_id=self.company.pk,
            )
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
            logger.warning(
                "Barter invoice OCR failed (%s): %s", type(error).__name__, error
            )
            return JsonResponse(
                {"error": _("Não foi possível extrair os dados da nota fiscal.")},
                status=502,
            )

        if isinstance(result, OCRExtractionJob):
            return JsonResponse(
                {
                    "status": "pending",
                    "task_id": result.task_id,
                    "status_url": result.status_url,
                },
                status=202,
            )

        return JsonResponse(result)
