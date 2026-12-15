"""Thin Django views for ERP plot (`FieldPlot`) upload, drawing, editing, and download."""

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import FileResponse, Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.views import View

from geomonitoring.exceptions import GeomonitoringError
from geomonitoring.forms import FieldPlotDrawForm, FieldPlotEditForm, FieldPlotUploadForm
from geomonitoring.models import ComplianceCheck
from geomonitoring.services import (
    create_field_plots_from_geojson,
    delete_field_plot,
    get_erp_farm_detail,
    get_erp_plot_detail,
    import_field_plots_from_file,
    run_plot_compliance_check,
    set_plot_monitoring_active,
    update_field_plot,
)
from geomonitoring.views.mixins import ErpGeomonitoringContextMixin


def _add_validation_errors(form, exc: ValidationError) -> None:
    """Attach Django ValidationError messages to form non-field errors without returning 500."""
    for message in exc.messages:
        form.add_error(None, message)


class ErpPlotCreateView(ErpGeomonitoringContextMixin, View):
    """Add one or more plots to a company farm via geospatial file upload or map drawing."""

    template_name = "geomonitoring/erp_plot_create.html"
    require_manage_access = True

    def get(self, request: HttpRequest, company_id: int, farm_id: int) -> HttpResponse:
        farm_detail = get_erp_farm_detail(request.user, self.company, farm_id)
        active_mode = request.GET.get("mode", "upload")
        if active_mode not in ("upload", "draw"):
            active_mode = "upload"

        context = self.get_context_data(
            farm_detail=farm_detail,
            farm=farm_detail.farm,
            upload_form=FieldPlotUploadForm(),
            draw_form=FieldPlotDrawForm(),
            active_mode=active_mode,
        )
        return render(request, self.template_name, context)

    def post(self, request: HttpRequest, company_id: int, farm_id: int) -> HttpResponse:
        farm_detail = get_erp_farm_detail(request.user, self.company, farm_id)
        farm = farm_detail.farm
        mode = request.POST.get("mode", "upload")
        if mode not in ("upload", "draw"):
            mode = "upload"

        upload_form = (
            FieldPlotUploadForm(request.POST, request.FILES)
            if mode == "upload"
            else FieldPlotUploadForm()
        )
        draw_form = (
            FieldPlotDrawForm(request.POST)
            if mode == "draw"
            else FieldPlotDrawForm()
        )

        if mode == "upload" and upload_form.is_valid():
            try:
                result = import_field_plots_from_file(
                    request.user,
                    upload_form.cleaned_data["geo_file"],
                    farm_property=farm,
                    company_id=self.company.pk,
                    custom_name=upload_form.cleaned_data.get("custom_name", ""),
                    is_monitoring_active=bool(upload_form.cleaned_data.get("is_monitoring_active")),
                )
            except GeomonitoringError as exc:
                upload_form.add_error(None, exc.message)
            except ValidationError as exc:
                _add_validation_errors(upload_form, exc)
            else:
                return self._redirect_after_create(request, farm.pk, result)

        elif mode == "draw" and draw_form.is_valid():
            try:
                result = create_field_plots_from_geojson(
                    request.user,
                    draw_form.cleaned_data["geojson_payload"],
                    farm_property=farm,
                    company_id=self.company.pk,
                    custom_name=draw_form.cleaned_data.get("custom_name", ""),
                    is_monitoring_active=bool(draw_form.cleaned_data.get("is_monitoring_active")),
                )
            except GeomonitoringError as exc:
                draw_form.add_error(None, exc.message)
            except ValidationError as exc:
                _add_validation_errors(draw_form, exc)
            else:
                return self._redirect_after_create(request, farm.pk, result)

        context = self.get_context_data(
            farm_detail=farm_detail,
            farm=farm,
            upload_form=upload_form,
            draw_form=draw_form,
            active_mode=mode,
        )
        return render(request, self.template_name, context, status=400)

    def _redirect_after_create(
        self,
        request: HttpRequest,
        farm_id: int,
        result,
    ) -> HttpResponse:
        """Flash summary feedback (including auto-compliance status) and redirect."""
        if result.created_count == 1:
            plot = result.plots[0]
            base_msg = _("Talhão \"%(name)s\" salvo com %(area)s ha.") % {
                "name": plot.name,
                "area": f"{plot.area_ha:.2f}",
            }
            if result.blocked_count > 0:
                messages.warning(
                    request,
                    f"{base_msg} "
                    + _("Atenção: checagem automática detectou sobreposição impeditiva."),
                )
            elif result.warning_count > 0:
                messages.warning(
                    request,
                    f"{base_msg} "
                    + _("Checagem automática registrou alerta socioambiental."),
                )
            else:
                messages.success(request, base_msg)
            return redirect(
                "geomonitoring:erp_plot_detail",
                company_id=self.company.pk,
                plot_id=plot.pk,
            )

        summary_msg = _(
            "%(count)s talhões importados com sucesso (%(area)s ha no total)."
        ) % {"count": result.created_count, "area": f"{result.total_area_ha:.2f}"}
        if result.blocked_count > 0 or result.warning_count > 0:
            messages.warning(
                request,
                f"{summary_msg} "
                + _(
                    "Conformidade automática: %(blocked)s com bloqueio, %(warning)s com alerta."
                )
                % {"blocked": result.blocked_count, "warning": result.warning_count},
            )
        else:
            messages.success(request, summary_msg)
        return redirect(
            "geomonitoring:erp_farm_detail",
            company_id=self.company.pk,
            farm_id=farm_id,
        )


class ErpPlotDetailView(ErpGeomonitoringContextMixin, View):
    """Display one company `FieldPlot` with satellite map, area, and NDVI controls."""

    template_name = "geomonitoring/erp_plot_detail.html"
    require_manage_access = False

    def get(self, request: HttpRequest, company_id: int, plot_id: int) -> HttpResponse:
        detail = get_erp_plot_detail(request.user, self.company, plot_id)
        context = self.get_context_data(detail=detail, plot=detail.plot)
        return render(request, self.template_name, context)


class ErpPlotUpdateView(ErpGeomonitoringContextMixin, View):
    """Edit metadata, farm assignment, NDVI toggle, or redrawn polygon of a `FieldPlot`."""

    template_name = "geomonitoring/erp_plot_edit.html"
    require_manage_access = True

    def get(self, request: HttpRequest, company_id: int, plot_id: int) -> HttpResponse:
        detail = get_erp_plot_detail(request.user, self.company, plot_id)
        plot = detail.plot
        initial = {
            "name": plot.name,
            "farm_property": plot.farm_property_id,
            "is_monitoring_active": plot.is_monitoring_active,
        }
        form = FieldPlotEditForm(
            user=request.user,
            company=self.company,
            initial=initial,
        )
        context = self.get_context_data(form=form, detail=detail, plot=plot)
        return render(request, self.template_name, context)

    def post(self, request: HttpRequest, company_id: int, plot_id: int) -> HttpResponse:
        detail = get_erp_plot_detail(request.user, self.company, plot_id)
        plot = detail.plot
        form = FieldPlotEditForm(
            request.POST,
            user=request.user,
            company=self.company,
        )

        if form.is_valid():
            geojson_payload = (form.cleaned_data.get("geojson_payload") or "").strip() or None
            try:
                updated = update_field_plot(
                    request.user,
                    plot,
                    name=form.cleaned_data["name"],
                    farm_property=form.cleaned_data["farm_property"],
                    is_monitoring_active=bool(form.cleaned_data.get("is_monitoring_active")),
                    geojson_payload=geojson_payload,
                )
            except GeomonitoringError as exc:
                form.add_error(None, exc.message)
            except ValidationError as exc:
                _add_validation_errors(form, exc)
            else:
                messages.success(request, _("Talhão atualizado com sucesso."))
                return redirect(
                    "geomonitoring:erp_plot_detail",
                    company_id=self.company.pk,
                    plot_id=updated.pk,
                )

        context = self.get_context_data(form=form, detail=detail, plot=plot)
        return render(request, self.template_name, context, status=400)


class ErpPlotToggleMonitoringView(ErpGeomonitoringContextMixin, View):
    """Toggle periodic 7-day NDVI monitoring for one `FieldPlot`."""

    require_manage_access = True

    def post(self, request: HttpRequest, company_id: int, plot_id: int) -> HttpResponse:
        detail = get_erp_plot_detail(request.user, self.company, plot_id)
        plot = detail.plot
        updated = set_plot_monitoring_active(
            request.user,
            plot,
            active=not plot.is_monitoring_active,
        )
        status_msg = (
            _("Monitoramento NDVI ativado para \"%(name)s\".")
            if updated.is_monitoring_active
            else _("Monitoramento NDVI pausado para \"%(name)s\".")
        )
        messages.success(request, status_msg % {"name": updated.name})
        return redirect(
            "geomonitoring:erp_plot_detail",
            company_id=self.company.pk,
            plot_id=updated.pk,
        )


class ErpPlotRunComplianceView(ErpGeomonitoringContextMixin, View):
    """Run an on-demand PostGIS compliance check for one company `FieldPlot`."""

    require_manage_access = False

    def post(self, request: HttpRequest, company_id: int, plot_id: int) -> HttpResponse:
        detail = get_erp_plot_detail(request.user, self.company, plot_id)
        plot = detail.plot

        try:
            result = run_plot_compliance_check(
                request.user,
                plot,
                origin=ComplianceCheck.Origin.MANUAL,
            )
        except GeomonitoringError as exc:
            messages.error(request, exc.message)
        else:
            if result.status == ComplianceCheck.Status.BLOCKED:
                messages.error(
                    request,
                    _("Verificação concluída: sobreposição impeditiva detectada para \"%(name)s\".")
                    % {"name": plot.name},
                )
            elif result.status == ComplianceCheck.Status.WARNING:
                messages.warning(
                    request,
                    _("Verificação concluída com alerta para \"%(name)s\".") % {"name": plot.name},
                )
            else:
                messages.success(
                    request,
                    _("Verificação concluída: \"%(name)s\" está conforme nas camadas ativas.")
                    % {"name": plot.name},
                )

        return redirect(
            "geomonitoring:erp_plot_detail",
            company_id=self.company.pk,
            plot_id=plot.pk,
        )


class ErpPlotSourceFileDownloadView(ErpGeomonitoringContextMixin, View):
    """Serve the stored original geospatial upload for an authorized company plot."""

    require_manage_access = False

    def get(self, request: HttpRequest, company_id: int, plot_id: int) -> HttpResponse:
        detail = get_erp_plot_detail(request.user, self.company, plot_id)
        plot = detail.plot
        if not plot.source_file:
            raise Http404("Este talhão não possui arquivo geoespacial anexado.")

        try:
            handle = plot.source_file.open("rb")
        except FileNotFoundError as exc:
            raise Http404("Arquivo original não encontrado no armazenamento.") from exc

        filename = plot.source_file.name.rsplit("/", maxsplit=1)[-1]
        return FileResponse(handle, as_attachment=True, filename=filename)


class ErpPlotDeleteView(ErpGeomonitoringContextMixin, View):
    """Confirm and delete a company `FieldPlot`."""

    template_name = "geomonitoring/erp_plot_confirm_delete.html"
    require_manage_access = True

    def get(self, request: HttpRequest, company_id: int, plot_id: int) -> HttpResponse:
        detail = get_erp_plot_detail(request.user, self.company, plot_id)
        context = self.get_context_data(detail=detail, plot=detail.plot)
        return render(request, self.template_name, context)

    def post(self, request: HttpRequest, company_id: int, plot_id: int) -> HttpResponse:
        detail = get_erp_plot_detail(request.user, self.company, plot_id)
        plot = detail.plot
        farm_id = plot.farm_property_id
        plot_name = plot.name
        delete_field_plot(request.user, plot)
        messages.success(
            request,
            _("Talhão \"%(name)s\" excluído com sucesso.") % {"name": plot_name},
        )
        return redirect(
            "geomonitoring:erp_farm_detail",
            company_id=self.company.pk,
            farm_id=farm_id,
        )
