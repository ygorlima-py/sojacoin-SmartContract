"""Views for the redemptions (token burn and physical withdrawal) module."""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.db.models import Count, Q, QuerySet
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views import View
from django.views.generic import DetailView, FormView, TemplateView
from web3.exceptions import Web3Exception

from companies.models import Unit
from companies.rules.company_access import CompanyAccessMixin

from .forms import RedemptionCreateForm, RedemptionLocalCancelForm, RedemptionRequestEmailForm
from .models import Redemption
from .services import (
    CreatedRedemption,
    RedemptionEmailDeliveryError,
    cancel_redemption_before_blockchain,
    confirm_participant_request_attempt,
    create_redemption_request,
    get_active_participant_link,
    get_latest_participant_link,
    get_participant_request_link,
    get_request_attempt_for_link,
    mark_participant_request_rejected,
    mark_participant_request_started,
    prepare_participant_redemption_request,
    record_participant_request_hash,
    regenerate_participant_request_link,
    send_redemption_request_email,
)
from .utils import (
    attempt_payload,
    clear_session_link_token,
    json_error_response,
    parse_positive_int,
    parse_request_data,
    raw_session_token_candidate,
    read_session_link_token,
    short_wallet,
    store_session_link_token,
)


AWAITING_CARD_STATUSES = (
    Redemption.Status.AWAITING_PARTICIPANT,
    Redemption.Status.REQUEST_SUBMITTED,
)
IN_PROGRESS_CARD_STATUSES = (
    Redemption.Status.REQUESTED,
    Redemption.Status.AUTHORIZATION_SUBMITTED,
    Redemption.Status.AUTHORIZED,
    Redemption.Status.COMPLETION_SUBMITTED,
    Redemption.Status.CANCEL_SUBMITTED,
)


class RedemptionListView(CompanyAccessMixin, TemplateView):
    """List and filter SJC redemption requests for the authorized company."""

    template_name = "redemptions/redemption_list.html"

    def get_template_names(self) -> list[str]:
        """Return only the results panel when responding to an HTMX filter request."""

        is_htmx_results_refresh = (
            self.request.headers.get("HX-Request", "").lower() == "true"
            and self.request.headers.get("HX-Target") == "redemption-results"
        )
        
        if is_htmx_results_refresh:
            return ["redemptions/_redemption_list_results.html"]
        return super().get_template_names()

    def _parse_unit_filter(self) -> int | None:
        raw_unit = (self.request.GET.get("unit") or "").strip()
        if not raw_unit.isdigit():
            return None
        return int(raw_unit)

    def _parse_status_filter(self) -> str:
        raw_status = (self.request.GET.get("status") or "all").strip()
        if raw_status == "all":
            return "all"
        valid_statuses = set(Redemption.Status.values)
        return raw_status if raw_status in valid_statuses else "all"

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        base_queryset = Redemption.objects.filter(company=self.company).select_related(
            "unit",
            "participant",
        )

        counts = base_queryset.aggregate(
            awaiting_count=Count("pk", filter=Q(status__in=AWAITING_CARD_STATUSES)),
            in_progress_count=Count("pk", filter=Q(status__in=IN_PROGRESS_CARD_STATUSES)),
            completed_count=Count("pk", filter=Q(status=Redemption.Status.COMPLETED)),
        )

        selected_query = (self.request.GET.get("q") or "").strip()
        selected_unit_id = self._parse_unit_filter()
        selected_status = self._parse_status_filter()

        filtered_queryset = base_queryset
        if selected_unit_id is not None:
            filtered_queryset = filtered_queryset.filter(unit_id=selected_unit_id)
            
        if selected_status != "all":
            filtered_queryset = filtered_queryset.filter(status=selected_status)
            
        if selected_query:
            search_filter = Q(participant__name__icontains=selected_query) | Q(
                holder_address__icontains=selected_query
            )
            
            numeric_candidate = selected_query.lstrip("#")
            if numeric_candidate.isdigit():
                numeric_id = int(numeric_candidate)
                search_filter |= Q(pk=numeric_id) | Q(chain_redemption_id=numeric_id)
                
            filtered_queryset = filtered_queryset.filter(search_filter)

        redemption_rows = [
            {
                "obj": redemption,
                "id": redemption.pk,
                "chain_redemption_id": redemption.chain_redemption_id,
                "participant_name": redemption.participant.name,
                "holder_address_short": short_wallet(redemption.holder_address),
                "unit_name": redemption.unit.name,
                "unit_code": redemption.unit.code,
                "kind_label": redemption.get_kind_display(),
                "amount_sjc": redemption.requested_amount_decimal,
                "mass_kg": redemption.requested_amount_decimal * 60,
                "status": redemption.status,
                "status_label": redemption.get_status_display(),
                "created_at": redemption.created_at,
            }
            for redemption in filtered_queryset
        ]

        units = Unit.objects.filter(company=self.company, active=True).order_by("name")
        has_active_filters = bool(
            selected_query or selected_unit_id is not None or selected_status != "all"
        )

        context.update({
            "redemptions": redemption_rows,
            "total_redemptions": len(redemption_rows),
            "awaiting_count": counts["awaiting_count"],
            "in_progress_count": counts["in_progress_count"],
            "completed_count": counts["completed_count"],
            "units": units,
            "selected_query": selected_query,
            "selected_unit_id": selected_unit_id,
            "selected_status": selected_status,
            "has_active_filters": has_active_filters,
        })
        return context


class RedemptionCreateView(CompanyAccessMixin, FormView):
    """Create a local SJC redemption request and its initial participant link."""

    template_name = "redemptions/redemption_form.html"
    form_class = RedemptionCreateForm
    created_result: CreatedRedemption

    def get_form_kwargs(self) -> dict[str, Any]:
        """Scope unit and participant options to the authorized company."""

        kwargs = super().get_form_kwargs()
        kwargs["company_id"] = self.company.pk
        return kwargs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Expose prerequisite flags and contract conversion helpers."""

        context = super().get_context_data(**kwargs)
        form = context["form"]
        context["has_eligible_units"] = form.fields["unit"].queryset.exists()
        context["has_confirmed_participants"] = (
            form.fields["participant"].queryset.exists()
        )
        context["kind_choices"] = Redemption.Kind
        return context

    def get_success_url(self) -> str:
        """Open the new redemption detail screen so the operator can copy the link."""

        return reverse(
            "redemptions:detail",
            kwargs={
                "company_id": self.company.pk,
                "redemption_id": self.created_result.redemption.pk,
            },
        )

    def form_valid(self, form: RedemptionCreateForm) -> HttpResponse:
        """Persist the redemption draft via the creation service."""

        data = form.cleaned_data
        try:
            self.created_result = create_redemption_request(
                user=self.request.user,
                company_id=self.company.pk,
                unit_id=data["unit"].pk,
                participant_id=data["participant"].pk,
                kind=data["kind"],
                amount_sjc=data["amount_sjc"],
                notes=data.get("notes", ""),
            )
            
        except (ValidationError, PermissionDenied) as error:
            if isinstance(error, ValidationError):
                for message in error.messages:
                    form.add_error(None, message)
            else:
                form.add_error(None, str(error))
            return self.form_invalid(form)

        store_session_link_token(
            self.request,
            redemption_id=self.created_result.redemption.pk,
            link_id=self.created_result.participant_link.pk,
            raw_token=self.created_result.raw_token,
        )
        messages.success(
            self.request,
            _(
                "Pedido de resgate #%(redemption_id)s criado com sucesso. "
                "O link inicial do participante foi gerado."
            )
            % {"redemption_id": self.created_result.redemption.pk},
        )
        return super().form_valid(form)


class RedemptionDetailView(CompanyAccessMixin, DetailView):
    """Display full redemption details, participant link status and local actions."""

    template_name = "redemptions/redemption_detail.html"
    context_object_name = "redemption"
    pk_url_kwarg = "redemption_id"

    def get_queryset(self) -> QuerySet[Redemption]:
        """Scope detail lookup strictly to the authorized company."""

        return Redemption.objects.filter(company=self.company).select_related(
            "unit",
            "participant",
            "created_by",
            "canceled_by",
            "network",
            "soja_coin",
            "unit_registry",
            "redemptions_module",
        )

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Expose conversion metrics, active bearer link state and local actions."""

        context = super().get_context_data(**kwargs)
        redemption: Redemption = self.object
        attempts = list(
            redemption.attempts.select_related("transaction", "requested_by").order_by(
                "-created_at", "-pk"
            )
        )
        has_attempts = len(attempts) > 0
        link_context = _participant_link_card_context(self.request, self.company, redemption)
        
        chain_requested = redemption.chain_redemption_id is not None or redemption.status in {
            Redemption.Status.REQUESTED,
            Redemption.Status.AUTHORIZATION_SUBMITTED,
            Redemption.Status.AUTHORIZED,
            Redemption.Status.COMPLETION_SUBMITTED,
            Redemption.Status.COMPLETED,
            Redemption.Status.CANCEL_SUBMITTED,
        }

        context.update(link_context)
        context.update({
            "amount_sjc": redemption.requested_amount_decimal,
            "mass_kg": redemption.requested_amount_decimal * 60,
            "minimal_units": redemption.requested_amount_sjc,
            "holder_address_short": short_wallet(redemption.holder_address),
            "can_cancel_locally": link_context["can_regenerate_link"] and not has_attempts,
            "local_cancel_form": RedemptionLocalCancelForm(),
            "attempts": attempts,
            "step2_done": chain_requested,
            "step3_done": redemption.status == Redemption.Status.COMPLETED,
        })
        
        return context


def _is_htmx_request(request: HttpRequest) -> bool:
    """Return whether the incoming request expects an HTMX partial swap."""

    return request.headers.get("HX-Request", "").lower() == "true"


def _participant_link_card_context(
    request: HttpRequest,
    company: Any,
    redemption: Redemption,
    *,
    feedback_message: str = "",
    feedback_kind: str = "success",
) -> dict[str, Any]:
    """Build template context shared by the full detail view and HTMX link-card swaps."""

    active_link = get_active_participant_link(redemption)
    latest_link = active_link or get_latest_participant_link(redemption)
    session_raw_token = read_session_link_token(
        request,
        redemption_id=redemption.pk,
        active_link=active_link,
    )
    participant_link_preview_url = (
        request.build_absolute_uri(
            reverse("redemptions:participant_request", kwargs={"token": session_raw_token})
        )
        if session_raw_token
        else ""
    )
    is_awaiting_local = (
        redemption.status == Redemption.Status.AWAITING_PARTICIPANT
        and redemption.chain_redemption_id is None
    )
    return {
        "company": company,
        "redemption": redemption,
        "active_link": active_link,
        "latest_link": latest_link,
        "session_raw_token": session_raw_token,
        "participant_link_preview_url": participant_link_preview_url,
        "can_regenerate_link": is_awaiting_local,
        "request_email_form": RedemptionRequestEmailForm(
            participant=redemption.participant,
        ),
        "link_feedback_message": feedback_message,
        "link_feedback_kind": feedback_kind,
    }


def _link_card_response(
    request: HttpRequest,
    *,
    company: Any,
    redemption_id: int,
    feedback_message: str,
    feedback_kind: str,
) -> HttpResponse:
    """Render only the participant link card for HTMX or flash/redirect otherwise."""

    if _is_htmx_request(request):
        redemption = get_object_or_404(
            Redemption.objects.filter(company=company).select_related("unit", "participant"),
            pk=redemption_id,
        )
        context = _participant_link_card_context(
            request,
            company,
            redemption,
            feedback_message=feedback_message,
            feedback_kind=feedback_kind,
        )
        return render(
            request,
            "redemptions/_redemption_participant_link_card.html",
            context,
        )

    if feedback_kind == "error":
        messages.error(request, feedback_message)
    else:
        messages.success(request, feedback_message)
    return redirect(
        "redemptions:detail",
        company_id=company.pk,
        redemption_id=redemption_id,
    )


class RedemptionRegenerateLinkView(CompanyAccessMixin, View):
    """Revoke the current open participant link and generate a fresh 7-day link."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, company_id: int, redemption_id: int) -> HttpResponse:
        """Issue a new bearer token and store it in session for immediate copying."""

        try:
            new_link, raw_token = regenerate_participant_request_link(
                user=request.user,
                company_id=self.company.pk,
                redemption_id=redemption_id,
            )
        except (ValidationError, PermissionDenied) as error:
            feedback_message = (
                " ".join(error.messages) if isinstance(error, ValidationError) else str(error)
            )
            feedback_kind = "error"
        else:
            store_session_link_token(
                request,
                redemption_id=redemption_id,
                link_id=new_link.pk,
                raw_token=raw_token,
            )
            feedback_message = _(
                "Novo link do participante gerado com validade de 7 dias. "
                "O link anterior foi revogado."
            )
            feedback_kind = "success"

        return _link_card_response(
            request,
            company=self.company,
            redemption_id=redemption_id,
            feedback_message=feedback_message,
            feedback_kind=feedback_kind,
        )


class RedemptionLocalCancelView(CompanyAccessMixin, View):
    """Cancel a local pre-blockchain redemption draft while preserving audit history."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, company_id: int, redemption_id: int) -> HttpResponse:
        """Validate the optional cancellation reason and persist local cancellation."""

        form = RedemptionLocalCancelForm(request.POST)
        if not form.is_valid():
            messages.error(
                request,
                _("Informe um motivo de cancelamento válido antes de continuar."),
            )
            return redirect(
                "redemptions:detail",
                company_id=self.company.pk,
                redemption_id=redemption_id,
            )

        try:
            redemption = cancel_redemption_before_blockchain(
                user=request.user,
                company_id=self.company.pk,
                redemption_id=redemption_id,
                reason=form.cleaned_data.get("reason", ""),
            )
        except (ValidationError, PermissionDenied) as error:
            detail = " ".join(error.messages) if isinstance(error, ValidationError) else str(error)
            messages.error(request, detail)
        
        else:
            clear_session_link_token(request, redemption_id=redemption.pk)
            messages.success(
                request,
                _(
                    "Pedido de resgate #%(redemption_id)s cancelado localmente antes da blockchain."
                )
                % {"redemption_id": redemption.pk},
            )
        return redirect(
            "redemptions:detail",
            company_id=self.company.pk,
            redemption_id=redemption_id,
        )


class RedemptionSendLinkEmailView(CompanyAccessMixin, View):
    """Email the participant signing link, reusing the active session token when open."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, company_id: int, redemption_id: int) -> HttpResponse:
        """Validate participant recipient email and dispatch the bearer link."""

        redemption = get_object_or_404(
            Redemption.objects.filter(company=self.company).select_related("participant"),
            pk=redemption_id,
        )
        
        form = RedemptionRequestEmailForm(request.POST, participant=redemption.participant)
        if not form.is_valid():
            return _link_card_response(
                request,
                company=self.company,
                redemption_id=redemption_id,
                feedback_message=_("Informe um e-mail válido para o participante."),
                feedback_kind="error",
            )

        public_base_url = (
            getattr(settings, "REDEMPTION_PUBLIC_BASE_URL", "").strip()
            or getattr(settings, "PARTICIPANT_PUBLIC_BASE_URL", "").strip()
            or request.build_absolute_uri("/").rstrip("/")
        )

        try:
            sent_result = send_redemption_request_email(
                user=request.user,
                company_id=self.company.pk,
                redemption_id=redemption_id,
                email=form.cleaned_data["resolved_email"],
                public_base_url=public_base_url,
                session_raw_token=raw_session_token_candidate(request, redemption_id=redemption_id),
            )
            
        except (ValidationError, PermissionDenied) as error:
            feedback_message = (
                " ".join(error.messages) if isinstance(error, ValidationError) else str(error)
            )
            feedback_kind = "error"
            
        except RedemptionEmailDeliveryError as error:
            feedback_message = str(error)
            feedback_kind = "error"
            
        else:
            store_session_link_token(
                request,
                redemption_id=redemption_id,
                link_id=sent_result.link.pk,
                raw_token=sent_result.raw_token,
            )
            
            if sent_result.reused_existing:
                feedback_message = _(
                    "Link enviado por e-mail para %(email)s (mantido o link ativo atual)."
                ) % {"email": sent_result.link.email_recipient}
            
            else:
                feedback_message = _(
                    "Novo link válido por 7 dias emitido e enviado para %(email)s."
                ) % {"email": sent_result.link.email_recipient}
            feedback_kind = "success"

        return _link_card_response(
            request,
            company=self.company,
            redemption_id=redemption_id,
            feedback_message=feedback_message,
            feedback_kind=feedback_kind,
        )


class RedemptionParticipantRequestView(View):
    """Render the public bearer-token page for participant requestRedemption signing."""

    template_name = "redemptions/redemption_request.html"
    http_method_names = ["get"]

    def get(self, request: HttpRequest, token: str) -> HttpResponse:
        """Show redemption details and MetaMask wallet steps without requiring login."""

        try:
            link = get_participant_request_link(
                token,
                allow_submitted=True,
                allow_completed=True,
            )
        except ValidationError as error:
            response = render(
                request,
                "redemptions/redemption_request_unavailable.html",
                {"message": " ".join(error.messages)},
                status=410,
            )
            response["Cache-Control"] = "private, no-store"
            response["Referrer-Policy"] = "same-origin"
            return response

        redemption = link.redemption
        attempt = get_request_attempt_for_link(link)
        amount_sjc = redemption.requested_amount_decimal
        response = render(
            request,
            self.template_name,
            {
                "link": link,
                "token": token,
                "redemption": redemption,
                "attempt": attempt,
                "company": redemption.company,
                "unit": redemption.unit,
                "participant": redemption.participant,
                "network": redemption.network,
                "contract_address": redemption.soja_coin.address_normalized,
                "amount_sjc": amount_sjc,
                "mass_kg": amount_sjc * 60,
                "minimal_units": redemption.requested_amount_sjc,
                "holder_address_short": short_wallet(redemption.holder_address),
            },
        )
        response["Cache-Control"] = "private, no-store"
        response["Referrer-Policy"] = "same-origin"
        return response


class RedemptionParticipantRequestPrepareView(View):
    """Verify wallet and pre-flight chain state, then prepare requestRedemption calldata."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, token: str) -> JsonResponse:
        try:
            data = parse_request_data(request)
            prepared = prepare_participant_redemption_request(
                token=token,
                wallet_address=str(data.get("wallet_address", "")),
                wallet_chain_id=parse_positive_int(data.get("wallet_chain_id"), "chain ID"),
            )
            return JsonResponse(
                {
                    "attempt_id": prepared.attempt.pk,
                    "transaction_id": prepared.attempt.transaction_id,
                    "chain_id": prepared.chain_id,
                    "from": prepared.sender_address,
                    "to": prepared.contract_address,
                    "data": prepared.transaction_data,
                    "send_allowed": prepared.send_allowed,
                    "status": prepared.attempt.transaction.status,
                }
            )
        except (PermissionDenied, ValidationError, ConnectionError, ImproperlyConfigured, Web3Exception) as error:
            return json_error_response(error)


class RedemptionParticipantRequestStartedView(View):
    """Record client broadcast initiation so duplicate sends cannot occur."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, token: str, attempt_id: int) -> JsonResponse:
        try:
            attempt, send_allowed = mark_participant_request_started(
                token=token,
                attempt_id=attempt_id,
            )
            return JsonResponse({**attempt_payload(attempt), "send_allowed": send_allowed})
        except (PermissionDenied, ValidationError) as error:
            return json_error_response(error)


class RedemptionParticipantRequestRejectedView(View):
    """Close an attempt when the participant cancels the transaction inside MetaMask."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, token: str, attempt_id: int) -> JsonResponse:
        try:
            data = parse_request_data(request)
            attempt = mark_participant_request_rejected(
                token=token,
                attempt_id=attempt_id,
                reason=str(data.get("reason", "")),
            )
            return JsonResponse(attempt_payload(attempt))
        except (PermissionDenied, ValidationError) as error:
            return json_error_response(error)


class RedemptionParticipantRequestHashView(View):
    """Verify broadcasted tx against prepared calldata on RPC and store its hash."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, token: str, attempt_id: int) -> JsonResponse:
        try:
            data = parse_request_data(request)
            attempt = record_participant_request_hash(
                token=token,
                attempt_id=attempt_id,
                transaction_hash=str(data.get("transaction_hash", "")),
            )
            return JsonResponse(attempt_payload(attempt))
        except (PermissionDenied, ValidationError, ConnectionError, ImproperlyConfigured, Web3Exception) as error:
            return json_error_response(error)


class RedemptionParticipantRequestConfirmView(View):
    """Check transaction receipt, validate RedemptionRequested event and confirm redemption."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, token: str, attempt_id: int) -> JsonResponse:
        try:
            result = confirm_participant_request_attempt(token=token, attempt_id=attempt_id)
            labels = {
                "pending": _("A rede ainda não confirmou esta transação."),
                "failed": _("A transação falhou na rede. Você pode iniciar uma nova tentativa."),
                "confirmed": _("Solicitação de resgate confirmada na blockchain."),
                "review": _("A transação precisa de conferência administrativa."),
            }
            return JsonResponse(
                {
                    "status": result.status,
                    "message": labels[result.status],
                    "transaction_status": result.transaction.status,
                    "chain_redemption_id": result.redemption.chain_redemption_id,
                    "redemption_status": result.redemption.status,
                }
            )
        except (PermissionDenied, ValidationError, ConnectionError, ImproperlyConfigured, Web3Exception) as error:
            return json_error_response(error)
