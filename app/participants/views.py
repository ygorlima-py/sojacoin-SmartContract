"""Company participant management views."""

from __future__ import annotations

from typing import Any

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Q, QuerySet
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.views.generic import DetailView, FormView, ListView

from companies.models import MembershipRole, Unit
from companies.rules.company_access import CompanyAccessMixin
from companies.rules.role_access import require_registration_access
from geomonitoring.services import get_participant_farms_summary
from utils.identifiers import normalize_cnpj

from .forms import ParticipantForm
from .models import Participant
from .services import create_participant, update_participant


def _apply_validation_error(form: ParticipantForm, error: ValidationError) -> None:
    if hasattr(error, "message_dict"):
        for field, errors in error.message_dict.items():
            target = field if field in form.fields else None
            for message in errors:
                form.add_error(target, message)
    else:
        for message in error.messages:
            form.add_error(None, message)


def _service_kwargs_from_form(form: ParticipantForm) -> dict[str, Any]:
    data = form.cleaned_data
    return {
        "person_type": data["person_type"],
        "name": data["name"],
        "trade_name": data.get("trade_name", ""),
        "document": data["document"],
        "phone": data.get("phone", ""),
        "email": data.get("email", ""),
        "postal_code": data["postal_code"],
        "street_address": data["street_address"],
        "address_number": data["address_number"],
        "complement": data.get("complement", ""),
        "neighborhood": data["neighborhood"],
        "city": data["city"],
        "state_uf": data["state_uf"],
        "wallet_address": data.get("wallet_address", ""),
        "notes": data.get("notes", ""),
    }


class ParticipantListView(CompanyAccessMixin, ListView):
    """List participants within the company authorized by the URL."""

    template_name = "participants/participant_list.html"
    context_object_name = "participants"
    paginate_by = 30

    def get_queryset(self) -> QuerySet[Participant]:
        """Filter company participants by search query, person type, state, and active status."""

        qs = Participant.objects.filter(company=self.company).select_related("created_by")
        status = (self.request.GET.get("status") or "active").strip()
        if status == "active":
            qs = qs.filter(active=True)
        elif status == "inactive":
            qs = qs.filter(active=False)

        person_type = (self.request.GET.get("person_type") or "").strip().upper()
        if person_type in {
            Participant.PersonType.INDIVIDUAL,
            Participant.PersonType.COMPANY,
        }:
            qs = qs.filter(person_type=person_type)

        state_uf = (self.request.GET.get("state_uf") or "").strip().upper()
        if state_uf:
            qs = qs.filter(state_uf=state_uf)

        query = (self.request.GET.get("q") or "").strip()
        if query:
            doc_query = normalize_cnpj(query)
            filters = (
                Q(name__icontains=query)
                | Q(trade_name__icontains=query)
                | Q(city__icontains=query)
                | Q(email__icontains=query)
            )
            if doc_query:
                filters = filters | Q(document__icontains=doc_query)
            qs = qs.filter(filters)
        return qs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Expose filters and registration capability."""

        context = super().get_context_data(**kwargs)
        context["company"] = self.company
        context["search_query"] = (self.request.GET.get("q") or "").strip()
        context["status_filter"] = (self.request.GET.get("status") or "active").strip()
        context["person_type_filter"] = (
            self.request.GET.get("person_type") or ""
        ).strip().upper()
        context["state_uf_filter"] = (
            self.request.GET.get("state_uf") or ""
        ).strip().upper()
        context["person_type_choices"] = Participant.PersonType.choices
        context["state_choices"] = Unit.BrazilianState.choices
        context["can_prepare_participant"] = (
            self.company.active
            and self.membership.roles.filter(
                active=True,
                role__in=(
                    MembershipRole.Role.ADMINISTRATOR,
                    MembershipRole.Role.REGISTRATION,
                ),
            ).exists()
        )
        return context


class ParticipantCreateView(CompanyAccessMixin, FormView):
    """Create a participant directly for the active company."""

    template_name = "participants/participant_form.html"
    form_class = ParticipantForm

    def check_company_permissions(self, request: HttpRequest) -> None:
        """Only a registration operator or company administrator may add one."""

        require_registration_access(request.user, self.company.pk)

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["company_id"] = self.company.pk
        return kwargs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        context["company"] = self.company
        context["is_editing"] = False
        return context

    def form_valid(self, form: ParticipantForm) -> HttpResponse:
        try:
            participant = create_participant(
                user=self.request.user,
                company_id=self.company.pk,
                **_service_kwargs_from_form(form),
            )
        except ValidationError as error:
            _apply_validation_error(form, error)
            return self.form_invalid(form)

        messages.success(self.request, "Participante cadastrado com sucesso.")
        return redirect(
            "participants:detail",
            company_id=self.company.pk,
            participant_id=participant.pk,
        )


class ParticipantUpdateView(CompanyAccessMixin, FormView):
    """Update an existing company-scoped participant."""

    template_name = "participants/participant_form.html"
    form_class = ParticipantForm

    def check_company_permissions(self, request: HttpRequest) -> None:
        require_registration_access(request.user, self.company.pk)

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        self.participant_obj: Participant | None = None
        return super().dispatch(request, *args, **kwargs)

    def _get_participant(self) -> Participant:
        if self.participant_obj is None:
            self.participant_obj = get_object_or_404(
                Participant.objects.filter(company=self.company),
                pk=self.kwargs["participant_id"],
            )
        return self.participant_obj

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["company_id"] = self.company.pk
        kwargs["instance"] = self._get_participant()
        return kwargs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        context["company"] = self.company
        context["participant"] = self._get_participant()
        context["is_editing"] = True
        return context

    def form_valid(self, form: ParticipantForm) -> HttpResponse:
        participant_obj = self._get_participant()
        try:
            participant = update_participant(
                user=self.request.user,
                company_id=self.company.pk,
                participant_id=participant_obj.pk,
                active=bool(form.cleaned_data.get("active", True)),
                **_service_kwargs_from_form(form),
            )
        except ValidationError as error:
            _apply_validation_error(form, error)
            return self.form_invalid(form)

        messages.success(self.request, "Participante atualizado com sucesso.")
        return redirect(
            "participants:detail",
            company_id=self.company.pk,
            participant_id=participant.pk,
        )


class ParticipantDetailView(CompanyAccessMixin, DetailView):
    """Show participant identification data and linked rural properties."""

    template_name = "participants/participant_detail.html"
    context_object_name = "participant"
    pk_url_kwarg = "participant_id"

    def get_queryset(self) -> QuerySet[Participant]:
        return Participant.objects.filter(company=self.company).select_related(
            "company", "created_by"
        )

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        participant: Participant = self.object
        role_allowed = self.membership.roles.filter(
            active=True,
            role__in=(MembershipRole.Role.ADMINISTRATOR, MembershipRole.Role.REGISTRATION),
        ).exists()
        participant_farms, participant_farms_area_ha = get_participant_farms_summary(
            self.request.user,
            self.company,
            participant,
        )
        context.update(
            {
                "company": self.company,
                "can_prepare_participant": self.company.active and role_allowed,
                "participant_farms": participant_farms,
                "participant_farms_area_ha": participant_farms_area_ha,
            }
        )
        return context
