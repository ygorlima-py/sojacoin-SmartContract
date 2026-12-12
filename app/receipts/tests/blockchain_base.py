"""Shared blockchain mocks for receipt preparation and confirmation tests."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, patch

from blockchain.models import ContractInstance, Network
from receipts.services.preparation import prepare_receipt_call

from .base import OPERATOR_ADDRESS, ReceiptServiceTestCase


class ReceiptBlockchainServiceTestCase(ReceiptServiceTestCase):
    """Build a complete receipt and an in-memory network/contract context."""

    def setUp(self) -> None:
        """Create the saved blockchain dependencies and deterministic RPC doubles."""

        super().setUp()
        self.receipt = self.create_complete_receipt()
        self.network = Network.objects.create(
            name="Receipt test network",
            chain_id=31_337,
            rpc_url="http://127.0.0.1:8545",
        )
        self.soja_coin = ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=ContractInstance.Kind.SOJA_COIN,
            address="0x" + "77" * 20,
            version="receipt-test-v1",
        )
        self.registry = ContractInstance.objects.create(
            company=self.company,
            network=self.network,
            kind=ContractInstance.Kind.UNIT_REGISTRY,
            address="0x" + "88" * 20,
            version="receipt-test-v1",
        )
        self.soja_contract = Mock()
        self.soja_contract.functions.weighingTicketUsed.return_value.call.return_value = False
        encoded_call = Mock()
        encoded_call._encode_transaction_data.return_value = "0x12345678"
        self.soja_contract.functions.registerCompleteReceipt.return_value = encoded_call
        self.web3 = Mock()
        self.web3.eth.get_block.return_value = {"timestamp": 2_000_000_000}
        self.terms = SimpleNamespace(terms_hash="0x" + "33" * 32)
        self.valid_context = (
            self.soja_coin,
            self.registry,
            self.soja_contract,
            Mock(),
            self.terms,
            1,
            self.web3,
        )

    def prepare_receipt(self):
        """Prepare the configured receipt once while mocking only external chain validation."""

        with patch(
            "receipts.services.preparation._validate_call_context",
            return_value=self.valid_context,
        ):
            return prepare_receipt_call(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                network_id=self.network.pk,
                sender_address=OPERATOR_ADDRESS,
            )

    def patch_preparation_context(self, *, side_effect=None):
        """Patch the chain preflight for one test assertion scope."""

        return patch(
            "receipts.services.preparation._validate_call_context",
            return_value=self.valid_context,
            side_effect=side_effect,
        )
