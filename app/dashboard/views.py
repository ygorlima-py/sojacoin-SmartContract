"""Company home page views."""

from typing import Any

from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest
from django.shortcuts import render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import TemplateView

from accounts.models import UserWallet, WalletVerificationChallenge
from companies.rules.company_access import CompanyAccessMixin

from .services import build_home_snapshot, resolve_wallet_onboarding_network


def wallet_onboarding_dismissal_key(company_id: int, membership_id: int) -> str:
    """Build a session key scoped to this company membership."""

    return f"wallet_onboarding_dismissed:{company_id}:{membership_id}"


class CompanyHomeView(CompanyAccessMixin, TemplateView):
    """Show an authorized member a read-only summary of company operations."""

    template_name = "dashboard/home.html"

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Add only the records and actions allowed by this membership."""

        context = super().get_context_data(**kwargs)
        context["home"] = build_home_snapshot(self.company, self.membership)
        return context


class WalletOnboardingView(CompanyAccessMixin, View):
    """Serve the first-login wallet prompt and its server-verified success state.

    The wallet signature remains an off-chain account verification. This view
    reuses the existing account challenge endpoints and never creates a
    blockchain transaction.
    """

    template_name = "dashboard/_wallet_onboarding.html"

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        """Return the HTMX prompt only when this member still needs verification."""

        if not self._is_htmx(request):
            return HttpResponseBadRequest("This endpoint requires an HTMX request.")

        if (
            not self.company.active
            or self._is_dismissed(request)
            or self._has_verified_wallet()
        ):
            return HttpResponse(status=204)

        return self._render_widget(request)

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        """Dismiss the prompt or render success after checking a consumed challenge."""

        if not self._is_htmx(request):
            return HttpResponseBadRequest("This endpoint requires an HTMX request.")

        action = request.POST.get("action")
        if action == "dismiss":
            request.session[self._session_key()] = True
            return HttpResponse()
        if action != "complete":
            return HttpResponseBadRequest("Unknown wallet onboarding action.")

        network, network_state = resolve_wallet_onboarding_network(self.membership)
        if not network or network_state != "ready":
            return self._render_widget(
                request,
                error_message=str(
                    _("A rede da unidade mudou. Atualize a página e tente novamente.")
                ),
            )

        try:
            challenge_id = int(request.POST.get("challenge_id", ""))
        except (TypeError, ValueError):
            challenge_id = 0

        challenge = (
            WalletVerificationChallenge.objects.select_related(
                "user_wallet__wallet",
            )
            .filter(
                pk=challenge_id,
                user_wallet__user=request.user,
                user_wallet__verification_status=UserWallet.VerificationStatus.VERIFIED,
                user_wallet__wallet__active=True,
                chain_id=network.chain_id,
                status=WalletVerificationChallenge.Status.CONSUMED,
            )
            .first()
        )
        if challenge is None:
            return self._render_widget(
                request,
                error_message=str(
                    _("A verificação não foi confirmada. Conecte e tente novamente.")
                ),
            )

        return render(
            request,
            self.template_name,
            {
                "company": self.company,
                "is_success": True,
                "complete_url": reverse(
                    "dashboard:wallet_onboarding",
                    kwargs={"company_id": self.company.pk},
                ),
            },
        )

    def _render_widget(
        self,
        request: HttpRequest,
        *,
        error_message: str = "",
    ) -> HttpResponse:
        """Render the prompt with a resolved network or a clear setup state."""

        network, network_state = resolve_wallet_onboarding_network(self.membership)
        return render(
            request,
            self.template_name,
            {
                "company": self.company,
                "network": network,
                "network_state": network_state,
                "error_message": error_message,
                "challenge_url": reverse("accounts:wallet_challenge_create"),
                "verify_url": reverse("accounts:wallet_challenge_verify"),
                "complete_url": reverse(
                    "dashboard:wallet_onboarding",
                    kwargs={"company_id": self.company.pk},
                ),
            },
        )

    def _has_verified_wallet(self) -> bool:
        """Return whether the user already has an active verified wallet link."""

        return UserWallet.objects.filter(
            user=self.request.user,
            wallet__active=True,
            verification_status=UserWallet.VerificationStatus.VERIFIED,
        ).exists()

    def _session_key(self) -> str:
        """Return this member's session-only dismissal key."""

        return wallet_onboarding_dismissal_key(self.company.pk, self.membership.pk)

    def _is_dismissed(self, request: HttpRequest) -> bool:
        """Return whether the user dismissed this prompt in the current session."""

        return bool(request.session.get(self._session_key()))

    @staticmethod
    def _is_htmx(request: HttpRequest) -> bool:
        """Require HTMX so the fragment cannot be opened as a standalone page."""

        return request.headers.get("HX-Request", "").lower() == "true"
