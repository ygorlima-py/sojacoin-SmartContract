"""Thin Django views for ERP plot (`FieldPlot`) upload, drawing, editing, and download."""

from datetime import date

from celery.result import AsyncResult
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import FileResponse, Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views import View

from config.celery import app as celery_app
from geomonitoring.exceptions import GeomonitoringError
from geomonitoring.forms import FieldPlotDrawForm, FieldPlotEditForm, FieldPlotUploadForm
from geomonitoring.models import ComplianceCheck
from geomonitoring.services import (
    clear_active_season_job,
    compare_previous_seasons,
    create_field_plots_from_geojson,
    delete_field_plot,
    get_erp_farm_detail,
    get_erp_plot_detail,
    has_missing_season_windows,
    import_field_plots_from_file,
    record_season_comparison_preference,
    resolve_live_season_job,
    run_plot_compliance_check,
    serialize_season_comparison,
    set_active_season_job,
    set_plot_monitoring_active,
    update_field_plot,
)
from geomonitoring.services.optical_tiles import (
    VALID_OPTICAL_TILE_INDICES,
    get_active_optical_tile_task_id,
    get_cached_plot_optical_tile_layer,
    get_plot_optical_tile_layer,
    list_plot_clean_optical_dates,
    resolve_optical_tile_window,
    set_active_optical_tile_task_id,
)
from geomonitoring.services.season_history import ACTIVE_CELERY_STATES
from geomonitoring.tasks import compare_previous_seasons_task, fetch_optical_tile_layer_task
from geomonitoring.types import ActiveSeasonJob, SeasonWindowConfig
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


class ErpPlotDetailView(ErpGeomonitoringContextMixin, View):
    """Display one company `FieldPlot` with satellite map, area, and NDVI controls."""

    template_name = "geomonitoring/erp_plot_detail.html"
    require_manage_access = False

    def get(self, request: HttpRequest, company_id: int, plot_id: int) -> HttpResponse:
        detail = get_erp_plot_detail(request.user, self.company, plot_id)
        clean_optical_dates = list_plot_clean_optical_dates(detail.plot)
        context = self.get_context_data(
            detail=detail,
            plot=detail.plot,
            clean_optical_dates=clean_optical_dates,
        )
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
        clean_optical_dates = list_plot_clean_optical_dates(detail.plot)
        context = self.get_context_data(
            detail=detail,
            plot=detail.plot,
            clean_optical_dates=clean_optical_dates,
        )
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
    """Return cached multi-season curves immediately or queue an async Celery fetch."""

    require_manage_access = False
    SEASON_STEP_DAYS = 21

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
        live_job = resolve_live_season_job(plot.pk)
        if live_job is not None and live_job.status in ACTIVE_CELERY_STATES:
            status_url = reverse(
                "geomonitoring:erp_task_status",
                kwargs={"company_id": self.company.pk, "task_id": live_job.task_id},
            )
            return JsonResponse(
                {
                    "status": live_job.status,
                    "task_id": live_job.task_id,
                    "status_url": status_url,
                    "seasons_back": live_job.seasons_back,
                    "season_start": live_job.season_start,
                    "season_end": live_job.season_end,
                },
                status=202,
            )

        has_missing = has_missing_season_windows(
            plot,
            seasons_back=seasons_back,
            window=window,
            step_days=self.SEASON_STEP_DAYS,
        )
        run_sync = (not force_refresh and not has_missing) or bool(
            getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False)
        )

        if run_sync:
            try:
                comparison = compare_previous_seasons(
                    plot,
                    seasons_back=seasons_back,
                    window=window,
                    step_days=self.SEASON_STEP_DAYS,
                    force_refresh=force_refresh,
                )
            except (SatelliteIntegrationError, GeomonitoringError) as exc:
                return JsonResponse({"error": str(exc)}, status=502)

            payload = serialize_season_comparison(comparison, window)
            record_season_comparison_preference(
                plot.pk,
                seasons_back=seasons_back,
                season_start=f"{window.start_month:02d}-{window.start_day:02d}",
                season_end=f"{window.end_month:02d}-{window.end_day:02d}",
            )
            payload["status"] = "SUCCESS"
            return JsonResponse(payload)

        start_str = f"{window.start_month:02d}-{window.start_day:02d}"
        end_str = f"{window.end_month:02d}-{window.end_day:02d}"
        async_result = compare_previous_seasons_task.delay(
            plot.pk,
            seasons_back=seasons_back,
            season_start=start_str,
            season_end=end_str,
            step_days=self.SEASON_STEP_DAYS,
            force_refresh=force_refresh,
            company_id=self.company.pk,
        )
        set_active_season_job(
            plot.pk,
            ActiveSeasonJob(
                task_id=async_result.id,
                company_id=self.company.pk,
                seasons_back=seasons_back,
                season_start=start_str,
                season_end=end_str,
                status="PENDING",
            ),
        )
        status_url = reverse(
            "geomonitoring:erp_task_status",
            kwargs={"company_id": self.company.pk, "task_id": async_result.id},
        )
        return JsonResponse(
            {
                "status": "PENDING",
                "task_id": async_result.id,
                "status_url": status_url,
            },
            status=202,
        )


class ErpPlotOpticalTilesView(ErpGeomonitoringContextMixin, View):
    """Return an on-demand GEE XYZ tile descriptor for a plot optical index and date."""

    require_manage_access = False

    def get(self, request: HttpRequest, company_id: int, plot_id: int) -> JsonResponse:
        detail = get_erp_plot_detail(request.user, self.company, plot_id)
        plot = detail.plot

        raw_index = (request.GET.get("index") or "ndvi").strip().lower()
        if raw_index not in VALID_OPTICAL_TILE_INDICES:
            return JsonResponse(
                {"error": _("Índice óptico inválido.")},
                status=400,
            )

        raw_date = (request.GET.get("date") or "").strip()
        if raw_date:
            try:
                obs_date = date.fromisoformat(raw_date)
            except ValueError:
                return JsonResponse(
                    {"error": _("Data inválida. Use o formato YYYY-MM-DD.")},
                    status=400,
                )
        else:
            clean_dates = list_plot_clean_optical_dates(plot, limit=1)
            if not clean_dates:
                return JsonResponse(
                    {"error": _("Nenhuma leitura óptica limpa disponível para este talhão.")},
                    status=404,
                )
            obs_date = date.fromisoformat(clean_dates[0]["date"])

        cached = get_cached_plot_optical_tile_layer(
            plot,
            observation_date=obs_date,
            index_name=raw_index,  # type: ignore[arg-type]
        )
        if cached is not None:
            data = cached.model_dump(mode="json")
            data["status"] = "SUCCESS"
            return JsonResponse(data)

        if getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
            try:
                payload = get_plot_optical_tile_layer(
                    plot,
                    observation_date=obs_date,
                    index_name=raw_index,  # type: ignore[arg-type]
                )
            except SatelliteIntegrationError as exc:
                return JsonResponse({"error": str(exc)}, status=503)

            if payload is None:
                return JsonResponse(
                    {"error": _("Nenhuma cena Sentinel-2 limpa encontrada para esta data.")},
                    status=404,
                )
            data = payload.model_dump(mode="json")
            data["status"] = "SUCCESS"
            return JsonResponse(data)

        window = resolve_optical_tile_window(plot, obs_date)
        task_id = get_active_optical_tile_task_id(plot.pk, window, raw_index)
        if task_id:
            existing_state = AsyncResult(task_id, app=celery_app).state
            if existing_state not in ACTIVE_CELERY_STATES:
                task_id = None

        if not task_id:
            async_result = fetch_optical_tile_layer_task.delay(
                plot.pk,
                observation_date_iso=obs_date.isoformat(),
                index_name=raw_index,
                company_id=self.company.pk,
            )
            task_id = async_result.id
            set_active_optical_tile_task_id(plot.pk, window, raw_index, task_id)

        status_url = reverse(
            "geomonitoring:erp_task_status",
            kwargs={"company_id": self.company.pk, "task_id": task_id},
        )
        return JsonResponse(
            {
                "status": "PENDING",
                "task_id": task_id,
                "status_url": status_url,
            },
            status=202,
        )


class ErpCeleryTaskStatusView(ErpGeomonitoringContextMixin, View):
    """Lightweight polling endpoint returning status and serialized result for a Celery task."""

    require_manage_access = False

    def get(self, request: HttpRequest, company_id: int, task_id: str) -> JsonResponse:
        async_result = AsyncResult(task_id, app=celery_app)
        state = async_result.state

        if state == "SUCCESS":
            result = async_result.result
            if isinstance(result, dict):
                result_company_id = result.get("company_id")
                if result_company_id is not None and result_company_id != self.company.pk:
                    return JsonResponse(
                        {"error": _("Tarefa não encontrada para esta empresa.")},
                        status=404,
                    )
                if result.get("plot_id"):
                    clear_active_season_job(int(result["plot_id"]), task_id=task_id)
            return JsonResponse(
                {
                    "status": "SUCCESS",
                    "task_id": task_id,
                    "result": result,
                }
            )

        if state in {"FAILURE", "REVOKED"}:
            error_message = (
                str(async_result.result)
                if async_result.result is not None
                else _("Erro ao processar tarefa em segundo plano.")
            )
            return JsonResponse(
                {
                    "status": "FAILURE",
                    "task_id": task_id,
                    "error": error_message,
                }
            )

        return JsonResponse(
            {
                "status": state,
                "task_id": task_id,
            }
        )
