"""Company-scoped pages for creating and reviewing local load receipts."""

from __future__ import annotations

import logging
from base64 import b64encode
from datetime import datetime, timedelta
from typing import Any

from django.contrib import messages
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.db import IntegrityError
from django.db.models import QuerySet
from django.http import FileResponse, Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views import View
from django.views.generic import DetailView, FormView, ListView
from httpx import RequestError
from openrouter.errors import OpenRouterError
from pydantic import ValidationError as OCRValidationError
from web3.exceptions import Web3Exception

from accounts.rules.account_access import ActiveAccountRequiredMixin
from companies.models import CompanyMembership, Unit, UnitAccess
from companies.rules.company_access import CompanyAccessMixin
from companies.rules.permissions import (
    can_membership_see_record,
    effective_visibility_scope,
    has_module_permission,
    is_company_admin,
    visible_queryset_for_membership,
)
from companies.rules.role_access import (
    CompanyAction,
    require_company_action,
    require_issuance_access,
    require_receiving_access,
)
from integrations.ocr import OCRDocumentType, extract_document_fields

from .services.blockchain import (
    cancel_receipt_call,
    get_receipt_blockchain_context,
    mark_receipt_call_started,
    register_receipt_call_hash,
    reject_receipt_call,
)
from .services.cancellation import cancel_receipt_before_blockchain
from .services.confirmation import confirm_receipt_attempt
from .services.documents import read_valid_receipt_pdf, receipt_pdf_max_size
from .services.offchain import confirm_receipt_offchain
from .services.drafts import (
    DraftInvoiceData,
    DraftWeighingData,
    ReceiptDraftData,
    delete_receipt_draft,
    invoice_duplicate_warnings,
    save_receipt_draft,
)
from .forms import ReceiptCreateForm, ReceiptDraftForm
from .models import Receipt, ReceiptDocument, TaxInvoice, WeighingTicket
from .services.preparation import prepare_receipt_call
from .services.receipt_creation import save_complete_receipt


logger = logging.getLogger(__name__)


def _validation_error_json(error: ValidationError) -> JsonResponse:
    """Convert a domain validation error into a stable JSON response."""

    if hasattr(error, "message_dict"):
        details = [message for field_errors in error.message_dict.values() for message in field_errors]
    else:
        details = error.messages
    return JsonResponse({"error": " ".join(details)}, status=400)


def _serialize_receipt_draft(receipt: Receipt) -> dict[str, Any]:
    """Return editable draft data and private-document links without file bytes."""

    documents = {
        document.kind: {
            "id": document.pk,
            "filename": document.original_filename,
            "hash": document.file_hash,
            "size_bytes": document.size_bytes,
            "url": reverse(
                "receipts:document",
                kwargs={
                    "company_id": receipt.company_id,
                    "receipt_id": receipt.pk,
                    "document_id": document.pk,
                },
            ),
        }
        for document in receipt.documents.all()
    }
    weighing_data: dict[str, Any] | None = None
    try:
        ticket: WeighingTicket = receipt.weighing_ticket
    except WeighingTicket.DoesNotExist:
        pass

    else:
        weighing_data = {
            "gross_weight_kg": ticket.gross_weight_kg,
            "tare_weight_kg": ticket.tare_weight_kg,
            "net_weight_kg": ticket.net_weight_kg,
            "moisture_percent": str(ticket.moisture_percent),
            "moisture_deduction_kg": ticket.moisture_deduction_kg,
            "impurities_percent": str(ticket.impurities_percent),
            "impurities_deduction_kg": ticket.impurities_deduction_kg,
            "damaged_grain_percent": str(ticket.damaged_grain_percent),
            "damaged_grain_deduction_kg": ticket.damaged_grain_deduction_kg,
            "other_deductions_kg": ticket.other_deductions_kg,
            "weighed_at": ticket.weighed_at.isoformat(),
        }

    invoice_data: dict[str, Any] | None = None
    try:
        invoice: TaxInvoice = receipt.tax_invoice
    except TaxInvoice.DoesNotExist:
        pass
    else:
        invoice_data = {
            "access_key": invoice.access_key,
            "document": documents.get(ReceiptDocument.Kind.TAX_INVOICE),
        }

    return {
        "receipt_id": receipt.pk,
        "status": receipt.status,
        "participant": {"id": receipt.participant_id, "name": receipt.participant.name},
        "unit": {"id": receipt.unit_id, "name": receipt.unit.name},
        "crop_year": receipt.crop_year,
        "weighing": weighing_data,
        "invoice": invoice_data,
        "documents": {
            "weighing_ticket": documents.get(ReceiptDocument.Kind.WEIGHING_TICKET),
            "classification_report": documents.get(
                ReceiptDocument.Kind.CLASSIFICATION_REPORT
            ),
            "tax_invoice": documents.get(ReceiptDocument.Kind.TAX_INVOICE),
        },
        "created_at": receipt.created_at.isoformat(),
        "updated_at": receipt.updated_at.isoformat(),
    }


class ReceivingCompanyAccessMixin(CompanyAccessMixin):
    """Require an active receiving role before showing any company receipt page."""

    receiving_membership: CompanyMembership

    def dispatch(
        self,
        request: HttpRequest,
        *args: Any,
        **kwargs: Any,
    ) -> HttpResponse:
        """Render a clear 403 page when company or unit authorization is missing."""

        try:
            return super().dispatch(request, *args, **kwargs)
        except PermissionDenied:
            # The company has already been resolved from an active membership by
            # CompanyContextMixin. Keep the denial inside this app and do not
            # expose the underlying permission rule or protected receipt data.
            return render(
                request,
                "receipts/permission_denied.html",
                {"company": getattr(self, "company", None)},
                status=403,
            )

    def check_company_permissions(self, request: HttpRequest) -> None:
        """Verify the URL company and the receiving role through shared rules."""

        self.receiving_membership = require_company_action(
            request.user,
            self.company.pk,
            CompanyAction.RECEIVE_LOAD,
        )


class ReceiptBrowsingAccessMixin(CompanyAccessMixin):
    """Allow receipt reading for users with receive or issuance access."""

    receiving_membership: CompanyMembership | None = None
    issuance_membership: CompanyMembership | None = None

    def dispatch(
        self,
        request: HttpRequest,
        *args: Any,
        **kwargs: Any,
    ) -> HttpResponse:
        """Render a clear access-denied page without exposing receipt data."""

        try:
            return super().dispatch(request, *args, **kwargs)
        except PermissionDenied:
            return render(
                request,
                "receipts/permission_denied.html",
                {"company": getattr(self, "company", None)},
                status=403,
            )

    def check_company_permissions(self, request: HttpRequest) -> None:
        """Accept either operational role while retaining the company URL scope."""

        try:
            self.receiving_membership = require_company_action(
                request.user, self.company.pk, CompanyAction.RECEIVE_LOAD
            )
        except PermissionDenied:
            self.receiving_membership = None
        try:
            self.issuance_membership = require_company_action(
                request.user, self.company.pk, CompanyAction.CREATE_ISSUANCE
            )
        except PermissionDenied:
            self.issuance_membership = None
        if self.receiving_membership is None and self.issuance_membership is None:
            raise PermissionDenied("A função de recebimento ou emissão é necessária para consultar cargas.")

    def check_unit_browsing_access(self, unit_id: int) -> None:
        """Require the matching per-unit grant for at least one allowed role."""

        allowed = False
        if self.receiving_membership is not None:
            try:
                require_receiving_access(self.request.user, self.company.pk, unit_id)
                allowed = True
            except PermissionDenied:
                pass
        if self.issuance_membership is not None:
            try:
                require_issuance_access(self.request.user, self.company.pk, unit_id)
                allowed = True
            except PermissionDenied:
                pass
        if not allowed:
            raise PermissionDenied("O usuário não tem acesso a esta unidade.")


class ReceiptListView(ReceiptBrowsingAccessMixin, ListView):
    """List receipts in units where the user can receive or issue loads."""

    template_name = "receipts/receipt_list.html"
    context_object_name = "receipts"
    paginate_by = 25

    def get_queryset(self) -> QuerySet[Receipt]:
        """Apply company, unit-receiving, and creator visibility filters."""

        if (
            is_company_admin(self.membership)
            or (
                has_module_permission(self.membership, "can_receive_grains")
                and effective_visibility_scope(self.membership)
                == CompanyMembership.VisibilityScope.ALL_UNITS
            )
        ):
            qs = Receipt.objects.filter(company=self.company)
        else:
            access_filters = []
            if self.receiving_membership is not None:
                access_filters.append(
                    UnitAccess.objects.filter(
                        membership=self.receiving_membership,
                        active=True,
                        can_receive=True,
                        unit__active=True,
                    ).values_list("unit_id", flat=True)
                )
            if self.issuance_membership is not None:
                access_filters.append(
                    UnitAccess.objects.filter(
                        membership=self.issuance_membership,
                        active=True,
                        can_issue=True,
                        unit__active=True,
                    ).values_list("unit_id", flat=True)
                )
            accessible_unit_ids = set().union(*(set(queryset) for queryset in access_filters))
            qs = visible_queryset_for_membership(
                Receipt.objects.filter(
                    company=self.company,
                    unit_id__in=accessible_unit_ids,
                ),
                self.membership,
            )

        return (
            qs.exclude(status=Receipt.Status.DRAFT)
            .select_related("participant", "unit", "created_by", "weighing_ticket")
            .order_by("-created_at", "-pk")
        )

    def _has_accessible_registered_units(self) -> bool:
        """Return whether the user can access an active warehouse unit."""

        if (
            is_company_admin(self.membership)
            or (
                has_module_permission(self.membership, "can_receive_grains")
                and effective_visibility_scope(self.membership)
                == CompanyMembership.VisibilityScope.ALL_UNITS
            )
        ):
            return Unit.objects.filter(
                company=self.company,
                active=True,
                is_warehouse=True,
            ).exists()

        access_filters: list[QuerySet[UnitAccess]] = []
        if self.receiving_membership is not None:
            access_filters.append(
                UnitAccess.objects.filter(
                    membership=self.receiving_membership,
                    active=True,
                    can_receive=True,
                    unit__active=True,
                    unit__is_warehouse=True,
                )
            )
        if self.issuance_membership is not None:
            access_filters.append(
                UnitAccess.objects.filter(
                    membership=self.issuance_membership,
                    active=True,
                    can_issue=True,
                    unit__active=True,
                    unit__is_warehouse=True,
                )
            )
        return any(access_filter.exists() for access_filter in access_filters)

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Show whether the operator has a registered unit for any authorized role."""

        context = super().get_context_data(**kwargs)
        context["has_accessible_units"] = self._has_accessible_registered_units()
        context["can_create_receipt"] = self.receiving_membership is not None
        return context


class ReceiptFormView(ReceivingCompanyAccessMixin, FormView):
    """Share the complete receipt form and its save flow."""

    template_name = "receipts/receipt_form.html"
    form_class = ReceiptCreateForm
    receipt: Receipt | None = None
    saved_receipt: Receipt

    def get_form_kwargs(self) -> dict[str, Any]:
        """Pass only URL-validated company context into restricted choice fields."""

        kwargs = super().get_form_kwargs()
        kwargs.update(
            {
                "company_id": self.company.pk,
                "membership": self.receiving_membership,
            }
        )
        return kwargs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Expose the private PDF limit and explain the local-only workflow state."""

        context = super().get_context_data(**kwargs)
        context["pdf_limit_megabytes"] = receipt_pdf_max_size() / (1024 * 1024)
        context["has_eligible_units"] = context["form"].fields["unit"].queryset.exists()
        context["has_confirmed_participants"] = (
            context["form"].fields["participant"].queryset.exists()
        )
        return context

    def get_success_url(self) -> str:
        """Return to the detail page of the receipt that was saved."""

        return reverse(
            "receipts:detail",
            kwargs={"company_id": self.company.pk, "receipt_id": self.saved_receipt.pk},
        )

    def form_valid(self, form: ReceiptCreateForm) -> HttpResponse:
        """Persist the form through the domain service and redirect to its result."""

        data = form.cleaned_data
        try:
            self.saved_receipt = save_complete_receipt(
                user=self.request.user,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk if self.receipt is not None else None,
                participant_id=data["participant"].pk,
                unit_id=data["unit"].pk,
                crop_year=data["crop_year"],
                gross_weight_kg=data["gross_weight_kg"],
                tare_weight_kg=data["tare_weight_kg"],
                moisture_percent=data["moisture_percent"],
                moisture_deduction_kg=data["moisture_deduction_kg"],
                impurities_percent=data["impurities_percent"],
                impurities_deduction_kg=data["impurities_deduction_kg"],
                damaged_grain_percent=data["damaged_grain_percent"],
                damaged_grain_deduction_kg=data["damaged_grain_deduction_kg"],
                other_deductions_kg=data["other_deductions_kg"],
                weighed_at=data["weighed_at"],
                invoice_access_key=data["invoice_access_key"],
                weighing_ticket_pdf=data["weighing_ticket_pdf"],
                classification_report_pdf=data.get("classification_report_pdf"),
                invoice_pdf=data["invoice_pdf"],
            )
        except ValidationError as error:
            if hasattr(error, "message_dict"):
                for field_name, field_errors in error.message_dict.items():
                    for message in field_errors:
                        form.add_error(field_name if field_name in form.fields else None, message)
            else:
                for message in error.messages:
                    form.add_error(None, message)
            return self.form_invalid(form)

        messages.success(
            self.request,
            _("Recebimento salvo com sucesso. Confira os dados e confirme a entrada."),
        )
        return redirect(self.get_success_url())


class ReceiptCreateView(ReceiptFormView):
    """Register a new complete receipt and open its detail page."""


class ReceiptUpdateView(ReceiptFormView):
    """Edit an existing complete receipt before any blockchain operation.

    GET renders the registration form with saved values and links to the
    current PDFs. POST validates the same form, updates the existing receipt,
    and redirects to its detail page. The save service checks eligibility
    again under a lock so blockchain preparation cannot race with the update.
    """

    def check_company_permissions(self, request: HttpRequest) -> None:
        """Require receiving access to the receipt's current unit."""

        super().check_company_permissions(request)
        self.receipt = get_object_or_404(
            Receipt.objects.select_related("weighing_ticket", "tax_invoice").prefetch_related(
                "documents"
            ),
            pk=self.kwargs["receipt_id"],
            company=self.company,
        )
        require_receiving_access(request.user, self.company.pk, self.receipt.unit_id)
        if not can_membership_see_record(self.membership, self.receipt):
            raise Http404(_("Este recebimento não está disponível."))
        if not self.receipt.can_edit_before_blockchain():
            raise Http404(_("Este recebimento não está mais disponível para edição."))

    def get_initial(self) -> dict[str, Any]:
        """Prefill receipt identity, weighing and invoice fields."""

        initial = super().get_initial()
        initial.update(
            participant=self.receipt.participant_id,
            unit=self.receipt.unit_id,
            crop_year=self.receipt.crop_year,
        )
        ticket = getattr(self.receipt, "weighing_ticket", None)
        if ticket is not None:
            for name in (
                "gross_weight_kg",
                "tare_weight_kg",
                "weighed_at",
                "moisture_percent",
                "moisture_deduction_kg",
                "impurities_percent",
                "impurities_deduction_kg",
                "damaged_grain_percent",
                "damaged_grain_deduction_kg",
                "other_deductions_kg",
            ):
                initial[name] = getattr(ticket, name)
        invoice = getattr(self.receipt, "tax_invoice", None)
        if invoice is not None:
            initial["invoice_access_key"] = invoice.access_key
        return initial

    def get_form(self, form_class: type[ReceiptCreateForm] | None = None) -> ReceiptCreateForm:
        """Require a PDF upload only where a required document is missing."""

        form = super().get_form(form_class)
        for document in self.receipt.documents.all():
            match document.kind:
                case ReceiptDocument.Kind.WEIGHING_TICKET:
                    form.fields["weighing_ticket_pdf"].required = False
                case ReceiptDocument.Kind.TAX_INVOICE:
                    form.fields["invoice_pdf"].required = False
        return form

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Provide saved document links and the return destination."""

        context = super().get_context_data(**kwargs)
        context["editing_receipt"] = self.receipt
        context["existing_documents"] = {
            document.kind: document for document in self.receipt.documents.all()
        }
        return context


class ReceiptDocumentOCRView(ActiveAccountRequiredMixin, View):
    """Extract receipt fields from a PDF uploaded by an authenticated user."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest) -> JsonResponse:
        if request.content_type != "multipart/form-data":
            return JsonResponse(
                {"error": "Envie o PDF usando multipart/form-data."}, status=415
            )

        pdf = request.FILES.get("pdf")
        if pdf is None:
            return JsonResponse({"error": "Envie um arquivo no campo pdf."}, status=400)

        try:
            document_type = OCRDocumentType(request.POST.get("document_type", ""))
        except ValueError:
            return JsonResponse(
                {"error": "Use weighing_ticket ou tax_invoice em document_type."},
                status=400,
            )

        try:
            pdf_base64 = b64encode(read_valid_receipt_pdf(pdf)).decode("ascii")
        except ValidationError as error:
            return _validation_error_json(error)

        try:
            result = extract_document_fields(pdf_base64, document_type)
        except ImproperlyConfigured:
            logger.error("Receipt OCR is not configured.")
            return JsonResponse(
                {"error": "O serviço de OCR está indisponível."}, status=503
            )
        except (
            OpenRouterError,
            RequestError,
            OSError,
            RuntimeError,
            OCRValidationError,
        ) as error:
            logger.warning("Receipt OCR failed (%s).", type(error).__name__)
            return JsonResponse(
                {"error": "Não foi possível extrair os dados do PDF."}, status=502
            )

        return JsonResponse(result.model_dump(mode="json"))


class ReceiptDraftSaveView(ReceivingCompanyAccessMixin, View):
    """List, inspect, create, update, or delete drafts through scoped JSON routes."""

    http_method_names = ["get", "post"]

    def _draft_queryset(self) -> QuerySet[Receipt]:
        """Return only drafts in units/creator scope accessible to this member."""

        qs = Receipt.objects.filter(
            company=self.company,
            status=Receipt.Status.DRAFT,
            unit__active=True,
        )
        if not (
            is_company_admin(self.receiving_membership)
            or (
                has_module_permission(self.receiving_membership, "can_receive_grains")
                and effective_visibility_scope(self.receiving_membership)
                == CompanyMembership.VisibilityScope.ALL_UNITS
            )
        ):
            accessible_unit_ids = UnitAccess.objects.filter(
                membership=self.receiving_membership,
                active=True,
                can_receive=True,
            ).values("unit_id")
            qs = visible_queryset_for_membership(
                qs.filter(unit_id__in=accessible_unit_ids),
                self.receiving_membership,
            )
        return (
            qs.select_related("participant", "unit", "weighing_ticket", "tax_invoice__document")
            .prefetch_related("documents")
            .order_by("-created_at", "-pk")
        )

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        receipt_id: int | None = None,
    ) -> JsonResponse:
        """Return the caller's accessible drafts or one draft for editing."""

        drafts = self._draft_queryset()
        if receipt_id is not None:
            receipt = get_object_or_404(drafts, pk=receipt_id)
            return JsonResponse(_serialize_receipt_draft(receipt))

        rows = [
            {
                "receipt_id": receipt.pk,
                "participant": receipt.participant.name,
                "unit": receipt.unit.name,
                "crop_year": receipt.crop_year,
                "created_at": receipt.created_at.isoformat(),
                "has_weighing": hasattr(receipt, "weighing_ticket"),
                "has_invoice": hasattr(receipt, "tax_invoice"),
            }
            for receipt in drafts
        ]
        return JsonResponse({"drafts": rows})

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        receipt_id: int | None = None,
    ) -> JsonResponse:
        """Validate draft groups, persist them, and return non-blocking warnings."""

        form = ReceiptDraftForm(
            request.POST,
            request.FILES,
            company_id=self.company.pk,
            membership=self.receiving_membership,
        )
        if not form.is_valid():
            return JsonResponse({"errors": form.errors.get_json_data()}, status=400)

        values = form.cleaned_data
        if form.has_weighing_data():
            weighing_data = DraftWeighingData(
                gross_weight_kg=values["gross_weight_kg"],
                tare_weight_kg=values["tare_weight_kg"],
                moisture_percent=values["moisture_percent"],
                moisture_deduction_kg=values["moisture_deduction_kg"],
                impurities_percent=values["impurities_percent"],
                impurities_deduction_kg=values["impurities_deduction_kg"],
                damaged_grain_percent=values["damaged_grain_percent"],
                damaged_grain_deduction_kg=values["damaged_grain_deduction_kg"],
                other_deductions_kg=values["other_deductions_kg"],
                weighed_at=values["weighed_at"],
                weighing_ticket_pdf=values["weighing_ticket_pdf"],
                classification_report_pdf=values.get("classification_report_pdf"),
            )
        else:
            weighing_data = None

        invoice_data = None
        if values.get("invoice_access_key") and values.get("invoice_pdf"):
            invoice_data = DraftInvoiceData(
                access_key=values["invoice_access_key"],
                pdf=values["invoice_pdf"],
            )

        try:
            receipt = save_receipt_draft(
                user=request.user,
                company_id=self.company.pk,
                receipt_id=receipt_id,
                data=ReceiptDraftData(
                    participant_id=values["participant"].pk,
                    unit_id=values["unit"].pk,
                    crop_year=values["crop_year"],
                    weighing=weighing_data,
                    invoice=invoice_data,
                ),
            )
        except ValidationError as error:
            return _validation_error_json(error)
        except PermissionDenied as error:
            return JsonResponse({"error": str(error)}, status=403)
        except IntegrityError:
            return JsonResponse(
                {"error": "O rascunho mudou em outra solicitação. Atualize e tente novamente."},
                status=409,
            )

        warnings: list[str] = []
        try:
            invoice = receipt.tax_invoice
            warnings = invoice_duplicate_warnings(
                company_id=self.company.pk,
                access_key_hash=invoice.access_key_hash,
                invoice_pdf_hash=invoice.document.file_hash,
                exclude_receipt_id=receipt.pk,
            )
        except TaxInvoice.DoesNotExist:
            pass

        return JsonResponse(
            {
                "receipt_id": receipt.pk,
                "status": receipt.status,
                "warnings": warnings,
            },
            status=201 if receipt_id is None else 200,
        )


class ReceiptDraftDeleteView(ReceivingCompanyAccessMixin, View):
    """Delete a saved draft while it still has no blockchain operation."""

    http_method_names = ["post"]

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        receipt_id: int,
    ) -> JsonResponse:
        """Remove draft rows and private files after checking company access."""

        try:
            delete_receipt_draft(
                user=request.user,
                company_id=self.company.pk,
                receipt_id=receipt_id,
            )
        except ValidationError as error:
            return _validation_error_json(error)
        except PermissionDenied as error:
            return JsonResponse({"error": str(error)}, status=403)
        return JsonResponse({"status": "deleted", "receipt_id": receipt_id})


class ReceiptCancelView(ReceivingCompanyAccessMixin, View):
    """Cancel a complete receipt that has not started a blockchain operation."""

    http_method_names = ["post"]

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        receipt_id: int,
    ) -> HttpResponse:
        """Persist the cancellation and return the operator to the receipt list."""

        try:
            cancel_receipt_before_blockchain(
                user=request.user,
                company_id=company_id,
                receipt_id=receipt_id,
            )
        except ValidationError as error:
            messages.error(request, " ".join(error.messages))
            return redirect(
                "receipts:detail",
                company_id=company_id,
                receipt_id=receipt_id,
            )

        messages.success(request, _("Recebimento cancelado. Ele permanece no histórico."))
        return redirect("receipts:list", company_id=company_id)


class ReceiptConfirmView(ReceivingCompanyAccessMixin, View):
    """Confirm a warehouse receipt off-chain and sync any linked Barter orders."""

    http_method_names = ["post"]

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        receipt_id: int,
    ) -> HttpResponse:
        try:
            confirm_receipt_offchain(
                user=request.user,
                company_id=company_id,
                receipt_id=receipt_id,
            )
        except ValidationError as error:
            messages.error(request, " ".join(error.messages))
        else:
            messages.success(
                request,
                _("Recebimento confirmado com sucesso."),
            )
        return redirect(
            "receipts:detail",
            company_id=company_id,
            receipt_id=receipt_id,
        )


class ReceiptDetailView(ReceiptBrowsingAccessMixin, DetailView):
    """Show receipt details to receiving staff and authorized company members."""

    template_name = "receipts/receipt_detail.html"
    context_object_name = "receipt"
    pk_url_kwarg = "receipt_id"

    def get_object(self, queryset: QuerySet[Receipt] | None = None) -> Receipt:
        """Load the receipt inside company scope, then require its unit grant."""

        receipt = get_object_or_404(
            Receipt.objects.select_related(
                "company",
                "participant",
                "unit",
                "created_by",
                "weighing_ticket",
                "tax_invoice",
            ).prefetch_related("documents"),
            pk=self.kwargs[self.pk_url_kwarg],
            company=self.company,
            status__in=(
                Receipt.Status.READY_FOR_BLOCKCHAIN,
                Receipt.Status.BLOCKCHAIN_IN_PROGRESS,
                Receipt.Status.CONFIRMED,
                Receipt.Status.BLOCKCHAIN_CONFIRMED,
                Receipt.Status.NEEDS_REVIEW,
                Receipt.Status.CANCELLED,
            ),
        )
        self.check_unit_browsing_access(receipt.unit_id)
        if not can_membership_see_record(self.membership, receipt):
            raise Http404(_("Este recebimento não está disponível."))
        return receipt

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Expose receipt edit, cancellation, and off-chain confirmation permissions."""

        context = super().get_context_data(**kwargs)
        context["can_manage_receipt_blockchain"] = False
        context["can_confirm_receipt"] = False
        context["blockchain_operation"] = getattr(
            self.object,
            "blockchain_operation",
            None,
        )
        if self.receiving_membership is not None and self.object.can_edit_before_blockchain():
            try:
                require_receiving_access(self.request.user, self.company.pk, self.object.unit_id)
            except PermissionDenied:
                pass
            else:
                context["can_edit_receipt"] = True
                context["can_cancel_receipt"] = True
                context["can_confirm_receipt"] = bool(self.object.unit.is_warehouse)
        context["can_create_issuance_batch"] = False
        return context


class ReceiptBlockchainActionView(ReceivingCompanyAccessMixin, View):
    """Handle CSRF-protected receipt transaction actions as JSON responses."""

    http_method_names = ["post"]

    def _response_for_attempt(self, attempt: Any, *, status: int = 200) -> JsonResponse:
        """Return safe transaction lifecycle data without exposing private records."""

        transaction_record = attempt.transaction
        return JsonResponse(
            {
                "attempt_id": attempt.pk,
                "status": transaction_record.status,
                "transaction_hash": transaction_record.transaction_hash,
                "error": transaction_record.error_message,
            },
            status=status,
        )

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        receipt_id: int,
        attempt_id: int | None = None,
        action: str | None = None,
    ) -> JsonResponse:
        """Dispatch one requested preparation, wallet, hash, or polling action."""

        try:
            if action is None:
                network_id = int(request.POST.get("network_id", ""))
                prepared, warnings = prepare_receipt_call(
                    user=request.user,
                    company_id=company_id,
                    receipt_id=receipt_id,
                    network_id=network_id,
                    sender_address=request.POST.get("sender_address", ""),
                )
                return JsonResponse(
                    {
                        "status": prepared.status,
                        "attempt_id": prepared.attempt.pk,
                        "chain_id": prepared.chain_id,
                        "contract_address": prepared.contract_address,
                        "transaction_data": prepared.transaction_data,
                        "transaction_hash": prepared.attempt.transaction.transaction_hash,
                        "warnings": warnings,
                    }
                )

            if attempt_id is None:
                return JsonResponse({"error": "Identificador de tentativa ausente."}, status=400)

            if action == "started":
                attempt = mark_receipt_call_started(
                    user=request.user,
                    company_id=company_id,
                    receipt_id=receipt_id,
                    attempt_id=attempt_id,
                    sender_address=request.POST.get("sender_address", ""),
                )
                return self._response_for_attempt(attempt)
            
            if action == "cancel":
                attempt = cancel_receipt_call(
                    user=request.user,
                    company_id=company_id,
                    receipt_id=receipt_id,
                    attempt_id=attempt_id,
                )
                return self._response_for_attempt(attempt)
            
            if action == "rejected":
                attempt = reject_receipt_call(
                    user=request.user,
                    company_id=company_id,
                    receipt_id=receipt_id,
                    attempt_id=attempt_id,
                )
                return self._response_for_attempt(attempt)
            
            if action == "hash":
                record = register_receipt_call_hash(
                    user=request.user,
                    company_id=company_id,
                    receipt_id=receipt_id,
                    attempt_id=attempt_id,
                    transaction_hash=request.POST.get("transaction_hash", ""),
                )
                
                if record is None:
                    return JsonResponse(
                        {
                            "status": "pending",
                            "message": "O RPC ainda não encontrou esta hash. A tentativa foi preservada.",
                        }
                    )
                attempt = record.receipt_chain_attempt
                return self._response_for_attempt(attempt)
            
            if action == "confirm":
                result = confirm_receipt_attempt(
                    user=request.user,
                    company_id=company_id,
                    receipt_id=receipt_id,
                    attempt_id=attempt_id,
                )
                return JsonResponse(
                    {
                        "status": result.status,
                        "attempt_id": result.attempt.pk,
                        "transaction_hash": result.transaction.transaction_hash,
                        "deposit_id": result.deposit_id,
                        "error": result.transaction.error_message,
                    }
                )
            return JsonResponse({"error": "Ação de transação desconhecida."}, status=404)

        except (TypeError, ValueError):
            return JsonResponse({"error": "Os dados enviados estão incompletos ou inválidos."}, status=400)

        except ValidationError as error:
            if hasattr(error, "message_dict"):
                details = [message for values in error.message_dict.values() for message in values]
            else:
                details = error.messages
            return JsonResponse({"error": " ".join(details)}, status=400)

        except PermissionDenied as error:
            return JsonResponse({"error": str(error)}, status=403)

        except IntegrityError:
            return JsonResponse(
                {"error": "Outra solicitação reservou o registro. Atualize a página."},
                status=409,
            )

        except (ConnectionError, Web3Exception) as error:
            logger.warning("Receipt blockchain RPC action failed: %s", error)
            
            return JsonResponse(
                {"error": "Não foi possível consultar a rede. A tentativa foi preservada; tente novamente."},
                status=503,
            )


class ReceiptDocumentFileView(ReceiptBrowsingAccessMixin, View):
    """Serve a private receipt PDF to authorized receiving or issuance staff."""

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        receipt_id: int,
        document_id: int,
    ) -> FileResponse:
        """Stream a private PDF with browser sniffing and caching disabled."""

        receipt = get_object_or_404(
            Receipt.objects.select_related("unit"),
            pk=receipt_id,
            company=self.company,
        )
        self.check_unit_browsing_access(receipt.unit_id)
        if not can_membership_see_record(self.membership, receipt):
            raise Http404("Este recebimento não está disponível.")
        document = get_object_or_404(
            ReceiptDocument,
            pk=document_id,
            receipt=receipt,
        )
        try:
            pdf_file = document.pdf_file.open("rb")
        except OSError as error:
            logger.exception("A private receipt PDF is missing from storage.")
            raise Http404("O documento deste recebimento não está disponível.") from error

        response = FileResponse(
            pdf_file,
            content_type="application/pdf",
            as_attachment=False,
            filename=document.original_filename,
        )
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        response["X-Frame-Options"] = "SAMEORIGIN"
        response["Content-Security-Policy"] = "frame-ancestors 'self'"
        response["Referrer-Policy"] = "no-referrer"
        return response
