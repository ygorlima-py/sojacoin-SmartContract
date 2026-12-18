"""Forms for commercial barter orders, CPRs, trading contracts, deliveries, and settlements."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from barter.models import (
    KG_PER_BAG,
    CPR,
    BarterOrder,
    Currency,
    TradingContract,
    TradingContractAllocation,
    TradingDelivery,
    TradingSettlement,
)
from companies.models import Company, Unit
from geomonitoring.models import FarmProperty
from participants.models import Participant

INPUT_CLASS = (
    "w-full rounded-lg border border-[#D4DDD6] bg-white px-3 py-2 text-sm "
    "text-[#18241C] transition focus:border-[#1E6B3C] focus:outline-none "
    "focus:ring-2 focus:ring-[#1E6B3C]/20"
)
TEXTAREA_CLASS = f"{INPUT_CLASS} min-h-[84px]"
FILE_CLASS = (
    "block w-full cursor-pointer rounded-lg border border-[#D4DDD6] bg-[#F9FAF7] "
    "px-3 py-2 text-xs text-[#18241C] file:mr-3 file:cursor-pointer file:rounded-md "
    "file:border-0 file:bg-[#E9F2EC] file:px-2.5 file:py-1 file:text-xs "
    "file:font-semibold file:text-[#1E6B3C]"
)


def _apply_tailwind_widgets(form: forms.BaseForm) -> None:
    """Apply consistent Tailwind classes to all form widgets."""

    for field in form.fields.values():
        widget = field.widget
        if isinstance(widget, forms.CheckboxSelectMultiple):
            continue
        if isinstance(widget, forms.FileInput):
            widget.attrs.setdefault("class", FILE_CLASS)
        elif isinstance(widget, forms.Textarea):
            widget.attrs.setdefault("class", TEXTAREA_CLASS)
        else:
            widget.attrs.setdefault("class", INPUT_CLASS)


ALLOWED_ORDER_DOC_EXTS = {".pdf", ".jpg", ".jpeg", ".png", ".webp"}


class BarterOrderForm(forms.ModelForm):
    """Create a company-scoped BarterOrder with bag-based auto-calculation."""

    locked_bags = forms.DecimalField(
        label=_("Quantidade de sacas (sc)"),
        min_value=Decimal("0.01"),
        max_digits=12,
        decimal_places=2,
        widget=forms.NumberInput(
            attrs={"step": "0.01", "min": "0.01", "placeholder": "Ex.: 1000"}
        ),
    )

    class Meta:
        model = BarterOrder
        fields = (
            "order_number",
            "participant",
            "farm_property",
            "crop_year",
            "due_date",
            "delivery_mode",
            "delivery_unit",
            "currency",
            "locked_price_per_bag",
            "package_description",
            "order_document",
        )
        widgets = {
            "order_number": forms.TextInput(attrs={"placeholder": "Ex.: PED-2026-001"}),
            "crop_year": forms.TextInput(attrs={"placeholder": "Ex.: 2025/2026"}),
            "due_date": forms.DateInput(attrs={"type": "date"}),
            "locked_price_per_bag": forms.NumberInput(
                attrs={"step": "0.01", "min": "0.01", "placeholder": "Ex.: 120.00"}
            ),
            "package_description": forms.Textarea(
                attrs={"rows": 3, "placeholder": "Opcional: detalhes dos insumos (fertilizantes, defensivos, sementes)..."}
            ),
            "order_document": forms.FileInput(
                attrs={"accept": ".pdf,image/jpeg,image/png,image/webp"}
            ),
        }

    def __init__(self, *args, company: Company, **kwargs) -> None:
        self.company = company
        super().__init__(*args, **kwargs)
        self.instance.company = company
        if self.instance.pk and self.instance.locked_kg:
            self.initial.setdefault(
                "locked_bags",
                (Decimal(self.instance.locked_kg) / Decimal(KG_PER_BAG)).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                ),
            )
        self.fields["participant"].queryset = Participant.objects.filter(
            company=company
        ).order_by("name")
        self.fields["farm_property"].queryset = FarmProperty.objects.filter(
            company=company
        ).order_by("name")
        self.fields["farm_property"].required = False
        self.fields["delivery_unit"].queryset = Unit.objects.filter(
            company=company
        ).order_by("name")
        self.fields["delivery_unit"].required = False
        _apply_tailwind_widgets(self)

    def clean_order_document(self):
        doc = self.cleaned_data.get("order_document")
        if doc and hasattr(doc, "name"):
            name_lower = doc.name.lower()
            if not any(name_lower.endswith(ext) for ext in ALLOWED_ORDER_DOC_EXTS):
                raise ValidationError(
                    _("Envie um arquivo PDF ou imagem (JPG, PNG ou WEBP).")
                )
        return doc

    def clean(self) -> dict:
        cleaned_data = super().clean()
        bags = cleaned_data.get("locked_bags")
        price = cleaned_data.get("locked_price_per_bag")
        if bags and price:
            locked_kg = int(
                (bags * Decimal(KG_PER_BAG)).to_integral_value(rounding=ROUND_HALF_UP)
            )
            if locked_kg <= 0:
                self.add_error(
                    "locked_bags", _("A quantidade de sacas deve resultar em ao menos 1 kg.")
                )
            else:
                self.instance.locked_kg = locked_kg
                self.instance.package_value = (bags * price).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
        return cleaned_data


class TradingContractForm(forms.ModelForm):
    """Create a company-scoped external TradingContract (CCV + assignment)."""

    class Meta:
        model = TradingContract
        fields = (
            "participant",
            "trading_name",
            "trading_cnpj",
            "contract_number",
            "delivery_location",
            "freight_mode",
            "delivery_start_date",
            "delivery_end_date",
            "crop_year",
            "total_contract_kg",
            "assigned_to_revenda_kg",
            "currency",
            "pricing_type",
            "price_per_bag",
            "fixing_party",
            "fixing_deadline",
            "pricing_formula_notes",
            "assignment_type",
            "withholding_notes",
            "assignment_document",
        )
        widgets = {
            "delivery_start_date": forms.DateInput(attrs={"type": "date"}),
            "delivery_end_date": forms.DateInput(attrs={"type": "date"}),
            "fixing_deadline": forms.DateInput(attrs={"type": "date"}),
            "pricing_formula_notes": forms.Textarea(
                attrs={
                    "rows": 2,
                    "placeholder": "Ex.: CBOT + prêmio Paranaguá − frete, PTAX venda D-1",
                }
            ),
            "withholding_notes": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, company: Company, **kwargs) -> None:
        self.company = company
        super().__init__(*args, **kwargs)
        self.instance.company = company
        self.fields["price_per_bag"].required = False
        self.fields["participant"].queryset = Participant.objects.filter(
            company=company
        ).order_by("name")
        _apply_tailwind_widgets(self)


class TradingContractAllocationForm(forms.ModelForm):
    """Allocate a BarterOrder quota to an assigned TradingContract."""

    class Meta:
        model = TradingContractAllocation
        fields = ("barter_order", "allocated_kg")

    def __init__(self, *args, trading_contract: TradingContract, **kwargs) -> None:
        self.trading_contract = trading_contract
        super().__init__(*args, **kwargs)
        self.instance.trading_contract = trading_contract
        self.fields["barter_order"].queryset = (
            BarterOrder.objects.filter(
                company_id=trading_contract.company_id,
                participant_id=trading_contract.participant_id,
                delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            )
            .exclude(status=BarterOrder.Status.CANCELED)
            .order_by("due_date", "order_number")
        )
        _apply_tailwind_widgets(self)


class TradingDeliveryForm(forms.ModelForm):
    """Register a physical truck delivery (romaneio) and optional NF-e on a TradingContract."""

    class Meta:
        model = TradingDelivery
        fields = (
            "romaneio_number",
            "delivered_at",
            "truck_plate",
            "gross_weight_kg",
            "tare_kg",
            "moisture_deduction_kg",
            "impurity_deduction_kg",
            "damaged_deduction_kg",
            "other_deductions_kg",
            "romaneio_document",
            "nfe_access_key",
            "nfe_number",
            "nfe_contract_ref",
            "nfe_document",
        )
        widgets = {
            "delivered_at": forms.DateTimeInput(attrs={"type": "datetime-local"}),
        }

    def __init__(self, *args, trading_contract: TradingContract, **kwargs) -> None:
        self.trading_contract = trading_contract
        super().__init__(*args, **kwargs)
        self.instance.trading_contract = trading_contract
        _apply_tailwind_widgets(self)


class AttachDeliveryNFeForm(forms.Form):
    """Attach or fix NF-e reference on an existing TradingDelivery."""

    nfe_access_key = forms.CharField(
        label=_("Chave de acesso da NF-e (44 dígitos)"),
        max_length=44,
    )
    nfe_number = forms.CharField(
        label=_("Número da NF-e"),
        max_length=32,
        required=False,
    )
    nfe_contract_ref = forms.CharField(
        label=_("Contrato informado na NF-e"),
        max_length=64,
    )
    nfe_document = forms.FileField(
        label=_("DANFE (PDF)"),
        required=False,
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        _apply_tailwind_widgets(self)


class TradingSettlementForm(forms.ModelForm):
    """Register a TED/PIX settlement from a Trading to abate orders and CPRs."""

    deliveries = forms.ModelMultipleChoiceField(
        queryset=TradingDelivery.objects.none(),
        required=False,
        label=_("Romaneios liquidados (opcional)"),
        widget=forms.CheckboxSelectMultiple,
    )

    class Meta:
        model = TradingSettlement
        fields = (
            "settled_at",
            "settled_kg",
            "gross_amount_brl",
            "withholdings_brl",
            "ptax_rate",
            "payment_reference",
            "payment_proof",
            "deliveries",
            "notes",
        )
        widgets = {
            "settled_at": forms.DateInput(attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, trading_contract: TradingContract, **kwargs) -> None:
        self.trading_contract = trading_contract
        super().__init__(*args, **kwargs)
        self.instance.trading_contract = trading_contract
        if trading_contract.currency != Currency.USD:
            self.fields.pop("ptax_rate", None)
        self.fields["deliveries"].queryset = TradingDelivery.objects.filter(
            trading_contract=trading_contract
        ).order_by("-delivered_at", "-pk")
        _apply_tailwind_widgets(self)


class CPRForm(forms.ModelForm):
    """Create a company-scoped physical CPR guarantee."""

    class Meta:
        model = CPR
        fields = (
            "cpr_number",
            "participant",
            "crop_year",
            "delivery_unit",
            "initial_kg",
            "due_date",
            "priority",
            "orders",
            "signed_document",
        )
        widgets = {
            "due_date": forms.DateInput(attrs={"type": "date"}),
            "orders": forms.CheckboxSelectMultiple,
        }

    def __init__(self, *args, company: Company, **kwargs) -> None:
        self.company = company
        super().__init__(*args, **kwargs)
        self.instance.company = company
        self.fields["participant"].queryset = Participant.objects.filter(
            company=company
        ).order_by("name")
        self.fields["delivery_unit"].queryset = Unit.objects.filter(
            company=company
        ).order_by("name")
        self.fields["delivery_unit"].required = False
        self.fields["orders"].queryset = BarterOrder.objects.filter(
            company=company
        ).exclude(status=BarterOrder.Status.CANCELED).order_by("-created_at")
        self.fields["orders"].required = False
        _apply_tailwind_widgets(self)
