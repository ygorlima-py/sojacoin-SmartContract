"""Input forms for company-scoped participant creation and editing."""

from __future__ import annotations

from typing import Any

from django import forms
from django.utils.translation import gettext_lazy as _

from companies.models import Company, CompanyMembership, Unit
from companies.rules.permissions import (
    effective_visibility_scope,
    get_accessible_units,
)
from companies.services.ownership import (
    configure_responsible_user_field,
    can_manage_company_ownership,
)
from utils.identifiers import (
    format_postal_code_display,
    format_tax_document_display,
    is_valid_cnpj,
    is_valid_cpf,
    is_valid_wallet_address,
    normalize_cnpj,
    normalize_postal_code,
    normalize_wallet_address,
)

from .models import Participant


INPUT_CLASSES = (
    "h-[38px] w-full rounded-lg border border-[#D4DDD6] bg-white px-3 py-2 text-sm "
    "text-[#18241C] transition focus:border-[#1E6B3C] focus:outline-none "
    "focus:ring-2 focus:ring-[#1E6B3C]/20"
)

TEXTAREA_CLASSES = (
    "w-full rounded-lg border border-[#D4DDD6] bg-white px-3 py-2 text-sm "
    "text-[#18241C] transition focus:border-[#1E6B3C] focus:outline-none "
    "focus:ring-2 focus:ring-[#1E6B3C]/20"
)


class ParticipantForm(forms.ModelForm):
    """Collect validated producer/company participant data for a company."""

    document = forms.CharField(
        label=_("CPF / CNPJ"),
        max_length=18,
        required=True,
    )
    postal_code = forms.CharField(
        label=_("CEP"),
        max_length=9,
        required=True,
    )
    street_address = forms.CharField(
        label=_("Endereço"),
        max_length=255,
        required=True,
    )
    address_number = forms.CharField(
        label=_("Número"),
        max_length=64,
        required=True,
    )
    neighborhood = forms.CharField(
        label=_("Bairro"),
        max_length=150,
        required=True,
    )
    city = forms.CharField(
        label=_("Município"),
        max_length=150,
        required=True,
    )
    state_uf = forms.ChoiceField(
        label=_("UF"),
        choices=(("", "UF"), *Unit.BrazilianState.choices),
        required=True,
    )
    email = forms.EmailField(
        label=_("E-mail"),
        required=False,
        widget=forms.EmailInput(attrs={"autocomplete": "email"}),
    )
    units = forms.ModelMultipleChoiceField(
        label=_("Filiais / Unidades atendidas"),
        queryset=Unit.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple(
            attrs={"class": "h-4 w-4 rounded border-[#D7DDD4] accent-[#1E6B3C]"}
        ),
    )

    class Meta:
        model = Participant
        fields = (
            "person_type",
            "name",
            "trade_name",
            "document",
            "phone",
            "email",
            "postal_code",
            "street_address",
            "address_number",
            "neighborhood",
            "city",
            "state_uf",
            "wallet_address",
            "notes",
            "active",
        )
        labels = {
            "person_type": "Tipo de pessoa",
            "name": "Nome completo / Razão social",
            "trade_name": "Nome fantasia / Apelido",
            "phone": "Telefone / WhatsApp",
            "wallet_address": "Carteira pública (EVM)",
            "notes": "Observações",
            "active": "Cadastro ativo",
        }
        help_texts = {
            "trade_name": "Opcional. Apelido, nome da fazenda ou grupo familiar.",
            "phone": "Opcional. Contato operacional do produtor.",
            "email": "Opcional. E-mail de contato do participante.",
            "wallet_address": "Opcional. Endereço público EVM (0x...) caso utilize carteira.",
            "notes": "Opcional. Anotações internas sobre o participante.",
            "active": "Desmarque para inativar o participante sem apagar o histórico.",
        }
        widgets = {
            "notes": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(
        self,
        *args: Any,
        company_id: int,
        membership: CompanyMembership | None = None,
        **kwargs: Any,
    ) -> None:
        """Apply consistent styling, placeholders, and company/branch unit scoping."""

        super().__init__(*args, **kwargs)
        self.company_id = company_id
        self.membership = membership

        if membership is not None:
            accessible_units = get_accessible_units(membership, active_only=True)
        else:
            accessible_units = Unit.objects.filter(
                company_id=company_id, active=True
            ).order_by("name", "pk")
        self.fields["units"].queryset = accessible_units

        company = (
            membership.company
            if membership is not None
            else Company.objects.get(pk=company_id)
        )
        can_assign_owner = configure_responsible_user_field(
            self,
            company=company,
            membership=membership,
            current_user_id=self.instance.responsible_user_id if self.instance.pk else None,
            actor_user_id=membership.user_id if membership is not None else None,
            field_class=INPUT_CLASSES,
        )
        if can_assign_owner and self.instance.pk:
            self.fields["cascade_responsible_user"] = forms.BooleanField(
                label=_("Transferir também fazendas, pedidos, CPRs, contratos e recebimentos vinculados"),
                required=False,
                initial=True,
                widget=forms.CheckboxInput(
                    attrs={
                        "class": "h-4 w-4 rounded border-[#D7DDD4] text-[#1E6B3C] focus:ring-[#1E6B3C]"
                    }
                ),
            )

        if not self.is_bound and self.instance.pk:
            if self.instance.document:
                self.initial["document"] = format_tax_document_display(self.instance.document)
            if self.instance.postal_code:
                self.initial["postal_code"] = format_postal_code_display(self.instance.postal_code)
            allowed_pks = set(accessible_units.values_list("pk", flat=True))
            self.initial["units"] = [
                pk
                for pk in self.instance.units.values_list("pk", flat=True)
                if pk in allowed_pks
            ]
        elif (
            not self.is_bound
            and membership is not None
            and effective_visibility_scope(membership) != CompanyMembership.VisibilityScope.ALL_UNITS
        ):
            self.initial["units"] = list(accessible_units.values_list("pk", flat=True))

        if not self.instance.pk:
            self.fields.pop("active", None)

        for field_name, field in self.fields.items():
            if field_name == "units":
                continue
            if field_name == "active":
                field.widget.attrs["class"] = (
                    "h-4 w-4 rounded border-[#D7DDD4] text-[#1E6B3C] focus:ring-[#1E6B3C]"
                )
            elif field_name == "notes":
                field.widget.attrs["class"] = TEXTAREA_CLASSES
            else:
                field.widget.attrs["class"] = INPUT_CLASSES

        self.fields["name"].widget.attrs.update(
            {"autocomplete": "name", "placeholder": _("Nome completo ou Razão social")}
        )
        self.fields["trade_name"].widget.attrs.update(
            {"placeholder": _("Ex.: Grupo Rancho Alegre (opcional)")}
        )
        self.fields["document"].widget.attrs.update(
            {"placeholder": "000.000.000-00", "inputmode": "numeric", "autocomplete": "off"}
        )
        self.fields["phone"].widget.attrs.update(
            {"placeholder": "(00) 00000-0000", "autocomplete": "tel"}
        )
        self.fields["email"].widget.attrs.update(
            {"placeholder": _("nome@exemplo.com")}
        )
        self.fields["postal_code"].widget.attrs.update(
            {"placeholder": "00000-000", "inputmode": "numeric", "autocomplete": "postal-code"}
        )
        self.fields["street_address"].widget.attrs.update(
            {"placeholder": _("Rua, Avenida, Rodovia ou Linha")}
        )
        self.fields["address_number"].widget.attrs.update(
            {"placeholder": _("Ex.: 120 ou S/N")}
        )
        self.fields["neighborhood"].widget.attrs.update(
            {"placeholder": _("Bairro ou Zona Rural")}
        )
        self.fields["city"].widget.attrs.update(
            {"placeholder": _("Município")}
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
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Informe o nome ou razão social do participante.")
        return name

    def clean_document(self) -> str:
        raw = (self.cleaned_data.get("document") or "").strip()
        normalized = normalize_cnpj(raw) if raw else ""
        if not normalized:
            raise forms.ValidationError("Informe o CPF ou CNPJ.")

        person_type = self.cleaned_data.get("person_type") or Participant.PersonType.INDIVIDUAL
        if person_type == Participant.PersonType.INDIVIDUAL and not is_valid_cpf(normalized):
            raise forms.ValidationError("Informe um CPF válido (11 dígitos).")
        if person_type == Participant.PersonType.COMPANY and not is_valid_cnpj(normalized):
            raise forms.ValidationError("Informe um CNPJ válido (14 caracteres).")

        duplicates = Participant.objects.filter(
            company_id=self.company_id,
            document=normalized,
        )
        if self.instance.pk:
            duplicates = duplicates.exclude(pk=self.instance.pk)
        if duplicates.exists():
            raise forms.ValidationError(
                "Já existe um participante com este CPF/CNPJ nesta empresa."
            )
        return normalized

    def clean_postal_code(self) -> str:
        postal_code = normalize_postal_code(self.cleaned_data.get("postal_code", ""))
        if len(postal_code) != 8:
            raise forms.ValidationError("Informe um CEP válido com 8 dígitos.")
        return postal_code

    def clean_street_address(self) -> str:
        value = (self.cleaned_data.get("street_address") or "").strip()
        if not value:
            raise forms.ValidationError("Informe o endereço.")
        return value

    def clean_address_number(self) -> str:
        value = (self.cleaned_data.get("address_number") or "").strip()
        if not value:
            raise forms.ValidationError("Informe o número ou S/N.")
        return value

    def clean_neighborhood(self) -> str:
        value = (self.cleaned_data.get("neighborhood") or "").strip()
        if not value:
            raise forms.ValidationError("Informe o bairro ou localidade.")
        return value

    def clean_city(self) -> str:
        value = (self.cleaned_data.get("city") or "").strip()
        if not value:
            raise forms.ValidationError("Informe o município.")
        return value

    def clean_email(self) -> str:
        return (self.cleaned_data.get("email") or "").strip().casefold()

    def clean_wallet_address(self) -> str:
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
