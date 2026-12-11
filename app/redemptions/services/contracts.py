"""Validate live SojaCoin and UnitRegistry contract state before redemption transactions."""

from __future__ import annotations

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _
from web3 import Web3
from web3.contract import Contract

from blockchain.models import ContractInstance, Network
from blockchain.services.contracts import bind_contract_to_web3
from blockchain.services.rpc import connect_to_rpc
from utils.identifiers import is_valid_wallet_address, normalize_wallet_address

from ..models import Redemption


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
