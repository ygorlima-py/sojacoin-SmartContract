"""Prepare, submit and confirm unit-audit transactions on the configured chain."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone as datetime_timezone
from typing import Any, Literal
from uuid import uuid4

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import IntegrityError, transaction as db_transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from web3 import Web3
from web3.exceptions import TransactionNotFound, Web3Exception

from accounts.models import UserWallet
from accounts.rules.wallet_access import require_verified_wallet
from blockchain.models import BlockchainTransaction, UNIT_AUDIT_SUBMISSION_OPERATION_TYPE
from blockchain.services.rpc import connect_to_rpc
from blockchain.services.transaction_confirmation import (
    DecodedContractEvent,
    RequiredContractEventMissing,
    confirm_transaction_from_chain,
)
from blockchain.services.transactions import (
    fail_transaction,
    mark_transaction_reorged,
    submit_transaction,
)
from companies.models import Unit
from companies.rules.role_access import require_auditor_access
from receipts.services.documents import receipt_pdf_hash
from utils.identifiers import (
    is_valid_transaction_hash,
    normalize_transaction_hash,
    normalize_wallet_address,
)

from ..models import UnitAuditReport, UnitAuditTransactionAttempt
from .assignments import _get_confirmed_registration, _load_chain_assignment_state
from .reports import get_unit_audit_report
from .unit_status import BNB_TESTNET_CHAIN_ID


logger = logging.getLogger(__name__)

SubmissionStatus = Literal["ready", "recover", "submitted", "failed", "confirmed", "needs_review"]
ConfirmationStatus = Literal["pending", "failed", "confirmed", "needs_review"]


@dataclass(frozen=True)
class PreparedUnitAuditSubmission:
    """Return a persisted wallet request and its network-specific details."""

    status: SubmissionStatus
    attempt: UnitAuditTransactionAttempt | None
    chain_id: int
    auditor_address: str
    contract_address: str
    transaction_data: str


@dataclass(frozen=True)
class UnitAuditConfirmation:
    """Describe the result of checking one saved audit transaction."""

    status: ConfirmationStatus
    attempt: UnitAuditTransactionAttempt
    transaction: BlockchainTransaction


def _verified_auditor_wallet(
    *, actor: AbstractBaseUser, user_wallet_id: int
) -> UserWallet:
    """Require a verified, active wallet link owned by the signed-in auditor."""

    try:
        user_wallet = UserWallet.objects.select_related("wallet", "user").get(
            pk=user_wallet_id,
            user=actor,
            verification_status=UserWallet.VerificationStatus.VERIFIED,
            verified_at__isnull=False,
            revoked_at__isnull=True,
            wallet__active=True,
        )
        require_verified_wallet(user_wallet)
        return user_wallet
    except (UserWallet.DoesNotExist, PermissionDenied) as error:
        raise ValidationError(_("Conecte uma carteira verificada no seu perfil.")) from error


def _status_for_open_attempt(attempt: UnitAuditTransactionAttempt) -> SubmissionStatus:
    """Prevent resending once the wallet request has started or has a hash."""

    if attempt.transaction.status == BlockchainTransaction.Status.SUBMITTED:
        return "submitted"
    if attempt.submission_started_at is not None:
        return "recover"
    return "ready"


def _encode_audit_call(
    contract,
    unit_id: int,
    inventory_kg: int,
    report_hash: str,
) -> str:
    """Encode the exact UnitRegistry call without including a private file."""

    try:
        encoded = contract.functions.recordUnitAudit(
            unit_id,
            inventory_kg,
            bytes.fromhex(report_hash.removeprefix("0x")),
        )._encode_transaction_data()
    except (AttributeError, TypeError, ValueError, Web3Exception) as error:
        raise ValidationError(_("Não foi possível preparar o envio da auditoria.")) from error
    return str(encoded).lower()


def _simulate_audit_call(
    *,
    contract,
    unit_id: int,
    inventory_kg: int,
    report_hash: str,
    auditor_address: str,
    block_number: int,
) -> None:
    """Run the proposed call as the designated auditor before opening MetaMask."""

    try:
        contract.functions.recordUnitAudit(
            unit_id,
            inventory_kg,
            bytes.fromhex(report_hash.removeprefix("0x")),
        ).call(
            {"from": Web3.to_checksum_address(auditor_address)},
            block_identifier=block_number,
        )
    except Web3Exception as error:
        logger.info(
            "Unit audit simulation rejected for unit=%s (%s)",
            unit_id,
            type(error).__name__,
        )
        raise ValidationError(
            _(
                "O contrato recusou esta contagem. Confira o auditor, o estoque "
                "e a situação da unidade."
            )
        ) from error


def prepare_unit_audit_submission(
    *,
    company_id: int,
    unit_id: int,
    report_id: int,
    user_wallet_id: int,
    wallet_address: str,
    wallet_chain_id: int,
    actor: AbstractBaseUser,
) -> PreparedUnitAuditSubmission:
    """Validate, simulate and persist the exact audit call before wallet use."""

    membership, unit, access_grant = require_auditor_access(actor, company_id, unit_id)
    registration = _get_confirmed_registration(unit)
    network = registration.transaction.network
    if network.chain_id != BNB_TESTNET_CHAIN_ID:
        raise ValidationError(_("O envio da auditoria está configurado para a BNB Testnet."))
    if wallet_chain_id != network.chain_id:
        raise ValidationError(
            _("Troque a carteira para a rede %(network)s.")
            % {"network": network.name}
        )

    user_wallet = _verified_auditor_wallet(actor=actor, user_wallet_id=user_wallet_id)
    auditor_address = user_wallet.wallet.address_normalized
    connected_address = normalize_wallet_address(wallet_address)
    if connected_address != auditor_address:
        raise ValidationError(
            _(
                "A carteira conectada não é a carteira verificada deste auditor."
            )
        )

    report = get_unit_audit_report(
        company_id=company_id,
        unit_id=unit_id,
        report_id=report_id,
    )
    if report.registration_attempt_id != registration.pk:
        raise ValidationError(_("O relatório pertence a outro registro da unidade."))
    if report.status not in {UnitAuditReport.Status.DRAFT, UnitAuditReport.Status.PREPARED}:
        raise ValidationError(_("Este relatório não pode ser enviado neste estado."))

    context, _owner, current_auditor = _load_chain_assignment_state(unit, registration)
    if current_auditor != auditor_address:
        raise ValidationError(
            _(
                "A carteira verificada não é a designada como auditora "
                "desta unidade."
            )
        )

    open_attempt = (
        UnitAuditTransactionAttempt.objects.select_related(
            "transaction__network",
            "transaction__contract",
        )
        .filter(registration_attempt=registration, is_open=True)
        .first()
    )
    if open_attempt is not None:
        belongs_to_another_request = (
            open_attempt.report_id != report.pk
            or open_attempt.user_wallet_id != user_wallet.pk
        )
        if belongs_to_another_request:
            raise ValidationError(
                _(
                    "Já existe um envio de auditoria em andamento para esta unidade. "
                    "Confira-o antes de iniciar outro."
                )
            )
        return PreparedUnitAuditSubmission(
            _status_for_open_attempt(open_attempt),
            open_attempt,
            network.chain_id,
            open_attempt.auditor_address,
            open_attempt.transaction.contract.address_normalized,
            open_attempt.prepared_data,
        )

    report.refresh_from_db()
    if not report.is_complete or report.physical_inventory_kg is None:
        raise ValidationError(_("Informe o estoque contado e anexe o PDF antes de enviar."))
    if report.status != UnitAuditReport.Status.DRAFT:
        raise ValidationError(_("O relatório já está sendo enviado."))

    inventory_kg = report.physical_inventory_kg
    report_hash = report.report_hash
    contract = context.registry
    _simulate_audit_call(
        contract=contract,
        unit_id=int(unit.chain_unit_id or 0),
        inventory_kg=inventory_kg,
        report_hash=report_hash,
        auditor_address=auditor_address,
        block_number=context.block_number,
    )
    prepared_data = _encode_audit_call(
        contract,
        int(unit.chain_unit_id or 0),
        inventory_kg,
        report_hash,
    )

    if context.web3 is None:
        raise ConnectionError(_("Não foi possível preparar a conexão com a BNB."))
    try:
        with report.report_pdf.open("rb") as pdf_file:
            pdf_bytes = pdf_file.read()
    except OSError as error:
        raise ValidationError(
            _("O PDF deste rascunho não está disponível no armazenamento.")
        ) from error
    if receipt_pdf_hash(pdf_bytes) != report_hash:
        raise ValidationError(_("O PDF do rascunho mudou. Edite e salve o arquivo novamente."))

    stored_snapshot = ""
    transaction_record = BlockchainTransaction(
        company_id=company_id,
        network=network,
        contract=registration.transaction.contract,
        operation_type=UNIT_AUDIT_SUBMISSION_OPERATION_TYPE,
        sender_address=auditor_address,
        status=BlockchainTransaction.Status.PREPARED,
    )
    try:
        with db_transaction.atomic():
            Unit.objects.select_for_update().get(pk=unit.pk, company_id=company_id, active=True)
            locked_report = UnitAuditReport.objects.select_for_update().get(
                pk=report.pk,
                unit=unit,
                status=UnitAuditReport.Status.DRAFT,
            )
            if (
                locked_report.physical_inventory_kg != inventory_kg
                or locked_report.report_hash != report_hash
                or locked_report.report_pdf.name != report.report_pdf.name
            ):
                raise ValidationError(
                    _("O rascunho mudou durante a preparação. Atualize a página.")
                )
            if UnitAuditTransactionAttempt.objects.filter(
                registration_attempt=registration,
                is_open=True,
            ).exists():
                raise ValidationError(
                    _(
                        "Já existe um envio de auditoria em andamento para esta unidade."
                    )
                )

            snapshot_path = (
                f"audits/company_{company_id}/unit_{unit.pk}/attempts/{uuid4().hex}.pdf"
            )
            stored_snapshot = default_storage.save(snapshot_path, ContentFile(pdf_bytes))
            transaction_record.save()
            attempt = UnitAuditTransactionAttempt.objects.create(
                report=locked_report,
                unit=unit,
                registration_attempt=registration,
                membership=membership,
                user_wallet=user_wallet,
                requested_by=actor,
                transaction=transaction_record,
                chain_unit_id=int(unit.chain_unit_id or 0),
                auditor_address=auditor_address,
                physical_inventory_kg=inventory_kg,
                report_hash=report_hash,
                pdf_snapshot=stored_snapshot,
                original_filename=report.original_filename,
                size_bytes=report.size_bytes,
                prepared_data=prepared_data,
            )
            locked_report.status = UnitAuditReport.Status.PREPARED
            locked_report.save(update_fields=("status", "updated_at"))
    except IntegrityError as error:
        if stored_snapshot:
            default_storage.delete(stored_snapshot)
        raise ValidationError(
            _("Já existe um envio de auditoria em andamento para esta unidade. Atualize a página.")
        ) from error
    except Unit.DoesNotExist as error:
        if stored_snapshot:
            default_storage.delete(stored_snapshot)
        raise ValidationError(_("A unidade foi desativada. Atualize a página.")) from error
    except Exception:
        if stored_snapshot:
            default_storage.delete(stored_snapshot)
        raise

    return PreparedUnitAuditSubmission(
        "ready",
        attempt,
        network.chain_id,
        auditor_address,
        registration.transaction.contract.address_normalized,
        prepared_data,
    )


def mark_unit_audit_submission_started(attempt_id: int) -> UnitAuditTransactionAttempt:
    """Record the one-way point after which the browser must not resend blindly."""

    try:
        with db_transaction.atomic():
            attempt = (
                UnitAuditTransactionAttempt.objects.select_for_update()
                .select_related(
                    "unit",
                    "registration_attempt__transaction__network",
                    "transaction",
                )
                .get(pk=attempt_id)
            )
            transaction_record = BlockchainTransaction.objects.select_for_update().get(
                pk=attempt.transaction_id
            )
            if not attempt.is_open or attempt.needs_review:
                raise ValidationError(_("Esta auditoria não pode ser enviada neste estado."))
            if transaction_record.status == BlockchainTransaction.Status.SUBMITTED:
                return attempt
            if transaction_record.status != BlockchainTransaction.Status.PREPARED:
                raise ValidationError(_("Esta auditoria não pode ser enviada novamente."))
            _membership, _unit, _grant = require_auditor_access(
                attempt.membership.user,
                attempt.unit.company_id,
                attempt.unit_id,
            )
            verified_wallet = _verified_auditor_wallet(
                actor=attempt.membership.user,
                user_wallet_id=attempt.user_wallet_id,
            )
            context, _owner, current_auditor = _load_chain_assignment_state(
                attempt.unit,
                attempt.registration_attempt,
            )
            if (
                current_auditor != attempt.auditor_address
                or verified_wallet.wallet.address_normalized != attempt.auditor_address
                or context.registry.address.lower()
                != transaction_record.contract.address_normalized
            ):
                raise ValidationError(
                    _("A designação ou o contrato mudou. Prepare a auditoria novamente.")
                )
            if attempt.submission_started_at is None:
                attempt.submission_started_at = timezone.now()
                attempt.save(update_fields=("submission_started_at", "updated_at"))
            return attempt
    except UnitAuditTransactionAttempt.DoesNotExist as error:
        raise ValidationError(_("Tentativa de auditoria não encontrada.")) from error


def reject_unit_audit_submission(attempt_id: int) -> UnitAuditTransactionAttempt:
    """Close only an explicit wallet cancellation and restore the draft state."""

    try:
        attempt = UnitAuditTransactionAttempt.objects.select_related("transaction").get(
            pk=attempt_id
        )
    except UnitAuditTransactionAttempt.DoesNotExist as error:
        raise ValidationError(_("Tentativa de auditoria não encontrada.")) from error
    if not attempt.is_open or attempt.submission_started_at is None:
        raise ValidationError(_("Esta auditoria não está aguardando a carteira."))
    if attempt.transaction.status != BlockchainTransaction.Status.PREPARED:
        raise ValidationError(_("Uma transação enviada não pode ser marcada como recusada."))
    fail_transaction(attempt.transaction, _("O auditor recusou o envio na carteira."))
    attempt.refresh_from_db()
    return attempt


def register_unit_audit_transaction_hash(
    *, attempt_id: int, transaction_hash: str
) -> BlockchainTransaction | None:
    """Verify and save the wallet hash, preserving an unindexed result for retry."""

    canonical_hash = normalize_transaction_hash(transaction_hash)
    if not is_valid_transaction_hash(canonical_hash):
        raise ValidationError(_("A hash informada pela carteira é inválida."))
    try:
        with db_transaction.atomic():
            attempt = UnitAuditTransactionAttempt.objects.select_for_update().select_related(
                "transaction__network", "transaction__contract"
            ).get(pk=attempt_id)
            transaction_record = BlockchainTransaction.objects.select_for_update().get(
                pk=attempt.transaction_id
            )
            if attempt.returned_transaction_hash:
                if attempt.returned_transaction_hash != canonical_hash:
                    raise ValidationError(
                        _("Esta tentativa já guarda outra hash. Use a mesma hash.")
                    )
            else:
                attempt.returned_transaction_hash = canonical_hash
                attempt.save(update_fields=("returned_transaction_hash", "updated_at"))
            if transaction_record.transaction_hash:
                if transaction_record.transaction_hash == canonical_hash:
                    return transaction_record
                raise ValidationError(_("Esta tentativa já está ligada a outra transação."))
            if (
                not attempt.is_open
                or attempt.submission_started_at is None
                or transaction_record.status != BlockchainTransaction.Status.PREPARED
            ):
                raise ValidationError(_("Esta auditoria não está aguardando uma hash."))
    except UnitAuditTransactionAttempt.DoesNotExist as error:
        raise ValidationError(_("Tentativa de auditoria não encontrada.")) from error

    try:
        web3 = connect_to_rpc(transaction_record.network)
        chain_transaction = web3.eth.get_transaction(canonical_hash)
    except TransactionNotFound:
        return None
    except Web3Exception as error:
        raise ConnectionError(_("Não foi possível consultar a transação na BNB.")) from error

    actual_hash = normalize_transaction_hash(Web3.to_hex(chain_transaction["hash"]))
    if actual_hash != canonical_hash:
        raise ValidationError(_("A rede retornou outra hash de transação."))
    actual_sender = normalize_wallet_address(str(chain_transaction["from"]))
    if actual_sender != transaction_record.sender_address:
        raise ValidationError(_("A transação foi enviada por outra carteira."))

    actual_contract = normalize_wallet_address(str(chain_transaction.get("to") or ""))
    if actual_contract != transaction_record.contract.address_normalized:
        raise ValidationError(_("A transação chama outro contrato."))
    if (
        chain_transaction.get("chainId") is None
        or int(chain_transaction["chainId"]) != transaction_record.network.chain_id
    ):
        raise ValidationError(_("A transação pertence a outra rede."))
    if int(chain_transaction.get("value", 0)) != 0:
        raise ValidationError(_("A auditoria não pode transferir saldo nativo."))
    raw_data = chain_transaction.get("input", chain_transaction.get("data"))
    if isinstance(raw_data, (bytes, bytearray)):
        actual_data = Web3.to_hex(raw_data).lower()
    else:
        actual_data = str(raw_data).lower()

    if actual_data != attempt.prepared_data:
        raise ValidationError(_("A chamada enviada difere dos dados preparados."))

    return submit_transaction(transaction_record, canonical_hash)


def handle_unit_audited_event(
    transaction_record: BlockchainTransaction,
    event: DecodedContractEvent,
) -> None:
    """Accept only an event matching the exact report, auditor and unit snapshot."""

    if event.event_name != "UnitAudited":
        return
    try:
        attempt = UnitAuditTransactionAttempt.objects.select_related(
            "report", "unit", "registration_attempt__transaction__contract", "transaction__contract"
        ).get(transaction_id=transaction_record.pk)
        unit_id = int(event.args["unitId"])
        auditor = normalize_wallet_address(str(event.args["auditor"]))
        inventory_kg = int(event.args["physicalInventoryKg"])
        raw_hash = event.args["reportHash"]
        if isinstance(raw_hash, (bytes, bytearray)):
            report_hash = Web3.to_hex(raw_hash).lower()
        else:
            report_hash = str(raw_hash).lower()

        event_timestamp = int(event.args["timestamp"])
    except (UnitAuditTransactionAttempt.DoesNotExist, KeyError, TypeError, ValueError) as error:
        raise RequiredContractEventMissing(
            _("O evento de auditoria está incompleto ou sem tentativa correspondente.")
        ) from error
    event_contract = event.contract_instance
    if (
        unit_id != attempt.chain_unit_id
        or unit_id != attempt.unit.chain_unit_id
        or auditor != attempt.auditor_address
        or auditor != transaction_record.sender_address
        or inventory_kg != attempt.physical_inventory_kg
        or report_hash != attempt.report_hash
        or event_timestamp <= 0
        or transaction_record.contract_id != attempt.registration_attempt.transaction.contract_id
        or event_contract is None
        or event_contract.pk != transaction_record.contract_id
        or event.transaction_hash != transaction_record.transaction_hash
    ):
        raise RequiredContractEventMissing(
            _("O evento confirmado não corresponde à auditoria preparada.")
        )

    report = attempt.report
    if report.status not in {UnitAuditReport.Status.PREPARED, UnitAuditReport.Status.CONFIRMED}:
        raise RequiredContractEventMissing(_("O relatório não está aguardando confirmação."))
    report.status = UnitAuditReport.Status.CONFIRMED
    report.confirmed_at = datetime.fromtimestamp(event_timestamp, tz=datetime_timezone.utc)
    report.save(update_fields=("status", "confirmed_at", "updated_at"))


def confirm_unit_audit_submission(attempt_id: int) -> UnitAuditConfirmation:
    """Check the receipt and require a matching UnitAudited event."""

    try:
        attempt = UnitAuditTransactionAttempt.objects.select_related(
            "transaction__network", "transaction__contract", "report"
        ).get(pk=attempt_id)
    except UnitAuditTransactionAttempt.DoesNotExist as error:
        raise ValidationError(_("Tentativa de auditoria não encontrada.")) from error
    transaction_record = attempt.transaction
    if (
        attempt.needs_review
        or transaction_record.status == BlockchainTransaction.Status.REORGED
    ):
        return UnitAuditConfirmation("needs_review", attempt, transaction_record)
    if transaction_record.status == BlockchainTransaction.Status.CONFIRMED:
        if not _audit_confirmation_is_canonical(transaction_record):
            attempt.refresh_from_db()
            return UnitAuditConfirmation("needs_review", attempt, attempt.transaction)
    if transaction_record.status == BlockchainTransaction.Status.FAILED:
        return UnitAuditConfirmation("failed", attempt, transaction_record)
    if transaction_record.status not in {
        BlockchainTransaction.Status.SUBMITTED,
        BlockchainTransaction.Status.CONFIRMED,
    }:
        raise ValidationError(_("Esta transação ainda não foi enviada pela carteira."))

    try:
        checked = confirm_transaction_from_chain(
            transaction_record.pk,
            event_handler=handle_unit_audited_event,
            required_event_names=("UnitAudited",),
        )
    except RequiredContractEventMissing as error:
        with db_transaction.atomic():
            locked_attempt = UnitAuditTransactionAttempt.objects.select_for_update().get(
                pk=attempt.pk
            )
            locked_attempt.needs_review = True
            locked_attempt.review_reason = str(error)[:500]
            locked_attempt.is_open = False
            locked_attempt.save(
                update_fields=("needs_review", "review_reason", "is_open", "updated_at")
            )
            report = UnitAuditReport.objects.select_for_update().get(
                pk=attempt.report_id
            )
            report.status = UnitAuditReport.Status.NEEDS_REVIEW
            report.save(update_fields=("status", "updated_at"))
        attempt.refresh_from_db()
        return UnitAuditConfirmation("needs_review", attempt, transaction_record)

    attempt.refresh_from_db()
    if checked is None:
        return UnitAuditConfirmation("pending", attempt, attempt.transaction)
    if (
        checked.status == BlockchainTransaction.Status.CONFIRMED
        and not _audit_confirmation_is_canonical(checked)
    ):
        attempt.refresh_from_db()
        return UnitAuditConfirmation("needs_review", attempt, attempt.transaction)
    status: ConfirmationStatus = (
        "confirmed"
        if checked.status == BlockchainTransaction.Status.CONFIRMED
        else "failed"
    )
    return UnitAuditConfirmation(status, attempt, checked)


def _audit_confirmation_is_canonical(transaction_record: BlockchainTransaction) -> bool:
    """Mark a locally confirmed audit for review if its saved block was reorganized."""

    if transaction_record.block_number is None or not transaction_record.block_hash:
        raise ValidationError(_("A confirmação da auditoria não possui dados de bloco completos."))
    try:
        web3 = connect_to_rpc(transaction_record.network)
        canonical_block = web3.eth.get_block(transaction_record.block_number)
    except Web3Exception as error:
        raise ConnectionError(
            _("Não foi possível verificar o bloco da auditoria na BNB.")
        ) from error
    canonical_hash = normalize_transaction_hash(Web3.to_hex(canonical_block["hash"]))
    if canonical_hash == transaction_record.block_hash:
        return True

    mark_transaction_reorged(
        transaction_record,
        _("O bloco da transação foi reorganizado pela rede."),
    )
    transaction_record.refresh_from_db()
    return False
