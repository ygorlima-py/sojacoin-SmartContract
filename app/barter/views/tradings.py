"""Company-scoped views for TradingCompany, TradingWarehouse CRUD, and quick-create AJAX."""

from __future__ import annotations

from typing import Any

from django.contrib import messages
from django.db.models import Count, Q
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.generic import CreateView, DetailView, ListView, UpdateView, View

from barter.forms import TradingCompanyForm, TradingWarehouseForm
from barter.models import TradingCompany, TradingContract, TradingWarehouse
from barter.views.common import BarterPermissionMixin
from companies.rules.permissions import (
    require_module_permission,
    visible_queryset_for_membership,
)


class TradingCompanyListView(BarterPermissionMixin, ListView):
    """List external Trading counterparties and their warehouses for the active company."""

    model = TradingCompany
    template_name = "barter/tradings_list.html"
    context_object_name = "tradings"
    barter_permission_flag = "can_manage_contracts"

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
                "can_manage_contracts": self.has_barter_permission(),
                "q": self.request.GET.get("q", ""),
                "kpis": {
                    "count": all_tradings.count(),
                    "active_count": all_tradings.filter(is_active=True).count(),
                    "warehouses_count": TradingWarehouse.objects.filter(
                        company=self.company
                    ).count(),
                    "contracts_count": visible_queryset_for_membership(
                        TradingContract.objects.filter(
                            company=self.company, trading_company__isnull=False
                        ),
                        self.membership,
                    ).count(),
                },
            }
        )
        return ctx


class TradingCompanyCreateView(BarterPermissionMixin, CreateView):
    """Create a new external Trading counterparty for the active company."""

    model = TradingCompany
    form_class = TradingCompanyForm
    template_name = "barter/trading_form.html"
    barter_permission_flag = "can_manage_contracts"
    require_write_permission = True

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


class TradingCompanyUpdateView(BarterPermissionMixin, UpdateView):
    """Edit an existing Trading counterparty."""

    model = TradingCompany
    form_class = TradingCompanyForm
    template_name = "barter/trading_form.html"
    pk_url_kwarg = "trading_id"
    barter_permission_flag = "can_manage_contracts"
    require_write_permission = True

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


class TradingCompanyDetailView(BarterPermissionMixin, DetailView):
    """Inspect a Trading counterparty, manage its warehouses, and list linked contracts."""

    model = TradingCompany
    template_name = "barter/trading_detail.html"
    context_object_name = "trading"
    pk_url_kwarg = "trading_id"
    barter_permission_flag = "can_manage_contracts"

    def get_queryset(self):
        return (
            TradingCompany.objects.filter(company=self.company)
            .select_related("created_by")
            .prefetch_related("warehouses", "contracts__participant")
        )

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        require_module_permission(request.user, self.company.pk, "can_manage_contracts")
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
        ctx["can_manage_contracts"] = self.has_barter_permission()
        ctx["warehouse_form"] = kwargs.get(
            "warehouse_form"
        ) or TradingWarehouseForm(trading_company=self.object)
        ctx["editing_warehouse"] = kwargs.get("editing_warehouse")
        ctx["warehouses"] = self.object.warehouses.order_by("-is_active", "name", "city")
        ctx["contracts"] = visible_queryset_for_membership(
            self.object.contracts.select_related("participant", "warehouse"),
            self.membership,
        ).order_by("-created_at")
        return ctx


class TradingWarehouseUpdateView(BarterPermissionMixin, UpdateView):
    """Edit one warehouse belonging to a TradingCompany."""

    model = TradingWarehouse
    form_class = TradingWarehouseForm
    template_name = "barter/warehouse_form.html"
    context_object_name = "warehouse"
    pk_url_kwarg = "warehouse_id"
    barter_permission_flag = "can_manage_contracts"
    require_write_permission = True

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


class TradingQuickCreateView(BarterPermissionMixin, View):
    """AJAX endpoint for quick-creating a TradingCompany directly from the contract form."""

    barter_permission_flag = "can_manage_contracts"
    require_write_permission = True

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


class WarehouseQuickCreateView(BarterPermissionMixin, View):
    """AJAX endpoint for quick-creating a TradingWarehouse directly from the contract form."""

    barter_permission_flag = "can_manage_contracts"
    require_write_permission = True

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
