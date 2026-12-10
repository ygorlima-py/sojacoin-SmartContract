"""Boundary tests for receipt blockchain lifecycle helpers and wallet hand-off services."""

from __future__ import annotations

from unittest.mock import Mock, patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone
from web3 import Web3
from web3.exceptions import TransactionNotFound, Web3Exception

from accounts.models import UserWallet, Wallet
from blockchain.models import (
    BlockchainTransaction,
    UNIT_REGISTRATION_OPERATION_TYPE,
    UNIT_WALLET_PERMISSION_OPERATION_TYPE,
    UnitRegistrationAttempt,
)
from blockchain.services.transactions import fail_transaction, submit_transaction
from companies.models import UnitWalletPermission
from participants.models import ParticipantTerms
from receipts.services.blockchain import (
    _encode_unit_code,
    _get_attempt,
    _load_receipt,
    _normalize_call_data,
    _positive_integer,
    _validate_unit_on_chain,
    _validate_call_context,
    get_receipt_blockchain_context,
    get_receipt_network_candidates,
    mark_receipt_call_started,
    reject_receipt_call,
    register_receipt_call_hash,
)

from .base import OPERATOR_ADDRESS, uploaded_pdf
from .blockchain_base import ReceiptBlockchainServiceTestCase

TRANSACTION_HASH = "0x" + "ab" * 32


class ReceiptBlockchainHelperTests(ReceiptBlockchainServiceTestCase):
    """Check normalization, scope loading, and receipt blockchain context outputs."""

    def test_positive_identifier_accepts_positive_int_and_rejects_other_types(self) -> None:
        """Only positive non-boolean Python integers qualify as database identifiers."""

        _positive_integer(1, "recebimento")
        for value in (True, False, 0, -1, 1.0, "1"):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    _positive_integer(value, "recebimento")

    def test_call_data_normalizer_accepts_bytes_and_canonical_hex(self) -> None:
        """Bytes and mixed-case hexadecimal calldata normalize to lowercase even-length bytes."""

        self.assertEqual(_normalize_call_data(b"\x12\xab"), "0x12ab")
        self.assertEqual(_normalize_call_data("0x12AB"), "0x12ab")

    def test_call_data_normalizer_rejects_empty_odd_invalid_and_non_string_values(self) -> None:
        """Empty calldata and values without complete hexadecimal bytes fail validation."""

        for value in (b"", "0x", "0x1", "0xgg", None, 123):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    _normalize_call_data(value)

    def test_unit_code_encoder_normalizes_and_enforces_utf8_bytes32_boundary(self) -> None:
        """Unit codes are trimmed, uppercased, UTF-8 encoded, and padded up to exactly 32 bytes."""

        self.assertEqual(_encode_unit_code(" main "), b"MAIN" + b"\x00" * 28)
        self.assertEqual(len(_encode_unit_code("a" * 32)), 32)
        self.assertEqual(len(_encode_unit_code("á" * 16)), 32)
        for value in ("", "  ", "a" * 33, "á" * 17, "ABC\x00DEF"):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    _encode_unit_code(value)

    def test_receipt_and_attempt_loaders_validate_positive_ids_and_company_scope(self) -> None:
        """Receipt loading rejects bad IDs and hides a receipt or attempt outside its company chain."""

        with self.assertRaises(ValidationError):
            _load_receipt(company_id=0, receipt_id=self.receipt.pk)
        with self.assertRaises(ValidationError):
            _load_receipt(company_id=self.company.pk, receipt_id=-1)
        with self.assertRaises(ValidationError):
            _load_receipt(company_id=self.company.pk + 1, receipt_id=self.receipt.pk)
        with self.assertRaises(ValidationError):
            _get_attempt(
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=1,
            )

    def test_blockchain_context_is_ready_before_operation_and_pinned_after_prepare(self) -> None:
        """The context reports send before preparation and offers only the pinned network afterward."""

        initial = get_receipt_blockchain_context(self.receipt)
        self.assertEqual(initial["blockchain_attempt_status"], "ready")
        self.assertEqual(initial["blockchain_attempt_action"], "send")
        self.assertIsNone(initial["blockchain_operation"])
        self.assertEqual(initial["blockchain_networks"], [])

        prepared, _ = self.prepare_receipt()
        self.receipt.refresh_from_db()
        context = get_receipt_blockchain_context(self.receipt)
        self.assertEqual(context["blockchain_operation"].pk, prepared.attempt.operation_id)
        self.assertEqual(context["blockchain_networks"], [self.network])
        self.assertEqual(context["blockchain_attempt_status"], "ready")

    def test_pinned_network_candidate_is_returned_even_when_operation_exists(self) -> None:
        """An existing operation keeps its chosen network as the sole candidate for recovery."""

        self.prepare_receipt()
        self.network.active = False
        self.network.save(update_fields=("active",))

        self.assertEqual(get_receipt_network_candidates(self.receipt), [self.network])

    def test_network_candidate_requires_confirmed_registration_terms_and_receive_permission(self) -> None:
        """Only a network with matching confirmed unit registration, participant terms, and wallet permission is eligible."""

        now = timezone.now()
        registration_hash = "0x" + "a1" * 32
        permission_hash = "0x" + "a2" * 32
        registration_transaction = self.make_confirmed_transaction(
            operation_type=UNIT_REGISTRATION_OPERATION_TYPE,
            transaction_hash=registration_hash,
            contract=self.registry,
        )
        UnitRegistrationAttempt.objects.create(
            unit=self.unit,
            transaction=registration_transaction,
            unit_code=self.unit.code,
            registration_hash=self.unit.registration_hash,
            prepared_data="0x12345678",
            is_open=False,
            submission_started_at=now,
        )
        self.make_confirmed_transaction(
            operation_type=UNIT_WALLET_PERMISSION_OPERATION_TYPE,
            transaction_hash=permission_hash,
            contract=self.registry,
        )
        permission = UnitWalletPermission.objects.create(
            unit=self.unit,
            wallet=OPERATOR_ADDRESS,
            permission_mask=1,
            transaction=permission_hash,
            sync_status=UnitWalletPermission.SyncStatus.CONFIRMED,
        )
        terms_content = "Network-specific confirmed terms."
        ParticipantTerms.objects.create(
            participant=self.participant,
            version=2,
            content=terms_content,
            terms_hash=Web3.to_hex(Web3.keccak(text=terms_content)).lower(),
            status=ParticipantTerms.Status.CONFIRMED,
            network=self.network,
            contract=self.soja_coin,
        )

        self.assertEqual(get_receipt_network_candidates(self.receipt), [self.network])
        permission.delete()
        self.assertEqual(get_receipt_network_candidates(self.receipt), [])

    def test_call_context_rejects_bad_or_unverified_sender_wallets(self) -> None:
        """Malformed addresses and wallet links that are missing, pending, or inactive cannot authorize sending."""

        with self.assertRaises(ValidationError):
            _validate_call_context(
                user=self.operator,
                company_id=self.company.pk,
                receipt=self.receipt,
                network=self.network,
                sender_address="not-an-evm-address",
                operation=None,
            )
        with self.assertRaises(PermissionDenied):
            _validate_call_context(
                user=self.operator,
                company_id=self.company.pk,
                receipt=self.receipt,
                network=self.network,
                sender_address=OPERATOR_ADDRESS,
                operation=None,
            )

        pending_wallet = Wallet.objects.create(address=OPERATOR_ADDRESS)
        UserWallet.objects.create(user=self.operator, wallet=pending_wallet)
        with self.assertRaises(PermissionDenied):
            _validate_call_context(
                user=self.operator,
                company_id=self.company.pk,
                receipt=self.receipt,
                network=self.network,
                sender_address=OPERATOR_ADDRESS,
                operation=None,
            )

    def test_call_context_requires_confirmed_unit_registration_before_rpc(self) -> None:
        """A verified wallet still cannot prepare a receipt when the unit has no confirmed chain registration."""

        self.add_verified_operator_wallet()

        with self.assertRaises(ValidationError):
            _validate_call_context(
                user=self.operator,
                company_id=self.company.pk,
                receipt=self.receipt,
                network=self.network,
                sender_address=OPERATOR_ADDRESS,
                operation=None,
            )

    def test_call_context_requires_confirmed_receive_permission_for_registered_unit(self) -> None:
        """A registered unit without a confirmed receive-permission snapshot cannot proceed to RPC checks."""

        self.add_verified_operator_wallet()
        self.add_confirmed_unit_registration()

        with self.assertRaises(ValidationError):
            _validate_call_context(
                user=self.operator,
                company_id=self.company.pk,
                receipt=self.receipt,
                network=self.network,
                sender_address=OPERATOR_ADDRESS,
                operation=None,
            )

    def test_on_chain_unit_snapshot_checks_code_hash_active_flag_and_id(self) -> None:
        """The saved unit is accepted only when its code, registration hash, active flag, and ID match RPC state."""

        registry = Mock()
        unit_call = registry.functions.units.return_value
        unit_call.call.return_value = (
            b"TEST-UNIT".ljust(32, b"\x00"),
            bytes.fromhex(self.unit.registration_hash[2:]),
            bytes(32),
            0,
            0,
            True,
        )
        registry.functions.unitIdByCode.return_value.call.return_value = self.unit.chain_unit_id

        _validate_unit_on_chain(registry_contract=registry, receipt=self.receipt)
        for invalid_state in (
            (b"OTHER".ljust(32, b"\x00"), bytes.fromhex(self.unit.registration_hash[2:]), bytes(32), 0, 0, True),
            (b"TEST-UNIT".ljust(32, b"\x00"), bytes.fromhex(("0x" + "99" * 32)[2:]), bytes(32), 0, 0, True),
            (b"TEST-UNIT".ljust(32, b"\x00"), bytes.fromhex(self.unit.registration_hash[2:]), bytes(32), 0, 0, False),
        ):
            with self.subTest(invalid_state=invalid_state):
                unit_call.call.return_value = invalid_state
                with self.assertRaises(ValidationError):
                    _validate_unit_on_chain(registry_contract=registry, receipt=self.receipt)
        unit_call.call.return_value = (
            b"TEST-UNIT".ljust(32, b"\x00"),
            bytes.fromhex(self.unit.registration_hash[2:]),
            bytes(32),
            0,
            0,
            True,
        )
        registry.functions.unitIdByCode.return_value.call.return_value = self.unit.chain_unit_id + 1
        with self.assertRaises(ValidationError):
            _validate_unit_on_chain(registry_contract=registry, receipt=self.receipt)

    def make_confirmed_transaction(self, *, operation_type, transaction_hash, contract):
        """Create confirmed chain evidence used by the candidate-network eligibility test."""

        now = timezone.now()
        return BlockchainTransaction.objects.create(
            company=self.company,
            network=self.network,
            contract=contract,
            operation_type=operation_type,
            sender_address=OPERATOR_ADDRESS,
            transaction_hash=transaction_hash,
            status=BlockchainTransaction.Status.CONFIRMED,
            submitted_at=now,
            block_number=100,
            block_hash="0x" + "b1" * 32,
            confirmed_at=now,
        )

    def add_verified_operator_wallet(self) -> None:
        """Link the operator to an active verified wallet for chain-preflight tests."""

        wallet = Wallet.objects.create(address=OPERATOR_ADDRESS)
        UserWallet.objects.create(
            user=self.operator,
            wallet=wallet,
            verification_status=UserWallet.VerificationStatus.VERIFIED,
            verified_at=timezone.now(),
        )

    def add_confirmed_unit_registration(self) -> None:
        """Add confirmed UnitRegistry transaction evidence for this receipt's unit."""

        registration = self.make_confirmed_transaction(
            operation_type=UNIT_REGISTRATION_OPERATION_TYPE,
            transaction_hash="0x" + "a3" * 32,
            contract=self.registry,
        )
        UnitRegistrationAttempt.objects.create(
            unit=self.unit,
            transaction=registration,
            unit_code=self.unit.code,
            registration_hash=self.unit.registration_hash,
            prepared_data="0x12345678",
            is_open=False,
            submission_started_at=timezone.now(),
        )

    def test_context_action_tracks_prepared_recover_submitted_and_failed_states(self) -> None:
        """The context maps attempt and transaction states to their corresponding next actions."""

        prepared, _ = self.prepare_receipt()
        self.receipt.refresh_from_db()
        context = get_receipt_blockchain_context(self.receipt)
        self.assertEqual(context["blockchain_attempt_status"], "ready")
        self.assertEqual(context["blockchain_attempt_action"], "send")

        with patch(
            "receipts.services.blockchain._validate_call_context",
            return_value=self.valid_context,
        ):
            from receipts.services.blockchain import mark_receipt_call_started

            mark_receipt_call_started(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=prepared.attempt.pk,
                sender_address=OPERATOR_ADDRESS,
            )
        self.receipt.refresh_from_db()
        context = get_receipt_blockchain_context(self.receipt)
        self.assertEqual(context["blockchain_attempt_status"], "recover")
        self.assertEqual(context["blockchain_attempt_action"], "recover")

        submitted = submit_transaction(prepared.attempt.transaction, "0x" + "ac" * 32)
        self.receipt.refresh_from_db()
        context = get_receipt_blockchain_context(self.receipt)
        self.assertEqual(context["blockchain_attempt_status"], "submitted")
        self.assertEqual(context["blockchain_attempt_action"], "confirm")

        fail_transaction(submitted, "test revert")
        self.receipt.refresh_from_db()
        context = get_receipt_blockchain_context(self.receipt)
        self.assertEqual(context["blockchain_attempt_status"], "failed")
        self.assertEqual(context["blockchain_attempt_action"], "send")


class ReceiptWalletLifecycleTests(ReceiptBlockchainServiceTestCase):
    """Test prepared wallet requests, exact transaction matching, rejection, and retry behavior."""

    def prepare_and_mark_started(self):
        """Prepare one attempt and mark it as ready to open the browser wallet."""

        prepared, _ = self.prepare_receipt()
        with patch(
            "receipts.services.blockchain._validate_call_context",
            return_value=self.valid_context,
        ):
            started = mark_receipt_call_started(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=prepared.attempt.pk,
                sender_address=OPERATOR_ADDRESS,
            )
        return started

    def transaction_payload(self, **overrides: object) -> dict[str, object]:
        """Build an RPC transaction that exactly matches the stored wallet request."""

        values: dict[str, object] = {
            "hash": bytes.fromhex(TRANSACTION_HASH[2:]),
            "from": OPERATOR_ADDRESS,
            "to": self.soja_coin.address_normalized,
            "chainId": self.network.chain_id,
            "value": 0,
            "input": "0x12345678",
        }
        values.update(overrides)
        return values

    def test_mark_started_checks_sender_and_is_idempotent_after_first_start(self) -> None:
        """The connected address must match the attempt and repeated starts return the same request."""

        prepared, _ = self.prepare_receipt()
        with self.assertRaises(PermissionDenied):
            mark_receipt_call_started(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=prepared.attempt.pk,
                sender_address="0x" + "99" * 20,
            )

        with patch(
            "receipts.services.blockchain._validate_call_context",
            return_value=self.valid_context,
        ) as validate_context:
            first = mark_receipt_call_started(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=prepared.attempt.pk,
                sender_address=OPERATOR_ADDRESS,
            )
        self.assertIsNotNone(first.submission_started_at)
        validate_context.assert_called_once()

        with patch("receipts.services.blockchain._validate_call_context") as validate_again:
            repeated = mark_receipt_call_started(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=prepared.attempt.pk,
                sender_address=OPERATOR_ADDRESS,
            )
        self.assertEqual(repeated.pk, first.pk)
        validate_again.assert_not_called()

    def test_verify_chain_transaction_accepts_exact_wallet_transaction(self) -> None:
        """The RPC sender, target, chain, zero value, hash, and calldata must all match the attempt."""

        attempt = self.prepare_receipt()[0].attempt
        web3 = Mock()
        web3.eth.get_transaction.return_value = self.transaction_payload()

        with patch("receipts.services.blockchain.connect_to_rpc", return_value=web3):
            from receipts.services.blockchain import _verify_chain_transaction

            result = _verify_chain_transaction(
                attempt=attempt,
                transaction_hash=TRANSACTION_HASH,
            )

        self.assertTrue(result)

    def test_verify_chain_transaction_rejects_rpc_field_mismatches(self) -> None:
        """Wrong hash, sender, contract, network, native value, or calldata never attach to an attempt."""

        from receipts.services.blockchain import _verify_chain_transaction

        attempt = self.prepare_receipt()[0].attempt
        invalid_fields = (
            {"hash": bytes.fromhex(("0x" + "cd" * 32)[2:])},
            {"from": "0x" + "99" * 20},
            {"to": "0x" + "99" * 20},
            {"chainId": self.network.chain_id + 1},
            {"value": 1},
            {"input": "0xdeadbeef"},
            {"input": None},
        )
        for overrides in invalid_fields:
            with self.subTest(overrides=overrides):
                web3 = Mock()
                web3.eth.get_transaction.return_value = self.transaction_payload(**overrides)
                with patch("receipts.services.blockchain.connect_to_rpc", return_value=web3):
                    with self.assertRaises(ValidationError):
                        _verify_chain_transaction(
                            attempt=attempt,
                            transaction_hash=TRANSACTION_HASH,
                        )

    def test_verify_chain_transaction_reports_pending_and_rpc_failure(self) -> None:
        """An unknown transaction remains pending, while an unavailable RPC is surfaced as a connection error."""

        from receipts.services.blockchain import _verify_chain_transaction

        attempt = self.prepare_receipt()[0].attempt
        not_found_web3 = Mock()
        not_found_web3.eth.get_transaction.side_effect = TransactionNotFound("pending")
        with patch("receipts.services.blockchain.connect_to_rpc", return_value=not_found_web3):
            self.assertFalse(
                _verify_chain_transaction(
                    attempt=attempt,
                    transaction_hash=TRANSACTION_HASH,
                )
            )

        error_web3 = Mock()
        error_web3.eth.get_transaction.side_effect = Web3Exception("offline")
        with patch("receipts.services.blockchain.connect_to_rpc", return_value=error_web3):
            with self.assertRaises(ConnectionError):
                _verify_chain_transaction(
                    attempt=attempt,
                    transaction_hash=TRANSACTION_HASH,
                )

    def test_register_hash_keeps_unknown_attempt_pending_and_submits_verified_call(self) -> None:
        """An RPC miss preserves the prepared attempt; a matching transaction stores one submitted hash."""

        attempt = self.prepare_and_mark_started()
        with patch("receipts.services.blockchain._verify_chain_transaction", return_value=False):
            self.assertIsNone(
                register_receipt_call_hash(
                    user=self.operator,
                    company_id=self.company.pk,
                    receipt_id=self.receipt.pk,
                    attempt_id=attempt.pk,
                    transaction_hash=TRANSACTION_HASH,
                )
            )
        attempt.transaction.refresh_from_db()
        self.assertEqual(attempt.transaction.status, BlockchainTransaction.Status.PREPARED)

        with patch("receipts.services.blockchain._verify_chain_transaction", return_value=True) as verify:
            submitted = register_receipt_call_hash(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=attempt.pk,
                transaction_hash=TRANSACTION_HASH.upper().replace("0X", "0x"),
            )
        self.assertEqual(submitted.status, BlockchainTransaction.Status.SUBMITTED)
        self.assertEqual(submitted.transaction_hash, TRANSACTION_HASH)
        verify.assert_called_once()

        with patch("receipts.services.blockchain._verify_chain_transaction") as verify_again:
            repeated = register_receipt_call_hash(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=attempt.pk,
                transaction_hash=TRANSACTION_HASH,
            )
        self.assertEqual(repeated.pk, submitted.pk)
        verify_again.assert_not_called()

    def test_register_hash_rejects_bad_replacement_or_closed_attempt(self) -> None:
        """Malformed hashes, a different hash, and attempts not awaiting wallet submission are rejected."""

        prepared, _ = self.prepare_receipt()
        with self.assertRaises(ValidationError):
            register_receipt_call_hash(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=prepared.attempt.pk,
                transaction_hash="not-a-hash",
            )
        with self.assertRaises(ValidationError):
            register_receipt_call_hash(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=prepared.attempt.pk,
                transaction_hash=TRANSACTION_HASH,
            )

        started = self.prepare_and_mark_started()
        with patch("receipts.services.blockchain._verify_chain_transaction", return_value=True):
            register_receipt_call_hash(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=started.pk,
                transaction_hash=TRANSACTION_HASH,
            )
        with self.assertRaises(ValidationError):
            register_receipt_call_hash(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=started.pk,
                transaction_hash="0x" + "cd" * 32,
            )

    def test_reject_call_closes_only_an_open_prepared_wallet_attempt(self) -> None:
        """Explicit wallet rejection fails and closes the attempt, and cannot be repeated or applied after submit."""

        started = self.prepare_and_mark_started()
        rejected = reject_receipt_call(
            user=self.operator,
            company_id=self.company.pk,
            receipt_id=self.receipt.pk,
            attempt_id=started.pk,
        )
        rejected.refresh_from_db()
        self.assertFalse(rejected.is_open)
        self.assertEqual(rejected.transaction.status, BlockchainTransaction.Status.FAILED)
        with self.assertRaises(ValidationError):
            reject_receipt_call(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=self.receipt.pk,
                attempt_id=started.pk,
            )

        another_receipt = self.create_complete_receipt(
            weighing_ticket_pdf=uploaded_pdf(
                "second-ticket.pdf", b"%PDF-1.7\nsecond ticket\n%%EOF"
            )
        )
        with patch(
            "receipts.services.preparation._validate_call_context",
            return_value=self.valid_context,
        ):
            from receipts.services.preparation import prepare_receipt_call
            submitted_prepared, _ = prepare_receipt_call(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=another_receipt.pk,
                network_id=self.network.pk,
                sender_address=OPERATOR_ADDRESS,
            )
        with patch(
            "receipts.services.blockchain._validate_call_context",
            return_value=self.valid_context,
        ):
            started_submitted = mark_receipt_call_started(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=another_receipt.pk,
                attempt_id=submitted_prepared.attempt.pk,
                sender_address=OPERATOR_ADDRESS,
            )
        submit_transaction(started_submitted.transaction, "0x" + "cd" * 32)
        with self.assertRaises(ValidationError):
            reject_receipt_call(
                user=self.operator,
                company_id=self.company.pk,
                receipt_id=another_receipt.pk,
                attempt_id=started_submitted.pk,
            )
