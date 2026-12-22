"""Company-scoped direct participant registration and update services."""

from __future__ import annotations

from typing import Any

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction as db_transaction

from companies.models import Company, Unit
from companies.rules.role_access import require_registration_access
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
    complement: str = "",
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
        "complement": (complement or "").strip(),
        "neighborhood": clean_neighborhood,
        "city": clean_city,
        "state_uf": clean_state,
        "wallet_address": normalized_wallet,
        "notes": (notes or "").strip(),
        "active": bool(active),
    }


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
    complement: str = "",
    neighborhood: str,
    city: str,
    state_uf: str,
    wallet_address: str = "",
    notes: str = "",
    active: bool = True,
) -> Participant:
    """Create a participant registered directly by an authorized company member."""

    membership = require_registration_access(user, company_id)

    with db_transaction.atomic():
        company = Company.objects.select_for_update().get(
            pk=membership.company_id,
            active=True,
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
            complement=complement,
            neighborhood=neighborhood,
            city=city,
            state_uf=state_uf,
            wallet_address=wallet_address,
            notes=notes,
            active=active,
        )
        try:
            return Participant.objects.create(
                company=company,
                created_by=user,
                **cleaned,
            )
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
    complement: str = "",
    neighborhood: str,
    city: str,
    state_uf: str,
    wallet_address: str = "",
    notes: str = "",
    active: bool = True,
) -> Participant:
    """Update an existing company-scoped participant record."""

    membership = require_registration_access(user, company_id)

    with db_transaction.atomic():
        Company.objects.get(pk=membership.company_id, active=True)
        participant = Participant.objects.select_for_update().get(
            pk=participant_id,
            company_id=membership.company_id,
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
            complement=complement,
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
        return participant
