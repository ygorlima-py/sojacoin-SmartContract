"""Compose and send company invitation emails through Django's email backend."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from django.conf import settings
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.utils.translation import gettext as _

from ..models import CompanyInvitation
from ..rules.permissions import summarize_invitation_permissions


def send_company_invitation_email(
    *,
    invitation: CompanyInvitation,
    invitation_url: str,
    inviter_name: str,
    unit_accesses: Sequence[dict[str, Any]],
) -> int:
    """Render the invitation message and send it using configured Django mail."""

    summary = summarize_invitation_permissions(invitation)
    context = {
        "company_name": invitation.company.trade_name or invitation.company.legal_name,
        "recipient_email": invitation.email,
        "inviter_name": inviter_name,
        "visibility_label": summary["scope_label"],
        "unit_names": summary["unit_names"],
        "action_labels": summary["actions"],
        "role_names": [
            invitation_role.get_role_display()
            for invitation_role in invitation.roles.order_by("role")
        ],
        "unit_accesses": unit_accesses,
        "invitation_url": invitation_url,
        "expires_at": invitation.expires_at,
    }
    message = render_to_string("companies/emails/member_invitation.txt", context)
    subject = _("[Teste SojaCoin] Convite para %(company)s") % {
        "company": context["company_name"]
    }

    return send_mail(
        subject=subject,
        message=message,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[invitation.email],
        fail_silently=False,
    )
