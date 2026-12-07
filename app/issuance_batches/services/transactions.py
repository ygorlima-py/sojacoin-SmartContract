"""Authorize and track prepared issuance-batch transactions.

The submitted hash is accepted only when RPC data matches the persisted sender,
network, contract, and call data."""

from __future__ import annotations

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone
from web3 import Web3
from web3.exceptions import TransactionNotFound, Web3Exception
from blockchain.models import BlockchainTransaction
from blockchain.services.rpc import connect_to_rpc
from blockchain.services.transactions import fail_transaction, submit_transaction
from companies.rules.role_access import require_issuance_access
from utils.identifiers import is_valid_transaction_hash, normalize_transaction_hash, normalize_wallet_address
from ..models import IssuanceBatch, IssuanceBatchAttempt
from .common import (
    HEX_BYTES_RE,
    _restore_batch_after_revert,
    _verified_operator_wallet,
)
from .links import (
    get_approval_link,
)


def _attempt_authorization(
    attempt: IssuanceBatchAttempt,
    *,
    user: AbstractBaseUser | None = None,
    token: str = "",
) -> None:
    """Recheck the current actor and SaaS scope before a transaction lifecycle action."""

    batch = attempt.batch
    if attempt.kind in {
        IssuanceBatchAttempt.Kind.APPROVE_AND_ISSUE,
    }:
        link = get_approval_link(
            token,
            allow_completed=True,
            allow_in_progress=True,
        )

        if attempt.link_id != link.pk or link.batch_id != batch.pk:
            raise PermissionDenied("Esta tentativa não pertence ao link de aprovação aberto.")

        if attempt.sender_address != batch.participant.wallet_address_normalized:
            raise PermissionDenied("Esta tentativa não foi preparada para a carteira do participante.")
        return

    if user is not None:
        require_issuance_access(user, batch.company_id, batch.unit_id)
        _verified_operator_wallet(user=user, sender_address=attempt.sender_address)
        return

    link = get_approval_link(
        token,
        allow_completed=True,
        allow_in_progress=True,
        allow_cancel=attempt.kind == IssuanceBatchAttempt.Kind.CANCEL,
    )

    if (
        attempt.kind != IssuanceBatchAttempt.Kind.CANCEL
        or attempt.link_id != link.pk
        or link.batch_id != batch.pk
        or attempt.sender_address != batch.participant.wallet_address_normalized
    ):
        raise PermissionDenied("O link não autoriza esta tentativa.")


def mark_batch_action_started(
    *,
    attempt: IssuanceBatchAttempt,
    sender_address: str,
    user: AbstractBaseUser | None = None,
    token: str = "",
) -> IssuanceBatchAttempt:
    """Save the wallet-prompt timestamp before the browser asks MetaMask to send."""

    _attempt_authorization(attempt, user=user, token=token)

    if normalize_wallet_address(sender_address) != attempt.sender_address:
        raise PermissionDenied("A carteira conectada mudou desde a preparação desta chamada.")

    if not attempt.is_open or attempt.transaction.status != BlockchainTransaction.Status.PREPARED:
        raise ValidationError("Esta tentativa não pode mais abrir a carteira.")

    if attempt.submission_started_at is None:
        attempt.submission_started_at = timezone.now()
        attempt.save(update_fields=("submission_started_at", "updated_at"))

    return attempt


def reject_batch_action(
    *,
    attempt: IssuanceBatchAttempt,
    user: AbstractBaseUser | None = None,
    token: str = "",
) -> IssuanceBatchAttempt:
    """Close a prepared transaction only after the wallet explicitly rejects it."""

    _attempt_authorization(attempt, user=user, token=token)
    if not attempt.is_open or attempt.submission_started_at is None:
        raise ValidationError("Esta tentativa não está aguardando resposta da carteira.")

    if attempt.transaction.status != BlockchainTransaction.Status.PREPARED:
        raise ValidationError("Uma transação já enviada não pode ser marcada como recusada.")

    fail_transaction(attempt.transaction, "A carteira recusou explicitamente a solicitação.")
    attempt.refresh_from_db()
    attempt.is_open = False
    attempt.save(update_fields=("is_open", "updated_at"))
    _restore_batch_after_revert(attempt)

    return attempt


def _verify_transaction(
    attempt: IssuanceBatchAttempt,
    transaction_hash: str,
) -> bool:
    """Compare the RPC transaction against the saved network, sender, target and calldata."""

    transaction_record = attempt.transaction
    web3 = connect_to_rpc(transaction_record.network)
    try:
        raw_transaction = web3.eth.get_transaction(transaction_hash)
    except TransactionNotFound:
        return False
    except Web3Exception as error:
        raise ConnectionError("Não foi possível consultar esta transação no RPC.") from error

    actual_hash = normalize_transaction_hash(Web3.to_hex(raw_transaction["hash"]))
    actual_sender = normalize_wallet_address(str(raw_transaction.get("from", "")))
    actual_to = normalize_wallet_address(str(raw_transaction.get("to") or ""))
    actual_data = raw_transaction.get("input", raw_transaction.get("data"))

    if actual_hash != transaction_hash:
        raise ValidationError("O RPC retornou outra hash de transação.")

    if actual_sender != attempt.sender_address:
        raise ValidationError("A transação foi enviada por outra carteira.")

    if actual_to != attempt.batch.batches_contract.address_normalized:
        raise ValidationError("A transação chama outro contrato TokenIssuanceBatches.")

    if raw_transaction.get("chainId") is None or int(raw_transaction["chainId"]) != transaction_record.network.chain_id:
        raise ValidationError("A transação pertence a outra rede.")

    if int(raw_transaction.get("value", 0)) != 0:
        raise ValidationError("A chamada do lote não pode transferir saldo nativo.")

    if isinstance(actual_data, (bytes, bytearray)):
        normalized_data = Web3.to_hex(actual_data).lower()

    elif isinstance(actual_data, str):
        normalized_data = actual_data.lower()

    else:
        raise ValidationError("O RPC retornou calldata inválida.")

    if not HEX_BYTES_RE.fullmatch(normalized_data) or normalized_data != attempt.prepared_data:

        raise ValidationError("Os dados enviados diferem da chamada salva na plataforma.")
    return True


def register_batch_transaction_hash(
    *,
    attempt: IssuanceBatchAttempt,
    transaction_hash: str,
    user: AbstractBaseUser | None = None,
    token: str = "",
) -> BlockchainTransaction | None:
    """Attach a hash only after the RPC proves it is the exact prepared call."""

    _attempt_authorization(attempt, user=user, token=token)
    canonical_hash = normalize_transaction_hash(transaction_hash)

    if not is_valid_transaction_hash(canonical_hash):
        raise ValidationError("Informe uma hash de transação EVM válida.")

    record = attempt.transaction

    if record.transaction_hash:
        if record.transaction_hash == canonical_hash:
            return record
        raise ValidationError("Esta tentativa já está associada a outra hash.")

    if not attempt.is_open or attempt.submission_started_at is None:
        raise ValidationError("A tentativa não está aguardando uma transação da carteira.")

    if record.status != BlockchainTransaction.Status.PREPARED:
        raise ValidationError("Somente uma tentativa preparada pode receber uma hash.")

    if not _verify_transaction(attempt, canonical_hash):
        return None

    submitted = submit_transaction(record, canonical_hash)
    batch = attempt.batch

    expected_status = {
        IssuanceBatchAttempt.Kind.CREATE: IssuanceBatch.Status.CREATION_SUBMITTED,
        IssuanceBatchAttempt.Kind.APPROVE_AND_ISSUE: IssuanceBatch.Status.APPROVAL_SUBMITTED,
        IssuanceBatchAttempt.Kind.CANCEL: IssuanceBatch.Status.CANCEL_SUBMITTED,
    }[attempt.kind]

    if batch.status != expected_status:
        batch.status = expected_status
        batch.save(update_fields=("status", "updated_at"))

    return submitted
