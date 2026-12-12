"""Explicit state transitions for blockchain transaction records."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction as db_transaction
from django.utils import timezone

from ..models import (
    CONTRACT_CONFIGURATION_OPERATION_TYPE,
    DEPLOYMENT_OPERATION_TYPE,
    BlockchainTransaction,
    DeploymentAttempt,
    DeploymentConfigurationAttempt,
    DeploymentProcess,
    UNIT_REGISTRATION_OPERATION_TYPE,
    UNIT_AUDITOR_ASSIGNMENT_OPERATION_TYPE,
    UNIT_AUDIT_SUBMISSION_OPERATION_TYPE,
    UnitRegistrationAttempt,
    UNIT_WALLET_PERMISSION_OPERATION_TYPE,
    UnitWalletPermissionAttempt,
    PARTICIPANT_REGISTRATION_OPERATION_TYPE,
    RECEIPT_OPERATION_TYPES,
)
from utils.identifiers import normalize_transaction_hash


def _lock_transaction(record: BlockchainTransaction) -> BlockchainTransaction:
    """Reload a transaction under a row lock before changing its state."""

    if record.pk is None:
        raise ValidationError("The transaction must be saved before a state transition.")
    return BlockchainTransaction.objects.select_for_update().get(pk=record.pk)


def _lock_deployment_process(record: BlockchainTransaction) -> DeploymentProcess | None:
    """Lock the related process before its attempt or transaction row."""

    attempt = (
        DeploymentAttempt.objects.select_related("step")
        .filter(transaction_id=record.pk)
        .first()
    )
    if attempt is None:
        configuration_attempt = (
            DeploymentConfigurationAttempt.objects.select_related("process")
            .filter(transaction_id=record.pk)
            .first()
        )
        if configuration_attempt is None:
            return None
        process_id = configuration_attempt.process_id
    else:
        process_id = attempt.step.process_id
    return DeploymentProcess.objects.select_for_update().get(pk=process_id)


def _lock_deployment_attempt(
    record: BlockchainTransaction,
) -> DeploymentAttempt | None:
    """Lock the attempt after its process row has been locked."""

    return (
        DeploymentAttempt.objects.select_for_update()
        .select_related("step")
        .filter(transaction_id=record.pk)
        .first()
    )


def _lock_configuration_attempt(
    record: BlockchainTransaction,
) -> DeploymentConfigurationAttempt | None:
    """Lock a setup attempt after its deployment process has been locked."""

    return (
        DeploymentConfigurationAttempt.objects.select_for_update()
        .filter(transaction_id=record.pk)
        .first()
    )


def _lock_unit_registration_attempt(
    record: BlockchainTransaction,
) -> UnitRegistrationAttempt | None:
    """Lock a unit registration attempt before its transaction row."""

    return (
        UnitRegistrationAttempt.objects.select_for_update()
        .filter(transaction_id=record.pk)
        .first()
    )


def _lock_unit_wallet_permission_attempt(
    record: BlockchainTransaction,
) -> UnitWalletPermissionAttempt | None:
    """Lock the wallet permission attempt before its transaction row."""

    return (
        UnitWalletPermissionAttempt.objects.select_for_update()
        .select_related("unit", "membership")
        .filter(transaction_id=record.pk)
        .first()
    )


def _lock_unit_auditor_assignment_attempt(
    record: BlockchainTransaction,
) -> Any | None:
    """Lock an audit assignment so it follows the shared transaction lifecycle."""

    if record.operation_type != UNIT_AUDITOR_ASSIGNMENT_OPERATION_TYPE:
        return None
    attempt_model = apps.get_model("audits", "UnitAuditorAssignmentAttempt")
    return (
        attempt_model.objects.select_for_update()
        .filter(transaction_id=record.pk)
        .first()
    )


def _lock_unit_audit_submission_attempt(record: BlockchainTransaction) -> Any | None:
    """Lock an audit-report attempt before changing its linked transaction."""

    if record.operation_type != UNIT_AUDIT_SUBMISSION_OPERATION_TYPE:
        return None
    attempt_model = apps.get_model("audits", "UnitAuditTransactionAttempt")
    return (
        attempt_model.objects.select_for_update()
        .select_related("report")
        .filter(transaction_id=record.pk)
        .first()
    )


def _close_failed_unit_audit_attempt(attempt: Any | None) -> None:
    """Release the unit's audit-send lock and restore its report to draft."""

    if attempt is None:
        return
    if attempt.is_open:
        attempt.is_open = False
        attempt.save(update_fields=("is_open", "updated_at"))
    report_model = apps.get_model("audits", "UnitAuditReport")
    report = report_model.objects.select_for_update().get(pk=attempt.report_id)
    if report.status == "prepared":
        report.status = "draft"
        report.save(update_fields=("status", "updated_at"))


def _mark_unit_audit_attempt_for_review(attempt: Any | None, reason: str) -> None:
    """Keep a reorganized audit from being shown as confirmed."""

    if attempt is None:
        return
    attempt.needs_review = True
    attempt.review_reason = reason.strip()[:500] or "A transação foi reorganizada pela rede."
    attempt.is_open = False
    attempt.save(update_fields=("needs_review", "review_reason", "is_open", "updated_at"))
    report_model = apps.get_model("audits", "UnitAuditReport")
    report = report_model.objects.select_for_update().get(pk=attempt.report_id)
    if report.status == "confirmed":
        report.status = "needs_review"
        report.save(update_fields=("status", "updated_at"))


def _lock_participant_registration_attempt(
    record: BlockchainTransaction,
) -> Any | None:
    """Lock the participant attempt without importing its app during startup."""

    attempt_model = apps.get_model("participants", "ParticipantRegistrationAttempt")
    return (
        attempt_model.objects.select_for_update()
        .select_related("terms")
        .filter(transaction_id=record.pk)
        .first()
    )


def _lock_receipt_blockchain_attempt(
    record: BlockchainTransaction,
) -> Any | None:
    """Lock the receipt action attached to a transaction, when it is one of ours."""

    if record.operation_type not in RECEIPT_OPERATION_TYPES:
        return None
    attempt_model = apps.get_model("receipts", "ReceiptBlockchainAttempt")
    return (
        attempt_model.objects.select_for_update()
        .select_related("operation__receipt")
        .filter(transaction_id=record.pk)
        .first()
    )


def _lock_issuance_batch_attempt(record: BlockchainTransaction) -> Any | None:
    """Lock an issuance-batch action when this transaction belongs to that app."""

    if record.operation_type != "issuance_batch":
        return None
    attempt_model = apps.get_model("issuance_batches", "IssuanceBatchAttempt")
    return (
        attempt_model.objects.select_for_update()
        .filter(transaction_id=record.pk)
        .first()
    )


def _lock_redemption_attempt(record: BlockchainTransaction) -> Any | None:
    """Lock a redemption action when this transaction belongs to redemptions."""

    if record.operation_type != "redemption":
        return None
    attempt_model = apps.get_model("redemptions", "RedemptionAttempt")
    return (
        attempt_model.objects.select_for_update()
        .select_related("redemption")
        .filter(transaction_id=record.pk)
        .first()
    )


def _mark_receipt_operation_for_review(attempt: Any | None) -> None:
    """Keep the local load from appearing complete after one of its calls reorgs."""

    if attempt is None:
        return
    operation_model = apps.get_model("receipts", "ReceiptBlockchainOperation")
    receipt_model = apps.get_model("receipts", "Receipt")
    operation = operation_model.objects.select_for_update().get(pk=attempt.operation_id)
    if operation.status in {"in_progress", "confirmed"}:
        operation.status = "needs_review"
        operation.save(update_fields=("status", "updated_at"))
    if attempt.is_open:
        attempt.is_open = False
        attempt.save(update_fields=("is_open", "updated_at"))
    receipt = receipt_model.objects.select_for_update().get(pk=operation.receipt_id)
    if receipt.status in {"blockchain_in_progress", "blockchain_confirmed"}:
        receipt.status = "needs_review"
        receipt.save(update_fields=("status", "updated_at"))


def _mark_issuance_batch_for_review(attempt: Any | None, reason: str) -> None:
    """Prevent a reorganized batch action from remaining locally confirmed."""

    if attempt is None:
        return
    if attempt.is_open:
        attempt.is_open = False
        attempt.save(update_fields=("is_open", "updated_at"))
    batch_model = apps.get_model("issuance_batches", "IssuanceBatch")
    batch = batch_model.objects.select_for_update().get(pk=attempt.batch_id)
    if batch.status != "needs_review":
        batch.status = "needs_review"
        if not batch.review_reason:
            batch.review_reason = reason.strip() or "A transação foi reorganizada pela rede."
        batch.save(update_fields=("status", "review_reason", "updated_at"))


def _mark_deployment_process_for_review(record: BlockchainTransaction) -> None:
    """Keep a deployment process from appearing complete after a reorganization."""

    attempt = (
        DeploymentAttempt.objects.select_related("step")
        .filter(transaction_id=record.pk)
        .first()
    )
    if attempt is not None:
        process_id = attempt.step.process_id
    else:
        configuration_attempt = (
            DeploymentConfigurationAttempt.objects.select_related("process")
            .filter(transaction_id=record.pk)
            .first()
        )
        if configuration_attempt is None:
            return
        process_id = configuration_attempt.process_id

    process = DeploymentProcess.objects.select_for_update().get(pk=process_id)
    if process.status in {
        DeploymentProcess.Status.IN_PROGRESS,
        DeploymentProcess.Status.DEPLOYED,
    }:
        process.status = DeploymentProcess.Status.NEEDS_REVIEW
        process.save()


def submit_transaction(
    record: BlockchainTransaction,
    transaction_hash: str,
    *,
    submitted_at: datetime | None = None,
) -> BlockchainTransaction:
    """Move a prepared transaction to submitted after receiving its hash."""

    canonical_hash = normalize_transaction_hash(transaction_hash)
    
    with db_transaction.atomic(): 
        # Both deployment and setup use process -> attempt -> transaction order.
        process = _lock_deployment_process(record)
        _deployment_attempt = (
            _lock_deployment_attempt(record) if process is not None else None
        )
        configuration_attempt = (
            _lock_configuration_attempt(record) if process is not None else None
        )
        unit_attempt = (
            _lock_unit_registration_attempt(record)
            if record.operation_type == UNIT_REGISTRATION_OPERATION_TYPE
            else None
        )
        wallet_permission_attempt = (
            _lock_unit_wallet_permission_attempt(record)
            if record.operation_type == UNIT_WALLET_PERMISSION_OPERATION_TYPE
            else None
        )
        
        auditor_assignment_attempt = _lock_unit_auditor_assignment_attempt(record)
        unit_audit_attempt = _lock_unit_audit_submission_attempt(record)
        participant_attempt = (
            _lock_participant_registration_attempt(record)
            if record.operation_type == PARTICIPANT_REGISTRATION_OPERATION_TYPE
            else None
        )
        
        receipt_attempt = _lock_receipt_blockchain_attempt(record)
        issuance_batch_attempt = _lock_issuance_batch_attempt(record)
        redemption_attempt = _lock_redemption_attempt(record)
        locked = _lock_transaction(record)

        if locked.status == BlockchainTransaction.Status.SUBMITTED:
            if locked.transaction_hash == canonical_hash:
                return locked
            raise ValidationError("A submitted transaction cannot change its hash.")
        
        if locked.status != BlockchainTransaction.Status.PREPARED:
            raise ValidationError("Only a prepared transaction can be submitted.")

        if (
            locked.operation_type == DEPLOYMENT_OPERATION_TYPE
            and (process is None or _deployment_attempt is None)
        ):
            raise ValidationError(
                "A implantação precisa estar vinculada a uma etapa antes do envio."
            )
            
        if (
            locked.operation_type == CONTRACT_CONFIGURATION_OPERATION_TYPE
            and (process is None or configuration_attempt is None)
        ):
            raise ValidationError(
                "A configuração precisa estar vinculada a uma tentativa do processo."
            )
            
        if (
            locked.operation_type == UNIT_REGISTRATION_OPERATION_TYPE
            and unit_attempt is None
        ):
            raise ValidationError(
                "O registro da unidade precisa estar vinculado a uma tentativa salva."
            )
            
        if unit_attempt is not None and (
            not unit_attempt.is_open or unit_attempt.submission_started_at is None
        ):
            raise ValidationError(
                "A tentativa de registro da unidade não está aguardando envio."
            )
        if locked.operation_type == UNIT_WALLET_PERMISSION_OPERATION_TYPE:
            if wallet_permission_attempt is None:
                raise ValidationError(
                    "A permissão da carteira não está ligada a uma tentativa salva."
                )
                
            if (
                not wallet_permission_attempt.is_open
                or wallet_permission_attempt.submission_started_at is None
            ):
                raise ValidationError(
                    "A tentativa de permissão não está aguardando o envio da carteira."
                )
        if locked.operation_type == UNIT_AUDITOR_ASSIGNMENT_OPERATION_TYPE and (
            auditor_assignment_attempt is None
            or not auditor_assignment_attempt.is_open
            or auditor_assignment_attempt.submission_started_at is None
        ):
            raise ValidationError(
                "A designação do auditor não está aguardando o envio da carteira."
            )
        
        if locked.operation_type == UNIT_AUDIT_SUBMISSION_OPERATION_TYPE and (
            unit_audit_attempt is None
            or not unit_audit_attempt.is_open
            or unit_audit_attempt.submission_started_at is None
        ):
            raise ValidationError(
                "O relatório de auditoria não está aguardando o envio da carteira."
            )
        if locked.operation_type == PARTICIPANT_REGISTRATION_OPERATION_TYPE:
            if participant_attempt is None:
                raise ValidationError(
                    "A transação do participante não está ligada a uma tentativa salva."
                )
            if (
                not participant_attempt.is_open
                or participant_attempt.submission_started_at is None
            ):
                raise ValidationError(
                    "A tentativa do participante não está aguardando o envio da carteira."
                )
        
        if locked.operation_type in RECEIPT_OPERATION_TYPES and (
            receipt_attempt is None
            or not receipt_attempt.is_open
            or receipt_attempt.submission_started_at is None
        ):
            raise ValidationError(
                "A chamada do recebimento não está aguardando o envio da carteira."
            )
        
        if locked.operation_type == "issuance_batch" and (
            issuance_batch_attempt is None
            or not issuance_batch_attempt.is_open
            or issuance_batch_attempt.submission_started_at is None
        ):
            raise ValidationError("A tentativa do lote não está aguardando envio da carteira.")

        if locked.operation_type == "redemption" and (
            redemption_attempt is None
            or not redemption_attempt.is_open
            or redemption_attempt.submission_started_at is None
        ):
            raise ValidationError("A tentativa de resgate não está aguardando o envio da carteira.")
        
        if (
            locked.operation_type == DEPLOYMENT_OPERATION_TYPE
            and process is not None
            and process.status != DeploymentProcess.Status.IN_PROGRESS
        ):
            raise ValidationError(
                "A implantação só pode enviar transações enquanto estiver em andamento."
            )
        
        if (
            locked.operation_type == CONTRACT_CONFIGURATION_OPERATION_TYPE
            and process is not None
            and process.status != DeploymentProcess.Status.DEPLOYED
        ):
            raise ValidationError(
                "As configurações só podem ser enviadas após os nove contratos."
            )

        locked.transaction_hash = canonical_hash
        locked.submitted_at = submitted_at or timezone.now()
        locked.status = BlockchainTransaction.Status.SUBMITTED
        locked.save()
        
        return locked


def confirm_transaction(
    record: BlockchainTransaction,
    block_number: int,
    block_hash: str,
    *,
    confirmed_at: datetime | None = None,
) -> BlockchainTransaction:
    """Mark a submitted transaction confirmed with observed block data."""

    if block_number < 0:
        raise ValidationError("The block number cannot be negative.")
    canonical_block_hash = normalize_transaction_hash(block_hash)
    with db_transaction.atomic():
        # Keep deployment transition locks in the same order as the send path.
        process = _lock_deployment_process(record)
        _deployment_attempt = (
            _lock_deployment_attempt(record) if process is not None else None
        )
        _configuration_attempt = (
            _lock_configuration_attempt(record) if process is not None else None
        )
        unit_attempt = (
            _lock_unit_registration_attempt(record)
            if record.operation_type == UNIT_REGISTRATION_OPERATION_TYPE
            else None
        )
        wallet_permission_attempt = (
            _lock_unit_wallet_permission_attempt(record)
            if record.operation_type == UNIT_WALLET_PERMISSION_OPERATION_TYPE
            else None
        )
        auditor_assignment_attempt = _lock_unit_auditor_assignment_attempt(record)
        unit_audit_attempt = _lock_unit_audit_submission_attempt(record)
        participant_attempt = (
            _lock_participant_registration_attempt(record)
            if record.operation_type == PARTICIPANT_REGISTRATION_OPERATION_TYPE
            else None
        )
        receipt_attempt = _lock_receipt_blockchain_attempt(record)
        issuance_batch_attempt = _lock_issuance_batch_attempt(record)
        redemption_attempt = _lock_redemption_attempt(record)
        locked = _lock_transaction(record)
        if locked.status == BlockchainTransaction.Status.CONFIRMED:
            if locked.block_number == block_number and locked.block_hash == canonical_block_hash:
                return locked
            raise ValidationError("A confirmed transaction cannot change its block data.")
        if locked.status != BlockchainTransaction.Status.SUBMITTED:
            raise ValidationError("Only a submitted transaction can be confirmed.")
        if locked.operation_type == UNIT_REGISTRATION_OPERATION_TYPE and unit_attempt is None:
            raise ValidationError(
                "A tentativa de registro da unidade não foi encontrada."
            )
        if (
            locked.operation_type == UNIT_WALLET_PERMISSION_OPERATION_TYPE
            and wallet_permission_attempt is None
        ):
            raise ValidationError("A tentativa de permissão da carteira não foi encontrada.")
        if (
            locked.operation_type == UNIT_AUDITOR_ASSIGNMENT_OPERATION_TYPE
            and auditor_assignment_attempt is None
        ):
            raise ValidationError("A tentativa de designação do auditor não foi encontrada.")
        if locked.operation_type == UNIT_AUDIT_SUBMISSION_OPERATION_TYPE and (
            unit_audit_attempt is None or not unit_audit_attempt.is_open
        ):
            raise ValidationError("A tentativa de auditoria não está aberta para confirmação.")
        if (
            locked.operation_type == PARTICIPANT_REGISTRATION_OPERATION_TYPE
            and participant_attempt is None
        ):
            raise ValidationError("A tentativa do participante não foi encontrada.")
        if locked.operation_type in RECEIPT_OPERATION_TYPES and receipt_attempt is None:
            raise ValidationError("A tentativa do recebimento não foi encontrada.")
        if locked.operation_type == "issuance_batch" and (
            issuance_batch_attempt is None or not issuance_batch_attempt.is_open
        ):
            raise ValidationError("A tentativa do lote não está aberta para confirmação.")
        if locked.operation_type == "redemption" and (
            redemption_attempt is None or not redemption_attempt.is_open
        ):
            raise ValidationError("A tentativa do resgate não está aberta para confirmação.")

        locked.block_number = block_number
        locked.block_hash = canonical_block_hash
        locked.confirmed_at = confirmed_at or timezone.now()
        locked.status = BlockchainTransaction.Status.CONFIRMED
        locked.save()
        if receipt_attempt is not None and receipt_attempt.is_open:
            receipt_attempt.is_open = False
            receipt_attempt.save(update_fields=("is_open", "updated_at"))
        if auditor_assignment_attempt is not None and auditor_assignment_attempt.is_open:
            auditor_assignment_attempt.is_open = False
            auditor_assignment_attempt.save(update_fields=("is_open", "updated_at"))
        if unit_audit_attempt is not None and unit_audit_attempt.is_open:
            unit_audit_attempt.is_open = False
            unit_audit_attempt.save(update_fields=("is_open", "updated_at"))
        if issuance_batch_attempt is not None and issuance_batch_attempt.is_open:
            issuance_batch_attempt.is_open = False
            issuance_batch_attempt.save(update_fields=("is_open", "updated_at"))
        if redemption_attempt is not None and redemption_attempt.is_open:
            redemption_attempt.is_open = False
            redemption_attempt.save(update_fields=("is_open", "updated_at"))
        return locked


def fail_transaction(
    record: BlockchainTransaction,
    error_message: str,
) -> BlockchainTransaction:
    """Mark a prepared or submitted transaction as failed."""

    with db_transaction.atomic():
        # Keep deployment state changes in the same process -> attempt ->
        # transaction lock order as preparation and submission.
        process = _lock_deployment_process(record)
        deployment_attempt = (
            _lock_deployment_attempt(record) if process is not None else None
        )
        configuration_attempt = (
            _lock_configuration_attempt(record) if process is not None else None
        )
        unit_attempt = (
            _lock_unit_registration_attempt(record)
            if record.operation_type == UNIT_REGISTRATION_OPERATION_TYPE
            else None
        )
        wallet_permission_attempt = (
            _lock_unit_wallet_permission_attempt(record)
            if record.operation_type == UNIT_WALLET_PERMISSION_OPERATION_TYPE
            else None
        )
        auditor_assignment_attempt = _lock_unit_auditor_assignment_attempt(record)
        unit_audit_attempt = _lock_unit_audit_submission_attempt(record)
        participant_attempt = (
            _lock_participant_registration_attempt(record)
            if record.operation_type == PARTICIPANT_REGISTRATION_OPERATION_TYPE
            else None
        )
        receipt_attempt = _lock_receipt_blockchain_attempt(record)
        issuance_batch_attempt = _lock_issuance_batch_attempt(record)
        redemption_attempt = _lock_redemption_attempt(record)
        locked = _lock_transaction(record)
        if locked.status == BlockchainTransaction.Status.FAILED:
            return locked
        if locked.status in {
            BlockchainTransaction.Status.CONFIRMED,
            BlockchainTransaction.Status.REORGED,
        }:
            raise ValidationError("A completed transaction cannot be marked failed.")

        if locked.operation_type == UNIT_REGISTRATION_OPERATION_TYPE and unit_attempt is None:
            raise ValidationError(
                "A tentativa de registro da unidade não foi encontrada."
            )
        if (
            locked.operation_type == UNIT_WALLET_PERMISSION_OPERATION_TYPE
            and wallet_permission_attempt is None
        ):
            raise ValidationError("A tentativa de permissão da carteira não foi encontrada.")
        if (
            locked.operation_type == UNIT_AUDITOR_ASSIGNMENT_OPERATION_TYPE
            and auditor_assignment_attempt is None
        ):
            raise ValidationError("A tentativa de designação do auditor não foi encontrada.")
        if locked.operation_type == UNIT_AUDIT_SUBMISSION_OPERATION_TYPE and (
            unit_audit_attempt is None or not unit_audit_attempt.is_open
        ):
            raise ValidationError("A tentativa de auditoria não pode ser encerrada neste estado.")
        if (
            locked.operation_type == PARTICIPANT_REGISTRATION_OPERATION_TYPE
            and participant_attempt is None
        ):
            raise ValidationError("A tentativa do participante não foi encontrada.")
        if locked.operation_type in RECEIPT_OPERATION_TYPES and receipt_attempt is None:
            raise ValidationError("A tentativa do recebimento não foi encontrada.")
        if locked.operation_type == "issuance_batch" and (
            issuance_batch_attempt is None or not issuance_batch_attempt.is_open
        ):
            raise ValidationError("A tentativa do lote não pode ser encerrada neste estado.")
        if locked.operation_type == "redemption" and redemption_attempt is None:
            raise ValidationError("A tentativa do resgate não foi encontrada.")

        locked.error_message = error_message.strip()
        locked.status = BlockchainTransaction.Status.FAILED
        locked.save()

        # A definitive failure releases the step's unique open-attempt slot.
        # The attempt and transaction stay in history for later review.
        if deployment_attempt is not None and deployment_attempt.is_open:
            deployment_attempt.is_open = False
            deployment_attempt.save(update_fields=("is_open", "updated_at"))
        if configuration_attempt is not None and configuration_attempt.is_open:
            configuration_attempt.is_open = False
            configuration_attempt.save(update_fields=("is_open", "updated_at"))
        if unit_attempt is not None and unit_attempt.is_open:
            unit_attempt.is_open = False
            unit_attempt.save(update_fields=("is_open", "updated_at"))
        if wallet_permission_attempt is not None and wallet_permission_attempt.is_open:
            wallet_permission_attempt.is_open = False
            wallet_permission_attempt.save(update_fields=("is_open", "updated_at"))
        if auditor_assignment_attempt is not None and auditor_assignment_attempt.is_open:
            auditor_assignment_attempt.is_open = False
            auditor_assignment_attempt.save(update_fields=("is_open", "updated_at"))
        _close_failed_unit_audit_attempt(unit_audit_attempt)
        if participant_attempt is not None and participant_attempt.is_open:
            participant_attempt.is_open = False
            participant_attempt.save(update_fields=("is_open", "updated_at"))
        if receipt_attempt is not None and receipt_attempt.is_open:
            receipt_attempt.is_open = False
            receipt_attempt.save(update_fields=("is_open", "updated_at"))
        if issuance_batch_attempt is not None and issuance_batch_attempt.is_open:
            issuance_batch_attempt.is_open = False
            issuance_batch_attempt.save(update_fields=("is_open", "updated_at"))
        _close_failed_redemption_attempt(redemption_attempt)
        return locked


def mark_transaction_reorged(
    record: BlockchainTransaction,
    reason: str,
) -> BlockchainTransaction:
    """Record that a previously confirmed transaction left the canonical chain."""

    with db_transaction.atomic():
        process = _lock_deployment_process(record)
        _deployment_attempt = (
            _lock_deployment_attempt(record) if process is not None else None
        )
        _configuration_attempt = (
            _lock_configuration_attempt(record) if process is not None else None
        )
        participant_attempt = (
            _lock_participant_registration_attempt(record)
            if record.operation_type == PARTICIPANT_REGISTRATION_OPERATION_TYPE
            else None
        )
        receipt_attempt = _lock_receipt_blockchain_attempt(record)
        issuance_batch_attempt = _lock_issuance_batch_attempt(record)
        redemption_attempt = _lock_redemption_attempt(record)
        auditor_assignment_attempt = _lock_unit_auditor_assignment_attempt(record)
        unit_audit_attempt = _lock_unit_audit_submission_attempt(record)
        locked = _lock_transaction(record)
        if locked.status == BlockchainTransaction.Status.REORGED:
            _mark_deployment_process_for_review(locked)
            _mark_participant_terms_for_review(participant_attempt)
            _mark_receipt_operation_for_review(receipt_attempt)
            _mark_issuance_batch_for_review(issuance_batch_attempt, reason)
            _mark_redemption_for_review(redemption_attempt)
            _mark_auditor_assignment_for_review(auditor_assignment_attempt, reason)
            _mark_unit_audit_attempt_for_review(unit_audit_attempt, reason)
            return locked
        if locked.status != BlockchainTransaction.Status.CONFIRMED:
            raise ValidationError("Only a confirmed transaction can be reorged.")

        locked.error_message = reason.strip()
        locked.status = BlockchainTransaction.Status.REORGED
        locked.save()
        _mark_deployment_process_for_review(locked)
        _mark_participant_terms_for_review(participant_attempt)
        _mark_receipt_operation_for_review(receipt_attempt)
        _mark_issuance_batch_for_review(issuance_batch_attempt, reason)
        _mark_redemption_for_review(redemption_attempt)
        _mark_auditor_assignment_for_review(auditor_assignment_attempt, reason)
        _mark_unit_audit_attempt_for_review(unit_audit_attempt, reason)
        return locked


def _close_failed_redemption_attempt(attempt: Any | None) -> None:
    """Release an open redemption lock and roll back in-flight pre-chain statuses."""

    if attempt is None:
        return
    if attempt.is_open:
        attempt.is_open = False
        attempt.save(update_fields=("is_open", "updated_at"))
    redemption_model = apps.get_model("redemptions", "Redemption")
    redemption = redemption_model.objects.select_for_update().get(pk=attempt.redemption_id)
    rollback_map = {
        "request_submitted": "awaiting_participant",
        "authorization_submitted": "requested",
        "completion_submitted": "authorized",
        "cancel_submitted": "requested" if redemption.authorized_at is None else "authorized",
    }
    target_status = rollback_map.get(redemption.status)
    if target_status:
        redemption.status = target_status
        redemption.save(update_fields=("status", "updated_at"))


def _mark_redemption_for_review(attempt: Any | None) -> None:
    """Flag a redemption for review when its confirmed transaction is reorged."""

    if attempt is None:
        return
    if attempt.is_open:
        attempt.is_open = False
        attempt.save(update_fields=("is_open", "updated_at"))
    redemption_model = apps.get_model("redemptions", "Redemption")
    redemption = redemption_model.objects.select_for_update().get(pk=attempt.redemption_id)
    if redemption.status != "needs_review":
        redemption.status = "needs_review"
        redemption.save(update_fields=("status", "updated_at"))


def _mark_auditor_assignment_for_review(attempt: Any | None, reason: str) -> None:
    """Mark a formerly confirmed auditor assignment for review after a reorg."""

    if attempt is None:
        return
    attempt.needs_review = True
    attempt.review_reason = reason.strip()[:500] or "A transação foi reorganizada pela rede."
    if attempt.is_open:
        attempt.is_open = False
    attempt.save(
        update_fields=("needs_review", "review_reason", "is_open", "updated_at")
    )


def _mark_participant_terms_for_review(attempt: Any | None) -> None:
    """Hide a participant registration after its transaction is marked reorganized."""

    if attempt is None:
        return
    if attempt.is_open:
        attempt.is_open = False
        attempt.save(update_fields=("is_open", "updated_at"))
    terms = attempt.terms
    terms.status = "needs_review"
    terms.save(update_fields=("status", "updated_at"))
