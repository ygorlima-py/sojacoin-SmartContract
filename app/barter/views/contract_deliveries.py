"""HTMX modal and document views for TradingContract physical deliveries."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import FileResponse, Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext as _
from django.views.generic import View

from barter.forms import TradingDeliveryForm
from barter.models import TradingContract, TradingDelivery
from barter.services import (
    delete_trading_delivery,
    get_trading_delivery_delete_block_reason,
    update_trading_delivery,
)
from barter.views.common import (
    DELIVERY_DOC_CONTENT_TYPES,
    attach_validation_errors,
    htmx_contract_redirect,
    stream_private_document,
)
from companies.rules.company_access import ActiveCompanyRequiredMixin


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
                return htmx_contract_redirect(
                    request, company_id=self.company.pk, contract_id=contract.pk
                )
            except ValidationError as exc:
                attach_validation_errors(delivery_form, exc)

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
        return htmx_contract_redirect(
            request, company_id=self.company.pk, contract_id=contract.pk
        )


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

        return stream_private_document(
            file_field,
            download_stem=stem,
            content_types=DELIVERY_DOC_CONTENT_TYPES,
            missing_message="Esta entrega não possui o documento solicitado.",
            unavailable_message="O documento desta entrega não está disponível no armazenamento.",
        )
