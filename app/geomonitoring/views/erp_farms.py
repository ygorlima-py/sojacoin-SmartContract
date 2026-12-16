"""Thin Django views for ERP farm (`FarmProperty`) management inside a `Company`."""

from datetime import timedelta
from typing import Any

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views import View

from geomonitoring.exceptions import FarmPropertyError, GeomonitoringError
from geomonitoring.forms import ErpFarmPropertyForm
from geomonitoring.services import (
    create_farm_property,
    delete_farm_property,
    get_erp_farm_detail,
    get_erp_monitoring_dashboard,
    sync_farms_climate,
    update_farm_property,
)
from geomonitoring.views.mixins import ErpGeomonitoringContextMixin
from integrations.satellite_types import SatelliteDateRange, SatelliteIntegrationError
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
        company_participants = Participant.objects.filter(company=self.company).order_by("name")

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
        return Participant.objects.filter(company=self.company, pk=int(raw_id)).first()

    def get(self, request: HttpRequest, company_id: int) -> HttpResponse:
        preselected = self._get_preselected_participant(request)
        initial: dict[str, Any] = {}
        if preselected is not None:
            initial["participant"] = preselected.pk

        form = ErpFarmPropertyForm(company=self.company, initial=initial)
        context = self.get_context_data(form=form, farm=None, is_edit=False)
        return render(request, self.template_name, context)

    def post(self, request: HttpRequest, company_id: int) -> HttpResponse:
        form = ErpFarmPropertyForm(request.POST, company=self.company)
        if form.is_valid():
            participant = form.cleaned_data.get("participant")
            try:
                farm = create_farm_property(
                    request.user,
                    form.to_service_input(),
                    company_id=self.company.pk,
                    participant=participant,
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
        detail = get_erp_farm_detail(request.user, self.company, farm_id)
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
            "producer_name": farm.producer_name,
            "state_registration": farm.state_registration,
            "car_code": farm.car_code,
            "car_status": farm.car_status,
            "state_uf": farm.state_uf,
            "municipality": farm.municipality,
            "latitude": f"{farm.location.y:.6f}" if farm.location is not None else None,
            "longitude": f"{farm.location.x:.6f}" if farm.location is not None else None,
        }
        form = ErpFarmPropertyForm(company=self.company, initial=initial)
        context = self.get_context_data(form=form, farm=farm, is_edit=True)
        return render(request, self.template_name, context)

    def post(self, request: HttpRequest, company_id: int, farm_id: int) -> HttpResponse:
        detail = get_erp_farm_detail(request.user, self.company, farm_id)
        farm = detail.farm
        form = ErpFarmPropertyForm(request.POST, company=self.company)

        if form.is_valid():
            participant = form.cleaned_data.get("participant")
            try:
                updated = update_farm_property(
                    request.user,
                    farm,
                    form.to_service_input(),
                    participant=participant,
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


class ErpFarmClimateRefreshView(ErpGeomonitoringContextMixin, View):
    """Fetch recent farm-level rainfall and temperature observations on demand."""

    require_manage_access = False

    def post(self, request: HttpRequest, company_id: int, farm_id: int) -> HttpResponse:
        detail = get_erp_farm_detail(request.user, self.company, farm_id)
        end_date = timezone.localdate()
        start_date = end_date - timedelta(days=21)
        try:
            saved_count, skipped_count = sync_farms_climate(
                [detail.farm],
                SatelliteDateRange(start_date=start_date, end_date=end_date),
                split_weekly=True,
            )
        except (SatelliteIntegrationError, GeomonitoringError) as exc:
            messages.error(
                request,
                _("Não foi possível atualizar os dados climáticos agora: %(error)s")
                % {"error": str(exc)},
            )
        else:
            if skipped_count > 0:
                messages.warning(
                    request,
                    _("Cadastre a coordenada da fazenda ou ao menos um talhão para consultar o clima."),
                )
            elif saved_count > 0:
                messages.success(
                    request,
                    _("Série climática semanal atualizada até hoje."),
                )
            else:
                messages.info(
                    request,
                    _("Nenhum novo registro climático disponível para o período recente."),
                )
        return redirect(
            "geomonitoring:erp_farm_detail",
            company_id=self.company.pk,
            farm_id=farm_id,
        )
