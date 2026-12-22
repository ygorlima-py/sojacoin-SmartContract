"""Company-scoped direct participant registration service."""

from __future__ import annotations

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction as db_transaction

from companies.models import Company
from companies.rules.role_access import require_registration_access
from utils.identifiers import is_valid_wallet_address, normalize_wallet_address

from ..models import Participant


def create_participant(
    *,
    user: AbstractBaseUser,
    company_id: int,
    name: str,
    email: str = "",
    wallet_address: str = "",
) -> Participant:
    """Create a participant registered directly by an authorized company member."""

    membership = require_registration_access(user, company_id)

    clean_name = (name or "").strip()
    if not clean_name:
        raise ValidationError({"name": "Informe o nome do participante."})

    clean_email = (email or "").strip().casefold()
    if clean_email:
        try:
            Participant._meta.get_field("email").clean(clean_email, None)
        except ValidationError as error:
            raise ValidationError({"email": "Informe um e-mail válido."}) from error

    raw_wallet = (wallet_address or "").strip()
    normalized_wallet = ""
    if raw_wallet:
        normalized_wallet = normalize_wallet_address(raw_wallet)
        if not is_valid_wallet_address(normalized_wallet):
            raise ValidationError({"wallet_address": "Informe uma carteira EVM válida."})

    with db_transaction.atomic():
        company = Company.objects.select_for_update().get(
            pk=membership.company_id,
            active=True,
        )
        if normalized_wallet and Participant.objects.filter(
            company=company,
            wallet_address_normalized=normalized_wallet,
        ).exists():
            raise ValidationError(
                {"wallet_address": "Esta carteira já está cadastrada nesta empresa."}
            )
        try:
            return Participant.objects.create(
                company=company,
                name=clean_name,
                email=clean_email,
                wallet_address=normalized_wallet,
                created_by=user,
            )
        except IntegrityError as error:
            raise ValidationError(
                {"wallet_address": "Esta carteira já está cadastrada nesta empresa."}
            ) from error
