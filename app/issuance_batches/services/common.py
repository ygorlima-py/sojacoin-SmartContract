"""Shared batch data types, receipt eligibility, and on-chain validation helpers.

These helpers centralize authorization and snapshot checks used by the batch
lifecycle. Receipt reservations remain active until the lifecycle releases them."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from collections.abc import Iterable
from typing import Any, Literal
from eth_abi import encode as abi_encode
from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import QuerySet
from web3 import Web3
from web3.contract import Contract
from web3.exceptions import Web3Exception
from accounts.models import UserWallet
from accounts.rules.wallet_access import require_verified_wallet
from blockchain.models import BlockchainTransaction, ContractInstance
from blockchain.services.contracts import bind_contract_to_web3
from blockchain.services.rpc import connect_to_rpc
from companies.rules.role_access import require_issuance_access
from receipts.models import Receipt, ReceiptBlockchainAttempt, ReceiptBlockchainOperation
from utils.identifiers import is_valid_wallet_address, normalize_bytes32_hash, normalize_wallet_address
from ..models import (
    IssuanceBatch,
    IssuanceBatchAttempt,
    IssuanceBatchReceipt,
)


logger = logging.getLogger("issuance_batches.services")


# The bearer link remains available for review/cancellation for a bounded week.
# The contract's own batch deadline independently controls whether approval is valid.
LINK_LIFETIME = timedelta(days=7)
# Canonical lowercase byte strings persisted as the exact wallet calldata.
HEX_BYTES_RE = re.compile(r"0x(?:[0-9a-f]{2})+\Z")
# Every source receipt operation must have its three ordered calls confirmed.
REQUIRED_RECEIPT_CALLS = {
    ReceiptBlockchainAttempt.CallKind.OPEN,
    ReceiptBlockchainAttempt.CallKind.CONFIRM_WEIGHING,
    ReceiptBlockchainAttempt.CallKind.LINK_INVOICE,
}
# These states keep a receipt reserved. Only a confirmed cancellation releases it.
ACTIVE_BATCH_STATUSES = {
    IssuanceBatch.Status.CREATION_PREPARED,
    IssuanceBatch.Status.CREATION_SUBMITTED,
    IssuanceBatch.Status.AWAITING_APPROVAL,
    IssuanceBatch.Status.APPROVAL_SUBMITTED,
    IssuanceBatch.Status.COMPLETED,
    IssuanceBatch.Status.CANCEL_SUBMITTED,
    IssuanceBatch.Status.NEEDS_REVIEW,
}
@dataclass(frozen=True)
class PreparedBatchAction:
    """Return the saved MetaMask request and its recovery state."""

    batch: IssuanceBatch
    attempt: IssuanceBatchAttempt
    status: Literal["ready", "recover", "submitted"]
    chain_id: int
    contract_address: str
    transaction_data: str


@dataclass(frozen=True)
class BatchTransactionResult:
    """Describe whether one prepared batch transaction is pending or reconciled."""

    status: Literal["pending", "failed", "confirmed", "needs_review"]
    attempt: IssuanceBatchAttempt
    transaction: BlockchainTransaction


def calculate_summary_hash(
    *,
    deposit_id: int,
    unit_id: int,
    crop_year: str,
    invoice_key_hash: str,
    weighing_ticket_hash: str,
    net_weight_kg: int,
) -> str:
    """Reproduce Solidity's iterative ``abi.encode`` summary for a single receipt.

    The contract hashes the array length first, then folds each receipt into the
    previous digest. Preserving that order and each ABI type is essential: the
    result commits to the exact load the participant approves in the contract.
    """

    if min(deposit_id, unit_id, net_weight_kg) < 1:
        raise ValidationError("O ID da carga, o ID da unidade e o peso precisam ser positivos.")

    crop_year_hash = normalize_bytes32_hash(crop_year)
    invoice_hash = normalize_bytes32_hash(invoice_key_hash)
    ticket_hash = normalize_bytes32_hash(weighing_ticket_hash)

    for value in (crop_year_hash, invoice_hash, ticket_hash):
        if len(bytes.fromhex(value[2:])) != 32:
            raise ValidationError("O resumo do lote contém uma hash bytes32 inválida.")

    # The first digest commits the receipt count. Each following digest folds
    # one receipt into this accumulator using Solidity's exact ABI field order.
    summary = Web3.keccak(abi_encode(["uint256"], [1]))
    summary = Web3.keccak(
        abi_encode(
            ["bytes32", "uint256", "uint256", "bytes32", "bytes32", "bytes32", "uint256"],
            [summary, deposit_id, unit_id, bytes.fromhex(crop_year_hash[2:]),
             bytes.fromhex(invoice_hash[2:]), bytes.fromhex(ticket_hash[2:]), net_weight_kg],
        )
    )
    return Web3.to_hex(summary).lower()


def _load_receipt(*, company_id: int, receipt_id: int) -> Receipt:
    """Load a receipt and its immutable source data inside company scope."""

    try:
        return (
            Receipt.objects.select_related(
                "company",
                "participant",
                "unit",
                "weighing_ticket",
                "tax_invoice",
                "blockchain_operation__network",
                "blockchain_operation__soja_coin",
                "blockchain_operation__unit_registry",
            )
            .prefetch_related("blockchain_operation__attempts__transaction")
            .get(pk=receipt_id, company_id=company_id)
        )
    except Receipt.DoesNotExist as error:
        raise ValidationError("O recebimento não pertence à empresa selecionada.") from error


def _load_batch(*, company_id: int, batch_id: int) -> IssuanceBatch:
    """Load a batch with its fixed deployment and participant references."""

    try:
        return IssuanceBatch.objects.select_related(
            "company",
            "participant",
            "unit",
            "network",
            "soja_coin",
            "unit_registry",
            "batches_contract",
            "created_by",
        ).get(pk=batch_id, company_id=company_id)
        
    except IssuanceBatch.DoesNotExist as error:
        raise ValidationError("O lote não pertence à empresa selecionada.") from error


def _get_attempt(*, company_id: int, batch_id: int, attempt_id: int) -> IssuanceBatchAttempt:
    """Scope an attempt through its batch and company before any state change."""

    try:
        return IssuanceBatchAttempt.objects.select_related(
            "batch__company",
            "batch__participant",
            "batch__network",
            "batch__soja_coin",
            "batch__unit_registry",
            "batch__batches_contract",
            "transaction__network",
            "transaction__contract",
            "link",
        ).get(pk=attempt_id, batch_id=batch_id, batch__company_id=company_id)
    except IssuanceBatchAttempt.DoesNotExist as error:
        raise ValidationError("A tentativa não pertence a este lote.") from error


def _active_batch_row(receipt: Receipt) -> IssuanceBatchReceipt | None:
    """Return the current batch reservation for the receipt, if one exists."""

    return (
        IssuanceBatchReceipt.objects.select_related("batch")
        .filter(receipt=receipt, is_current=True)
        .order_by("-pk")
        .first()
    )


def _unresolved_batch_row(receipt: Receipt) -> IssuanceBatchReceipt | None:
    """Find any batch that still owns or may still own this chain deposit."""

    return (
        IssuanceBatchReceipt.objects.select_related("batch")
        .filter(receipt=receipt, batch__status__in=ACTIVE_BATCH_STATUSES)
        .order_by("-pk")
        .first()
    )


def get_issuance_candidate_receipts(
    *,
    company_id: int,
    unit_ids: Iterable[int],
) -> QuerySet[Receipt]:
    """Return confirmed, positive-weight receipts not reserved by an active batch.

    The reservation exclusion uses ``ACTIVE_BATCH_STATUSES``, the same state set
    used by ``_unresolved_batch_row`` during batch preparation. Keeping this
    query in the service prevents the dashboard from offering a load that the
    creation workflow already considers locked.
    """

    reserved_receipt_ids = IssuanceBatchReceipt.objects.filter(
        batch__status__in=ACTIVE_BATCH_STATUSES,
    ).values("receipt_id")
    return (
        Receipt.objects.filter(
            company_id=company_id,
            unit_id__in=unit_ids,
            unit__active=True,
            status=Receipt.Status.BLOCKCHAIN_CONFIRMED,
            weighing_ticket__net_weight_kg__gt=0,
        )
        .exclude(pk__in=reserved_receipt_ids)
        .select_related("participant", "unit", "weighing_ticket")
        .order_by("-created_at", "-pk")
    )


def _get_live_receipt_operation(receipt: Receipt) -> ReceiptBlockchainOperation:
    """Require a fully reconciled receipt operation and all three confirmed calls."""

    try:
        operation = receipt.blockchain_operation
    except ReceiptBlockchainOperation.DoesNotExist as error:
        raise ValidationError("O recebimento ainda não foi confirmado na blockchain.") from error
    if (
        receipt.status != Receipt.Status.BLOCKCHAIN_CONFIRMED
        or operation.status != ReceiptBlockchainOperation.Status.CONFIRMED
        or operation.deposit_id is None
    ):
        raise ValidationError("O recebimento não está confirmado e livre de revisão.")

    attempts = list(operation.attempts.select_related("transaction").all())
    latest_by_kind: dict[str, ReceiptBlockchainAttempt] = {}

    for attempt in attempts:
        if attempt.call_kind not in latest_by_kind or attempt.pk > latest_by_kind[attempt.call_kind].pk:
            latest_by_kind[attempt.call_kind] = attempt

    if set(latest_by_kind) != REQUIRED_RECEIPT_CALLS or any(
        latest_by_kind[kind].transaction.status != BlockchainTransaction.Status.CONFIRMED
        for kind in REQUIRED_RECEIPT_CALLS
    ):

        raise ValidationError("As três transações do recebimento precisam estar confirmadas.")

    if any(
        attempt.transaction.status == BlockchainTransaction.Status.REORGED
        for attempt in attempts
    ):

        raise ValidationError("O histórico do recebimento contém uma transação reorganizada.")

    return operation


def _active_contracts(
    *, receipt: Receipt, operation: ReceiptBlockchainOperation
) -> ContractInstance:
    """Require the saved batch module to match the receipt's company and network."""

    if not receipt.company.active or not receipt.unit.active or not operation.network.active:
        raise ValidationError("A empresa, unidade ou rede deste recebimento está inativa.")
    if (
        operation.soja_coin.company_id != receipt.company_id
        or operation.unit_registry.company_id != receipt.company_id
        or operation.soja_coin.network_id != operation.network_id
        or operation.unit_registry.network_id != operation.network_id
        or operation.soja_coin.kind != ContractInstance.Kind.SOJA_COIN
        or operation.unit_registry.kind != ContractInstance.Kind.UNIT_REGISTRY
        or not operation.soja_coin.active
        or not operation.unit_registry.active
    ):
        raise ValidationError("A operação do recebimento aponta para implantações inválidas.")
    try:
        batches = ContractInstance.objects.get(
            company_id=receipt.company_id,
            network_id=operation.network_id,
            kind=ContractInstance.Kind.ISSUANCE_BATCHES,
            active=True,
        )

    except ContractInstance.DoesNotExist as error:
        raise ValidationError("Não há TokenIssuanceBatches ativo para esta empresa e rede.") from error

    if batches.network_id != operation.network_id:
        raise ValidationError("O módulo de lotes não pertence à rede deste recebimento.")

    return batches


def _get_contracts(
    *,
    receipt: Receipt,
    operation: ReceiptBlockchainOperation,
    batches_instance: ContractInstance,
) -> tuple[Web3, Contract, Contract, Contract]:
    """Bind the three saved deployments and verify their reciprocal links on-chain."""

    web3 = connect_to_rpc(operation.network)
    addresses = (
        operation.soja_coin.address_normalized,
        operation.unit_registry.address_normalized,
        batches_instance.address_normalized,
    )

    if any(not web3.eth.get_code(Web3.to_checksum_address(address)) for address in addresses):
        raise ValidationError("Falta código de contrato em um dos endereços configurados para esta rede.")

    soja_coin = bind_contract_to_web3(web3, operation.soja_coin)
    registry = bind_contract_to_web3(web3, operation.unit_registry)
    batches = bind_contract_to_web3(web3, batches_instance)

    if normalize_wallet_address(str(soja_coin.functions.unitRegistry().call())) != registry.address.lower():
        raise ValidationError("A SojaCoin não aponta para o UnitRegistry salvo no recebimento.")

    if normalize_wallet_address(str(registry.functions.sojaCoin().call())) != soja_coin.address.lower():
        raise ValidationError("O UnitRegistry não aponta para a SojaCoin do recebimento.")

    if normalize_wallet_address(str(soja_coin.functions.issuanceBatchModule().call())) != batches.address.lower():
        raise ValidationError("A SojaCoin não está ligada a este TokenIssuanceBatches.")

    if normalize_wallet_address(str(batches.functions.sojaCoin().call())) != soja_coin.address.lower():
        raise ValidationError("O TokenIssuanceBatches está ligado a outra SojaCoin.")

    if receipt.unit.chain_unit_id is None:
        raise ValidationError("A unidade ainda não tem ID confirmado na blockchain.")

    return web3, soja_coin, registry, batches


def _verified_operator_wallet(*, user: AbstractBaseUser, sender_address: str) -> str:
    """Require a verified wallet owned by the current SaaS user."""

    sender = normalize_wallet_address(sender_address)
    if not is_valid_wallet_address(sender):
        raise ValidationError("Conecte uma carteira EVM válida.")

    link = (
        UserWallet.objects.select_related("user", "wallet")
        .filter(
            user=user,
            wallet__address_normalized=sender,
            wallet__active=True,
            verification_status=UserWallet.VerificationStatus.VERIFIED,
        )
        .first()
    )

    if link is None:
        raise PermissionDenied("Conecte uma carteira verificada no perfil deste usuário.")

    require_verified_wallet(link)
    return sender


def _validate_unit_registration(
    *, receipt: Receipt, registry_contract: Contract
) -> None:
    """Match the local unit code and registration hash to the active chain record."""

    unit = receipt.unit
    encoded_code = unit.code.strip().upper().encode("utf-8")

    if not encoded_code or len(encoded_code) > 32:
        raise ValidationError("O código da unidade não cabe em bytes32.")

    expected_code = encoded_code.ljust(32, b"\x00")

    on_chain_code, on_chain_hash, _report_hash, _inventory, _audit, active = (
        registry_contract.functions.units(unit.chain_unit_id).call()
    )

    code_id = int(registry_contract.functions.unitIdByCode(expected_code).call())
    if (
        bytes(on_chain_code) != expected_code
        or normalize_bytes32_hash(Web3.to_hex(on_chain_hash)) != normalize_bytes32_hash(unit.registration_hash)
        or not bool(active)
        or code_id != unit.chain_unit_id
    ):
        raise ValidationError("A unidade local não corresponde ao registro ativo do UnitRegistry.")


def _read_chain_deposit(
    *, soja_contract: Contract, deposit_id: int, block_identifier: int | str = "latest"
) -> tuple[Any, ...]:
    """Read one public deposit tuple at the requested canonical block."""

    return tuple(soja_contract.functions.deposits(deposit_id).call(block_identifier=block_identifier))


def _validate_deposit_snapshot(
    *, receipt: Receipt, operation: ReceiptBlockchainOperation, soja_contract: Contract
) -> dict[str, Any]:
    """Compare every batch-relevant local field with SojaCoin's deposit mapping."""

    if operation.deposit_id is None:
        raise ValidationError("O recebimento não possui ID confirmado na SojaCoin.")

    if not hasattr(receipt, "weighing_ticket") or not hasattr(receipt, "tax_invoice"):
        raise ValidationError("A pesagem e a NF-e precisam estar salvas no recebimento.")

    deposit = _read_chain_deposit(soja_contract=soja_contract, deposit_id=operation.deposit_id)
    expected_producer = receipt.participant.wallet_address_normalized
    expected_invoice_hash = normalize_bytes32_hash(receipt.tax_invoice.access_key_hash)
    expected_ticket_hash = normalize_bytes32_hash(receipt.weighing_ticket.weighing_ticket_hash)
    expected_crop_year = normalize_bytes32_hash(receipt.crop_year_bytes32)
    expected_weight = int(receipt.weighing_ticket.net_weight_kg)

    # Tuple positions follow SojaCoin.Deposit's public getter in the packaged ABI.
    chain_values = {
        "producer": normalize_wallet_address(str(deposit[0])),
        "invoice_hash": normalize_bytes32_hash(Web3.to_hex(deposit[1])),
        "unit_id": int(deposit[2]),
        "crop_year": normalize_bytes32_hash(Web3.to_hex(deposit[3])),
        "receipt_confirmed": bool(deposit[6]),
        "issued": bool(deposit[7]),
        "canceled": bool(deposit[8]),
        "closed": bool(deposit[9]),
        "net_weight_kg": int(deposit[11]),
        "returned_weight_kg": int(deposit[12]),
        "ticket_hash": normalize_bytes32_hash(Web3.to_hex(deposit[13])),
    }

    if (
        chain_values["producer"] != expected_producer
        or chain_values["invoice_hash"] != expected_invoice_hash
        or chain_values["unit_id"] != receipt.unit.chain_unit_id
        or chain_values["crop_year"] != expected_crop_year
        or not chain_values["receipt_confirmed"]
        or chain_values["issued"]
        or chain_values["canceled"]
        or chain_values["closed"]
        or chain_values["net_weight_kg"] != expected_weight
        or chain_values["returned_weight_kg"] != 0
        or chain_values["ticket_hash"] != expected_ticket_hash
        or expected_weight < 1
    ):

        raise ValidationError("Os dados locais da carga divergem da SojaCoin ou não estão elegíveis.")

    return {
        "deposit_id": int(operation.deposit_id),
        "unit_id": int(receipt.unit.chain_unit_id),
        "crop_year": expected_crop_year,
        "invoice_key_hash": expected_invoice_hash,
        "weighing_ticket_hash": expected_ticket_hash,
        "net_weight_kg": expected_weight,
    }


def _validate_issuer(
    *,
    user: AbstractBaseUser,
    company_id: int,
    receipt: Receipt,
    sender_address: str,
    operation: ReceiptBlockchainOperation,
    registry_contract: Contract,
) -> str:
    """Require SaaS role/unit access, a verified wallet and its live issue bit."""

    require_issuance_access(user, company_id, receipt.unit_id)

    sender = _verified_operator_wallet(user=user, sender_address=sender_address)
    permission_bit = int(registry_contract.functions.PERMISSION_ISSUE_SJC().call())

    if not registry_contract.functions.hasPermissionForUnit(
        receipt.unit.chain_unit_id,
        Web3.to_checksum_address(sender),
        permission_bit,
    ).call():

        raise PermissionDenied("O UnitRegistry não reconhece permissão de emissão para esta carteira.")

    return sender


def _preflight_create_call(
    *, batches_contract: Contract, deposit_id: int, deadline: int, sender: str
) -> int:
    """Simulate the exact contract call so audit, deposit and permission checks run."""

    try:
        batch_id = int(
            batches_contract.functions.createIssuanceBatch([deposit_id], deadline).call(
                {"from": Web3.to_checksum_address(sender)}
            )
        )

    except (Web3Exception, ValueError) as error:
        # This eth_call is intentionally the full on-chain preflight. It exercises
        # audit validity and UnitRegistry permission checks without broadcasting.
        raise ValidationError(
            "A rede recusou a pré-validação do lote. Confira auditoria, permissão de emissão e estado da carga."
        ) from error

    if batch_id < 1:
        raise ValidationError("O contrato retornou um próximo ID de lote inválido.")
    return batch_id


def _active_attempt(batch: IssuanceBatch, kind: str) -> IssuanceBatchAttempt | None:
    """Return the one open attempt for an action, if it must be resumed."""

    return (
        batch.attempts.filter(kind=kind, is_open=True)
        .select_related("transaction")
        .order_by("-created_at", "-pk")
        .first()
    )


def _has_open_participant_attempt(batch: IssuanceBatch) -> bool:
    """Protect a bearer link while an approval or cancel wallet response is unresolved."""

    return batch.attempts.filter(
        kind__in=(
            IssuanceBatchAttempt.Kind.APPROVE_AND_ISSUE,
            IssuanceBatchAttempt.Kind.CANCEL,
        ),
        is_open=True,
    ).exists()


def _action_status(attempt: IssuanceBatchAttempt) -> Literal["ready", "recover", "submitted"]:
    """Describe whether an open attempt can send, needs hash recovery, or was submitted."""

    if attempt.transaction.status == BlockchainTransaction.Status.SUBMITTED:
        return "submitted"
    if attempt.submission_started_at is not None:
        return "recover"
    return "ready"


def _prepared_action(
    *, batch: IssuanceBatch, attempt: IssuanceBatchAttempt
) -> PreparedBatchAction:
    """Build the stable response for an already persisted attempt."""

    return PreparedBatchAction(
        batch=batch,
        attempt=attempt,
        status=_action_status(attempt),
        chain_id=batch.network.chain_id,
        contract_address=batch.batches_contract.address_normalized,
        transaction_data=attempt.prepared_data,
    )


def _batch_deposit_ids(batch: IssuanceBatch) -> list[int]:
    """Return the preserved deposit IDs in the same order sent to Solidity."""

    return list(batch.receipt_rows.order_by("pk").values_list("deposit_id", flat=True))


def _restore_batch_after_revert(attempt: IssuanceBatchAttempt) -> None:
    """Return to the last usable business state after an on-chain revert."""

    batch = attempt.batch
    restored_status = {
        IssuanceBatchAttempt.Kind.CREATE: IssuanceBatch.Status.CREATION_PREPARED,
        IssuanceBatchAttempt.Kind.APPROVE_AND_ISSUE: IssuanceBatch.Status.AWAITING_APPROVAL,
        IssuanceBatchAttempt.Kind.CANCEL: IssuanceBatch.Status.AWAITING_APPROVAL,
    }[attempt.kind]

    if batch.status != restored_status and batch.status != IssuanceBatch.Status.NEEDS_REVIEW:
        batch.status = restored_status
        batch.save(update_fields=("status", "updated_at"))
