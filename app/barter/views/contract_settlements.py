"""HTMX modal and document views for TradingContract financial settlements."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import FileResponse, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext as _
from django.views.generic import View

from barter.forms import TradingSettlementForm
from barter.models import TradingContract, TradingSettlement
from barter.services import (
    delete_trading_settlement,
    get_trading_settlement_delete_block_reason,
    update_trading_settlement,
)
from barter.views.common import (
    ORDER_DOC_CONTENT_TYPES,
    BarterPermissionMixin,
    attach_validation_errors,
    htmx_contract_redirect,
    stream_private_document,
)
from companies.rules.company_access import ActiveCompanyRequiredMixin
from companies.rules.permissions import visible_queryset_for_membership


def _get_contract_and_settlement(
    company: Any,
    contract_id: int,
    settlement_id: int,
    *,
    membership: Any = None,
) -> tuple[TradingContract, TradingSettlement]:
    contract_qs = TradingContract.objects.filter(company=company)
    if membership is not None:
        contract_qs = visible_queryset_for_membership(contract_qs, membership)
    contract = get_object_or_404(contract_qs, pk=contract_id)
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


class TradingSettlementDocumentView(ActiveCompanyRequiredMixin, View):
    """Serve a private TradingSettlement payment proof attachment to company members."""

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
        settlement_id: int,
    ) -> FileResponse:
        contract, settlement = _get_contract_and_settlement(
            self.company, contract_id, settlement_id, membership=self.membership
        )
        return stream_private_document(
            settlement.payment_proof,
            download_stem=f"liquidacao-{contract.contract_number}-{settlement.pk}",
            content_types=ORDER_DOC_CONTENT_TYPES,
            missing_message="Esta liquidação não possui comprovante anexado.",
            unavailable_message="O comprovante desta liquidação não está disponível no armazenamento.",
        )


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
            self.company, contract_id, settlement_id, membership=self.membership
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


class TradingSettlementUpdateView(BarterPermissionMixin, View):
    """Switch settlement modal to edit mode on GET and persist updates via HTMX POST."""

    barter_permission_flag = "can_manage_contracts"
    require_write_permission = True

    def get(
        self,
        request: HttpRequest,
        company_id: int,
        contract_id: int,
        settlement_id: int,
    ) -> HttpResponse:
        contract, settlement = _get_contract_and_settlement(
            self.company, contract_id, settlement_id, membership=self.membership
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
            self.company, contract_id, settlement_id, membership=self.membership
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
                return htmx_contract_redirect(
                    request, company_id=self.company.pk, contract_id=contract.pk
                )
            except ValidationError as exc:
                attach_validation_errors(settlement_form, exc)

        return _render_settlement_detail_modal(
            request,
            company=self.company,
            contract=contract,
            settlement=settlement,
            settlement_form=settlement_form,
            is_editing=True,
        )


class TradingSettlementDeleteView(BarterPermissionMixin, View):
    """Render HTMX confirmation modal on GET and delete TradingSettlement on POST."""

    barter_permission_flag = "can_manage_contracts"
    require_write_permission = True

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
            self.company, contract_id, settlement_id, membership=self.membership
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
            self.company, contract_id, settlement_id, membership=self.membership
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
        return htmx_contract_redirect(
            request, company_id=self.company.pk, contract_id=contract.pk
        )
