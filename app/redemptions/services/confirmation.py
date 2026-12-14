"""Reconcile participant redemption request receipts and SojaCoin events."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Callable, Literal

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.db import transaction as db_transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from web3 import Web3
from web3.contract import Contract

from blockchain.models import BlockchainTransaction
from blockchain.services.rpc import connect_to_rpc
from blockchain.services.transaction_confirmation import (
    DecodedContractEvent,
    confirm_transaction_from_chain,
)
from companies.rules.role_access import (
    require_administrator_access,
    require_withdrawal_authorization_access,
    require_withdrawal_completion_access,
)
from utils.identifiers import normalize_bytes32_hash, normalize_wallet_address

from ..models import (
    WITHDRAWAL_PERIOD_SECONDS,
    Redemption,
    RedemptionAttempt,
    RedemptionParticipantLink,
)
from .contracts import bind_redemption_contracts
from .links import get_participant_cancel_link, get_participant_request_link


@dataclass(frozen=True)
class RedemptionTransactionResult:
    """Represent the local and on-chain status after polling a transaction receipt."""

    status: Literal["pending", "failed", "confirmed", "review"]
    attempt: RedemptionAttempt
    transaction: BlockchainTransaction
    redemption: Redemption


def _apply_redemption_requested_event(
    *,
    attempt: RedemptionAttempt,
    transaction_record: BlockchainTransaction,
    event: DecodedContractEvent,
    soja_coin_contract: Contract,
) -> None:
    """Validate RedemptionRequested event data against chain storage and save ID locally."""

    if event.event_name != "RedemptionRequested":
        return

    expected_tx_hash = (transaction_record.transaction_hash or "").lower()
    if event.transaction_hash.lower() != expected_tx_hash:
        raise ValidationError(_("O evento retornado pertence a outra transação."))

    redemption = Redemption.objects.select_for_update().get(pk=attempt.redemption_id)
    args = event.args
    chain_redemption_id = int(args.get("redemptionId", 0))
    event_holder = normalize_wallet_address(str(args.get("holder", "")))
    event_unit_id = int(args.get("unitId", 0))
    event_amount_sjc = int(args.get("amountSJC", 0))

    if (
        chain_redemption_id < 1
        or event_holder != redemption.holder_address
        or event_unit_id != redemption.unit_chain_id
        or event_amount_sjc != redemption.requested_amount_sjc
    ):
        raise ValidationError(
            _("O evento RedemptionRequested diverge dos parâmetros registrados neste resgate.")
        )

    on_chain_redemption = soja_coin_contract.functions.redemptions(chain_redemption_id).call()
    chain_holder = normalize_wallet_address(str(on_chain_redemption[0]))
    chain_amount_sjc = int(on_chain_redemption[2])
    chain_unit_id = int(on_chain_redemption[3])
    chain_status = int(on_chain_redemption[4])

    if (
        chain_holder != redemption.holder_address
        or chain_amount_sjc != redemption.requested_amount_sjc
        or chain_unit_id != redemption.unit_chain_id
        or chain_status < 1
    ):
        raise ValidationError(
            _("O estado gravado atualmente no contrato SojaCoin diverge deste resgate.")
        )

    if redemption.chain_redemption_id is not None and redemption.chain_redemption_id != chain_redemption_id:
        raise ValidationError(_("Este resgate já recebeu outro identificador na blockchain."))

    now = timezone.now()
    if redemption.chain_redemption_id is None:
        redemption.chain_redemption_id = chain_redemption_id
    if redemption.requested_at is None:
        redemption.requested_at = transaction_record.confirmed_at or now
    if redemption.status == Redemption.Status.REQUEST_SUBMITTED:
        redemption.status = Redemption.Status.REQUESTED
    redemption.save()

    open_links = RedemptionParticipantLink.objects.select_for_update().filter(
        redemption=redemption,
        purpose=RedemptionParticipantLink.Purpose.REQUEST_REDEMPTION,
        used_at__isnull=True,
        canceled_at__isnull=True,
    )
    for open_link in open_links:
        open_link.used_at = now
        open_link.save(update_fields=("used_at", "updated_at"))


def _to_normalized_bytes32(value: object) -> str:
    """Convert raw Web3 bytes32 or hex string into lowercase 0x-prefixed 64-hex hash."""

    if isinstance(value, (bytes, bytearray)):
        return normalize_bytes32_hash(Web3.to_hex(value))
    return normalize_bytes32_hash(str(value or ""))


def _apply_withdrawal_authorized_event(
    *,
    attempt: RedemptionAttempt,
    transaction_record: BlockchainTransaction,
    event: DecodedContractEvent,
    soja_coin_contract: Contract,
) -> None:
    """Validate WithdrawalAuthorized event and persist warehouse authorization state."""

    if event.event_name != "WithdrawalAuthorized":
        return

    expected_tx_hash = (transaction_record.transaction_hash or "").lower()
    if event.transaction_hash.lower() != expected_tx_hash:
        raise ValidationError(_("O evento retornado pertence a outra transação."))

    redemption = Redemption.objects.select_for_update().get(pk=attempt.redemption_id)
    args = event.args
    event_redemption_id = int(args.get("redemptionId", 0))
    event_unit_id = int(args.get("unitId", 0))
    event_authorizer = normalize_wallet_address(
        str(args.get("authorizedBy") or args.get("authorizer") or "")
    )
    event_amount_sjc = int(args.get("amountSJC", 0))

    if (
        event_redemption_id != redemption.chain_redemption_id
        or event_unit_id != redemption.unit_chain_id
        or event_authorizer != attempt.sender_address
        or event_amount_sjc != redemption.requested_amount_sjc
    ):
        raise ValidationError(
            _("O evento WithdrawalAuthorized diverge dos parâmetros registrados neste resgate.")
        )

    on_chain = soja_coin_contract.functions.redemptions(redemption.chain_redemption_id).call()
    chain_authorizer = normalize_wallet_address(str(on_chain[1]))
    chain_status = int(on_chain[4])
    chain_authorized_in = int(on_chain[5])

    if chain_authorizer != attempt.sender_address or chain_status < 2 or chain_authorized_in < 1:
        raise ValidationError(
            _("O estado gravado atualmente no contrato SojaCoin diverge da autorização esperada.")
        )

    now = timezone.now()
    if redemption.authorized_by_id is None:
        redemption.authorized_by = attempt.requested_by
    if not redemption.authorized_by_address:
        redemption.authorized_by_address = chain_authorizer
    if redemption.authorized_block_timestamp is None:
        redemption.authorized_block_timestamp = chain_authorized_in
    if redemption.authorized_at is None:
        redemption.authorized_at = transaction_record.confirmed_at or now
    if redemption.arbitration_eligible_at is None:
        redemption.arbitration_eligible_at = (
            datetime.fromtimestamp(chain_authorized_in, tz=dt_timezone.utc)
            + timedelta(seconds=WITHDRAWAL_PERIOD_SECONDS)
        )
    if redemption.status in {
        Redemption.Status.REQUESTED,
        Redemption.Status.AUTHORIZATION_SUBMITTED,
    }:
        redemption.status = Redemption.Status.AUTHORIZED
    redemption.save()


def _apply_withdrawal_completed_event(
    *,
    attempt: RedemptionAttempt,
    transaction_record: BlockchainTransaction,
    event: DecodedContractEvent,
    soja_coin_contract: Contract,
) -> None:
    """Validate WithdrawalCompleted event and finalize delivered weight and token burn."""

    if event.event_name != "WithdrawalCompleted":
        return

    expected_tx_hash = (transaction_record.transaction_hash or "").lower()
    if event.transaction_hash.lower() != expected_tx_hash:
        raise ValidationError(_("O evento retornado pertence a outra transação."))

    redemption = Redemption.objects.select_for_update().get(pk=attempt.redemption_id)
    args = event.args
    expected_args = attempt.expected_arguments or {}

    event_redemption_id = int(args.get("redemptionId", 0))
    event_unit_id = int(args.get("unitId", 0))
    event_delivered_kg = int(args.get("deliveredWeightKg", 0))
    event_burned_sjc = int(args.get("burnedAmountSJC", 0))
    event_returned_sjc = int(args.get("returnedAmountSJC", 0))
    event_invoice_hash = _to_normalized_bytes32(args.get("returnTaxInvoiceHash", ""))

    if (
        event_redemption_id != redemption.chain_redemption_id
        or event_unit_id != redemption.unit_chain_id
        or event_delivered_kg != int(expected_args.get("delivered_weight_kg", 0))
        or event_burned_sjc != int(expected_args.get("expected_burned_sjc", -1))
        or event_returned_sjc != int(expected_args.get("expected_returned_sjc", -1))
        or event_invoice_hash != str(expected_args.get("return_tax_invoice_hash", ""))
    ):
        raise ValidationError(
            _("O evento WithdrawalCompleted diverge dos dados de entrega e NF-e preparados.")
        )

    on_chain = soja_coin_contract.functions.redemptions(redemption.chain_redemption_id).call()
    chain_status = int(on_chain[4])
    if chain_status != 3:
        raise ValidationError(
            _("O contrato SojaCoin ainda não reflete a conclusão final deste resgate.")
        )

    now = timezone.now()
    if redemption.completed_by_id is None:
        redemption.completed_by = attempt.requested_by
    if not redemption.completed_by_address:
        redemption.completed_by_address = attempt.sender_address
    if redemption.delivered_weight_kg is None:
        redemption.delivered_weight_kg = event_delivered_kg
    if redemption.burned_amount_sjc is None:
        redemption.burned_amount_sjc = event_burned_sjc
    if redemption.returned_amount_sjc is None:
        redemption.returned_amount_sjc = event_returned_sjc
    if not redemption.return_tax_invoice_key:
        redemption.return_tax_invoice_key = str(expected_args.get("return_tax_invoice_key", ""))
    if not redemption.return_tax_invoice_hash:
        redemption.return_tax_invoice_hash = event_invoice_hash
    if redemption.completed_at is None:
        redemption.completed_at = transaction_record.confirmed_at or now
    if attempt.kind == RedemptionAttempt.Kind.ARBITRATE and not redemption.resolved_by_arbitrator:
        redemption.resolved_by_arbitrator = True
        redemption.arbitration_soybeans_delivered = True
    if redemption.status in {
        Redemption.Status.AUTHORIZED,
        Redemption.Status.COMPLETION_SUBMITTED,
    }:
        redemption.status = Redemption.Status.COMPLETED
    redemption.save()


def _apply_redemption_canceled_event(
    *,
    attempt: RedemptionAttempt,
    transaction_record: BlockchainTransaction,
    event: DecodedContractEvent,
    soja_coin_contract: Contract,
) -> None:
    """Validate RedemptionCanceled event and persist on-chain request cancellation."""

    if event.event_name != "RedemptionCanceled":
        return

    expected_tx_hash = (transaction_record.transaction_hash or "").lower()
    if event.transaction_hash.lower() != expected_tx_hash:
        raise ValidationError(_("O evento retornado pertence a outra transação."))

    redemption = Redemption.objects.select_for_update().get(pk=attempt.redemption_id)
    args = event.args
    event_redemption_id = int(args.get("redemptionId", 0))
    event_unit_id = int(args.get("unitId", 0))
    event_holder = normalize_wallet_address(str(args.get("holder") or ""))

    if (
        event_redemption_id != redemption.chain_redemption_id
        or event_unit_id != redemption.unit_chain_id
        or event_holder != redemption.holder_address
    ):
        raise ValidationError(
            _("O evento RedemptionCanceled diverge dos parâmetros registrados neste resgate.")
        )

    on_chain = soja_coin_contract.functions.redemptions(redemption.chain_redemption_id).call()
    chain_status = int(on_chain[4])
    if chain_status != 4:
        raise ValidationError(
            _("O estado gravado atualmente no contrato SojaCoin diverge do cancelamento esperado.")
        )

    now = timezone.now()
    expected_reason = str((attempt.expected_arguments or {}).get("cancel_reason") or "").strip()
    if expected_reason and not redemption.cancel_reason:
        redemption.cancel_reason = expected_reason
    if redemption.canceled_by_id is None and attempt.requested_by_id is not None:
        redemption.canceled_by = attempt.requested_by
    if not redemption.canceled_by_address:
        redemption.canceled_by_address = attempt.sender_address
    if redemption.canceled_at is None:
        redemption.canceled_at = transaction_record.confirmed_at or now
    if attempt.kind == RedemptionAttempt.Kind.ARBITRATE and not redemption.resolved_by_arbitrator:
        redemption.resolved_by_arbitrator = True
        redemption.arbitration_soybeans_delivered = False
    if redemption.status in {
        Redemption.Status.REQUESTED,
        Redemption.Status.AUTHORIZED,
        Redemption.Status.CANCEL_SUBMITTED,
    }:
        redemption.status = Redemption.Status.CANCELED
    redemption.save()

    open_cancel_links = RedemptionParticipantLink.objects.select_for_update().filter(
        redemption=redemption,
        purpose=RedemptionParticipantLink.Purpose.CANCEL_REQUEST,
        used_at__isnull=True,
        canceled_at__isnull=True,
    )
    for open_link in open_cancel_links:
        if attempt.link_id == open_link.pk:
            open_link.used_at = now
            open_link.save(update_fields=("used_at", "updated_at"))
        else:
            open_link.canceled_at = now
            open_link.save(update_fields=("canceled_at", "updated_at"))


def _reconcile_attempt_confirmation(
    *,
    attempt: RedemptionAttempt,
    already_confirmed_check: Callable[[Redemption], bool],
    event_handler: Callable[[BlockchainTransaction, DecodedContractEvent, Contract], None],
    required_event_names: tuple[str, ...],
) -> RedemptionTransactionResult:
    """Shared receipt-polling and event-reconciliation runner for redemption attempts."""

    tx_record = attempt.transaction
    redemption = attempt.redemption

    if tx_record.status == BlockchainTransaction.Status.REORGED:
        return RedemptionTransactionResult(
            status="review",
            attempt=attempt,
            transaction=tx_record,
            redemption=redemption,
        )
    if tx_record.status == BlockchainTransaction.Status.FAILED:
        return RedemptionTransactionResult(
            status="failed",
            attempt=attempt,
            transaction=tx_record,
            redemption=redemption,
        )
    if tx_record.status == BlockchainTransaction.Status.CONFIRMED and already_confirmed_check(redemption):
        return RedemptionTransactionResult(
            status="confirmed",
            attempt=attempt,
            transaction=tx_record,
            redemption=redemption,
        )

    web3 = connect_to_rpc(redemption.network)
    soja_coin_contract, _unit_registry = bind_redemption_contracts(web3, redemption)

    def _handle_event(
        locked_transaction: BlockchainTransaction,
        decoded_event: DecodedContractEvent,
    ) -> None:
        event_handler(locked_transaction, decoded_event, soja_coin_contract)

    confirmed_tx = confirm_transaction_from_chain(
        tx_record.pk,
        event_handler=_handle_event,
        required_event_names=required_event_names,
    )

    attempt.refresh_from_db()
    redemption.refresh_from_db()
    if confirmed_tx is None:
        return RedemptionTransactionResult(
            status="pending",
            attempt=attempt,
            transaction=attempt.transaction,
            redemption=redemption,
        )
    if confirmed_tx.status == BlockchainTransaction.Status.FAILED:
        return RedemptionTransactionResult(
            status="failed",
            attempt=attempt,
            transaction=confirmed_tx,
            redemption=redemption,
        )
    if confirmed_tx.status == BlockchainTransaction.Status.REORGED:
        return RedemptionTransactionResult(
            status="review",
            attempt=attempt,
            transaction=confirmed_tx,
            redemption=redemption,
        )
    return RedemptionTransactionResult(
        status="confirmed",
        attempt=attempt,
        transaction=confirmed_tx,
        redemption=redemption,
    )


def confirm_participant_request_attempt(
    *,
    token: str,
    attempt_id: int,
) -> RedemptionTransactionResult:
    """Check receipt and reconcile a submitted participant requestRedemption attempt."""

    link = get_participant_request_link(token, allow_submitted=True, allow_completed=True)
    attempt = (
        RedemptionAttempt.objects.select_related(
            "redemption__network",
            "redemption__soja_coin",
            "redemption__unit_registry",
            "transaction",
        )
        .filter(
            pk=attempt_id,
            redemption=link.redemption,
            kind=RedemptionAttempt.Kind.REQUEST,
        )
        .first()
    )
    if attempt is None:
        raise ValidationError(_("Tentativa de solicitação não encontrada para este link."))

    return _reconcile_attempt_confirmation(
        attempt=attempt,
        already_confirmed_check=lambda r: (
            r.status != Redemption.Status.REQUEST_SUBMITTED and r.chain_redemption_id is not None
        ),
        event_handler=lambda tx, event, contract: _apply_redemption_requested_event(
            attempt=attempt,
            transaction_record=tx,
            event=event,
            soja_coin_contract=contract,
        ),
        required_event_names=("RedemptionRequested",),
    )


def confirm_participant_cancel_attempt(
    *,
    token: str,
    attempt_id: int,
) -> RedemptionTransactionResult:
    """Check receipt and reconcile a submitted participant cancelRequest attempt."""

    link = get_participant_cancel_link(token, allow_submitted=True, allow_completed=True)
    attempt = (
        RedemptionAttempt.objects.select_related(
            "redemption__network",
            "redemption__soja_coin",
            "redemption__unit_registry",
            "transaction",
        )
        .filter(
            pk=attempt_id,
            redemption=link.redemption,
            kind=RedemptionAttempt.Kind.CANCEL_REQUEST,
        )
        .first()
    )
    if attempt is None:
        raise ValidationError(_("Tentativa de cancelamento não encontrada para este link."))

    return _reconcile_attempt_confirmation(
        attempt=attempt,
        already_confirmed_check=lambda r: (
            r.status == Redemption.Status.CANCELED and r.canceled_at is not None
        ),
        event_handler=lambda tx, event, contract: _apply_redemption_canceled_event(
            attempt=attempt,
            transaction_record=tx,
            event=event,
            soja_coin_contract=contract,
        ),
        required_event_names=("RedemptionCanceled",),
    )


_OPERATOR_CONFIRMATION_SPECS: dict[
    str,
    tuple[
        tuple[str, ...],
        Callable[[Redemption], bool],
        Callable[..., None],
    ],
] = {
    RedemptionAttempt.Kind.AUTHORIZE: (
        ("WithdrawalAuthorized",),
        lambda r: r.status == Redemption.Status.AUTHORIZED and r.authorized_at is not None,
        _apply_withdrawal_authorized_event,
    ),
    RedemptionAttempt.Kind.COMPLETE: (
        ("WithdrawalCompleted",),
        lambda r: r.status == Redemption.Status.COMPLETED and r.completed_at is not None,
        _apply_withdrawal_completed_event,
    ),
    RedemptionAttempt.Kind.CANCEL_REQUEST: (
        ("RedemptionCanceled",),
        lambda r: r.status == Redemption.Status.CANCELED and r.canceled_at is not None,
        _apply_redemption_canceled_event,
    ),
    RedemptionAttempt.Kind.CANCEL_AUTHORIZED: (
        ("RedemptionCanceled",),
        lambda r: r.status == Redemption.Status.CANCELED and r.canceled_at is not None,
        _apply_redemption_canceled_event,
    ),
}


def confirm_operator_attempt(
    *,
    user: AbstractBaseUser,
    company_id: int,
    redemption_id: int,
    attempt_id: int,
    expected_kind: str,
) -> RedemptionTransactionResult:
    """Check receipt and reconcile an operator authorizeWithdrawal or completeWithdrawal attempt."""

    attempt = (
        RedemptionAttempt.objects.select_related(
            "redemption__network",
            "redemption__soja_coin",
            "redemption__unit_registry",
            "requested_by",
            "transaction",
        )
        .filter(
            pk=attempt_id,
            redemption_id=redemption_id,
            redemption__company_id=company_id,
            kind=expected_kind,
        )
        .first()
    )
    if attempt is None:
        raise ValidationError(_("Tentativa de transação não encontrada para este resgate."))

    if expected_kind == RedemptionAttempt.Kind.AUTHORIZE:
        require_withdrawal_authorization_access(user, company_id, attempt.redemption.unit_id)
    elif expected_kind == RedemptionAttempt.Kind.COMPLETE:
        require_withdrawal_completion_access(user, company_id, attempt.redemption.unit_id)
    elif expected_kind in {
        RedemptionAttempt.Kind.CANCEL_REQUEST,
        RedemptionAttempt.Kind.CANCEL_AUTHORIZED,
    }:
        require_withdrawal_authorization_access(user, company_id, attempt.redemption.unit_id)
    elif expected_kind == RedemptionAttempt.Kind.ARBITRATE:
        require_administrator_access(user, company_id)

    if expected_kind == RedemptionAttempt.Kind.ARBITRATE:
        soybeans_delivered = bool((attempt.expected_arguments or {}).get("soybeans_was_delivered"))
        spec = _OPERATOR_CONFIRMATION_SPECS[
            RedemptionAttempt.Kind.COMPLETE
            if soybeans_delivered
            else RedemptionAttempt.Kind.CANCEL_AUTHORIZED
        ]
    else:
        spec = _OPERATOR_CONFIRMATION_SPECS.get(expected_kind)
    if spec is None:
        raise ValidationError(_("Tipo de tentativa operacional não suportado."))
    required_events, confirmed_check, apply_fn = spec

    return _reconcile_attempt_confirmation(
        attempt=attempt,
        already_confirmed_check=confirmed_check,
        event_handler=lambda tx, event, contract: apply_fn(
            attempt=attempt,
            transaction_record=tx,
            event=event,
            soja_coin_contract=contract,
        ),
        required_event_names=required_events,
    )
