"""Public issuance-batch services and compatibility exports.

Implementations are organized by lifecycle phase while existing callers can
continue importing service functions from this package.
"""

from .common import (
    PreparedBatchAction,
    BatchTransactionResult,
    calculate_summary_hash,
    _load_receipt,
    _load_batch,
    _get_attempt,
    _active_batch_row,
    _unresolved_batch_row,
    get_issuance_candidate_receipts,
    _get_live_receipt_operation,
    _active_contracts,
    _get_contracts,
    _verified_operator_wallet,
    _validate_unit_registration,
    _read_chain_deposit,
    _validate_deposit_snapshot,
    _validate_issuer,
    _preflight_create_call,
    _active_attempt,
    _has_open_participant_attempt,
    _action_status,
    _prepared_action,
    _batch_deposit_ids,
    _restore_batch_after_revert,
    LINK_LIFETIME,
    HEX_BYTES_RE,
    REQUIRED_RECEIPT_CALLS,
    ACTIVE_BATCH_STATUSES,
)
from .creation import (
    prepare_issuance_batch,
)
from .links import (
    create_approval_link,
    cancel_approval_link,
    get_approval_link,
)
from .approval import (
    _get_batch_chain,
    _check_pending_batch,
    prepare_participant_approval_and_issue,
)
from .cancellation import (
    _allowed_cancel_senders,
    prepare_batch_cancellation,
)
from .transactions import (
    _attempt_authorization,
    mark_batch_action_started,
    reject_batch_action,
    _verify_transaction,
    register_batch_transaction_hash,
)
from .confirmation import (
    _event_address,
    _event_hash,
    _event_integer,
    _validate_created_event_state,
    _validate_canceled_event_state,
    _validate_automatic_issuance_events,
    _make_batch_event_handler,
    _mark_attempt_closed,
    _mark_batch_for_review,
    confirm_batch_transaction,
)
from .presentation import (
    get_receipt_issuance_context,
    _format_token_units,
    get_batch_issuance_display,
    get_batch_status_label,
)

from companies.rules.role_access import require_issuance_access
