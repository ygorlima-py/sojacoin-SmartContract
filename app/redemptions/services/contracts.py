"""Validate live SojaCoin and UnitRegistry contract state before redemption transactions."""

from __future__ import annotations

from decimal import Decimal

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils.translation import gettext as _
from web3 import Web3
from web3.contract import Contract

from accounts.models import UserWallet
from accounts.rules.wallet_access import require_verified_wallet
from blockchain.models import ContractInstance, Network
from blockchain.services.contracts import bind_contract_to_web3
from blockchain.services.rpc import connect_to_rpc
from utils.identifiers import is_valid_wallet_address, normalize_wallet_address

from ..models import MG_PER_KG, Redemption


def ensure_wallet_chain(network: Network, wallet_chain_id: int) -> None:
    """Reject wallet requests sent from a network different from the saved deployment."""

    if isinstance(wallet_chain_id, bool) or wallet_chain_id != network.chain_id:
        raise ValidationError(
            _("A carteira está conectada em outra rede. Selecione %(network)s (ID %(chain_id)s).")
            % {"network": network.name, "chain_id": network.chain_id}
        )


def require_expected_holder_wallet(redemption: Redemption, wallet_address: str) -> str:
    """Ensure the connected MetaMask account matches the expected redemption holder."""

    normalized = normalize_wallet_address(wallet_address)
    if not is_valid_wallet_address(normalized):
        raise ValidationError(_("Informe uma carteira MetaMask válida para continuar."))
    if normalized != redemption.holder_address:
        raise ValidationError(
            _("Conecte a carteira cadastrada do participante (%(expected)s) na MetaMask.")
            % {"expected": redemption.holder_address}
        )
    return normalized


def _bind_verified_contract(
    web3: Web3,
    instance: ContractInstance | None,
    *,
    expected_kind: str,
    missing_message: str,
) -> Contract:
    """Verify active deployment metadata and on-chain bytecode before binding ABI."""

    if instance is None or not instance.active or instance.kind != expected_kind:
        raise ValidationError(missing_message)

    checksum_address = Web3.to_checksum_address(instance.address_normalized)
    if not web3.eth.get_code(checksum_address):
        raise ValidationError(
            _("Não há código de contrato publicado no endereço %(address)s desta rede.")
            % {"address": instance.address_normalized}
        )
    return bind_contract_to_web3(web3, instance)


def bind_redemption_contracts(web3: Web3, redemption: Redemption) -> tuple[Contract, Contract]:
    """Bind the saved SojaCoin proxy and UnitRegistry contracts to the active RPC client."""

    if redemption.network is None or not redemption.network.active:
        raise ValidationError(_("A rede blockchain deste resgate não está ativa."))

    soja_coin = _bind_verified_contract(
        web3,
        redemption.soja_coin,
        expected_kind=ContractInstance.Kind.SOJA_COIN,
        missing_message=_("O contrato SojaCoin vinculado a este resgate não está ativo."),
    )
    unit_registry = _bind_verified_contract(
        web3,
        redemption.unit_registry,
        expected_kind=ContractInstance.Kind.UNIT_REGISTRY,
        missing_message=_("O contrato UnitRegistry vinculado a este resgate não está ativo."),
    )
    return soja_coin, unit_registry


def validate_live_redemption_request_state(redemption: Redemption) -> tuple[Web3, Contract, Contract]:
    """Check pre-flight on-chain conditions for requestRedemption before preparing calldata."""

    web3 = connect_to_rpc(redemption.network)
    soja_coin, unit_registry = bind_redemption_contracts(web3, redemption)

    if bool(soja_coin.functions.paused().call()):
        raise ValidationError(
            _("O contrato SojaCoin está pausado no momento e não aceita novas solicitações.")
        )

    configured_registry = normalize_wallet_address(str(soja_coin.functions.unitRegistry().call()))
    if configured_registry != redemption.unit_registry.address_normalized:
        raise ValidationError(
            _("O UnitRegistry configurado no contrato SojaCoin diverge do contrato salvo no resgate.")
        )

    holder_checksum = Web3.to_checksum_address(redemption.holder_address)
    if not bool(soja_coin.functions.participantRegistered(holder_checksum).call()):
        raise ValidationError(
            _("A carteira do participante ainda não está registrada no contrato SojaCoin.")
        )

    available_balance = int(soja_coin.functions.balanceOf(holder_checksum).call())
    if available_balance < redemption.requested_amount_sjc:
        scale = Decimal(10) ** redemption.token_decimals
        available_sjc = (Decimal(available_balance) / scale).quantize(Decimal("0.01"))
        required_sjc = redemption.requested_amount_decimal.quantize(Decimal("0.01"))
        raise ValidationError(
            _(
                "Saldo disponível em SJC insuficiente na carteira para solicitar este resgate "
                "(disponível: %(available)s SJC, necessário: %(required)s SJC)."
            )
            % {
                "available": available_sjc,
                "required": required_sjc,
            }
        )

    available_inventory_mg = int(
        unit_registry.functions.availableInventoryMg(redemption.unit_chain_id).call()
    )
    if available_inventory_mg < redemption.requested_mass_mg:
        raise ValidationError(
            _("A unidade selecionada não possui lastro físico disponível suficiente no contrato.")
        )

    return web3, soja_coin, unit_registry


def require_verified_operator_wallet(
    user: AbstractBaseUser,
    wallet_address: str,
) -> str:
    """Ensure the connected MetaMask account is an active, verified wallet owned by user."""

    normalized = normalize_wallet_address(wallet_address)
    if not is_valid_wallet_address(normalized):
        raise ValidationError(_("Informe uma carteira MetaMask válida para continuar."))

    user_wallet = (
        UserWallet.objects.select_related("user", "wallet")
        .filter(
            user=user,
            wallet__address_normalized=normalized,
            verification_status=UserWallet.VerificationStatus.VERIFIED,
            wallet__active=True,
        )
        .first()
    )
    if user_wallet is None:
        raise PermissionDenied(
            _("Conecte uma carteira verificada no seu perfil para assinar esta operação.")
        )
    require_verified_wallet(user_wallet)
    return normalized


def _bind_and_verify_chain_redemption(
    redemption: Redemption,
    *,
    expected_chain_status: int,
    status_error_message: str,
) -> tuple[Web3, Contract, Contract, tuple[Any, ...]]:
    """Bind contracts, verify registry alignment and read the on-chain redemption struct."""

    if redemption.chain_redemption_id is None:
        raise ValidationError(
            _("Este resgate ainda não possui identificador confirmado na blockchain.")
        )

    web3 = connect_to_rpc(redemption.network)
    soja_coin, unit_registry = bind_redemption_contracts(web3, redemption)
    configured_registry = normalize_wallet_address(str(soja_coin.functions.unitRegistry().call()))
    if configured_registry != redemption.unit_registry.address_normalized:
        raise ValidationError(
            _("O UnitRegistry configurado no contrato SojaCoin diverge do contrato salvo no resgate.")
        )

    on_chain = soja_coin.functions.redemptions(redemption.chain_redemption_id).call()
    if int(on_chain[4]) != expected_chain_status:
        raise ValidationError(status_error_message)
    return web3, soja_coin, unit_registry, tuple(on_chain)


def validate_live_withdrawal_authorization_state(
    redemption: Redemption,
    *,
    sender_address: str,
) -> tuple[Web3, Contract, Contract]:
    """Check pre-flight on-chain conditions for authorizeWithdrawal(redemptionId)."""

    web3, soja_coin, unit_registry, _on_chain = _bind_and_verify_chain_redemption(
        redemption,
        expected_chain_status=1,
        status_error_message=_("O resgate não está com status solicitado na blockchain."),
    )
    if bool(soja_coin.functions.paused().call()):
        raise ValidationError(
            _("O contrato SojaCoin está pausado no momento e não aceita autorizações.")
        )

    last_audit_at = int(unit_registry.functions.lastAuditAt().call())
    audit_period = int(soja_coin.functions.AUDIT_PERIOD().call())
    latest_block = web3.eth.get_block("latest")
    block_timestamp = int(latest_block.get("timestamp", 0))
    if last_audit_at == 0 or block_timestamp > last_audit_at + audit_period:
        raise ValidationError(
            _("A auditoria das unidades precisa estar vigente para autorizar a retirada.")
        )

    sender_checksum = Web3.to_checksum_address(sender_address)
    auth_bit = int(unit_registry.functions.PERMISSION_AUTHORIZE_WITHDRAWAL().call())
    if not bool(
        unit_registry.functions.hasPermissionForUnit(
            redemption.unit_chain_id,
            sender_checksum,
            auth_bit,
        ).call()
    ):
        raise PermissionDenied(
            _("A carteira conectada não possui permissão on-chain para autorizar retiradas nesta unidade.")
        )

    sacks_in_withdrawal = int(soja_coin.functions.sacksInWithdrawal().call())
    issuance_cap_sjc = int(soja_coin.functions.issuanceCapSJC().call())
    if sacks_in_withdrawal + redemption.requested_amount_sjc > issuance_cap_sjc:
        raise ValidationError(
            _("O limite global de lastro disponível no SojaCoin não comporta esta autorização.")
        )

    available_inventory_mg = int(
        unit_registry.functions.availableInventoryMg(redemption.unit_chain_id).call()
    )
    if available_inventory_mg < redemption.requested_mass_mg:
        raise ValidationError(
            _("A unidade não possui lastro físico disponível suficiente para reservar esta retirada.")
        )

    return web3, soja_coin, unit_registry


def _validate_delivered_weight_against_unit_inventory(
    redemption: Redemption,
    unit_registry: Contract,
    delivered_weight_kg: int,
) -> None:
    """Ensure delivered mass fits within the authorized request and unit physical inventory."""

    delivered_mass_mg = delivered_weight_kg * MG_PER_KG
    if delivered_mass_mg < 1 or delivered_mass_mg > redemption.requested_mass_mg:
        raise ValidationError(
            _("O peso entregue não pode ultrapassar a massa autorizada para este resgate.")
        )

    unit_state = unit_registry.functions.units(redemption.unit_chain_id).call()
    registered_inventory_mg = int(unit_state[3])
    if registered_inventory_mg < delivered_mass_mg:
        raise ValidationError(
            _("O estoque físico registrado na unidade é insuficiente para baixar o peso informado.")
        )


def validate_live_withdrawal_completion_state(
    redemption: Redemption,
    *,
    sender_address: str,
    delivered_weight_kg: int,
) -> tuple[Web3, Contract, Contract]:
    """Check pre-flight on-chain conditions for completeWithdrawal(redemptionId, kg, hash)."""

    web3, soja_coin, unit_registry, on_chain = _bind_and_verify_chain_redemption(
        redemption,
        expected_chain_status=2,
        status_error_message=_("O resgate não está autorizado para conclusão na blockchain."),
    )
    chain_authorized_by = normalize_wallet_address(str(on_chain[1]))
    if sender_address == chain_authorized_by or sender_address == redemption.authorized_by_address:
        raise PermissionDenied(
            _("A carteira que autorizou a retirada não pode concluir a entrega e a queima dos tokens.")
        )

    sender_checksum = Web3.to_checksum_address(sender_address)
    complete_bit = int(unit_registry.functions.PERMISSION_COMPLETE_WITHDRAWAL().call())
    if not bool(
        unit_registry.functions.hasPermissionForUnit(
            redemption.unit_chain_id,
            sender_checksum,
            complete_bit,
        ).call()
    ):
        raise PermissionDenied(
            _("A carteira conectada não possui permissão on-chain para concluir retiradas nesta unidade.")
        )

    _validate_delivered_weight_against_unit_inventory(redemption, unit_registry, delivered_weight_kg)

    return web3, soja_coin, unit_registry


def validate_live_redemption_request_cancellation_state(
    redemption: Redemption,
    *,
    sender_address: str,
) -> tuple[Web3, Contract, Contract]:
    """Check pre-flight on-chain conditions for cancelRequest(redemptionId)."""

    web3, soja_coin, unit_registry, _on_chain = _bind_and_verify_chain_redemption(
        redemption,
        expected_chain_status=1,
        status_error_message=_("O resgate não está com status solicitado na blockchain."),
    )
    sender_normalized = normalize_wallet_address(sender_address)
    if sender_normalized != redemption.holder_address:
        sender_checksum = Web3.to_checksum_address(sender_normalized)
        auth_bit = int(unit_registry.functions.PERMISSION_AUTHORIZE_WITHDRAWAL().call())
        if not bool(
            unit_registry.functions.hasPermissionForUnit(
                redemption.unit_chain_id,
                sender_checksum,
                auth_bit,
            ).call()
        ):
            raise PermissionDenied(
                _(
                    "A carteira conectada não possui permissão on-chain para cancelar "
                    "solicitações nesta unidade."
                )
            )

    return web3, soja_coin, unit_registry


def validate_live_authorized_withdrawal_cancellation_state(
    redemption: Redemption,
    *,
    sender_address: str,
) -> tuple[Web3, Contract, Contract]:
    """Check pre-flight on-chain conditions for cancelAuthorizedWithdrawal(redemptionId)."""

    web3, soja_coin, unit_registry, _on_chain = _bind_and_verify_chain_redemption(
        redemption,
        expected_chain_status=2,
        status_error_message=_("O resgate não está com status autorizado na blockchain."),
    )
    sender_checksum = Web3.to_checksum_address(normalize_wallet_address(sender_address))
    auth_bit = int(unit_registry.functions.PERMISSION_AUTHORIZE_WITHDRAWAL().call())
    if not bool(
        unit_registry.functions.hasPermissionForUnit(
            redemption.unit_chain_id,
            sender_checksum,
            auth_bit,
        ).call()
    ):
        raise PermissionDenied(
            _(
                "A carteira conectada não possui permissão on-chain para cancelar "
                "retiradas autorizadas nesta unidade."
            )
        )

    return web3, soja_coin, unit_registry


def validate_live_arbitration_state(
    redemption: Redemption,
    *,
    sender_address: str,
    soybeans_was_delivered: bool,
    delivered_weight_kg: int = 0,
) -> tuple[Web3, Contract, Contract]:
    """Check pre-flight on-chain conditions for resolveAsArbitrator(...)."""

    web3, soja_coin, unit_registry, on_chain = _bind_and_verify_chain_redemption(
        redemption,
        expected_chain_status=2,
        status_error_message=_("O resgate não está com status autorizado na blockchain."),
    )
    owner_address = normalize_wallet_address(str(soja_coin.functions.owner().call()))
    if normalize_wallet_address(sender_address) != owner_address:
        raise PermissionDenied(
            _("A carteira conectada não é a proprietária (owner) do contrato SojaCoin para arbitrar.")
        )

    withdrawal_period = int(soja_coin.functions.WITHDRAWAL_PERIOD().call())
    authorized_in = int(on_chain[5])
    latest_block = web3.eth.get_block("latest")
    block_timestamp = int(latest_block["timestamp"])
    if block_timestamp < authorized_in + withdrawal_period:
        raise ValidationError(
            _("O prazo de 7 dias para arbitragem ainda não venceu na blockchain.")
        )

    if soybeans_was_delivered:
        _validate_delivered_weight_against_unit_inventory(
            redemption,
            unit_registry,
            delivered_weight_kg,
        )

    return web3, soja_coin, unit_registry
