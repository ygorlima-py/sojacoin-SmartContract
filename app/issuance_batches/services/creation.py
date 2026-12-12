"""Prepare issuance batches from confirmed receipts.

Creation snapshots the receipt and persists the wallet request before submission,
so retries continue the same operation when its outcome is uncertain."""

from __future__ import annotations

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction as db_transaction
from django.utils import timezone
from blockchain.models import BlockchainTransaction
from companies.rules.role_access import require_issuance_access
from receipts.models import Receipt, ReceiptBlockchainOperation
from ..models import ISSUANCE_BATCH_OPERATION_TYPE, IssuanceBatch, IssuanceBatchAttempt, IssuanceBatchReceipt
from .common import (
    HEX_BYTES_RE,
    PreparedBatchAction,
    _active_attempt,
    _active_batch_row,
    _active_contracts,
    _get_contracts,
    _get_live_receipt_operation,
    _load_receipt,
    _preflight_create_call,
    _prepared_action,
    _unresolved_batch_row,
    _validate_deposit_snapshot,
    _validate_issuer,
    _validate_unit_registration,
    _verified_operator_wallet,
    calculate_summary_hash,
)


def prepare_issuance_batch(
    *,
    user: AbstractBaseUser,
    company_id: int,
    receipt_id: int,
    deadline: int,
    sender_address: str,
) -> PreparedBatchAction:
    """Validate and persist a one-receipt batch before opening the employee wallet."""

    if isinstance(deadline, bool) or not isinstance(deadline, int) or deadline < 1:
        raise ValidationError("Informe um prazo de aprovação válido.")

    receipt = _load_receipt(company_id=company_id, receipt_id=receipt_id)
    operation = _get_live_receipt_operation(receipt)
    membership, _unit, _unit_access = require_issuance_access(user, company_id, receipt.unit_id)
    sender = _verified_operator_wallet(user=user, sender_address=sender_address)
    existing_row = _unresolved_batch_row(receipt)
    retry_batch: IssuanceBatch | None = None

    if existing_row is not None:
        existing_batch = existing_row.batch

        if existing_batch.status == IssuanceBatch.Status.CREATION_PREPARED:
            if existing_batch.creator_address != sender:
                raise PermissionDenied("Retome a criação com a mesma carteira que preparou o lote.")

            open_attempt = _active_attempt(existing_batch, IssuanceBatchAttempt.Kind.CREATE)
            if open_attempt is not None:
                return _prepared_action(batch=existing_batch, attempt=open_attempt)
            # A definitive wallet refusal or mined revert closes the old attempt.
            # The batch snapshot remains fixed and may receive a fresh transaction.
            retry_batch = existing_batch

            if deadline != existing_batch.approval_deadline:
                raise ValidationError("A tentativa anterior fixou outro prazo. Reabra o recebimento e use o prazo salvo.")
        else:
            raise ValidationError(
                f"O recebimento já está reservado pelo lote #{existing_batch.chain_batch_id or existing_batch.pk}."
            )

    historical_review = (
        IssuanceBatchReceipt.objects.filter(
            receipt=receipt,
            batch__status=IssuanceBatch.Status.NEEDS_REVIEW,
        )
        .select_related("batch")
        .first()
    )

    if historical_review is not None:
        raise ValidationError("Um lote anterior deste recebimento precisa de conferência antes de qualquer nova ação.")

    if receipt.company_id != company_id or membership.company_id != receipt.company_id:
        raise PermissionDenied("O recebimento não pertence à empresa autorizada.")
    
    if operation.network_id != receipt.blockchain_operation.network_id:
        raise ValidationError("A rede do lote deve ser a mesma rede que confirmou o recebimento.")
    
    if operation.status == ReceiptBlockchainOperation.Status.NEEDS_REVIEW:
        raise ValidationError("O recebimento precisa de conferência antes da criação do lote.")
    
    if deadline <= int(timezone.now().timestamp()):
        raise ValidationError("O prazo de aprovação precisa estar no futuro.")

    batch_contract_instance = _active_contracts(receipt=receipt, operation=operation)

    web3, soja_contract, registry_contract, batches_contract = _get_contracts(
        receipt=receipt,
        operation=operation,
        batches_instance=batch_contract_instance,
    )

    sender = _validate_issuer(
        user=user,
        company_id=company_id,
        receipt=receipt,
        sender_address=sender,
        operation=operation,
        registry_contract=registry_contract,
    )

    _validate_unit_registration(receipt=receipt, registry_contract=registry_contract)
    deposit_data = _validate_deposit_snapshot(
        receipt=receipt,
        operation=operation,
        soja_contract=soja_contract,
    )

    latest_block_time = int(web3.eth.get_block("latest")["timestamp"])
    # Use the chain clock as authority so a skewed Django host cannot prepare
    # an approval deadline that is already expired on the contract.
    if deadline <= latest_block_time:
        raise ValidationError("O prazo precisa ser posterior ao horário do bloco mais recente da rede.")

    deposit_id = deposit_data["deposit_id"]

    if int(batches_contract.functions.batchByDeposit(deposit_id).call()) != 0:
        raise ValidationError("A carga já está associada a um lote na blockchain.")

    if bool(batches_contract.functions.isDepositLocked(deposit_id).call()):
        raise ValidationError("A carga está bloqueada por outra operação de lote.")

    # Persist this immutable commitment before the wallet opens; the event,
    # participant's approval transaction and final contract reads must match it.
    summary_hash = calculate_summary_hash(**deposit_data)

    if retry_batch is not None:

        saved_row = retry_batch.receipt_rows.get()

        if (
            saved_row.deposit_id != deposit_data["deposit_id"]
            or saved_row.unit_chain_id != deposit_data["unit_id"]
            or saved_row.crop_year_bytes32 != deposit_data["crop_year"]
            or saved_row.invoice_key_hash != deposit_data["invoice_key_hash"]
            or saved_row.weighing_ticket_hash != deposit_data["weighing_ticket_hash"]
            or saved_row.net_weight_kg != deposit_data["net_weight_kg"]
            or retry_batch.summary_hash != summary_hash
        ):
            raise ValidationError("A carga mudou desde a tentativa anterior. O lote requer conferência.")

    _preflight_create_call(
        batches_contract=batches_contract,
        deposit_id=deposit_id,
        deadline=deadline,
        sender=sender,
    )

    transaction_data = batches_contract.functions.createIssuanceBatch(
        [deposit_id], deadline
    )._encode_transaction_data().lower()

    if not HEX_BYTES_RE.fullmatch(transaction_data):
        raise ValidationError("O servidor não conseguiu codificar a chamada do lote.")

    try:
        with db_transaction.atomic():
            locked_receipt = Receipt.objects.select_for_update().get(pk=receipt.pk)

            if retry_batch is not None:
                batch = IssuanceBatch.objects.select_for_update().get(pk=retry_batch.pk)

                if batch.status != IssuanceBatch.Status.CREATION_PREPARED or _active_attempt(
                    batch, IssuanceBatchAttempt.Kind.CREATE
                ) is not None:
                    raise ValidationError("Outra solicitação já retomou a criação deste lote.")

            else:
                if _unresolved_batch_row(locked_receipt) is not None:
                    raise ValidationError("Outra solicitação já reservou este recebimento para um lote.")

                batch = IssuanceBatch(
                    company=receipt.company,
                    participant=receipt.participant,
                    unit=receipt.unit,
                    network=operation.network,
                    soja_coin=operation.soja_coin,
                    unit_registry=operation.unit_registry,
                    batches_contract=batch_contract_instance,
                    created_by=user,
                    creator_address=sender,
                    total_net_weight_kg=deposit_data["net_weight_kg"],
                    approval_deadline=deadline,
                    summary_hash=summary_hash,
                    status=IssuanceBatch.Status.CREATION_PREPARED,
                )
                batch.save()

                IssuanceBatchReceipt(
                    batch=batch,
                    receipt=receipt,
                    deposit_id=deposit_id,
                    unit_chain_id=deposit_data["unit_id"],
                    crop_year_bytes32=deposit_data["crop_year"],
                    invoice_key_hash=deposit_data["invoice_key_hash"],
                    weighing_ticket_hash=deposit_data["weighing_ticket_hash"],
                    net_weight_kg=deposit_data["net_weight_kg"],
                ).save()

            transaction_record = BlockchainTransaction(
                company=receipt.company,
                network=operation.network,
                contract=batch_contract_instance,
                operation_type=ISSUANCE_BATCH_OPERATION_TYPE,
                sender_address=sender,
                status=BlockchainTransaction.Status.PREPARED,
            )

            transaction_record.save()

            attempt = IssuanceBatchAttempt(
                batch=batch,
                transaction=transaction_record,
                requested_by=user,
                kind=IssuanceBatchAttempt.Kind.CREATE,
                sender_address=sender,
                prepared_data=transaction_data,
                expected_arguments={
                    "deposit_ids": [deposit_id],
                    "deadline": deadline,
                    "participant": receipt.participant.wallet_address_normalized,
                    "total_net_weight_kg": deposit_data["net_weight_kg"],
                    "summary_hash": summary_hash,
                },
            )
            attempt.save()

    except IntegrityError as error:
        # The partial unique receipt reservation protects concurrent tabs/processes.
        existing = _active_batch_row(receipt)
        if existing is None:
            raise ValidationError("Não foi possível reservar esta carga para o lote.") from error

        existing_attempt = _active_attempt(existing.batch, IssuanceBatchAttempt.Kind.CREATE)

        if existing_attempt is None or existing_attempt.sender_address != sender:
            raise ValidationError("Outra solicitação já iniciou um lote para esta carga.") from error

        return _prepared_action(batch=existing.batch, attempt=existing_attempt)

    return PreparedBatchAction(
        batch=batch,
        attempt=attempt,
        status="ready",
        chain_id=operation.network.chain_id,
        contract_address=batch_contract_instance.address_normalized,
        transaction_data=transaction_data,
    )
