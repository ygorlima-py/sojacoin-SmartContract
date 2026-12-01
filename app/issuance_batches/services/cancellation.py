"""Prepare cancellation requests for pending issuance batches.

The caller is checked against the permitted contract actors, and the receipt
remains reserved until the cancellation is confirmed on-chain."""

from __future__ import annotations

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction as db_transaction
from web3 import Web3
from web3.contract import Contract
from web3.exceptions import Web3Exception
from blockchain.models import BlockchainTransaction
from companies.rules.role_access import require_issuance_access
from utils.identifiers import normalize_wallet_address
from ..models import ISSUANCE_BATCH_OPERATION_TYPE, IssuanceBatch, IssuanceBatchAttempt
from .common import (
    PreparedBatchAction,
    _active_attempt,
    _prepared_action,
    _verified_operator_wallet,
)
from .approval import (
    _get_batch_chain,
)
from .links import (
    get_approval_link,
)


def _allowed_cancel_senders(batch: IssuanceBatch, soja_contract: Contract) -> set[str]:
    """Return the creator, participant and current SojaCoin owner accepted by Solidity."""

    owner = normalize_wallet_address(str(soja_contract.functions.owner().call()))
    return {batch.creator_address, batch.participant.wallet_address_normalized, owner}


def prepare_batch_cancellation(
    *,
    batch: IssuanceBatch,
    sender_address: str,
    user: AbstractBaseUser | None = None,
    requested_by: AbstractBaseUser | None = None,
    token: str = "",
) -> PreparedBatchAction:
    """Prepare cancellation by a permitted creator, participant or SojaCoin owner."""

    if user is not None:
        require_issuance_access(user, batch.company_id, batch.unit_id)
        sender = _verified_operator_wallet(user=user, sender_address=sender_address)

    else:
        link = get_approval_link(token, allow_cancel=True)

        if link.batch_id != batch.pk:
            raise PermissionDenied("O link não autoriza operações neste lote.")

        sender = normalize_wallet_address(sender_address)

        if sender != batch.participant.wallet_address_normalized:
            raise PermissionDenied("Somente o participante deste link pode cancelar por esta página.")

    web3, batch_contract, soja_contract, _registry = _get_batch_chain(batch)

    if batch.status != IssuanceBatch.Status.AWAITING_APPROVAL or batch.chain_batch_id is None:
        raise ValidationError("Somente um lote pendente de aprovação pode ser cancelado.")

    allowed_senders = _allowed_cancel_senders(batch, soja_contract)

    if sender not in allowed_senders:
        raise PermissionDenied("Esta carteira não está autorizada pelo contrato a cancelar o lote.")

    row_ids = list(batch.receipt_rows.values_list("deposit_id", flat=True))

    if int(batch_contract.functions.batches(batch.chain_batch_id).call()[7]) != 1:
        raise ValidationError("O estado atual do lote na blockchain não permite cancelamento.")
    try:
        batch_contract.functions.cancelIssuanceBatch(batch.chain_batch_id).call(
            {"from": Web3.to_checksum_address(sender)}
        )

    except (Web3Exception, ValueError) as error:
        raise ValidationError("A rede recusou o pré-teste do cancelamento deste lote.") from error

    tx_data = batch_contract.functions.cancelIssuanceBatch(
        batch.chain_batch_id
    )._encode_transaction_data().lower()

    try:
        with db_transaction.atomic():
            locked_batch = IssuanceBatch.objects.select_for_update().get(pk=batch.pk)
            existing = _active_attempt(locked_batch, IssuanceBatchAttempt.Kind.CANCEL)

            if existing is not None:
                if existing.sender_address != sender:
                    raise PermissionDenied("Retome o cancelamento com a mesma carteira que o preparou.")

                return _prepared_action(batch=locked_batch, attempt=existing)

            tx_record = BlockchainTransaction(
                company=locked_batch.company,
                network=locked_batch.network,
                contract=locked_batch.batches_contract,
                operation_type=ISSUANCE_BATCH_OPERATION_TYPE,
                sender_address=sender,
                status=BlockchainTransaction.Status.PREPARED,
            )
            tx_record.save()

            attempt = IssuanceBatchAttempt(
                batch=locked_batch,
                transaction=tx_record,
                requested_by=requested_by,
                link=link if user is None else None,
                kind=IssuanceBatchAttempt.Kind.CANCEL,
                sender_address=sender,
                prepared_data=tx_data,
                expected_arguments={"batch_id": locked_batch.chain_batch_id, "deposit_ids": row_ids},
            )
            attempt.save()

    except IntegrityError as error:
        existing = _active_attempt(batch, IssuanceBatchAttempt.Kind.CANCEL)

        if existing is None:
            raise ValidationError("Não foi possível reservar o cancelamento do lote.") from error

        return _prepared_action(batch=batch, attempt=existing)

    return PreparedBatchAction(
        batch=batch,
        attempt=attempt,
        status="ready",
        chain_id=batch.network.chain_id,
        contract_address=batch.batches_contract.address_normalized,
        transaction_data=tx_data,
    )
