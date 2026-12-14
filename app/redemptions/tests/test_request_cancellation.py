"""Redemption on-chain cancelRequest tests for operators and holders."""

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

class RedemptionRequestCancellationTests(RedemptionStageThreeMixin, TestCase):
    """Verify on-chain cancelRequest flows for authorized operators and holder links."""

    def _mock_cancel_request_chain(
        self,
        *,
        sender_address: str,
        status_code: int = 1,
        has_permission: bool = True,
        tx_status: int = 1,
    ) -> tuple[str, str, MagicMock, MagicMock, MagicMock]:
        return self.mock_cancel_chain(
            method_name="cancelRequest",
            sender_address=sender_address,
            status_code=status_code,
            has_permission=has_permission,
            tx_status=tx_status,
        )

    def test_operator_cancel_request_end_to_end_and_permissions(self) -> None:
        detail_url = reverse(
            "redemptions:detail",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )
        self.client.force_login(self.completer_user)
        completer_detail = self.client.get(detail_url)
        self.assertEqual(completer_detail.status_code, 200)
        self.assertNotContains(completer_detail, 'id="redemption-cancel-panel"')

        self.client.force_login(self.authorizer_user)
        authorizer_detail = self.client.get(detail_url)
        self.assertEqual(authorizer_detail.status_code, 200)
        self.assertContains(authorizer_detail, 'id="redemption-cancel-panel"')
        self.assertContains(authorizer_detail, 'id="cancel-request-modal"')

        cancel_prepare_url = reverse(
            "redemptions:cancel_prepare",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )

        # Completer user cannot prepare cancelRequest (403)
        self.client.force_login(self.completer_user)
        forbidden = self.client.post(
            cancel_prepare_url,
            data=json.dumps(
                {
                    "wallet_address": COMPLETER_WALLET.address,
                    "wallet_chain_id": self.network.chain_id,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(forbidden.status_code, 403)

        # Authorizer without on-chain permission is rejected
        self.client.force_login(self.authorizer_user)
        _d, _h, deny_w3, deny_soja, deny_reg = self._mock_cancel_request_chain(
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
                cancel_prepare_url,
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
        expected_data, tx_hash, w3_mock, soja_mock, reg_mock = self._mock_cancel_request_chain(
            sender_address=AUTHORIZER_WALLET.address,
            status_code=1,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=w3_mock),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(soja_mock, reg_mock),
            ),
        ):
            prep = self.client.post(
                cancel_prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": AUTHORIZER_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                        "cancel_reason": "Motivo de cancelamento informado",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(prep.status_code, 200)
        self.assertEqual(prep.json()["data"], expected_data)
        attempt_id = prep.json()["attempt_id"]

        started = self.client.post(
            reverse(
                "redemptions:operator_attempt_started",
                kwargs={
                    "company_id": self.company.pk,
                    "redemption_id": self.redemption.pk,
                    "attempt_id": attempt_id,
                    "action_kind": "cancel_request",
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
                        "action_kind": "cancel_request",
                    },
                ),
                data=json.dumps({"transaction_hash": tx_hash}),
                content_type="application/json",
            )
        self.assertEqual(hashed.status_code, 200)

        _d, _h, conf_w3, conf_soja, conf_reg = self._mock_cancel_request_chain(
            sender_address=AUTHORIZER_WALLET.address,
            status_code=4,
        )
        cancel_event = transaction_confirmation.DecodedContractEvent(
            event_name="RedemptionCanceled",
            transaction_hash=tx_hash,
            log_index=0,
            block_number=58,
            block_hash="0x" + "dd" * 32,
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
                        "action_kind": "cancel_request",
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

    def test_operator_cancel_request_revert_rolls_back_to_requested(self) -> None:
        self.client.force_login(self.authorizer_user)
        _d, tx_hash, w3_mock, soja_mock, reg_mock = self._mock_cancel_request_chain(
            sender_address=AUTHORIZER_WALLET.address,
            status_code=1,
            tx_status=0,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=w3_mock),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(soja_mock, reg_mock),
            ),
        ):
            prep = self.client.post(
                reverse(
                    "redemptions:cancel_prepare",
                    kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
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
        attempt_id = prep.json()["attempt_id"]
        self.client.post(
            reverse(
                "redemptions:operator_attempt_started",
                kwargs={
                    "company_id": self.company.pk,
                    "redemption_id": self.redemption.pk,
                    "attempt_id": attempt_id,
                    "action_kind": "cancel_request",
                },
            )
        )
        with patch("redemptions.services.attempts.connect_to_rpc", return_value=w3_mock):
            self.client.post(
                reverse(
                    "redemptions:operator_attempt_hash",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": attempt_id,
                        "action_kind": "cancel_request",
                    },
                ),
                data=json.dumps({"transaction_hash": tx_hash}),
                content_type="application/json",
            )
        with (
            patch("redemptions.services.confirmation.connect_to_rpc", return_value=w3_mock),
            patch(
                "redemptions.services.confirmation.bind_redemption_contracts",
                return_value=(soja_mock, reg_mock),
            ),
            patch("blockchain.services.transaction_confirmation.connect_to_rpc", return_value=w3_mock),
        ):
            confirm_resp = self.client.post(
                reverse(
                    "redemptions:operator_attempt_confirm",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": attempt_id,
                        "action_kind": "cancel_request",
                    },
                )
            )
        self.assertEqual(confirm_resp.status_code, 200)
        self.assertEqual(confirm_resp.json()["status"], "failed")
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.REQUESTED)

    def test_participant_holder_cancel_request_link_flow(self) -> None:
        raw_token = "cancel-holder-token-123"
        cancel_link = RedemptionParticipantLink.objects.create(
            redemption=self.redemption,
            purpose=RedemptionParticipantLink.Purpose.CANCEL_REQUEST,
            token_hash=hash_link_token(raw_token),
            expires_at=timezone.now() + timedelta(days=2),
            created_by=self.authorizer_user,
        )

        cancel_page = self.client.get(
            reverse("redemptions:participant_cancel", kwargs={"token": raw_token})
        )
        self.assertEqual(cancel_page.status_code, 200)
        self.assertContains(cancel_page, 'id="redemption-request-flow"')
        self.assertContains(cancel_page, "Assinar e cancelar solicitação")

        prepare_url = reverse("redemptions:participant_cancel_prepare", kwargs={"token": raw_token})
        wrong_wallet = self.client.post(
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
        self.assertEqual(wrong_wallet.status_code, 400)

        expected_data, tx_hash, w3_mock, soja_mock, reg_mock = self._mock_cancel_request_chain(
            sender_address=PARTICIPANT_WALLET.address,
            status_code=1,
            has_permission=False,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=w3_mock),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(soja_mock, reg_mock),
            ),
        ):
            prep = self.client.post(
                prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": PARTICIPANT_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(prep.status_code, 200)
        self.assertEqual(prep.json()["data"], expected_data)
        attempt_id = prep.json()["attempt_id"]

        self.client.post(
            reverse(
                "redemptions:participant_cancel_started",
                kwargs={"token": raw_token, "attempt_id": attempt_id},
            )
        )
        with patch("redemptions.services.attempts.connect_to_rpc", return_value=w3_mock):
            self.client.post(
                reverse(
                    "redemptions:participant_cancel_hash",
                    kwargs={"token": raw_token, "attempt_id": attempt_id},
                ),
                data=json.dumps({"transaction_hash": tx_hash}),
                content_type="application/json",
            )

        _d, _h, conf_w3, conf_soja, conf_reg = self._mock_cancel_request_chain(
            sender_address=PARTICIPANT_WALLET.address,
            status_code=4,
            has_permission=False,
        )
        cancel_event = transaction_confirmation.DecodedContractEvent(
            event_name="RedemptionCanceled",
            transaction_hash=tx_hash,
            log_index=0,
            block_number=58,
            block_hash="0x" + "dd" * 32,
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
                    "redemptions:participant_cancel_confirm",
                    kwargs={"token": raw_token, "attempt_id": attempt_id},
                )
            )
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()["status"], "confirmed")
        self.redemption.refresh_from_db()
        cancel_link.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.CANCELED)
        self.assertIsNone(self.redemption.canceled_by)
        self.assertEqual(self.redemption.canceled_by_address, PARTICIPANT_WALLET.address.lower())
        self.assertIsNotNone(cancel_link.used_at)

