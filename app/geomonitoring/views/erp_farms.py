"""Thin Django views for ERP farm (`FarmProperty`) management inside a `Company`."""

from typing import Any

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views import View

from companies.rules.permissions import visible_participants_for_membership
from companies.services.ownership import resolve_form_responsible_user
from geomonitoring.exceptions import FarmPropertyError, GeomonitoringError
from geomonitoring.forms import ErpFarmPropertyForm
from geomonitoring.services import (
    create_farm_property,
    delete_farm_property,
    get_erp_farm_detail,
    get_erp_monitoring_dashboard,
    update_farm_property,
)
from geomonitoring.services.eudr_pdf import build_eudr_export_response
from geomonitoring.views.mixins import ErpGeomonitoringContextMixin
from participants.models import Participant


class ErpMonitoringDashboardView(ErpGeomonitoringContextMixin, View):
    """Display company farms, plots overview map, KPIs, and search/participant filters."""

    template_name = "geomonitoring/erp_dashboard.html"
    require_manage_access = False

    def get(self, request: HttpRequest, company_id: int) -> HttpResponse:
        search_query = request.GET.get("q", "")
        raw_participant = request.GET.get("participant", "").strip()
        participant_id = int(raw_participant) if raw_participant.isdigit() else None

        dashboard = get_erp_monitoring_dashboard(
            request.user,
            self.company,
            search_query=search_query,
            participant_id=participant_id,
        )
        company_participants = visible_participants_for_membership(
            self.monitoring_context.membership
        ).order_by("name")

        context = self.get_context_data(
            dashboard=dashboard,
            company_participants=company_participants,
        )
        return render(request, self.template_name, context)


class ErpFarmCreateView(ErpGeomonitoringContextMixin, View):
    """Create a new `FarmProperty` inside the active company workspace."""

    template_name = "geomonitoring/erp_farm_form.html"
    require_manage_access = True

    def _get_preselected_participant(self, request: HttpRequest) -> Participant | None:
        raw_id = request.GET.get("participant", "").strip()
        if not raw_id.isdigit():
            return None
        return visible_participants_for_membership(
            self.monitoring_context.membership
        ).filter(pk=int(raw_id)).first()

    def get(self, request: HttpRequest, company_id: int) -> HttpResponse:
        preselected = self._get_preselected_participant(request)
        initial: dict[str, Any] = {}
        if preselected is not None:
            initial["participant"] = preselected.pk

        form = ErpFarmPropertyForm(
            company=self.company,
            membership=self.monitoring_context.membership,
            initial=initial,
        )
        context = self.get_context_data(form=form, farm=None, is_edit=False)
        return render(request, self.template_name, context)

    def post(self, request: HttpRequest, company_id: int) -> HttpResponse:
        form = ErpFarmPropertyForm(
            request.POST,
            company=self.company,
            membership=self.monitoring_context.membership,
        )
        if form.is_valid():
            participant = form.cleaned_data.get("participant")
            unit = form.cleaned_data.get("unit")
            responsible_user = resolve_form_responsible_user(
                company=self.company,
                actor=request.user,
                form=form,
                raw_post_value=request.POST.get("responsible_user"),
            )
            try:
                farm = create_farm_property(
                    request.user,
                    form.to_service_input(),
                    company_id=self.company.pk,
                    participant=participant,
                    unit=unit,
                    responsible_user=responsible_user,
                )
            except GeomonitoringError as exc:
                form.add_error(None, exc.message)
            else:
                messages.success(request, _("Fazenda cadastrada com sucesso."))
                return redirect(
                    "geomonitoring:erp_farm_detail",
                    company_id=self.company.pk,
                    farm_id=farm.pk,
                )

        context = self.get_context_data(form=form, farm=None, is_edit=False)
        return render(request, self.template_name, context, status=400)


class ErpFarmDetailView(ErpGeomonitoringContextMixin, View):
    """Display one company farm, its Leaflet map, and its registered plots."""

    template_name = "geomonitoring/erp_farm_detail.html"
    require_manage_access = False

    def get(self, request: HttpRequest, company_id: int, farm_id: int) -> HttpResponse:
        raw_compare = request.GET.get("compare_plot", "").strip()
        compare_plot_id = int(raw_compare) if raw_compare.isdigit() else None
        detail = get_erp_farm_detail(
            request.user,
            self.company,
            farm_id,
            compare_plot_id=compare_plot_id,
        )
        context = self.get_context_data(detail=detail, farm=detail.farm)
        return render(request, self.template_name, context)


class ErpFarmUpdateView(ErpGeomonitoringContextMixin, View):
    """Update an existing company `FarmProperty` and optional coordinates."""

    template_name = "geomonitoring/erp_farm_form.html"
    require_manage_access = True

    def get(self, request: HttpRequest, company_id: int, farm_id: int) -> HttpResponse:
        detail = get_erp_farm_detail(request.user, self.company, farm_id)
        farm = detail.farm
        initial = {
            "name": farm.name,
            "participant": farm.participant_id,
            "unit": farm.unit_id,
            "responsible_user": farm.responsible_user_id,
            "producer_name": farm.producer_name,
            "state_registration": farm.state_registration,
            "car_code": farm.car_code,
            "car_status": farm.car_status,
            "state_uf": farm.state_uf,
            "municipality": farm.municipality,
            "latitude": f"{farm.location.y:.6f}" if farm.location is not None else None,
            "longitude": f"{farm.location.x:.6f}" if farm.location is not None else None,
        }
        form = ErpFarmPropertyForm(
            company=self.company,
            membership=self.monitoring_context.membership,
            current_responsible_user_id=farm.responsible_user_id,
            initial=initial,
        )
        context = self.get_context_data(form=form, farm=farm, is_edit=True)
        return render(request, self.template_name, context)

    def post(self, request: HttpRequest, company_id: int, farm_id: int) -> HttpResponse:
        detail = get_erp_farm_detail(request.user, self.company, farm_id)
        farm = detail.farm
        form = ErpFarmPropertyForm(
            request.POST,
            company=self.company,
            membership=self.monitoring_context.membership,
            current_responsible_user_id=farm.responsible_user_id,
        )

        if form.is_valid():
            participant = form.cleaned_data.get("participant")
            unit = form.cleaned_data.get("unit")
            responsible_user = resolve_form_responsible_user(
                company=self.company,
                actor=request.user,
                form=form,
                raw_post_value=request.POST.get("responsible_user"),
                current_user=farm.responsible_user,
            )
            try:
                updated = update_farm_property(
                    request.user,
                    farm,
                    form.to_service_input(),
                    participant=participant,
                    unit=unit,
                    responsible_user=responsible_user,
                )
            except GeomonitoringError as exc:
                form.add_error(None, exc.message)
            else:
                messages.success(request, _("Dados da fazenda atualizados."))
                return redirect(
                    "geomonitoring:erp_farm_detail",
                    company_id=self.company.pk,
                    farm_id=updated.pk,
                )

        context = self.get_context_data(form=form, farm=farm, is_edit=True)
        return render(request, self.template_name, context, status=400)


class ErpFarmDeleteView(ErpGeomonitoringContextMixin, View):
    """Confirm and delete an empty company `FarmProperty`."""

    template_name = "geomonitoring/erp_farm_confirm_delete.html"
    require_manage_access = True

    def get(self, request: HttpRequest, company_id: int, farm_id: int) -> HttpResponse:
        detail = get_erp_farm_detail(request.user, self.company, farm_id)
        context = self.get_context_data(detail=detail, farm=detail.farm)
        return render(request, self.template_name, context)

    def post(self, request: HttpRequest, company_id: int, farm_id: int) -> HttpResponse:
        detail = get_erp_farm_detail(request.user, self.company, farm_id)
        farm = detail.farm
        try:
            result = delete_farm_property(request.user, farm, unlink_plots=False)
        except FarmPropertyError as exc:
            messages.error(request, exc.message)
            return redirect(
                reverse(
                    "geomonitoring:erp_farm_detail",
                    kwargs={"company_id": self.company.pk, "farm_id": farm.pk},
                )
            )

        messages.success(
            request,
            _("Fazenda \"%(name)s\" excluída com sucesso.") % {"name": result.farm_name},
        )
        return redirect("geomonitoring:erp_dashboard", company_id=self.company.pk)


class ErpFarmEudrExportView(ErpGeomonitoringContextMixin, View):
    """Download TRACES GeoJSON, EUDR PDF report, or combined ZIP for one scoped farm."""

    require_manage_access = False

    def get(self, request: HttpRequest, company_id: int, farm_id: int) -> HttpResponse:
        try:
            detail = get_erp_farm_detail(request.user, self.company, farm_id)
        except PermissionDenied as exc:
            raise Http404() from exc
        farm = detail.farm
        return build_eudr_export_response(
            [farm],
            scope_type="farm",
            reference_label=farm.name,
            base_slug=farm.name,
            export_format=request.GET.get("format", "zip"),
        )
