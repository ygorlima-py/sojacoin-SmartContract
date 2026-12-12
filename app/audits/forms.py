"""Forms for saving an editable unit-audit draft."""

from __future__ import annotations

from typing import Any

from django import forms
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.utils.translation import gettext_lazy as _

from receipts.services.documents import read_valid_receipt_pdf

from .models import UnitAuditReport


class UnitAuditReportForm(forms.ModelForm):
    """Collect the counted inventory and require a PDF for every draft save."""

    report_pdf = forms.FileField(
        label=_("Relatório de auditoria"),
        widget=forms.FileInput(attrs={"accept": "application/pdf,.pdf"}),
        error_messages={"required": _("Anexe o PDF para salvar o rascunho.")},
    )

    class Meta:
        model = UnitAuditReport
        fields = ("physical_inventory_kg",)
        labels = {"physical_inventory_kg": _("Estoque físico contado")}
        widgets = {
            "physical_inventory_kg": forms.NumberInput(
                attrs={"min": "0", "step": "1", "inputmode": "numeric"}
            ),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Keep a previously attached PDF when editing an existing draft."""

        super().__init__(*args, **kwargs)
        self.fields["report_pdf"].required = not self.instance.report_pdf

    def clean_report_pdf(self) -> UploadedFile | None:
        """Reject files that do not pass the existing bounded PDF checks."""

        upload = self.cleaned_data.get("report_pdf")
        if upload is not None:
            try:
                read_valid_receipt_pdf(upload)
            except ValidationError as error:
                raise forms.ValidationError(error.messages) from error

        return upload
