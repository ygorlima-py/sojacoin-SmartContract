"""Input forms for company-scoped participant creation."""

from __future__ import annotations

from typing import Any

from django import forms
from django.utils.translation import gettext_lazy as _

from utils.identifiers import is_valid_wallet_address, normalize_wallet_address

from .models import Participant


INPUT_CLASSES = (
    "h-[42px] w-full rounded-[7px] border border-[#D7DDD4] bg-white px-3 "
    "text-[13px] text-[#17211A] outline-none transition focus:border-[#1E6B3C] "
    "focus:ring-2 focus:ring-[#1E6B3C]/15"
)


class ParticipantForm(forms.ModelForm):
    """Collect participant identity fields supplied by a company user."""

    email = forms.EmailField(
        label=_("E-mail do participante"),
        required=False,
        widget=forms.EmailInput(attrs={"autocomplete": "email"}),
    )

    class Meta:
        model = Participant
        fields = ("name", "email", "wallet_address")
        labels = {
            "name": "Nome do participante",
            "email": "E-mail do participante",
            "wallet_address": "Carteira pública do participante",
        }
        help_texts = {
            "email": "Opcional. E-mail de contato do participante.",
            "wallet_address": "Opcional. Informe o endereço público EVM (0x...) caso utilize carteira.",
        }

    def __init__(self, *args: Any, company_id: int, **kwargs: Any) -> None:
        """Keep duplicate checks within the company selected by the URL."""

        super().__init__(*args, **kwargs)
        self.company_id = company_id
        for field in self.fields.values():
            field.widget.attrs["class"] = INPUT_CLASSES
        self.fields["name"].widget.attrs.update(
            {"autocomplete": "name", "placeholder": _("Nome completo")}
        )
        self.fields["email"].widget.attrs.update(
            {"placeholder": _("nome@exemplo.com")}
        )
        self.fields["wallet_address"].widget.attrs.update(
            {
                "autocomplete": "off",
                "inputmode": "text",
                "placeholder": "0x...",
                "spellcheck": "false",
            }
        )

    def clean_name(self) -> str:
        """Trim and require the participant display name."""

        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Informe o nome do participante.")
        return name

    def clean_email(self) -> str:
        """Normalize the participant contact email when provided."""

        return (self.cleaned_data.get("email") or "").strip().casefold()

    def clean_wallet_address(self) -> str:
        """Validate and deduplicate optional EVM wallet addresses within the company."""

        raw = (self.cleaned_data.get("wallet_address") or "").strip()
        if not raw:
            return ""
        address = normalize_wallet_address(raw)
        if not is_valid_wallet_address(address):
            raise forms.ValidationError("Informe uma carteira EVM válida, iniciada por 0x.")
        duplicates = Participant.objects.filter(
            company_id=self.company_id,
            wallet_address_normalized=address,
        )
        if self.instance.pk:
            duplicates = duplicates.exclude(pk=self.instance.pk)
        if duplicates.exists():
            raise forms.ValidationError(
                "Esta carteira já está cadastrada nesta empresa."
            )
        return address
