"""Send issuance-batch signature links through Django's configured email backend."""

from __future__ import annotations

from django.conf import settings
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.utils.translation import gettext as _


def send_batch_approval_email(*, email: str, link: str, batch_id: int) -> int:
    """Email the participant the link used to sign an issuance batch."""

    message = render_to_string(
        "issuance_batches/emails/batch_approval.txt",
        {"approval_url": link},
    )
    subject = _("Solicitação de assinatura do lote #%(batch_id)s") % {
        "batch_id": batch_id
    }
    return send_mail(
        subject=subject,
        message=message,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[email],
        fail_silently=False,
    )
