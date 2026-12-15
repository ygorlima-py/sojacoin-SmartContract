"""Thin Django views for ERP plot (`FieldPlot`) upload, drawing, editing, and download."""

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import FileResponse, Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.views import View

from geomonitoring.exceptions import GeomonitoringError
from geomonitoring.forms import FieldPlotDrawForm, FieldPlotEditForm, FieldPlotUploadForm
from geomonitoring.models import ComplianceCheck
from geomonitoring.services import (
    compare_previous_seasons,
    create_field_plots_from_geojson,
    delete_field_plot,
    get_erp_farm_detail,
    get_erp_plot_detail,
    import_field_plots_from_file,
    run_plot_compliance_check,
    set_plot_monitoring_active,
    update_field_plot,
)
from geomonitoring.types import SeasonWindowConfig
from geomonitoring.views.mixins import ErpGeomonitoringContextMixin
from integrations.satellite_types import SatelliteIntegrationError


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


class ErpPlotSeasonComparisonView(ErpGeomonitoringContextMixin, View):
    """Return JSON multi-season optical comparison curves on demand for one `FieldPlot`."""

    require_manage_access = False

    def get(self, request: HttpRequest, company_id: int, plot_id: int) -> JsonResponse:
        detail = get_erp_plot_detail(request.user, self.company, plot_id)
        plot = detail.plot

        raw_seasons = (request.GET.get("seasons_back") or "5").strip()
        try:
            seasons_back = max(1, min(10, int(raw_seasons)))
        except ValueError:
            return JsonResponse(
                {"error": _("Quantidade de safras inválida.")},
                status=400,
            )

        season_start = (request.GET.get("season_start") or "").strip()
        season_end = (request.GET.get("season_end") or "").strip()
        try:
            window = (
                SeasonWindowConfig.from_strings(season_start, season_end)
                if season_start and season_end
                else SeasonWindowConfig.from_settings()
            )
        except ValueError:
            return JsonResponse(
                {"error": _("Janela de safra inválida. Use o formato MM-DD.")},
                status=400,
            )

        force_refresh = request.GET.get("force_refresh", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        try:
            comparison = compare_previous_seasons(
                plot,
                seasons_back=seasons_back,
                window=window,
                force_refresh=force_refresh,
            )
        except (SatelliteIntegrationError, GeomonitoringError) as exc:
            return JsonResponse({"error": str(exc)}, status=502)

        seasons_payload = []
        for curve in comparison.seasons:
            start_date = curve.season.start_date
            points = []
            for obs in curve.observations:
                points.append(
                    {
                        "day_of_season": (obs.observed_at - start_date).days,
                        "date": obs.observed_at.isoformat(),
                        "label": obs.observed_at.strftime("%d/%m/%Y"),
                        "ndvi": float(obs.ndvi_mean) if obs.ndvi_mean is not None else None,
                        "ndre": float(obs.ndre_mean) if obs.ndre_mean is not None else None,
                        "evi": float(obs.evi_mean) if obs.evi_mean is not None else None,
                        "valid_pixel_pct": (
                            float(obs.valid_pixel_pct)
                            if obs.valid_pixel_pct is not None
                            else None
                        ),
                    }
                )
            seasons_payload.append(
                {
                    "label": curve.season.label,
                    "start_date": curve.season.start_date.isoformat(),
                    "end_date": curve.season.end_date.isoformat(),
                    "peak_ndvi": float(curve.peak_ndvi) if curve.peak_ndvi is not None else None,
                    "peak_ndvi_date": (
                        curve.peak_ndvi_date.isoformat() if curve.peak_ndvi_date else None
                    ),
                    "mean_ndvi": float(curve.mean_ndvi) if curve.mean_ndvi is not None else None,
                    "usable_observations": curve.usable_observations,
                    "points": points,
                }
            )

        return JsonResponse(
            {
                "plot_id": plot.pk,
                "window": {
                    "start": f"{window.start_month:02d}-{window.start_day:02d}",
                    "end": f"{window.end_month:02d}-{window.end_day:02d}",
                },
                "seasons": seasons_payload,
            }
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


class ErpPlotSeasonComparisonView(ErpGeomonitoringContextMixin, View):
    """Return JSON multi-season optical comparison curves on demand for one `FieldPlot`."""

    require_manage_access = False

    def get(self, request: HttpRequest, company_id: int, plot_id: int) -> JsonResponse:
        detail = get_erp_plot_detail(request.user, self.company, plot_id)
        plot = detail.plot

        raw_seasons = (request.GET.get("seasons_back") or "5").strip()
        try:
            seasons_back = max(1, min(10, int(raw_seasons)))
        except ValueError:
            return JsonResponse(
                {"error": _("Quantidade de safras inválida.")},
                status=400,
            )

        season_start = (request.GET.get("season_start") or "").strip()
        season_end = (request.GET.get("season_end") or "").strip()
        try:
            window = (
                SeasonWindowConfig.from_strings(season_start, season_end)
                if season_start and season_end
                else SeasonWindowConfig.from_settings()
            )
        except ValueError:
            return JsonResponse(
                {"error": _("Janela de safra inválida. Use o formato MM-DD.")},
                status=400,
            )

        force_refresh = request.GET.get("force_refresh", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        try:
            comparison = compare_previous_seasons(
                plot,
                seasons_back=seasons_back,
                window=window,
                force_refresh=force_refresh,
            )
        except (SatelliteIntegrationError, GeomonitoringError) as exc:
            return JsonResponse({"error": str(exc)}, status=502)

        seasons_payload = []
        for curve in comparison.seasons:
            start_date = curve.season.start_date
            points = []
            for obs in curve.observations:
                points.append(
                    {
                        "day_of_season": (obs.observed_at - start_date).days,
                        "date": obs.observed_at.isoformat(),
                        "label": obs.observed_at.strftime("%d/%m/%Y"),
                        "ndvi": float(obs.ndvi_mean) if obs.ndvi_mean is not None else None,
                        "ndre": float(obs.ndre_mean) if obs.ndre_mean is not None else None,
                        "evi": float(obs.evi_mean) if obs.evi_mean is not None else None,
                        "valid_pixel_pct": (
                            float(obs.valid_pixel_pct)
                            if obs.valid_pixel_pct is not None
                            else None
                        ),
                    }
                )
            seasons_payload.append(
                {
                    "label": curve.season.label,
                    "start_date": curve.season.start_date.isoformat(),
                    "end_date": curve.season.end_date.isoformat(),
                    "peak_ndvi": float(curve.peak_ndvi) if curve.peak_ndvi is not None else None,
                    "peak_ndvi_date": (
                        curve.peak_ndvi_date.isoformat() if curve.peak_ndvi_date else None
                    ),
                    "mean_ndvi": float(curve.mean_ndvi) if curve.mean_ndvi is not None else None,
                    "usable_observations": curve.usable_observations,
                    "points": points,
                }
            )

        return JsonResponse(
            {
                "plot_id": plot.pk,
                "window": {
                    "start": f"{window.start_month:02d}-{window.start_day:02d}",
                    "end": f"{window.end_month:02d}-{window.end_day:02d}",
                },
                "seasons": seasons_payload,
            }
        )
