"""Domain services for creating, importing, updating, and deleting `FieldPlot` records.

Combines geospatial parsing (`geo_import`) with authorization (`rules`) and
atomic PostGIS persistence so single plots, batch multi-polygon files, and
Leaflet-drawn polygons share one consistent, safe workflow.
"""

from collections.abc import Sequence
from decimal import Decimal
import logging
from typing import Any

from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction

from geomonitoring.exceptions import FieldPlotError
from geomonitoring.models import ComplianceCheck, FarmProperty, FieldPlot
from geomonitoring.rules import require_plot_access, require_plot_target_farm
from geomonitoring.services.compliance import check_polygon_compliance
from geomonitoring.services.geo_import import parse_geo_file, parse_geojson_payload
from geomonitoring.services.satellite_sync import trigger_initial_plot_collection
from geomonitoring.types import GeoImportResult, ParsedFieldPlot, PlotCreationResult
from integrations.satellite_types import SatelliteProvider

_UNSET: Any = object()
MAX_PLOT_NAME_LENGTH = 120
logger = logging.getLogger(__name__)


def import_field_plots_from_file(
    actor: AbstractBaseUser | None,
    uploaded_file: Any,
    *,
    farm_property: FarmProperty | None = None,
    company_id: int | None = None,
    custom_name: str = "",
    plot_names: Sequence[str] | None = None,
    is_monitoring_active: bool = True,
    collect_initial_satellite: bool | None = None,
    satellite_provider: SatelliteProvider | None = None,
) -> PlotCreationResult:
    """Parse an uploaded geospatial file and persist 1 or N `FieldPlot` records atomically.

    Supports `.geojson`/`.json`, `.kml`, `.kmz`, and `.zip` Shapefiles. When multiple
    polygonal features exist in the file, creates one `FieldPlot` per feature inside
    a single database transaction while storing the source file once to save storage.
    """
    context = require_plot_target_farm(
        actor,
        farm_property=farm_property,
        company_id=company_id,
        manage=True,
    )
    import_result = parse_geo_file(uploaded_file)
    source_bytes = _read_uploaded_file_bytes(uploaded_file)

    return _persist_parsed_plots(
        creator=context.user,
        farm_property=farm_property,
        import_result=import_result,
        source_bytes=source_bytes,
        custom_name=custom_name,
        plot_names=plot_names,
        is_monitoring_active=is_monitoring_active,
        collect_initial_satellite=collect_initial_satellite,
        satellite_provider=satellite_provider,
    )


def create_field_plots_from_geojson(
    actor: AbstractBaseUser | None,
    geojson_payload: str | bytes | dict[str, Any],
    *,
    farm_property: FarmProperty | None = None,
    company_id: int | None = None,
    custom_name: str = "",
    plot_names: Sequence[str] | None = None,
    is_monitoring_active: bool = True,
    collect_initial_satellite: bool | None = None,
    satellite_provider: SatelliteProvider | None = None,
) -> PlotCreationResult:
    """Validate an external/Leaflet GeoJSON payload and persist 1 or N `FieldPlot` records."""
    context = require_plot_target_farm(
        actor,
        farm_property=farm_property,
        company_id=company_id,
        manage=True,
    )
    import_result = parse_geojson_payload(
        geojson_payload,
        source_format=FieldPlot.SourceFormat.DRAWN,
    )

    return _persist_parsed_plots(
        creator=context.user,
        farm_property=farm_property,
        import_result=import_result,
        source_bytes=None,
        custom_name=custom_name,
        plot_names=plot_names,
        is_monitoring_active=is_monitoring_active,
        collect_initial_satellite=collect_initial_satellite,
        satellite_provider=satellite_provider,
    )


def update_field_plot(
    actor: AbstractBaseUser | None,
    field_plot: FieldPlot,
    *,
    name: str | None = None,
    farm_property: FarmProperty | None = _UNSET,
    is_monitoring_active: bool | None = None,
    geojson_payload: str | bytes | dict[str, Any] | None = None,
    collect_initial_satellite: bool | None = None,
    satellite_provider: SatelliteProvider | None = None,
) -> FieldPlot:
    """Update metadata, farm association, NDVI monitoring toggle, or geometry of one plot."""
    context = require_plot_access(actor, field_plot, manage=True)

    if farm_property is not _UNSET:
        current_company_id = context.company.pk if context.company is not None else None
        require_plot_target_farm(
            actor,
            farm_property=farm_property,
            company_id=current_company_id,
            manage=True,
        )
        field_plot.farm_property = farm_property

    if name is not None:
        cleaned_name = name.strip()
        if not cleaned_name:
            raise FieldPlotError("O nome do talhão não pode ficar vazio.", code="missing_plot_name")
        field_plot.name = cleaned_name[:MAX_PLOT_NAME_LENGTH]

    if is_monitoring_active is not None:
        field_plot.is_monitoring_active = bool(is_monitoring_active)

    geometry_changed = geojson_payload is not None
    if geometry_changed:
        parsed_result = parse_geojson_payload(
            geojson_payload,
            source_format=FieldPlot.SourceFormat.DRAWN,
        )
        if parsed_result.is_batch:
            raise FieldPlotError(
                "A edição de um talhão aceita apenas uma geometria por vez.",
                code="multiple_geometries_not_allowed",
            )
        parsed_plot = parsed_result.plots[0]
        field_plot.geom = parsed_plot.geom
        field_plot.area_ha = parsed_plot.area_ha
        field_plot.source_format = FieldPlot.SourceFormat.DRAWN
        field_plot.season_comparison_cycles = None
        field_plot.season_comparison_start = ""
        field_plot.season_comparison_end = ""

    with transaction.atomic():
        _clean_and_save_plot(field_plot)
        if geometry_changed or not field_plot.compliance_checks.exists():
            check_polygon_compliance(
                field_plot.geom,
                actor=context.user,
                field_plot=field_plot,
                origin=ComplianceCheck.Origin.PLOT_SAVE,
                save=True,
            )

    from geomonitoring.services.insights import recompute_plot_insights

    recompute_plot_insights([field_plot])

    should_collect = _should_trigger_initial_collection(
        collect_initial_satellite=collect_initial_satellite,
        satellite_provider=satellite_provider,
    )
    if should_collect and (
        geometry_changed
        or (field_plot.is_monitoring_active and not field_plot.optical_observations.exists())
    ):
        _schedule_initial_satellite_collection(
            [field_plot],
            satellite_provider=satellite_provider,
        )
    return field_plot


def set_plot_monitoring_active(
    actor: AbstractBaseUser | None,
    field_plot: FieldPlot,
    *,
    active: bool,
) -> FieldPlot:
    """Enable or pause periodic 7-day NDVI monitoring for one `FieldPlot`."""
    return update_field_plot(actor, field_plot, is_monitoring_active=active)


def delete_field_plot(actor: AbstractBaseUser | None, field_plot: FieldPlot) -> int:
    """Delete an existing `FieldPlot` after verifying management access, returning its ID."""
    require_plot_access(actor, field_plot, manage=True)
    plot_id = field_plot.pk
    farm_id = field_plot.farm_property_id
    with transaction.atomic():
        field_plot.delete()
    if farm_id is not None:
        remaining = list(FieldPlot.objects.filter(farm_property_id=farm_id).order_by("pk"))
        if remaining:
            from geomonitoring.services.insights import recompute_plot_insights

            recompute_plot_insights(remaining)
    return plot_id


def _persist_parsed_plots(
    *,
    creator: AbstractBaseUser,
    farm_property: FarmProperty | None,
    import_result: GeoImportResult,
    source_bytes: bytes | None,
    custom_name: str,
    plot_names: Sequence[str] | None,
    is_monitoring_active: bool,
    collect_initial_satellite: bool | None = None,
    satellite_provider: SatelliteProvider | None = None,
) -> PlotCreationResult:
    """Persist all `ParsedFieldPlot` entries atomically and return `PlotCreationResult`."""
    resolved_names = _resolve_plot_names(
        plots=import_result.plots,
        custom_name=custom_name,
        plot_names=plot_names,
    )
    created_plots: list[FieldPlot] = []
    created_checks: list[ComplianceCheck] = []
    stored_file_name: str | None = None

    with transaction.atomic():
        for position, parsed_plot in enumerate(import_result.plots):
            plot = FieldPlot(
                created_by=creator,
                farm_property=farm_property,
                name=resolved_names[position],
                source_format=import_result.source_format,
                geom=parsed_plot.geom,
                area_ha=parsed_plot.area_ha,
                is_monitoring_active=bool(is_monitoring_active),
            )

            if source_bytes is not None:
                if stored_file_name is None:
                    plot.source_file.save(
                        import_result.filename,
                        ContentFile(source_bytes),
                        save=False,
                    )
                else:
                    # Reuse the saved private storage path across batch siblings to avoid duplicate copies.
                    plot.source_file.name = stored_file_name

            _clean_and_save_plot(plot)
            
            if stored_file_name is None and plot.source_file:
                stored_file_name = plot.source_file.name
                
            check_result = check_polygon_compliance(
                plot.geom,
                actor=creator,
                field_plot=plot,
                origin=ComplianceCheck.Origin.PLOT_SAVE,
                save=True,
            )
            
            if check_result.compliance_check is not None:
                created_checks.append(check_result.compliance_check)
            created_plots.append(plot)

    total_area_ha = sum((plot.area_ha for plot in created_plots), start=Decimal("0.0000"))

    from geomonitoring.services.insights import recompute_plot_insights

    recompute_plot_insights(created_plots)
    
    if _should_trigger_initial_collection(
        collect_initial_satellite=collect_initial_satellite,
        satellite_provider=satellite_provider,
    ):
        _schedule_initial_satellite_collection(
            created_plots,
            satellite_provider=satellite_provider,
        )

    return PlotCreationResult(
        plots=tuple(created_plots),
        source_format=import_result.source_format,
        total_area_ha=total_area_ha,
        compliance_checks=tuple(created_checks),
    )


def _should_trigger_initial_collection(
    *,
    collect_initial_satellite: bool | None,
    satellite_provider: SatelliteProvider | None,
) -> bool:
    """Determine whether initial satellite sync should run after saving/updating plots."""
    if collect_initial_satellite is not None:
        return collect_initial_satellite
    
    if satellite_provider is not None:
        return True
    return bool(getattr(settings, "GEOMONITORING_AUTO_COLLECT_ON_SAVE", False))


def _enqueue_initial_plot_collection(plot_ids: list[int]) -> None:
    """Dispatch initial satellite collection to the Celery worker."""
    from geomonitoring.tasks import collect_initial_plot_satellite_task

    try:
        collect_initial_plot_satellite_task.delay(plot_ids, window_days=90)
    except Exception as exc:
        logger.warning(
            "Failed to enqueue initial satellite collection for plots=%s: %s",
            plot_ids,
            exc,
        )


def _schedule_initial_satellite_collection(
    plots: Sequence[FieldPlot],
    *,
    satellite_provider: SatelliteProvider | None,
) -> None:
    """Run injected sync provider directly in tests or queue Celery task after commit."""
    if satellite_provider is not None:
        trigger_initial_plot_collection(plots, provider=satellite_provider)
        return

    plot_ids = [
        plot.pk
        for plot in plots
        if plot.pk is not None and plot.geom is not None and plot.is_monitoring_active
    ]
    if not plot_ids:
        return

    transaction.on_commit(lambda ids=plot_ids: _enqueue_initial_plot_collection(ids))


def _resolve_plot_names(
    *,
    plots: tuple[ParsedFieldPlot, ...],
    custom_name: str,
    plot_names: Sequence[str] | None,
) -> list[str]:
    """Compute validated final names for single or batch plot creation."""
    total = len(plots)
    cleaned_custom = (custom_name or "").strip()

    if plot_names is not None:
        if len(plot_names) != total:
            raise FieldPlotError(
                f"Foram informados {len(plot_names)} nomes, mas o arquivo contém {total} talhões.",
                code="plot_names_count_mismatch",
            )
        resolved: list[str] = []
        for idx, raw_name in enumerate(plot_names):
            cleaned = (raw_name or "").strip()
            if not cleaned:
                raise FieldPlotError(
                    f"Informe um nome válido para o talhão {idx + 1}.",
                    code="missing_plot_name",
                )
            resolved.append(cleaned[:MAX_PLOT_NAME_LENGTH])
        return resolved

    resolved = []
    for parsed in plots:
        if total == 1 and cleaned_custom:
            candidate = cleaned_custom
        elif parsed.suggested_name:
            candidate = parsed.suggested_name
        elif cleaned_custom:
            candidate = f"{cleaned_custom} {parsed.index}"
        else:
            candidate = f"Talhão {parsed.index}"
        resolved.append(candidate[:MAX_PLOT_NAME_LENGTH])
    return resolved


def _read_uploaded_file_bytes(uploaded_file: Any) -> bytes:
    """Rewind and read raw bytes from an uploaded file object for private media persistence."""
    if hasattr(uploaded_file, "seek"):
        try:
            uploaded_file.seek(0)
        except OSError:
            pass
    data = uploaded_file.read()
    if isinstance(data, str):
        return data.encode("utf-8")
    return data


def _clean_and_save_plot(field_plot: FieldPlot) -> None:
    """Validate a `FieldPlot` instance and persist it to PostGIS."""
    try:
        field_plot.full_clean()
    except ValidationError as exc:
        first_message = "; ".join(exc.messages) or "Dados inválidos para o talhão."
        raise FieldPlotError(first_message, code="validation_error") from exc
    field_plot.save()
