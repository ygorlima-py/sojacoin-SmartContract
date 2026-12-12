"""Input forms for creating SJC redemption requests."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from django import forms
from django.utils.translation import gettext_lazy as _

from companies.models import Unit
from participants.models import Participant, ParticipantTerms

from .models import Redemption
from .services.creation import sjc_decimal_to_minimal_units
from .utils import get_participant_email_choices


INPUT_CLASSES = (
    "h-[42px] w-full rounded-[7px] border border-[#D7DDD4] bg-white px-3 "
    "text-[13px] text-[#17211A] outline-none transition focus:border-[#1E6B3C] "
    "focus:ring-2 focus:ring-[#1E6B3C]/15"
)
TEXTAREA_CLASSES = (
    "w-full rounded-[7px] border border-[#D7DDD4] bg-white px-3 py-2.5 "
    "text-[13px] text-[#17211A] outline-none transition focus:border-[#1E6B3C] "
    "focus:ring-2 focus:ring-[#1E6B3C]/15"
)


class RegisteredUnitChoiceField(forms.ModelChoiceField):
    """Show unit name, code and on-chain ID in each unit choice."""

    def label_from_instance(self, unit: Unit) -> str:
        """Return a clear label distinguishing active registered units."""

        return f"{unit.name} — {unit.code} (ID na rede: {unit.chain_unit_id})"


class ConfirmedParticipantChoiceField(forms.ModelChoiceField):
    """Show participant name and abbreviated wallet address."""

    def label_from_instance(self, participant: Participant) -> str:
        """Return a label identifying the participant and signing wallet."""

        wallet = participant.wallet_address or ""
        short_wallet = f"{wallet[:6]}...{wallet[-4:]}" if len(wallet) >= 12 else wallet
        return f"{participant.name} ({short_wallet})"


class RedemptionCreateForm(forms.Form):
    """Collect validated local redemption parameters before participant signing."""

    unit = RegisteredUnitChoiceField(
        label="Unidade de retirada",
        queryset=Unit.objects.none(),
        empty_label=_("Selecione a unidade"),
        help_text="Unidades ativas e já registradas na blockchain.",
    )
    participant = ConfirmedParticipantChoiceField(
        label="Participante detentor",
        queryset=Participant.objects.none(),
        empty_label=_("Selecione o participante"),
        help_text="Somente participantes com cadastro confirmado na blockchain.",
    )
    kind = forms.ChoiceField(
        label="Tipo de resgate",
        choices=Redemption.Kind.choices,
        initial=Redemption.Kind.PHYSICAL_WITHDRAWAL,
        widget=forms.RadioSelect,
    )
    amount_sjc = forms.DecimalField(
        label="Quantidade em SJC",
        min_value=Decimal("0.01"),
        max_digits=18,
        decimal_places=2,
        help_text="Informe até 2 casas decimais (1,00 SJC = 60,00 kg de soja).",
        widget=forms.NumberInput(
            attrs={
                "min": "0.01",
                "step": "0.01",
                "placeholder": "0,00",
                "inputmode": "decimal",
            }
        ),
    )
    notes = forms.CharField(
        label="Observações operacionais",
        required=False,
        max_length=1000,
        help_text="Opcional. Ex.: placa do veículo, janela de carregamento ou referência interna.",
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "placeholder": _("Informações de apoio para a operação no armazém (opcional)"),
            }
        ),
    )

    def __init__(self, *args: Any, company_id: int, **kwargs: Any) -> None:
        """Restrict unit and participant choices to the active company scope."""

        super().__init__(*args, **kwargs)
        self.company_id = company_id
        self.fields["unit"].queryset = Unit.objects.filter(
            company_id=company_id,
            active=True,
            chain_unit_id__gt=0,
        ).order_by("name", "code")
        self.fields["participant"].queryset = (
            Participant.objects.filter(
                company_id=company_id,
                terms_versions__status=ParticipantTerms.Status.CONFIRMED,
            )
            .distinct()
            .order_by("name", "pk")
        )

        for field_name, field in self.fields.items():
            if field_name == "kind":
                continue
            if isinstance(field.widget, forms.Textarea):
                field.widget.attrs["class"] = TEXTAREA_CLASSES
                continue
            field.widget.attrs["class"] = INPUT_CLASSES
            if field_name in {"unit", "participant"}:
                field.widget.attrs["class"] += " appearance-none"

    def clean_amount_sjc(self) -> Decimal:
        """Validate 2-decimal precision and positive minimal SJC conversion."""

        amount_sjc = self.cleaned_data["amount_sjc"]
        sjc_decimal_to_minimal_units(amount_sjc)
        return amount_sjc


class RedemptionLocalCancelForm(forms.Form):
    """Collect an optional operational reason when canceling a local draft."""

    reason = forms.CharField(
        label="Motivo do cancelamento",
        required=False,
        max_length=500,
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "class": TEXTAREA_CLASSES,
                "placeholder": _("Ex.: erro de digitação na quantidade ou mudança de unidade (opcional)"),
            }
        ),
    )


class RedemptionRequestEmailForm(forms.Form):
    """Select one registered/known participant email address for link delivery."""

    email_choice = forms.ChoiceField(
        label=_("E-mail do participante"),
        required=True,
        widget=forms.Select(
            attrs={
                "class": f"{INPUT_CLASSES} appearance-none pr-9",
            }
        ),
    )

    def __init__(self, *args: Any, participant: Participant | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        known_choices = get_participant_email_choices(participant) if participant is not None else []
        self.has_email_choices = bool(known_choices)
        
        if known_choices:
            self.fields["email_choice"].choices = known_choices
            if not self.is_bound:
                self.initial["email_choice"] = known_choices[0][0]
        else:
            self.fields["email_choice"].choices = [
                ("", _("Nenhum e-mail cadastrado para este participante")),
            ]
            self.fields["email_choice"].widget.attrs["disabled"] = True

    def clean(self) -> dict[str, Any]:
        """Ensure the selected address belongs strictly to the participant's known emails."""

        cleaned_data = super().clean()
        if not self.has_email_choices:
            self.add_error(
                "email_choice",
                _("Cadastre um e-mail no participante antes de enviar o link."),
            )
            return cleaned_data

        selected = (cleaned_data.get("email_choice") or "").strip().casefold()
        known_values = {value for value, _label in self.fields["email_choice"].choices if value}
        if not selected or selected not in known_values:
            self.add_error("email_choice", _("Selecione um e-mail válido da lista."))
            return cleaned_data

        cleaned_data["resolved_email"] = selected
        return cleaned_data


class RedemptionCompleteForm(forms.Form):
    """Capture physical delivered weight, NF-e key and outbound PDFs for settlement."""

    delivered_weight_kg = forms.IntegerField(
        min_value=1,
        label=_("Peso físico entregue (kg)"),
        widget=forms.NumberInput(
            attrs={
                "min": "1",
                "step": "1",
                "inputmode": "numeric",
                "placeholder": "Ex.: 600",
                "class": INPUT_CLASSES,
            }
        ),
    )
    return_tax_invoice_key = forms.CharField(
        min_length=44,
        max_length=44,
        label=_("Chave de acesso da NF-e de retorno"),
        widget=forms.TextInput(
            attrs={
                "maxlength": "44",
                "inputmode": "numeric",
                "pattern": "[0-9]{44}",
                "placeholder": _("44 dígitos numéricos da NF-e de retorno"),
                "class": f"{INPUT_CLASSES} font-mono text-xs",
            }
        ),
    )
    return_tax_invoice_pdf = forms.FileField(
        required=False,
        label=_("NF-e de retorno (PDF)"),
        widget=forms.ClearableFileInput(
            attrs={
                "accept": "application/pdf,.pdf",
                "class": "block w-full text-xs text-slate-700 file:mr-3 file:rounded-lg file:border file:border-slate-300 file:bg-white file:px-3 file:py-1.5 file:text-xs file:font-semibold file:text-slate-700 hover:file:bg-slate-50",
            }
        ),
    )
    outbound_weighing_ticket_pdf = forms.FileField(
        required=False,
        label=_("Romaneio de saída (PDF opcional)"),
        widget=forms.ClearableFileInput(
            attrs={
                "accept": "application/pdf,.pdf",
                "class": "block w-full text-xs text-slate-700 file:mr-3 file:rounded-lg file:border file:border-slate-300 file:bg-white file:px-3 file:py-1.5 file:text-xs file:font-semibold file:text-slate-700 hover:file:bg-slate-50",
            }
        ),
    )

    def __init__(self, *args: Any, max_weight_kg: int | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if max_weight_kg is not None and max_weight_kg >= 1:
            self.fields["delivered_weight_kg"].initial = max_weight_kg
            self.fields["delivered_weight_kg"].widget.attrs["max"] = str(max_weight_kg)
