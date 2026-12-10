"""Send participant acceptance links through the configured Django mail backend."""

from __future__ import annotations

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import transaction as db_transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from companies.rules.role_access import require_registration_access

from ..models import Participant, ParticipantAcceptanceLink, ParticipantTerms
from .links import create_participant_acceptance_link


class ParticipantAcceptanceEmailDeliveryError(RuntimeError):
    """Represent a failure reported by the configured Django email backend."""


def send_participant_acceptance_email(
    *,
    user: AbstractBaseUser,
    company_id: int,
    participant_id: int,
    email: str,
    public_base_url: str,
) -> ParticipantAcceptanceLink:
    """Create and email a fresh acceptance link after the proposal is confirmed.

    The link token is included only in the email body. The database stores its
    digest, the delivery address and the time the configured backend accepted it.
    An existing usable link is canceled only after the new message is accepted.
    """

    recipient_email = (email or "").strip().casefold()
    if not recipient_email:
        raise ValidationError(_("Informe o e-mail do participante antes de enviar o link."))
    
    if not public_base_url.strip():
        raise ValidationError(_("Configure um endereço público para gerar o link de aceite."))

    require_registration_access(user, company_id)
    with db_transaction.atomic():
        try:
            terms = (
                ParticipantTerms.objects.select_for_update()
                .select_related("participant__company")
                .get(
                    participant_id=participant_id,
                    participant__company_id=company_id,
                )
            )
        except ParticipantTerms.DoesNotExist as error:
            raise ValidationError(_("O termo do participante não foi encontrado.")) from error

        participant = terms.participant
        try:
            clean_email = Participant._meta.get_field("email").clean(
                recipient_email,
                participant,
            )
        except ValidationError as error:
            raise ValidationError(_("Informe um e-mail válido para o participante.")) from error
        participant.email = clean_email
        participant.save(update_fields=("email", "updated_at"))

        existing_links = list(
            ParticipantAcceptanceLink.objects.select_for_update().filter(
                terms=terms,
                used_at__isnull=True,
                canceled_at__isnull=True,
            )
        )
        link, raw_token = create_participant_acceptance_link(
            user=user,
            company_id=company_id,
            participant_id=participant_id,
            terms_id=terms.pk,
            replace_existing=False,
        )
        relative_url = reverse("participants:accept", kwargs={"token": raw_token})
        acceptance_url = f"{public_base_url.rstrip('/')}{relative_url}"
        company_name = participant.company.trade_name or participant.company.legal_name
        message = render_to_string(
            "participants/emails/participant_acceptance.txt",
            {
                "participant": participant,
                "company_name": company_name,
                "acceptance_url": acceptance_url,
                "expires_at": link.expires_at,
            },
        )
        subject = _("Link para aceite do cadastro no SojaCoin")
        try:
            sent_count = send_mail(
                subject=subject,
                message=message,
                from_email=None,
                recipient_list=[recipient_email],
                fail_silently=False,
            )
        except Exception as error:
            raise ParticipantAcceptanceEmailDeliveryError(
                _("O backend de e-mail não conseguiu processar a mensagem.")
            ) from error
        if sent_count != 1:
            raise ParticipantAcceptanceEmailDeliveryError(
                _("O backend de e-mail não confirmou o processamento da mensagem.")
            )

        now = timezone.now()
        for old_link in existing_links:
            old_link.canceled_at = now
            old_link.save(update_fields=("canceled_at", "updated_at"))
        link.email_recipient = recipient_email
        link.email_sent_at = now
        link.save(update_fields=("email_recipient", "email_sent_at", "updated_at"))

    return link
