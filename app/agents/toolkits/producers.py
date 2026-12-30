"""Read-only producer (participant) toolkit for AI agents."""

from __future__ import annotations

from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q, QuerySet

from agents.exceptions import AgentPermissionError, AgentValidationError
from agents.toolkits.base import BaseDomainToolkit
from barter.models import CPR, BarterOrder, TradingContract
from companies.models import CompanyMembership, Unit
from companies.rules.permissions import get_assigned_unit_ids
from geomonitoring.services import get_participant_farms_summary
from participants.models import Participant
from participants.services.registration import create_participant, update_participant
from utils.identifiers import normalize_cnpj

_VALID_STATUS_FILTERS = frozenset({"active", "inactive", "all"})
_VALID_PERSON_TYPES = frozenset(Participant.PersonType.values)
_VALID_STATES = frozenset(choice[0] for choice in Unit.BrazilianState.choices)
_MAX_DETAIL_FARMS = 10


def _user_display_name(user: Any) -> str:
    """Return a readable user display label without exposing sensitive metadata."""

    if user is None:
        return ""
    profile = getattr(user, "profile", None)
    full_name = (getattr(profile, "full_name", "") or "").strip() if profile else ""
    if full_name:
        return f"{full_name} (@{user.username})"
    return f"@{user.username}"


def _visible_unit_names(
    participant: Participant,
    *,
    is_business: bool,
    restricted_unit_ids: set[int] | None,
) -> list[str]:
    """Return linked branch names respecting SELECTED_UNITS visibility boundaries."""

    if not is_business:
        return []

    units = participant.units.all()
    if restricted_unit_ids is not None:
        return sorted(
            unit.name for unit in units if unit.pk in restricted_unit_ids
        )
    return sorted(unit.name for unit in units)


def _serialize_producer_summary(
    participant: Participant,
    *,
    is_business: bool,
    restricted_unit_ids: set[int] | None,
) -> dict[str, Any]:
    """Serialize one participant row into a compact list item."""

    item: dict[str, Any] = {
        "id": participant.pk,
        "name": participant.name,
        "trade_name": participant.trade_name,
        "person_type": participant.person_type,
        "person_type_label": participant.get_person_type_display(),
        "document": participant.formatted_document,
        "city": participant.city,
        "state_uf": participant.state_uf,
        "active": participant.active,
    }
    if is_business:
        item["unit_names"] = _visible_unit_names(
            participant,
            is_business=True,
            restricted_unit_ids=restricted_unit_ids,
        )
        item["responsible_name"] = _user_display_name(participant.responsible_user)
    return item


def _build_search_filter(query: str) -> Q:
    """Match producer name, trade name, city, email, or normalized CPF/CNPJ."""

    filters = (
        Q(name__icontains=query)
        | Q(trade_name__icontains=query)
        | Q(city__icontains=query)
        | Q(email__icontains=query)
    )
    normalized_doc = normalize_cnpj(query)
    if normalized_doc:
        filters = filters | Q(document__icontains=normalized_doc)
    return filters


class ProducerToolkit(BaseDomainToolkit):
    """Permissive toolkit exposing ``list()``, ``get()``, ``create()``, and ``update()``."""

    def _base_queryset(self) -> QuerySet[Participant]:
        """Return participant queryset pre-scoped to the active company and membership."""

        queryset = Participant.objects.select_related(
            "responsible_user",
            "responsible_user__profile",
        ).prefetch_related("units")
        return self.scoped_participants(queryset)

    def _restricted_unit_ids(self) -> set[int] | None:
        if (
            self.ctx.is_business_workspace
            and self.ctx.visibility_scope
            == CompanyMembership.VisibilityScope.SELECTED_UNITS
        ):
            return get_assigned_unit_ids(self.ctx.membership)
        return None

    def list(
        self,
        *,
        search: str | None = None,
        status: str = "active",
        person_type: str | None = None,
        state_uf: str | None = None,
        unit_id: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Search and paginate visible producers without leaking out-of-scope records."""

        clean_status = (status or "active").strip().lower()
        if clean_status not in _VALID_STATUS_FILTERS:
            raise AgentValidationError(
                "Status inválido. Use 'active', 'inactive' ou 'all'."
            )

        clean_person_type: str | None = None
        if person_type is not None and str(person_type).strip():
            clean_person_type = str(person_type).strip().upper()
            if clean_person_type not in _VALID_PERSON_TYPES:
                raise AgentValidationError(
                    "Tipo de pessoa inválido. Use 'PF' ou 'PJ'."
                )

        clean_state_uf: str | None = None
        if state_uf is not None and str(state_uf).strip():
            clean_state_uf = str(state_uf).strip().upper()
            if clean_state_uf not in _VALID_STATES:
                raise AgentValidationError("UF inválida para filtro de produtor.")

        if unit_id is not None and (
            isinstance(unit_id, bool) or not isinstance(unit_id, int) or unit_id < 1
        ):
            raise AgentValidationError("O identificador da unidade deve ser um inteiro positivo.")

        bounded_limit = self.clamp_limit(limit)
        restricted_unit_ids = self._restricted_unit_ids()
        if (
            unit_id is not None
            and restricted_unit_ids is not None
            and unit_id not in restricted_unit_ids
        ):
            # Prevent probing unassigned branches via M2M joins on multi-unit producers.
            return {
                "total_matching": 0,
                "returned": 0,
                "truncated": False,
                "items": [],
            }

        qs = self._base_queryset()

        if clean_status == "active":
            qs = qs.filter(active=True)
        elif clean_status == "inactive":
            qs = qs.filter(active=False)

        if clean_person_type is not None:
            qs = qs.filter(person_type=clean_person_type)
        if clean_state_uf is not None:
            qs = qs.filter(state_uf=clean_state_uf)
        if unit_id is not None:
            qs = qs.filter(units__id=unit_id).distinct()

        clean_search = (search or "").strip()
        if clean_search:
            qs = qs.filter(_build_search_filter(clean_search))

        total_matching = qs.count()
        rows = list(qs.order_by("name", "pk")[:bounded_limit])

        is_business = self.ctx.is_business_workspace
        items = [
            _serialize_producer_summary(
                row,
                is_business=is_business,
                restricted_unit_ids=restricted_unit_ids,
            )
            for row in rows
        ]
        return {
            "total_matching": total_matching,
            "returned": len(items),
            "truncated": total_matching > len(items),
            "items": items,
        }

    def get(self, *, participant_id: int) -> dict[str, Any]:
        """Return a detailed dossier for one visible producer or fail neutrally."""

        if (
            isinstance(participant_id, bool)
            or not isinstance(participant_id, int)
            or participant_id < 1
        ):
            raise AgentValidationError(
                "O identificador do produtor deve ser um inteiro positivo."
            )

        participant = self.get_object_or_not_found(
            self._base_queryset(),
            pk=participant_id,
        )

        is_business = self.ctx.is_business_workspace
        restricted_unit_ids = self._restricted_unit_ids()
        data = _serialize_producer_summary(
            participant,
            is_business=is_business,
            restricted_unit_ids=restricted_unit_ids,
        )
        data.update(
            {
                "phone": participant.phone,
                "email": participant.email,
                "postal_code": participant.formatted_postal_code,
                "street_address": participant.street_address,
                "address_number": participant.address_number,
                "neighborhood": participant.neighborhood,
                "notes": participant.notes,
                "has_wallet": bool(participant.wallet_address_normalized),
                "farms_summary": self._farms_summary(participant),
                "operations_summary": self._operations_summary(participant),
            }
        )
        return data

    def create(
        self,
        *,
        name: str,
        document: str,
        postal_code: str,
        street_address: str,
        address_number: str,
        neighborhood: str,
        city: str,
        state_uf: str,
        person_type: str = Participant.PersonType.INDIVIDUAL,
        trade_name: str = "",
        phone: str = "",
        email: str = "",
        notes: str = "",
        active: bool = True,
        unit_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        """Create a producer via ``create_participant`` under ``can_manage_producers``."""

        self.require_permission("can_manage_producers")
        try:
            participant = create_participant(
                user=self.ctx.user,
                company_id=self.ctx.company_id,
                person_type=person_type,
                name=name,
                trade_name=trade_name,
                document=document,
                phone=phone,
                email=email,
                postal_code=postal_code,
                street_address=street_address,
                address_number=address_number,
                neighborhood=neighborhood,
                city=city,
                state_uf=state_uf,
                notes=notes,
                active=active,
                unit_ids=unit_ids,
            )
        except PermissionDenied as exc:
            raise AgentPermissionError(str(exc)) from exc
        except ValidationError as exc:
            raise AgentValidationError(self.format_validation_error(exc)) from exc

        participant = (
            self._base_queryset().filter(pk=participant.pk).first() or participant
        )
        return {
            "id": participant.pk,
            "name": participant.name,
            "document": participant.formatted_document,
            "producer": _serialize_producer_summary(
                participant,
                is_business=self.ctx.is_business_workspace,
                restricted_unit_ids=self._restricted_unit_ids(),
            ),
        }

    def update(
        self,
        *,
        participant_id: int,
        person_type: str | None = None,
        name: str | None = None,
        trade_name: str | None = None,
        document: str | None = None,
        phone: str | None = None,
        email: str | None = None,
        postal_code: str | None = None,
        street_address: str | None = None,
        address_number: str | None = None,
        neighborhood: str | None = None,
        city: str | None = None,
        state_uf: str | None = None,
        notes: str | None = None,
        active: bool | None = None,
        unit_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        """Patch a visible producer via ``update_participant`` under ``can_manage_producers``."""

        self.require_permission("can_manage_producers")
        clean_id = self.validate_positive_id(
            participant_id,
            "O identificador do produtor deve ser um inteiro positivo.",
        )
        existing = self.get_object_or_not_found(self._base_queryset(), pk=clean_id)

        merged: dict[str, Any] = {
            "person_type": existing.person_type if person_type is None else person_type,
            "name": existing.name if name is None else name,
            "trade_name": existing.trade_name if trade_name is None else trade_name,
            "document": existing.document if document is None else document,
            "phone": existing.phone if phone is None else phone,
            "email": existing.email if email is None else email,
            "postal_code": existing.postal_code if postal_code is None else postal_code,
            "street_address": (
                existing.street_address if street_address is None else street_address
            ),
            "address_number": (
                existing.address_number if address_number is None else address_number
            ),
            "neighborhood": (
                existing.neighborhood if neighborhood is None else neighborhood
            ),
            "city": existing.city if city is None else city,
            "state_uf": existing.state_uf if state_uf is None else state_uf,
            "notes": existing.notes if notes is None else notes,
            "active": existing.active if active is None else bool(active),
        }
        before_snapshot = {
            "person_type": existing.person_type,
            "name": existing.name,
            "trade_name": existing.trade_name,
            "document": existing.formatted_document,
            "phone": existing.phone,
            "email": existing.email,
            "postal_code": existing.formatted_postal_code,
            "street_address": existing.street_address,
            "address_number": existing.address_number,
            "neighborhood": existing.neighborhood,
            "city": existing.city,
            "state_uf": existing.state_uf,
            "notes": existing.notes,
            "active": existing.active,
        }

        try:
            updated = update_participant(
                user=self.ctx.user,
                company_id=self.ctx.company_id,
                participant_id=existing.pk,
                wallet_address=existing.wallet_address,
                unit_ids=unit_ids,
                **merged,
            )
        except PermissionDenied as exc:
            raise AgentPermissionError(str(exc)) from exc
        except ValidationError as exc:
            raise AgentValidationError(self.format_validation_error(exc)) from exc

        updated = self._base_queryset().filter(pk=updated.pk).first() or updated
        after_snapshot = {
            "person_type": updated.person_type,
            "name": updated.name,
            "trade_name": updated.trade_name,
            "document": updated.formatted_document,
            "phone": updated.phone,
            "email": updated.email,
            "postal_code": updated.formatted_postal_code,
            "street_address": updated.street_address,
            "address_number": updated.address_number,
            "neighborhood": updated.neighborhood,
            "city": updated.city,
            "state_uf": updated.state_uf,
            "notes": updated.notes,
            "active": updated.active,
        }
        changes = {
            field: {"before": before_snapshot[field], "after": after_snapshot[field]}
            for field in after_snapshot
            if before_snapshot[field] != after_snapshot[field]
        }
        return {
            "id": updated.pk,
            "name": updated.name,
            "document": updated.formatted_document,
            "changes": changes,
            "producer": _serialize_producer_summary(
                updated,
                is_business=self.ctx.is_business_workspace,
                restricted_unit_ids=self._restricted_unit_ids(),
            ),
        }

    def _farms_summary(self, participant: Participant) -> dict[str, Any]:
        """Summarize rural properties visible to the active member for this producer."""

        farm_rows, total_area_ha = get_participant_farms_summary(
            self.ctx.user,
            self.ctx.company,
            participant,
        )
        shown_rows = farm_rows[:_MAX_DETAIL_FARMS]
        return {
            "count": len(farm_rows),
            "total_area_ha": float(total_area_ha),
            "truncated": len(farm_rows) > len(shown_rows),
            "items": [
                {
                    "id": row.farm.pk,
                    "name": row.farm.name,
                    "car_status": row.farm.car_status,
                    "car_status_label": row.farm.get_car_status_display(),
                    "plot_count": row.plot_count,
                    "area_ha": float(row.total_area_ha),
                }
                for row in shown_rows
            ],
        }

    def _operations_summary(self, participant: Participant) -> dict[str, int]:
        """Count visible Barter operations linked to this producer."""

        active_orders = self.scoped_queryset(
            BarterOrder.objects.filter(
                participant=participant,
                status__in=(
                    BarterOrder.Status.ACTIVE,
                    BarterOrder.Status.PARTIAL_DELIVERY,
                    BarterOrder.Status.DEFAULTED,
                ),
            )
        ).count()
        open_cprs = self.scoped_queryset(
            CPR.objects.filter(
                participant=participant,
                status__in=(
                    CPR.Status.OPEN,
                    CPR.Status.PARTIAL,
                    CPR.Status.OVERDUE,
                ),
            )
        ).count()
        active_contracts = self.scoped_queryset(
            TradingContract.objects.filter(
                participant=participant,
                status__in=(
                    TradingContract.Status.ACTIVE,
                    TradingContract.Status.PARTIAL_DELIVERY,
                    TradingContract.Status.DELIVERED,
                ),
            )
        ).count()
        return {
            "active_orders": active_orders,
            "open_cprs": open_cprs,
            "active_contracts": active_contracts,
        }
