"""Company-scoped direct participant registration and update services."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction as db_transaction

from companies.models import Company, CompanyMembership, Unit
from companies.rules.permissions import (
    can_membership_see_participant,
    effective_visibility_scope,
    get_assigned_unit_ids,
    require_module_permission,
)
from companies.services.ownership import (
    resolve_assigned_responsible_user,
    transfer_participant_portfolio,
)
from utils.identifiers import (
    is_valid_cnpj,
    is_valid_cpf,
    is_valid_wallet_address,
    normalize_cnpj,
    normalize_postal_code,
    normalize_wallet_address,
)

from ..models import Participant


_VALID_STATES = {choice[0] for choice in Unit.BrazilianState.choices}


def _validate_participant_payload(
    *,
    company_id: int,
    person_type: str,
    name: str,
    trade_name: str = "",
    document: str = "",
    phone: str = "",
    email: str = "",
    postal_code: str = "",
    street_address: str = "",
    address_number: str = "",
    neighborhood: str = "",
    city: str = "",
    state_uf: str = "",
    wallet_address: str = "",
    notes: str = "",
    active: bool = True,
    exclude_participant_id: int | None = None,
) -> dict[str, Any]:
    """Validate and normalize participant fields for create and update."""

    clean_person_type = (person_type or "").strip().upper()
    if clean_person_type not in {
        Participant.PersonType.INDIVIDUAL,
        Participant.PersonType.COMPANY,
    }:
        raise ValidationError({"person_type": "Selecione Pessoa Física ou Pessoa Jurídica."})

    clean_name = (name or "").strip()
    if not clean_name:
        raise ValidationError({"name": "Informe o nome ou razão social do participante."})

    clean_document = normalize_cnpj(document) if (document or "").strip() else ""
    if not clean_document:
        raise ValidationError({"document": "Informe o CPF ou CNPJ."})
    if clean_person_type == Participant.PersonType.INDIVIDUAL and not is_valid_cpf(clean_document):
        raise ValidationError({"document": "Informe um CPF válido (11 dígitos)."})
    if clean_person_type == Participant.PersonType.COMPANY and not is_valid_cnpj(clean_document):
        raise ValidationError({"document": "Informe um CNPJ válido (14 caracteres)."})

    duplicate_doc_qs = Participant.objects.filter(
        company_id=company_id,
        document=clean_document,
    )
    if exclude_participant_id is not None:
        duplicate_doc_qs = duplicate_doc_qs.exclude(pk=exclude_participant_id)
    if duplicate_doc_qs.exists():
        raise ValidationError(
            {"document": "Já existe um participante com este CPF/CNPJ nesta empresa."}
        )

    clean_email = (email or "").strip().casefold()
    if clean_email:
        try:
            Participant._meta.get_field("email").clean(clean_email, None)
        except ValidationError as error:
            raise ValidationError({"email": "Informe um e-mail válido."}) from error

    clean_postal_code = normalize_postal_code(postal_code)
    if len(clean_postal_code) != 8:
        raise ValidationError({"postal_code": "Informe um CEP válido com 8 dígitos."})

    clean_street = (street_address or "").strip()
    if not clean_street:
        raise ValidationError({"street_address": "Informe o endereço."})

    clean_number = (address_number or "").strip()
    if not clean_number:
        raise ValidationError({"address_number": "Informe o número ou S/N."})

    clean_neighborhood = (neighborhood or "").strip()
    if not clean_neighborhood:
        raise ValidationError({"neighborhood": "Informe o bairro ou localidade."})

    clean_city = (city or "").strip()
    if not clean_city:
        raise ValidationError({"city": "Informe o município."})

    clean_state = (state_uf or "").strip().upper()
    if clean_state not in _VALID_STATES:
        raise ValidationError({"state_uf": "Selecione uma UF válida."})

    raw_wallet = (wallet_address or "").strip()
    normalized_wallet = ""
    if raw_wallet:
        normalized_wallet = normalize_wallet_address(raw_wallet)
        if not is_valid_wallet_address(normalized_wallet):
            raise ValidationError({"wallet_address": "Informe uma carteira EVM válida."})
        duplicate_wallet_qs = Participant.objects.filter(
            company_id=company_id,
            wallet_address_normalized=normalized_wallet,
        )
        if exclude_participant_id is not None:
            duplicate_wallet_qs = duplicate_wallet_qs.exclude(pk=exclude_participant_id)
        if duplicate_wallet_qs.exists():
            raise ValidationError(
                {"wallet_address": "Esta carteira já está cadastrada nesta empresa."}
            )

    return {
        "person_type": clean_person_type,
        "name": clean_name,
        "trade_name": (trade_name or "").strip(),
        "document": clean_document,
        "phone": (phone or "").strip(),
        "email": clean_email,
        "postal_code": clean_postal_code,
        "street_address": clean_street,
        "address_number": clean_number,
        "neighborhood": clean_neighborhood,
        "city": clean_city,
        "state_uf": clean_state,
        "wallet_address": normalized_wallet,
        "notes": (notes or "").strip(),
        "active": bool(active),
    }


def _resolve_participant_units(
    membership: CompanyMembership,
    unit_ids: Collection[int] | None,
    *,
    is_create: bool,
) -> list[Unit] | None:
    """Resolve and validate Unit links according to the member's visibility scope."""

    scope = effective_visibility_scope(membership)
    if scope == CompanyMembership.VisibilityScope.ALL_UNITS:
        if unit_ids is None:
            return None
        requested = {int(uid) for uid in unit_ids}
        units = list(
            Unit.objects.filter(company_id=membership.company_id, active=True, pk__in=requested)
        )
        if len(units) != len(requested):
            raise ValidationError({"units": "Uma das unidades informadas não pertence à empresa."})
        return units

    assigned_ids = get_assigned_unit_ids(membership, active_units_only=True)
    if unit_ids is None or (is_create and not list(unit_ids)):
        return list(
            Unit.objects.filter(company_id=membership.company_id, active=True, pk__in=assigned_ids)
        )

    requested = {int(uid) for uid in unit_ids}
    if not requested.issubset(assigned_ids):
        raise PermissionDenied("Você não tem acesso para vincular uma das unidades informadas.")
    if not requested and assigned_ids:
        raise ValidationError({"units": "Selecione ao menos uma das suas unidades para este produtor."})
    return list(
        Unit.objects.filter(company_id=membership.company_id, active=True, pk__in=requested)
    )


def create_participant(
    *,
    user: AbstractBaseUser,
    company_id: int,
    person_type: str = Participant.PersonType.INDIVIDUAL,
    name: str,
    trade_name: str = "",
    document: str,
    phone: str = "",
    email: str = "",
    postal_code: str,
    street_address: str,
    address_number: str,
    neighborhood: str,
    city: str,
    state_uf: str,
    wallet_address: str = "",
    notes: str = "",
    active: bool = True,
    unit_ids: Collection[int] | None = None,
    responsible_user: AbstractBaseUser | None = None,
) -> Participant:
    """Create a participant registered directly by an authorized company member."""

    membership = require_module_permission(user, company_id, "can_manage_producers")
    resolved_units = _resolve_participant_units(membership, unit_ids, is_create=True)

    with db_transaction.atomic():
        company = Company.objects.select_for_update().get(
            pk=membership.company_id,
            active=True,
        )
        resolved_responsible = resolve_assigned_responsible_user(
            company=company,
            actor=user,
            submitted_user=responsible_user,
        )
        cleaned = _validate_participant_payload(
            company_id=company.pk,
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
            wallet_address=wallet_address,
            notes=notes,
            active=active,
        )
        try:
            participant = Participant.objects.create(
                company=company,
                created_by=user,
                responsible_user=resolved_responsible,
                **cleaned,
            )
            if resolved_units:
                participant.units.set(resolved_units)
            return participant
        except IntegrityError as error:
            raise ValidationError(
                "Já existe um participante com este CPF/CNPJ ou carteira nesta empresa."
            ) from error


def update_participant(
    *,
    user: AbstractBaseUser,
    company_id: int,
    participant_id: int,
    person_type: str,
    name: str,
    trade_name: str = "",
    document: str,
    phone: str = "",
    email: str = "",
    postal_code: str,
    street_address: str,
    address_number: str,
    neighborhood: str,
    city: str,
    state_uf: str,
    wallet_address: str = "",
    notes: str = "",
    active: bool = True,
    unit_ids: Collection[int] | None = None,
    responsible_user: AbstractBaseUser | None = None,
    cascade_responsible_user: bool = True,
) -> Participant:
    """Update an existing company-scoped participant record."""

    membership = require_module_permission(user, company_id, "can_manage_producers")

    with db_transaction.atomic():
        company = Company.objects.get(pk=membership.company_id, active=True)
        participant = Participant.objects.select_for_update().get(
            pk=participant_id,
            company_id=membership.company_id,
        )
        if not can_membership_see_participant(membership, participant):
            raise PermissionDenied("Você não tem acesso para alterar este produtor.")

        resolved_responsible = resolve_assigned_responsible_user(
            company=company,
            actor=user,
            submitted_user=responsible_user,
            current_user=participant.responsible_user,
        )

        resolved_units = (
            _resolve_participant_units(membership, unit_ids, is_create=False)
            if unit_ids is not None
            else None
        )
        cleaned = _validate_participant_payload(
            company_id=membership.company_id,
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
            wallet_address=wallet_address,
            notes=notes,
            active=active,
            exclude_participant_id=participant.pk,
        )
        for field, value in cleaned.items():
            setattr(participant, field, value)
        try:
            participant.save()
        except IntegrityError as error:
            raise ValidationError(
                "Já existe um participante com este CPF/CNPJ ou carteira nesta empresa."
            ) from error

        if resolved_units is not None:
            if effective_visibility_scope(membership) == CompanyMembership.VisibilityScope.ALL_UNITS:
                participant.units.set(resolved_units)
            else:
                assigned_ids = get_assigned_unit_ids(membership, active_units_only=False)
                preserved_outside = list(
                    participant.units.exclude(pk__in=assigned_ids).values_list("pk", flat=True)
                )
                participant.units.set([*preserved_outside, *(u.pk for u in resolved_units)])

        if resolved_responsible.pk != participant.responsible_user_id:
            transfer_participant_portfolio(
                participant=participant,
                actor=user,
                target_user=resolved_responsible,
                cascade_related=cascade_responsible_user,
            )
            participant.refresh_from_db()
        return participant


def link_participant_to_member_units(
    *,
    user: AbstractBaseUser,
    company_id: int,
    participant_id: int,
) -> Participant:
    """Link an existing company participant to the acting member's assigned branch units."""

    membership = require_module_permission(user, company_id, "can_manage_producers")
    assigned_ids = get_assigned_unit_ids(membership, active_units_only=True)
    if not assigned_ids:
        raise ValidationError("Nenhuma filial ativa está vinculada ao seu usuário.")

    with db_transaction.atomic():
        participant = Participant.objects.select_for_update().get(
            pk=participant_id,
            company_id=membership.company_id,
        )
        participant.units.add(*assigned_ids)
        return participant
