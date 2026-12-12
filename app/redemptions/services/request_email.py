"""Send redemption request links to participants through Django's mail backend."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from smtplib import SMTPException

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import transaction as db_transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from companies.rules.company_access import get_membership_for_user, require_active_company
from participants.models import Participant

from ..models import Redemption, RedemptionParticipantLink
from .creation import LINK_LIFETIME


class RedemptionEmailDeliveryError(RuntimeError):
    """Represent a delivery failure reported by the configured email backend."""


@dataclass(frozen=True)
class SentRedemptionRequestEmail:
    """Bundle the sent link record, raw URL token and whether the active token was reused."""

    link: RedemptionParticipantLink
    raw_token: str
    reused_existing: bool


def _clean_recipient_email(raw_email: str, participant: Participant) -> str:
    """Normalize and validate one participant recipient email address."""

    candidate = (raw_email or "").strip().casefold()
    if not candidate:
        raise ValidationError(_("Informe o e-mail do participante antes de enviar o link."))
    try:
        return Participant._meta.get_field("email").clean(candidate, participant)
    except ValidationError as error:
        raise ValidationError(_("Informe um e-mail válido para o participante.")) from error


def send_redemption_request_email(
    *,
    user: AbstractBaseUser,
    company_id: int,
    redemption_id: int,
    email: str,
    public_base_url: str,
    session_raw_token: str | None = None,
) -> SentRedemptionRequestEmail:
    """Email the participant signing link, reusing the active session token when possible.

    When the active bearer token from the operator's session still matches an open,
    unexpired link, that same link is sent so copy-paste and email stay synchronized.
    Otherwise, existing open links are revoked and a fresh 7-day token is issued inside
    an atomic block that rolls back if the email backend rejects delivery.
    """

    if not (public_base_url or "").strip():
        raise ValidationError(_("Configure um endereço público para gerar o link do participante."))

    membership = get_membership_for_user(user, company_id)
    require_active_company(membership)

    now = timezone.now()
    with db_transaction.atomic():
        redemption = (
            Redemption.objects.select_for_update()
            .select_related("company", "unit", "participant")
            .filter(pk=redemption_id, company_id=company_id)
            .first()
        )
        if redemption is None:
            raise ValidationError(_("O pedido de resgate não foi encontrado nesta empresa."))
        if (
            redemption.status != Redemption.Status.AWAITING_PARTICIPANT
            or redemption.chain_redemption_id is not None
        ):
            raise ValidationError(
                _("O link só pode ser enviado por e-mail enquanto o pedido aguarda o participante.")
            )

        participant = Participant.objects.select_for_update().get(pk=redemption.participant_id)
        clean_email = _clean_recipient_email(email, participant)
        
        if not participant.email:
            participant.email = clean_email
            participant.save(update_fields=("email", "updated_at"))

        open_links = list(
            RedemptionParticipantLink.objects.select_for_update()
            .filter(
                redemption=redemption,
                purpose=RedemptionParticipantLink.Purpose.REQUEST_REDEMPTION,
                used_at__isnull=True,
                canceled_at__isnull=True,
            )
            .order_by("-created_at", "-pk")
        )

        session_hash = (
            hashlib.sha256(session_raw_token.encode("utf-8")).hexdigest()
            if session_raw_token
            else None
        )
        reusable_link = next(
            (
                item
                for item in open_links
                if item.expires_at > now and session_hash and item.token_hash == session_hash
            ),
            None,
        )

        if reusable_link is not None and session_raw_token:
            target_link = reusable_link
            raw_token = session_raw_token
            reused_existing = True
        
        else:
            for stale_link in open_links:
                stale_link.canceled_at = now
                stale_link.save(update_fields=("canceled_at", "updated_at"))
        
            raw_token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
            target_link = RedemptionParticipantLink(
                redemption=redemption,
                purpose=RedemptionParticipantLink.Purpose.REQUEST_REDEMPTION,
                token_hash=token_hash,
                expires_at=now + LINK_LIFETIME,
                created_by=user,
            )
            target_link.save()
            reused_existing = False

        relative_url = reverse("redemptions:participant_request", kwargs={"token": raw_token})
        request_url = f"{public_base_url.rstrip('/')}{relative_url}"
        company_name = redemption.company.trade_name or redemption.company.legal_name
        amount_sjc = redemption.requested_amount_decimal
        message = render_to_string(
            "redemptions/emails/redemption_request.txt",
            {
                "participant": participant,
                "company_name": company_name,
                "unit_name": redemption.unit.name,
                "kind_label": redemption.get_kind_display(),
                "amount_sjc": amount_sjc,
                "mass_kg": amount_sjc * 60,
                "holder_address": redemption.holder_address,
                "request_url": request_url,
                "expires_at": target_link.expires_at,
            },
        )
        subject = _("Link para solicitação de resgate no SojaCoin")
        
        try:
            sent_count = send_mail(
                subject=subject,
                message=message,
                from_email=None,
                recipient_list=[clean_email],
                fail_silently=False,
            )
        
        except (OSError, SMTPException) as error:
            raise RedemptionEmailDeliveryError(
                _("Não foi possível enviar o e-mail pelo servidor configurado. Confira as configurações de e-mail.")
            ) from error
        
        if sent_count < 1:
            raise RedemptionEmailDeliveryError(
                _("O servidor de e-mail não confirmou o envio da mensagem.")
            )

        target_link.email_recipient = clean_email
        target_link.email_sent_at = timezone.now()
        target_link.save(update_fields=("email_recipient", "email_sent_at", "updated_at"))

    return SentRedemptionRequestEmail(
        link=target_link,
        raw_token=raw_token,
        reused_existing=reused_existing,
    )
