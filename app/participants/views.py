"""Company participant management views."""

from __future__ import annotations

from typing import Any

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.views.generic import DetailView, FormView, ListView

from companies.models import MembershipRole
from companies.rules.company_access import CompanyAccessMixin
from companies.rules.role_access import require_registration_access
from geomonitoring.services import get_participant_farms_summary

from .forms import ParticipantForm
from .models import Participant
from .services import create_participant


class ParticipantListView(CompanyAccessMixin, ListView):
    """List participants within the company authorized by the URL."""

    template_name = "participants/participant_list.html"
    context_object_name = "participants"
    paginate_by = 30

    def get_queryset(self) -> QuerySet[Participant]:
        """Keep company scoping in the database query."""

        return Participant.objects.filter(company=self.company).select_related(
            "created_by"
        )

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Expose the company and registration capability."""

        context = super().get_context_data(**kwargs)
        context["company"] = self.company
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
        """Supply the URL-authorized company for duplicate checks."""

        kwargs = super().get_form_kwargs()
        kwargs["company_id"] = self.company.pk
        return kwargs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Expose the active company to the form template."""

        context = super().get_context_data(**kwargs)
        context["company"] = self.company
        return context

    def form_valid(self, form: ParticipantForm) -> HttpResponse:
        """Create a participant through the domain service."""

        try:
            participant = create_participant(
                user=self.request.user,
                company_id=self.company.pk,
                name=form.cleaned_data["name"],
                email=form.cleaned_data.get("email", ""),
                wallet_address=form.cleaned_data.get("wallet_address", ""),
            )
        except ValidationError as error:
            if hasattr(error, "message_dict"):
                for field, errors in error.message_dict.items():
                    if field in form.fields:
                        for message in errors:
                            form.add_error(field, message)
                    else:
                        for message in errors:
                            form.add_error(None, message)
            else:
                for message in error.messages:
                    form.add_error(None, message)
            return self.form_invalid(form)

        messages.success(self.request, "Participante cadastrado com sucesso.")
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
        """Prevent reading a participant from another company."""

        return Participant.objects.filter(company=self.company).select_related(
            "company", "created_by"
        )

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Expose participant farms and registration permissions."""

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
