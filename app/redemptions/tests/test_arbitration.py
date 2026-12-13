"""Tests for Stage 4 resolveAsArbitrator backend validation, confirmation, and permissions."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from eth_account import Account
from web3 import Web3

from accounts.models import UserWallet, Wallet
from blockchain.models import ContractInstance
from blockchain.services import transaction_confirmation
from blockchain.services.contracts import load_contract_abi
from companies.models import CompanyMembership, MembershipRole

from ..models import MG_PER_KG, WITHDRAWAL_PERIOD_SECONDS, Redemption, RedemptionAttempt
from .base import (
    AUTHORIZER_WALLET,
    PARTICIPANT_WALLET,
    SAMPLE_NFE_HASH,
    SAMPLE_NFE_KEY,
    SAMPLE_PDF_BYTES,
    RedemptionStageThreeMixin,
)


OWNER_WALLET = Account.from_key("0x" + "04" * 32)
AUTHORIZED_IN_CHAIN = 1_700_000_500


class RedemptionArbitrationResolutionTests(RedemptionStageThreeMixin, TestCase):
    """Verify resolveAsArbitrator on-chain guards, both outcomes, and rollback."""

    def setUp(self) -> None:
        super().setUp()
        admin_membership = CompanyMembership.objects.get(
            company=self.company,
            user=self.admin_user,
        )
        grantor_user = self.user_model.objects.create_user(
            username="arb_grantor",
            email="arb_grantor@example.com",
            password="StrongPassword123!",
        )
        MembershipRole.objects.create(
            membership=admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=grantor_user,
            active=True,
        )
        self.owner_wallet = Wallet.objects.create(
            address=OWNER_WALLET.address,
            label="Owner Contrato",
            active=True,
        )
        UserWallet.objects.create(
            user=self.admin_user,
            wallet=self.owner_wallet,
            verification_status=UserWallet.VerificationStatus.VERIFIED,
            verified_at=timezone.now(),
        )
        # Also attach a verified non-owner wallet to admin_user to test on-chain owner rejection
        UserWallet.objects.create(
            user=self.admin_user,
            wallet=self.comp_wallet,
            verification_status=UserWallet.VerificationStatus.VERIFIED,
            verified_at=timezone.now(),
        )

        self.redemption.status = Redemption.Status.AUTHORIZATION_SUBMITTED
        self.redemption.save()
        self.redemption.status = Redemption.Status.AUTHORIZED
        self.redemption.authorized_by = self.authorizer_user
        self.redemption.authorized_by_address = AUTHORIZER_WALLET.address.lower()
        self.redemption.authorized_block_timestamp = AUTHORIZED_IN_CHAIN
        self.redemption.authorized_at = timezone.now()
        self.redemption.save()

    def _mock_arbitration_chain(
        self,
        *,
        sender_address: str,
        soybeans_was_delivered: bool,
        delivered_weight_kg: int = 0,
        invoice_hash_bytes: bytes = b"\x00" * 32,
        status_code: int = 2,
        owner_address: str = OWNER_WALLET.address,
        latest_timestamp: int = AUTHORIZED_IN_CHAIN + WITHDRAWAL_PERIOD_SECONDS + 10,
        unit_inventory_mg: int = 200_000_000,
        tx_status: int = 1,
        tx_hash: str = "0x" + "cd" * 32,
    ) -> tuple[str, str, MagicMock, MagicMock, MagicMock]:
        real_w3 = Web3()
        real_soja = real_w3.eth.contract(
            address=Web3.to_checksum_address(self.soja_coin.address),
            abi=load_contract_abi(ContractInstance.Kind.SOJA_COIN),
        )
        expected_calldata = (
            real_soja.functions.resolveAsArbitrator(
                self.redemption.chain_redemption_id,
                soybeans_was_delivered,
                delivered_weight_kg,
                invoice_hash_bytes,
            )
            ._encode_transaction_data()
            .lower()
        )

        soja_mock = MagicMock()
        soja_mock.functions.unitRegistry.return_value.call.return_value = (
            self.unit_registry.address_normalized
        )
        soja_mock.functions.owner.return_value.call.return_value = Web3.to_checksum_address(
            owner_address
        )
        soja_mock.functions.WITHDRAWAL_PERIOD.return_value.call.return_value = (
            WITHDRAWAL_PERIOD_SECONDS
        )
        soja_mock.functions.redemptions.return_value.call.return_value = (
            Web3.to_checksum_address(PARTICIPANT_WALLET.address),
            Web3.to_checksum_address(AUTHORIZER_WALLET.address),
            self.redemption.requested_amount_sjc,
            self.redemption.unit_chain_id,
            status_code,
            AUTHORIZED_IN_CHAIN,
        )
        soja_mock.functions.resolveAsArbitrator.return_value._encode_transaction_data.return_value = (
            expected_calldata
        )

        reg_mock = MagicMock()
        reg_mock.functions.units.return_value.call.return_value = (
            self.redemption.unit_chain_id,
            "Filial Norte",
            True,
            unit_inventory_mg,
            self.redemption.requested_mass_mg,
        )

        w3_mock = MagicMock()
        w3_mock.eth.get_block.return_value = {
            "timestamp": latest_timestamp,
            "hash": bytes.fromhex("aa" * 32),
        }
        w3_mock.eth.block_number = 75
        w3_mock.eth.get_transaction.return_value = {
            "from": Web3.to_checksum_address(sender_address),
            "to": Web3.to_checksum_address(self.soja_coin.address),
            "input": expected_calldata,
        }
        w3_mock.eth.get_transaction_receipt.return_value = {
            "status": tx_status,
            "blockNumber": 72,
            "blockHash": bytes.fromhex("aa" * 32),
            "transactionHash": bytes.fromhex(tx_hash[2:]),
        }
        return expected_calldata, tx_hash, w3_mock, soja_mock, reg_mock

    def test_arbitrate_permissions_deadline_and_payload_guards(self) -> None:
        prepare_url = reverse(
            "redemptions:arbitrate_prepare",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )

        # Non-administrator operators cannot arbitrate (403)
        self.client.force_login(self.authorizer_user)
        forbidden = self.client.post(
            prepare_url,
            data=json.dumps(
                {
                    "wallet_address": AUTHORIZER_WALLET.address,
                    "wallet_chain_id": self.network.chain_id,
                    "soybeans_was_delivered": False,
                    "cancel_reason": "Tentativa sem cargo",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(forbidden.status_code, 403)

        # Admin with non-owner wallet is rejected on-chain (403)
        self.client.force_login(self.admin_user)
        _d, _h, wrong_w3, wrong_soja, wrong_reg = self._mock_arbitration_chain(
            sender_address=self.comp_wallet.address,
            soybeans_was_delivered=False,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=wrong_w3),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(wrong_soja, wrong_reg),
            ),
        ):
            not_owner = self.client.post(
                prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": self.comp_wallet.address,
                        "wallet_chain_id": self.network.chain_id,
                        "soybeans_was_delivered": False,
                        "cancel_reason": "Carteira errada",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(not_owner.status_code, 403)

        # Before 7-day deadline -> rejected (400)
        _d2, _h2, early_w3, early_soja, early_reg = self._mock_arbitration_chain(
            sender_address=OWNER_WALLET.address,
            soybeans_was_delivered=False,
            latest_timestamp=AUTHORIZED_IN_CHAIN + WITHDRAWAL_PERIOD_SECONDS - 60,
        )
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=early_w3),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(early_soja, early_reg),
            ),
        ):
            too_early = self.client.post(
                prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": OWNER_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                        "soybeans_was_delivered": False,
                        "cancel_reason": "Antes do prazo",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(too_early.status_code, 400)

        # soybeans_was_delivered=False rejects missing cancel_reason or unexpected delivery fields
        missing_reason = self.client.post(
            prepare_url,
            data=json.dumps(
                {
                    "wallet_address": OWNER_WALLET.address,
                    "wallet_chain_id": self.network.chain_id,
                    "soybeans_was_delivered": False,
                    "cancel_reason": "   ",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(missing_reason.status_code, 400)

        unexpected_delivery = self.client.post(
            prepare_url,
            data=json.dumps(
                {
                    "wallet_address": OWNER_WALLET.address,
                    "wallet_chain_id": self.network.chain_id,
                    "soybeans_was_delivered": False,
                    "delivered_weight_kg": 10,
                    "cancel_reason": "Peso indevido",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(unexpected_delivery.status_code, 400)

    def test_arbitrate_delivered_true_settles_burns_and_attaches_pdfs(self) -> None:
        prepare_url = reverse(
            "redemptions:arbitrate_prepare",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )
        delivered_kg = 110
        delivered_mg = delivered_kg * MG_PER_KG
        expected_burned = (delivered_mg + 59) // 60
        expected_returned = self.redemption.requested_amount_sjc - expected_burned
        invoice_bytes = bytes.fromhex(SAMPLE_NFE_HASH[2:])

        expected_data, tx_hash, w3_mock, soja_mock, reg_mock = self._mock_arbitration_chain(
            sender_address=OWNER_WALLET.address,
            soybeans_was_delivered=True,
            delivered_weight_kg=delivered_kg,
            invoice_hash_bytes=invoice_bytes,
            status_code=2,
        )

        self.client.force_login(self.admin_user)
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=w3_mock),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(soja_mock, reg_mock),
            ),
        ):
            prepared = self.client.post(
                prepare_url,
                data={
                    "wallet_address": OWNER_WALLET.address,
                    "wallet_chain_id": str(self.network.chain_id),
                    "soybeans_was_delivered": "true",
                    "delivered_weight_kg": str(delivered_kg),
                    "return_tax_invoice_key": SAMPLE_NFE_KEY,
                    "return_tax_invoice_pdf": SimpleUploadedFile(
                        "nfe_arbitragem.pdf", SAMPLE_PDF_BYTES, content_type="application/pdf"
                    ),
                },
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
                    "action_kind": "arbitrate",
                },
            )
        )
        self.assertEqual(started.status_code, 200)
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.COMPLETION_SUBMITTED)

        with patch("redemptions.services.attempts.connect_to_rpc", return_value=w3_mock):
            hashed = self.client.post(
                reverse(
                    "redemptions:operator_attempt_hash",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": attempt_id,
                        "action_kind": "arbitrate",
                    },
                ),
                data=json.dumps({"transaction_hash": tx_hash}),
                content_type="application/json",
            )
        self.assertEqual(hashed.status_code, 200)

        _d2, _h2, conf_w3, conf_soja, conf_reg = self._mock_arbitration_chain(
            sender_address=OWNER_WALLET.address,
            soybeans_was_delivered=True,
            delivered_weight_kg=delivered_kg,
            invoice_hash_bytes=invoice_bytes,
            status_code=3,
            tx_status=1,
        )
        completed_event = transaction_confirmation.DecodedContractEvent(
            event_name="WithdrawalCompleted",
            transaction_hash=tx_hash,
            log_index=0,
            block_number=72,
            block_hash="0x" + "aa" * 32,
            args={
                "redemptionId": self.redemption.chain_redemption_id,
                "unitId": self.redemption.unit_chain_id,
                "deliveredWeightKg": delivered_kg,
                "burnedAmountSJC": expected_burned,
                "returnedAmountSJC": expected_returned,
                "returnTaxInvoiceHash": bytes.fromhex(SAMPLE_NFE_HASH[2:]),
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
            patch(
                "blockchain.services.transaction_confirmation.bind_contract_to_web3",
                return_value=conf_soja,
            ),
            patch(
                "blockchain.services.transaction_confirmation._decode_receipt_events",
                return_value=[completed_event],
            ),
        ):
            confirmed = self.client.post(
                reverse(
                    "redemptions:operator_attempt_confirm",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": attempt_id,
                        "action_kind": "arbitrate",
                    },
                )
            )
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()["status"], "confirmed")
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.COMPLETED)
        self.assertEqual(self.redemption.completed_by, self.admin_user)
        self.assertEqual(self.redemption.completed_by_address, OWNER_WALLET.address.lower())
        self.assertEqual(self.redemption.delivered_weight_kg, delivered_kg)
        self.assertEqual(self.redemption.burned_amount_sjc, expected_burned)
        self.assertEqual(self.redemption.returned_amount_sjc, expected_returned)
        self.assertEqual(self.redemption.return_tax_invoice_key, SAMPLE_NFE_KEY)
        self.assertEqual(self.redemption.return_documents.count(), 1)
        self.assertTrue(self.redemption.resolved_by_arbitrator)
        self.assertTrue(self.redemption.arbitration_soybeans_delivered)

    def test_arbitrate_delivered_false_cancels_and_rejected_tx_reverts_to_authorized(self) -> None:
        prepare_url = reverse(
            "redemptions:arbitrate_prepare",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )
        expected_data, tx_hash, w3_mock, soja_mock, reg_mock = self._mock_arbitration_chain(
            sender_address=OWNER_WALLET.address,
            soybeans_was_delivered=False,
            status_code=2,
        )

        self.client.force_login(self.admin_user)
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=w3_mock),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(soja_mock, reg_mock),
            ),
        ):
            first_prep = self.client.post(
                prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": OWNER_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                        "soybeans_was_delivered": False,
                        "cancel_reason": "Mercadoria não retirada após 7 dias",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(first_prep.status_code, 200)
        first_attempt_id = first_prep.json()["attempt_id"]

        self.client.post(
            reverse(
                "redemptions:operator_attempt_started",
                kwargs={
                    "company_id": self.company.pk,
                    "redemption_id": self.redemption.pk,
                    "attempt_id": first_attempt_id,
                    "action_kind": "arbitrate",
                },
            )
        )
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.CANCEL_SUBMITTED)

        # Rejecting in MetaMask rolls back cleanly to AUTHORIZED
        rejected = self.client.post(
            reverse(
                "redemptions:operator_attempt_rejected",
                kwargs={
                    "company_id": self.company.pk,
                    "redemption_id": self.redemption.pk,
                    "attempt_id": first_attempt_id,
                    "action_kind": "arbitrate",
                },
            ),
            data=json.dumps({"reason": "User rejected"}),
            content_type="application/json",
        )
        self.assertEqual(rejected.status_code, 200)
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.AUTHORIZED)

        # Retry and confirm RedemptionCanceled
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=w3_mock),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(soja_mock, reg_mock),
            ),
        ):
            second_prep = self.client.post(
                prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": OWNER_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                        "soybeans_was_delivered": False,
                        "cancel_reason": "Carga não carregada dentro da janela",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(second_prep.status_code, 200)
        self.assertEqual(second_prep.json()["data"], expected_data)
        second_attempt_id = second_prep.json()["attempt_id"]

        self.client.post(
            reverse(
                "redemptions:operator_attempt_started",
                kwargs={
                    "company_id": self.company.pk,
                    "redemption_id": self.redemption.pk,
                    "attempt_id": second_attempt_id,
                    "action_kind": "arbitrate",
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
                        "attempt_id": second_attempt_id,
                        "action_kind": "arbitrate",
                    },
                ),
                data=json.dumps({"transaction_hash": tx_hash}),
                content_type="application/json",
            )

        _d2, _h2, conf_w3, conf_soja, conf_reg = self._mock_arbitration_chain(
            sender_address=OWNER_WALLET.address,
            soybeans_was_delivered=False,
            status_code=4,
            tx_status=1,
        )
        canceled_event = transaction_confirmation.DecodedContractEvent(
            event_name="RedemptionCanceled",
            transaction_hash=tx_hash,
            log_index=0,
            block_number=72,
            block_hash="0x" + "aa" * 32,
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
            patch(
                "blockchain.services.transaction_confirmation.bind_contract_to_web3",
                return_value=conf_soja,
            ),
            patch(
                "blockchain.services.transaction_confirmation._decode_receipt_events",
                return_value=[canceled_event],
            ),
        ):
            confirmed = self.client.post(
                reverse(
                    "redemptions:operator_attempt_confirm",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": second_attempt_id,
                        "action_kind": "arbitrate",
                    },
                )
            )
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()["status"], "confirmed")
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.CANCELED)
        self.assertEqual(self.redemption.canceled_by, self.admin_user)
        self.assertEqual(self.redemption.canceled_by_address, OWNER_WALLET.address.lower())
        self.assertEqual(
            self.redemption.cancel_reason, "Carga não carregada dentro da janela"
        )
        attempt = RedemptionAttempt.objects.get(pk=second_attempt_id)
        self.assertEqual(attempt.kind, RedemptionAttempt.Kind.ARBITRATE)
        self.assertTrue(self.redemption.resolved_by_arbitrator)
        self.assertFalse(self.redemption.arbitration_soybeans_delivered)

    def test_arbitration_panel_and_modal_rendering_and_admin_ocr(self) -> None:
        from datetime import datetime, timezone as dt_timezone

        detail_url = reverse(
            "redemptions:detail",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )

        # Non-administrator operators do not see the arbitration panel
        self.client.force_login(self.authorizer_user)
        operator_page = self.client.get(detail_url)
        self.assertEqual(operator_page.status_code, 200)
        self.assertNotContains(operator_page, 'id="redemption-arbitration-panel"')
        self.assertNotContains(operator_page, 'id="arbitration-modal"')

        # Administrator before deadline sees panel (locked state) but no active modal
        self.client.force_login(self.admin_user)
        before_deadline = datetime.fromtimestamp(AUTHORIZED_IN_CHAIN + 3600, tz=dt_timezone.utc)
        with patch("redemptions.views.timezone.now", return_value=before_deadline):
            early_page = self.client.get(detail_url)
        self.assertEqual(early_page.status_code, 200)
        self.assertContains(early_page, 'id="redemption-arbitration-panel"')
        self.assertNotContains(early_page, 'id="arbitration-modal"')
        self.assertContains(early_page, "Disponível após")

        # Administrator after deadline sees unlocked panel and arbitration modal
        self.client.force_login(self.admin_user)
        unlocked_page = self.client.get(detail_url)
        self.assertEqual(unlocked_page.status_code, 200)
        self.assertContains(unlocked_page, 'id="redemption-arbitration-panel"')
        self.assertContains(unlocked_page, 'id="arbitration-modal"')
        self.assertContains(unlocked_page, 'id="redemption-arbitration-form"')
        self.assertContains(unlocked_page, "Resolver como árbitro")

        # Administrator can call document OCR endpoint for arbitration PDFs
        ocr_url = reverse(
            "redemptions:document_ocr",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )
        fake_ocr_result = MagicMock()
        fake_ocr_result.model_dump.return_value = {
            "return_tax_invoice_key": SAMPLE_NFE_KEY,
            "delivered_weight_kg": 110,
        }
        with patch("redemptions.views.extract_document_fields", return_value=fake_ocr_result):
            ocr_response = self.client.post(
                ocr_url,
                data={
                    "document_type": "redemption_return_invoice",
                    "pdf": SimpleUploadedFile(
                        "arb.pdf", SAMPLE_PDF_BYTES, content_type="application/pdf"
                    ),
                },
            )
        self.assertEqual(ocr_response.status_code, 200)
        self.assertEqual(ocr_response.json()["return_tax_invoice_key"], SAMPLE_NFE_KEY)
