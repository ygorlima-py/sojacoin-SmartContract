from collections.abc import Mapping
from smtplib import SMTPException
from typing import Any, TypedDict

from django.conf import settings
from django.contrib.auth import login
from django.contrib import messages
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.db.models import OuterRef, Prefetch, QuerySet, Subquery
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseRedirect,
    JsonResponse,
)
from django.urls import reverse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import urlencode
from django.utils.translation import gettext_lazy as _
from django.views.generic import (
    CreateView,
    DetailView,
    FormView,
    ListView,
    TemplateView,
    UpdateView,
    View,
)
from accounts.rules.account_access import ActiveAccountRequiredMixin, is_active_account

from .forms import (
    BusinessWorkspaceForm,
    CompanyForm,
    CompanyInvitationAcceptanceForm,
    CompanyInvitationForm,
    MemberPermissionsForm,
    MembershipRoleForm,
    PortfolioTransferForm,
    UnitAccessForm,
    UnitForm,
)
from .models import (
    AccessChange,
    Company,
    CompanyInvitation,
    CompanyMembership,
    MembershipRole,
    Unit,
    UnitAccess,
)
from .rules.company_access import (
    CompanyAccessMixin,
    CompanyAdministratorRequiredMixin,
    CorporateAdministratorRequiredMixin,
    has_administrator_role,
)
from .rules.permissions import (
    summarize_invitation_permissions,
    summarize_membership_permissions,
)
from .rules.role_access import require_administrator_access, require_role_grant_access
from .navigation import (
    get_active_company_memberships,
    get_company_landing_url,
    get_selected_company_membership,
    remember_company_selection,
    select_company_for_user,
)
from .services.access_history import (
    deactivate_membership,
    grant_membership_role,
    reactivate_membership,
    revoke_membership_role,
    set_unit_access,
    update_member_permissions,
)
from .services.invitations import create_and_send_company_invitation, resend_company_invitation
from .services.ownership import (
    get_portfolio_summary_for_company,
    get_portfolio_summary_for_user,
    transfer_user_portfolio,
)
from .services.invitation_acceptance import (
    accept_company_invitation,
    find_account_by_email,
    get_company_invitation,
)
from .services.unit_registration import save_unit_registration
from .services.workspaces import (
    create_business_workspace,
    migrate_to_business_workspace,
)


def _attach_validation_errors(form: Any, error: ValidationError) -> None:
    """Attach Django ValidationError field or non-field messages onto a form."""
    message_dict = getattr(error, "message_dict", None)
    if message_dict:
        for field_name, error_messages in message_dict.items():
            target = field_name if field_name in form.fields else None
            for message in error_messages:
                form.add_error(target, message)
        return
    for message in error.messages:
        form.add_error(None, message)


class CompanyListView(ActiveAccountRequiredMixin, TemplateView):
    """Choose a company when needed and enter the dashboard when unambiguous."""

    template_name = "companies/company_list.html"
    memberships: list[CompanyMembership]

    def get(
        self,
        request: HttpRequest,
        *args: Any,
        **kwargs: Any,
    ) -> HttpResponse:
        """Auto-open a sole or remembered membership; otherwise show choices."""

        self.memberships = list(get_active_company_memberships(request.user))
        selected_membership = get_selected_company_membership(
            request,
            self.memberships,
        )
        if selected_membership is not None:
            remember_company_selection(request, selected_membership)
            return redirect(get_company_landing_url(selected_membership))

        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Provide all active memberships for the explicit company chooser."""

        context = super().get_context_data(**kwargs)
        context["memberships"] = self.memberships
        return context


class CompanyCreateView(ActiveAccountRequiredMixin, FormView):
    """Create a new Business Account workspace while keeping any Personal Account intact."""

    form_class = BusinessWorkspaceForm
    template_name = "companies/business_create.html"

    def form_valid(self, form: BusinessWorkspaceForm) -> HttpResponse:
        """Provision the corporate workspace and switch the user directly into it."""
        try:
            _company, membership = create_business_workspace(
                user=self.request.user,
                legal_name=form.cleaned_data["legal_name"],
                trade_name=form.cleaned_data["trade_name"],
                cnpj=form.cleaned_data["cnpj"],
            )
        except ValidationError as error:
            _attach_validation_errors(form, error)
            return self.form_invalid(form)

        remember_company_selection(self.request, membership)
        messages.success(self.request, _("Conta empresarial criada com sucesso."))
        return redirect(get_company_landing_url(membership))


class CompanySelectView(ActiveAccountRequiredMixin, View):
    """Validate a company choice and send the member to its dashboard."""

    http_method_names = ("get",)

    def get(self, request: HttpRequest, company_id: int) -> HttpResponseRedirect:
        """Store only a membership owned by the current account."""

        membership = select_company_for_user(request, company_id)
        return redirect(get_company_landing_url(membership))


class CompanyDetailView(CompanyAccessMixin, TemplateView):
    """Display a company only after validating the URL against membership."""

    template_name = "companies/company_detail.html"

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Expose the edit-link state without using it as authorization."""

        context = super().get_context_data(**kwargs)
        context["can_edit"] = has_administrator_role(self.membership)
        context["is_personal_workspace"] = (
            self.company.workspace_type == Company.WorkspaceType.PERSONAL
        )
        return context


class CompanyUpdateView(CompanyAdministratorRequiredMixin, UpdateView):
    """Allow an active company administrator to edit corporate identity data."""

    model = Company
    form_class = CompanyForm
    template_name = "companies/company_form.html"
    context_object_name = "company"

    def dispatch(
        self,
        request: HttpRequest,
        *args: Any,
        **kwargs: Any,
    ) -> HttpResponse:
        """Redirect Personal Accounts to the user's profile; corporate accounts edit Company."""
        return super().dispatch(request, *args, **kwargs)

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if self.company.workspace_type == Company.WorkspaceType.PERSONAL:
            return redirect("accounts:profile")
        return super().get(request, *args, **kwargs)

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if self.company.workspace_type == Company.WorkspaceType.PERSONAL:
            return redirect("accounts:profile")
        return super().post(request, *args, **kwargs)

    def get_object(self, queryset: QuerySet[Company] | None = None) -> Company:
        """Return the company loaded by the membership-scoped context."""

        return self.company

    def get_success_url(self) -> str:
        """Return to the same company after a successful update."""

        return reverse("companies:detail", kwargs={"company_id": self.company.pk})

    def form_valid(self, form: CompanyForm) -> HttpResponse:
        """Save the form and show a confirmation on the next page."""

        response = super().form_valid(form)
        messages.success(self.request, "Dados da empresa atualizados com sucesso.")
        return response


class CompanyMigrateToBusinessView(CompanyAdministratorRequiredMixin, FormView):
    """Promote an existing Personal Account to a Business Account while preserving all data."""

    form_class = BusinessWorkspaceForm
    template_name = "companies/migrate_to_business.html"

    def dispatch(
        self,
        request: HttpRequest,
        *args: Any,
        **kwargs: Any,
    ) -> HttpResponse:
        """Validate administrator access via mixin and bounce already-corporate accounts."""
        response = super().dispatch(request, *args, **kwargs)
        return response

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        """Redirect away if this workspace is already a Business Account."""
        if self.company.workspace_type != Company.WorkspaceType.PERSONAL:
            return redirect("companies:detail", company_id=self.company.pk)
        return super().get(request, *args, **kwargs)

    def get_form_kwargs(self) -> dict[str, Any]:
        """Allow corporate CNPJ uniqueness checks to ignore the migrating row."""
        kwargs = super().get_form_kwargs()
        kwargs["exclude_company_id"] = self.company.pk
        return kwargs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Provide the validated workspace to the migration template."""
        context = super().get_context_data(**kwargs)
        context.update(
            {
                "company": self.company,
                "membership": self.membership,
            }
        )
        return context

    def form_valid(self, form: BusinessWorkspaceForm) -> HttpResponse:
        """Execute atomic promotion and redirect to the upgraded Business Account."""
        try:
            migrate_to_business_workspace(
                membership=self.membership,
                legal_name=form.cleaned_data["legal_name"],
                trade_name=form.cleaned_data["trade_name"],
                cnpj=form.cleaned_data["cnpj"],
                actor=self.request.user,
            )
        except ValidationError as error:
            _attach_validation_errors(form, error)
            return self.form_invalid(form)

        messages.success(self.request, _("Conta migrada para Conta Empresarial."))
        return redirect("companies:detail", company_id=self.company.pk)


class MemberListView(CompanyAccessMixin, ListView):
    """List the selected company's memberships and their active roles."""

    model = CompanyMembership
    template_name = "companies/member_list.html"
    context_object_name = "members"

    def get_queryset(self) -> QuerySet[CompanyMembership]:
        """Show administrators the team and other members only their own row."""

        queryset = CompanyMembership.objects.filter(company=self.company)
        if not has_administrator_role(self.membership):
            queryset = queryset.filter(pk=self.membership.pk)

        return (
            queryset
            .select_related("user", "user__profile")
            .prefetch_related(
                Prefetch(
                    "roles",
                    queryset=MembershipRole.objects.filter(active=True),
                    to_attr="active_roles",
                ),
                Prefetch(
                    "unit_accesses",
                    queryset=UnitAccess.objects.filter(active=True).select_related("unit"),
                    to_attr="active_unit_accesses",
                ),
            )
            .order_by("-active", "user__username")
        )

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Expose the administrator-only add-member action state and plain summaries."""

        context = super().get_context_data(**kwargs)
        can_manage_team = has_administrator_role(self.membership)
        context["can_manage_team"] = can_manage_team
        portfolio_counts = (
            get_portfolio_summary_for_company(self.company)
            if can_manage_team
            else {}
        )
        for member in context["members"]:
            member.permission_summary = summarize_membership_permissions(member)
            member.portfolio_total = portfolio_counts.get(member.user_id, {}).get("total", 0)
        return context


class MemberCreateView(CorporateAdministratorRequiredMixin, FormView):
    """Create a company invitation and print its email through Django's backend."""

    corporate_only_message = (
        "Contas pessoais não permitem convidar membros. Migre para Conta Empresarial."
    )
    form_class = CompanyInvitationForm
    template_name = "companies/member_form.html"

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Show current invitations to the administrator who can resend them."""

        context = super().get_context_data(**kwargs)
        context["pending_invitations"] = CompanyInvitation.objects.filter(
            company=self.company,
            status=CompanyInvitation.Status.PENDING,
            expires_at__gt=timezone.now(),
        ).order_by("-email_sent_at", "-created_at")
        return context

    def get_form_kwargs(self) -> dict[str, Any]:
        """Pass the validated company and actor without trusting submitted IDs."""

        kwargs = super().get_form_kwargs()
        kwargs["company"] = self.company
        kwargs["actor"] = self.request.user
        return kwargs

    def get_success_url(self) -> str:
        """Return to the invite form so another teammate can be invited."""

        return reverse(
            "companies:member_new",
            kwargs={"company_id": self.company.pk},
        )

    def form_valid(self, form: CompanyInvitationForm) -> HttpResponse:
        """Persist the invite and ask the email service to print its message."""

        try:
            create_and_send_company_invitation(
                company=self.company,
                email=form.cleaned_data["email"],
                visibility_scope=form.cleaned_data["visibility_scope"],
                is_admin=bool(form.cleaned_data.get("is_admin", False)),
                unit_ids=form.get_unit_ids(),
                module_permissions=form.get_module_permissions_dict(),
                actor=self.request.user,
                site_base_url=self.request.build_absolute_uri("/"),
            )
        except ValidationError as error:
            for message in error.messages:
                form.add_error(None, message)
            return self.form_invalid(form)

        messages.success(
            self.request,
            _("Convite enviado com sucesso. No ambiente de teste, o e-mail aparece no terminal do servidor."),
            extra_tags="invite-sent",
        )
        return HttpResponseRedirect(self.get_success_url())


class CompanyInvitationResendView(CorporateAdministratorRequiredMixin, View):
    """Allow an administrator to send a new link for a pending invitation."""

    corporate_only_message = (
        "Contas pessoais não permitem reenviar convites de equipe."
    )

    def post(self, request: HttpRequest, company_id: int, invitation_id: int) -> HttpResponse:
        """Resend a company-scoped invitation and return to the invite page."""

        invitation = get_object_or_404(
            CompanyInvitation, pk=invitation_id, company=self.company
        )
        try:
            resend_company_invitation(
                invitation_id=invitation.pk,
                company=self.company,
                site_base_url=request.build_absolute_uri("/"),
            )
        except ValidationError as error:
            messages.error(request, " ".join(error.messages))
        except (OSError, SMTPException):
            messages.error(request, _("Não foi possível reenviar o convite."))
        else:
            messages.success(
                request,
                _("Convite reenviado. O e-mail de teste foi impresso no terminal."),
                extra_tags="invite-sent",
            )

        return redirect("companies:member_new", company_id=company_id)


class CompanyInvitationAcceptView(View):
    """Show a one-time invitation and accept it for its intended email address.

    New recipients create a login from this page. If the email already has an
    account, that account must sign in before the invitation can be accepted.
    Company roles and unit grants are always read from the saved invitation.
    """

    template_name = "companies/member_invitation_accept.html"

    def get(self, request: HttpRequest, token: str) -> HttpResponse:
        """Render the registration form or the appropriate account state."""

        invitation = get_company_invitation(token)
        return self._render_page(request, token, invitation)

    def post(self, request: HttpRequest, token: str) -> HttpResponse:
        """Create or authenticate the recipient, then accept the saved grants."""

        invitation = get_company_invitation(token)
        if not self._is_usable(invitation):
            return self._render_page(request, token, invitation)
        assert invitation is not None

        account = find_account_by_email(invitation.email)
        form: CompanyInvitationAcceptanceForm | None = None
        acceptance_user = None
        account_data: dict[str, Any] | None = None

        if request.user.is_authenticated:
            if not _has_invited_email(request, invitation):
                return self._render_page(
                    request,
                    token,
                    invitation,
                    action_error=_(
                        "Entre com a conta que usa o e-mail informado no convite."
                    ),
                )
            if not is_active_account(request.user):
                return self._render_page(
                    request,
                    token,
                    invitation,
                    action_error=_("Esta conta está inativa."),
                )
            acceptance_user = request.user
        elif account is not None:
            # An existing email cannot create a second identity through the link.
            return self._render_page(request, token, invitation)
        else:
            form = CompanyInvitationAcceptanceForm(request.POST)
            if not form.is_valid():
                return self._render_page(request, token, invitation, form=form)
            account_data = {
                "username": form.cleaned_data["username"],
                "full_name": form.cleaned_data["full_name"],
                "phone": form.cleaned_data["phone"],
                "password": form.cleaned_data["password1"],
            }

        try:
            result = accept_company_invitation(
                token=token,
                user=acceptance_user,
                account_data=account_data,
            )
        except ValidationError as error:
            invitation = get_company_invitation(token)
            if form is not None:
                _add_validation_errors(form, error)
                return self._render_page(request, token, invitation, form=form)
            return self._render_page(
                request,
                token,
                invitation,
                action_error=" ".join(str(message) for message in error.messages),
            )

        if result.account_created:
            login(
                request,
                result.membership.user,
                backend=settings.AUTHENTICATION_BACKENDS[0],
            )

        remember_company_selection(request, result.membership)
        return redirect(get_company_landing_url(result.membership))

    def _render_page(
        self,
        request: HttpRequest,
        token: str,
        invitation: CompanyInvitation | None,
        *,
        form: CompanyInvitationAcceptanceForm | None = None,
        action_error: str = "",
    ) -> HttpResponse:
        """Build the public page context without exposing private invitation data."""

        context: dict[str, Any] = {
            "form": form or CompanyInvitationAcceptanceForm(),
            "action_error": action_error,
            "invitation": invitation,
            "company_display_name": "",
            "invitation_usable": self._is_usable(invitation),
            "invitation_state": self._invitation_state(invitation),
            "token": token,
            "roles": [],
            "unit_accesses": [],
            "matching_account": None,
            "matching_account_active": False,
            "request_email_matches": False,
            "request_user_active": False,
            "already_member": False,
            "login_url": "",
        }

        if invitation is not None and context["invitation_usable"]:
            context["company_display_name"] = (
                invitation.company.trade_name or invitation.company.legal_name
            )
            context["roles"] = list(invitation.roles.all())
            context["unit_accesses"] = list(
                invitation.unit_accesses.select_related("unit").all()
            )
            context["invitation_summary"] = summarize_invitation_permissions(invitation)
            context["matching_account"] = find_account_by_email(invitation.email)
            matching_account = context["matching_account"]
            if matching_account is not None:
                context["matching_account_active"] = is_active_account(
                    matching_account
                )
            context["request_email_matches"] = _has_invited_email(request, invitation)
            context["request_user_active"] = is_active_account(request.user)
            if context["request_email_matches"]:
                context["already_member"] = CompanyMembership.objects.filter(
                    company=invitation.company,
                    user=request.user,
                ).exists()
            login_path = reverse("accounts:login")
            context["login_url"] = (
                f"{login_path}?{urlencode({'next': request.get_full_path()})}"
            )

        return render(request, self.template_name, context)

    @staticmethod
    def _is_usable(invitation: CompanyInvitation | None) -> bool:
        """Return whether the invitation may still create an active membership."""

        return bool(
            invitation is not None
            and invitation.status == CompanyInvitation.Status.PENDING
            and invitation.expires_at > timezone.now()
            and invitation.company.active
        )

    @staticmethod
    def _invitation_state(invitation: CompanyInvitation | None) -> str:
        """Map stored invitation state to a short, template-friendly label."""

        if invitation is None:
            return "invalid"
        if invitation.status == CompanyInvitation.Status.EXPIRED:
            return "expired"
        if invitation.status == CompanyInvitation.Status.REVOKED:
            return "revoked"
        if invitation.status == CompanyInvitation.Status.ACCEPTED:
            return "accepted"
        if not invitation.company.active:
            return "inactive_company"
        return "pending"


def _has_invited_email(request: HttpRequest, invitation: CompanyInvitation) -> bool:
    """Compare the signed-in user's address with the invitation recipient."""

    if not request.user.is_authenticated:
        return False
    user_email = (getattr(request.user, "email", "") or "").strip().casefold()
    return user_email == invitation.email.casefold()


def _add_validation_errors(
    form: CompanyInvitationAcceptanceForm,
    error: ValidationError,
) -> None:
    """Attach service validation failures to matching fields or the form top."""

    if hasattr(error, "error_dict"):
        for field_name, errors in error.error_dict.items():
            target_field = field_name if field_name in form.fields else None
            for field_error in errors:
                form.add_error(target_field, field_error)
        return

    for message in error.messages:
        form.add_error(None, message)


class MemberDetailView(CompanyAccessMixin, DetailView):
    """Display and edit a membership's 2-question permissions inside the selected company."""

    model = CompanyMembership
    template_name = "companies/member_detail.html"
    context_object_name = "member"
    pk_url_kwarg = "membership_id"

    def get_queryset(self) -> QuerySet[CompanyMembership]:
        """Limit non-administrators to their own membership, including direct URLs."""

        queryset = CompanyMembership.objects.filter(company=self.company)
        if not has_administrator_role(self.membership):
            queryset = queryset.filter(pk=self.membership.pk)

        return (
            queryset
            .select_related("user", "user__profile")
            .prefetch_related(
                Prefetch(
                    "roles",
                    queryset=MembershipRole.objects.filter(active=True),
                    to_attr="active_roles",
                )
            )
        )

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        """Persist updated 2-question permissions when edited by an administrator."""

        self.object = self.get_object()
        require_administrator_access(request.user, self.company.pk)
        if not self.object.active:
            raise PermissionDenied("O vínculo do membro está inativo.")

        form = MemberPermissionsForm(
            request.POST,
            membership=self.object,
            actor=request.user,
        )
        if form.is_valid():
            try:
                update_member_permissions(
                    membership=self.object,
                    actor=request.user,
                    visibility_scope=form.cleaned_data["visibility_scope"],
                    is_admin=bool(form.cleaned_data.get("is_admin", False)),
                    unit_ids=form.get_unit_ids(),
                    **form.get_module_permissions_dict(),
                )
            except ValidationError as error:
                for message in error.messages:
                    form.add_error(None, message)
            else:
                messages.success(request, _("Permissões do membro atualizadas com sucesso."))
                return HttpResponseRedirect(
                    reverse(
                        "companies:member_detail",
                        kwargs={"company_id": self.company.pk, "membership_id": self.object.pk},
                    )
                )

        return self.render_to_response(self.get_context_data(form=form))

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Expose unified permissions form for administrators and clear summary for everyone."""

        context = super().get_context_data(**kwargs)
        can_manage_team = has_administrator_role(self.membership)
        can_edit_permissions = can_manage_team and self.object.active
        context["can_manage_team"] = can_manage_team
        context["can_edit_permissions"] = can_edit_permissions
        context["permission_summary"] = summarize_membership_permissions(self.object)
        if can_manage_team and self.company.workspace_type == Company.WorkspaceType.COMPANY:
            context["portfolio_summary"] = get_portfolio_summary_for_user(
                self.company,
                self.object.user_id,
            )
            context["can_toggle_member_status"] = (
                self.object.user_id != self.request.user.pk
            )
        if can_edit_permissions:
            context["form"] = kwargs.get("form") or MemberPermissionsForm(
                membership=self.object,
                actor=self.request.user,
            )
        return context


class _BaseMemberStatusView(CorporateAdministratorRequiredMixin, View):
    """Shared POST handler to deactivate or reactivate a company membership."""

    http_method_names = ["post"]
    corporate_only_message = (
        "A gestão de membros está disponível apenas para Contas Empresariais."
    )

    def _get_target_membership(self, membership_id: int) -> CompanyMembership:
        return get_object_or_404(
            CompanyMembership.objects.select_related("company", "user", "user__profile"),
            pk=membership_id,
            company=self.company,
        )


class MemberDeactivateView(_BaseMemberStatusView):
    """Deactivate a member inside a Business Account without deleting audit or records."""

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        membership_id: int,
    ) -> HttpResponse:
        target = self._get_target_membership(membership_id)
        try:
            deactivate_membership(target, request.user)
        except ValidationError as error:
            messages.error(request, "; ".join(error.messages))
        else:
            portfolio_total = get_portfolio_summary_for_user(
                self.company,
                target.user_id,
            )["total"]
            if portfolio_total:
                messages.success(
                    request,
                    _(
                        "Membro @%(username)s desativado na empresa. "
                        "Ele possui %(total)s registro(s) na carteira disponíveis para transferência."
                    )
                    % {"username": target.user.username, "total": portfolio_total},
                    extra_tags="portfolio-transferred",
                )
            else:
                messages.success(
                    request,
                    _("Membro @%(username)s desativado na empresa.")
                    % {"username": target.user.username},
                    extra_tags="portfolio-transferred",
                )
        return redirect(
            "companies:member_detail",
            company_id=self.company.pk,
            membership_id=target.pk,
        )


class MemberReactivateView(_BaseMemberStatusView):
    """Restore an inactive member's access inside a Business Account."""

    def post(
        self,
        request: HttpRequest,
        company_id: int,
        membership_id: int,
    ) -> HttpResponse:
        target = self._get_target_membership(membership_id)
        try:
            reactivate_membership(target, request.user)
        except ValidationError as error:
            messages.error(request, "; ".join(error.messages))
        else:
            messages.success(
                request,
                _("Membro @%(username)s reativado na empresa.")
                % {"username": target.user.username},
                extra_tags="portfolio-transferred",
            )
        return redirect(
            "companies:member_detail",
            company_id=self.company.pk,
            membership_id=target.pk,
        )


class PortfolioTransferView(CorporateAdministratorRequiredMixin, FormView):
    """Transfer all company-scoped portfolio records from one member to another."""

    corporate_only_message = (
        "A transferência de carteiras está disponível apenas para Contas Empresariais."
    )
    form_class = PortfolioTransferForm
    template_name = "companies/portfolio_transfer.html"

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["company"] = self.company
        if self.request.method == "GET":
            raw_source = (self.request.GET.get("source") or "").strip()
            if raw_source.isdigit():
                kwargs.setdefault("initial", {})["source_user"] = int(raw_source)
        return kwargs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        counts_by_user = get_portfolio_summary_for_company(self.company)
        memberships = (
            CompanyMembership.objects.filter(company=self.company)
            .select_related("user", "user__profile")
            .order_by("-active", "user__username")
        )
        member_rows = []
        for membership in memberships:
            stats = counts_by_user.get(
                membership.user_id,
                {
                    "participants": 0,
                    "farms": 0,
                    "orders": 0,
                    "cprs": 0,
                    "contracts": 0,
                    "receipts": 0,
                    "total": 0,
                },
            )
            member_rows.append(
                {
                    "membership": membership,
                    "stats": stats,
                }
            )
        context["member_portfolio_rows"] = member_rows
        return context

    def form_valid(self, form: PortfolioTransferForm) -> HttpResponse:
        try:
            result = transfer_user_portfolio(
                company=self.company,
                actor=self.request.user,
                source_user=form.cleaned_data["source_user"],
                target_user=form.cleaned_data["target_user"],
            )
        except ValidationError as error:
            _attach_validation_errors(form, error)
            return self.form_invalid(form)

        messages.success(
            self.request,
            _("Carteira transferida com sucesso (%(total)s registro(s) atualizado(s)).")
            % {"total": result["total"]},
            extra_tags="portfolio-transferred",
        )
        return redirect("companies:member_list", company_id=self.company.pk)


class MemberRoleCreateView(CompanyAdministratorRequiredMixin, FormView):
    """Grant one function to a member of the validated company."""

    form_class = MembershipRoleForm
    template_name = "companies/member_role_form.html"

    def get_target_membership(self) -> CompanyMembership:
        """Load the target membership only inside the selected company."""

        if not hasattr(self, "target_membership"):
            self.target_membership = get_object_or_404(
                CompanyMembership.objects.select_related("user", "company"),
                company=self.company,
                pk=self.kwargs["membership_id"],
            )
        return self.target_membership

    def get_form_kwargs(self) -> dict[str, Any]:
        """Validate the target and keep it outside the submitted form."""

        target_membership = self.get_target_membership()
        require_role_grant_access(self.request.user, target_membership)
        kwargs = super().get_form_kwargs()
        kwargs["membership"] = target_membership
        return kwargs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Show the member receiving the new function."""

        context = super().get_context_data(**kwargs)
        context["member"] = self.get_target_membership()
        return context

    def get_success_url(self) -> str:
        """Return to the target member after a successful grant."""

        return reverse(
            "companies:member_detail",
            kwargs={
                "company_id": self.company.pk,
                "membership_id": self.kwargs["membership_id"],
            },
        )

    def form_valid(self, form: MembershipRoleForm) -> HttpResponse:
        """Grant the role and record the actor and new value."""

        try:
            grant_membership_role(
                membership=self.get_target_membership(),
                role=form.cleaned_data["role"],
                actor=self.request.user,
            )

        except ValidationError as error:
            form.add_error("role", error)
            return self.form_invalid(form)

        messages.success(self.request, "Função concedida ao membro.")
        return HttpResponseRedirect(self.get_success_url())


class MemberRoleRevokeView(CompanyAdministratorRequiredMixin, View):
    """Revoke an active function without deleting its historical record."""

    def get_target_role(self) -> MembershipRole:
        """Load an active role scoped to the company and target membership."""

        return get_object_or_404(
            MembershipRole.objects.select_related("membership", "membership__company"),
            pk=self.kwargs["role_id"],
            membership__company=self.company,
            membership_id=self.kwargs["membership_id"],
            active=True,
        )

    def post(
        self,
        request: HttpRequest,
        *args: Any,
        **kwargs: Any,
    ) -> HttpResponse:
        """Authorize the administrator and revoke the selected role."""

        role = self.get_target_role()
        require_administrator_access(request.user, self.company.pk)
        try:
            revoke_membership_role(role, request.user)
        except ValidationError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, "Função revogada do membro.")

        return HttpResponseRedirect(
            reverse(
                "companies:member_detail",
                kwargs={
                    "company_id": self.company.pk,
                    "membership_id": self.kwargs["membership_id"],
                },
            )
        )


class MemberUnitAccessUpdateView(CompanyAdministratorRequiredMixin, FormView):
    """Create or update the SaaS access flags for one company unit."""

    form_class = UnitAccessForm
    template_name = "companies/unit_access_form.html"

    def get_target_membership(self) -> CompanyMembership:
        """Load the target member only inside the selected company."""

        if not hasattr(self, "target_membership"):
            self.target_membership = get_object_or_404(
                CompanyMembership.objects.select_related("user", "company"),
                company=self.company,
                pk=self.kwargs["membership_id"],
            )
        if not self.target_membership.active:
            raise PermissionDenied("O vínculo do membro está inativo.")

        return self.target_membership

    def get_target_unit(self) -> Unit:
        """Load the unit only when it belongs to the selected company."""

        if not hasattr(self, "target_unit"):
            self.target_unit = get_object_or_404(
                Unit,
                company=self.company,
                pk=self.kwargs["unit_id"],
            )
        return self.target_unit

    def get_current_access(self) -> UnitAccess | None:
        """Return the existing membership-unit grant, if one exists."""

        return UnitAccess.objects.filter(
            membership=self.get_target_membership(),
            unit=self.get_target_unit(),
        ).first()

    def get_form_kwargs(self) -> dict[str, Any]:
        """Keep member and unit scope in the server-side URL context."""

        kwargs = super().get_form_kwargs()
        kwargs["access"] = self.get_current_access()
        return kwargs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Show the member and unit receiving the SaaS access flags."""

        context = super().get_context_data(**kwargs)
        member = self.get_target_membership()
        form = context["form"]
        active_role_codes = set(
            member.roles.filter(active=True).values_list("role", flat=True)
        )
        field_specs = [
            (
                _("Acesso à unidade"),
                [
                    ("can_view", None, None, _("Consultar movimentações e recebimentos da unidade.")),
                    ("can_receive", MembershipRole.Role.RECEIVING, _("Recebimento"), _("Registrar depósitos físicos de soja na entrada.")),
                ],
            ),
        ]
        permission_groups = []
        for group_title, items in field_specs:
            rows = []
            for field_name, required_role, role_label, description in items:
                rows.append(
                    {
                        "field": form[field_name],
                        "description": description,
                        "requires_role": required_role is not None,
                        "has_matching_role": (
                            True if required_role is None else required_role in active_role_codes
                        ),
                        "required_role_label": role_label,
                    }
                )
            permission_groups.append({"title": group_title, "rows": rows})

        context["member"] = member
        context["unit"] = unit = self.get_target_unit()
        current_access = self.get_current_access()
        context["current_access"] = current_access
        context["permission_groups"] = permission_groups
        context["can_grant_role"] = member.user_id != self.request.user.pk

        context["show_wallet_onboarding_modal"] = False
        return context

    @staticmethod
    def _pending_wallet_permission_labels(
        member: CompanyMembership,
        unit: Unit,
        access: UnitAccess | None,
    ) -> list[str]:
        """Return on-chain permission labels enabled in SaaS but not yet confirmed."""

        if access is None or unit.chain_unit_id is None:
            return []

        onchain_specs = [
            ("can_receive", 1, _("Recebimento de soja")),
            ("can_issue", 2, _("Emissão de SJC")),
            ("can_authorize_withdrawal", 4, _("Autorizar retirada")),
            ("can_complete_withdrawal", 8, _("Concluir retirada")),
        ]
        confirmed_mask = 0
        for perm_mask in UnitWalletPermission.objects.filter(
            membership=member,
            unit=unit,
            sync_status=UnitWalletPermission.SyncStatus.CONFIRMED,
            permission_mask__gt=0,
        ).values_list("permission_mask", flat=True):
            confirmed_mask |= int(perm_mask)

        return [
            str(label)
            for field_name, bit_mask, label in onchain_specs
            if getattr(access, field_name, False) and not (confirmed_mask & bit_mask)
        ]

    def get_success_url(self) -> str:
        """Return to the member detail after saving the unit access."""

        return reverse(
            "companies:member_detail",
            kwargs={
                "company_id": self.company.pk,
                "membership_id": self.kwargs["membership_id"],
            },
        )

    def form_valid(self, form: UnitAccessForm) -> HttpResponse:
        """Persist SaaS flags and append an immutable access-history record."""

        member = self.get_target_membership()
        unit = self.get_target_unit()
        try:
            access = set_unit_access(
                membership=member,
                unit=unit,
                actor=self.request.user,
                can_view=form.cleaned_data["can_view"],
                can_receive=form.cleaned_data["can_receive"],
                can_issue=form.cleaned_data["can_issue"],
                can_audit=form.cleaned_data["can_audit"],
                can_authorize_withdrawal=form.cleaned_data["can_authorize_withdrawal"],
                can_complete_withdrawal=form.cleaned_data["can_complete_withdrawal"],
            )
        except ValidationError as error:
            form.add_error(None, error)
            return self.form_invalid(form)

        messages.success(self.request, _("Acesso à unidade atualizado."))
        return HttpResponseRedirect(self.get_success_url())


class AccessHistoryListView(CompanyAdministratorRequiredMixin, ListView):
    """Show immutable SaaS access changes in plain language."""

    model = AccessChange
    template_name = "companies/access_history_list.html"
    context_object_name = "changes"
    paginate_by = 50

    ACTION_LABELS = {
        AccessChange.Action.MEMBERSHIP_GRANTED: _("Membro adicionado"),
        AccessChange.Action.MEMBERSHIP_REVOKED: _("Membro desativado"),
        AccessChange.Action.ROLE_GRANTED: _("Função concedida"),
        AccessChange.Action.ROLE_REVOKED: _("Função revogada"),
        AccessChange.Action.UNIT_ACCESS_UPDATED: _("Acesso à unidade alterado"),
        AccessChange.Action.WALLET_PERMISSION_UPDATED: _("Permissão de carteira alterada"),
        AccessChange.Action.WORKSPACE_MIGRATED: _("Migração para Conta Empresarial"),
        AccessChange.Action.PORTFOLIO_TRANSFERRED: _("Carteira transferida"),
    }
    ROLE_LABELS = {
        MembershipRole.Role.ADMINISTRATOR: _("Administrator"),
        MembershipRole.Role.REGISTRATION: _("Registration operator"),
        MembershipRole.Role.RECEIVING: _("Receiving operator"),
        "issuance": _("Issuance operator"),
        "auditor": _("Auditor"),
        "withdrawal_authorizer": _("Withdrawal authorizer"),
        "withdrawal_completer": _("Withdrawal completer"),
    }
    PERMISSION_LABELS = {
        "can_view": _("Viewing"),
        "can_receive": _("Receiving"),
        "can_issue": _("Issuance"),
        "can_audit": _("Auditing"),
        "can_authorize_withdrawal": _("Authorize withdrawals"),
        "can_complete_withdrawal": _("Complete withdrawals"),
    }

    def get_queryset(self) -> QuerySet[AccessChange]:
        """Load only this company's history with display relationships."""

        return (
            AccessChange.objects.filter(company=self.company)
            .select_related(
                "company",
                "membership__user__profile",
                "unit",
                "actor__profile",
            )
            .order_by("-occurred_at", "-pk")
        )

    def _permission_text(self, value: object) -> str:
        """Translate a stored permission flag for display."""

        return _("Concedida") if value else _("Não concedida")

    def _role_text(self, value: object) -> str:
        """Translate a role code for display."""

        return self.ROLE_LABELS.get(str(value), _("Not provided"))

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Prepare safe, readable summaries without exposing stored JSON."""

        context = super().get_context_data(**kwargs)
        context["history_rows"] = [
            self._history_row(change)
            for change in context["changes"]
        ]
        return context

    def _history_row(self, change: AccessChange) -> dict[str, object]:
        """Build the complete presentation context for one history entry."""

        previous = change.previous_value or {}
        current = change.new_value or {}
        action_label = self.ACTION_LABELS.get(change.action, change.get_action_display())
        if (
            change.action == AccessChange.Action.MEMBERSHIP_GRANTED
            and previous.get("active") is False
        ):
            action_label = _("Membro reativado")
        details: list[dict[str, str]] = []

        if change.action == AccessChange.Action.UNIT_ACCESS_UPDATED:
            if "visibility_scope" in current:
                action_label = _("Permissões do membro atualizadas")
                scope_labels = dict(CompanyMembership.VisibilityScope.choices)
                if "visibility_scope" in current:
                    old_scope = previous.get("visibility_scope")
                    new_scope = current.get("visibility_scope")
                    if old_scope != new_scope or not previous:
                        details.append(
                            {
                                "label": _("Visibilidade"),
                                "before": str(scope_labels.get(old_scope, "")) if old_scope else "",
                                "after": str(scope_labels.get(new_scope, new_scope)),
                            }
                        )
                module_labels = {
                    "can_manage_producers": _("Cadastrar e editar produtores"),
                    "can_manage_orders": _("Fazer pedidos"),
                    "can_manage_cprs": _("Fazer CPR"),
                    "can_manage_contracts": _("Fazer contratos com trading"),
                    "can_receive_grains": _("Receber grãos no armazém"),
                }
                for field, label in module_labels.items():
                    if field in current:
                        old_val = previous.get(field)
                        new_val = current[field]
                        if field in previous and old_val == new_val:
                            continue
                        details.append(
                            {
                                "label": str(label),
                                "before": self._permission_text(old_val) if field in previous else "",
                                "after": self._permission_text(new_val),
                            }
                        )
            else:
                if current.get("active") is False:
                    action_label = _("Acesso à unidade revogado")

                elif not previous:
                    action_label = _("Acesso à unidade criado")

                elif previous.get("active") is False:
                    action_label = _("Acesso à unidade reativado")

                for field, label in self.PERMISSION_LABELS.items():
                    if current.get("active") is False:
                        if field in previous:
                            details.append({"label": label, "after": self._permission_text(previous[field]), "before": ""})

                    elif field in current:
                        old = previous.get(field)
                        new = current[field]

                        if previous.get("active") is True and field in previous and old == new:
                            continue

                        before = self._permission_text(old) if previous.get("active") is True and field in previous else ""
                        details.append({"label": label, "before": before, "after": self._permission_text(new)})

        elif change.action in {AccessChange.Action.ROLE_GRANTED, AccessChange.Action.ROLE_REVOKED}:
            role = current.get("role", previous.get("role"))
            details.append({"label": _("Função"), "before": "", "after": self._role_text(role)})

        elif change.action == AccessChange.Action.WALLET_PERMISSION_UPDATED:
            permission = str(current.get("permission", previous.get("permission", "")))
            permission_label = {
                "Recebimento": _("Receiving"),
                "Receiving": _("Receiving"),
                "Receipt": _("Receiving"),
                "Emissão": _("Issuance"),
                "Issuance": _("Issuance"),
            }.get(permission, permission.lower())

            action = str(current.get("action", ""))
            was_active = bool(previous.get("active", False))
            is_active = bool(current.get("active", False))
            action_label = (
                _("Permissão de %(permission)s concedida") % {"permission": permission_label}
                if action == "grant" and is_active
                else _("Permissão de %(permission)s revogada") % {"permission": permission_label}
            )

            wallet = str(current.get("wallet", previous.get("wallet", "—")))
            details.extend(
                (
                    {"label": _("Carteira"), "before": "", "after": wallet},
                    {"label": _("Permissão"), "before": "", "after": permission_label or "—"},
                    {
                        "label": _("Situação"),
                        "before": _("Ativa") if was_active else _("Sem permissão"),
                        "after": _("Ativa") if is_active else _("Revogada"),
                    },
                )
            )

        elif change.action == AccessChange.Action.WORKSPACE_MIGRATED:
            details.extend(
                (
                    {
                        "label": _("Tipo de conta"),
                        "before": _("Conta Pessoal"),
                        "after": _("Conta Empresarial"),
                    },
                    {
                        "label": _("Razão social"),
                        "before": str(previous.get("legal_name", "")),
                        "after": str(current.get("legal_name", "")),
                    },
                    {
                        "label": _("CNPJ"),
                        "before": str(previous.get("cnpj") or "—"),
                        "after": str(current.get("cnpj") or "—"),
                    },
                )
            )

        elif change.action == AccessChange.Action.PORTFOLIO_TRANSFERRED:
            scope = current.get("scope", previous.get("scope", "user_portfolio"))
            scope_text = (
                _("Produtor: %(name)s") % {"name": current.get("participant_name", "")}
                if scope == "participant"
                else _("Carteira completa do membro")
            )
            counts = current.get("counts") or {}
            model_labels = (
                ("participants", _("Produtores")),
                ("farms", _("Fazendas")),
                ("orders", _("Pedidos")),
                ("cprs", _("CPRs")),
                ("contracts", _("Contratos")),
                ("receipts", _("Recebimentos")),
            )
            count_parts = [
                f"{label}: {counts[key]}"
                for key, label in model_labels
                if counts.get(key)
            ]
            details.extend(
                (
                    {
                        "label": _("Escopo"),
                        "before": "",
                        "after": str(scope_text),
                    },
                    {
                        "label": _("Responsável"),
                        "before": str(previous.get("from_user_label") or "—"),
                        "after": str(current.get("to_user_label") or "—"),
                    },
                    {
                        "label": _("Registros transferidos"),
                        "before": "",
                        "after": ", ".join(count_parts) or str(current.get("total", 0)),
                    },
                )
            )

        return {
            "change": change,
            "action_label": action_label,
            "details": details,
        }


class UnitListView(CompanyAccessMixin, ListView):
    """List only the units belonging to the validated company context."""

    model = Unit
    template_name = "companies/unit_list.html"
    context_object_name = "units"

    def get_queryset(self) -> QuerySet:
        """Filter units by company ordered by name."""

        return self.company.units.order_by("name")

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Expose the unit list and the administrator-only action state."""

        context = super().get_context_data(**kwargs)
        context["can_manage_units"] = has_administrator_role(self.membership)
        return context


class UnitDetailView(CompanyAccessMixin, DetailView):
    """Display a unit only when it belongs to the selected company."""

    model = Unit
    template_name = "companies/unit_detail.html"
    context_object_name = "unit"
    pk_url_kwarg = "unit_id"

    def get_queryset(self) -> QuerySet:
        """Limit object lookup to units owned by the validated company."""

        return self.company.units.all()

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Expose unit details and local administrator permission."""

        context = super().get_context_data(**kwargs)
        context["can_manage_units"] = has_administrator_role(self.membership)
        return context


class UnitCreateView(CorporateAdministratorRequiredMixin, CreateView):
    """Create and hash a unit locally for the validated active company."""

    corporate_only_message = (
        "Contas pessoais não permitem cadastrar unidades ou armazéns. Migre para Conta Empresarial."
    )
    model = Unit
    form_class = UnitForm
    template_name = "companies/unit_form.html"
    context_object_name = "unit"

    def get_form_kwargs(self) -> dict[str, Any]:
        """Bind the form to a new unit owned by the validated company."""

        kwargs = super().get_form_kwargs()
        kwargs["instance"] = Unit(company=self.company)
        return kwargs

    def get_success_url(self) -> str:
        """Return to the detail page of the newly created unit."""

        return reverse(
            "companies:unit_detail",
            kwargs={"company_id": self.company.pk, "unit_id": self.object.pk},
        )

    def form_valid(self, form: UnitForm) -> HttpResponse:
        """Validate and persist the local registration without blockchain I/O."""

        try:
            self.object = save_unit_registration(form.instance, form.cleaned_data)
        except ValidationError as error:
            form.add_error(None, error)
            return self.form_invalid(form)

        messages.success(self.request, "Unidade cadastrada localmente.")
        return HttpResponseRedirect(self.get_success_url())


class UnitUpdateView(CompanyAdministratorRequiredMixin, UpdateView):
    """Edit a company unit locally while preserving its on-chain ID."""

    model = Unit
    form_class = UnitForm
    template_name = "companies/unit_form.html"
    context_object_name = "unit"
    pk_url_kwarg = "unit_id"

    def get_queryset(self) -> QuerySet:
        """Limit the editable unit lookup to the validated company."""

        return self.company.units.all()

    def get_success_url(self) -> str:
        """Return to the detail page of the updated unit."""

        return reverse(
            "companies:unit_detail",
            kwargs={"company_id": self.company.pk, "unit_id": self.object.pk},
        )

    def form_valid(self, form: UnitForm) -> HttpResponse:
        """Validate and persist the local registration without blockchain I/O."""

        try:
            self.object = save_unit_registration(form.instance, form.cleaned_data)
        except ValidationError as error:
            form.add_error(None, error)
            return self.form_invalid(form)

        messages.success(self.request, "Unidade atualizada localmente.")
        return HttpResponseRedirect(self.get_success_url())
