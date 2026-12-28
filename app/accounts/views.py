from typing import Any

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, views as auth_views
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import FormView

from .forms import (
    AccountAuthenticationForm,
    AccountPasswordChangeForm,
    AccountPasswordResetForm,
    AccountSetPasswordForm,
    SignupForm,
    UserProfileForm,
)
from .rules.account_access import ActiveAccountRequiredMixin
from .services.signup import register_independent_account
from companies.models import Company
from companies.navigation import (
    get_active_company_memberships,
    get_company_landing_url,
    get_selected_company_membership,
    remember_company_selection,
)


class AccountLoginView(auth_views.LoginView):
    """Authenticate active accounts and redirect only to a safe destination."""

    template_name = "accounts/login.html"
    authentication_form = AccountAuthenticationForm


class SignupView(FormView):
    """Register an independent user, provision their Personal Account, and log them in."""

    form_class = SignupForm
    template_name = "accounts/signup.html"

    def dispatch(
        self,
        request: HttpRequest,
        *args: Any,
        **kwargs: Any,
    ) -> HttpResponse:
        """Redirect already-authenticated users instead of rendering signup again."""
        if request.user.is_authenticated:
            return redirect(settings.LOGIN_REDIRECT_URL)
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form: SignupForm) -> HttpResponse:
        """Atomically create User, Profile, Personal Account, and start session."""
        try:
            user, _personal_company, membership = register_independent_account(
                full_name=form.cleaned_data["full_name"],
                email=form.cleaned_data["email"],
                username=form.cleaned_data["username"],
                password=form.cleaned_data["password1"],
                phone=form.cleaned_data.get("phone", ""),
            )
        except ValidationError as error:
            for field_name, error_messages in getattr(error, "message_dict", {}).items():
                target = "password1" if field_name == "password" else field_name
                if target not in form.fields:
                    target = None
                for message in error_messages:
                    form.add_error(target, message)
            if not getattr(error, "message_dict", None):
                for message in error.messages:
                    form.add_error(None, message)
            return self.form_invalid(form)

        login(self.request, user)
        remember_company_selection(self.request, membership)
        messages.success(
            self.request,
            _("Conta Pessoal criada com sucesso!"),
        )
        return redirect(get_company_landing_url(membership))


class AccountLogoutView(auth_views.LogoutView):
    """End sessions through Django's CSRF-protected POST logout."""

    http_method_names = ("post", "options")
    next_page = reverse_lazy("accounts:login")


class ProfileView(ActiveAccountRequiredMixin, View):
    """Display and update the current user's own profile."""

    def get_context_data(
        self,
        request: HttpRequest,
        form: UserProfileForm,
    ) -> dict[str, Any]:
        """Build profile company context from the active navigation choice."""

        memberships = list(get_active_company_memberships(request.user))
        membership = get_selected_company_membership(request, memberships)
        if len(memberships) > 1 and membership is None:
            company_name = _("Selecione uma empresa")
            role_label = _("Selecione uma empresa")
        elif not memberships:
            company_name = _("Nenhuma empresa vinculada")
            role_label = _("Nenhuma empresa vinculada")
        else:
            company_name = ""
            role_label = _("Sem função atribuída")
        if membership:
            company_name = membership.company.trade_name or membership.company.legal_name
            active_roles = [role for role in membership.roles.all() if role.active]
            if active_roles:
                role_label = active_roles[0].get_role_display()
        return {
            "form": form,
            "active_membership": membership,
            "is_personal_workspace": bool(
                membership and membership.company.workspace_type == Company.WorkspaceType.PERSONAL
            ),
            "company_name": company_name,
            "primary_role_label": role_label,
        }

    def get(self, request: HttpRequest) -> HttpResponse:
        """Display the current profile."""
        form = UserProfileForm(instance=request.user.profile)
        return render(request, "accounts/profile.html", self.get_context_data(request, form))

    def post(self, request: HttpRequest) -> HttpResponse:
        """Validate and save permitted profile fields."""
        form = UserProfileForm(request.POST, instance=request.user.profile)
        if form.is_valid():
            form.save()
            messages.success(request, "Perfil atualizado com sucesso.")
            return redirect("accounts:profile")
        return render(request, "accounts/profile.html", self.get_context_data(request, form))


class AccountPasswordChangeView(ActiveAccountRequiredMixin, auth_views.PasswordChangeView):
    """Change the current user's password after confirming the old one."""

    form_class = AccountPasswordChangeForm
    template_name = "accounts/password_change.html"
    success_url = reverse_lazy("accounts:password_change_done")


class AccountPasswordChangeDoneView(ActiveAccountRequiredMixin, auth_views.PasswordChangeDoneView):
    """Show confirmation after a successful password change."""
    template_name = "accounts/password_change_done.html"


class AccountPasswordResetView(auth_views.PasswordResetView):
    """Send a reset link for eligible users without revealing account existence."""

    form_class = AccountPasswordResetForm
    template_name = "accounts/password_reset.html"
    email_template_name = "accounts/password_reset_email.txt"
    subject_template_name = "accounts/password_reset_subject.txt"
    success_url = reverse_lazy("accounts:password_reset_done")


class AccountPasswordResetDoneView(auth_views.PasswordResetDoneView):
    """Show the same response whether or not the address exists."""
    template_name = "accounts/password_reset_done.html"


class AccountPasswordResetConfirmView(auth_views.PasswordResetConfirmView):
    """Validate the expiring reset token and set a new password."""

    form_class = AccountSetPasswordForm
    template_name = "accounts/password_reset_confirm.html"
    success_url = reverse_lazy("accounts:password_reset_complete")


class AccountPasswordResetCompleteView(auth_views.PasswordResetCompleteView):
    """Show confirmation and a link back to login."""
    template_name = "accounts/password_reset_complete.html"
