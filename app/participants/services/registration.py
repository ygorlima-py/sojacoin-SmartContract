"""Create participant records and prepare the company owner's proposal."""

from __future__ import annotations

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction as db_transaction
from web3 import Web3

from blockchain.services.rpc import connect_to_rpc
from companies.models import Company
from companies.rules.role_access import require_registration_access
from utils.identifiers import is_valid_wallet_address, normalize_wallet_address

from ..models import Participant, ParticipantRegistrationAttempt, ParticipantTerms
from .attempts import (
    PreparedParticipantTransaction,
    _active_attempt,
    _create_transaction_attempt,
    _serialize_prepared_attempt,
)
from .contracts import (
    _ensure_wallet_chain,
    _get_company_contract,
    _get_contract,
    _verify_terms_contract,
)
from .terms import get_current_participant_terms_document


def create_participant(
    *,
    user: AbstractBaseUser,
    company_id: int,
    name: str,
    email: str,
    wallet_address: str,
    terms_document_id: int | None = None,
) -> tuple[Participant, ParticipantTerms]:
    """Create a participant linked to the company's currently published PDF terms."""

    membership = require_registration_access(user, company_id)
    normalized_wallet = normalize_wallet_address(wallet_address)
    if not is_valid_wallet_address(normalized_wallet):
        raise ValidationError({"wallet_address": "Informe uma carteira EVM válida."})

    clean_name = (name or "").strip()
    if not clean_name:
        raise ValidationError({"name": "Informe o nome do participante."})
    
    clean_email = (email or "").strip().casefold()
    if not clean_email:
        raise ValidationError({"email": "Informe o e-mail do participante."})
    
    try:
        Participant._meta.get_field("email").clean(clean_email, None)
        
    except ValidationError as error:
        raise ValidationError({"email": "Informe um e-mail válido."}) from error

    with db_transaction.atomic():
        company = Company.objects.select_for_update().get(
            pk=membership.company_id,
            active=True,
        )
        
        document = get_current_participant_terms_document(company.pk, lock=True)
        if document is None:
            raise ValidationError(
                "A empresa ainda não publicou o PDF dos termos do participante. "
                "Peça ao administrador para publicá-lo antes de cadastrar participantes."
            )
            
        if terms_document_id is not None and document.pk != terms_document_id:
            raise ValidationError(
                "A empresa publicou uma nova versão enquanto o formulário estava aberto. "
                "Atualize a página e confira o termo vigente."
            )
            
        participant = Participant.objects.create(
            company=company,
            name=clean_name,
            email=clean_email,
            wallet_address=normalized_wallet,
            created_by=user,
        )
        terms = ParticipantTerms.objects.create(
            participant=participant,
            document=document,
            version=document.version,
            content="",
            terms_hash=document.terms_hash,
        )
    return participant, terms


def prepare_participant_proposal(
    *,
    user: AbstractBaseUser,
    company_id: int,
    participant_id: int,
    terms_id: int,
    network_id: int,
    owner_address: str,
    wallet_chain_id: int,
) -> PreparedParticipantTransaction:
    """Prepare the owner's registration proposal and persist it before MetaMask.

    Repeating this call returns the existing open attempt. It never creates a
    second pending proposal while the wallet's answer or RPC result is uncertain.
    """

    require_registration_access(user, company_id)
    owner = normalize_wallet_address(owner_address)
    if not is_valid_wallet_address(owner):
        raise ValidationError({"owner_address": "Conecte uma carteira EVM válida."})

    try:
        terms = ParticipantTerms.objects.select_related(
            "participant__company", "network", "contract"
        ).get(
            pk=terms_id,
            participant_id=participant_id,
            participant__company_id=company_id,
        )
    except ParticipantTerms.DoesNotExist as error:
        raise ValidationError("O termo deste participante não foi encontrado.") from error

    company, network, deployment = _get_company_contract(
        company_id=company_id,
        network_id=network_id,
    )
    _ensure_wallet_chain(network, wallet_chain_id)
    _verify_terms_contract(terms, deployment, network)

    # The chain reads happen before taking database locks; the transaction is
    # rechecked below so no stale state is used to create a competing proposal.
    web3 = connect_to_rpc(network)
    contract = _get_contract(web3, deployment)
    current_owner = normalize_wallet_address(str(contract.functions.owner().call()))
    if current_owner != owner:
        raise PermissionDenied("Conecte a carteira dona atual da SojaCoin para propor o cadastro.")

    participant_wallet = Web3.to_checksum_address(terms.participant.wallet_address_normalized)
    if contract.functions.participantRegistered(participant_wallet).call():
        raise ValidationError("Esta carteira já está cadastrada na SojaCoin.")
    if contract.functions.participantRegistrationPending(participant_wallet).call():
        raise ValidationError(
            "Já existe uma proposta pendente para esta carteira na SojaCoin."
        )

    prepared_data = contract.functions.proposeParticipantRegistration(
        participant_wallet,
        bytes.fromhex(terms.terms_hash[2:]),
    )._encode_transaction_data().lower()

    with db_transaction.atomic():
        locked_terms = ParticipantTerms.objects.select_for_update().get(pk=terms.pk)
        existing = _active_attempt(locked_terms, ParticipantRegistrationAttempt.Kind.PROPOSAL)
        if existing is not None:
            if (
                existing.transaction.network_id != network.pk
                or existing.transaction.contract_id != deployment.pk
                or existing.sender_address != owner
                or existing.prepared_data != prepared_data
            ):
                raise ValidationError(
                    "Há uma tentativa de proposta aberta com dados diferentes. Confira-a antes de continuar."
                )
            return _serialize_prepared_attempt(existing)

        # Refuse a stale proposal if chain state changed while the form was open.
        if contract.functions.participantRegistered(participant_wallet).call():
            raise ValidationError("Esta carteira já está cadastrada na SojaCoin.")
        if contract.functions.participantRegistrationPending(participant_wallet).call():
            raise ValidationError("Já existe uma proposta pendente para esta carteira.")

        locked_terms.network = network
        locked_terms.contract = deployment
        locked_terms.status = ParticipantTerms.Status.PROPOSAL_PREPARED
        locked_terms.save(update_fields=("network", "contract", "status", "updated_at"))

        try:
            attempt = _create_transaction_attempt(
                terms=locked_terms,
                network=network,
                contract=deployment,
                kind=ParticipantRegistrationAttempt.Kind.PROPOSAL,
                sender_address=owner,
                prepared_data=prepared_data,
            )
        except IntegrityError as error:
            raise ValidationError(
                "Outra solicitação preparou a proposta ao mesmo tempo. Atualize a página."
            ) from error

    return _serialize_prepared_attempt(attempt)
