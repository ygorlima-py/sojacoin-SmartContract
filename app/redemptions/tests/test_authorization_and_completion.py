"""Redemption Stage 3 authorization, OCR, and completion tests."""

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

class RedemptionStageThreeAuthorizationAndCompletionTestCase(RedemptionStageThreeMixin, TestCase):
    """Verify warehouse authorizeWithdrawal, PDF upload and completeWithdrawal flows."""

    def test_authorize_and_complete_withdrawal_end_to_end(self) -> None:
        # Step 1: Completer user cannot prepare authorizeWithdrawal (403)
        self.client.force_login(self.completer_user)
        auth_prepare_url = reverse(
            "redemptions:authorize_prepare",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )
        forbidden = self.client.post(
            auth_prepare_url,
            data=json.dumps(
                {
                    "wallet_address": COMPLETER_WALLET.address,
                    "wallet_chain_id": self.network.chain_id,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(forbidden.status_code, 403)

        # Step 2: Authorizer prepares, starts, submits hash, and confirms WithdrawalAuthorized
        self.client.force_login(self.authorizer_user)
        expected_auth_data, auth_tx_hash, auth_w3, auth_soja, auth_reg = self._mock_authorize_chain()
        with (
            patch("redemptions.services.contracts.connect_to_rpc", return_value=auth_w3),
            patch(
                "redemptions.services.contracts.bind_redemption_contracts",
                return_value=(auth_soja, auth_reg),
            ),
        ):
            prep_auth = self.client.post(
                auth_prepare_url,
                data=json.dumps(
                    {
                        "wallet_address": AUTHORIZER_WALLET.address,
                        "wallet_chain_id": self.network.chain_id,
                        "cancel_reason": "Motivo de cancelamento informado",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(prep_auth.status_code, 200)
        self.assertEqual(prep_auth.json()["data"], expected_auth_data)
        auth_attempt_id = prep_auth.json()["attempt_id"]

        started_auth = self.client.post(
            reverse(
                "redemptions:operator_attempt_started",
                kwargs={
                    "company_id": self.company.pk,
                    "redemption_id": self.redemption.pk,
                    "attempt_id": auth_attempt_id,
                    "action_kind": "authorize",
                },
            )
        )
        self.assertEqual(started_auth.status_code, 200)
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.AUTHORIZATION_SUBMITTED)

        with patch("redemptions.services.attempts.connect_to_rpc", return_value=auth_w3):
            hash_auth = self.client.post(
                reverse(
                    "redemptions:operator_attempt_hash",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": auth_attempt_id,
                        "action_kind": "authorize",
                    },
                ),
                data=json.dumps({"transaction_hash": auth_tx_hash}),
                content_type="application/json",
            )
        self.assertEqual(hash_auth.status_code, 200)

        _d, _h, conf_w3, conf_soja, conf_reg = self._mock_authorize_chain(
            status_code=2,
            authorized_in=1_700_002_000,
        )
        auth_event = transaction_confirmation.DecodedContractEvent(
            event_name="WithdrawalAuthorized",
            transaction_hash=auth_tx_hash,
            log_index=0,
            block_number=48,
            block_hash="0x" + "ee" * 32,
            args={
                "redemptionId": self.redemption.chain_redemption_id,
                "unitId": self.redemption.unit_chain_id,
                "authorizedBy": Web3.to_checksum_address(AUTHORIZER_WALLET.address),
                "amountSJC": self.redemption.requested_amount_sjc,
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
                return_value=[auth_event],
            ),
        ):
            confirm_auth = self.client.post(
                reverse(
                    "redemptions:operator_attempt_confirm",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": auth_attempt_id,
                        "action_kind": "authorize",
                    },
                )
            )
        self.assertEqual(confirm_auth.status_code, 200)
        self.assertEqual(confirm_auth.json()["status"], "confirmed")
        self.redemption.refresh_from_db()
        self.assertEqual(self.redemption.status, Redemption.Status.AUTHORIZED)
        self.assertEqual(self.redemption.authorized_by_address, AUTHORIZER_WALLET.address.lower())
        self.assertEqual(self.redemption.authorized_block_timestamp, 1_700_002_000)
        self.assertIsNotNone(self.redemption.arbitration_eligible_at)

        # Step 3: Authorizer cannot complete even if granted role; completer completes with partial kg + PDFs
        self.client.force_login(self.completer_user)
        nfe_key = "35260412345678000188550010000001231000001234"
        invoice_hash = Web3.to_hex(Web3.keccak(text=nfe_key)).lower()
        delivered_kg = 59
        expected_burned = (delivered_kg * 1_000_000 + 59) // 60  # 983334
        expected_returned = self.redemption.requested_amount_sjc - expected_burned  # 1016666

        real_w3 = Web3()
        real_soja = real_w3.eth.contract(
            address=Web3.to_checksum_address(self.soja_coin.address),
            abi=load_contract_abi(ContractInstance.Kind.SOJA_COIN),
        )
        expected_comp_data = (
            real_soja.functions.completeWithdrawal(
                self.redemption.chain_redemption_id,
                delivered_kg,
                bytes.fromhex(invoice_hash[2:]),
            )
            ._encode_transaction_data()
            .lower()
        )
        comp_tx_hash = "0x" + "cd" * 32

        comp_soja = MagicMock()
        comp_soja.functions.unitRegistry.return_value.call.return_value = self.unit_registry.address_normalized
        comp_soja.functions.redemptions.return_value.call.return_value = (
            Web3.to_checksum_address(PARTICIPANT_WALLET.address),
            Web3.to_checksum_address(AUTHORIZER_WALLET.address),
            self.redemption.requested_amount_sjc,
            self.redemption.unit_chain_id,
            2,
            1_700_002_000,
        )
        comp_soja.functions.completeWithdrawal.return_value._encode_transaction_data.return_value = expected_comp_data

        comp_reg = MagicMock()
        comp_reg.functions.PERMISSION_COMPLETE_WITHDRAWAL.return_value.call.return_value = 8
        comp_reg.functions.hasPermissionForUnit.return_value.call.return_value = True
        comp_reg.functions.units.return_value.call.return_value = (
            b"NORTE".ljust(32, b"\x00"),
            b"\x01" * 32,
            b"\x00" * 32,
            200_000_000,
            1_700_000_000,
            True,
        )
        comp_w3 = MagicMock()
        comp_w3.eth.block_number = 60
        comp_w3.eth.get_block.return_value = {
            "timestamp": 1_700_003_000,
            "hash": bytes.fromhex("ff" * 32),
        }
        comp_w3.eth.get_transaction.return_value = {
            "from": Web3.to_checksum_address(COMPLETER_WALLET.address),
            "to": Web3.to_checksum_address(self.soja_coin.address),
            "input": expected_comp_data,
        }
        comp_w3.eth.get_transaction_receipt.return_value = {
            "status": 1,
            "blockNumber": 58,
            "blockHash": bytes.fromhex("ff" * 32),
            "transactionHash": bytes.fromhex(comp_tx_hash[2:]),
        }

        complete_prepare_url = reverse(
            "redemptions:complete_prepare",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )
        invoice_pdf = SimpleUploadedFile("nfe_retorno.pdf", SAMPLE_PDF_BYTES, content_type="application/pdf")
        ticket_pdf = SimpleUploadedFile("romaneio_saida.pdf", SAMPLE_PDF_BYTES + b"\n", content_type="application/pdf")

        # Authorizer wallet rejected even if submitted
        same_wallet_resp = self.client.post(
            complete_prepare_url,
            data={
                "wallet_address": AUTHORIZER_WALLET.address,
                "wallet_chain_id": str(self.network.chain_id),
                "delivered_weight_kg": str(delivered_kg),
                "return_tax_invoice_key": nfe_key,
            },
        )
        self.assertEqual(same_wallet_resp.status_code, 403)

        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            override_settings(MEDIA_ROOT=tmp_dir),
        ):
            with (
                patch("redemptions.services.contracts.connect_to_rpc", return_value=comp_w3),
                patch(
                    "redemptions.services.contracts.bind_redemption_contracts",
                    return_value=(comp_soja, comp_reg),
                ),
            ):
                prep_comp = self.client.post(
                    complete_prepare_url,
                    data={
                        "wallet_address": COMPLETER_WALLET.address,
                        "wallet_chain_id": str(self.network.chain_id),
                        "delivered_weight_kg": str(delivered_kg),
                        "return_tax_invoice_key": nfe_key,
                        "return_tax_invoice_pdf": invoice_pdf,
                        "outbound_weighing_ticket_pdf": ticket_pdf,
                    },
                )
            self.assertEqual(prep_comp.status_code, 200)
            self.assertEqual(prep_comp.json()["data"], expected_comp_data)
            comp_attempt_id = prep_comp.json()["attempt_id"]

            self.client.post(
                reverse(
                    "redemptions:operator_attempt_started",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "attempt_id": comp_attempt_id,
                        "action_kind": "complete",
                    },
                )
            )
            with patch("redemptions.services.attempts.connect_to_rpc", return_value=comp_w3):
                self.client.post(
                    reverse(
                        "redemptions:operator_attempt_hash",
                        kwargs={
                            "company_id": self.company.pk,
                            "redemption_id": self.redemption.pk,
                            "attempt_id": comp_attempt_id,
                            "action_kind": "complete",
                        },
                    ),
                    data=json.dumps({"transaction_hash": comp_tx_hash}),
                    content_type="application/json",
                )

            comp_soja.functions.redemptions.return_value.call.return_value = (
                Web3.to_checksum_address(PARTICIPANT_WALLET.address),
                Web3.to_checksum_address(AUTHORIZER_WALLET.address),
                self.redemption.requested_amount_sjc,
                self.redemption.unit_chain_id,
                3,
                1_700_002_000,
            )
            comp_event = transaction_confirmation.DecodedContractEvent(
                event_name="WithdrawalCompleted",
                transaction_hash=comp_tx_hash,
                log_index=0,
                block_number=58,
                block_hash="0x" + "ff" * 32,
                args={
                    "redemptionId": self.redemption.chain_redemption_id,
                    "unitId": self.redemption.unit_chain_id,
                    "deliveredWeightKg": delivered_kg,
                    "burnedAmountSJC": expected_burned,
                    "returnedAmountSJC": expected_returned,
                    "returnTaxInvoiceHash": bytes.fromhex(invoice_hash[2:]),
                },
                contract_instance=self.soja_coin,
            )
            with (
                patch("redemptions.services.confirmation.connect_to_rpc", return_value=comp_w3),
                patch(
                    "redemptions.services.confirmation.bind_redemption_contracts",
                    return_value=(comp_soja, comp_reg),
                ),
                patch("blockchain.services.transaction_confirmation.connect_to_rpc", return_value=comp_w3),
                patch("blockchain.services.transaction_confirmation.bind_contract_to_web3", return_value=comp_soja),
                patch(
                    "blockchain.services.transaction_confirmation._decode_receipt_events",
                    return_value=[comp_event],
                ),
            ):
                confirm_comp = self.client.post(
                    reverse(
                        "redemptions:operator_attempt_confirm",
                        kwargs={
                            "company_id": self.company.pk,
                            "redemption_id": self.redemption.pk,
                            "attempt_id": comp_attempt_id,
                            "action_kind": "complete",
                        },
                    )
                )
            self.assertEqual(confirm_comp.status_code, 200)
            self.assertEqual(confirm_comp.json()["status"], "confirmed")

            self.redemption.refresh_from_db()
            self.assertEqual(self.redemption.status, Redemption.Status.COMPLETED)
            self.assertEqual(self.redemption.delivered_weight_kg, delivered_kg)
            self.assertEqual(self.redemption.burned_amount_sjc, expected_burned)
            self.assertEqual(self.redemption.returned_amount_sjc, expected_returned)
            self.assertEqual(self.redemption.return_tax_invoice_key, nfe_key)
            self.assertEqual(self.redemption.return_tax_invoice_hash, invoice_hash)

            docs = list(self.redemption.return_documents.order_by("kind"))
            self.assertEqual(len(docs), 2)
            doc_resp = self.client.get(
                reverse(
                    "redemptions:document_file",
                    kwargs={
                        "company_id": self.company.pk,
                        "redemption_id": self.redemption.pk,
                        "document_id": docs[0].pk,
                    },
                )
            )
            self.assertEqual(doc_resp.status_code, 200)
            self.assertEqual(doc_resp["Content-Type"], "application/pdf")
            self.assertEqual(doc_resp["Cache-Control"], "private, no-store")
            self.assertTrue(b"".join(doc_resp.streaming_content).startswith(b"%PDF"))
            if getattr(doc_resp, "file_to_stream", None) is not None:
                doc_resp.file_to_stream.close()

    def test_duplicate_return_tax_invoice_key_is_rejected(self) -> None:
        duplicate_key = "35260412345678000188550010000009991000009991"
        duplicate_hash = Web3.to_hex(Web3.keccak(text=duplicate_key)).lower()
        Redemption.objects.create(
            company=self.company,
            unit=self.unit,
            participant=self.participant,
            created_by=self.admin_user,
            kind=Redemption.Kind.PHYSICAL_WITHDRAWAL,
            origin=Redemption.Origin.WAREHOUSE_ERP,
            status=Redemption.Status.COMPLETED,
            network=self.network,
            soja_coin=self.soja_coin,
            unit_registry=self.unit_registry,
            chain_redemption_id=43,
            unit_chain_id=1,
            holder_address=PARTICIPANT_WALLET.address.lower(),
            requested_amount_sjc=2_000_000,
            token_decimals=6,
            requested_at=timezone.now(),
            authorized_by=self.authorizer_user,
            authorized_by_address=AUTHORIZER_WALLET.address.lower(),
            authorized_at=timezone.now(),
            authorized_block_timestamp=1_700_000_000,
            arbitration_eligible_at=timezone.now() + timedelta(days=7),
            completed_by=self.completer_user,
            completed_by_address=COMPLETER_WALLET.address.lower(),
            delivered_weight_kg=120,
            burned_amount_sjc=2_000_000,
            returned_amount_sjc=0,
            return_tax_invoice_key=duplicate_key,
            return_tax_invoice_hash=duplicate_hash,
            completed_at=timezone.now(),
        )

        self.redemption.status = Redemption.Status.AUTHORIZATION_SUBMITTED
        self.redemption.save()
        self.redemption.status = Redemption.Status.AUTHORIZATION_SUBMITTED
        self.redemption.save()
        self.redemption.status = Redemption.Status.AUTHORIZED
        self.redemption.authorized_by = self.authorizer_user
        self.redemption.authorized_by_address = AUTHORIZER_WALLET.address.lower()
        self.redemption.authorized_at = timezone.now()
        self.redemption.authorized_block_timestamp = 1_700_000_000
        self.redemption.arbitration_eligible_at = timezone.now() + timedelta(days=7)
        self.redemption.save()

        self.client.force_login(self.completer_user)
        complete_url = reverse(
            "redemptions:complete_prepare",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )
        response = self.client.post(
            complete_url,
            data={
                "wallet_address": COMPLETER_WALLET.address,
                "wallet_chain_id": self.network.chain_id,
                "delivered_weight_kg": 100,
                "return_tax_invoice_key": duplicate_key,
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("já foi utilizada em outro resgate", response.json()["error"])

        # Also verify model full_clean + partial UniqueConstraint rejects duplicate keys.
        self.redemption.status = Redemption.Status.COMPLETION_SUBMITTED
        self.redemption.save()
        self.redemption.status = Redemption.Status.COMPLETED
        self.redemption.completed_by = self.completer_user
        self.redemption.completed_by_address = COMPLETER_WALLET.address.lower()
        self.redemption.delivered_weight_kg = 100
        self.redemption.burned_amount_sjc = 1_666_667
        self.redemption.returned_amount_sjc = 333_333
        self.redemption.return_tax_invoice_key = duplicate_key
        self.redemption.return_tax_invoice_hash = duplicate_hash
        self.redemption.completed_at = timezone.now()
        with self.assertRaises(ValidationError):
            self.redemption.save()

    def test_document_ocr_extracts_return_invoice_and_weighing_ticket(self) -> None:
        from integrations.ocr import (
            OCRDocumentType,
            RedemptionReturnInvoiceOCRResult,
            RedemptionWeighingTicketOCRResult,
        )

        ocr_url = reverse(
            "redemptions:document_ocr",
            kwargs={"company_id": self.company.pk, "redemption_id": self.redemption.pk},
        )
        valid_pdf = SimpleUploadedFile(
            "retorno.pdf",
            b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n",
            content_type="application/pdf",
        )

        # User without completion permission is rejected.
        self.client.force_login(self.authorizer_user)
        denied = self.client.post(
            ocr_url,
            data={"pdf": valid_pdf, "document_type": OCRDocumentType.REDEMPTION_RETURN_INVOICE},
        )
        self.assertEqual(denied.status_code, 403)

        # Completer can extract NF-e key + delivered weight from return NF-e PDF.
        self.client.force_login(self.completer_user)
        nfe_key = "35260412345678000188550010000001231000001234"
        valid_pdf.seek(0)
        with patch(
            "redemptions.views.extract_document_fields",
            return_value=RedemptionReturnInvoiceOCRResult(
                return_tax_invoice_key=nfe_key,
                delivered_weight_kg=540,
            ),
        ) as mock_ocr:
            nfe_resp = self.client.post(
                ocr_url,
                data={"pdf": valid_pdf, "document_type": OCRDocumentType.REDEMPTION_RETURN_INVOICE},
            )
        self.assertEqual(nfe_resp.status_code, 200)
        self.assertEqual(
            nfe_resp.json(),
            {"return_tax_invoice_key": nfe_key, "delivered_weight_kg": 540},
        )
        mock_ocr.assert_called_once()

        # Completer can also extract delivered weight from outbound weighing ticket PDF.
        valid_pdf.seek(0)
        with patch(
            "redemptions.views.extract_document_fields",
            return_value=RedemptionWeighingTicketOCRResult(delivered_weight_kg=535),
        ):
            ticket_resp = self.client.post(
                ocr_url,
                data={"pdf": valid_pdf, "document_type": OCRDocumentType.REDEMPTION_WEIGHING_TICKET},
            )
        self.assertEqual(ticket_resp.status_code, 200)
        self.assertEqual(ticket_resp.json(), {"delivered_weight_kg": 535})

        # Receipt-only document types are rejected on the redemption OCR endpoint.
        valid_pdf.seek(0)
        bad_type_resp = self.client.post(
            ocr_url,
            data={"pdf": valid_pdf, "document_type": OCRDocumentType.TAX_INVOICE},
        )
        self.assertEqual(bad_type_resp.status_code, 400)

