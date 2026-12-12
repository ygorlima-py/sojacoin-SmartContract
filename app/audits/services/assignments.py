"""Prepare and reconcile company-authorized unit auditor assignments."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal, TypedDict

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction as db_transaction
from django.db.models import QuerySet
from django.utils import timezone
from django.utils.translation import gettext as _
from web3 import Web3
from web3.contract import Contract
from web3.exceptions import TransactionNotFound, Web3Exception

from accounts.models import UserWallet
from accounts.rules.account_access import is_active_account
from accounts.rules.wallet_access import require_verified_wallet
from blockchain.models import (
    BlockchainTransaction,
    ContractInstance,
    UNIT_AUDITOR_ASSIGNMENT_OPERATION_TYPE,
    UNIT_REGISTRATION_OPERATION_TYPE,
    UnitRegistrationAttempt,
)
from blockchain.services.transaction_confirmation import (
    DecodedContractEvent,
    RequiredContractEventMissing,
    confirm_transaction_from_chain,
)
from blockchain.services.rpc import connect_to_rpc
from blockchain.services.transactions import fail_transaction, submit_transaction
from companies.models import CompanyMembership, MembershipRole, Unit, UnitAccess
from companies.rules.role_access import require_administrator_access
from utils.identifiers import (
    is_valid_transaction_hash,
    is_valid_wallet_address,
    normalize_transaction_hash,
    normalize_wallet_address,
)

from ..models import UnitAuditorAssignmentAttempt
from .unit_status import (
    BNB_TESTNET_CHAIN_ID,
    ZERO_ADDRESS,
    AuditDataMismatch,
    _load_contract_context,
)


logger = logging.getLogger(__name__)

AssignmentStatus = Literal["ready", "recover", "submitted", "already_assigned"]
ConfirmationStatus = Literal["pending", "failed", "confirmed", "needs_review"]


class AuditorCandidate(TypedDict):
    """Describe one eligible team member and one verified wallet."""

    value: str
    membership_id: int
    user_wallet_id: int
    name: str
    wallet_suffix: str
    wallet_label: str


@dataclass(frozen=True)
class PreparedAuditorAssignment:
    """Return the saved owner-wallet request, when a transaction is needed."""

    status: AssignmentStatus
    attempt: UnitAuditorAssignmentAttempt | None
    chain_id: int
    owner_address: str
    contract_address: str
    transaction_data: str


@dataclass(frozen=True)
class AuditorAssignmentConfirmation:
    """Summarize a receipt check without exposing implementation details."""

    status: ConfirmationStatus
    attempt: UnitAuditorAssignmentAttempt
    transaction: BlockchainTransaction


def _eligible_memberships(unit: Unit) -> QuerySet[CompanyMembership]:
    """Return active company members with the SaaS auditor role and unit grant."""

    return (
        CompanyMembership.objects.filter(
            company_id=unit.company_id,
            active=True,
            user__is_active=True,
            user__profile__active=True,
            roles__role=MembershipRole.Role.AUDITOR,
            roles__active=True,
            unit_accesses__unit=unit,
            unit_accesses__active=True,
            unit_accesses__can_audit=True,
        )
        .select_related("user", "user__profile")
        .distinct()
        .order_by("user__last_name", "user__first_name", "user__username")
    )


def list_auditor_candidates(unit: Unit) -> list[AuditorCandidate]:
    """List verified wallets only for members authorized to audit this unit."""

    candidates: list[AuditorCandidate] = []
    for membership in _eligible_memberships(unit):
        if not is_active_account(membership.user):
            continue
        links = (
            UserWallet.objects.filter(
                user_id=membership.user_id,
                verification_status=UserWallet.VerificationStatus.VERIFIED,
                verified_at__isnull=False,
                revoked_at__isnull=True,
                wallet__active=True,
            )
            .select_related("wallet")
            .order_by("wallet__label", "wallet__address_normalized")
        )
        display_name = membership.user.profile.full_name or membership.user.get_username()
        for link in links:
            candidates.append(
                {
                    "value": f"{membership.pk}:{link.pk}",
                    "membership_id": membership.pk,
                    "user_wallet_id": link.pk,
                    "name": display_name,
                    "wallet_suffix": link.wallet.address_normalized[-6:],
                    "wallet_label": link.wallet.label,
                }
            )
    return candidates


def _get_eligible_candidate(
    *,
    unit: Unit,
    membership_id: int,
    user_wallet_id: int,
) -> tuple[CompanyMembership, UserWallet]:
    """Recheck every SaaS role and wallet condition for a selected auditor."""

    try:
        membership = _eligible_memberships(unit).get(pk=membership_id)
    except CompanyMembership.DoesNotExist as error:
        raise ValidationError(
            _("Conceda acesso de auditoria à unidade e peça ao membro para verificar a carteira.")
        ) from error

    if not is_active_account(membership.user):
        raise ValidationError(_("A conta do auditor selecionado está inativa."))
    if not UnitAccess.objects.filter(
        membership=membership,
        unit=unit,
        active=True,
        can_audit=True,
    ).exists():
        raise ValidationError(_("O membro não tem acesso de auditoria a esta unidade."))

    try:
        user_wallet = UserWallet.objects.select_related("wallet", "user").get(
            pk=user_wallet_id,
            user_id=membership.user_id,
            verification_status=UserWallet.VerificationStatus.VERIFIED,
            verified_at__isnull=False,
            revoked_at__isnull=True,
            wallet__active=True,
        )
        require_verified_wallet(user_wallet)
    except (UserWallet.DoesNotExist, PermissionDenied) as error:
        raise ValidationError(
            _("Conceda acesso de auditoria à unidade e peça ao membro para verificar a carteira.")
        ) from error
    return membership, user_wallet


def _get_confirmed_registration(unit: Unit) -> UnitRegistrationAttempt:
    """Resolve the exact confirmed BNB Testnet deployment for this unit."""

    if not unit.company.active or not unit.active:
        raise ValidationError(_("A empresa e a unidade precisam estar ativas."))
    if unit.chain_unit_id is None:
        raise ValidationError(_("Conecte a unidade à rede antes de designar um auditor."))

    registration = (
        UnitRegistrationAttempt.objects.select_related(
            "unit",
            "transaction__network",
            "transaction__contract",
        )
        .filter(
            unit=unit,
            transaction__company_id=unit.company_id,
            transaction__operation_type=UNIT_REGISTRATION_OPERATION_TYPE,
            transaction__status=BlockchainTransaction.Status.CONFIRMED,
            transaction__contract__kind=ContractInstance.Kind.UNIT_REGISTRY,
        )
        .order_by("-transaction__confirmed_at", "-pk")
        .first()
    )
    if registration is None or not registration.transaction.transaction_hash:
        raise ValidationError(_("Não foi encontrado o registro confirmado desta unidade."))
    transaction_record = registration.transaction
    contract = transaction_record.contract
    if (
        contract is None
        or contract.company_id != unit.company_id
        or contract.network_id != transaction_record.network_id
        or not contract.active
        or not transaction_record.network.active
    ):
        raise ValidationError(_("O registro da unidade precisa ser conferido pelo administrador."))
    if transaction_record.network.chain_id != BNB_TESTNET_CHAIN_ID:
        raise ValidationError(_("A designação de auditor está disponível na BNB Testnet."))
    if (
        registration.unit_code != unit.code
        or registration.registration_hash != unit.registration_hash
    ):
        raise ValidationError(_("O cadastro local da unidade mudou. Confira o registro na rede."))
    return registration


def _load_chain_assignment_state(
    unit: Unit,
    registration: UnitRegistrationAttempt,
) -> tuple[AuditContractContext, str, str]:
    """Verify the saved unit identity and read its owner and current auditor."""

    try:
        context = _load_contract_context(unit, registration)
        registry = context.registry
        unit_id = int(unit.chain_unit_id or 0)
        encoded_code = registration.unit_code.encode("utf-8").ljust(32, b"\x00")
        expected_hash = bytes.fromhex(registration.registration_hash.removeprefix("0x"))
        unit_data = registry.functions.units(unit_id).call(
            block_identifier=context.block_number
        )
        code_id = int(
            registry.functions.unitIdByCode(encoded_code).call(
                block_identifier=context.block_number
            )
        )
        if (
            code_id != unit_id
            or len(unit_data) != 6
            or bytes(unit_data[0]) != encoded_code
            or bytes(unit_data[1]) != expected_hash
            or not bool(unit_data[5])
        ):
            raise AuditDataMismatch("The registered unit does not match its saved record.")

        owner = normalize_wallet_address(
            str(registry.functions.owner().call(block_identifier=context.block_number))
        )
        current_auditor = normalize_wallet_address(
            str(
                registry.functions.auditorByUnit(unit_id).call(
                    block_identifier=context.block_number
                )
            )
        )
        if not is_valid_wallet_address(owner):
            raise AuditDataMismatch("The saved contract returned an invalid owner wallet.")
        return context, owner, current_auditor
    except (AuditDataMismatch, ConnectionError, Web3Exception, ValueError) as error:
        if isinstance(error, AuditDataMismatch):
            raise ValidationError(
                _("O registro da unidade na rede precisa de conferência antes da designação.")
            ) from error
        raise ConnectionError(
            _("Não foi possível consultar o registro da unidade na BNB.")
        ) from error


def _status_for_open_attempt(attempt: UnitAuditorAssignmentAttempt) -> AssignmentStatus:
    """Choose whether an open attempt can be sent, recovered or only checked."""

    if attempt.transaction.status == BlockchainTransaction.Status.SUBMITTED:
        return "submitted"
    if attempt.submission_started_at is not None:
        return "recover"
    return "ready"


def _encode_assignment_call(contract: Contract, unit_id: int, target: str) -> str:
    """Encode one call using the saved UnitRegistry ABI."""

    try:
        encoded = contract.functions.setUnitAuditor(
            unit_id,
            Web3.to_checksum_address(target),
        )._encode_transaction_data()
    except (AttributeError, TypeError, ValueError, Web3Exception) as error:
        raise ValidationError(_("Não foi possível preparar a designação do auditor.")) from error
    return str(encoded).lower()


def _check_contract_accepts_assignment(
    *,
    contract: Contract,
    unit_id: int,
    target: str,
    owner: str,
    block_number: int,
) -> None:
    """Precheck conflicting inventory permissions and simulate the exact call."""

    checksum_target = Web3.to_checksum_address(target)
    try:
        conflict_mask = sum(
            int(getattr(contract.functions, name)().call(block_identifier=block_number))
            for name in (
                "PERMISSION_RECEIVE_SOYBEANS",
                "PERMISSION_ISSUE_SJC",
                "PERMISSION_AUTHORIZE_WITHDRAWAL",
                "PERMISSION_COMPLETE_WITHDRAWAL",
                "PERMISSION_TRANSFER_INVENTORY",
            )
        )
        general_permissions = int(
            contract.functions.permissionsGeneral(checksum_target).call(
                block_identifier=block_number
            )
        )
        unit_permissions = int(
            contract.functions.permissionsByUnit(unit_id, checksum_target).call(
                block_identifier=block_number
            )
        )
    except (AttributeError, TypeError, ValueError, Web3Exception) as error:
        raise ConnectionError(
            _("Não foi possível conferir as permissões da carteira na BNB.")
        ) from error

    if (general_permissions | unit_permissions) & conflict_mask:
        raise ValidationError(
            _(
                "Esta carteira já pode receber, emitir ou movimentar estoque. "
                "Remova essa permissão ou escolha outro auditor."
            )
        )

    try:
        contract.functions.setUnitAuditor(
            unit_id,
            checksum_target,
        ).call(
            {"from": Web3.to_checksum_address(owner)},
            block_identifier=block_number,
        )
    except Web3Exception as error:
        logger.info(
            "Unit auditor assignment simulation rejected for unit=%s (%s)",
            unit_id,
            type(error).__name__,
        )
        raise ValidationError(
            _(
                "O contrato não aceita esta designação. Confira a unidade e as "
                "permissões da carteira."
            )
        ) from error


def prepare_unit_auditor_assignment(
    *,
    company_id: int,
    unit_id: int,
    membership_id: int,
    user_wallet_id: int,
    owner_address: str,
    wallet_chain_id: int,
    actor: AbstractBaseUser,
) -> PreparedAuditorAssignment:
    """Validate, simulate and save the exact request before opening MetaMask."""

    admin_membership = require_administrator_access(actor, company_id)
    if not is_active_account(actor):
        raise ValidationError(_("A conta do administrador precisa estar ativa."))
    if not owner_address or not is_valid_wallet_address(
        normalize_wallet_address(owner_address)
    ):
        raise ValidationError(_("Conecte a carteira dona do contrato."))

    try:
        unit = Unit.objects.select_related("company").get(
            pk=unit_id,
            company_id=company_id,
        )
    except Unit.DoesNotExist as error:
        raise ValidationError(_("A unidade não pertence à empresa selecionada.")) from error

    membership, user_wallet = _get_eligible_candidate(
        unit=unit,
        membership_id=membership_id,
        user_wallet_id=user_wallet_id,
    )
    target_address = user_wallet.wallet.address_normalized
    registration = _get_confirmed_registration(unit)
    network = registration.transaction.network
    if wallet_chain_id != network.chain_id:
        raise ValidationError(
            _("Troque a carteira para a rede %(network)s e tente novamente.")
            % {"network": network.name}
        )

    # An open operation always wins over a new selection. It is never resent
    # automatically after the wallet was opened or a transaction was submitted.
    open_attempt = (
        UnitAuditorAssignmentAttempt.objects.select_related(
            "membership__user",
            "user_wallet__wallet",
            "transaction__network",
            "transaction__contract",
        )
        .filter(registration_attempt=registration, is_open=True)
        .first()
    )
    if open_attempt is not None:
        if (
            open_attempt.membership_id != membership.pk
            or open_attempt.user_wallet_id != user_wallet.pk
            or open_attempt.auditor_address != target_address
        ):
            raise ValidationError(
                _(
                    "Conclua ou confira a designação que já está aberta antes de "
                    "escolher outra pessoa."
                )
            )
        context, owner, current_auditor = _load_chain_assignment_state(unit, registration)
        if owner != normalize_wallet_address(owner_address):
            raise ValidationError(_("Conecte a carteira dona do contrato."))
        if (
            current_auditor == target_address
            and open_attempt.transaction.status == BlockchainTransaction.Status.PREPARED
            and open_attempt.submission_started_at is None
        ):
            fail_transaction(
                open_attempt.transaction,
                _("A carteira já estava designada antes do envio desta tentativa."),
            )
            open_attempt.refresh_from_db()
            return PreparedAuditorAssignment(
                status="already_assigned",
                attempt=None,
                chain_id=network.chain_id,
                owner_address=owner,
                contract_address=registration.transaction.contract.address_normalized,
                transaction_data="",
            )
        return PreparedAuditorAssignment(
            status=_status_for_open_attempt(open_attempt),
            attempt=open_attempt,
            chain_id=network.chain_id,
            owner_address=owner,
            contract_address=registration.transaction.contract.address_normalized,
            transaction_data=open_attempt.prepared_data,
        )

    context, current_owner, current_auditor = _load_chain_assignment_state(
        unit,
        registration,
    )
    if current_owner != normalize_wallet_address(owner_address):
        raise ValidationError(_("Conecte a carteira dona do contrato."))
    if current_auditor == target_address:
        return PreparedAuditorAssignment(
            status="already_assigned",
            attempt=None,
            chain_id=network.chain_id,
            owner_address=current_owner,
            contract_address=registration.transaction.contract.address_normalized,
            transaction_data="",
        )

    contract = context.registry
    _check_contract_accepts_assignment(
        contract=contract,
        unit_id=int(unit.chain_unit_id or 0),
        target=target_address,
        owner=current_owner,
        block_number=context.block_number,
    )
    prepared_data = _encode_assignment_call(
        contract,
        int(unit.chain_unit_id or 0),
        target_address,
    )

    transaction_record = BlockchainTransaction(
        company_id=company_id,
        network=network,
        contract=registration.transaction.contract,
        operation_type=UNIT_AUDITOR_ASSIGNMENT_OPERATION_TYPE,
        sender_address=current_owner,
        status=BlockchainTransaction.Status.PREPARED,
    )
    try:
        with db_transaction.atomic():
            Unit.objects.select_for_update().get(
                pk=unit.pk,
                company_id=company_id,
                active=True,
                company__active=True,
            )
            if UnitAuditorAssignmentAttempt.objects.filter(
                registration_attempt=registration,
                is_open=True,
            ).exists():
                raise ValidationError(
                    _("Já existe uma designação aberta. Atualize a página e confira a situação.")
                )

            transaction_record.save()
            attempt = UnitAuditorAssignmentAttempt.objects.create(
                unit=unit,
                registration_attempt=registration,
                membership=membership,
                user_wallet=user_wallet,
                requested_by=admin_membership.user,
                transaction=transaction_record,
                chain_unit_id=int(unit.chain_unit_id or 0),
                auditor_address=target_address,
                previous_auditor_address=current_auditor,
                prepared_data=prepared_data,
            )
    except Unit.DoesNotExist as error:
        raise ValidationError(
            _("A empresa ou unidade foi desativada. Atualize a página.")
        ) from error
    except IntegrityError as error:
        raise ValidationError(
            _("Já existe uma designação aberta. Atualize a página e confira a situação.")
        ) from error

    return PreparedAuditorAssignment(
        status="ready",
        attempt=attempt,
        chain_id=network.chain_id,
        owner_address=current_owner,
        contract_address=registration.transaction.contract.address_normalized,
        transaction_data=prepared_data,
    )


def mark_auditor_assignment_submission_started(
    attempt_id: int,
) -> UnitAuditorAssignmentAttempt:
    """Record that the browser is about to ask the owner to send the call."""

    try:
        with db_transaction.atomic():
            attempt = UnitAuditorAssignmentAttempt.objects.select_for_update().select_related(
                "unit__company",
                "membership__user",
                "user_wallet__wallet",
                "transaction",
            ).get(pk=attempt_id)
            transaction_record = BlockchainTransaction.objects.select_for_update().get(
                pk=attempt.transaction_id
            )
            if not attempt.is_open or attempt.needs_review:
                raise ValidationError(_("Esta designação não pode ser enviada neste estado."))

            if transaction_record.status == BlockchainTransaction.Status.SUBMITTED:
                return attempt

            if transaction_record.status != BlockchainTransaction.Status.PREPARED:
                raise ValidationError(_("Esta designação não pode ser enviada novamente."))

            if (
                not attempt.unit.active
                or not attempt.unit.company.active
                or not transaction_record.network.active
                or not transaction_record.contract.active
            ):
                raise ValidationError(_("A empresa, unidade e rede precisam estar ativas."))
            _get_eligible_candidate(
                unit=attempt.unit,
                membership_id=attempt.membership_id,
                user_wallet_id=attempt.user_wallet_id,
            )
            if attempt.submission_started_at is None:
                attempt.submission_started_at = timezone.now()
                attempt.save(update_fields=("submission_started_at", "updated_at"))
            return attempt

    except UnitAuditorAssignmentAttempt.DoesNotExist as error:
        raise ValidationError(_("Tentativa de designação não encontrada.")) from error


def reject_auditor_assignment_attempt(
    attempt_id: int,
) -> UnitAuditorAssignmentAttempt:
    """Close an attempt only when the wallet explicitly rejects it."""

    try:
        attempt = UnitAuditorAssignmentAttempt.objects.select_related("transaction").get(
            pk=attempt_id
        )
    except UnitAuditorAssignmentAttempt.DoesNotExist as error:
        raise ValidationError(_("Tentativa de designação não encontrada.")) from error
    if not attempt.is_open or attempt.submission_started_at is None:
        raise ValidationError(_("Esta designação não está aguardando a carteira."))
    if attempt.transaction.status != BlockchainTransaction.Status.PREPARED:
        raise ValidationError(_("Uma transação enviada não pode ser marcada como recusada."))
    fail_transaction(attempt.transaction, _("A carteira dona recusou a designação."))
    attempt.refresh_from_db()
    return attempt


def register_auditor_assignment_transaction_hash(
    *,
    attempt_id: int,
    transaction_hash: str,
) -> BlockchainTransaction | None:
    """Persist and verify the same hash until the RPC can return its transaction."""

    canonical_hash = normalize_transaction_hash(transaction_hash)
    if not is_valid_transaction_hash(canonical_hash):
        raise ValidationError(_("A hash informada pela carteira é inválida."))
    try:
        with db_transaction.atomic():
            attempt = UnitAuditorAssignmentAttempt.objects.select_for_update().select_related(
                "transaction__network",
                "transaction__contract",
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
                raise ValidationError(_("Esta designação não está aguardando uma hash."))
    except UnitAuditorAssignmentAttempt.DoesNotExist as error:
        raise ValidationError(_("Tentativa de designação não encontrada.")) from error

    try:
        web3 = connect_to_rpc(transaction_record.network)
        chain_transaction = web3.eth.get_transaction(canonical_hash)
    except TransactionNotFound:
        return None
    except Web3Exception as error:
        raise ConnectionError(_("Não foi possível consultar a transação na BNB.")) from error

    if normalize_transaction_hash(Web3.to_hex(chain_transaction["hash"])) != canonical_hash:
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
        raise ValidationError(_("A designação não pode transferir saldo nativo."))

    raw_data = chain_transaction.get("input", chain_transaction.get("data"))
    if isinstance(raw_data, (bytes, bytearray)):
        actual_data = Web3.to_hex(raw_data).lower()

    elif isinstance(raw_data, str):
        actual_data = raw_data.lower()

    else:
        raise ValidationError(_("A rede retornou dados de chamada inválidos."))

    if actual_data != attempt.prepared_data:
        raise ValidationError(_("A chamada enviada difere dos dados preparados."))

    return submit_transaction(transaction_record, canonical_hash)


def handle_unit_auditor_set_event(
    transaction_record: BlockchainTransaction,
    event: DecodedContractEvent,
) -> None:
    """Require the emitted auditor assignment to match its saved request."""

    if event.event_name != "UnitAuditorSet":
        return
    try:
        attempt = UnitAuditorAssignmentAttempt.objects.select_related(
            "unit",
            "registration_attempt__transaction__contract",
            "transaction__contract",
        ).get(transaction_id=transaction_record.pk)
        event_unit_id = int(event.args["unitId"])
        previous = normalize_wallet_address(str(event.args["auditorPrevious"]))
        target = normalize_wallet_address(str(event.args["newAuditor"]))
        sender = normalize_wallet_address(str(event.args["setBy"]))
    except (
        UnitAuditorAssignmentAttempt.DoesNotExist,
        KeyError,
        TypeError,
        ValueError,
    ) as error:
        raise RequiredContractEventMissing(
            _("O evento de designação está incompleto ou sem tentativa correspondente.")
        ) from error

    event_contract = event.contract_instance
    if (
        event_unit_id != attempt.chain_unit_id
        or event_unit_id != attempt.unit.chain_unit_id
        or previous != attempt.previous_auditor_address
        or target != attempt.auditor_address
        or sender != transaction_record.sender_address
        or transaction_record.contract_id != attempt.registration_attempt.transaction.contract_id
        or event_contract is None
        or event_contract.pk != transaction_record.contract_id
        or event.transaction_hash != transaction_record.transaction_hash
    ):
        raise RequiredContractEventMissing(
            _("O evento confirmado não corresponde à designação preparada.")
        )


def confirm_unit_auditor_assignment(
    attempt_id: int,
) -> AuditorAssignmentConfirmation:
    """Check the receipt and require the matching UnitAuditorSet event."""

    try:
        attempt = UnitAuditorAssignmentAttempt.objects.select_related(
            "transaction__network",
            "transaction__contract",
        ).get(pk=attempt_id)
    except UnitAuditorAssignmentAttempt.DoesNotExist as error:
        raise ValidationError(_("Tentativa de designação não encontrada.")) from error

    transaction_record = attempt.transaction
    if attempt.needs_review or transaction_record.status == BlockchainTransaction.Status.REORGED:
        return AuditorAssignmentConfirmation("needs_review", attempt, transaction_record)

    if transaction_record.status == BlockchainTransaction.Status.FAILED:
        return AuditorAssignmentConfirmation("failed", attempt, transaction_record)

    if transaction_record.status not in {
        BlockchainTransaction.Status.SUBMITTED,
        BlockchainTransaction.Status.CONFIRMED,
    }:
        raise ValidationError(_("Esta transação ainda não foi enviada pela carteira."))

    try:
        checked = confirm_transaction_from_chain(
            transaction_record.pk,
            event_handler=handle_unit_auditor_set_event,
            required_event_names=("UnitAuditorSet",),
        )

    except RequiredContractEventMissing as error:
        attempt.needs_review = True
        attempt.review_reason = _(
            "A transação foi incluída, mas o evento não corresponde à designação preparada."
        )
        attempt.save(update_fields=("needs_review", "review_reason", "updated_at"))
        attempt.refresh_from_db()
        return AuditorAssignmentConfirmation("needs_review", attempt, transaction_record)

    if checked is None:
        attempt.refresh_from_db()
        return AuditorAssignmentConfirmation("pending", attempt, attempt.transaction)

    attempt.refresh_from_db()
    status: ConfirmationStatus = (
        "confirmed"
        if checked.status == BlockchainTransaction.Status.CONFIRMED
        else "failed"
    )

    return AuditorAssignmentConfirmation(status, attempt, checked)


def current_auditor_name(unit: Unit, wallet_address: str) -> str:
    """Resolve a current chain wallet to a team member without showing raw data."""

    normalized_address = normalize_wallet_address(wallet_address)
    if not normalized_address or normalized_address == ZERO_ADDRESS:
        return ""
    link = (
        UserWallet.objects.filter(
            wallet__address_normalized=normalized_address,
            user__company_memberships__company_id=unit.company_id,
        )
        .select_related("user", "user__profile")
        .order_by("user__username")
        .first()
    )
    if link is None:
        return _("Auditor externo")
    return link.user.profile.full_name or link.user.get_username()


def get_assignment_history(
    unit: Unit,
) -> tuple[UnitRegistrationAttempt | None, QuerySet[UnitAuditorAssignmentAttempt]]:
    """Return attempts tied only to the deployment that currently identifies the unit."""

    try:
        registration = _get_confirmed_registration(unit)

    except ValidationError:
        return None, UnitAuditorAssignmentAttempt.objects.none()

    attempts = (
        UnitAuditorAssignmentAttempt.objects.filter(
            unit=unit,
            registration_attempt=registration,
        )
        .select_related(
            "membership__user",
            "membership__user__profile",
            "user_wallet__wallet",
            "transaction__network",
        )
        .order_by("-created_at", "-pk")
    )
    return registration, attempts
