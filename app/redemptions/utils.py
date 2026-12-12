"""Session-token and display helpers for the redemptions app."""

from __future__ import annotations

import json
import logging
from typing import Any

from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.http import HttpRequest, JsonResponse
from django.utils.translation import gettext as _
from web3.exceptions import Web3Exception

from participants.models import Participant, ParticipantAcceptanceLink

from .models import RedemptionAttempt, RedemptionParticipantLink


logger = logging.getLogger(__name__)


def raw_session_token_candidate(request: HttpRequest, *, redemption_id: int) -> str | None:
    """Read any candidate bearer secret stored in the current operator session."""

    stored = request.session.get(session_token_key(redemption_id))
    if isinstance(stored, dict) and isinstance(stored.get("token"), str):
        return stored["token"]
    return None


def parse_request_data(request: HttpRequest) -> dict[str, Any]:
    """Parse either JSON body or standard POST form fields as a flat dict."""

    if request.content_type == "application/json":
        try:
            payload = json.loads(request.body or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise ValidationError(_("Os dados enviados não formam um JSON válido.")) from error
        if not isinstance(payload, dict):
            raise ValidationError(_("Os dados enviados devem ser um objeto JSON."))
        return payload
    return request.POST.dict()


def parse_positive_int(value: object, label: str) -> int:
    """Convert a browser input into a strictly positive integer."""

    try:
        number = int(str(value))
    except (TypeError, ValueError) as error:
        raise ValidationError(_("Informe um %(label)s válido.") % {"label": label}) from error
    if number < 1:
        raise ValidationError(_("Informe um %(label)s positivo.") % {"label": label})
    return number


def json_error_response(error: Exception) -> JsonResponse:
    """Translate domain and RPC exceptions into safe JSON error responses."""

    if isinstance(error, PermissionDenied):
        return JsonResponse({"error": str(error) or _("Ação não autorizada.")}, status=403)
    if isinstance(error, ValidationError):
        if hasattr(error, "message_dict"):
            text_parts = [
                str(msg)
                for items in error.message_dict.values()
                for msg in items
            ]
        else:
            text_parts = [str(msg) for msg in error.messages]
        return JsonResponse(
            {"error": " ".join(text_parts) or _("Confira os dados enviados.")},
            status=400,
        )
    if isinstance(error, (ConnectionError, ImproperlyConfigured, Web3Exception)):
        logger.warning("Redemption blockchain operation RPC failure: %s", error)
        return JsonResponse(
            {"error": _("Não foi possível consultar a rede agora. Sua tentativa foi preservada.")},
            status=502,
        )
    raise error


def attempt_payload(attempt: RedemptionAttempt) -> dict[str, Any]:
    """Serialize public-safe attempt state for MetaMask flow polling."""

    tx = attempt.transaction
    return {
        "attempt_id": attempt.pk,
        "transaction_id": tx.pk,
        "status": tx.status,
        "transaction_hash": tx.transaction_hash,
        "submission_started": attempt.submission_started_at is not None,
        "is_open": attempt.is_open,
    }


def session_token_key(redemption_id: int) -> str:
    """Build the session key storing the one-time bearer secret for this draft."""

    return f"redemption_link_token_{redemption_id}"


def store_session_link_token(
    request: HttpRequest,
    *,
    redemption_id: int,
    link_id: int,
    raw_token: str,
) -> None:
    """Keep the newly generated bearer secret in the operator session for immediate copying."""

    request.session[session_token_key(redemption_id)] = {
        "link_id": link_id,
        "token": raw_token,
    }


def read_session_link_token(
    request: HttpRequest,
    *,
    redemption_id: int,
    active_link: RedemptionParticipantLink | None,
) -> str | None:
    """Return the active raw token only when it matches the active DB link in this session."""

    if active_link is None:
        return None
    stored = request.session.get(session_token_key(redemption_id))
    if (
        isinstance(stored, dict)
        and stored.get("link_id") == active_link.pk
        and isinstance(stored.get("token"), str)
    ):
        return stored["token"]
    return None


def clear_session_link_token(request: HttpRequest, *, redemption_id: int) -> None:
    """Drop any cached bearer token once the redemption link is revoked or canceled."""

    request.session.pop(session_token_key(redemption_id), None)


def short_wallet(address: str) -> str:
    """Abbreviate an EVM wallet address for compact table and card display."""

    if not address or len(address) < 12:
        return address
    return f"{address[:6]}…{address[-4:]}"


def get_participant_email_choices(participant: Participant) -> list[tuple[str, str]]:
    """Build deduplicated select choices from the participant's primary and prior link emails."""

    choices: list[tuple[str, str]] = []
    seen: set[str] = set()

    primary = (participant.email or "").strip().casefold()
    if primary:
        seen.add(primary)
        choices.append((primary, _("%(email)s (Principal)") % {"email": primary}))

    redemption_emails = (
        RedemptionParticipantLink.objects.filter(redemption__participant=participant)
        .exclude(email_recipient="")
        .order_by("-email_sent_at", "-created_at")
        .values_list("email_recipient", flat=True)
    )
    acceptance_emails = (
        ParticipantAcceptanceLink.objects.filter(terms__participant=participant)
        .exclude(email_recipient="")
        .order_by("-email_sent_at", "-created_at")
        .values_list("email_recipient", flat=True)
    )

    for candidate in (*redemption_emails, *acceptance_emails):
        normalized = (candidate or "").strip().casefold()
        if normalized and normalized not in seen:
            seen.add(normalized)
            choices.append((normalized, normalized))

    return choices
