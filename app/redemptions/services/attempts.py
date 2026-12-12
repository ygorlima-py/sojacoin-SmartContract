"""Prepare, submit and recover MetaMask transaction attempts for participant redemptions."""

from __future__ import annotations

import re
from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.db import transaction as db_transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from web3 import Web3
from web3.exceptions import TransactionNotFound

from blockchain.models import BlockchainTransaction
from blockchain.services.rpc import connect_to_rpc
from blockchain.services.transactions import fail_transaction, submit_transaction
from utils.identifiers import (
    is_valid_transaction_hash,
    normalize_transaction_hash,
    normalize_wallet_address,
)

from ..models import REDEMPTION_OPERATION_TYPE, Redemption, RedemptionAttempt, RedemptionParticipantLink
from .contracts import (
    ensure_wallet_chain,
    require_expected_holder_wallet,
    validate_live_redemption_request_state,
)
from .links import get_participant_request_link


_HEX_DATA_RE = re.compile(r"0x(?:[0-9a-f]{2})+\Z")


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

    attempts = (
        RedemptionAttempt.objects.select_related(
            "transaction",
            "transaction__contract",
            "transaction__network",
        )
        .filter(
            redemption=link.redemption,
            kind=RedemptionAttempt.Kind.REQUEST,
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
) -> tuple[RedemptionParticipantLink, RedemptionAttempt]:
    """Validate token scope and lock the matching participant request attempt."""

    link = get_participant_request_link(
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
            kind=RedemptionAttempt.Kind.REQUEST,
        )
        .first()
    )
    if attempt is None:
        raise ValidationError(_("Tentativa de solicitação não encontrada para este link."))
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
        if not attempt.is_open or attempt.transaction.status != BlockchainTransaction.Status.PREPARED:
            if attempt.transaction.status == BlockchainTransaction.Status.SUBMITTED:
                return attempt, False
            raise ValidationError(_("Esta tentativa não está preparada para início de envio."))

        send_allowed = attempt.submission_started_at is None
        if send_allowed:
            attempt.submission_started_at = timezone.now()
            attempt.save(update_fields=("submission_started_at", "updated_at"))

        locked_redemption = Redemption.objects.select_for_update().get(pk=attempt.redemption_id)
        if locked_redemption.status == Redemption.Status.AWAITING_PARTICIPANT:
            locked_redemption.status = Redemption.Status.REQUEST_SUBMITTED
            locked_redemption.save(update_fields=("status", "updated_at"))

    return attempt, send_allowed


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
        if not attempt.is_open:
            return attempt
        if attempt.transaction.status != BlockchainTransaction.Status.PREPARED:
            raise ValidationError(
                _("Não é possível cancelar uma tentativa cujo envio já recebeu hash da rede.")
            )
        detail = (reason or "").strip() or _("Envio cancelado na carteira pelo participante.")
        fail_transaction(attempt.transaction, detail[:500])
        attempt.refresh_from_db()
    return attempt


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

        locked_redemption = Redemption.objects.select_for_update().get(pk=attempt.redemption_id)
        if locked_redemption.status == Redemption.Status.AWAITING_PARTICIPANT:
            locked_redemption.status = Redemption.Status.REQUEST_SUBMITTED
            locked_redemption.save(update_fields=("status", "updated_at"))

        submit_transaction(tx_record, canonical_hash)
        attempt.refresh_from_db()

    return attempt

