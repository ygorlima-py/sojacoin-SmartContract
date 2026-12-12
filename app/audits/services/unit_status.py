"""Read the audit state of a registered unit from its BNB Testnet contracts."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime, timezone as datetime_timezone
from decimal import Decimal
from typing import Literal

from django.core.exceptions import ImproperlyConfigured
from django.db.models import QuerySet
from requests.exceptions import RequestException
from web3 import Web3
from web3.contract import Contract
from web3.exceptions import Web3Exception

from blockchain.models import (
    BlockchainTransaction,
    ContractInstance,
    UNIT_REGISTRATION_OPERATION_TYPE,
    UnitRegistrationAttempt,
)
from blockchain.services.contracts import bind_contract_to_web3
from blockchain.services.rpc import connect_to_rpc
from companies.models import Unit
from utils.identifiers import normalize_wallet_address


logger = logging.getLogger(__name__)

BNB_TESTNET_CHAIN_ID = 97
MILLIGRAMS_PER_KILOGRAM = 1_000_000
NEAR_EXPIRY_SECONDS = 7 * 24 * 60 * 60
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
ZERO_BYTES32 = bytes(32)

SnapshotSource = Literal[
    "not_registered",
    "registration_missing",
    "registration_unconfirmed",
    "wrong_network",
    "rpc_unavailable",
    "inconsistent",
    "available",
]
AuditState = Literal["inactive", "waiting", "valid", "expiring", "expired"]


class AuditDataMismatch(ValueError):
    """Signal that the contract returned data inconsistent with the saved unit."""


@dataclass(frozen=True)
class UnitAuditSnapshot:
    """Represent one read-only view of a unit's on-chain audit data."""

    source: SnapshotSource
    audit_state: AuditState | None = None
    network_name: str = ""
    chain_id: int | None = None
    registry_address: str = ""
    soja_coin_address: str = ""
    chain_unit_id: int | None = None
    unit_active: bool | None = None
    auditor_address: str = ""
    registered_inventory_kg: Decimal | None = None
    last_audit_at: datetime | None = None
    expires_at: datetime | None = None
    report_hash: str = ""
    global_last_audit_at: datetime | None = None
    global_expires_at: datetime | None = None
    global_audits_current: bool | None = None
    active_unit_count: int | None = None
    audit_period_days: int | None = None
    observed_block_number: int | None = None


@dataclass(frozen=True)
class AuditContractContext:
    """Hold the linked contracts and one fixed block for a consistent read."""

    block_number: int
    block_timestamp: int
    registry: Contract
    soja_coin_instance: ContractInstance
    web3: Web3 | None = None


def _registration_attempts(unit: Unit) -> QuerySet[UnitRegistrationAttempt]:
    """Return the saved attempts that could have registered this unit."""

    return (
        UnitRegistrationAttempt.objects.filter(
            unit=unit,
            transaction__company_id=unit.company_id,
            transaction__operation_type=UNIT_REGISTRATION_OPERATION_TYPE,
            transaction__contract__company_id=unit.company_id,
            transaction__contract__kind=ContractInstance.Kind.UNIT_REGISTRY,
        )
        .select_related("unit", "transaction__network", "transaction__contract")
        .order_by("-created_at", "-pk")
    )


def _bytes32(value: object) -> bytes:
    """Convert an ABI bytes32 value to bytes, rejecting unexpected values."""

    if isinstance(value, (bytes, bytearray)) and len(value) == 32:
        return bytes(value)
    if isinstance(value, str) and value.startswith("0x"):
        raw_value = bytes.fromhex(value[2:])
        if len(raw_value) == 32:
            return raw_value
    raise AuditDataMismatch("The UnitRegistry returned an invalid bytes32 value.")


def _datetime_from_timestamp(timestamp: int) -> datetime:
    """Convert an EVM timestamp to an aware UTC datetime."""

    return datetime.fromtimestamp(timestamp, tz=datetime_timezone.utc)


def _base_snapshot(
    source: SnapshotSource,
    attempt: UnitRegistrationAttempt | None = None,
) -> UnitAuditSnapshot:
    """Build a snapshot with the known saved deployment references."""

    if attempt is None:
        return UnitAuditSnapshot(source=source)

    transaction = attempt.transaction
    contract = transaction.contract
    return UnitAuditSnapshot(
        source=source,
        network_name=transaction.network.name,
        chain_id=transaction.network.chain_id,
        registry_address=contract.address_normalized if contract else "",
        chain_unit_id=attempt.unit.chain_unit_id,
    )


def _load_contract_context(
    unit: Unit,
    attempt: UnitRegistrationAttempt,
) -> AuditContractContext:
    """Connect to the saved deployment and verify the registry/SojaCoin link."""

    network = attempt.transaction.network
    registry_instance = attempt.transaction.contract
    if registry_instance is None:
        raise AuditDataMismatch("The confirmed registration has no contract reference.")

    web3 = connect_to_rpc(network)
    latest_block = web3.eth.get_block("latest")
    block_number = int(latest_block["number"])
    block_timestamp = int(latest_block["timestamp"])
    if block_timestamp <= 0:
        raise AuditDataMismatch("The RPC returned an invalid block timestamp.")

    registry_address = Web3.to_checksum_address(registry_instance.address_normalized)
    if not web3.eth.get_code(registry_address, block_identifier=block_number):
        raise AuditDataMismatch("No UnitRegistry contract exists at the saved address.")

    registry = bind_contract_to_web3(web3, registry_instance)
    linked_soja_coin_address = normalize_wallet_address(
        registry.functions.sojaCoin().call(block_identifier=block_number)
    )
    soja_coin_instance = ContractInstance.objects.filter(
        company_id=unit.company_id,
        network_id=network.pk,
        kind=ContractInstance.Kind.SOJA_COIN,
        address_normalized=linked_soja_coin_address,
    ).first()
    if soja_coin_instance is None:
        raise AuditDataMismatch(
            "The UnitRegistry links to an unknown SojaCoin deployment."
        )

    soja_coin_address = Web3.to_checksum_address(soja_coin_instance.address_normalized)
    if not web3.eth.get_code(soja_coin_address, block_identifier=block_number):
        raise AuditDataMismatch("No SojaCoin contract exists at the linked address.")

    soja_coin = bind_contract_to_web3(web3, soja_coin_instance)
    linked_registry_address = normalize_wallet_address(
        soja_coin.functions.unitRegistry().call(block_identifier=block_number)
    )
    if linked_registry_address != registry_instance.address_normalized:
        raise AuditDataMismatch("SojaCoin points to a different UnitRegistry deployment.")

    return AuditContractContext(
        block_number=block_number,
        block_timestamp=block_timestamp,
        registry=registry,
        soja_coin_instance=soja_coin_instance,
        web3=web3,
    )


def _read_snapshot_at_block(
    unit: Unit,
    attempt: UnitRegistrationAttempt,
    context: AuditContractContext,
) -> UnitAuditSnapshot:
    """Read and validate all audit fields against one canonical block number."""

    registry = context.registry
    block_number = context.block_number
    unit_id = unit.chain_unit_id

    if unit_id is None:
        raise AuditDataMismatch("The unit has no saved on-chain identifier.")

    code_bytes = attempt.unit_code.encode("utf-8")
    if not code_bytes or len(code_bytes) > 32:
        raise AuditDataMismatch("The saved unit code cannot be encoded as bytes32.")

    encoded_code = code_bytes.ljust(32, b"\x00")

    try:
        expected_hash = bytes.fromhex(attempt.registration_hash.removeprefix("0x"))
    except ValueError as error:
        raise AuditDataMismatch("The saved unit registration hash is malformed.") from error

    registered_id = int(
        registry.functions.unitIdByCode(encoded_code).call(
            block_identifier=block_number
        )
    )
    if registered_id != unit_id:
        raise AuditDataMismatch("The registered code points to a different unit ID.")

    chain_unit = registry.functions.units(unit_id).call(
        block_identifier=block_number
    )
    if (
        len(chain_unit) != 6
        or _bytes32(chain_unit[0]) != encoded_code
        or _bytes32(chain_unit[1]) != expected_hash
    ):
        raise AuditDataMismatch("The on-chain unit does not match the saved registration.")

    auditor = normalize_wallet_address(
        registry.functions.auditorByUnit(unit_id).call(
            block_identifier=block_number
        )
    )

    registered_inventory_mg = int(chain_unit[3])
    unit_last_audit = int(chain_unit[4])

    global_last_audit = int(
        registry.functions.lastAuditAt().call(block_identifier=block_number)
    )
    active_unit_count = int(
        registry.functions.activeUnitCount().call(block_identifier=block_number)
    )
    audit_period = int(
        registry.functions.AUDIT_PERIOD().call(block_identifier=block_number)
    )
    if audit_period <= 0 or registered_inventory_mg < 0 or active_unit_count < 0:
        raise AuditDataMismatch("The UnitRegistry returned invalid audit values.")

    unit_active = bool(chain_unit[5])

    audit_state, unit_expiry = _get_unit_audit_state(
        is_active=unit_active,
        last_audit_timestamp=unit_last_audit,
        audit_period=audit_period,
        block_timestamp=context.block_timestamp,
    )

    global_expiry = (
        _datetime_from_timestamp(global_last_audit + audit_period)
        if global_last_audit
        else None
    )

    last_report_hash = _bytes32(chain_unit[2])

    return UnitAuditSnapshot(
        source="available",
        audit_state=audit_state,
        network_name=attempt.transaction.network.name,
        chain_id=attempt.transaction.network.chain_id,
        registry_address=attempt.transaction.contract.address_normalized,
        soja_coin_address=context.soja_coin_instance.address_normalized,
        chain_unit_id=unit_id,
        unit_active=unit_active,
        auditor_address="" if auditor == ZERO_ADDRESS else auditor,
        registered_inventory_kg=(
            Decimal(registered_inventory_mg)
            / Decimal(MILLIGRAMS_PER_KILOGRAM)
        ),
        last_audit_at=(
            _datetime_from_timestamp(unit_last_audit) if unit_last_audit else None
        ),
        expires_at=unit_expiry,
        report_hash=(
            ""
            if last_report_hash == ZERO_BYTES32
            else Web3.to_hex(last_report_hash).lower()
        ),
        global_last_audit_at=(
            _datetime_from_timestamp(global_last_audit) if global_last_audit else None
        ),
        global_expires_at=global_expiry,
        global_audits_current=bool(
            registry.functions.allUnitAuditsCurrent().call(
                block_identifier=block_number
            )
        ),
        active_unit_count=active_unit_count,
        audit_period_days=audit_period // (24 * 60 * 60),
        observed_block_number=block_number,
    )


def _get_unit_audit_state(
    *,
    is_active: bool,
    last_audit_timestamp: int,
    audit_period: int,
    block_timestamp: int,
) -> tuple[AuditState, datetime | None]:
    """Classify the unit audit using the contract's inclusive expiry boundary."""

    if not is_active:
        return "inactive", None
    if last_audit_timestamp == 0:
        return "waiting", None

    expiry_timestamp = last_audit_timestamp + audit_period
    expires_at = _datetime_from_timestamp(expiry_timestamp)
    remaining_seconds = expiry_timestamp - block_timestamp
    if block_timestamp > expiry_timestamp:
        return "expired", expires_at
    if remaining_seconds <= NEAR_EXPIRY_SECONDS:
        return "expiring", expires_at
    return "valid", expires_at


def read_unit_audit_snapshot(unit: Unit) -> UnitAuditSnapshot:
    """Read unit audit values from the UnitRegistry that registered the unit.

    The lookup starts from the latest saved registration attempt instead of
    choosing the currently active registry. This keeps the unit ID attached to
    its original deployment, since IDs can repeat across deployments.

    This function never sends a transaction or changes database state.
    """

    if unit.chain_unit_id is None:
        return UnitAuditSnapshot(source="not_registered")

    attempt = _registration_attempts(unit).first()
    if attempt is None:
        return UnitAuditSnapshot(
            source="registration_missing",
            chain_unit_id=unit.chain_unit_id,
        )

    snapshot = _base_snapshot("registration_unconfirmed", attempt)
    transaction = attempt.transaction
    registry_instance = transaction.contract
    network = transaction.network
    if (
        transaction.status != BlockchainTransaction.Status.CONFIRMED
        or transaction.company_id != unit.company_id
        or registry_instance is None
        or registry_instance.company_id != unit.company_id
        or registry_instance.network_id != network.pk
        or registry_instance.kind != ContractInstance.Kind.UNIT_REGISTRY
        or attempt.unit_code != unit.code
        or attempt.registration_hash != unit.registration_hash
    ):
        return snapshot

    if network.chain_id != BNB_TESTNET_CHAIN_ID:
        return replace(snapshot, source="wrong_network")
    if not network.active or not network.rpc_url:
        return replace(snapshot, source="rpc_unavailable")

    try:
        context = _load_contract_context(unit, attempt)
        return _read_snapshot_at_block(unit, attempt, context)
    except (
        AttributeError,
        AuditDataMismatch,
        ConnectionError,
        ImproperlyConfigured,
        IndexError,
        KeyError,
        OSError,
        RequestException,
        TypeError,
        Web3Exception,
        ValueError,
    ) as error:
        logger.warning(
            "Could not read audit state for company=%s unit=%s on network=%s (%s)",
            unit.company_id,
            unit.pk,
            network.pk,
            type(error).__name__,
        )
        source: SnapshotSource = (
            "inconsistent"
            if isinstance(
                error,
                (
                    AttributeError,
                    AuditDataMismatch,
                    IndexError,
                    KeyError,
                    TypeError,
                    ValueError,
                ),
            )
            else "rpc_unavailable"
        )
        return replace(snapshot, source=source)
