"""Save wallet requests and track proposal and acceptance transaction attempts."""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction as db_transaction
from django.utils import timezone
from web3 import Web3
from web3.exceptions import TransactionNotFound, Web3Exception

from blockchain.models import (
    BlockchainTransaction,
    ContractInstance,
    Network,
    PARTICIPANT_REGISTRATION_OPERATION_TYPE,
)
from blockchain.services.rpc import connect_to_rpc
from blockchain.services.transactions import fail_transaction, submit_transaction
from utils.identifiers import (
    is_valid_transaction_hash,
    normalize_transaction_hash,
    normalize_wallet_address,
)

from ..models import (
    Participant,
    ParticipantAcceptanceChallenge,
    ParticipantAcceptanceLink,
    ParticipantRegistrationAttempt,
    ParticipantTerms,
)
from .links import _token_digest


HEX_BYTES_RE = re.compile(r"0x(?:[0-9a-f]{2})+\Z")


@dataclass(frozen=True)
class PreparedParticipantTransaction:
    """Return a saved wallet request and whether it can be sent now."""

    attempt: ParticipantRegistrationAttempt
    chain_id: int
    contract_address: str
    sender_address: str
    transaction_data: str
    send_allowed: bool


def _transaction_input(value: object) -> str:
    """Normalize an RPC transaction input for exact prepared-data comparison."""

    if isinstance(value, (bytes, bytearray)):
        normalized = Web3.to_hex(value).lower()
    elif isinstance(value, str):
        normalized = value.lower()
    else:
        raise ValidationError("O RPC retornou dados de transação inválidos.")
    if not HEX_BYTES_RE.fullmatch(normalized):
        raise ValidationError("O RPC retornou dados de transação inválidos.")
    return normalized


def _active_attempt(
    terms: ParticipantTerms,
    kind: str,
) -> ParticipantRegistrationAttempt | None:
    """Return the still-open attempt, if a wallet send is already in progress."""

    return (
        ParticipantRegistrationAttempt.objects.select_related(
            "transaction__network", "transaction__contract", "terms__participant"
        )
        .filter(terms=terms, kind=kind, is_open=True)
        .first()
    )


def _serialize_prepared_attempt(
    attempt: ParticipantRegistrationAttempt,
) -> PreparedParticipantTransaction:
    """Return only public transaction fields required by the browser wallet."""

    record = attempt.transaction
    return PreparedParticipantTransaction(
        attempt=attempt,
        chain_id=record.network.chain_id,
        contract_address=record.contract.address_normalized,
        sender_address=attempt.sender_address,
        transaction_data=attempt.prepared_data,
        send_allowed=(
            record.status == BlockchainTransaction.Status.PREPARED
            and attempt.submission_started_at is None
        ),
    )


def _create_transaction_attempt(
    *,
    terms: ParticipantTerms,
    network: Network,
    contract: ContractInstance,
    kind: str,
    sender_address: str,
    prepared_data: str,
    acceptance_link: ParticipantAcceptanceLink | None = None,
    challenge: ParticipantAcceptanceChallenge | None = None,
    signature: str = "",
    deadline: int | None = None,
) -> ParticipantRegistrationAttempt:
    """Create an operation transaction and its attempt within the caller's lock."""

    transaction_record = BlockchainTransaction.objects.create(
        company=terms.participant.company,
        network=network,
        contract=contract,
        operation_type=PARTICIPANT_REGISTRATION_OPERATION_TYPE,
        sender_address=sender_address,
        status=BlockchainTransaction.Status.PREPARED,
    )
    return ParticipantRegistrationAttempt.objects.create(
        terms=terms,
        kind=kind,
        transaction=transaction_record,
        acceptance_link=acceptance_link,
        acceptance_challenge=challenge,
        sender_address=sender_address,
        prepared_data=prepared_data,
        signature=signature,
        deadline=deadline,
    )


def _get_attempt(attempt_id: int) -> ParticipantRegistrationAttempt:
    """Load an attempt with the records needed by wallet and RPC checks."""

    if isinstance(attempt_id, bool) or not isinstance(attempt_id, int) or attempt_id < 1:
        raise ValidationError("O número da tentativa é inválido.")
    try:
        return ParticipantRegistrationAttempt.objects.select_related(
            "terms__participant__company",
            "terms__network",
            "terms__contract",
            "transaction__network",
            "transaction__contract",
            "acceptance_link",
            "acceptance_challenge",
        ).get(pk=attempt_id)
    except ParticipantRegistrationAttempt.DoesNotExist as error:
        raise ValidationError("Tentativa do participante não encontrada.") from error


def _authorize_attempt_token(
    attempt: ParticipantRegistrationAttempt,
    access_token: str | None,
    *,
    allow_completed: bool = False,
) -> None:
    """Require the original acceptance link for unauthenticated participant actions."""

    if attempt.kind == ParticipantRegistrationAttempt.Kind.PROPOSAL:
        return
    if access_token is None or attempt.acceptance_link is None:
        raise PermissionDenied("Este link não pode acessar a tentativa de aceite.")
    if not secrets.compare_digest(
        _token_digest(access_token), attempt.acceptance_link.token_hash
    ):
        raise PermissionDenied("O link não corresponde à tentativa de aceite.")
    completed_read_only = (
        allow_completed
        and attempt.acceptance_link.used_at is not None
        and attempt.terms.status == ParticipantTerms.Status.CONFIRMED
    )
    reorg_review_read_only = (
        allow_completed
        and attempt.acceptance_link.used_at is not None
        and attempt.terms.status == ParticipantTerms.Status.NEEDS_REVIEW
        and attempt.transaction.status == BlockchainTransaction.Status.REORGED
    )
    if not attempt.acceptance_link.is_usable and not (
        completed_read_only or reorg_review_read_only
    ):
        raise PermissionDenied("Este link de aceite não está mais ativo.")


def mark_participant_submission_started(
    attempt_id: int,
    *,
    access_token: str | None = None,
) -> tuple[ParticipantRegistrationAttempt, bool]:
    """Record that a wallet prompt is about to open and return send permission.

    A second request returns ``False`` so retrying an HTTP request cannot cause a
    second call to ``eth_sendTransaction`` for the same saved attempt.
    """

    with db_transaction.atomic():
        attempt = ParticipantRegistrationAttempt.objects.select_for_update().select_related(
            "terms__participant", "acceptance_link", "transaction"
        ).get(pk=attempt_id)
        _authorize_attempt_token(attempt, access_token)
        if not attempt.is_open or attempt.transaction.status != BlockchainTransaction.Status.PREPARED:
            raise ValidationError("Esta tentativa não está pronta para abrir a carteira.")
        if attempt.submission_started_at is not None:
            return attempt, False
        attempt.submission_started_at = timezone.now()
        attempt.save(update_fields=("submission_started_at", "updated_at"))
        return attempt, True


def reject_participant_attempt(
    attempt_id: int,
    *,
    access_token: str | None = None,
) -> ParticipantRegistrationAttempt:
    """Close an attempt only after the wallet explicitly reports user rejection."""

    attempt = _get_attempt(attempt_id)
    _authorize_attempt_token(attempt, access_token)
    if attempt.transaction.status != BlockchainTransaction.Status.PREPARED:
        raise ValidationError("Só uma transação ainda não enviada pode ser recusada.")
    with db_transaction.atomic():
        attempt = _get_attempt(attempt_id)
        transaction_record = fail_transaction(
            attempt.transaction,
            "A solicitação foi recusada explicitamente na carteira.",
        )
        attempt.is_open = False
        attempt.save(update_fields=("is_open", "updated_at"))
        if attempt.kind == ParticipantRegistrationAttempt.Kind.PROPOSAL:
            terms = attempt.terms
            terms.status = ParticipantTerms.Status.FAILED
            terms.save(update_fields=("status", "updated_at"))
        elif attempt.acceptance_challenge_id:
            challenge = attempt.acceptance_challenge
            challenge.status = ParticipantAcceptanceChallenge.Status.INVALIDATED
            challenge.save(update_fields=("status", "updated_at"))
            terms = attempt.terms
            terms.status = ParticipantTerms.Status.AWAITING_ACCEPTANCE
            terms.save(update_fields=("status", "updated_at"))
        attempt.transaction = transaction_record
        return attempt


def register_participant_transaction_hash(
    attempt_id: int,
    transaction_hash: str,
    *,
    access_token: str | None = None,
) -> ParticipantRegistrationAttempt:
    """Verify the RPC transaction exactly before recording its hash locally."""

    attempt = _get_attempt(attempt_id)
    _authorize_attempt_token(attempt, access_token)
    canonical_hash = normalize_transaction_hash(transaction_hash)
    if not is_valid_transaction_hash(canonical_hash):
        raise ValidationError({"transaction_hash": "Informe uma hash de transação válida."})

    record = attempt.transaction
    if record.status == BlockchainTransaction.Status.SUBMITTED:
        if record.transaction_hash == canonical_hash:
            return attempt
        raise ValidationError("Esta tentativa já está ligada a outra hash.")
    if record.status != BlockchainTransaction.Status.PREPARED:
        raise ValidationError("Esta tentativa não pode receber uma hash.")
    if not attempt.is_open or attempt.submission_started_at is None:
        raise ValidationError("A solicitação de envio não foi aberta para esta tentativa.")

    web3 = connect_to_rpc(record.network)
    try:
        chain_transaction = web3.eth.get_transaction(canonical_hash)
    except TransactionNotFound as error:
        raise ValidationError(
            "O RPC ainda não encontrou essa hash. Confira a hash e tente novamente."
        ) from error
    except Web3Exception as error:
        raise ValidationError("Não foi possível consultar a transação no RPC.") from error

    chain_id = chain_transaction.get("chainId")
    if chain_id is None or int(chain_id) != record.network.chain_id:
        raise ValidationError("A transação encontrada pertence a outra rede.")
    if normalize_wallet_address(str(chain_transaction.get("from", ""))) != attempt.sender_address:
        raise ValidationError("A carteira que enviou a transação não corresponde à tentativa.")
    if normalize_wallet_address(str(chain_transaction.get("to") or "")) != record.contract.address_normalized:
        raise ValidationError("O destino da transação não é a SojaCoin desta empresa.")
    if _transaction_input(chain_transaction.get("input")) != attempt.prepared_data:
        raise ValidationError("Os dados enviados não correspondem à chamada preparada.")
    if int(chain_transaction.get("value", 0)) != 0:
        raise ValidationError("A transação preparada não deve transferir moeda nativa.")

    with db_transaction.atomic():
        locked_attempt = ParticipantRegistrationAttempt.objects.select_for_update().get(
            pk=attempt.pk
        )
        _authorize_attempt_token(locked_attempt, access_token)
        if locked_attempt.transaction.status == BlockchainTransaction.Status.SUBMITTED:
            if locked_attempt.transaction.transaction_hash == canonical_hash:
                return locked_attempt
            raise ValidationError("Esta tentativa já foi enviada com outra hash.")
        submitted = submit_transaction(locked_attempt.transaction, canonical_hash)
        locked_attempt.transaction = submitted
        locked_attempt.save(update_fields=("updated_at",))
        terms = locked_attempt.terms
        terms.status = (
            ParticipantTerms.Status.PROPOSAL_SUBMITTED
            if locked_attempt.kind == ParticipantRegistrationAttempt.Kind.PROPOSAL
            else ParticipantTerms.Status.ACCEPTANCE_SUBMITTED
        )
        terms.save(update_fields=("status", "updated_at"))
        return locked_attempt


def get_participant_attempt_for_company(
    *,
    company_id: int,
    participant_id: int,
    attempt_id: int,
) -> ParticipantRegistrationAttempt:
    """Load a company-owned attempt for authenticated operator endpoints."""

    try:
        return ParticipantRegistrationAttempt.objects.select_related(
            "terms__participant__company", "transaction__network", "transaction__contract"
        ).get(
            pk=attempt_id,
            terms__participant_id=participant_id,
            terms__participant__company_id=company_id,
        )
    except ParticipantRegistrationAttempt.DoesNotExist as error:
        raise ValidationError("A tentativa não pertence a este participante e empresa.") from error


def list_participant_attempts(
    participant: Participant,
) -> list[ParticipantRegistrationAttempt]:
    """Return every proposal and acceptance attempt in visible timeline order."""

    return list(
        ParticipantRegistrationAttempt.objects.filter(
            terms__participant=participant
        )
        .select_related("transaction__network", "acceptance_link")
        .order_by("created_at", "pk")
    )


def get_acceptance_attempt_for_link(
    link: ParticipantAcceptanceLink,
) -> ParticipantRegistrationAttempt | None:
    """Return the open or most recent acceptance attempt for the public page."""

    return (
        ParticipantRegistrationAttempt.objects.filter(
            acceptance_link=link,
            kind=ParticipantRegistrationAttempt.Kind.ACCEPTANCE,
        )
        .select_related("transaction__network", "transaction__contract")
        .order_by("-created_at", "-pk")
        .first()
    )
