"""Prepare the participant transaction that atomically approves a batch and issues SJC."""

from __future__ import annotations

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction as db_transaction
from web3 import Web3
from web3.contract import Contract
from web3.exceptions import Web3Exception
from blockchain.models import BlockchainTransaction
from blockchain.services.contracts import bind_contract_to_web3
from blockchain.services.rpc import connect_to_rpc
from utils.identifiers import is_valid_wallet_address, normalize_bytes32_hash, normalize_wallet_address
from ..models import (
    ISSUANCE_BATCH_OPERATION_TYPE,
    IssuanceBatch,
    IssuanceBatchApprovalLink,
    IssuanceBatchAttempt,
)
from .common import (
    PreparedBatchAction,
    _active_attempt,
    _batch_deposit_ids,
    _prepared_action,
)
from .links import (
    get_approval_link,
)


def _get_batch_chain(
    batch: IssuanceBatch,
) -> tuple[Web3, Contract, Contract, Contract]:
    """Connect to the saved network and bind the saved SojaCoin and batch module."""

    if not batch.network.active or not batch.batches_contract.active or not batch.soja_coin.active:
        raise ValidationError("A rede ou os contratos deste lote estão inativos.")

    web3 = connect_to_rpc(batch.network)

    for contract_address in (batch.batches_contract.address_normalized, batch.soja_coin.address_normalized):
        if not web3.eth.get_code(Web3.to_checksum_address(contract_address)):
            raise ValidationError("O RPC não encontrou código em um contrato salvo para este lote.")

    batch_contract = bind_contract_to_web3(web3, batch.batches_contract)
    soja_contract = bind_contract_to_web3(web3, batch.soja_coin)

    if normalize_wallet_address(str(batch_contract.functions.sojaCoin().call())) != batch.soja_coin.address_normalized:
        raise ValidationError("O módulo de lotes está ligado a outra SojaCoin.")

    if normalize_wallet_address(str(soja_contract.functions.issuanceBatchModule().call())) != batch.batches_contract.address_normalized:
        raise ValidationError("A SojaCoin não reconhece o módulo de lotes salvo.")

    return web3, batch_contract, soja_contract, bind_contract_to_web3(web3, batch.unit_registry)


def _check_pending_batch(batch: IssuanceBatch, contract: Contract) -> None:
    """Require the saved batch snapshot to match a pending on-chain batch."""

    if batch.chain_batch_id is None or batch.status not in {
        IssuanceBatch.Status.AWAITING_APPROVAL,
        IssuanceBatch.Status.APPROVAL_SUBMITTED,
    }:
        raise ValidationError("O lote não está aguardando aprovação do participante.")

    chain_batch = contract.functions.batches(batch.chain_batch_id).call()
    # Solidity enum value 1 is PendingApproval; the atomic call advances it and issues tokens.

    if int(chain_batch[7]) != 1:
        raise ValidationError("O lote não está pendente para aprovação e emissão.")

    if (
        normalize_wallet_address(str(chain_batch[0])) != batch.participant.wallet_address_normalized
        or normalize_wallet_address(str(chain_batch[1])) != batch.creator_address
        or int(chain_batch[2]) != batch.total_net_weight_kg
        or int(chain_batch[3]) != batch.receipt_rows.count()
        or int(chain_batch[5]) != batch.approval_deadline
        or normalize_bytes32_hash(Web3.to_hex(chain_batch[6])) != batch.summary_hash
    ):
        raise ValidationError("O lote salvo na plataforma diverge do estado atual na blockchain.")



def prepare_participant_approval_and_issue(
    *,
    token: str,
    wallet_address: str,
    wallet_chain_id: int,
) -> PreparedBatchAction:
    """Persist one participant transaction that atomically approves and issues SJC."""

    link = get_approval_link(token)
    batch = link.batch
    wallet = normalize_wallet_address(wallet_address)

    if not is_valid_wallet_address(wallet):
        raise ValidationError("Conecte uma carteira EVM válida.")

    if wallet != batch.participant.wallet_address_normalized:
        raise PermissionDenied("A carteira conectada não corresponde ao participante do lote.")

    if isinstance(wallet_chain_id, bool) or wallet_chain_id != batch.network.chain_id:
        raise ValidationError("A carteira está em outra rede.")

    if batch.receipt_rows.count() != 1:
        raise ValidationError("A aprovação com emissão automática está disponível para um recebimento por lote.")

    existing = _active_attempt(batch, IssuanceBatchAttempt.Kind.APPROVE_AND_ISSUE)

    if existing is not None:
        if existing.link_id != link.pk or existing.sender_address != wallet:
            raise ValidationError("Já existe uma tentativa aberta para este lote.")

        return _prepared_action(batch=batch, attempt=existing)

    web3, batch_contract, _soja_contract, _registry = _get_batch_chain(batch)
    _check_pending_batch(batch, batch_contract)

    chain_deposit_ids = [
        int(value)
        for value in batch_contract.functions.getBatchDepositIds(batch.chain_batch_id).call()
    ]

    local_deposit_ids = _batch_deposit_ids(batch)

    if chain_deposit_ids != local_deposit_ids or len(chain_deposit_ids) != 1:
        raise ValidationError("O lote na rede não corresponde ao recebimento salvo na plataforma.")

    if int(web3.eth.get_block("latest")["timestamp"]) >= batch.approval_deadline:
        raise ValidationError("O prazo deste lote expirou.")

    transaction_function = batch_contract.functions.approveAndIssueBatch(batch.chain_batch_id)

    try:
        # Simulate all approval, audit, inventory, permission, and CPR checks first.
        transaction_function.call({"from": Web3.to_checksum_address(wallet)})

    except (Web3Exception, ValueError) as error:
        raise ValidationError(
            "A rede recusou a simulação. Confira o prazo, a auditoria, o estoque e a permissão de emissão do lote."
        ) from error

    transaction_data = transaction_function._encode_transaction_data().lower()
    expected = {
        "batch_id": batch.chain_batch_id,
        "producer": wallet,
        "created_by": batch.creator_address,
        "deposit_id": local_deposit_ids[0],
        "amount_deposits": 1,
        "total_net_weight_kg": batch.total_net_weight_kg,
        "deadline": batch.approval_deadline,
        "summary_hash": batch.summary_hash,
    }

    try:
        with db_transaction.atomic():
            locked_batch = IssuanceBatch.objects.select_for_update().get(pk=batch.pk)
            locked_link = IssuanceBatchApprovalLink.objects.select_for_update().get(pk=link.pk)

            if locked_batch.status != IssuanceBatch.Status.AWAITING_APPROVAL:
                raise ValidationError("O lote deixou de aguardar aprovação.")

            if not locked_link.is_usable:
                raise ValidationError("O link de aprovação deixou de estar ativo.")

            active_attempt = _active_attempt(locked_batch, IssuanceBatchAttempt.Kind.APPROVE_AND_ISSUE)

            if active_attempt is not None:
                if active_attempt.link_id != locked_link.pk or active_attempt.sender_address != wallet:
                    raise ValidationError("Já existe uma tentativa aberta para este lote.")

                return _prepared_action(batch=locked_batch, attempt=active_attempt)

            tx_record = BlockchainTransaction(
                company=locked_batch.company,
                network=locked_batch.network,
                contract=locked_batch.batches_contract,
                operation_type=ISSUANCE_BATCH_OPERATION_TYPE,
                sender_address=wallet,
                status=BlockchainTransaction.Status.PREPARED,
            )
            tx_record.save()

            attempt = IssuanceBatchAttempt(
                batch=locked_batch,
                transaction=tx_record,
                link=locked_link,
                kind=IssuanceBatchAttempt.Kind.APPROVE_AND_ISSUE,
                sender_address=wallet,
                prepared_data=transaction_data,
                expected_arguments=expected,
            )
            attempt.save()

    except IntegrityError as error:
        existing = _active_attempt(batch, IssuanceBatchAttempt.Kind.APPROVE_AND_ISSUE)

        if existing is None:
            raise ValidationError("Não foi possível reservar a aprovação deste lote.") from error

        return _prepared_action(batch=batch, attempt=existing)

    return PreparedBatchAction(
        batch=batch,
        attempt=attempt,
        status="ready",
        chain_id=batch.network.chain_id,
        contract_address=batch.batches_contract.address_normalized,
        transaction_data=transaction_data,
    )
