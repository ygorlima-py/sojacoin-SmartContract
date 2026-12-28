"""Company-scoped views for CPR guarantees, creditors quick-create, and PDF documents."""

from __future__ import annotations

from typing import Any

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import FileResponse, Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.generic import CreateView, DetailView, ListView, UpdateView, View

from barter.forms import CPRDocumentForm, CPRForm, ThirdPartyCreditorForm
from barter.models import (
    CPR,
    CPRDocument,
    ThirdPartyCreditor,
    TradingCompany,
    TradingWarehouse,
)
from barter.services import (
    add_cpr_document,
    build_cpr_order_metadata_map,
    cancel_cpr,
    create_or_reuse_third_party_creditor,
    delete_cpr_document,
    filter_company_cprs,
    get_cpr_cancel_block_reason,
    get_cpr_edit_block_reason,
    get_cpr_initial_contract,
    get_cpr_initial_order,
    get_cpr_list_kpis,
)
from barter.views.common import (
    ORDER_DOC_CONTENT_TYPES,
    BarterPermissionMixin,
    attach_validation_errors,
    pct,
    stream_private_document,
)
from companies.models import Unit
from companies.rules.company_access import ActiveCompanyRequiredMixin
from companies.rules.permissions import (
    require_module_permission,
    visible_participants_for_membership,
    visible_queryset_for_membership,
)
from companies.services.ownership import resolve_form_responsible_user
from participants.models import Participant


class CPRListView(BarterPermissionMixin, ListView):
    """List CPR guarantees with priority, registry alert, and settlement progress."""

    model = CPR
    template_name = "barter/cprs_list.html"
    context_object_name = "cprs"
    barter_permission_flag = "can_manage_cprs"

    def get_queryset(self):
        return filter_company_cprs(
            self.company,
            membership=self.membership,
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
            cpr.settled_pct = pct(cpr.settled_kg, cpr.initial_kg)

        summary = get_cpr_list_kpis(self.company, membership=self.membership)
        ctx.update(
            {
                "cprs": cprs,
                "can_manage_cprs": self.has_barter_permission(),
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


class _CPRFormMixin(BarterPermissionMixin):
    """Shared form wiring and inheritance metadata for CPR create/update views."""

    model = CPR
    form_class = CPRForm
    template_name = "barter/cpr_form.html"
    barter_permission_flag = "can_manage_cprs"
    require_write_permission = True

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["company"] = self.company
        kwargs["membership"] = self.membership
        if getattr(self, "object", None) is None:
            kwargs["initial_order"] = get_cpr_initial_order(
                self.company,
                self.request.GET.get("order") or self.request.POST.get("order"),
                membership=self.membership,
            )
            kwargs["initial_contract"] = get_cpr_initial_contract(
                self.company,
                self.request.GET.get("contract") or self.request.POST.get("contract"),
                membership=self.membership,
            )
        return kwargs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        ctx["order_metadata_map"] = build_cpr_order_metadata_map(
            self.company,
            membership=self.membership,
        )
        participants = list(
            visible_participants_for_membership(self.membership).only("id", "name", "document")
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
        form.instance.responsible_user = resolve_form_responsible_user(
            company=self.company,
            actor=self.request.user,
            form=form,
            raw_post_value=self.request.POST.get("responsible_user"),
        )
        response = super().form_valid(form)
        messages.success(self.request, _("CPR cadastrada com sucesso."))
        return response


class CPRUpdateView(_CPRFormMixin, UpdateView):
    """Update an open CPR (status progression, registration details, endorsement, PDFs)."""

    pk_url_kwarg = "cpr_id"

    def get_queryset(self):
        return visible_queryset_for_membership(
            CPR.objects.filter(company=self.company),
            self.membership,
        )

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
        previous_owner = self.get_object().responsible_user
        form.instance.responsible_user = resolve_form_responsible_user(
            company=self.company,
            actor=self.request.user,
            form=form,
            raw_post_value=self.request.POST.get("responsible_user"),
            current_user=previous_owner,
        )
        response = super().form_valid(form)
        messages.success(self.request, _("CPR atualizada com sucesso."))
        return response


class CPRDetailView(BarterPermissionMixin, DetailView):
    """Inspect a CPR guarantee, manage amendments/discharge PDFs, and view settlements."""

    model = CPR
    template_name = "barter/cpr_detail.html"
    context_object_name = "cpr"
    pk_url_kwarg = "cpr_id"
    barter_permission_flag = "can_manage_cprs"

    def get_queryset(self):
        return (
            visible_queryset_for_membership(
                CPR.objects.filter(company=self.company),
                self.membership,
            )
            .select_related(
                "participant",
                "unit",
                "delivery_unit",
                "delivery_warehouse__trading_company",
                "created_by",
                "responsible_user",
                "responsible_user__profile",
            )
            .prefetch_related(
                "orders",
                "documents__created_by",
                "settlement_allocations__settlement__trading_contract",
            )
        )

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        require_module_permission(request.user, self.company.pk, "can_manage_cprs")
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
            attach_validation_errors(doc_form, exc)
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
        can_manage_cprs = self.has_barter_permission()
        ctx["can_manage_cprs"] = can_manage_cprs
        ctx["settled_pct"] = pct(cpr.settled_kg, cpr.initial_kg)
        ctx["document_form"] = kwargs.get("document_form") or CPRDocumentForm()
        ctx["can_edit_cpr"] = (
            can_manage_cprs and get_cpr_edit_block_reason(cpr) is None
        )
        ctx["cancel_block_reason"] = get_cpr_cancel_block_reason(cpr)
        return ctx


class CPRCancelView(BarterPermissionMixin, View):
    """Cancel an un-settled CPR while preserving its historical record."""

    http_method_names = ["post"]
    barter_permission_flag = "can_manage_cprs"
    require_write_permission = True

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        cpr_id: int,
    ) -> HttpResponse:
        cpr = get_object_or_404(
            visible_queryset_for_membership(
                CPR.objects.filter(company=self.company),
                self.membership,
            ),
            pk=cpr_id,
        )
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
        cpr = get_object_or_404(
            visible_queryset_for_membership(
                CPR.objects.filter(company=self.company),
                self.membership,
            ),
            pk=cpr_id,
        )
        field_name, suffix, missing_msg, unavailable_msg = spec
        return stream_private_document(
            getattr(cpr, field_name),
            download_stem=f"cpr-{cpr.cpr_number}-{suffix}",
            content_types=ORDER_DOC_CONTENT_TYPES,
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
        cpr = get_object_or_404(
            visible_queryset_for_membership(
                CPR.objects.filter(company=self.company),
                self.membership,
            ),
            pk=cpr_id,
        )
        doc = get_object_or_404(CPRDocument, pk=doc_id, cpr=cpr)
        return stream_private_document(
            doc.document,
            download_stem=f"cpr-{cpr.cpr_number}-{doc.kind}-{doc.pk}",
            content_types=ORDER_DOC_CONTENT_TYPES,
            missing_message="Este anexo não possui arquivo PDF.",
            unavailable_message="O arquivo deste anexo não está disponível no armazenamento.",
        )


class ThirdPartyCreditorQuickCreateView(BarterPermissionMixin, View):
    """AJAX endpoint for quick-creating a ThirdPartyCreditor from the CPR form modal."""

    barter_permission_flag = "can_manage_cprs"
    require_write_permission = True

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
