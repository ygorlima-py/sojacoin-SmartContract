"""Views for unit audit status and administrator-managed auditor assignment."""

from typing import Any

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import QuerySet
from django.http import FileResponse, Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views import View
from django.views.generic import DetailView, FormView
from web3.exceptions import Web3Exception

from accounts.models import UserWallet
from companies.models import MembershipRole, Unit
from companies.rules.company_access import (
    ActiveCompanyRequiredMixin,
    CompanyAccessMixin,
    has_administrator_role,
)
from companies.rules.role_access import require_auditor_access
from companies.rules.unit_access import require_unit_access
from receipts.services.documents import receipt_pdf_max_size

from .forms import UnitAuditReportForm
from .models import (
    UnitAuditReport,
    UnitAuditTransactionAttempt,
    UnitAuditorAssignmentAttempt,
)
from .services.assignments import (
    confirm_unit_auditor_assignment,
    current_auditor_name,
    get_assignment_history,
    list_auditor_candidates,
    mark_auditor_assignment_submission_started,
    prepare_unit_auditor_assignment,
    register_auditor_assignment_transaction_hash,
    reject_auditor_assignment_attempt,
)
from .services.unit_status import read_unit_audit_snapshot
from .services.blockchain import (
    confirm_unit_audit_submission,
    mark_unit_audit_submission_started,
    prepare_unit_audit_submission,
    register_unit_audit_transaction_hash,
    reject_unit_audit_submission,
)
from .services.reports import (
    archive_unit_audit_draft,
    get_unit_audit_report,
    list_unit_audit_reports,
    save_unit_audit_draft,
)


class UnitAuditDetailView(CompanyAccessMixin, DetailView):
    """Show the live on-chain audit state for a company unit."""

    model = Unit
    template_name = "audits/unit_audit_detail.html"
    context_object_name = "unit"
    pk_url_kwarg = "unit_id"

    def get_queryset(self) -> QuerySet[Unit]:
        """Limit the unit lookup to the company validated from the URL."""

        return self.company.units.all()

    def check_company_permissions(self, request: HttpRequest) -> None:
        """Allow company administrators or active auditors assigned to this unit."""

        unit = get_object_or_404(
            self.company.units,
            pk=self.kwargs[self.pk_url_kwarg],
        )
        if has_administrator_role(self.membership):
            return

        is_auditor = self.membership.roles.filter(
            role=MembershipRole.Role.AUDITOR,
            active=True,
        ).exists()
        if not is_auditor:
            raise PermissionDenied("The user cannot view unit audit data.")

        # This is a read-only page, so an inactive unit may still be inspected.
        # Writes later use require_auditor_access, which also checks operation state.
        require_unit_access(self.membership, unit.pk, "can_audit")

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Add the live chain state, assignment controls and audit reports."""

        context = super().get_context_data(**kwargs)
        snapshot = read_unit_audit_snapshot(self.object)
        context["audit_snapshot"] = snapshot
        context["can_assign_auditor"] = has_administrator_role(self.membership)

        audit_unit = self.object
        can_submit = False
        try:
            _membership, audit_unit, _grant = require_auditor_access(
                self.request.user, self.company.pk, self.object.pk
            )
        except PermissionDenied:
            pass
        else:
            can_submit = True

        can_read_reports = has_administrator_role(self.membership) or can_submit
        context["can_submit_audit"] = can_submit
        context["can_read_audit_reports"] = can_read_reports
        context["audit_submission_wallet"] = None

        # The registry names one auditor address. Only its verified profile link can send.
        if can_submit and snapshot.source == "available" and snapshot.auditor_address:
            context["audit_submission_wallet"] = (
                UserWallet.objects.filter(
                    user=self.request.user,
                    wallet__address_normalized=snapshot.auditor_address,
                    verification_status=UserWallet.VerificationStatus.VERIFIED,
                    verified_at__isnull=False,
                    revoked_at__isnull=True,
                    wallet__active=True,
                )
                .select_related("wallet")
                .first()
            )

        if can_read_reports:
            context["audit_report_rows"] = [
                {
                    "report": report,
                    "open_attempt": next(
                        (
                            attempt
                            for attempt in report.transaction_attempts.all()
                            if attempt.is_open
                        ),
                        None,
                    ),
                    "difference_kg": (
                        report.physical_inventory_kg - snapshot.registered_inventory_kg
                        if report.status == UnitAuditReport.Status.DRAFT
                        and report.physical_inventory_kg is not None
                        and snapshot.registered_inventory_kg is not None
                        else None
                    ),
                    "has_inventory": report.physical_inventory_kg is not None,
                    "has_difference": (
                        report.status == UnitAuditReport.Status.DRAFT
                        and report.physical_inventory_kg is not None
                        and snapshot.registered_inventory_kg is not None
                    ),
                }
                for report in list_unit_audit_reports(audit_unit)
            ]
            context["open_audit_attempt"] = next(
                (
                    row["open_attempt"]
                    for row in context["audit_report_rows"]
                    if row["open_attempt"] is not None
                ),
                None,
            )
        else:
            context["audit_report_rows"] = []
            context["open_audit_attempt"] = None

        if snapshot.source == "available":
            registration, attempts = get_assignment_history(self.object)
            context["assignment_registration"] = registration
            context["assignment_attempts"] = attempts[:5]
            context["open_assignment"] = attempts.filter(is_open=True).first()
            context["current_auditor_name"] = current_auditor_name(
                self.object,
                snapshot.auditor_address,
            )
            context["auditor_candidates"] = (
                list_auditor_candidates(self.object)
                if context["can_assign_auditor"]
                else []
            )
        return context

    def get_template_names(self) -> list[str]:
        """Return a requested panel for asynchronous status refresh."""

        if self.request.GET.get("fragment") == "auditor-assignment":
            return ["audits/_unit_auditor_assignment.html"]
        if self.request.GET.get("fragment") == "audit-reports":
            return ["audits/_unit_audit_reports.html"]
        return [self.template_name]


class UnitAuditReportAccessMixin(ActiveCompanyRequiredMixin):
    """Require the auditor function and unit grant for draft and send actions."""

    def check_company_permissions(self, request: HttpRequest) -> None:
        """Authorize every report write against the company and unit in the URL."""

        self.audit_membership, self.audit_unit, self.audit_grant = require_auditor_access(
            request.user,
            self.company.pk,
            self.kwargs["unit_id"],
        )

    def get_unit(self) -> Unit:
        """Return the already authorized unit for this request."""

        return self.audit_unit

    @staticmethod
    def validation_error(error: Exception) -> JsonResponse:
        """Return a concise JSON validation message for wallet actions."""

        messages = getattr(error, "messages", [str(error)])
        return JsonResponse({"error": "; ".join(messages)}, status=400)


class UnitAuditReportFormView(UnitAuditReportAccessMixin, FormView):
    """Create or edit a local audit draft before it becomes immutable."""

    form_class = UnitAuditReportForm
    template_name = "audits/unit_audit_report_form.html"

    def get_report(self) -> UnitAuditReport | None:
        """Resolve only an editable report belonging to this unit and company."""

        report_id = self.kwargs.get("report_id")
        if report_id is None:
            return None
        return get_object_or_404(
            UnitAuditReport.objects.select_related("unit"),
            pk=report_id,
            unit=self.get_unit(),
            unit__company=self.company,
            status=UnitAuditReport.Status.DRAFT,
        )

    def get_form_kwargs(self) -> dict[str, Any]:
        """Bind the current draft to the standard Django form lifecycle."""

        kwargs = super().get_form_kwargs()
        kwargs["instance"] = self.get_report()
        return kwargs

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Supply the unit, current draft and configured PDF size limit."""

        context = super().get_context_data(**kwargs)
        report = self.get_report()
        context.update(
            {
                "unit": self.get_unit(),
                "company": self.company,
                "report": report,
                "report_pdf_max_size": receipt_pdf_max_size(),
            }
        )
        return context

    def form_valid(self, form: UnitAuditReportForm) -> HttpResponse:
        """Persist a draft and return to the unit's audit page."""

        try:
            save_unit_audit_draft(
                company_id=self.company.pk,
                unit_id=self.get_unit().pk,
                actor=self.request.user,
                physical_inventory_kg=form.cleaned_data.get("physical_inventory_kg"),
                report_pdf=form.cleaned_data.get("report_pdf"),
                report_id=self.kwargs.get("report_id"),
            )
        except ValidationError as error:
            for message in getattr(error, "messages", [str(error)]):
                form.add_error(None, message)
            return self.form_invalid(form)

        messages.success(self.request, _("Rascunho salvo."))
        return super().form_valid(form)

    def get_success_url(self) -> str:
        """Return to the audit overview after saving the draft."""

        return reverse(
            "companies:audits:unit_detail",
                kwargs={
                    "company_id": self.company.pk,
                    "unit_id": self.get_unit().pk,
                },
        )


class UnitAuditReportDiscardView(UnitAuditReportAccessMixin, View):
    """Archive an editable draft without deleting its report or attempts."""

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        """Archive the scoped draft and redirect to the audit overview."""

        try:
            archive_unit_audit_draft(
                company_id=self.company.pk,
                unit_id=self.get_unit().pk,
                report_id=self.kwargs["report_id"],
                actor=request.user,
            )
        except ValidationError as error:
            for message in getattr(error, "messages", [str(error)]):
                messages.error(request, message)
        else:
            messages.success(request, _("Rascunho descartado."))
        return HttpResponse(
            status=303,
            headers={
                "Location": reverse(
                    "companies:audits:unit_detail",
                    kwargs={"company_id": self.company.pk, "unit_id": self.get_unit().pk},
                )
            },
        )


class UnitAuditReportFileView(CompanyAccessMixin, View):
    """Stream a report PDF only to an administrator or the unit's auditor."""

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> FileResponse:
        """Return a private PDF without exposing a public storage URL."""

        unit = get_object_or_404(self.company.units, pk=self.kwargs["unit_id"])
        if not has_administrator_role(self.membership):
            is_auditor = self.membership.roles.filter(
                role=MembershipRole.Role.AUDITOR,
                active=True,
            ).exists()
            if not is_auditor:
                raise PermissionDenied(
                    _("Apenas o administrador ou auditor pode abrir este PDF.")
                )
            require_unit_access(self.membership, unit.pk, "can_audit")
        report = get_object_or_404(
            UnitAuditReport.objects.select_related("unit"),
            pk=self.kwargs["report_id"],
            unit=unit,
            unit__company=self.company,
        )
        try:
            pdf_file = report.report_pdf.open("rb")
        except (OSError, ValueError) as error:
            raise Http404(_("O PDF desta auditoria não está disponível.")) from error
        response = FileResponse(
            pdf_file,
            content_type="application/pdf",
            as_attachment=False,
            filename=report.original_filename,
        )
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        response["X-Frame-Options"] = "SAMEORIGIN"
        response["Content-Security-Policy"] = "frame-ancestors 'self'"
        response["Referrer-Policy"] = "no-referrer"
        return response


class UnitAuditSubmissionActionView(UnitAuditReportAccessMixin, View):
    """Scope report transaction actions to the active company and unit auditor."""

    def get_attempt(self) -> UnitAuditTransactionAttempt:
        """Hide attempts from another company, unit or report."""

        return get_object_or_404(
            UnitAuditTransactionAttempt.objects.select_related(
                "report", "unit", "transaction__network", "transaction__contract"
            ),
            pk=self.kwargs["attempt_id"],
            unit=self.get_unit(),
            report__unit=self.get_unit(),
            transaction__company_id=self.company.pk,
        )

    def attempt_urls(self, attempt: UnitAuditTransactionAttempt) -> dict[str, str]:
        """Build same-unit URLs for the saved wallet attempt."""

        kwargs = {
            "company_id": self.company.pk,
            "unit_id": self.get_unit().pk,
            "attempt_id": attempt.pk,
        }
        return {
            "started_url": reverse("companies:audits:submission_started", kwargs=kwargs),
            "rejected_url": reverse("companies:audits:submission_rejected", kwargs=kwargs),
            "register_url": reverse("companies:audits:submission_hash", kwargs=kwargs),
            "confirm_url": reverse("companies:audits:submission_confirm", kwargs=kwargs),
        }


class UnitAuditSubmissionPrepareView(UnitAuditSubmissionActionView):
    """Save a simulated report call before asking the auditor's wallet."""

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> JsonResponse:
        """Validate the designated wallet and return the exact saved calldata."""

        try:
            user_wallet_id = int(request.POST.get("user_wallet_id", ""), 10)
            wallet_chain_id = int(request.POST.get("wallet_chain_id", ""), 10)
            report_id = int(request.POST.get("report_id", ""), 10)
            prepared = prepare_unit_audit_submission(
                company_id=self.company.pk,
                unit_id=self.get_unit().pk,
                report_id=report_id,
                user_wallet_id=user_wallet_id,
                wallet_address=request.POST.get("wallet_address", ""),
                wallet_chain_id=wallet_chain_id,
                actor=request.user,
            )
        except (TypeError, ValueError):
            return JsonResponse(
                {"error": _("A carteira, o relatório ou a rede é inválida.")},
                status=400,
            )
        except PermissionDenied:
            raise
        except ValidationError as error:
            return self.validation_error(error)
        except (ConnectionError, OSError, Web3Exception) as error:
            return JsonResponse(
                {"error": str(error) or _("A consulta à BNB está indisponível.")},
                status=503,
            )

        response: dict[str, Any] = {
            "status": prepared.status,
            "chain_id": prepared.chain_id,
            "auditor_address": prepared.auditor_address,
            "contract_address": prepared.contract_address,
            "transaction_data": prepared.transaction_data,
        }
        if prepared.attempt is None:
            return JsonResponse({"error": _("Não foi possível preparar a auditoria.")}, status=400)
        response.update({"attempt_id": prepared.attempt.pk, **self.attempt_urls(prepared.attempt)})
        return JsonResponse(response)


class UnitAuditSubmissionStartedView(UnitAuditSubmissionActionView):
    """Persist that the browser is about to ask MetaMask to submit the report."""

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> JsonResponse:
        """Set the one-way send marker before opening the wallet confirmation."""

        try:
            attempt = mark_unit_audit_submission_started(self.get_attempt().pk)
        except ValidationError as error:
            return self.validation_error(error)
        except (ConnectionError, OSError, Web3Exception) as error:
            return JsonResponse(
                {"error": str(error) or _("A consulta à BNB está indisponível.")},
                status=503,
            )
        return JsonResponse({"status": "ready", "attempt_id": attempt.pk})


class UnitAuditSubmissionRejectedView(UnitAuditSubmissionActionView):
    """Record an explicit MetaMask rejection while preserving the failed attempt."""

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> JsonResponse:
        """Close the rejected request and leave its report editable as a draft."""

        try:
            reject_unit_audit_submission(self.get_attempt().pk)
        except ValidationError as error:
            return self.validation_error(error)
        return JsonResponse(
            {
                "status": "failed",
                "message": _(
                    "A carteira recusou o envio. O rascunho pode ser editado e enviado novamente."
                ),
            }
        )


class UnitAuditSubmissionHashView(UnitAuditSubmissionActionView):
    """Verify and persist the exact transaction hash returned by the wallet."""

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> JsonResponse:
        """Validate network, sender, contract, calldata and native value."""

        try:
            transaction_record = register_unit_audit_transaction_hash(
                attempt_id=self.get_attempt().pk,
                transaction_hash=request.POST.get("transaction_hash", ""),
            )
        except ValidationError as error:
            return self.validation_error(error)
        except (ConnectionError, OSError, Web3Exception) as error:
            return JsonResponse(
                {"error": str(error) or _("A consulta à BNB está indisponível.")},
                status=503,
            )
        if transaction_record is None:
            return JsonResponse(
                {
                    "status": "waiting_for_rpc",
                    "message": _(
                        "A rede ainda não encontrou esta hash. Consulte novamente com a mesma hash."
                    ),
                },
                status=202,
            )
        return JsonResponse(
            {
                "status": "submitted",
                "message": _("Transação enviada. Aguardando confirmação da rede."),
            }
        )


class UnitAuditSubmissionConfirmView(UnitAuditSubmissionActionView):
    """Check the receipt and the matching UnitAudited event."""

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> JsonResponse:
        """Return a concise status without creating another transaction."""

        try:
            result = confirm_unit_audit_submission(self.get_attempt().pk)
        except ValidationError as error:
            return self.validation_error(error)
        except (ConnectionError, OSError, Web3Exception) as error:
            return JsonResponse(
                {"error": str(error) or _("A consulta à BNB está indisponível.")},
                status=503,
            )
        messages = {
            "pending": _(
                "A rede ainda não confirmou a auditoria. Consulte novamente em instantes."
            ),
            "failed": _(
                "A transação falhou na rede. Edite o rascunho e inicie outra tentativa."
            ),
            "confirmed": _("Auditoria confirmada na rede."),
            "needs_review": _("A auditoria precisa de conferência antes de continuar."),
        }
        return JsonResponse(
            {"status": result.status, "message": messages[result.status]}
        )


class UnitAuditorAssignmentActionView(ActiveCompanyRequiredMixin, View):
    """Restrict assignment operations to administrators of the URL company."""

    def check_company_permissions(self, request: HttpRequest) -> None:
        """Require an active administrator for assignment and transaction recovery."""

        if not has_administrator_role(self.membership):
            raise PermissionDenied(_("Apenas o administrador pode designar o auditor."))

    def get_unit(self) -> Unit:
        """Resolve a unit only inside the company validated by the URL context."""

        return get_object_or_404(
            Unit.objects.select_related("company"),
            pk=self.kwargs["unit_id"],
            company_id=self.company.pk,
        )

    def get_attempt(self) -> UnitAuditorAssignmentAttempt:
        """Hide attempts that do not belong to the selected company and unit."""

        return get_object_or_404(
            UnitAuditorAssignmentAttempt.objects.select_related(
                "unit",
                "registration_attempt__transaction__contract",
                "transaction__network",
                "transaction__contract",
            ),
            pk=self.kwargs["attempt_id"],
            unit=self.get_unit(),
            transaction__company_id=self.company.pk,
        )

    @staticmethod
    def validation_error(error: Exception) -> JsonResponse:
        """Return service validation errors as a concise form response."""

        messages = getattr(error, "messages", [str(error)])
        return JsonResponse({"error": "; ".join(messages)}, status=400)

    @staticmethod
    def service_unavailable(error: Exception) -> JsonResponse:
        """Keep network failures distinct from invalid user input."""

        return JsonResponse(
            {
                "error": str(error)
                or _("A consulta à rede está indisponível. Tente novamente.")
            },
            status=503,
        )

    def attempt_urls(self, attempt: UnitAuditorAssignmentAttempt) -> dict[str, str]:
        """Build company- and unit-scoped URLs for one saved attempt."""

        kwargs = {
            "company_id": self.company.pk,
            "unit_id": self.get_unit().pk,
            "attempt_id": attempt.pk,
        }
        return {
            "started_url": reverse("companies:audits:assignment_started", kwargs=kwargs),
            "rejected_url": reverse("companies:audits:assignment_rejected", kwargs=kwargs),
            "register_url": reverse("companies:audits:assignment_hash", kwargs=kwargs),
            "confirm_url": reverse("companies:audits:assignment_confirm", kwargs=kwargs),
        }


class UnitAuditorAssignmentPrepareView(UnitAuditorAssignmentActionView):
    """Save a simulated auditor-assignment call before opening the owner wallet."""

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> JsonResponse:
        """Validate selected member, verified wallet, chain and owner account."""

        target_parts = request.POST.get("target", "").split(":")
        if len(target_parts) != 2:
            return JsonResponse(
                {"error": _("Selecione um auditor e uma carteira verificada.")},
                status=400,
            )
        try:
            membership_id, user_wallet_id = (int(value, 10) for value in target_parts)
            wallet_chain_id = int(request.POST.get("wallet_chain_id", ""), 10)
        except (TypeError, ValueError):
            return JsonResponse(
                {"error": _("A pessoa, a carteira ou a rede é inválida.")},
                status=400,
            )

        try:
            prepared = prepare_unit_auditor_assignment(
                company_id=self.company.pk,
                unit_id=self.get_unit().pk,
                membership_id=membership_id,
                user_wallet_id=user_wallet_id,
                owner_address=request.POST.get("owner_address", ""),
                wallet_chain_id=wallet_chain_id,
                actor=request.user,
            )
        except PermissionDenied:
            raise
        except ValidationError as error:
            return self.validation_error(error)
        except (ConnectionError, OSError, Web3Exception) as error:
            return self.service_unavailable(error)

        response: dict[str, Any] = {
            "status": prepared.status,
            "chain_id": prepared.chain_id,
            "owner_address": prepared.owner_address,
            "contract_address": prepared.contract_address,
            "transaction_data": prepared.transaction_data,
        }
        if prepared.status == "already_assigned":
            response["message"] = _("Esta pessoa já está designada como auditora desta unidade.")
            return JsonResponse(response)

        if prepared.attempt is None:
            return JsonResponse(
                {"error": _("Não foi possível preparar a designação.")},
                status=400,
            )
        response.update({"attempt_id": prepared.attempt.pk, **self.attempt_urls(prepared.attempt)})
        return JsonResponse(response)


class UnitAuditorAssignmentStartedView(UnitAuditorAssignmentActionView):
    """Persist that the browser is about to request an owner-wallet transaction."""

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> JsonResponse:
        """Set the one-way submission marker before invoking MetaMask."""

        try:
            attempt = mark_auditor_assignment_submission_started(self.get_attempt().pk)
        except ValidationError as error:
            return self.validation_error(error)
        return JsonResponse({"status": "ready", "attempt_id": attempt.pk})


class UnitAuditorAssignmentRejectedView(UnitAuditorAssignmentActionView):
    """Record only explicit cancellation from the connected owner wallet."""

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> JsonResponse:
        """Close the rejected attempt and leave its transaction in history."""

        try:
            reject_auditor_assignment_attempt(self.get_attempt().pk)
        except ValidationError as error:
            return self.validation_error(error)
        return JsonResponse(
            {
                "status": "failed",
                "message": _(
                    "A carteira recusou a designação. Você pode tentar novamente."
                ),
            }
        )


class UnitAuditorAssignmentHashView(UnitAuditorAssignmentActionView):
    """Verify and save the exact hash returned by the wallet."""

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> JsonResponse:
        """Keep an unindexed hash on the same attempt so it can be checked again."""

        try:
            record = register_auditor_assignment_transaction_hash(
                attempt_id=self.get_attempt().pk,
                transaction_hash=request.POST.get("transaction_hash", ""),
            )
        except ValidationError as error:
            return self.validation_error(error)
        except (ConnectionError, OSError, Web3Exception) as error:
            return self.service_unavailable(error)

        if record is None:
            return JsonResponse(
                {
                    "status": "waiting_for_rpc",
                    "message": _(
                        "A rede ainda não encontrou esta hash. Consulte novamente com a mesma hash."
                    ),
                },
                status=202,
            )
        return JsonResponse(
            {
                "status": "submitted",
                "message": _("Transação enviada. Aguardando confirmação da rede."),
            }
        )


class UnitAuditorAssignmentConfirmView(UnitAuditorAssignmentActionView):
    """Check a stored transaction receipt and its expected event."""

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> JsonResponse:
        """Return pending, failed, confirmed or review status without a wallet prompt."""

        try:
            result = confirm_unit_auditor_assignment(self.get_attempt().pk)
        except ValidationError as error:
            return self.validation_error(error)
        except (ConnectionError, OSError, Web3Exception) as error:
            return self.service_unavailable(error)

        messages = {
            "pending": _(
                "A rede ainda não confirmou a designação. Consulte novamente em instantes."
            ),
            "failed": _("A transação falhou na rede. Você pode iniciar outra tentativa."),
            "confirmed": _("Auditor designado e confirmado na rede."),
            "needs_review": _("A designação precisa de conferência antes de continuar."),
        }
        return JsonResponse({"status": result.status, "message": messages[result.status]})
