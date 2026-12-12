"""Store and retrieve private unit-audit report drafts."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction as db_transaction
from django.db.models import QuerySet
from django.utils import timezone
from django.utils.translation import gettext as _

from companies.models import Unit
from companies.rules.role_access import require_auditor_access
from receipts.services.documents import read_valid_receipt_pdf, receipt_pdf_hash

from ..models import UnitAuditReport
from .assignments import _get_confirmed_registration


def _report_queryset() -> QuerySet[UnitAuditReport]:
    """Return reports with the unit and deployment references needed by views."""

    return UnitAuditReport.objects.select_related(
        "unit",
        "registration_attempt__transaction__network",
        "registration_attempt__transaction__contract",
        "created_by",
    )


def list_unit_audit_reports(unit: Unit) -> list[UnitAuditReport]:
    """Return recent non-archived reports with their immutable attempt history."""

    return list(
        _report_queryset()
        .filter(unit=unit)
        .exclude(status=UnitAuditReport.Status.ARCHIVED)
        .prefetch_related("transaction_attempts__transaction")[:10]
    )


def get_unit_audit_report(*, company_id: int, unit_id: int, report_id: int) -> UnitAuditReport:
    """Resolve a report only when it belongs to the requested company and unit."""

    try:
        return _report_queryset().get(
            pk=report_id,
            unit_id=unit_id,
            unit__company_id=company_id,
        )
    except UnitAuditReport.DoesNotExist as error:
        raise ValidationError(_("Relatório de auditoria não encontrado.")) from error


def _private_pdf_payload(upload: UploadedFile) -> tuple[bytes, str, str]:
    """Return exact PDF bytes, a safe original name and the Keccak digest."""

    content = read_valid_receipt_pdf(upload)
    filename = Path((upload.name or "").replace("\\", "/")).name[:255]
    return content, filename, receipt_pdf_hash(content)


def save_unit_audit_draft(
    *,
    company_id: int,
    unit_id: int,
    actor: AbstractBaseUser,
    physical_inventory_kg: int | None,
    report_pdf: UploadedFile | None,
    report_id: int | None = None,
) -> UnitAuditReport:
    """Save a draft with a new or existing PDF, deleting replaced files after commit."""

    _membership, unit, _access_grant = require_auditor_access(actor, company_id, unit_id)
    registration = _get_confirmed_registration(unit)
    payload = _private_pdf_payload(report_pdf) if report_pdf is not None else None

    if physical_inventory_kg is not None and physical_inventory_kg < 0:
        raise ValidationError({"physical_inventory_kg": _("O estoque não pode ser negativo.")})

    stored_file_names: list[str] = []
    old_file_name = ""
    try:
        with db_transaction.atomic():
            Unit.objects.select_for_update().get(pk=unit.pk, company_id=company_id)
            if report_id is None:
                report = UnitAuditReport(
                    unit=unit,
                    registration_attempt=registration,
                    created_by=actor,
                )
            else:
                report = UnitAuditReport.objects.select_for_update().get(
                    pk=report_id,
                    unit=unit,
                    status=UnitAuditReport.Status.DRAFT,
                )
                if report.registration_attempt_id != registration.pk:
                    raise ValidationError(
                        _("O registro da unidade mudou. Crie um novo rascunho após conferi-lo.")
                    )

            if payload is None and not report.report_pdf:
                raise ValidationError({"report_pdf": _("Anexe o PDF para salvar o rascunho.")})

            report.physical_inventory_kg = physical_inventory_kg
            if payload is not None:
                content, filename, digest = payload
                old_file_name = report.report_pdf.name
                path = (
                    f"audits/company_{company_id}/unit_{unit.pk}/reports/"
                    f"{uuid4().hex}.pdf"
                )
                stored_name = default_storage.save(path, ContentFile(content))
                stored_file_names.append(stored_name)
                report.report_pdf = stored_name
                report.original_filename = filename
                report.size_bytes = len(content)
                report.report_hash = digest

            report.full_clean()
            report.save()

            if old_file_name and old_file_name != report.report_pdf.name:
                db_transaction.on_commit(lambda name=old_file_name: default_storage.delete(name))

            return report
    except UnitAuditReport.DoesNotExist as error:
        raise ValidationError(_("O rascunho não está mais disponível para edição.")) from error
    except Unit.DoesNotExist as error:
        raise ValidationError(_("A unidade foi alterada. Atualize a página.")) from error
    except Exception:
        for file_name in stored_file_names:
            default_storage.delete(file_name)
        raise


def archive_unit_audit_draft(
    *, company_id: int, unit_id: int, report_id: int, actor: AbstractBaseUser
) -> UnitAuditReport:
    """Hide a draft from the work list while preserving its audit history."""

    require_auditor_access(actor, company_id, unit_id)
    try:
        with db_transaction.atomic():
            report = UnitAuditReport.objects.select_for_update().get(
                pk=report_id,
                unit_id=unit_id,
                unit__company_id=company_id,
                status=UnitAuditReport.Status.DRAFT,
            )
            report.status = UnitAuditReport.Status.ARCHIVED
            report.archived_at = timezone.now()
            report.save(update_fields=("status", "archived_at", "updated_at"))
            return report
    except UnitAuditReport.DoesNotExist as error:
        raise ValidationError(_("Somente um rascunho pode ser descartado.")) from error


