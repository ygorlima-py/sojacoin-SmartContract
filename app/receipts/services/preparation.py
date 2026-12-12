"""Validate and persist the one-call receipt wallet request."""

from __future__ import annotations

from typing import Any

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction as db_transaction
from django.utils import timezone
from web3 import Web3

from blockchain.models import BlockchainTransaction, Network, RECEIPT_COMPLETE_OPERATION_TYPE
from blockchain.services.contracts import bind_contract_to_web3
from utils.identifiers import normalize_bytes32_hash, normalize_wallet_address

from .blockchain import (
    PreparedReceiptCall,
    _get_operation,
    _load_receipt,
    _read_source_documents,
    _validate_call_context,
)
from .drafts import invoice_duplicate_warnings
from ..models import Receipt, ReceiptBlockchainAttempt, ReceiptBlockchainOperation, TaxInvoice, WeighingTicket


def _complete_receipt_arguments(
    *,
    receipt: Receipt,
    ticket: WeighingTicket,
    invoice: TaxInvoice,
    weighing_pdf_hash: str,
    invoice_pdf_hash: str,
    terms_hash: str,
) -> tuple[dict[str, Any], tuple[Any, ...]]:
    """Build the normalized Python snapshot and ABI-ordered weighing tuple."""

    ticket_timestamp = int(ticket.weighed_at.timestamp())
    normalized_weighing_hash = normalize_bytes32_hash(weighing_pdf_hash)
    normalized_report_hash = normalize_bytes32_hash(ticket.report_hash)
    arguments: dict[str, Any] = {
        "participant": normalize_wallet_address(receipt.participant.wallet_address_normalized),
        "unit_id": int(receipt.unit.chain_unit_id),
        "crop_year": normalize_bytes32_hash(receipt.crop_year_bytes32),
        "participation_terms_hash": normalize_bytes32_hash(terms_hash),
        "weighing_ticket": {
            "gross_weight_kg": int(ticket.gross_weight_kg),
            "tare_kg": int(ticket.tare_weight_kg),
            "moisture_bps": int(ticket.moisture_bps),
            "impurities_bps": int(ticket.impurities_bps),
            "damaged_grain_bps": int(ticket.damaged_grain_bps),
            "moisture_deduction_kg": int(ticket.moisture_deduction_kg),
            "impurities_deduction_kg": int(ticket.impurities_deduction_kg),
            "damaged_grain_deduction_kg": int(ticket.damaged_grain_deduction_kg),
            "other_deductions_kg": int(ticket.other_deductions_kg),
            "weighing_ticket_hash": normalized_weighing_hash,
            "report_hash": normalized_report_hash,
            "timestamp": ticket_timestamp,
        },
        "tax_invoice_key_hash": normalize_bytes32_hash(invoice.access_key_hash),
        "tax_invoice_pdf_hash": normalize_bytes32_hash(invoice_pdf_hash),
    }
    weighing_tuple = (
        arguments["weighing_ticket"]["gross_weight_kg"],
        arguments["weighing_ticket"]["tare_kg"],
        arguments["weighing_ticket"]["moisture_bps"],
        arguments["weighing_ticket"]["impurities_bps"],
        arguments["weighing_ticket"]["damaged_grain_bps"],
        arguments["weighing_ticket"]["moisture_deduction_kg"],
        arguments["weighing_ticket"]["impurities_deduction_kg"],
        arguments["weighing_ticket"]["damaged_grain_deduction_kg"],
        arguments["weighing_ticket"]["other_deductions_kg"],
        bytes.fromhex(normalized_weighing_hash[2:]),
        bytes.fromhex(normalized_report_hash[2:]),
        ticket_timestamp,
    )
    return arguments, weighing_tuple


def _duplicate_ticket_exists(*, receipt: Receipt, weighing_hash: str) -> bool:
    """Detect a repeated romaneio hash within the company before requesting gas."""

    return (
        WeighingTicket.objects.filter(
            receipt__company_id=receipt.company_id,
            weighing_ticket_hash=weighing_hash,
        )
        .exclude(receipt_id=receipt.pk)
        .exclude(receipt__status=Receipt.Status.CANCELLED)
        .exists()
    )


def _existing_open_attempt(
    operation: ReceiptBlockchainOperation,
) -> ReceiptBlockchainAttempt | None:
    """Return the latest still-open atomic attempt, if a wallet request exists."""

    return (
        operation.attempts.filter(
            transaction__operation_type=RECEIPT_COMPLETE_OPERATION_TYPE,
            is_open=True,
        )
        .select_related("transaction")
        .order_by("-created_at", "-pk")
        .first()
    )


def _latest_attempt(
    operation: ReceiptBlockchainOperation,
) -> ReceiptBlockchainAttempt | None:
    """Return the latest atomic attempt as the source of truth for retries."""

    return (
        operation.attempts.filter(
            transaction__operation_type=RECEIPT_COMPLETE_OPERATION_TYPE
        )
        .select_related("transaction")
        .order_by("-created_at", "-pk")
        .first()
    )


def prepare_receipt_call(
    *,
    user: AbstractBaseUser,
    company_id: int,
    receipt_id: int,
    network_id: int,
    sender_address: str,
) -> tuple[PreparedReceiptCall, list[str]]:
    """Save or recover the one-call registration request for a complete receipt.

    The operation snapshot is stored before the browser opens its wallet. The
    receipt is no longer a deletable draft once that immutable blockchain
    history exists. Invoice duplicates return warnings; romaneio duplicates are
    blocked because the contract consumes each weighing-ticket hash once.
    """

    receipt = _load_receipt(company_id=company_id, receipt_id=receipt_id)
    
    if receipt.status not in {
        Receipt.Status.DRAFT,
        Receipt.Status.READY_FOR_BLOCKCHAIN,
        Receipt.Status.BLOCKCHAIN_IN_PROGRESS,
    }:
        
        raise ValidationError("Este recebimento não está pronto para um novo envio.")

    operation = _get_operation(receipt)
    if operation is not None:
        if operation.status == ReceiptBlockchainOperation.Status.NEEDS_REVIEW:
            raise ValidationError("Esta operação precisa de conferência antes de continuar.")
        
        if operation.status == ReceiptBlockchainOperation.Status.CONFIRMED:
            raise ValidationError("Este recebimento já foi confirmado na blockchain.")
        
        if operation.network_id != network_id:
            raise ValidationError("A rede deste recebimento já foi escolhida e não pode ser trocada.")
        
    else:
        if receipt.status != Receipt.Status.DRAFT and receipt.status != Receipt.Status.READY_FOR_BLOCKCHAIN:
            raise ValidationError("O recebimento não está em um estado que permita envio.")

    ticket, invoice, weighing_pdf_hash, invoice_pdf_hash = _read_source_documents(
        receipt=receipt
    )
    
    if _duplicate_ticket_exists(receipt=receipt, weighing_hash=weighing_pdf_hash):
        raise ValidationError("Este PDF de romaneio já foi usado em outro recebimento da empresa.")

    try:
        network = Network.objects.get(pk=network_id)
    except Network.DoesNotExist as error:
        raise ValidationError("A rede selecionada não está cadastrada.") from error

    (
        soja_coin,
        registry,
        soja_contract,
        _registry_contract,
        terms,
        _permission_bit,
        web3,
    ) = _validate_call_context(
        user=user,
        company_id=company_id,
        receipt=receipt,
        network=network,
        sender_address=sender_address,
        operation=operation,
    )

    latest_timestamp = int(web3.eth.get_block("latest")["timestamp"])
    ticket_timestamp = int(ticket.weighed_at.timestamp())
    
    if ticket_timestamp > latest_timestamp:
        raise ValidationError("A data da pesagem está no futuro para o horário atual desta rede.")
    
    if soja_contract.functions.weighingTicketUsed(
        bytes.fromhex(weighing_pdf_hash[2:])
    ).call():
        
        raise ValidationError("Este romaneio já foi registrado neste contrato.")

    arguments, weighing_tuple = _complete_receipt_arguments(
        receipt=receipt,
        ticket=ticket,
        invoice=invoice,
        weighing_pdf_hash=weighing_pdf_hash,
        invoice_pdf_hash=invoice_pdf_hash,
        terms_hash=terms.terms_hash,
    )
    
    calldata = soja_contract.functions.registerCompleteReceipt(
        Web3.to_checksum_address(arguments["participant"]),
        arguments["unit_id"],
        bytes.fromhex(arguments["crop_year"][2:]),
        weighing_tuple,
        bytes.fromhex(arguments["tax_invoice_key_hash"][2:]),
        bytes.fromhex(arguments["tax_invoice_pdf_hash"][2:]),
    )._encode_transaction_data().lower()

    warnings = invoice_duplicate_warnings(
        company_id=company_id,
        access_key_hash=arguments["tax_invoice_key_hash"],
        invoice_pdf_hash=arguments["tax_invoice_pdf_hash"],
        exclude_receipt_id=receipt.pk,
    )
    
    open_attempt = _existing_open_attempt(operation) if operation is not None else None
    latest_attempt = _latest_attempt(operation) if operation is not None else None
    
    if latest_attempt is not None and latest_attempt.expected_arguments != arguments:
        raise ValidationError(
            "Os dados atuais diferem da tentativa blockchain já preparada. "
            "O recebimento precisa ser conferido antes de continuar."
        )
        
    if open_attempt is not None:
        if open_attempt.prepared_data != calldata:
            raise ValidationError(
                "A chamada preparada não corresponde aos dados atuais do recebimento."
            )
            
        transaction_record = open_attempt.transaction
        status = (
            "submitted"
            if transaction_record.status == BlockchainTransaction.Status.SUBMITTED
            else "recover"
            if open_attempt.submission_started_at is not None
            else "ready"
        )
        
        return (
            PreparedReceiptCall(
                status=status,
                attempt=open_attempt,
                chain_id=network.chain_id,
                contract_address=soja_coin.address_normalized,
                transaction_data=open_attempt.prepared_data,
            ),
            warnings,
        )

    try:
        with db_transaction.atomic():
            locked_receipt = (
                Receipt.objects.select_for_update()
                .select_related("company", "participant", "unit")
                .prefetch_related("documents")
                .get(pk=receipt.pk, company_id=company_id)
            )
            if locked_receipt.status not in {
                Receipt.Status.DRAFT,
                Receipt.Status.READY_FOR_BLOCKCHAIN,
                Receipt.Status.BLOCKCHAIN_IN_PROGRESS,
            }:
                raise ValidationError("O recebimento mudou de situação durante a preparação.")
            
            current_operation = _get_operation(locked_receipt)
            if operation is None and current_operation is not None:
                raise IntegrityError("Another request reserved this receipt.")
            
            if operation is not None and (
                current_operation is None or current_operation.pk != operation.pk
            ):
                raise ValidationError("A operação do recebimento mudou durante a preparação.")

            fresh_ticket, fresh_invoice, fresh_ticket_hash, fresh_invoice_pdf_hash = (
                _read_source_documents(receipt=locked_receipt)
            )
            
            fresh_arguments, _fresh_weighing_tuple = _complete_receipt_arguments(
                receipt=locked_receipt,
                ticket=fresh_ticket,
                invoice=fresh_invoice,
                weighing_pdf_hash=fresh_ticket_hash,
                invoice_pdf_hash=fresh_invoice_pdf_hash,
                terms_hash=terms.terms_hash,
            )
            
            if fresh_arguments != arguments:
                raise ValidationError("Os dados do recebimento mudaram. Atualize e prepare novamente.")

            if operation is None:
                operation = ReceiptBlockchainOperation(
                    receipt=locked_receipt,
                    network=network,
                    soja_coin=soja_coin,
                    unit_registry=registry,
                    started_by=user,
                    sender_address=normalize_wallet_address(sender_address),
                    participant_address=arguments["participant"],
                    participant_terms_hash=terms.terms_hash,
                    unit_chain_id=locked_receipt.unit.chain_unit_id,
                    crop_year_bytes32=locked_receipt.crop_year_bytes32,
                )
                operation.save()

            transaction_record = BlockchainTransaction(
                company=locked_receipt.company,
                network=network,
                contract=soja_coin,
                operation_type=RECEIPT_COMPLETE_OPERATION_TYPE,
                sender_address=normalize_wallet_address(sender_address),
                status=BlockchainTransaction.Status.PREPARED,
            )
            transaction_record.save()
            attempt = ReceiptBlockchainAttempt(
                operation=operation,
                transaction=transaction_record,
                requested_by=user,
                sender_address=normalize_wallet_address(sender_address),
                prepared_data=calldata,
                expected_arguments=arguments,
                is_open=True,
            )
            attempt.save()

            if locked_receipt.status != Receipt.Status.BLOCKCHAIN_IN_PROGRESS:
                locked_receipt.status = Receipt.Status.BLOCKCHAIN_IN_PROGRESS
                locked_receipt.save(update_fields=("status", "updated_at"))
                
    except IntegrityError as error:
        operation = _get_operation(receipt)
        if operation is None:
            raise ValidationError("Não foi possível reservar o envio deste recebimento.") from error
        
        existing = _existing_open_attempt(operation)
        if existing is None:
            raise ValidationError("Não foi possível recuperar a tentativa preparada.") from error
        
        status = (
            "submitted"
            if existing.transaction.status == BlockchainTransaction.Status.SUBMITTED
            else "recover"
            if existing.submission_started_at is not None
            else "ready"
        )
        return (
            PreparedReceiptCall(
                status=status,
                attempt=existing,
                chain_id=network.chain_id,
                contract_address=soja_coin.address_normalized,
                transaction_data=existing.prepared_data,
            ),
            warnings,
        )

    return (
        PreparedReceiptCall(
            status="ready",
            attempt=attempt,
            chain_id=network.chain_id,
            contract_address=soja_coin.address_normalized,
            transaction_data=calldata,
        ),
        warnings,
    )
