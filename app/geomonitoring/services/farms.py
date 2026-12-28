"""Domain services for creating, updating, and deleting `FarmProperty` records.

Enforces authorization via `geomonitoring.rules`, cleanly separates standalone
monitoring (creator + free-text `producer_name`) from ERP mode (`company` +
optional `participant`), and validates geographic reference coordinates.
"""

from decimal import Decimal
import math
from typing import Any

from django.contrib.auth.models import AbstractBaseUser
from django.contrib.gis.geos import Point
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from companies.models import Unit
from companies.rules.permissions import (
    can_membership_see_participant,
    resolve_unit_for_membership,
)
from companies.services.ownership import resolve_assigned_responsible_user
from geomonitoring.exceptions import FarmPropertyError
from geomonitoring.models import FarmProperty
from geomonitoring.rules import require_farm_access, resolve_monitoring_context
from geomonitoring.types import FarmDeletionResult, FarmPropertyInput
from participants.models import Participant

TARGET_SRID = 4326
_UNSET: Any = object()


def create_farm_property(
    actor: AbstractBaseUser | None,
    payload: FarmPropertyInput,
    *,
    company_id: int | None = None,
    participant: Participant | None = None,
    unit: Unit | None = None,
    responsible_user: AbstractBaseUser | None = None,
) -> FarmProperty:
    """Create a validated `FarmProperty` in either standalone or ERP mode."""
    context = resolve_monitoring_context(
        actor,
        company_id=company_id,
        participant=participant,
        manage=True,
    )
    resolved_unit: Unit | None = None
    resolved_responsible = context.user
    if context.is_erp_mode and context.membership is not None:
        resolved_responsible = resolve_assigned_responsible_user(
            company=context.company,
            actor=context.user,
            submitted_user=responsible_user,
        )
        try:
            resolved_unit = resolve_unit_for_membership(context.membership, unit)
        except ValidationError as exc:
            raise FarmPropertyError(
                "; ".join(exc.messages),
                code="invalid_unit",
            ) from exc
    elif unit is not None:
        raise PermissionDenied(
            "Não é possível vincular filial no modo de monitoramento avulso."
        )

    farm_name = _validate_farm_name(payload.name)
    location = _build_farm_location(payload.latitude, payload.longitude)

    farm = FarmProperty(
        created_by=context.user,
        responsible_user=resolved_responsible,
        company=context.company,
        unit=resolved_unit,
        participant=context.participant,
        producer_name=(payload.producer_name or "").strip(),
        name=farm_name,
        state_registration=(payload.state_registration or "").strip(),
        car_code=(payload.car_code or "").strip(),
        car_status=payload.car_status or FarmProperty.CarStatus.NOT_INFORMED,
        municipality=(payload.municipality or "").strip(),
        state_uf=(payload.state_uf or "").strip(),
        location=location,
    )
    _clean_and_save_farm(farm)
    return farm


def update_farm_property(
    actor: AbstractBaseUser | None,
    farm_property: FarmProperty,
    payload: FarmPropertyInput,
    *,
    participant: Participant | None = _UNSET,
    unit: Unit | None = _UNSET,
    responsible_user: AbstractBaseUser | None = _UNSET,
) -> FarmProperty:
    """Update an existing `FarmProperty` after verifying management authorization."""
    context = require_farm_access(actor, farm_property, manage=True)
    farm_name = _validate_farm_name(payload.name)
    location = _build_farm_location(payload.latitude, payload.longitude)

    if (
        responsible_user is not _UNSET
        and context.is_erp_mode
        and context.company is not None
    ):
        farm_property.responsible_user = resolve_assigned_responsible_user(
            company=context.company,
            actor=context.user,
            submitted_user=responsible_user,
            current_user=farm_property.responsible_user,
        )

    if participant is not _UNSET:
        _validate_participant_for_farm(farm_property, participant)
        if (
            participant is not None
            and context.membership is not None
            and not can_membership_see_participant(context.membership, participant)
        ):
            raise PermissionDenied("Você não tem acesso ao produtor informado.")
        farm_property.participant = participant

    if unit is not _UNSET and context.is_erp_mode and context.membership is not None:
        try:
            farm_property.unit = resolve_unit_for_membership(context.membership, unit)
        except ValidationError as exc:
            raise FarmPropertyError(
                "; ".join(exc.messages),
                code="invalid_unit",
            ) from exc

    farm_property.name = farm_name
    farm_property.producer_name = (payload.producer_name or "").strip()
    farm_property.state_registration = (payload.state_registration or "").strip()
    farm_property.car_code = (payload.car_code or "").strip()
    farm_property.car_status = payload.car_status or FarmProperty.CarStatus.NOT_INFORMED
    farm_property.municipality = (payload.municipality or "").strip()
    farm_property.state_uf = (payload.state_uf or "").strip()
    farm_property.location = location

    _clean_and_save_farm(farm_property)
    return farm_property


def delete_farm_property(
    actor: AbstractBaseUser | None,
    farm_property: FarmProperty,
    *,
    unlink_plots: bool = False,
) -> FarmDeletionResult:
    """Delete a `FarmProperty`, protecting linked `FieldPlot` integrity across modes.

    - Raises `FarmPropertyError` (`farm_has_plots`) if plots exist and `unlink_plots=False`.
    - In standalone mode with `unlink_plots=True`, detaches plots (`farm_property=None`)
      so they remain available as loose plots before deleting the farm.
    - In ERP mode, refuses to orphan plots without a farm (`cannot_orphan_erp_plots`).
    """
    require_farm_access(actor, farm_property, manage=True)

    with transaction.atomic():
        linked_plots = farm_property.field_plots.select_for_update()
        linked_count = linked_plots.count()

        if linked_count > 0:
            if not unlink_plots:
                raise FarmPropertyError(
                    "Esta fazenda possui talhões vinculados. Remova ou desvincule os talhões antes de excluir.",
                    code="farm_has_plots",
                )
            if farm_property.company_id is not None:
                raise FarmPropertyError(
                    "No modo empresa, não é permitido desvincular talhões sem fazenda. "
                    "Transfira ou remova os talhões antes de excluir a fazenda.",
                    code="cannot_orphan_erp_plots",
                )
            linked_plots.update(farm_property=None)

        farm_id = farm_property.pk
        farm_name = farm_property.name
        farm_property.delete()

    return FarmDeletionResult(
        farm_id=farm_id,
        farm_name=farm_name,
        unlinked_plot_count=linked_count if unlink_plots else 0,
    )


def _validate_farm_name(raw_name: str) -> str:
    """Ensure the farm name is non-empty after whitespace normalization."""
    cleaned = (raw_name or "").strip()
    if not cleaned:
        raise FarmPropertyError(
            "Informe o nome da fazenda ou propriedade rural.",
            code="missing_farm_name",
        )
    return cleaned


def _validate_participant_for_farm(
    farm_property: FarmProperty,
    participant: Participant | None,
) -> None:
    """Ensure a new participant link respects standalone vs ERP company isolation."""
    if participant is None:
        return
    if farm_property.company_id is None:
        raise PermissionDenied(
            "Fazendas no modo avulso não podem ser vinculadas a um participante da blockchain."
        )
    if participant.company_id != farm_property.company_id:
        raise PermissionDenied(
            "O produtor participante selecionado pertence a outra empresa."
        )


def _build_farm_location(
    latitude: float | Decimal | None,
    longitude: float | Decimal | None,
) -> Point | None:
    """Validate optional latitude/longitude pair and convert it to a WGS84 Point."""
    if latitude is None and longitude is None:
        return None
    if latitude is None or longitude is None:
        raise FarmPropertyError(
            "Informe tanto a latitude quanto a longitude para salvar a coordenada da fazenda.",
            code="incomplete_coordinates",
        )

    try:
        lat = float(latitude)
        lon = float(longitude)
    except (TypeError, ValueError) as exc:
        raise FarmPropertyError(
            "As coordenadas informadas para a fazenda são inválidas.",
            code="invalid_coordinates",
        ) from exc

    if not (math.isfinite(lat) and math.isfinite(lon)):
        raise FarmPropertyError(
            "As coordenadas da fazenda precisam ser números finitos.",
            code="invalid_coordinates",
        )

    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
        raise FarmPropertyError(
            "Latitude deve estar entre -90 e 90 e longitude entre -180 e 180.",
            code="coordinates_out_of_range",
        )

    return Point(lon, lat, srid=TARGET_SRID)


def _clean_and_save_farm(farm_property: FarmProperty) -> None:
    """Run Django model validation and persist inside an atomic database transaction."""
    try:
        farm_property.full_clean()
    except ValidationError as exc:
        first_message = "; ".join(exc.messages) or "Dados inválidos para a fazenda."
        raise FarmPropertyError(first_message, code="validation_error") from exc

    with transaction.atomic():
        farm_property.save()
