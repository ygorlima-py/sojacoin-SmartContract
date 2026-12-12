"""Local creation service for SJC redemption drafts and participant links."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.db import transaction as db_transaction
from django.utils import timezone

from blockchain.models import ContractInstance
from companies.models import Unit
from companies.rules.company_access import get_membership_for_user, require_active_company
from participants.models import Participant, ParticipantTerms
from utils.identifiers import is_valid_wallet_address

from ..models import (
    DEFAULT_TOKEN_DECIMALS,
    MG_PER_SJC_UNIT,
    Redemption,
    RedemptionParticipantLink,
)


LINK_LIFETIME = timedelta(days=7)
"""Default validity window for generated participant request links."""


@dataclass(frozen=True, slots=True)
class CreatedRedemption:
    """Return the persisted redemption draft and the one-time bearer link secret."""

    redemption: Redemption
    participant_link: RedemptionParticipantLink
    raw_token: str


def sjc_decimal_to_minimal_units(
    amount_sjc: Decimal,
    *,
    token_decimals: int = DEFAULT_TOKEN_DECIMALS,
) -> int:
    """Convert a positive 2-decimal SJC value into minimal ERC-20 integer units."""

    if not isinstance(amount_sjc, Decimal) or not amount_sjc.is_finite():
        raise ValidationError("Informe uma quantidade válida em SJC.")
    
    if amount_sjc <= Decimal("0"):
        raise ValidationError("A quantidade de SJC deve ser maior que zero.")
    
    try:
        quantized = amount_sjc.quantize(Decimal("0.01"))
    
    except InvalidOperation as error:
        raise ValidationError("Informe uma quantidade válida em SJC.") from error
    
    if quantized != amount_sjc:
        raise ValidationError("A quantidade de SJC aceita no máximo duas casas decimais.")

    minimal_units = int((amount_sjc * (Decimal(10) ** token_decimals)).to_integral_exact())
    
    if minimal_units < 1:
        raise ValidationError("A quantidade informada é menor que a unidade mínima de SJC.")
    return minimal_units


def resolve_company_redemption_contracts(
    *,
    company_id: int,
) -> tuple[ContractInstance, ContractInstance, ContractInstance | None]:
    """Return active SojaCoin, UnitRegistry and optional RedemptionsModule contracts."""

    soja_coin_qs = ContractInstance.objects.select_related("network").filter(
        company_id=company_id,
        kind=ContractInstance.Kind.SOJA_COIN,
        active=True,
    )
    soja_coin_count = soja_coin_qs.count()
    if soja_coin_count == 0:
        raise ValidationError(
            "A empresa precisa de um contrato SojaCoin ativo para registrar resgates."
        )
    if soja_coin_count > 1:
        raise ValidationError(
            "A empresa possui mais de um contrato SojaCoin ativo; deixe apenas um ativo."
        )
    soja_coin = soja_coin_qs.get()

    unit_registry = (
        ContractInstance.objects.select_related("network")
        .filter(
            company_id=company_id,
            network=soja_coin.network,
            kind=ContractInstance.Kind.UNIT_REGISTRY,
            active=True,
        )
        .first()
    )
    if unit_registry is None:
        raise ValidationError(
            "A empresa precisa de um UnitRegistry ativo na mesma rede do SojaCoin."
        )

    redemptions_module = (
        ContractInstance.objects.select_related("network")
        .filter(
            company_id=company_id,
            network=soja_coin.network,
            kind=ContractInstance.Kind.SOJA_COIN_REDEMPTIONS,
            active=True,
        )
        .first()
    )
    return soja_coin, unit_registry, redemptions_module


def create_redemption_request(
    *,
    user: AbstractBaseUser,
    company_id: int,
    unit_id: int,
    participant_id: int,
    kind: str,
    amount_sjc: Decimal,
    notes: str = "",
) -> CreatedRedemption:
    """Create an awaiting-participant redemption draft and its initial bearer link."""

    membership = get_membership_for_user(user, company_id)
    require_active_company(membership)

    if kind not in Redemption.Kind.values:
        raise ValidationError("Selecione um tipo de resgate válido.")

    unit = (
        Unit.objects.filter(pk=unit_id, company_id=company_id)
        .first()
    )
    
    if unit is None:
        raise ValidationError("A unidade selecionada não pertence a esta empresa.")
    
    if not unit.active:
        raise ValidationError("A unidade selecionada está inativa.")
    
    if not unit.chain_unit_id or unit.chain_unit_id < 1:
        raise ValidationError("A unidade selecionada ainda não está registrada na blockchain.")

    participant = (
        Participant.objects.filter(pk=participant_id, company_id=company_id)
        .first()
    )
    
    if participant is None:
        raise ValidationError("O participante selecionado não pertence a esta empresa.")
    
    has_confirmed_terms = ParticipantTerms.objects.filter(
        participant=participant,
        status=ParticipantTerms.Status.CONFIRMED,
    ).exists()
    
    if not has_confirmed_terms:
        raise ValidationError("Somente participantes com cadastro confirmado podem solicitar resgate.")
    
    if not is_valid_wallet_address(participant.wallet_address_normalized):
        raise ValidationError("O participante selecionado não possui uma carteira válida.")

    soja_coin, unit_registry, redemptions_module = resolve_company_redemption_contracts(
        company_id=company_id
    )

    token_decimals = DEFAULT_TOKEN_DECIMALS
    requested_amount_sjc = sjc_decimal_to_minimal_units(
        amount_sjc,
        token_decimals=token_decimals,
    )
    requested_mass_mg = requested_amount_sjc * MG_PER_SJC_UNIT

    now = timezone.now()
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    with db_transaction.atomic():
        redemption = Redemption(
            company_id=company_id,
            unit=unit,
            participant=participant,
            origin=Redemption.Origin.WAREHOUSE_ERP,
            kind=kind,
            created_by=user,
            network=soja_coin.network,
            soja_coin=soja_coin,
            unit_registry=unit_registry,
            redemptions_module=redemptions_module,
            unit_chain_id=unit.chain_unit_id,
            holder_address=participant.wallet_address_normalized,
            requested_amount_sjc=requested_amount_sjc,
            token_decimals=token_decimals,
            requested_mass_mg=requested_mass_mg,
            notes=(notes or "").strip(),
            status=Redemption.Status.AWAITING_PARTICIPANT,
        )
        redemption.save()

        participant_link = RedemptionParticipantLink(
            redemption=redemption,
            purpose=RedemptionParticipantLink.Purpose.REQUEST_REDEMPTION,
            token_hash=token_hash,
            expires_at=now + LINK_LIFETIME,
            created_by=user,
        )
        participant_link.save()

    return CreatedRedemption(
        redemption=redemption,
        participant_link=participant_link,
        raw_token=raw_token,
    )
