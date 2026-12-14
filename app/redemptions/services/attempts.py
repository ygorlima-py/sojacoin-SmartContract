"""Prepare, submit and recover MetaMask transaction attempts for participant redemptions."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction as db_transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _
from web3 import Web3
from web3.exceptions import TransactionNotFound

from blockchain.models import BlockchainTransaction
from blockchain.services.rpc import connect_to_rpc
from blockchain.services.transactions import fail_transaction, submit_transaction
from companies.rules.role_access import (
    require_administrator_access,
    require_withdrawal_authorization_access,
    require_withdrawal_completion_access,
)
from utils.identifiers import (
    is_valid_transaction_hash,
    normalize_transaction_hash,
    normalize_wallet_address,
)

from ..models import (
    MG_PER_KG,
    MG_PER_SJC_UNIT,
    REDEMPTION_OPERATION_TYPE,
    Redemption,
    RedemptionAttempt,
    RedemptionParticipantLink,
)
from .contracts import (
    ensure_wallet_chain,
    require_expected_holder_wallet,
    require_verified_operator_wallet,
    validate_live_arbitration_state,
    validate_live_authorized_withdrawal_cancellation_state,
    validate_live_redemption_request_cancellation_state,
    validate_live_redemption_request_state,
    validate_live_withdrawal_authorization_state,
    validate_live_withdrawal_completion_state,
)
from .documents import attach_outbound_redemption_documents
from .links import get_participant_cancel_link, get_participant_request_link


_HEX_DATA_RE = re.compile(r"0x(?:[0-9a-f]{2})+\Z")
_NFE_KEY_RE = re.compile(r"[0-9]{44}", flags=re.ASCII)

_SUBMITTED_STATUS_BY_KIND = {
    RedemptionAttempt.Kind.REQUEST: (
        Redemption.Status.AWAITING_PARTICIPANT,
        Redemption.Status.REQUEST_SUBMITTED,
    ),
    RedemptionAttempt.Kind.AUTHORIZE: (
        Redemption.Status.REQUESTED,
        Redemption.Status.AUTHORIZATION_SUBMITTED,
    ),
    RedemptionAttempt.Kind.COMPLETE: (
        Redemption.Status.AUTHORIZED,
        Redemption.Status.COMPLETION_SUBMITTED,
    ),
    RedemptionAttempt.Kind.CANCEL_REQUEST: (
        Redemption.Status.REQUESTED,
        Redemption.Status.CANCEL_SUBMITTED,
    ),
    RedemptionAttempt.Kind.CANCEL_AUTHORIZED: (
        Redemption.Status.AUTHORIZED,
        Redemption.Status.CANCEL_SUBMITTED,
    ),
}


@dataclass(frozen=True)
class PreparedRedemptionTransaction:
    """Bundle immutable server-prepared calldata returned to the participant wallet."""

    attempt: RedemptionAttempt
    chain_id: int
    contract_address: str
    sender_address: str
    transaction_data: str
    send_allowed: bool


def _normalize_rpc_input(value: object) -> str:
    """Normalize raw transaction calldata returned by an RPC node."""

    if isinstance(value, (bytes, bytearray)):
        normalized = Web3.to_hex(value).lower()
    elif isinstance(value, str):
        normalized = value.lower()
    else:
        raise ValidationError(_("O nó RPC retornou dados de transação inválidos."))
    if not _HEX_DATA_RE.fullmatch(normalized):
        raise ValidationError(_("O nó RPC retornou dados de transação inválidos."))
    return normalized


def _get_open_attempt(
    redemption: Redemption,
    kind: str,
) -> RedemptionAttempt | None:
    """Return the active in-flight attempt for one redemption action, if any."""

    return (
        RedemptionAttempt.objects.select_related(
            "transaction__network",
            "transaction__contract",
            "redemption",
        )
        .filter(redemption=redemption, kind=kind, is_open=True)
        .first()
    )


def get_request_attempt_for_link(link: RedemptionParticipantLink) -> RedemptionAttempt | None:
    """Return the open request attempt or most recent attempt for status display."""

    return _get_attempt_for_link(link, kind=RedemptionAttempt.Kind.REQUEST)


def get_cancel_attempt_for_link(link: RedemptionParticipantLink) -> RedemptionAttempt | None:
    """Return the open cancel-request attempt or most recent attempt for status display."""

    return _get_attempt_for_link(link, kind=RedemptionAttempt.Kind.CANCEL_REQUEST)


def _get_attempt_for_link(
    link: RedemptionParticipantLink,
    *,
    kind: str,
) -> RedemptionAttempt | None:
    """Return the open or most recent attempt of one kind for a participant link."""

    attempts = (
        RedemptionAttempt.objects.select_related(
            "transaction",
            "transaction__contract",
            "transaction__network",
        )
        .filter(
            redemption=link.redemption,
            kind=kind,
        )
        .order_by("-is_open", "-created_at", "-pk")
    )
    return attempts.first()


def _serialize_prepared_attempt(
    attempt: RedemptionAttempt,
    *,
    send_allowed: bool,
) -> PreparedRedemptionTransaction:
    """Return the immutable calldata and network metadata needed by MetaMask."""

    tx = attempt.transaction
    if tx.contract is None or tx.network is None:
        raise ValidationError(_("A tentativa não possui rede e contrato configurados."))
    return PreparedRedemptionTransaction(
        attempt=attempt,
        chain_id=tx.network.chain_id,
        contract_address=tx.contract.address_normalized,
        sender_address=attempt.sender_address,
        transaction_data=attempt.prepared_data,
        send_allowed=send_allowed,
    )


def _load_link_and_attempt(
    *,
    token: str,
    attempt_id: int,
    allow_submitted: bool,
    allow_completed: bool = False,
    expected_kind: str = RedemptionAttempt.Kind.REQUEST,
) -> tuple[RedemptionParticipantLink, RedemptionAttempt]:
    """Validate token scope and lock the matching participant attempt."""

    link_loader = (
        get_participant_cancel_link
        if expected_kind == RedemptionAttempt.Kind.CANCEL_REQUEST
        else get_participant_request_link
    )
    link = link_loader(
        token,
        allow_submitted=allow_submitted,
        allow_completed=allow_completed,
    )
    attempt = (
        RedemptionAttempt.objects.select_for_update(of=("self",))
        .select_related(
            "redemption",
            "redemption__network",
            "redemption__soja_coin",
            "transaction",
            "transaction__network",
            "transaction__contract",
        )
        .filter(
            pk=attempt_id,
            redemption=link.redemption,
            kind=expected_kind,
        )
        .first()
    )
    if attempt is None:
        raise ValidationError(_("Tentativa de transação não encontrada para este link."))
    return link, attempt


def prepare_participant_redemption_request(
    *,
    token: str,
    wallet_address: str,
    wallet_chain_id: int,
) -> PreparedRedemptionTransaction:
    """Validate pre-flight chain conditions and persist requestRedemption calldata."""

    link = get_participant_request_link(token, allow_submitted=False, allow_completed=False)
    redemption = link.redemption
    ensure_wallet_chain(redemption.network, wallet_chain_id)
    holder_address = require_expected_holder_wallet(redemption, wallet_address)

    existing_attempt = _get_open_attempt(redemption, RedemptionAttempt.Kind.REQUEST)
    
    if existing_attempt is not None:
        if (
            existing_attempt.transaction.status == BlockchainTransaction.Status.PREPARED
            and existing_attempt.submission_started_at is None
        ):
            return _serialize_prepared_attempt(existing_attempt, send_allowed=True)
        raise ValidationError(
            _(
                "Já existe um envio em aberto para esta solicitação. "
                "Informe a hash exibida na carteira ou aguarde a confirmação na rede."
            )
        )

    _web3, soja_coin_contract, _unit_registry = validate_live_redemption_request_state(redemption)
    calldata = (
        soja_coin_contract.functions.requestRedemption(
            redemption.requested_amount_sjc,
            redemption.unit_chain_id,
        )
        ._encode_transaction_data()
        .lower()
    )

    with db_transaction.atomic():
        locked_redemption = Redemption.objects.select_for_update().get(pk=redemption.pk)
        if locked_redemption.status != Redemption.Status.AWAITING_PARTICIPANT:
            raise ValidationError(_("Este resgate não está mais aguardando solicitação."))

        rechecked = _get_open_attempt(locked_redemption, RedemptionAttempt.Kind.REQUEST)
        if rechecked is not None:
            return _serialize_prepared_attempt(
                rechecked,
                send_allowed=rechecked.submission_started_at is None,
            )

        tx_record = BlockchainTransaction.objects.create(
            company=locked_redemption.company,
            network=locked_redemption.network,
            contract=locked_redemption.soja_coin,
            operation_type=REDEMPTION_OPERATION_TYPE,
            sender_address=holder_address,
        )
        attempt = RedemptionAttempt.objects.create(
            redemption=locked_redemption,
            transaction=tx_record,
            link=link,
            requested_by=None,
            kind=RedemptionAttempt.Kind.REQUEST,
            sender_address=holder_address,
            prepared_data=calldata,
            expected_arguments={
                "amount_sjc": locked_redemption.requested_amount_sjc,
                "unit_chain_id": locked_redemption.unit_chain_id,
                "holder_address": holder_address,
            },
        )
    return _serialize_prepared_attempt(attempt, send_allowed=True)


def _start_attempt_submission(attempt: RedemptionAttempt) -> tuple[RedemptionAttempt, bool]:
    """Mark submission_started_at and transition Redemption into its *_SUBMITTED status."""

    if not attempt.is_open or attempt.transaction.status != BlockchainTransaction.Status.PREPARED:
        if attempt.transaction.status == BlockchainTransaction.Status.SUBMITTED:
            return attempt, False
        raise ValidationError(_("Esta tentativa não está preparada para início de envio."))

    send_allowed = attempt.submission_started_at is None
    if send_allowed:
        attempt.submission_started_at = timezone.now()
        attempt.save(update_fields=("submission_started_at", "updated_at"))

    if attempt.kind == RedemptionAttempt.Kind.ARBITRATE:
        soybeans_delivered = bool((attempt.expected_arguments or {}).get("soybeans_was_delivered"))
        transition = (
            Redemption.Status.AUTHORIZED,
            Redemption.Status.COMPLETION_SUBMITTED
            if soybeans_delivered
            else Redemption.Status.CANCEL_SUBMITTED,
        )
    else:
        transition = _SUBMITTED_STATUS_BY_KIND.get(attempt.kind)
    if transition is not None:
        from_status, to_status = transition
        locked_redemption = Redemption.objects.select_for_update().get(pk=attempt.redemption_id)
        if locked_redemption.status == from_status:
            locked_redemption.status = to_status
            locked_redemption.save(update_fields=("status", "updated_at"))

    return attempt, send_allowed


def _reject_attempt_submission(attempt: RedemptionAttempt, reason: str, default_reason: str) -> RedemptionAttempt:
    """Close a rejected MetaMask prompt and roll back any in-flight submitted status."""

    if not attempt.is_open:
        return attempt
    if attempt.transaction.status != BlockchainTransaction.Status.PREPARED:
        raise ValidationError(
            _("Não é possível cancelar uma tentativa cujo envio já recebeu hash da rede.")
        )
    detail = (reason or "").strip() or default_reason
    fail_transaction(attempt.transaction, detail[:500])
    attempt.refresh_from_db()
    return attempt


def _verify_and_record_attempt_hash(
    attempt: RedemptionAttempt,
    *,
    canonical_hash: str,
) -> RedemptionAttempt:
    """Validate broadcasted RPC transaction calldata/sender/contract and store hash."""

    tx_record = attempt.transaction
    if tx_record.status == BlockchainTransaction.Status.SUBMITTED:
        if tx_record.transaction_hash == canonical_hash:
            return attempt
        raise ValidationError(_("Esta tentativa já possui outra hash de transação vinculada."))

    if not attempt.is_open or tx_record.status != BlockchainTransaction.Status.PREPARED:
        raise ValidationError(_("Esta tentativa não pode mais receber uma hash de envio."))

    existing_other = (
        BlockchainTransaction.objects.filter(
            network=tx_record.network,
            transaction_hash=canonical_hash,
        )
        .exclude(pk=tx_record.pk)
        .exists()
    )
    if existing_other:
        raise ValidationError(_("Esta hash de transação já foi associada a outro registro."))

    web3 = connect_to_rpc(tx_record.network)
    try:
        rpc_tx = web3.eth.get_transaction(canonical_hash)
    except TransactionNotFound as error:
        raise ValidationError(
            _(
                "A transação informada ainda não aparece no nó RPC. "
                "Aguarde alguns segundos e tente conferir novamente."
            )
        ) from error

    rpc_from = normalize_wallet_address(str(rpc_tx.get("from", "")))
    rpc_to = normalize_wallet_address(str(rpc_tx.get("to") or ""))
    rpc_input = _normalize_rpc_input(rpc_tx.get("input", ""))

    if rpc_from != attempt.sender_address:
        raise ValidationError(
            _("A transação encontrada na rede foi enviada por outra carteira.")
        )
    if rpc_to != tx_record.contract.address_normalized:
        raise ValidationError(
            _("A transação encontrada na rede não foi enviada para o contrato SojaCoin esperado.")
        )
    if rpc_input != attempt.prepared_data:
        raise ValidationError(
            _("Os parâmetros da transação encontrada divergem do resgate preparado.")
        )

    if attempt.submission_started_at is None:
        attempt.submission_started_at = timezone.now()
        attempt.save(update_fields=("submission_started_at", "updated_at"))

    if attempt.kind == RedemptionAttempt.Kind.ARBITRATE:
        soybeans_delivered = bool((attempt.expected_arguments or {}).get("soybeans_was_delivered"))
        transition = (
            Redemption.Status.AUTHORIZED,
            Redemption.Status.COMPLETION_SUBMITTED
            if soybeans_delivered
            else Redemption.Status.CANCEL_SUBMITTED,
        )
    else:
        transition = _SUBMITTED_STATUS_BY_KIND.get(attempt.kind)
    if transition is not None:
        from_status, to_status = transition
        locked_redemption = Redemption.objects.select_for_update().get(pk=attempt.redemption_id)
        if locked_redemption.status == from_status:
            locked_redemption.status = to_status
            locked_redemption.save(update_fields=("status", "updated_at"))

    submit_transaction(tx_record, canonical_hash)
    attempt.refresh_from_db()
    return attempt


def mark_participant_request_started(
    *,
    token: str,
    attempt_id: int,
) -> tuple[RedemptionAttempt, bool]:
    """Record client submission start and return whether MetaMask prompt should open."""

    with db_transaction.atomic():
        _link, attempt = _load_link_and_attempt(
            token=token,
            attempt_id=attempt_id,
            allow_submitted=True,
        )
        return _start_attempt_submission(attempt)


def mark_participant_request_rejected(
    *,
    token: str,
    attempt_id: int,
    reason: str = "",
) -> RedemptionAttempt:
    """Close a rejected MetaMask prompt and return the redemption to awaiting_participant."""

    with db_transaction.atomic():
        _link, attempt = _load_link_and_attempt(
            token=token,
            attempt_id=attempt_id,
            allow_submitted=True,
        )
        return _reject_attempt_submission(
            attempt,
            reason,
            _("Envio cancelado na carteira pelo participante."),
        )


def record_participant_request_hash(
    *,
    token: str,
    attempt_id: int,
    transaction_hash: str,
) -> RedemptionAttempt:
    """Verify the broadcasted RPC transaction matches prepared calldata and store its hash."""

    if not is_valid_transaction_hash(transaction_hash):
        raise ValidationError(_("Informe uma hash de transação válida (0x + 64 dígitos)."))
    canonical_hash = normalize_transaction_hash(transaction_hash)

    with db_transaction.atomic():
        _link, attempt = _load_link_and_attempt(
            token=token,
            attempt_id=attempt_id,
            allow_submitted=True,
        )
        return _verify_and_record_attempt_hash(attempt, canonical_hash=canonical_hash)


def prepare_participant_cancel_request(
    *,
    token: str,
    wallet_address: str,
    wallet_chain_id: int,
) -> PreparedRedemptionTransaction:
    """Validate pre-flight chain conditions and persist cancelRequest calldata for holder."""

    link = get_participant_cancel_link(token, allow_submitted=False, allow_completed=False)
    redemption = link.redemption
    if redemption.chain_redemption_id is None:
        raise ValidationError(_("Este resgate ainda não foi registrado na blockchain."))
    ensure_wallet_chain(redemption.network, wallet_chain_id)
    holder_address = require_expected_holder_wallet(redemption, wallet_address)

    existing_attempt = _get_open_attempt(redemption, RedemptionAttempt.Kind.CANCEL_REQUEST)
    if existing_attempt is not None:
        if (
            existing_attempt.transaction.status == BlockchainTransaction.Status.PREPARED
            and existing_attempt.submission_started_at is None
        ):
            return _serialize_prepared_attempt(existing_attempt, send_allowed=True)
        raise ValidationError(
            _(
                "Já existe um cancelamento em andamento para este resgate. "
                "Informe a hash exibida na carteira ou aguarde a confirmação na rede."
            )
        )

    _web3, soja_coin_contract, _unit_registry = validate_live_redemption_request_cancellation_state(
        redemption,
        sender_address=holder_address,
    )
    calldata = (
        soja_coin_contract.functions.cancelRequest(redemption.chain_redemption_id)
        ._encode_transaction_data()
        .lower()
    )

    with db_transaction.atomic():
        locked_redemption = Redemption.objects.select_for_update().get(pk=redemption.pk)
        if locked_redemption.status != Redemption.Status.REQUESTED:
            raise ValidationError(_("Este resgate não está mais disponível para cancelamento da solicitação."))

        rechecked = _get_open_attempt(locked_redemption, RedemptionAttempt.Kind.CANCEL_REQUEST)
        if rechecked is not None:
            return _serialize_prepared_attempt(
                rechecked,
                send_allowed=rechecked.submission_started_at is None,
            )

        tx_record = BlockchainTransaction.objects.create(
            company=locked_redemption.company,
            network=locked_redemption.network,
            contract=locked_redemption.soja_coin,
            operation_type=REDEMPTION_OPERATION_TYPE,
            sender_address=holder_address,
        )
        attempt = RedemptionAttempt.objects.create(
            redemption=locked_redemption,
            transaction=tx_record,
            link=link,
            requested_by=None,
            kind=RedemptionAttempt.Kind.CANCEL_REQUEST,
            sender_address=holder_address,
            prepared_data=calldata,
            expected_arguments={
                "chain_redemption_id": locked_redemption.chain_redemption_id,
                "unit_chain_id": locked_redemption.unit_chain_id,
                "holder_address": holder_address,
            },
        )
    return _serialize_prepared_attempt(attempt, send_allowed=True)


def mark_participant_cancel_started(
    *,
    token: str,
    attempt_id: int,
) -> tuple[RedemptionAttempt, bool]:
    """Record holder cancelRequest MetaMask prompt start."""

    with db_transaction.atomic():
        _link, attempt = _load_link_and_attempt(
            token=token,
            attempt_id=attempt_id,
            allow_submitted=True,
            expected_kind=RedemptionAttempt.Kind.CANCEL_REQUEST,
        )
        return _start_attempt_submission(attempt)


def mark_participant_cancel_rejected(
    *,
    token: str,
    attempt_id: int,
    reason: str = "",
) -> RedemptionAttempt:
    """Close a rejected holder cancelRequest MetaMask prompt."""

    with db_transaction.atomic():
        _link, attempt = _load_link_and_attempt(
            token=token,
            attempt_id=attempt_id,
            allow_submitted=True,
            expected_kind=RedemptionAttempt.Kind.CANCEL_REQUEST,
        )
        return _reject_attempt_submission(
            attempt,
            reason,
            _("Cancelamento na carteira recusado pelo participante."),
        )


def record_participant_cancel_hash(
    *,
    token: str,
    attempt_id: int,
    transaction_hash: str,
) -> RedemptionAttempt:
    """Verify broadcasted holder cancelRequest calldata on RPC and store its hash."""

    if not is_valid_transaction_hash(transaction_hash):
        raise ValidationError(_("Informe uma hash de transação válida (0x + 64 dígitos)."))
    canonical_hash = normalize_transaction_hash(transaction_hash)

    with db_transaction.atomic():
        _link, attempt = _load_link_and_attempt(
            token=token,
            attempt_id=attempt_id,
            allow_submitted=True,
            expected_kind=RedemptionAttempt.Kind.CANCEL_REQUEST,
        )
        return _verify_and_record_attempt_hash(attempt, canonical_hash=canonical_hash)


def _require_operator_redemption_access(
    *,
    user: AbstractBaseUser,
    company_id: int,
    unit_id: int,
    kind: str,
) -> None:
    """Verify company/unit role access for authorize or complete operations."""

    if kind == RedemptionAttempt.Kind.AUTHORIZE:
        require_withdrawal_authorization_access(user, company_id, unit_id)
    elif kind == RedemptionAttempt.Kind.COMPLETE:
        require_withdrawal_completion_access(user, company_id, unit_id)
    elif kind in {
        RedemptionAttempt.Kind.CANCEL_REQUEST,
        RedemptionAttempt.Kind.CANCEL_AUTHORIZED,
    }:
        require_withdrawal_authorization_access(user, company_id, unit_id)
    elif kind == RedemptionAttempt.Kind.ARBITRATE:
        require_administrator_access(user, company_id)
    else:
        raise PermissionDenied(_("Ação operacional inválida para este resgate."))


def _load_operator_attempt(
    *,
    user: AbstractBaseUser,
    company_id: int,
    redemption_id: int,
    attempt_id: int,
    expected_kind: str,
) -> RedemptionAttempt:
    """Lock and verify an operator attempt within company and unit scope."""

    attempt = (
        RedemptionAttempt.objects.select_for_update(of=("self",))
        .select_related(
            "redemption",
            "redemption__network",
            "redemption__soja_coin",
            "transaction",
            "transaction__network",
            "transaction__contract",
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

    _require_operator_redemption_access(
        user=user,
        company_id=company_id,
        unit_id=attempt.redemption.unit_id,
        kind=expected_kind,
    )
    return attempt


def prepare_withdrawal_authorization(
    *,
    user: AbstractBaseUser,
    company_id: int,
    redemption_id: int,
    wallet_address: str,
    wallet_chain_id: int,
) -> PreparedRedemptionTransaction:
    """Validate pre-flight chain conditions and persist authorizeWithdrawal calldata."""

    redemption = (
        Redemption.objects.select_related("company", "unit", "network", "soja_coin", "unit_registry")
        .filter(pk=redemption_id, company_id=company_id)
        .first()
    )
    if redemption is None:
        raise ValidationError(_("Resgate não encontrado nesta empresa."))

    require_withdrawal_authorization_access(user, company_id, redemption.unit_id)
    if redemption.status != Redemption.Status.REQUESTED or redemption.chain_redemption_id is None:
        raise ValidationError(_("Este resgate não está aguardando autorização do armazém."))

    ensure_wallet_chain(redemption.network, wallet_chain_id)
    sender_address = require_verified_operator_wallet(user, wallet_address)

    existing_attempt = _get_open_attempt(redemption, RedemptionAttempt.Kind.AUTHORIZE)
    if existing_attempt is not None:
        if (
            existing_attempt.transaction.status == BlockchainTransaction.Status.PREPARED
            and existing_attempt.submission_started_at is None
            and existing_attempt.sender_address == sender_address
        ):
            if existing_attempt.expected_arguments.get("cancel_reason") != cleaned_reason:
                existing_attempt.expected_arguments = {
                    **existing_attempt.expected_arguments,
                    "cancel_reason": cleaned_reason,
                }
                existing_attempt.save(update_fields=("expected_arguments", "updated_at"))
            return _serialize_prepared_attempt(existing_attempt, send_allowed=True)
        if existing_attempt.submission_started_at is not None or existing_attempt.transaction.status != BlockchainTransaction.Status.PREPARED:
            raise ValidationError(
                _(
                    "Já existe uma autorização em andamento na carteira. "
                    "Informe a hash da transação ou aguarde a confirmação."
                )
            )

    _web3, soja_coin_contract, _unit_registry = validate_live_withdrawal_authorization_state(
        redemption,
        sender_address=sender_address,
    )
    calldata = (
        soja_coin_contract.functions.authorizeWithdrawal(redemption.chain_redemption_id)
        ._encode_transaction_data()
        .lower()
    )

    with db_transaction.atomic():
        locked_redemption = Redemption.objects.select_for_update().get(pk=redemption.pk)
        if locked_redemption.status != Redemption.Status.REQUESTED:
            raise ValidationError(_("Este resgate não está mais aguardando autorização."))

        rechecked = _get_open_attempt(locked_redemption, RedemptionAttempt.Kind.AUTHORIZE)
        if rechecked is not None:
            if (
                rechecked.transaction.status == BlockchainTransaction.Status.PREPARED
                and rechecked.submission_started_at is None
            ):
                if rechecked.sender_address == sender_address:
                    return _serialize_prepared_attempt(rechecked, send_allowed=True)
                fail_transaction(rechecked.transaction, _("Substituída por nova carteira autorizadora."))
            else:
                raise ValidationError(
                    _("Já existe uma autorização em andamento para este resgate.")
                )

        tx_record = BlockchainTransaction.objects.create(
            company=locked_redemption.company,
            network=locked_redemption.network,
            contract=locked_redemption.soja_coin,
            operation_type=REDEMPTION_OPERATION_TYPE,
            sender_address=sender_address,
        )
        attempt = RedemptionAttempt.objects.create(
            redemption=locked_redemption,
            transaction=tx_record,
            link=None,
            requested_by=user,
            kind=RedemptionAttempt.Kind.AUTHORIZE,
            sender_address=sender_address,
            prepared_data=calldata,
            expected_arguments={
                "chain_redemption_id": locked_redemption.chain_redemption_id,
                "unit_chain_id": locked_redemption.unit_chain_id,
                "amount_sjc": locked_redemption.requested_amount_sjc,
                "authorizer_address": sender_address,
            },
        )
    return _serialize_prepared_attempt(attempt, send_allowed=True)


def _prepare_operator_cancellation(
    *,
    user: AbstractBaseUser,
    company_id: int,
    redemption_id: int,
    wallet_address: str,
    wallet_chain_id: int,
    cancel_reason: str = "",
    expected_status: str,
    blocking_kind: str,
    blocking_error_message: str,
    attempt_kind: str,
    unavailable_error_message: str,
    validator: Callable[..., tuple[Any, Any, Any]],
    contract_method_name: str,
) -> PreparedRedemptionTransaction:
    """Validate pre-flight chain conditions and persist operator cancellation calldata."""

    redemption = (
        Redemption.objects.select_related("company", "unit", "network", "soja_coin", "unit_registry")
        .filter(pk=redemption_id, company_id=company_id)
        .first()
    )
    if redemption is None:
        raise ValidationError(_("Resgate não encontrado nesta empresa."))

    require_withdrawal_authorization_access(user, company_id, redemption.unit_id)
    if redemption.status != expected_status or redemption.chain_redemption_id is None:
        raise ValidationError(unavailable_error_message)

    cleaned_reason = (cancel_reason or "").strip()
    if not cleaned_reason:
        raise ValidationError(_("Informe o motivo do cancelamento."))

    ensure_wallet_chain(redemption.network, wallet_chain_id)
    sender_address = require_verified_operator_wallet(user, wallet_address)

    in_flight_blocker = _get_open_attempt(redemption, blocking_kind)
    if in_flight_blocker is not None and (
        in_flight_blocker.submission_started_at is not None
        or in_flight_blocker.transaction.status != BlockchainTransaction.Status.PREPARED
    ):
        raise ValidationError(blocking_error_message)

    existing_attempt = _get_open_attempt(redemption, attempt_kind)
    if existing_attempt is not None:
        if (
            existing_attempt.transaction.status == BlockchainTransaction.Status.PREPARED
            and existing_attempt.submission_started_at is None
            and existing_attempt.sender_address == sender_address
        ):
            if existing_attempt.expected_arguments.get("cancel_reason") != cleaned_reason:
                existing_attempt.expected_arguments = {
                    **existing_attempt.expected_arguments,
                    "cancel_reason": cleaned_reason,
                }
                existing_attempt.save(update_fields=("expected_arguments", "updated_at"))
            return _serialize_prepared_attempt(existing_attempt, send_allowed=True)
        if (
            existing_attempt.submission_started_at is not None
            or existing_attempt.transaction.status != BlockchainTransaction.Status.PREPARED
        ):
            raise ValidationError(
                _(
                    "Já existe um cancelamento em andamento na carteira. "
                    "Informe a hash da transação ou aguarde a confirmação."
                )
            )

    _web3, soja_coin_contract, _unit_registry = validator(
        redemption,
        sender_address=sender_address,
    )
    contract_fn = getattr(soja_coin_contract.functions, contract_method_name)
    calldata = contract_fn(redemption.chain_redemption_id)._encode_transaction_data().lower()

    with db_transaction.atomic():
        locked_redemption = Redemption.objects.select_for_update().get(pk=redemption.pk)
        if locked_redemption.status != expected_status:
            raise ValidationError(unavailable_error_message)

        rechecked = _get_open_attempt(locked_redemption, attempt_kind)
        if rechecked is not None:
            if (
                rechecked.transaction.status == BlockchainTransaction.Status.PREPARED
                and rechecked.submission_started_at is None
            ):
                if (
                    rechecked.sender_address == sender_address
                    and rechecked.expected_arguments.get("cancel_reason") == cleaned_reason
                ):
                    return _serialize_prepared_attempt(rechecked, send_allowed=True)
                fail_transaction(rechecked.transaction, _("Substituída por nova preparação de cancelamento."))
            else:
                raise ValidationError(
                    _("Já existe um cancelamento em andamento para este resgate.")
                )

        tx_record = BlockchainTransaction.objects.create(
            company=locked_redemption.company,
            network=locked_redemption.network,
            contract=locked_redemption.soja_coin,
            operation_type=REDEMPTION_OPERATION_TYPE,
            sender_address=sender_address,
        )
        attempt = RedemptionAttempt.objects.create(
            redemption=locked_redemption,
            transaction=tx_record,
            link=None,
            requested_by=user,
            kind=attempt_kind,
            sender_address=sender_address,
            prepared_data=calldata,
            expected_arguments={
                "chain_redemption_id": locked_redemption.chain_redemption_id,
                "unit_chain_id": locked_redemption.unit_chain_id,
                "holder_address": locked_redemption.holder_address,
                "cancel_reason": cleaned_reason,
            },
        )
    return _serialize_prepared_attempt(attempt, send_allowed=True)


def prepare_redemption_request_cancellation(
    *,
    user: AbstractBaseUser,
    company_id: int,
    redemption_id: int,
    wallet_address: str,
    wallet_chain_id: int,
    cancel_reason: str = "",
) -> PreparedRedemptionTransaction:
    """Validate pre-flight chain conditions and persist cancelRequest calldata."""

    return _prepare_operator_cancellation(
        user=user,
        company_id=company_id,
        redemption_id=redemption_id,
        wallet_address=wallet_address,
        wallet_chain_id=wallet_chain_id,
        cancel_reason=cancel_reason,
        expected_status=Redemption.Status.REQUESTED,
        blocking_kind=RedemptionAttempt.Kind.AUTHORIZE,
        blocking_error_message=_(
            "Já existe uma autorização de retirada em andamento na carteira. "
            "Aguarde a confirmação antes de cancelar."
        ),
        attempt_kind=RedemptionAttempt.Kind.CANCEL_REQUEST,
        unavailable_error_message=_("Este resgate não está disponível para cancelamento da solicitação."),
        validator=validate_live_redemption_request_cancellation_state,
        contract_method_name="cancelRequest",
    )


def prepare_authorized_withdrawal_cancellation(
    *,
    user: AbstractBaseUser,
    company_id: int,
    redemption_id: int,
    wallet_address: str,
    wallet_chain_id: int,
    cancel_reason: str = "",
) -> PreparedRedemptionTransaction:
    """Validate pre-flight chain conditions and persist cancelAuthorizedWithdrawal calldata."""

    return _prepare_operator_cancellation(
        user=user,
        company_id=company_id,
        redemption_id=redemption_id,
        wallet_address=wallet_address,
        wallet_chain_id=wallet_chain_id,
        cancel_reason=cancel_reason,
        expected_status=Redemption.Status.AUTHORIZED,
        blocking_kind=RedemptionAttempt.Kind.COMPLETE,
        blocking_error_message=_(
            "Já existe uma conclusão de retirada em andamento na carteira. "
            "Aguarde a confirmação antes de cancelar."
        ),
        attempt_kind=RedemptionAttempt.Kind.CANCEL_AUTHORIZED,
        unavailable_error_message=_("Este resgate não está disponível para cancelamento da autorização."),
        validator=validate_live_authorized_withdrawal_cancellation_state,
        contract_method_name="cancelAuthorizedWithdrawal",
    )


def _validate_completion_settlement_payload(
    *,
    redemption: Redemption,
    delivered_weight_kg: int,
    return_tax_invoice_key: str,
) -> tuple[str, str, bytes, int, int]:
    """Validate delivered kg, 44-digit NF-e uniqueness, and SJC burn/return rounding."""

    if (
        isinstance(delivered_weight_kg, bool)
        or not isinstance(delivered_weight_kg, int)
        or delivered_weight_kg < 1
    ):
        raise ValidationError(_("Informe o peso físico entregue em quilogramas inteiros positivos."))

    clean_key = (return_tax_invoice_key or "").strip()
    if not _NFE_KEY_RE.fullmatch(clean_key):
        raise ValidationError(_("A chave de acesso da NF-e de retorno deve conter 44 dígitos numéricos."))
    invoice_hash = Web3.to_hex(Web3.keccak(text=clean_key)).lower()
    invoice_hash_bytes = bytes.fromhex(invoice_hash[2:])

    if (
        Redemption.objects.filter(
            Q(return_tax_invoice_key=clean_key) | Q(return_tax_invoice_hash=invoice_hash)
        )
        .exclude(pk=redemption.pk)
        .exists()
    ):
        raise ValidationError(
            _("Esta chave de acesso da NF-e de retorno já foi utilizada em outro resgate.")
        )

    delivered_mass_mg = delivered_weight_kg * MG_PER_KG
    if delivered_mass_mg > redemption.requested_mass_mg:
        raise ValidationError(_("O peso entregue não pode ultrapassar a massa autorizada."))

    expected_burned_sjc = (delivered_mass_mg + MG_PER_SJC_UNIT - 1) // MG_PER_SJC_UNIT
    expected_returned_sjc = redemption.requested_amount_sjc - expected_burned_sjc
    return clean_key, invoice_hash, invoice_hash_bytes, expected_burned_sjc, expected_returned_sjc


def prepare_withdrawal_completion(
    *,
    user: AbstractBaseUser,
    company_id: int,
    redemption_id: int,
    wallet_address: str,
    wallet_chain_id: int,
    delivered_weight_kg: int,
    return_tax_invoice_key: str,
    return_tax_invoice_pdf: UploadedFile | None = None,
    outbound_weighing_ticket_pdf: UploadedFile | None = None,
) -> PreparedRedemptionTransaction:
    """Attach outbound PDFs, validate settlement rules and prepare completeWithdrawal calldata."""

    redemption = (
        Redemption.objects.select_related("company", "unit", "network", "soja_coin", "unit_registry")
        .filter(pk=redemption_id, company_id=company_id)
        .first()
    )
    if redemption is None:
        raise ValidationError(_("Resgate não encontrado nesta empresa."))

    require_withdrawal_completion_access(user, company_id, redemption.unit_id)
    if redemption.status != Redemption.Status.AUTHORIZED or redemption.chain_redemption_id is None:
        raise ValidationError(_("Este resgate não está autorizado para conclusão."))

    ensure_wallet_chain(redemption.network, wallet_chain_id)
    sender_address = require_verified_operator_wallet(user, wallet_address)
    if sender_address == redemption.authorized_by_address:
        raise PermissionDenied(
            _("A carteira que autorizou a retirada não pode concluir a entrega e a queima dos tokens.")
        )

    clean_key, invoice_hash, invoice_hash_bytes, expected_burned_sjc, expected_returned_sjc = (
        _validate_completion_settlement_payload(
            redemption=redemption,
            delivered_weight_kg=delivered_weight_kg,
            return_tax_invoice_key=return_tax_invoice_key,
        )
    )

    existing_attempt = _get_open_attempt(redemption, RedemptionAttempt.Kind.COMPLETE)
    if existing_attempt is not None:
        if (
            existing_attempt.submission_started_at is not None
            or existing_attempt.transaction.status != BlockchainTransaction.Status.PREPARED
        ):
            raise ValidationError(
                _(
                    "Já existe uma conclusão em andamento na carteira. "
                    "Informe a hash da transação ou aguarde a confirmação."
                )
            )

    _web3, soja_coin_contract, _unit_registry = validate_live_withdrawal_completion_state(
        redemption,
        sender_address=sender_address,
        delivered_weight_kg=delivered_weight_kg,
    )
    calldata = (
        soja_coin_contract.functions.completeWithdrawal(
            redemption.chain_redemption_id,
            delivered_weight_kg,
            invoice_hash_bytes,
        )
        ._encode_transaction_data()
        .lower()
    )

    with db_transaction.atomic():
        locked_redemption = Redemption.objects.select_for_update().get(pk=redemption.pk)
        if locked_redemption.status != Redemption.Status.AUTHORIZED:
            raise ValidationError(_("Este resgate não está mais em status autorizado para conclusão."))

        rechecked = _get_open_attempt(locked_redemption, RedemptionAttempt.Kind.COMPLETE)
        if rechecked is not None:
            if (
                rechecked.submission_started_at is not None
                or rechecked.transaction.status != BlockchainTransaction.Status.PREPARED
            ):
                raise ValidationError(_("Já existe uma conclusão em andamento para este resgate."))

        attach_outbound_redemption_documents(
            user=user,
            redemption=locked_redemption,
            return_tax_invoice_pdf=return_tax_invoice_pdf,
            outbound_weighing_ticket_pdf=outbound_weighing_ticket_pdf,
        )

        expected_args = {
            "chain_redemption_id": locked_redemption.chain_redemption_id,
            "unit_chain_id": locked_redemption.unit_chain_id,
            "delivered_weight_kg": delivered_weight_kg,
            "return_tax_invoice_key": clean_key,
            "return_tax_invoice_hash": invoice_hash,
            "expected_burned_sjc": expected_burned_sjc,
            "expected_returned_sjc": expected_returned_sjc,
            "completer_address": sender_address,
        }
        if rechecked is not None:
            if (
                rechecked.sender_address == sender_address
                and rechecked.prepared_data == calldata
                and rechecked.expected_arguments == expected_args
            ):
                return _serialize_prepared_attempt(rechecked, send_allowed=True)
            fail_transaction(rechecked.transaction, _("Parâmetros de conclusão atualizados antes do envio."))

        tx_record = BlockchainTransaction.objects.create(
            company=locked_redemption.company,
            network=locked_redemption.network,
            contract=locked_redemption.soja_coin,
            operation_type=REDEMPTION_OPERATION_TYPE,
            sender_address=sender_address,
        )
        attempt = RedemptionAttempt.objects.create(
            redemption=locked_redemption,
            transaction=tx_record,
            link=None,
            requested_by=user,
            kind=RedemptionAttempt.Kind.COMPLETE,
            sender_address=sender_address,
            prepared_data=calldata,
            expected_arguments=expected_args,
        )
    return _serialize_prepared_attempt(attempt, send_allowed=True)


def prepare_arbitration_resolution(
    *,
    user: AbstractBaseUser,
    company_id: int,
    redemption_id: int,
    wallet_address: str,
    wallet_chain_id: int,
    soybeans_was_delivered: bool,
    delivered_weight_kg: int = 0,
    return_tax_invoice_key: str = "",
    cancel_reason: str = "",
    return_tax_invoice_pdf: UploadedFile | None = None,
    outbound_weighing_ticket_pdf: UploadedFile | None = None,
) -> PreparedRedemptionTransaction:
    """Validate 7-day deadline, owner wallet, and decision rules to prepare resolveAsArbitrator."""

    redemption = (
        Redemption.objects.select_related("company", "unit", "network", "soja_coin", "unit_registry")
        .filter(pk=redemption_id, company_id=company_id)
        .first()
    )
    if redemption is None:
        raise ValidationError(_("Resgate não encontrado nesta empresa."))

    require_administrator_access(user, company_id)
    if redemption.status != Redemption.Status.AUTHORIZED or redemption.chain_redemption_id is None:
        raise ValidationError(_("Este resgate não está em status autorizado para arbitragem."))

    ensure_wallet_chain(redemption.network, wallet_chain_id)
    sender_address = require_verified_operator_wallet(user, wallet_address)

    for blocking_kind in (
        RedemptionAttempt.Kind.COMPLETE,
        RedemptionAttempt.Kind.CANCEL_AUTHORIZED,
    ):
        blocker = _get_open_attempt(redemption, blocking_kind)
        if blocker is not None and (
            blocker.submission_started_at is not None
            or blocker.transaction.status != BlockchainTransaction.Status.PREPARED
        ):
            raise ValidationError(
                _(
                    "Já existe uma operação operacional em andamento na carteira. "
                    "Aguarde a confirmação antes de arbitrar."
                )
            )

    existing_attempt = _get_open_attempt(redemption, RedemptionAttempt.Kind.ARBITRATE)
    if existing_attempt is not None and (
        existing_attempt.submission_started_at is not None
        or existing_attempt.transaction.status != BlockchainTransaction.Status.PREPARED
    ):
        raise ValidationError(
            _(
                "Já existe uma arbitragem em andamento na carteira. "
                "Informe a hash da transação ou aguarde a confirmação."
            )
        )

    if soybeans_was_delivered:
        clean_key, invoice_hash, invoice_hash_bytes, expected_burned_sjc, expected_returned_sjc = (
            _validate_completion_settlement_payload(
                redemption=redemption,
                delivered_weight_kg=delivered_weight_kg,
                return_tax_invoice_key=return_tax_invoice_key,
            )
        )
        weight_arg = delivered_weight_kg
        cleaned_reason = ""
    else:
        if delivered_weight_kg not in (0, None) or (return_tax_invoice_key or "").strip():
            raise ValidationError(
                _("Quando a soja não foi entregue, peso entregue e NF-e devem ficar vazios.")
            )
        cleaned_reason = (cancel_reason or "").strip()
        if not cleaned_reason:
            raise ValidationError(_("Informe o motivo da arbitragem de cancelamento."))
        clean_key = ""
        invoice_hash = "0x" + ("00" * 32)
        invoice_hash_bytes = b"\x00" * 32
        weight_arg = 0
        expected_burned_sjc = 0
        expected_returned_sjc = redemption.requested_amount_sjc

    _web3, soja_coin_contract, _unit_registry = validate_live_arbitration_state(
        redemption,
        sender_address=sender_address,
        soybeans_was_delivered=soybeans_was_delivered,
        delivered_weight_kg=weight_arg,
    )
    calldata = (
        soja_coin_contract.functions.resolveAsArbitrator(
            redemption.chain_redemption_id,
            soybeans_was_delivered,
            weight_arg,
            invoice_hash_bytes,
        )
        ._encode_transaction_data()
        .lower()
    )

    with db_transaction.atomic():
        locked_redemption = Redemption.objects.select_for_update().get(pk=redemption.pk)
        if locked_redemption.status != Redemption.Status.AUTHORIZED:
            raise ValidationError(_("Este resgate não está mais em status autorizado para arbitragem."))

        rechecked = _get_open_attempt(locked_redemption, RedemptionAttempt.Kind.ARBITRATE)
        if rechecked is not None and (
            rechecked.submission_started_at is not None
            or rechecked.transaction.status != BlockchainTransaction.Status.PREPARED
        ):
            raise ValidationError(_("Já existe uma arbitragem em andamento para este resgate."))

        if soybeans_was_delivered:
            attach_outbound_redemption_documents(
                user=user,
                redemption=locked_redemption,
                return_tax_invoice_pdf=return_tax_invoice_pdf,
                outbound_weighing_ticket_pdf=outbound_weighing_ticket_pdf,
            )
            expected_args = {
                "chain_redemption_id": locked_redemption.chain_redemption_id,
                "unit_chain_id": locked_redemption.unit_chain_id,
                "soybeans_was_delivered": True,
                "delivered_weight_kg": weight_arg,
                "return_tax_invoice_key": clean_key,
                "return_tax_invoice_hash": invoice_hash,
                "expected_burned_sjc": expected_burned_sjc,
                "expected_returned_sjc": expected_returned_sjc,
                "arbitrator_address": sender_address,
            }
        else:
            expected_args = {
                "chain_redemption_id": locked_redemption.chain_redemption_id,
                "unit_chain_id": locked_redemption.unit_chain_id,
                "holder_address": locked_redemption.holder_address,
                "soybeans_was_delivered": False,
                "cancel_reason": cleaned_reason,
                "arbitrator_address": sender_address,
            }

        if rechecked is not None:
            if (
                rechecked.sender_address == sender_address
                and rechecked.prepared_data == calldata
                and rechecked.expected_arguments == expected_args
            ):
                return _serialize_prepared_attempt(rechecked, send_allowed=True)
            fail_transaction(rechecked.transaction, _("Parâmetros de arbitragem atualizados antes do envio."))

        tx_record = BlockchainTransaction.objects.create(
            company=locked_redemption.company,
            network=locked_redemption.network,
            contract=locked_redemption.soja_coin,
            operation_type=REDEMPTION_OPERATION_TYPE,
            sender_address=sender_address,
        )
        attempt = RedemptionAttempt.objects.create(
            redemption=locked_redemption,
            transaction=tx_record,
            link=None,
            requested_by=user,
            kind=RedemptionAttempt.Kind.ARBITRATE,
            sender_address=sender_address,
            prepared_data=calldata,
            expected_arguments=expected_args,
        )
    return _serialize_prepared_attempt(attempt, send_allowed=True)


def mark_operator_attempt_started(
    *,
    user: AbstractBaseUser,
    company_id: int,
    redemption_id: int,
    attempt_id: int,
    expected_kind: str,
) -> tuple[RedemptionAttempt, bool]:
    """Record operator MetaMask prompt start for authorize or complete attempts."""

    with db_transaction.atomic():
        attempt = _load_operator_attempt(
            user=user,
            company_id=company_id,
            redemption_id=redemption_id,
            attempt_id=attempt_id,
            expected_kind=expected_kind,
        )
        return _start_attempt_submission(attempt)


def mark_operator_attempt_rejected(
    *,
    user: AbstractBaseUser,
    company_id: int,
    redemption_id: int,
    attempt_id: int,
    expected_kind: str,
    reason: str = "",
) -> RedemptionAttempt:
    """Close a rejected operator MetaMask prompt and restore the previous redemption status."""

    with db_transaction.atomic():
        attempt = _load_operator_attempt(
            user=user,
            company_id=company_id,
            redemption_id=redemption_id,
            attempt_id=attempt_id,
            expected_kind=expected_kind,
        )
        return _reject_attempt_submission(
            attempt,
            reason,
            _("Envio cancelado na carteira pelo operador."),
        )


def record_operator_attempt_hash(
    *,
    user: AbstractBaseUser,
    company_id: int,
    redemption_id: int,
    attempt_id: int,
    expected_kind: str,
    transaction_hash: str,
) -> RedemptionAttempt:
    """Verify broadcasted operator calldata against RPC and store its transaction hash."""

    if not is_valid_transaction_hash(transaction_hash):
        raise ValidationError(_("Informe uma hash de transação válida (0x + 64 dígitos)."))
    canonical_hash = normalize_transaction_hash(transaction_hash)

    with db_transaction.atomic():
        attempt = _load_operator_attempt(
            user=user,
            company_id=company_id,
            redemption_id=redemption_id,
            attempt_id=attempt_id,
            expected_kind=expected_kind,
        )
        return _verify_and_record_attempt_hash(attempt, canonical_hash=canonical_hash)

