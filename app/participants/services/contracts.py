"""Find and validate SojaCoin deployments used for participant registration."""

from __future__ import annotations

from django.core.exceptions import ValidationError
from web3 import Web3
from web3.contract import Contract

from blockchain.models import ContractInstance, Network
from blockchain.services.contracts import bind_contract_to_web3
from companies.models import Company

from ..models import ParticipantTerms


def get_participant_soja_coin_networks(company_id: int) -> list[Network]:
    """List active networks with an active SojaCoin belonging to one company."""

    return list(
        Network.objects.filter(
            active=True,
            contract_instances__company_id=company_id,
            contract_instances__kind=ContractInstance.Kind.SOJA_COIN,
            contract_instances__active=True,
        )
        .distinct()
        .order_by("name", "pk")
    )


def _get_company_contract(
    *, company_id: int, network_id: int
) -> tuple[Company, Network, ContractInstance]:
    """Load the active company, network and SojaCoin as one validated set."""

    try:
        company = Company.objects.get(pk=company_id, active=True)
        network = Network.objects.get(pk=network_id, active=True)
        contract = ContractInstance.objects.get(
            company=company,
            network=network,
            kind=ContractInstance.Kind.SOJA_COIN,
            active=True,
        )
    except (Company.DoesNotExist, Network.DoesNotExist, ContractInstance.DoesNotExist) as error:
        raise ValidationError(
            "Não encontrei uma SojaCoin ativa da empresa na rede escolhida."
        ) from error
    except ContractInstance.MultipleObjectsReturned as error:
        raise ValidationError(
            "Há mais de uma SojaCoin ativa para esta empresa e rede. Peça uma conferência."
        ) from error
    return company, network, contract


def _get_contract(web3: Web3, deployment: ContractInstance) -> Contract:
    """Bind the saved SojaCoin ABI and reject an address without deployed code."""

    checksum_address = Web3.to_checksum_address(deployment.address_normalized)
    if not web3.eth.get_code(checksum_address):
        raise ValidationError("Não há código SojaCoin no endereço cadastrado nesta rede.")
    return bind_contract_to_web3(web3, deployment)


def _verify_terms_contract(
    terms: ParticipantTerms,
    contract: ContractInstance,
    network: Network,
) -> None:
    """Ensure a terms version never moves to a different chain deployment."""

    if terms.network_id and terms.network_id != network.pk:
        raise ValidationError("Este termo já foi ligado a outra rede.")
    if terms.contract_id and terms.contract_id != contract.pk:
        raise ValidationError("A SojaCoin mudou desde a criação desta proposta.")


def _ensure_wallet_chain(network: Network, wallet_chain_id: int) -> None:
    """Reject wallet requests from a chain other than the saved deployment."""

    if isinstance(wallet_chain_id, bool) or wallet_chain_id != network.chain_id:
        raise ValidationError(
            f"A carteira está em outra rede. Selecione {network.name} (ID {network.chain_id})."
        )
