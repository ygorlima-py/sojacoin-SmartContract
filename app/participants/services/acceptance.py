"""Validate participant signatures and prepare the SojaCoin acceptance call."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction as db_transaction
from django.utils import timezone
from eth_account import Account
from eth_account.messages import SignableMessage, encode_typed_data
from eth_keys.exceptions import BadSignature
from eth_utils.exceptions import ValidationError as EthSignatureValidationError
from web3 import Web3
from web3.contract import Contract

from blockchain.models import ContractInstance
from blockchain.services.rpc import connect_to_rpc
from utils.identifiers import is_valid_wallet_address, normalize_wallet_address

from ..models import (
    ParticipantAcceptanceChallenge,
    ParticipantAcceptanceLink,
    ParticipantRegistrationAttempt,
    ParticipantTerms,
)
from .attempts import (
    PreparedParticipantTransaction,
    _active_attempt,
    _create_transaction_attempt,
    _serialize_prepared_attempt,
)
from .contracts import _ensure_wallet_chain, _get_contract
from .links import get_participant_acceptance_link


ACCEPTANCE_SIGNATURE_LIFETIME = timedelta(minutes=15)
MAX_SIGNATURE_LENGTH = 132


@dataclass(frozen=True)
class AcceptanceChallengeResult:
    """Return the exact typed-data message shown to the participant's wallet."""

    challenge: ParticipantAcceptanceChallenge
    typed_data: dict[str, Any]


def _check_live_proposal(
    link: ParticipantAcceptanceLink,
) -> tuple[Web3, Contract, int, str]:
    """Check the exact saved deployment and proposal state before signing."""

    terms = link.terms
    if terms.network is None or terms.contract is None:
        raise ValidationError("A proposta não tem rede e contrato salvos.")
    if not terms.network.active or not terms.contract.active:
        raise ValidationError("A rede ou a SojaCoin desta proposta está inativa.")
    if (
        terms.contract.company_id != terms.participant.company_id
        or terms.contract.network_id != terms.network_id
        or terms.contract.kind != ContractInstance.Kind.SOJA_COIN
    ):
        raise ValidationError("A proposta não está ligada à SojaCoin da empresa.")

    web3 = connect_to_rpc(terms.network)
    contract = _get_contract(web3, terms.contract)
    wallet = Web3.to_checksum_address(terms.participant.wallet_address_normalized)
    if contract.functions.participantRegistered(wallet).call():
        raise ValidationError("Este participante já está registrado na SojaCoin.")
    if not contract.functions.participantRegistrationPending(wallet).call():
        raise ValidationError("A proposta não está pendente no contrato.")
    stored_hash = Web3.to_hex(
        contract.functions.participationTermsHashByParticipant(wallet).call()
    ).lower()
    if stored_hash != terms.terms_hash:
        raise ValidationError("O termo pendente no contrato mudou; solicite uma nova proposta.")
    nonce = int(contract.functions.participationTermsNonces(wallet).call())
    return web3, contract, nonce, wallet


def _require_individual_wallet(web3: Web3, wallet_address: str) -> None:
    """Reject contract wallets until the SaaS supports their signature rules."""

    if web3.eth.get_code(Web3.to_checksum_address(wallet_address)):
        raise ValidationError(
            "Carteiras de contrato, como Safe, ainda não são compatíveis com este aceite. "
            "Use uma carteira individual compatível com MetaMask."
        )


def _build_acceptance_typed_data(
    *,
    participant_address: str,
    terms_hash: str,
    nonce: int,
    deadline: int,
    chain_id: int,
    contract_address: str,
) -> dict[str, Any]:
    """Build the EIP-712 structure matching the Solidity struct and domain."""

    return {
        "domain": {
            "name": "SojaCoin",
            "version": "1",
            "chainId": chain_id,
            "verifyingContract": Web3.to_checksum_address(contract_address),
        },
        "primaryType": "ParticipationTermsAcceptance",
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "ParticipationTermsAcceptance": [
                {"name": "participant", "type": "address"},
                {"name": "termsHash", "type": "bytes32"},
                {"name": "nonce", "type": "uint256"},
                {"name": "deadline", "type": "uint256"},
            ],
        },
        "message": {
            "participant": Web3.to_checksum_address(participant_address),
            "termsHash": terms_hash,
            "nonce": nonce,
            "deadline": deadline,
        },
    }


def _typed_data_digest(typed_data: dict[str, Any]) -> tuple[SignableMessage, str]:
    """Return eth-account's EIP-712 message and its final 32-byte digest."""

    try:
        signable = encode_typed_data(full_message=typed_data)
    except (TypeError, ValueError) as error:
        raise ValidationError("Não foi possível montar a assinatura EIP-712.") from error
    digest = Web3.to_hex(
        Web3.keccak(b"\x19" + bytes(signable.version) + signable.header + signable.body)
    ).lower()
    return signable, digest


def create_participant_acceptance_challenge(
    *,
    token: str,
    wallet_address: str,
    wallet_chain_id: int,
) -> AcceptanceChallengeResult:
    """Create a short-lived EIP-712 challenge after checking the live proposal."""

    link = get_participant_acceptance_link(token)
    participant_address = normalize_wallet_address(wallet_address)
    if participant_address != link.terms.participant.wallet_address_normalized:
        raise PermissionDenied("Conecte a carteira informada na proposta do participante.")
    if not is_valid_wallet_address(participant_address):
        raise ValidationError("Conecte uma carteira EVM válida.")

    web3, contract, nonce, wallet = _check_live_proposal(link)
    _require_individual_wallet(web3, wallet)
    network = link.terms.network
    _ensure_wallet_chain(network, wallet_chain_id)
    deadline = int(timezone.now().timestamp() + ACCEPTANCE_SIGNATURE_LIFETIME.total_seconds())
    typed_data = _build_acceptance_typed_data(
        participant_address=wallet,
        terms_hash=link.terms.terms_hash,
        nonce=nonce,
        deadline=deadline,
        chain_id=network.chain_id,
        contract_address=link.terms.contract.address_normalized,
    )
    _signable, local_digest = _typed_data_digest(typed_data)
    chain_digest = Web3.to_hex(
        contract.functions.participationTermsAcceptanceHash(
            Web3.to_checksum_address(wallet), deadline
        ).call()
    ).lower()
    if local_digest != chain_digest:
        raise ValidationError(
            "A assinatura calculada não corresponde ao contrato. Nenhum aceite foi preparado."
        )

    now = timezone.now()
    with db_transaction.atomic():
        locked_link = ParticipantAcceptanceLink.objects.select_for_update().get(pk=link.pk)
        if not locked_link.is_usable:
            raise ValidationError("Este link de aceite deixou de estar ativo.")
        # Only one unsigned challenge remains pending for a link. Previous
        # challenge records stay available for audit but cannot be replayed.
        ParticipantAcceptanceChallenge.objects.filter(
            link=locked_link,
            status=ParticipantAcceptanceChallenge.Status.PENDING,
        ).update(status=ParticipantAcceptanceChallenge.Status.INVALIDATED)
        challenge = ParticipantAcceptanceChallenge.objects.create(
            link=locked_link,
            chain_nonce=nonce,
            deadline=deadline,
            digest=local_digest,
            typed_data=typed_data,
        )
    return AcceptanceChallengeResult(challenge=challenge, typed_data=typed_data)


def _recover_typed_data_signer(
    typed_data: dict[str, Any],
    signature: str,
) -> str:
    """Recover one EOA signer; contract-wallet signatures are not supported yet."""

    if not isinstance(signature, str) or not re.fullmatch(r"0x[0-9a-fA-F]{130}", signature):
        raise ValidationError("A assinatura não tem o formato EIP-712 esperado.")
    signable, _digest = _typed_data_digest(typed_data)
    try:
        return normalize_wallet_address(
            Account.recover_message(signable, signature=signature)
        )
    except (BadSignature, EthSignatureValidationError, TypeError, ValueError) as error:
        raise ValidationError("A assinatura EIP-712 não pôde ser validada.") from error


def prepare_participant_acceptance(
    *,
    token: str,
    challenge_id: int,
    signature: str,
    wallet_address: str,
    wallet_chain_id: int,
) -> PreparedParticipantTransaction:
    """Validate the participant signature and save the acceptance call before send."""

    link = get_participant_acceptance_link(token)
    wallet = normalize_wallet_address(wallet_address)
    if wallet != link.terms.participant.wallet_address_normalized:
        raise PermissionDenied("A carteira conectada não é a carteira da proposta.")
    if wallet_chain_id != link.terms.network.chain_id:
        raise ValidationError("Conecte a carteira à mesma rede da proposta.")

    try:
        challenge = ParticipantAcceptanceChallenge.objects.select_related(
            "link__terms__participant", "link__terms__network", "link__terms__contract"
        ).get(pk=challenge_id, link=link)
    except ParticipantAcceptanceChallenge.DoesNotExist as error:
        raise ValidationError("O desafio de assinatura não pertence a este link.") from error
    if challenge.status != ParticipantAcceptanceChallenge.Status.PENDING:
        raise ValidationError("Este desafio já foi usado ou invalidado. Solicite outro.")
    now_timestamp = int(timezone.now().timestamp())
    if challenge.deadline <= now_timestamp:
        challenge.status = ParticipantAcceptanceChallenge.Status.INVALIDATED
        challenge.save(update_fields=("status", "updated_at"))
        raise ValidationError("A assinatura expirou. Solicite um novo desafio.")
    if len(signature) > MAX_SIGNATURE_LENGTH:
        raise ValidationError("A assinatura é maior do que o formato aceito.")
    recovered = _recover_typed_data_signer(challenge.typed_data, signature)
    if recovered != wallet:
        raise PermissionDenied(
            "A assinatura foi feita por outra carteira. Conecte a carteira indicada no termo."
        )

    web3, contract, current_nonce, expected_wallet = _check_live_proposal(link)
    _require_individual_wallet(web3, expected_wallet)
    if current_nonce != challenge.chain_nonce:
        raise ValidationError("O nonce mudou desde a assinatura. Solicite uma nova assinatura.")
    if challenge.deadline <= int(timezone.now().timestamp()):
        raise ValidationError("A assinatura expirou antes de preparar a transação.")
    chain_digest = Web3.to_hex(
        contract.functions.participationTermsAcceptanceHash(
            Web3.to_checksum_address(expected_wallet), challenge.deadline
        ).call()
    ).lower()
    if chain_digest != challenge.digest:
        raise ValidationError(
            "O termo, o nonce, a rede ou o contrato mudou. Peça ao participante uma nova assinatura."
        )
    _ensure_wallet_chain(link.terms.network, wallet_chain_id)

    signature_bytes = bytes.fromhex(signature[2:])
    call_data = contract.functions.acceptParticipationTerms(
        Web3.to_checksum_address(expected_wallet),
        challenge.deadline,
        signature_bytes,
    )._encode_transaction_data().lower()

    with db_transaction.atomic():
        locked_link = ParticipantAcceptanceLink.objects.select_for_update().get(pk=link.pk)
        if not locked_link.is_usable:
            raise ValidationError("Este link de aceite expirou ou foi usado.")
        locked_challenge = ParticipantAcceptanceChallenge.objects.select_for_update().get(
            pk=challenge.pk
        )
        if locked_challenge.status != ParticipantAcceptanceChallenge.Status.PENDING:
            raise ValidationError("Este desafio já foi usado. Solicite outro.")
        if int(timezone.now().timestamp()) >= locked_challenge.deadline:
            raise ValidationError("A assinatura expirou. Solicite um novo desafio.")
        existing = _active_attempt(
            link.terms,
            ParticipantRegistrationAttempt.Kind.ACCEPTANCE,
        )
        if existing is not None:
            if existing.acceptance_challenge_id == locked_challenge.pk:
                return _serialize_prepared_attempt(existing)
            raise ValidationError(
                "Já existe um aceite em andamento. Use essa tentativa para conferir a hash."
            )

        locked_challenge.signature = signature.lower()
        locked_challenge.status = ParticipantAcceptanceChallenge.Status.SIGNED
        locked_challenge.signed_at = timezone.now()
        locked_challenge.save(
            update_fields=("signature", "status", "signed_at", "updated_at")
        )
        try:
            attempt = _create_transaction_attempt(
                terms=link.terms,
                network=link.terms.network,
                contract=link.terms.contract,
                kind=ParticipantRegistrationAttempt.Kind.ACCEPTANCE,
                sender_address=wallet,
                prepared_data=call_data,
                acceptance_link=locked_link,
                challenge=locked_challenge,
                signature=signature.lower(),
                deadline=locked_challenge.deadline,
            )
        except IntegrityError as error:
            raise ValidationError(
                "Outro pedido de aceite começou ao mesmo tempo. Atualize a página."
            ) from error
        terms = link.terms
        terms.status = ParticipantTerms.Status.ACCEPTANCE_PREPARED
        terms.save(update_fields=("status", "updated_at"))
    return _serialize_prepared_attempt(attempt)
