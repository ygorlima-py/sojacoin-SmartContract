"""Company-scoped views for TradingContract CRUD, allocations, and grain-desk hub."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Count, Q, Sum
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.generic import CreateView, DetailView, ListView, UpdateView, View

from barter.forms import (
    TradingContractAllocationForm,
    TradingContractForm,
    TradingDeliveryForm,
    TradingSettlementForm,
    TradingWarehouseForm,
)
from barter.models import (
    Currency,
    TradingCompany,
    TradingContract,
    TradingContractAllocation,
    TradingSettlement,
    TradingWarehouse,
    kg_to_bags,
)
from barter.services import (
    cancel_trading_contract,
    delete_trading_contract_allocation,
    get_trading_contract_cancel_block_reason,
    record_trading_delivery,
    record_trading_settlement,
    sync_trading_contract_status,
)
from barter.views.common import (
    BarterPermissionMixin,
    attach_validation_errors,
    is_htmx_request,
    pct,
)
from companies.rules.company_access import ActiveCompanyRequiredMixin
from companies.rules.permissions import (
    has_module_permission,
    require_module_permission,
    visible_participants_for_membership,
    visible_queryset_for_membership,
)
from companies.services.ownership import resolve_form_responsible_user
from geomonitoring.models import (
    ComplianceCheck,
    FarmProperty,
    FieldPlot,
    PlotLandUseHistory,
)
from geomonitoring.rules import visible_farms_for_user
from participants.models import Participant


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


class TradingContractListView(BarterPermissionMixin, ListView):
    """List external Trading contracts (CCV + assignment)."""

    model = TradingContract
    template_name = "barter/contracts_list.html"
    context_object_name = "contracts"
    barter_permission_flag = "can_manage_contracts"

    def get_queryset(self):
        qs = (
            visible_queryset_for_membership(
                TradingContract.objects.filter(company=self.company),
                self.membership,
            )
            .select_related("participant", "unit")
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
        scoped_contracts = visible_queryset_for_membership(
            TradingContract.objects.filter(company=self.company),
            self.membership,
        )
        all_contracts = scoped_contracts.exclude(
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
                trading_contract__in=scoped_contracts
            ).aggregate(total=Sum("net_received_brl"))["total"]
            or Decimal("0.00")
        )

        contracts = list(ctx["contracts"])
        for contract in contracts:
            contract.physical_pct = pct(
                contract.delivered_physical_kg, contract.assigned_to_revenda_kg
            )
            contract.financial_pct = pct(
                contract.settled_financial_kg, contract.assigned_to_revenda_kg
            )

        ctx.update(
            {
                "contracts": contracts,
                "can_manage_contracts": self.has_barter_permission(),
                "status_choices": TradingContract.Status.choices,
                "crop_years": list(
                    scoped_contracts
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


class _TradingContractFormMixin(BarterPermissionMixin):
    """Shared form and context wiring for creating and updating TradingContracts."""

    model = TradingContract
    form_class = TradingContractForm
    template_name = "barter/contract_form.html"
    barter_permission_flag = "can_manage_contracts"
    require_write_permission = True

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["company"] = self.company
        kwargs["membership"] = self.membership
        return kwargs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        ctx["company_farms"] = (
            visible_farms_for_user(self.request.user, company=self.company)
            .select_related("participant")
            .order_by("name")
        )
        ctx["company_participants"] = visible_participants_for_membership(
            self.membership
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
        form.instance.responsible_user = resolve_form_responsible_user(
            company=self.company,
            actor=self.request.user,
            form=form,
            raw_post_value=self.request.POST.get("responsible_user"),
        )
        response = super().form_valid(form)
        messages.success(self.request, _("Contrato na Trading cadastrado com sucesso."))
        return response


class TradingContractUpdateView(_TradingContractFormMixin, UpdateView):
    """Update an existing TradingContract while guarding settled or canceled contracts."""

    pk_url_kwarg = "contract_id"

    def get_queryset(self):
        return visible_queryset_for_membership(
            TradingContract.objects.filter(company=self.company),
            self.membership,
        )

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
        previous_owner = self.get_object().responsible_user
        form.instance.responsible_user = resolve_form_responsible_user(
            company=self.company,
            actor=self.request.user,
            form=form,
            raw_post_value=self.request.POST.get("responsible_user"),
            current_user=previous_owner,
        )
        response = super().form_valid(form)
        sync_trading_contract_status(contract=self.object)
        messages.success(self.request, _("Contrato na Trading atualizado com sucesso."))
        return response


class TradingContractCancelView(BarterPermissionMixin, View):
    """Cancel an open TradingContract while preserving its historical record."""

    http_method_names = ["post"]
    barter_permission_flag = "can_manage_contracts"
    require_write_permission = True

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
    ) -> HttpResponse:
        contract = get_object_or_404(
            visible_queryset_for_membership(
                TradingContract.objects.filter(company=self.company),
                self.membership,
            ),
            pk=contract_id,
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


class TradingContractDetailView(BarterPermissionMixin, DetailView):
    """Grain-desk command center for one TradingContract (allocations, romaneios, NF-e, settlements)."""

    model = TradingContract
    template_name = "barter/contract_detail.html"
    context_object_name = "contract"
    pk_url_kwarg = "contract_id"
    barter_permission_flag = "can_manage_contracts"

    def get_queryset(self):
        return (
            visible_queryset_for_membership(
                TradingContract.objects.filter(company=self.company),
                self.membership,
            )
            .select_related(
                "company",
                "unit",
                "participant",
                "trading_company",
                "warehouse",
                "created_by",
                "responsible_user",
                "responsible_user__profile",
            )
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
        require_module_permission(
            request.user, self.company.pk, "can_manage_contracts"
        )
        self.object = self.get_object()
        action = request.POST.get("action")

        if action == "allocate_order":
            alloc_form = TradingContractAllocationForm(
                request.POST,
                trading_contract=self.object,
                membership=self.membership,
                auto_id="id_alloc_%s",
            )
            if alloc_form.is_valid():
                alloc_form.save()
                if is_htmx_request(request):
                    refreshed = self.get_object()
                    fresh_form = TradingContractAllocationForm(
                        trading_contract=refreshed,
                        membership=self.membership,
                        auto_id="id_alloc_%s",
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
            if is_htmx_request(request):
                return _render_contract_allocations_card(
                    request,
                    company=self.company,
                    contract=self.object,
                    alloc_form=alloc_form,
                )
            return self.render_to_response(self.get_context_data(alloc_form=alloc_form))

        if action == "record_delivery":
            delivery_form = TradingDeliveryForm(
                request.POST,
                request.FILES,
                trading_contract=self.object,
                membership=self.membership,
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
                    attach_validation_errors(delivery_form, exc)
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
                    attach_validation_errors(settlement_form, exc)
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
                trading_contract=contract,
                membership=self.membership,
                auto_id="id_alloc_%s",
            ),
        )
        ctx.setdefault(
            "delivery_form",
            TradingDeliveryForm(
                trading_contract=contract,
                membership=self.membership,
            ),
        )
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
        can_manage_contracts = self.has_barter_permission()
        ctx.update(
            {
                "can_manage_contracts": can_manage_contracts,
                "currency_mismatch_orders": currency_mismatch_orders,
                "origin_farms_summary": _build_origin_farms_summary(contract),
                "alloc_producers": ctx["alloc_form"].order_producers,
                "alloc_order_caps": ctx["alloc_form"].order_available_caps,
                "settlements_total_kg": settlements_total_kg,
                "settlements_total_bags": kg_to_bags(settlements_total_kg),
                "settlements_total_brl": settlements_total_brl,
                "cancel_block_reason": get_trading_contract_cancel_block_reason(contract),
                "can_edit_contract": can_manage_contracts
                and contract.status
                not in (
                    TradingContract.Status.CANCELED,
                    TradingContract.Status.SETTLED,
                ),
                "physical_pct": pct(
                    contract.delivered_physical_kg, contract.assigned_to_revenda_kg
                ),
                "financial_pct": pct(
                    contract.settled_financial_kg, contract.assigned_to_revenda_kg
                ),
            }
        )
        return ctx


class TradingContractAllocationDeleteView(BarterPermissionMixin, View):
    """Remove a BarterOrder allocation from a company-scoped TradingContract."""

    http_method_names = ["post"]
    barter_permission_flag = "can_manage_contracts"
    require_write_permission = True

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
        allocation_id: int,
    ) -> HttpResponse:
        contract = get_object_or_404(
            visible_queryset_for_membership(
                TradingContract.objects.filter(company=self.company),
                self.membership,
            ),
            pk=contract_id,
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

        if is_htmx_request(request):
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
