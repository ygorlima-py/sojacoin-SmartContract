"""Redemption on-chain cancelAuthorizedWithdrawal tests."""

from __future__ import annotations

import hashlib
import json
import tempfile
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from eth_account import Account
from web3 import Web3
from web3.exceptions import TransactionNotFound

from accounts.models import UserWallet, Wallet
from blockchain.models import BlockchainTransaction, ContractInstance, Network
from blockchain.services import transaction_confirmation
from blockchain.services.contracts import load_contract_abi
from companies.models import Company, CompanyMembership, MembershipRole, Unit, UnitAccess
from participants.models import Participant, ParticipantTerms, ParticipantTermsDocument

from ..models import (
    MG_PER_SJC_UNIT,
    REDEMPTION_OPERATION_TYPE,
    WITHDRAWAL_PERIOD_SECONDS,
    Redemption,
    RedemptionAttempt,
    RedemptionParticipantLink,
    RedemptionReturnDocument,
)
from ..services import hash_link_token, request_email
from ..services.creation import (
    create_redemption_request,
    sjc_decimal_to_minimal_units,
)
from ..utils import session_token_key
from .base import (
    AUTHORIZER_WALLET,
    COMPLETER_WALLET,
    PARTICIPANT_WALLET,
    SAMPLE_NFE_HASH,
    SAMPLE_NFE_KEY,
    SAMPLE_PDF_BYTES,
    RedemptionStageThreeMixin,
)

User = get_user_model()

class RedemptionAuthorizedWithdrawalCancellationTests(RedemptionStageThreeMixin, TestCase):
    """Verify on-chain cancelAuthorizedWithdrawal backend preparation, confirmation, and guards."""

    def setUp(self) -> None:
        super().setUp()
        self.redemption.status = Redemption.Status.AUTHORIZATION_SUBMITTED
        self.redemption.save()
        self.redemption.status = Redemption.Status.AUTHORIZED
        self.redemption.authorized_by = self.authorizer_user
        self.redemption.authorized_by_address = AUTHORIZER_WALLET.address.lower()
        self.redemption.authorized_block_timestamp = 1_700_000_500
        self.redemption.authorized_at = timezone.now()
        self.redemption.save()

    def _mock_cancel_authorized_chain(
        self,
        *,
        sender_address: str,
        status_code: int = 2,
        has_permission: bool = True,
        tx_status: int = 1,
    ) -> tuple[str, str, MagicMock, MagicMock, MagicMock]:
        return self.mock_cancel_chain(
            method_name="cancelAuthorizedWithdrawal",
            sender_address=sender_address,
            status_code=status_code,
            has_permission=has_permission,
            tx_status=tx_status,
            authorized_by=Web3.to_checksum_address(AUTHORIZER_WALLET.address),
            authorized_in=1_700_000_500,
            tx_hash="0x" + "ab" * 32,
            block_number=65,
            receipt_block_number=63,
            block_timestamp=1_700_001_600,
            block_hash_hex="ee" * 32,
        )

    def test_operator_cancel_authorized_end_to_end_and_permissions(self) -> None:
        detail_url = reverse(
            "redemptions:detail",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )
        self.client.force_login(self.completer_user)
        completer_detail = self.client.get(detail_url)
        self.assertEqual(completer_detail.status_code, 200)
        self.assertNotContains(completer_detail, 'id="redemption-cancel-authorized-panel"')
        self.assertNotContains(completer_detail, 'id="cancel-authorized-modal"')

        self.client.force_login(self.authorizer_user)
        authorizer_detail = self.client.get(detail_url)
        self.assertEqual(authorizer_detail.status_code, 200)
        self.assertContains(authorizer_detail, 'id="redemption-cancel-authorized-panel"')
        self.assertContains(authorizer_detail, 'id="cancel-authorized-modal"')

        prepare_url = reverse(
            "redemptions:cancel_authorized_prepare",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )

        # Completer user cannot prepare cancelAuthorizedWithdrawal (403)
        self.client.force_login(self.completer_user)
        forbidden = self.client.post(
            prepare_url,
            data=json.dumps(
                {
                    "wallet_address": COMPLETER_WALLET.address,
                    "wallet_chain_id": self.network.chain_id,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(forbidden.status_code, 403)

        # Missing cancel_reason is rejected (400)
        self.client.force_login(self.authorizer_user)
        missing_reason = self.client.post(
            prepare_url,
            data=json.dumps(
                {
                    "wallet_address": AUTHORIZER_WALLET.address,
                    "wallet_chain_id": self.network.chain_id,
                    "cancel_reason": "   ",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(missing_reason.status_code, 400)

        # Authorizer without on-chain permission is rejected (403)
        self.client.force_login(self.authorizer_user)
        _d, _h, deny_w3, deny_soja, deny_reg = self._mock_cancel_authorized_chain(
            sender_address=AUTHORIZER_WALLET.address,
            has_permission=False,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=deny_w3),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(deny_soja, deny_reg),
            ),
        ):
            onchain_denied = self.client.post(
                prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": AUTHORIZER_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                        "cancel_reason": "Motivo de cancelamento informado",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(onchain_denied.status_code, 403)

        # Authorizer prepares, starts, submits hash, and confirms RedemptionCanceled
        expected_data, tx_hash, w3_mock, soja_mock, reg_mock = self._mock_cancel_authorized_chain(
            sender_address=AUTHORIZER_WALLET.address,
            status_code=2,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=w3_mock),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(soja_mock, reg_mock),
            ),
        ):
            prepared = self.client.post(
                prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": AUTHORIZER_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                        "cancel_reason": "Motivo de cancelamento informado",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(prepared.status_code, 200)
        payload = prepared.json()
        self.assertEqual(payload["data"], expected_data)
        attempt_id = payload["attempt_id"]

        started = self.client.post(
            reverse(
                "redemptions:operator_attempt_started",
                kwargs={
                    "company_id": self.company.pk,
                    "redemption_id": self.redemption.pk,
                    "attempt_id": attempt_id,
                    "action_kind": "cancel_authorized",
                },
            )
        )
        self.assertEqual(started.status_code, 200)
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.CANCEL_SUBMITTED)

        with patch("redemptions.services.attempts.connect_to_rpc", return_value=w3_mock):
            hashed = self.client.post(
                reverse(
                    "redemptions:operator_attempt_hash",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": attempt_id,
                        "action_kind": "cancel_authorized",
                    },
                ),
                data=json.dumps({"transaction_hash": tx_hash}),
                content_type="application/json",
            )
        self.assertEqual(hashed.status_code, 200)

        _d2, _h2, conf_w3, conf_soja, conf_reg = self._mock_cancel_authorized_chain(
            sender_address=AUTHORIZER_WALLET.address,
            status_code=4,
            tx_status=1,
        )
        cancel_event = transaction_confirmation.DecodedContractEvent(
            event_name="RedemptionCanceled",
            transaction_hash=tx_hash,
            log_index=0,
            block_number=63,
            block_hash="0x" + "ee" * 32,
            args={
                "redemptionId": self.redemption.chain_redemption_id,
                "unitId": self.redemption.unit_chain_id,
                "holder": Web3.to_checksum_address(PARTICIPANT_WALLET.address),
            },
            contract_instance=self.soja_coin,
        )
        with (
            patch("redemptions.services.confirmation.connect_to_rpc", return_value=conf_w3),
            patch(
                "redemptions.services.confirmation.bind_redemption_contracts",
                return_value=(conf_soja, conf_reg),
            ),
            patch("blockchain.services.transaction_confirmation.connect_to_rpc", return_value=conf_w3),
            patch("blockchain.services.transaction_confirmation.bind_contract_to_web3", return_value=conf_soja),
            patch(
                "blockchain.services.transaction_confirmation._decode_receipt_events",
                return_value=[cancel_event],
            ),
        ):
            confirmed = self.client.post(
                reverse(
                    "redemptions:operator_attempt_confirm",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": attempt_id,
                        "action_kind": "cancel_authorized",
                    },
                )
            )
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()["status"], "confirmed")
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.CANCELED)
        self.assertEqual(self.redemption.canceled_by, self.authorizer_user)
        self.assertEqual(self.redemption.canceled_by_address, AUTHORIZER_WALLET.address.lower())
        self.assertEqual(self.redemption.cancel_reason, "Motivo de cancelamento informado")
        self.assertIsNotNone(self.redemption.canceled_at)

    def test_cancel_authorized_guards_and_failed_tx_reverts_to_authorized(self) -> None:
        prepare_url = reverse(
            "redemptions:cancel_authorized_prepare",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )
        self.client.force_login(self.authorizer_user)

        # In-flight completion attempt blocks cancelAuthorizedWithdrawal
        complete_tx = BlockchainTransaction.objects.create(
            company=self.company,
            network=self.network,
            contract=self.soja_coin,
            operation_type="redemption",
            sender_address=COMPLETER_WALLET.address.lower(),
            status=BlockchainTransaction.Status.PREPARED,
        )
        complete_attempt = RedemptionAttempt.objects.create(
            redemption=self.redemption,
            transaction=complete_tx,
            requested_by=self.completer_user,
            kind=RedemptionAttempt.Kind.COMPLETE,
            sender_address=COMPLETER_WALLET.address.lower(),
            prepared_data="0xdeadbeef",
            expected_arguments={
                "chain_redemption_id": self.redemption.chain_redemption_id,
                "unit_chain_id": self.redemption.unit_chain_id,
                "delivered_weight_kg": 10,
                "return_tax_invoice_hash": "0x" + "11" * 32,
                "return_tax_invoice_key": "2" * 44,
            },
            submission_started_at=timezone.now(),
        )
        blocked = self.client.post(
            prepare_url,
            data=json.dumps(
                {
                    "wallet_address": AUTHORIZER_WALLET.address,
                    "wallet_chain_id": self.network.chain_id,
                    "cancel_reason": "Motivo de cancelamento informado",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(blocked.status_code, 400)
        from blockchain.services.transactions import fail_transaction

        fail_transaction(complete_tx, "Aborted in test")
        complete_attempt.refresh_from_db()

        # Prepare and fail -> redemption status reverts to AUTHORIZED (not REQUESTED)
        expected_data, tx_hash, w3_mock, soja_mock, reg_mock = self._mock_cancel_authorized_chain(
            sender_address=AUTHORIZER_WALLET.address,
            status_code=2,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=w3_mock),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(soja_mock, reg_mock),
            ),
        ):
            prepared = self.client.post(
                prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": AUTHORIZER_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                        "cancel_reason": "Motivo de cancelamento informado",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(prepared.status_code, 200)
        attempt_id = prepared.json()["attempt_id"]

        self.client.post(
            reverse(
                "redemptions:operator_attempt_started",
                kwargs={
                    "company_id": self.company.pk,
                    "redemption_id": self.redemption.pk,
                    "attempt_id": attempt_id,
                    "action_kind": "cancel_authorized",
                },
            )
        )
        rejected = self.client.post(
            reverse(
                "redemptions:operator_attempt_rejected",
                kwargs={
                    "company_id": self.company.pk,
                    "redemption_id": self.redemption.pk,
                    "attempt_id": attempt_id,
                    "action_kind": "cancel_authorized",
                },
            ),
            data=json.dumps({"reason": "User rejected"}),
            content_type="application/json",
        )
        self.assertEqual(rejected.status_code, 200)
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.AUTHORIZED)

        # Cannot prepare when status is REQUESTED
        requested_redemption = Redemption.objects.create(
            company=self.company,
            unit=self.unit,
            participant=self.redemption.participant,
            network=self.network,
            soja_coin=self.soja_coin,
            unit_registry=self.unit_registry,
            holder_address=PARTICIPANT_WALLET.address.lower(),
            requested_amount_sjc=500,
            requested_mass_mg=500 * 60,
            unit_chain_id=self.redemption.unit_chain_id,
            chain_redemption_id=99,
            status=Redemption.Status.REQUESTED,
            created_by=self.authorizer_user,
        )
        wrong_status = self.client.post(
            reverse(
                "redemptions:cancel_authorized_prepare",
                kwargs={"company_id": self.company.pk, "redemption_id": requested_redemption.pk},
            ),
            data=json.dumps(
                {
                    "wallet_address": AUTHORIZER_WALLET.address,
                    "wallet_chain_id": self.network.chain_id,
                    "cancel_reason": "Motivo de cancelamento informado",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(wrong_status.status_code, 400)
