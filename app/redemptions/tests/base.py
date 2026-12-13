"""Shared fixtures, wallet constants, and mock helpers for redemption tests."""

from __future__ import annotations

from unittest.mock import MagicMock

from django.contrib.auth import get_user_model
from django.utils import timezone
from eth_account import Account
from web3 import Web3

from accounts.models import UserWallet, Wallet
from blockchain.models import ContractInstance, Network
from blockchain.services.contracts import load_contract_abi
from companies.models import Company, CompanyMembership, MembershipRole, Unit, UnitAccess
from participants.models import Participant

from ..models import Redemption


PARTICIPANT_WALLET = Account.from_key("0x" + "01" * 32)
AUTHORIZER_WALLET = Account.from_key("0x" + "02" * 32)
COMPLETER_WALLET = Account.from_key("0x" + "03" * 32)
SAMPLE_NFE_KEY = "35260411222333000181550010000001231000001234"
SAMPLE_NFE_HASH = Web3.to_hex(Web3.keccak(text=SAMPLE_NFE_KEY)).lower()
SAMPLE_PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"


class RedemptionStageThreeMixin:
    """Shared warehouse, wallet, and requested-redemption fixture setup."""

    def setUp(self) -> None:
        self.user_model = get_user_model()
        self.admin_user = self.user_model.objects.create_user(
            username="admin_s3",
            email="admin_s3@example.com",
            password="StrongPassword123!",
        )
        self.authorizer_user = self.user_model.objects.create_user(
            username="auth_user",
            email="auth_user@example.com",
            password="StrongPassword123!",
        )
        self.completer_user = self.user_model.objects.create_user(
            username="comp_user",
            email="comp_user@example.com",
            password="StrongPassword123!",
        )
        self.company = Company.objects.create(
            legal_name="Armazém Etapa 3 LTDA",
            trade_name="Armazém Etapa 3",
            cnpj="12345678000188",
            active=True,
        )
        self.unit = Unit.objects.create(
            company=self.company,
            name="Filial Norte",
            code="NORTE",
            cnpj="12345678000188",
            chain_unit_id=1,
            active=True,
        )

        # Admin membership
        CompanyMembership.objects.create(
            company=self.company,
            user=self.admin_user,
            active=True,
        )

        # Authorizer membership + unit access + verified wallet
        auth_member = CompanyMembership.objects.create(
            company=self.company,
            user=self.authorizer_user,
            active=True,
        )
        MembershipRole.objects.create(
            membership=auth_member,
            role=MembershipRole.Role.WITHDRAWAL_AUTHORIZER,
            granted_by=self.admin_user,
            active=True,
        )
        UnitAccess.objects.create(
            membership=auth_member,
            unit=self.unit,
            can_authorize_withdrawal=True,
            active=True,
        )
        self.auth_wallet = Wallet.objects.create(
            address=AUTHORIZER_WALLET.address,
            label="Autorizadora",
            active=True,
        )
        UserWallet.objects.create(
            user=self.authorizer_user,
            wallet=self.auth_wallet,
            verification_status=UserWallet.VerificationStatus.VERIFIED,
            verified_at=timezone.now(),
        )

        # Completer membership + unit access + verified wallet
        comp_member = CompanyMembership.objects.create(
            company=self.company,
            user=self.completer_user,
            active=True,
        )
        MembershipRole.objects.create(
            membership=comp_member,
            role=MembershipRole.Role.WITHDRAWAL_COMPLETER,
            granted_by=self.admin_user,
            active=True,
        )
        UnitAccess.objects.create(
            membership=comp_member,
            unit=self.unit,
            can_complete_withdrawal=True,
            active=True,
        )
        self.comp_wallet = Wallet.objects.create(
            address=COMPLETER_WALLET.address,
            label="Concluinte",
            active=True,
        )
        UserWallet.objects.create(
            user=self.completer_user,
            wallet=self.comp_wallet,
            verification_status=UserWallet.VerificationStatus.VERIFIED,
            verified_at=timezone.now(),
        )

        self.network = Network.objects.create(
            name="Anvil Local S3",
            chain_id=31337,
            rpc_url="http://127.0.0.1:8545",
            active=True,
        )
        self.soja_coin = ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=ContractInstance.Kind.SOJA_COIN,
            address="0x1111111111111111111111111111111111111111",
            version="1.0.0",
            active=True,
        )
        self.unit_registry = ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=ContractInstance.Kind.UNIT_REGISTRY,
            address="0x2222222222222222222222222222222222222222",
            version="1.0.0",
            active=True,
        )
        self.participant = Participant.objects.create(
            company=self.company,
            name="Fazenda Etapa 3",
            wallet_address=PARTICIPANT_WALLET.address,
            email="etapa3@fazenda.test",
            created_by=self.admin_user,
        )
        self.redemption = Redemption.objects.create(
            company=self.company,
            unit=self.unit,
            participant=self.participant,
            created_by=self.admin_user,
            kind=Redemption.Kind.PHYSICAL_WITHDRAWAL,
            origin=Redemption.Origin.WAREHOUSE_ERP,
            status=Redemption.Status.REQUESTED,
            network=self.network,
            soja_coin=self.soja_coin,
            unit_registry=self.unit_registry,
            chain_redemption_id=42,
            unit_chain_id=1,
            holder_address=PARTICIPANT_WALLET.address.lower(),
            requested_amount_sjc=2_000_000,
            token_decimals=6,
            requested_at=timezone.now(),
        )

    def _mock_authorize_chain(
        self,
        *,
        status_code: int = 1,
        authorized_in: int = 0,
    ) -> tuple[str, str, MagicMock, MagicMock, MagicMock]:
        real_w3 = Web3()
        real_soja = real_w3.eth.contract(
            address=Web3.to_checksum_address(self.soja_coin.address),
            abi=load_contract_abi(ContractInstance.Kind.SOJA_COIN),
        )
        expected_calldata = (
            real_soja.functions.authorizeWithdrawal(self.redemption.chain_redemption_id)
            ._encode_transaction_data()
            .lower()
        )
        tx_hash = "0x" + "ab" * 32

        soja_mock = MagicMock()
        soja_mock.functions.paused.return_value.call.return_value = False
        soja_mock.functions.unitRegistry.return_value.call.return_value = self.unit_registry.address_normalized
        soja_mock.functions.AUDIT_PERIOD.return_value.call.return_value = 30 * 24 * 60 * 60
        soja_mock.functions.sacksInWithdrawal.return_value.call.return_value = 0
        soja_mock.functions.issuanceCapSJC.return_value.call.return_value = 10_000_000
        soja_mock.functions.redemptions.return_value.call.return_value = (
            Web3.to_checksum_address(PARTICIPANT_WALLET.address),
            Web3.to_checksum_address(AUTHORIZER_WALLET.address)
            if status_code >= 2
            else "0x0000000000000000000000000000000000000000",
            self.redemption.requested_amount_sjc,
            self.redemption.unit_chain_id,
            status_code,
            authorized_in,
        )
        soja_mock.functions.authorizeWithdrawal.return_value._encode_transaction_data.return_value = expected_calldata

        reg_mock = MagicMock()
        reg_mock.functions.lastAuditAt.return_value.call.return_value = 1_700_000_000
        reg_mock.functions.PERMISSION_AUTHORIZE_WITHDRAWAL.return_value.call.return_value = 4
        reg_mock.functions.hasPermissionForUnit.return_value.call.return_value = True
        reg_mock.functions.availableInventoryMg.return_value.call.return_value = 200_000_000

        w3_mock = MagicMock()
        w3_mock.eth.get_block.return_value = {
            "timestamp": 1_700_001_000,
            "hash": bytes.fromhex("ee" * 32),
        }
        w3_mock.eth.block_number = 50
        w3_mock.eth.get_transaction.return_value = {
            "from": Web3.to_checksum_address(AUTHORIZER_WALLET.address),
            "to": Web3.to_checksum_address(self.soja_coin.address),
            "input": expected_calldata,
        }
        w3_mock.eth.get_transaction_receipt.return_value = {
            "status": 1,
            "blockNumber": 48,
            "blockHash": bytes.fromhex("ee" * 32),
            "transactionHash": bytes.fromhex(tx_hash[2:]),
        }
        return expected_calldata, tx_hash, w3_mock, soja_mock, reg_mock

    def mock_cancel_chain(
        self,
        *,
        method_name: str,
        sender_address: str,
        status_code: int,
        has_permission: bool = True,
        tx_status: int = 1,
        authorized_by: str = "0x0000000000000000000000000000000000000000",
        authorized_in: int = 0,
        tx_hash: str = "0x" + "ef" * 32,
        block_number: int = 60,
        receipt_block_number: int = 58,
        block_timestamp: int = 1_700_001_500,
        block_hash_hex: str = "dd" * 32,
    ) -> tuple[str, str, MagicMock, MagicMock, MagicMock]:
        """Build mocked Web3, SojaCoin, and UnitRegistry objects for cancellation flows."""
        real_w3 = Web3()
        real_soja = real_w3.eth.contract(
            address=Web3.to_checksum_address(self.soja_coin.address),
            abi=load_contract_abi(ContractInstance.Kind.SOJA_COIN),
        )
        contract_fn = getattr(real_soja.functions, method_name)
        expected_calldata = (
            contract_fn(self.redemption.chain_redemption_id)
            ._encode_transaction_data()
            .lower()
        )

        soja_mock = MagicMock()
        soja_mock.functions.unitRegistry.return_value.call.return_value = self.unit_registry.address_normalized
        soja_mock.functions.redemptions.return_value.call.return_value = (
            Web3.to_checksum_address(PARTICIPANT_WALLET.address),
            authorized_by,
            self.redemption.requested_amount_sjc,
            self.redemption.unit_chain_id,
            status_code,
            authorized_in,
        )
        getattr(soja_mock.functions, method_name).return_value._encode_transaction_data.return_value = (
            expected_calldata
        )

        reg_mock = MagicMock()
        reg_mock.functions.PERMISSION_AUTHORIZE_WITHDRAWAL.return_value.call.return_value = 4
        reg_mock.functions.hasPermissionForUnit.return_value.call.return_value = has_permission

        w3_mock = MagicMock()
        w3_mock.eth.get_block.return_value = {
            "timestamp": block_timestamp,
            "hash": bytes.fromhex(block_hash_hex),
        }
        w3_mock.eth.block_number = block_number
        w3_mock.eth.get_transaction.return_value = {
            "from": Web3.to_checksum_address(sender_address),
            "to": Web3.to_checksum_address(self.soja_coin.address),
            "input": expected_calldata,
        }
        w3_mock.eth.get_transaction_receipt.return_value = {
            "status": tx_status,
            "blockNumber": receipt_block_number,
            "blockHash": bytes.fromhex(block_hash_hex),
            "transactionHash": bytes.fromhex(tx_hash[2:]),
        }
        return expected_calldata, tx_hash, w3_mock, soja_mock, reg_mock
