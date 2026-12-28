"""Forms for commercial barter orders, CPRs, trading contracts, deliveries, and settlements."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from barter.models import (
    KG_PER_BAG,
    CPR,
    BarterOrder,
    BarterOrderInvoice,
    CPRDocument,
    Currency,
    ThirdPartyCreditor,
    TradingCompany,
    TradingContract,
    TradingContractAllocation,
    TradingDelivery,
    TradingSettlement,
    TradingWarehouse,
)
from barter.services.cpr import resolve_order_cpr_defaults
from companies.models import Company, CompanyMembership, Unit
from companies.rules.permissions import (
    effective_visibility_scope,
    get_accessible_units,
    resolve_unit_for_membership,
    visible_participants_for_membership,
    visible_queryset_for_membership,
)
from companies.services.ownership import configure_responsible_user_field
from geomonitoring.models import FarmProperty
from geomonitoring.rules import visible_farms_for_user
from participants.models import Participant
from utils.identifiers import is_valid_cnpj, is_valid_cpf_or_cnpj, normalize_cnpj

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
        if isinstance(widget, forms.CheckboxInput):
            widget.attrs.setdefault(
                "class",
                "h-4 w-4 rounded border-[#D4DDD6] text-[#1E6B3C] focus:ring-[#1E6B3C]",
            )
            continue
        if isinstance(widget, forms.FileInput):
            widget.attrs.setdefault("class", FILE_CLASS)
        elif isinstance(widget, forms.Textarea):
            widget.attrs.setdefault("class", TEXTAREA_CLASS)
        else:
            widget.attrs.setdefault("class", INPUT_CLASS)


ALLOWED_ORDER_DOC_EXTS = {".pdf", ".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_DELIVERY_DOC_EXTS = ALLOWED_ORDER_DOC_EXTS | {".xlsx", ".xls", ".csv"}
ALLOWED_NFE_DOC_EXTS = {".pdf", ".xml"}
ALLOWED_CPR_DOC_EXTS = {".pdf"}


def _validate_upload_extension(doc, allowed_exts: set[str], error_message: str):
    """Validate uploaded file suffix when a filename is present."""

    if doc and hasattr(doc, "name"):
        name_lower = doc.name.lower()
        if not any(name_lower.endswith(ext) for ext in allowed_exts):
            raise ValidationError(error_message)
    return doc


def _resolve_bags_or_kg(
    form: forms.BaseForm,
    cleaned_data: dict[str, Any],
    *,
    bags_field: str,
    kg_field: str,
    empty_error: str,
) -> None:
    """Populate integer kg on cleaned_data/instance from a bags field or fallback kg field."""

    bags = cleaned_data.get(bags_field)
    kg = cleaned_data.get(kg_field)
    if bags is not None:
        computed_kg = int(
            (bags * Decimal(KG_PER_BAG)).to_integral_value(rounding=ROUND_HALF_UP)
        )
        if computed_kg <= 0:
            form.add_error(
                bags_field,
                _("A quantidade de sacas deve resultar em ao menos 1 kg."),
            )
        else:
            cleaned_data[kg_field] = computed_kg
            setattr(form.instance, kg_field, computed_kg)
    elif kg and kg > 0:
        setattr(form.instance, kg_field, kg)
    else:
        form.add_error(bags_field, empty_error)


def get_crop_year_choices(current_value: str = "") -> list[tuple[str, str]]:
    """Return dynamic crop-year options (e.g. '2026/2027'), retiring the prior cycle in May."""
    today = timezone.localdate()
    base_year = today.year if today.month >= 5 else today.year - 1
    years = [f"{y}/{y + 1}" for y in range(base_year, base_year + 3)]
    choices = [(cy, cy) for cy in years]
    if current_value and current_value not in years:
        choices.insert(0, (current_value, current_value))
    return choices


def _configure_branch_unit_field(
    form: forms.ModelForm,
    *,
    company: Company,
    membership: CompanyMembership | None,
) -> None:
    """Scope the owning branch `unit` field according to the member's visibility."""

    form.membership = membership
    unit_field = form.fields["unit"]
    if membership is None:
        unit_qs = Unit.objects.filter(company=company, active=True).order_by("name", "pk")
        if form.instance.pk and form.instance.unit_id:
            unit_qs = Unit.objects.filter(
                Q(company=company, active=True) | Q(pk=form.instance.unit_id)
            ).order_by("name", "pk")
        unit_field.queryset = unit_qs
        unit_field.required = False
        unit_field.empty_label = _("Matriz / Geral (todas as filiais)")
        return

    scope = effective_visibility_scope(membership)
    if scope == CompanyMembership.VisibilityScope.ALL_UNITS:
        unit_qs = Unit.objects.filter(company=company, active=True).order_by("name", "pk")
        if form.instance.pk and form.instance.unit_id:
            unit_qs = Unit.objects.filter(
                Q(company=company, active=True) | Q(pk=form.instance.unit_id)
            ).order_by("name", "pk")
        unit_field.queryset = unit_qs
        unit_field.required = False
        unit_field.empty_label = _("Matriz / Geral (todas as filiais)")
        return

    accessible_units = get_accessible_units(membership, active_only=True)
    unit_list = list(accessible_units)
    unit_field.queryset = accessible_units
    unit_field.required = bool(unit_list)
    unit_field.empty_label = _("Selecione a filial")
    if not form.is_bound and not form.instance.pk and len(unit_list) == 1:
        form.initial.setdefault("unit", unit_list[0].pk)


def _configure_ownership_fields(
    form: forms.ModelForm,
    *,
    company: Company,
    membership: CompanyMembership | None,
) -> None:
    """Configure branch `unit` and admin-only `responsible_user` fields together."""

    _configure_branch_unit_field(form, company=company, membership=membership)
    configure_responsible_user_field(
        form,
        company=company,
        membership=membership,
        current_user_id=form.instance.responsible_user_id if form.instance.pk else None,
        actor_user_id=membership.user_id if membership is not None else None,
        field_class=INPUT_CLASS,
    )


def _resolve_branch_unit_in_clean(form: forms.ModelForm, cleaned_data: dict) -> None:
    """Validate and auto-resolve the owning branch `unit` in form clean."""

    membership = getattr(form, "membership", None)
    if membership is None:
        return
    try:
        resolved = resolve_unit_for_membership(membership, cleaned_data.get("unit"))
    except ValidationError as exc:
        form.add_error("unit", exc.messages[0])
        return
    cleaned_data["unit"] = resolved
    form.instance.unit = resolved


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
            "unit",
            "responsible_user",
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
            "due_date": forms.DateInput(attrs={"type": "date"}),
            "locked_price_per_bag": forms.NumberInput(
                attrs={"step": "0.01", "min": "0.01", "placeholder": "Ex.: 120.00"}
            ),
            "package_description": forms.Textarea(
                attrs={
                    "rows": 3,
                    "maxlength": 500,
                    "placeholder": "Opcional: detalhes dos insumos (fertilizantes, defensivos, sementes)...",
                }
            ),
            "order_document": forms.FileInput(
                attrs={"accept": ".pdf,image/jpeg,image/png,image/webp"}
            ),
        }

    def __init__(
        self,
        *args,
        company: Company,
        membership: CompanyMembership | None = None,
        **kwargs,
    ) -> None:
        self.company = company
        super().__init__(*args, **kwargs)
        self.instance.company = company
        _configure_ownership_fields(self, company=company, membership=membership)
        if self.instance.pk and self.instance.locked_kg:
            self.initial.setdefault(
                "locked_bags",
                (Decimal(self.instance.locked_kg) / Decimal(KG_PER_BAG)).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                ),
            )

        if membership is not None:
            self.fields["participant"].queryset = visible_participants_for_membership(
                membership
            ).order_by("name")
            self.fields["farm_property"].queryset = visible_farms_for_user(
                membership.user, company=company
            ).order_by("name")
        else:
            self.fields["participant"].queryset = Participant.objects.filter(
                company=company
            ).order_by("name")
            self.fields["farm_property"].queryset = FarmProperty.objects.filter(
                company=company
            ).order_by("name")
        self.fields["participant"].label_from_instance = lambda obj: obj.name
        self.fields["farm_property"].required = False
        self.fields["farm_property"].label_from_instance = lambda farm: farm.name
        order_unit_filter = Q(active=True, is_warehouse=True)
        if self.instance.pk and self.instance.delivery_unit_id:
            order_unit_filter |= Q(pk=self.instance.delivery_unit_id)
        self.fields["delivery_unit"].queryset = (
            Unit.objects.filter(company=company)
            .filter(order_unit_filter)
            .order_by("name")
        )
        self.fields["delivery_unit"].required = False
        self.fields["crop_year"] = forms.ChoiceField(
            label=_("Safra"),
            choices=get_crop_year_choices(self.instance.crop_year if self.instance.pk else ""),
        )
        self.commercial_fields_locked = bool(
            self.instance.pk
            and (
                self.instance.delivered_physical_kg > 0
                or self.instance.settled_financial_kg > 0
                or self.instance.own_unit_deliveries.exists()
                or self.instance.settlement_allocations.exists()
                or self.instance.trading_allocations.exists()
            )
        )
        if self.commercial_fields_locked:
            for locked_field in (
                "participant",
                "delivery_mode",
                "delivery_unit",
                "currency",
                "locked_bags",
                "locked_price_per_bag",
            ):
                self.fields[locked_field].disabled = True
        _apply_tailwind_widgets(self)

    def clean_order_document(self):
        return _validate_upload_extension(
            self.cleaned_data.get("order_document"),
            ALLOWED_ORDER_DOC_EXTS,
            _("Envie um arquivo PDF ou imagem (JPG, PNG ou WEBP)."),
        )

    def clean(self) -> dict:
        cleaned_data = super().clean()
        _resolve_branch_unit_in_clean(self, cleaned_data)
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


class BarterOrderInvoiceForm(forms.ModelForm):
    """Attach an input NF-e invoice (metadata + optional PDF, image, or XML) to a BarterOrder."""

    class Meta:
        model = BarterOrderInvoice
        fields = (
            "invoice_number",
            "issued_at",
            "access_key",
            "invoice_value",
            "document",
            "notes",
        )
        widgets = {
            "invoice_number": forms.TextInput(attrs={"placeholder": "Ex.: 12345"}),
            "issued_at": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "access_key": forms.TextInput(
                attrs={
                    "placeholder": "44 dígitos numéricos (opcional)",
                    "inputmode": "numeric",
                    "maxlength": "44",
                }
            ),
            "invoice_value": forms.NumberInput(
                attrs={"step": "0.01", "min": "0.01", "placeholder": "Opcional · Ex.: 120000.00"}
            ),
            "document": forms.FileInput(
                attrs={"accept": ".pdf,.jpg,.jpeg,.png,.webp,.xml,application/pdf,image/*,text/xml,application/xml"}
            ),
            "notes": forms.TextInput(
                attrs={
                    "placeholder": "Ex.: Sementes / Defensivos / Fertilizantes (opcional)",
                    "maxlength": "300",
                }
            ),
        }

    def __init__(
        self, *args, barter_order: BarterOrder, created_by: Any = None, **kwargs
    ) -> None:
        self.barter_order = barter_order
        super().__init__(*args, **kwargs)
        self.instance.barter_order = barter_order
        if created_by is not None:
            self.instance.created_by = created_by
        if not self.instance.pk and not self.is_bound:
            self.initial.setdefault("issued_at", timezone.localdate())
        _apply_tailwind_widgets(self)

    def clean_access_key(self) -> str:
        digits = "".join(ch for ch in (self.cleaned_data.get("access_key") or "") if ch.isdigit())
        if not digits:
            return ""
        if len(digits) != 44:
            raise ValidationError(
                _("A chave de acesso da NF-e deve ter exatamente 44 dígitos.")
            )
        qs = BarterOrderInvoice.objects.filter(
            barter_order=self.barter_order, access_key=digits
        )
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ValidationError(
                _("Esta chave de acesso NF-e já foi cadastrada neste pedido.")
            )
        return digits

    def clean_document(self):
        return _validate_upload_extension(
            self.cleaned_data.get("document"),
            ALLOWED_ORDER_DOC_EXTS | {".xml"},
            _("Envie a nota fiscal em PDF, imagem (JPG, PNG, WEBP) ou XML."),
        )


class TradingContractForm(forms.ModelForm):
    """Create a company-scoped external TradingContract (CCV + assignment)."""

    VOLUME_UNIT_CHOICES = [
        ("sc", "Sacas (60 kg)"),
        ("kg", "Quilos (kg)"),
    ]
    volume_unit = forms.ChoiceField(
        label=_("Unidade do volume"),
        choices=VOLUME_UNIT_CHOICES,
        required=False,
        initial="sc",
    )
    total_contract_kg = forms.DecimalField(
        label=_("Volume total do contrato"),
        max_digits=14,
        decimal_places=2,
        min_value=Decimal("0.01"),
        widget=forms.NumberInput(attrs={"step": "any", "placeholder": "Ex.: 1000"}),
    )
    assigned_to_revenda_kg = forms.DecimalField(
        label=_("Volume cedido à revenda"),
        max_digits=14,
        decimal_places=2,
        min_value=Decimal("0.01"),
        required=False,
        widget=forms.NumberInput(attrs={"step": "any", "placeholder": "Ex.: 1000"}),
    )
    origin_farms = forms.ModelMultipleChoiceField(
        label=_("Propriedades de origem (CAR)"),
        queryset=FarmProperty.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    CBOT_MONTH_CHOICES = [
        ("", "Selecione o mês..."),
        ("Jan (F)", "Jan (F)"),
        ("Mar (H)", "Mar (H)"),
        ("Mai (K)", "Mai (K)"),
        ("Jul (N)", "Jul (N)"),
        ("Ago (Q)", "Ago (Q)"),
        ("Set (U)", "Set (U)"),
        ("Nov (X)", "Nov (X)"),
    ]
    PORT_CHOICES = [
        ("", "Selecione o porto..."),
        ("Paranaguá (PR)", "Paranaguá (PR)"),
        ("Santos (SP)", "Santos (SP)"),
        ("Rio Grande (RS)", "Rio Grande (RS)"),
        ("São Francisco do Sul (SC)", "São Francisco do Sul (SC)"),
        ("Imbituba (SC)", "Imbituba (SC)"),
        ("Vitória / Tubarão (ES)", "Vitória / Tubarão (ES)"),
        ("Itaqui (MA)", "Itaqui (São Luís - MA)"),
        ("Barcarena (PA)", "Barcarena (Vila do Conde - PA)"),
        ("Santarém (PA)", "Santarém (PA)"),
        ("Itacoatiara (AM)", "Itacoatiara (AM)"),
        ("Aratu (BA)", "Aratu (BA)"),
        ("Outro", "Outro porto"),
    ]
    PREMIUM_UNIT_CHOICES = [
        ("cents/bu", "cents/bu"),
        ("US$/bu", "US$/bu"),
        ("US$/sc", "US$/sc"),
    ]
    FREIGHT_UNIT_CHOICES = [
        ("R$/t", "R$/t"),
        ("R$/sc", "R$/sc"),
        ("US$/t", "US$/t"),
        ("Tabela na data da fixação", "Tabela na data da fixação"),
        ("Não se aplica (CIF)", "Não se aplica (CIF)"),
    ]
    PTAX_RULE_CHOICES = [
        ("PTAX venda D-1", "PTAX venda D-1 (dia útil anterior à fixação)"),
        ("PTAX venda D0", "PTAX venda do dia da fixação (D0)"),
        ("PTAX média D-1", "PTAX média (compra/venda) D-1"),
        ("PTAX venda D+1", "PTAX venda D+1 (dia útil seguinte)"),
        ("Dólar futuro B3", "Dólar futuro B3 (vencimento correspondente)"),
        ("other", "Outra regra"),
    ]

    ptax_rule = forms.ChoiceField(
        label=_("Regra PTAX"),
        choices=PTAX_RULE_CHOICES,
        required=False,
        initial="PTAX venda D-1",
    )
    ptax_other = forms.CharField(
        label=_("Outra regra PTAX"),
        max_length=120,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Descreva a regra de câmbio"}),
    )
    formula_cbot_month = forms.ChoiceField(
        label=_("Mês vencimento CBOT"),
        choices=CBOT_MONTH_CHOICES,
        required=False,
    )
    formula_cbot_year = forms.ChoiceField(
        label=_("Ano vencimento CBOT"),
        choices=[],
        required=False,
    )
    formula_port = forms.ChoiceField(
        label=_("Porto de referência"),
        choices=PORT_CHOICES,
        required=False,
    )
    formula_port_other = forms.CharField(
        label=_("Qual porto?"),
        max_length=120,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Ex.: Ilhéus (BA) ou Santarém (PA)"}),
    )
    formula_premium_value = forms.DecimalField(
        label=_("Prêmio"),
        max_digits=10,
        decimal_places=2,
        required=False,
        widget=forms.NumberInput(attrs={"step": "0.01", "placeholder": "Ex.: -0.20 ou 25.00"}),
    )
    formula_premium_unit = forms.ChoiceField(
        label=_("Unidade do prêmio"),
        choices=PREMIUM_UNIT_CHOICES,
        required=False,
        initial="cents/bu",
    )
    formula_freight_unit = forms.ChoiceField(
        label=_("Frete / FOBização"),
        choices=FREIGHT_UNIT_CHOICES,
        required=False,
        initial="R$/t",
    )
    formula_freight_value = forms.DecimalField(
        label=_("Valor do frete"),
        max_digits=10,
        decimal_places=2,
        min_value=Decimal("0"),
        required=False,
        widget=forms.NumberInput(attrs={"step": "0.01", "placeholder": "Ex.: 280.00"}),
    )
    formula_ptax_rule = forms.ChoiceField(
        label=_("Regra PTAX"),
        choices=PTAX_RULE_CHOICES,
        required=False,
        initial="PTAX venda D-1",
    )
    formula_ptax_other = forms.CharField(
        label=_("Outra regra PTAX"),
        max_length=120,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Descreva a regra de câmbio"}),
    )
    formula_index_name = forms.CharField(
        label=_("Indicador de referência"),
        max_length=120,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Ex.: CEPEA/ESALQ Paranaguá ou IMEA Sorriso"}),
    )
    formula_index_adjustment = forms.CharField(
        label=_("Prêmio / Deságio"),
        max_length=120,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Ex.: -R$ 2,00/sc ou Sem ajuste"}),
    )
    formula_desk_location = forms.CharField(
        label=_("Praça de referência"),
        max_length=120,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Ex.: Sorriso - MT"}),
    )
    formula_desk_rule = forms.CharField(
        label=_("Regra da ordem de fixação"),
        max_length=160,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Ex.: Preço de balcão do dia até 16h"}),
    )

    class Meta:
        model = TradingContract
        fields = (
            "unit",
            "responsible_user",
            "contract_holder",
            "participant",
            "origin_farms",
            "trading_company",
            "warehouse",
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
            "ptax_rule",
            "fixing_deadline",
            "pricing_formula_template",
            "pricing_formula_notes",
            "assignment_type",
            "withholding_notes",
            "ccv_document",
            "assignment_document",
        )
        widgets = {
            "delivery_start_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "delivery_end_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "fixing_deadline": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "pricing_formula_notes": forms.Textarea(
                attrs={
                    "rows": 2,
                    "placeholder": "Descreva a fórmula ou regra personalizada (ex.: preço mínimo + participação na alta)...",
                }
            ),
            "withholding_notes": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(
        self,
        *args,
        company: Company,
        membership: CompanyMembership | None = None,
        **kwargs,
    ) -> None:
        self.company = company
        super().__init__(*args, **kwargs)
        self.instance.company = company
        _configure_ownership_fields(self, company=company, membership=membership)
        current_year = timezone.localdate().year
        self.fields["formula_cbot_year"].choices = [("", "Ano...")] + [
            (str(y), str(y)) for y in range(current_year, current_year + 5)
        ]
        self.fields["price_per_bag"].required = False
        self.fields["pricing_formula_template"].required = False
        self.fields["contract_holder"].required = False
        company_label = company.trade_name or company.legal_name
        self.fields["contract_holder"].choices = [
            (TradingContract.ContractHolder.PRODUCER, _("Produtor")),
            (TradingContract.ContractHolder.REVENDA, company_label),
        ]
        self.fields["participant"].required = False
        self.fields["trading_company"].required = False
        self.fields["trading_company"].empty_label = "Selecione a trading..."
        self.fields["trading_company"].queryset = TradingCompany.objects.filter(
            company=company, is_active=True
        ).order_by("name")
        self.fields["warehouse"].required = False
        self.fields["warehouse"].empty_label = "Selecione o armazém..."
        self.fields["warehouse"].queryset = (
            TradingWarehouse.objects.filter(company=company, is_active=True)
            .select_related("trading_company")
            .order_by("name", "city")
        )
        self.fields["trading_name"].required = False
        self.fields["trading_cnpj"].required = False
        self.fields["delivery_location"].required = False
        self.fields["assignment_type"].required = False
        self.fields["crop_year"] = forms.ChoiceField(
            label=_("Safra"),
            choices=get_crop_year_choices(self.instance.crop_year if self.instance.pk else ""),
        )

        if membership is not None:
            self.fields["participant"].queryset = visible_participants_for_membership(
                membership
            ).order_by("name")
            self.fields["origin_farms"].queryset = (
                visible_farms_for_user(membership.user, company=company)
                .select_related("participant")
                .order_by("name")
            )
        else:
            self.fields["participant"].queryset = Participant.objects.filter(
                company=company
            ).order_by("name")
            self.fields["origin_farms"].queryset = (
                FarmProperty.objects.filter(company=company)
                .select_related("participant")
                .order_by("name")
            )
        self.fields["participant"].label_from_instance = lambda obj: obj.name
        if self.instance.pk and not self.is_bound:
            self.initial["total_contract_kg"] = self.instance.total_contract_bags
            self.initial["assigned_to_revenda_kg"] = self.instance.assigned_to_revenda_bags
        if self.instance.pk and self.instance.ptax_rule:
            preset_ptax_values = {val for val, _ in self.PTAX_RULE_CHOICES if val != "other"}
            if self.instance.ptax_rule in preset_ptax_values:
                self.initial["ptax_rule"] = self.instance.ptax_rule
            else:
                self.initial["ptax_rule"] = "other"
                self.initial["ptax_other"] = self.instance.ptax_rule
        if self.instance.pk and isinstance(self.instance.pricing_formula_params, dict):
            for key, value in self.instance.pricing_formula_params.items():
                field_name = f"formula_{key}"
                if field_name in self.fields:
                    self.initial.setdefault(field_name, value)
        _apply_tailwind_widgets(self)

    def _resolve_ptax_rule(self, cleaned_data: dict, rule_field: str, other_field: str) -> str:
        """Resolve a preset or custom PTAX rule field pair and validate custom text when needed."""
        ptax_rule = (cleaned_data.get(rule_field) or "").strip()
        ptax_other = (cleaned_data.get(other_field) or "").strip()
        if ptax_rule == "other":
            if not ptax_other:
                self.add_error(other_field, _("Descreva a regra PTAX."))
                return ""
            return ptax_other
        return ptax_rule

    def clean(self) -> dict:
        cleaned_data = super().clean()
        _resolve_branch_unit_in_clean(self, cleaned_data)
        trading_company = cleaned_data.get("trading_company")
        warehouse = cleaned_data.get("warehouse")
        if trading_company is not None:
            cleaned_data["trading_name"] = trading_company.name
            cleaned_data["trading_cnpj"] = trading_company.cnpj
            self.instance.trading_name = trading_company.name
            self.instance.trading_cnpj = trading_company.cnpj
        else:
            if not (cleaned_data.get("trading_name") or "").strip():
                self.add_error("trading_company", _("Selecione ou informe a Trading."))
            if not (cleaned_data.get("trading_cnpj") or "").strip():
                self.add_error("trading_cnpj", _("Informe o CNPJ da Trading."))
        if warehouse is not None:
            if trading_company is not None and warehouse.trading_company_id != trading_company.pk:
                self.add_error("warehouse", _("O armazém selecionado não pertence à trading escolhida."))
            else:
                cleaned_data["delivery_location"] = warehouse.display_location
                self.instance.delivery_location = warehouse.display_location
        elif not (cleaned_data.get("delivery_location") or "").strip():
            self.add_error("delivery_location", _("Selecione o armazém ou informe o local de entrega."))
        volume_unit = (cleaned_data.get("volume_unit") or "kg").strip()
        for field_name in ("total_contract_kg", "assigned_to_revenda_kg"):
            val = cleaned_data.get(field_name)
            if val is not None:
                kg_dec = val * Decimal(KG_PER_BAG) if volume_unit == "sc" else val
                cleaned_data[field_name] = int(
                    kg_dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                )

        contract_holder = (
            cleaned_data.get("contract_holder") or TradingContract.ContractHolder.PRODUCER
        )
        cleaned_data["contract_holder"] = contract_holder
        self.instance.contract_holder = contract_holder
        if contract_holder == TradingContract.ContractHolder.REVENDA:
            cleaned_data["participant"] = None
            cleaned_data["assigned_to_revenda_kg"] = cleaned_data.get("total_contract_kg")
            cleaned_data["assignment_type"] = ""
            cleaned_data["withholding_notes"] = ""
            cleaned_data["assignment_document"] = None
            self.instance.participant = None
            self.instance.assignment_type = ""
        else:
            if not cleaned_data.get("participant"):
                self.add_error("participant", _("Informe o produtor titular do contrato."))
            if not cleaned_data.get("assigned_to_revenda_kg"):
                self.add_error(
                    "assigned_to_revenda_kg", _("Informe o volume cedido à revenda.")
                )
            if not cleaned_data.get("assignment_type"):
                cleaned_data["assignment_type"] = (
                    TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER
                )

        if self.instance.pk:
            assigned_kg = cleaned_data.get("assigned_to_revenda_kg")
            allocated_total = (
                self.instance.allocations.aggregate(total=Sum("allocated_kg"))[
                    "total"
                ]
                or 0
            )
            min_allowed_kg = max(
                allocated_total,
                self.instance.delivered_physical_kg,
                self.instance.settled_financial_kg,
            )
            if assigned_kg is not None and assigned_kg < min_allowed_kg:
                self.add_error(
                    "assigned_to_revenda_kg",
                    _(
                        "O volume cedido à revenda não pode ser menor que o volume já alocado, entregue ou liquidado (%(min_kg)s kg)."
                    )
                    % {"min_kg": min_allowed_kg},
                )
        pricing_type = cleaned_data.get("pricing_type")
        currency = cleaned_data.get("currency")
        if pricing_type == TradingContract.PricingType.FIXED:
            if not cleaned_data.get("price_per_bag"):
                self.add_error("price_per_bag", _("Informe o preço travado por saca."))
            if currency == Currency.USD:
                resolved_ptax = self._resolve_ptax_rule(cleaned_data, "ptax_rule", "ptax_other")
                cleaned_data["ptax_rule"] = resolved_ptax
                self.instance.ptax_rule = resolved_ptax
            else:
                cleaned_data["ptax_rule"] = ""
                self.instance.ptax_rule = ""
            cleaned_data["pricing_formula_template"] = ""
            cleaned_data["pricing_formula_notes"] = ""
            self.instance.pricing_formula_params = {}
            return cleaned_data

        cleaned_data["price_per_bag"] = None
        self.instance.price_per_bag = None
        cleaned_data["ptax_rule"] = ""
        self.instance.ptax_rule = ""

        template = cleaned_data.get("pricing_formula_template") or ""
        if not template:
            self.add_error(
                "pricing_formula_template",
                _("Selecione um modelo de fórmula ou 'Outro (personalizado)'."),
            )
            return cleaned_data

        if template == TradingContract.FormulaTemplate.CBOT_PREMIUM:
            cbot_month = (cleaned_data.get("formula_cbot_month") or "").strip()
            cbot_year = (cleaned_data.get("formula_cbot_year") or "").strip()
            port = (cleaned_data.get("formula_port") or "").strip()
            port_other = (cleaned_data.get("formula_port_other") or "").strip()
            prem_val = cleaned_data.get("formula_premium_value")
            prem_unit = (cleaned_data.get("formula_premium_unit") or "cents/bu").strip()
            freight_unit = (cleaned_data.get("formula_freight_unit") or "").strip()
            freight_val = cleaned_data.get("formula_freight_value")
            ptax_rule = (cleaned_data.get("formula_ptax_rule") or "").strip()
            ptax_other = (cleaned_data.get("formula_ptax_other") or "").strip()

            if not cbot_month:
                self.add_error("formula_cbot_month", _("Selecione o mês CBOT."))
            if not cbot_year:
                self.add_error("formula_cbot_year", _("Selecione o ano CBOT."))
            if not port:
                self.add_error("formula_port", _("Selecione o porto de referência."))
            elif port == "Outro" and not port_other:
                self.add_error("formula_port_other", _("Informe o nome do porto."))
            ptax_display = self._resolve_ptax_rule(
                cleaned_data, "formula_ptax_rule", "formula_ptax_other"
            )
            if currency == Currency.USD and ptax_display:
                cleaned_data["ptax_rule"] = ptax_display
                self.instance.ptax_rule = ptax_display

            cbot_label = f"{cbot_month}/{cbot_year}" if cbot_month and cbot_year else ""
            prem_str = f"{prem_val:+} {prem_unit}" if prem_val is not None else "prêmio a fixar"
            if freight_unit in ("Tabela na data da fixação", "Não se aplica (CIF)"):
                freight_str = freight_unit
                freight_val_str = ""
            elif freight_val is not None and freight_unit:
                freight_str = f"{freight_val} {freight_unit}"
                freight_val_str = str(freight_val)
            else:
                freight_str = freight_unit
                freight_val_str = ""

            ptax_display = ptax_display or ""

            port_display = port_other if port == "Outro" else port
            params = {
                "cbot_month": cbot_month,
                "cbot_year": cbot_year,
                "port": port,
                "port_other": port_other,
                "premium_value": str(prem_val) if prem_val is not None else "",
                "premium_unit": prem_unit if prem_val is not None else "",
                "freight_unit": freight_unit,
                "freight_value": freight_val_str,
                "ptax_rule": ptax_rule,
                "ptax_other": ptax_other,
            }
            parts = [f"CBOT {cbot_label}", f"Porto: {port_display} ({prem_str})"]
            if freight_str:
                parts.append(f"Frete: {freight_str}")
            if ptax_display:
                parts.append(f"PTAX: {ptax_display}")
            cleaned_data["pricing_formula_notes"] = " | ".join(p for p in parts if p)
            self.instance.pricing_formula_notes = cleaned_data["pricing_formula_notes"]
            self.instance.pricing_formula_params = params

        elif template == TradingContract.FormulaTemplate.MARKET_INDEX:
            idx = (cleaned_data.get("formula_index_name") or "").strip()
            adj = (cleaned_data.get("formula_index_adjustment") or "").strip()
            if not idx:
                self.add_error("formula_index_name", _("Informe o indicador de referência."))
            params = {"index_name": idx, "index_adjustment": adj}
            parts = [f"Indicador: {idx}"]
            if adj:
                parts.append(f"Ajuste: {adj}")
            cleaned_data["pricing_formula_notes"] = " | ".join(parts)
            self.instance.pricing_formula_notes = cleaned_data["pricing_formula_notes"]
            self.instance.pricing_formula_params = params

        elif template == TradingContract.FormulaTemplate.TRADING_DESK:
            loc = (cleaned_data.get("formula_desk_location") or "").strip()
            rule = (cleaned_data.get("formula_desk_rule") or "").strip()
            if not loc:
                self.add_error("formula_desk_location", _("Informe a praça de referência."))
            params = {"desk_location": loc, "desk_rule": rule}
            parts = [f"Balcão Trading — Praça: {loc}"]
            if rule:
                parts.append(f"Regra: {rule}")
            cleaned_data["pricing_formula_notes"] = " | ".join(parts)
            self.instance.pricing_formula_notes = cleaned_data["pricing_formula_notes"]
            self.instance.pricing_formula_params = params

        else:
            self.instance.pricing_formula_params = {}

        return cleaned_data


class TradingContractAllocationForm(forms.ModelForm):
    """Allocate a BarterOrder quota (entered in bags or kg) to an assigned TradingContract."""

    allocated_bags = forms.DecimalField(
        label=_("Volume alocado (sc)"),
        min_value=Decimal("0.01"),
        max_digits=12,
        decimal_places=2,
        required=False,
        widget=forms.NumberInput(
            attrs={"step": "0.01", "min": "0.01", "placeholder": "Ex.: 1000"}
        ),
    )

    class Meta:
        model = TradingContractAllocation
        fields = ("barter_order", "allocated_kg")

    def __init__(
        self,
        *args,
        trading_contract: TradingContract,
        membership: CompanyMembership | None = None,
        **kwargs,
    ) -> None:
        self.trading_contract = trading_contract
        super().__init__(*args, **kwargs)
        self.instance.trading_contract = trading_contract
        self.fields["allocated_kg"].required = False
        orders_qs = (
            BarterOrder.objects.filter(
                company_id=trading_contract.company_id,
                delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
                delivered_physical_kg=0,
                settled_financial_kg=0,
            )
            .exclude(
                status__in=(
                    BarterOrder.Status.CANCELED,
                    BarterOrder.Status.PARTIAL_DELIVERY,
                    BarterOrder.Status.SETTLED,
                )
            )
            .exclude(trading_allocations__trading_contract=trading_contract)
            .select_related("participant", "farm_property")
            .order_by("due_date", "order_number")
        )
        if membership is not None:
            orders_qs = visible_queryset_for_membership(orders_qs, membership)
        if trading_contract.contract_holder == TradingContract.ContractHolder.PRODUCER:
            orders_qs = orders_qs.filter(participant_id=trading_contract.participant_id)

        orders_list = list(orders_qs)
        allocated_by_order = dict(
            TradingContractAllocation.objects.filter(barter_order__in=orders_list)
            .exclude(trading_contract__status=TradingContract.Status.CANCELED)
            .values_list("barter_order_id")
            .annotate(total=Sum("allocated_kg"))
        )
        eligible_ids = [
            o.pk
            for o in orders_list
            if (o.locked_kg - (allocated_by_order.get(o.pk, 0) or 0)) > 0
        ]
        orders_qs = orders_qs.filter(pk__in=eligible_ids)
        eligible_orders = [o for o in orders_list if o.pk in eligible_ids]

        self.fields["barter_order"].queryset = orders_qs
        self.fields["barter_order"].label_from_instance = (
            lambda obj: f"{obj.order_number} — {obj.participant.name}"
            + (f" ({obj.farm_property.name})" if obj.farm_property_id else "")
        )
        self.order_producers = [
            {"id": pid, "name": name}
            for pid, name in sorted(
                {o.participant_id: o.participant.name for o in eligible_orders}.items(),
                key=lambda item: item[1].casefold(),
            )
        ]
        self.order_available_caps = self._build_order_available_caps(
            eligible_orders, allocated_by_order
        )
        _apply_tailwind_widgets(self)

    def _build_order_available_caps(
        self,
        orders: list[BarterOrder],
        allocated_by_order: dict[int, int],
    ) -> dict[str, dict[str, Any]]:
        contract_allocated_kg = (
            self.trading_contract.allocations.aggregate(total=Sum("allocated_kg"))["total"]
            or 0
        )
        contract_remaining_kg = max(
            0, self.trading_contract.assigned_to_revenda_kg - contract_allocated_kg
        )
        caps: dict[str, dict[str, Any]] = {}
        for order in orders:
            already_allocated = allocated_by_order.get(order.pk, 0) or 0
            order_unallocated_kg = max(0, order.locked_kg - already_allocated)
            available_kg = min(
                order_unallocated_kg, order.pending_financial_kg, contract_remaining_kg
            )
            available_bags = (Decimal(available_kg) / Decimal(KG_PER_BAG)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            caps[str(order.pk)] = {
                "participant_id": str(order.participant_id),
                "available_kg": available_kg,
                "available_bags": str(available_bags) if available_kg > 0 else "",
            }
        return caps

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()
        bags = cleaned_data.get("allocated_bags")
        kg = cleaned_data.get("allocated_kg")
        order = cleaned_data.get("barter_order")

        if bags is not None:
            computed_kg = int(
                (bags * Decimal(KG_PER_BAG)).to_integral_value(rounding=ROUND_HALF_UP)
            )
            if computed_kg <= 0:
                self.add_error(
                    "allocated_bags",
                    _("A quantidade de sacas deve resultar em ao menos 1 kg."),
                )
            else:
                cleaned_data["allocated_kg"] = computed_kg
                self.instance.allocated_kg = computed_kg
        elif kg:
            self.instance.allocated_kg = kg
        elif order is not None:
            cap = self.order_available_caps.get(str(order.pk), {})
            suggested_kg = int(cap.get("available_kg") or 0)
            if suggested_kg <= 0:
                self.add_error(
                    "allocated_bags",
                    _("Não há saldo disponível para alocar neste pedido ou contrato."),
                )
            else:
                cleaned_data["allocated_kg"] = suggested_kg
                self.instance.allocated_kg = suggested_kg
        else:
            self.add_error("allocated_bags", _("Informe o volume alocado em sacas."))

        return cleaned_data


class TradingDeliveryForm(forms.ModelForm):
    """Register a physical delivery or Trading statement (in bags or kg) and optional Revenda NF-e."""

    delivered_bags = forms.DecimalField(
        label=_("Volume entregue (sacas)"),
        min_value=Decimal("0.01"),
        max_digits=12,
        decimal_places=2,
        required=False,
        widget=forms.NumberInput(
            attrs={"step": "0.01", "min": "0.01", "placeholder": "Ex.: 500"}
        ),
    )

    class Meta:
        model = TradingDelivery
        fields = (
            "farm_property",
            "romaneio_number",
            "delivered_at",
            "net_weight_kg",
            "romaneio_document",
            "nfe_number",
            "nfe_document",
            "notes",
        )
        widgets = {
            "delivered_at": forms.DateTimeInput(
                format="%Y-%m-%dT%H:%M",
                attrs={"type": "datetime-local"},
            ),
            "romaneio_number": forms.TextInput(
                attrs={"placeholder": "Opcional: nº do romaneio ou extrato"}
            ),
            "net_weight_kg": forms.NumberInput(
                attrs={"min": "1", "step": "1", "placeholder": "Ex.: 30000"}
            ),
            "romaneio_document": forms.FileInput(
                attrs={"accept": ".pdf,.xlsx,.xls,.csv,image/jpeg,image/png,image/webp"}
            ),
            "nfe_number": forms.TextInput(attrs={"placeholder": "Opcional: nº da NF-e"}),
            "nfe_document": forms.FileInput(
                attrs={"accept": ".pdf,.xml,application/pdf,application/xml"}
            ),
            "notes": forms.Textarea(
                attrs={
                    "rows": 2,
                    "maxlength": 500,
                    "placeholder": "Opcional: observações (máx. 500 caracteres)...",
                }
            ),
        }

    def __init__(
        self,
        *args,
        trading_contract: TradingContract,
        membership: CompanyMembership | None = None,
        read_only: bool = False,
        **kwargs,
    ) -> None:
        self.trading_contract = trading_contract
        self.read_only = read_only
        super().__init__(*args, **kwargs)
        self.instance.trading_contract = trading_contract

        farms_qs = (
            visible_farms_for_user(
                membership.user, company=trading_contract.company
            )
            if membership is not None
            else FarmProperty.objects.filter(company_id=trading_contract.company_id)
        )
        farms_qs = farms_qs.select_related("participant").order_by("name")
        if (
            trading_contract.contract_holder == TradingContract.ContractHolder.PRODUCER
            and trading_contract.participant_id
        ):
            filter_q = Q(participant_id=trading_contract.participant_id)
            if self.instance.pk and self.instance.farm_property_id:
                filter_q |= Q(pk=self.instance.farm_property_id)
            farms_qs = farms_qs.filter(filter_q)
        self.fields["farm_property"].queryset = farms_qs
        self.fields["farm_property"].required = False
        self.fields["romaneio_number"].required = False
        self.fields["net_weight_kg"].required = False
        self.fields["notes"].required = False
        self.fields["romaneio_document"].label = _("Comprovante (PDF, Excel ou foto)")
        self.fields["farm_property"].label_from_instance = lambda farm: (
            f"{farm.name}"
            + (f" · CAR {farm.car_code}" if farm.car_code else "")
            + (f" ({farm.participant.name})" if farm.participant_id else "")
        )

        if self.instance.pk:
            self.initial.setdefault("delivered_bags", self.instance.net_bags)

        if trading_contract.contract_holder != TradingContract.ContractHolder.REVENDA:
            self.fields.pop("nfe_number", None)
            self.fields.pop("nfe_document", None)
        else:
            self.fields["nfe_document"].label = _("NF-e / DANFE (PDF ou XML)")

        _apply_tailwind_widgets(self)
        if read_only:
            for field in self.fields.values():
                field.disabled = True
                css = field.widget.attrs.get("class", "")
                if css:
                    field.widget.attrs["class"] = css.replace("bg-white", "bg-[#F9FAF7]")

    def clean_romaneio_document(self):
        return _validate_upload_extension(
            self.cleaned_data.get("romaneio_document"),
            ALLOWED_DELIVERY_DOC_EXTS,
            _("Envie um arquivo PDF, planilha (XLSX, XLS, CSV) ou imagem (JPG, PNG, WEBP)."),
        )

    def clean_nfe_document(self):
        return _validate_upload_extension(
            self.cleaned_data.get("nfe_document"),
            ALLOWED_NFE_DOC_EXTS,
            _("Envie o arquivo da NF-e em PDF ou XML."),
        )

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()
        _resolve_bags_or_kg(
            self,
            cleaned_data,
            bags_field="delivered_bags",
            kg_field="net_weight_kg",
            empty_error=_("Informe o volume entregue em sacas."),
        )
        return cleaned_data


class TradingSettlementForm(forms.ModelForm):
    """Register a TED/PIX settlement (entered in bags or kg) to abate orders and CPRs."""

    settled_bags = forms.DecimalField(
        label=_("Volume liquidado (sacas)"),
        min_value=Decimal("0.01"),
        max_digits=12,
        decimal_places=2,
        required=False,
        widget=forms.NumberInput(
            attrs={"step": "0.01", "min": "0.01", "placeholder": "Ex.: 500"}
        ),
    )
    deliveries = forms.ModelMultipleChoiceField(
        queryset=TradingDelivery.objects.none(),
        required=False,
        label=_("Entregas vinculadas (opcional)"),
        widget=forms.CheckboxSelectMultiple,
    )

    class Meta:
        model = TradingSettlement
        fields = (
            "settled_at",
            "settled_kg",
            "net_received_brl",
            "ptax_rate",
            "payment_proof",
            "deliveries",
            "notes",
        )
        widgets = {
            "settled_at": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "settled_kg": forms.NumberInput(
                attrs={"min": "1", "step": "1", "placeholder": "Ex.: 30000"}
            ),
            "payment_proof": forms.FileInput(
                attrs={"accept": ".pdf,image/jpeg,image/png,image/webp"}
            ),
            "notes": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(
        self,
        *args,
        trading_contract: TradingContract,
        read_only: bool = False,
        **kwargs,
    ) -> None:
        self.trading_contract = trading_contract
        self.read_only = read_only
        super().__init__(*args, **kwargs)
        self.instance.trading_contract = trading_contract
        self.fields["settled_kg"].required = False
        if self.instance.pk:
            self.initial.setdefault("settled_bags", self.instance.settled_bags)
        if trading_contract.currency != Currency.USD:
            self.fields.pop("ptax_rate", None)
        self.fields["deliveries"].queryset = TradingDelivery.objects.filter(
            trading_contract=trading_contract
        ).order_by("-delivered_at", "-pk")
        _apply_tailwind_widgets(self)
        self.fields["deliveries"].widget.attrs.update(
            {"class": "h-4 w-4 shrink-0 rounded border-[#D4DDD6] accent-[#1E6B3C]"}
        )
        if read_only:
            for field in self.fields.values():
                field.disabled = True
                css = field.widget.attrs.get("class", "")
                if css:
                    field.widget.attrs["class"] = css.replace("bg-white", "bg-[#F9FAF7]")

    def clean_payment_proof(self):
        return _validate_upload_extension(
            self.cleaned_data.get("payment_proof"),
            ALLOWED_ORDER_DOC_EXTS,
            _("Envie um arquivo PDF ou imagem (JPG, PNG ou WEBP)."),
        )

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()
        _resolve_bags_or_kg(
            self,
            cleaned_data,
            bags_field="settled_bags",
            kg_field="settled_kg",
            empty_error=_("Informe o volume liquidado em sacas."),
        )
        return cleaned_data


class CPRForm(forms.ModelForm):
    """Create or update a company-scoped CPR guarantee (physical or financial CPR-F)."""

    initial_bags = forms.DecimalField(
        label=_("Volume comprometido (sacas)"),
        min_value=Decimal("0.01"),
        max_digits=12,
        decimal_places=2,
        required=False,
        widget=forms.NumberInput(
            attrs={"step": "0.01", "min": "0.01", "placeholder": "Ex.: 1000"}
        ),
    )

    class Meta:
        model = CPR
        fields = (
            "cpr_number",
            "unit",
            "responsible_user",
            "modality",
            "participant",
            "issuer_name",
            "issuer_document",
            "original_creditor_type",
            "original_creditor",
            "holder_status",
            "endorsed_to_creditor",
            "commodity",
            "crop_year",
            "initial_kg",
            "currency",
            "reference_value",
            "financial_index",
            "issue_date",
            "due_date",
            "delivery_unit",
            "delivery_warehouse",
            "delivery_location",
            "priority",
            "orders",
            "registration_status",
            "registry_entity",
            "registry_asset_code",
            "registered_at",
            "signed_document",
            "registration_certificate",
        )
        widgets = {
            "cpr_number": forms.TextInput(attrs={"placeholder": "Ex.: CPR-2026-0194"}),
            "issuer_name": forms.TextInput(
                attrs={
                    "placeholder": "Preenchido pelo produtor selecionado",
                    "readonly": "readonly",
                    "tabindex": "-1",
                    "class": f"{INPUT_CLASS} cursor-not-allowed bg-[#F9FAF7] text-[#5C685E]",
                }
            ),
            "issuer_document": forms.TextInput(
                attrs={
                    "placeholder": "Preenchido pelo produtor selecionado",
                    "readonly": "readonly",
                    "tabindex": "-1",
                    "class": f"{INPUT_CLASS} cursor-not-allowed bg-[#F9FAF7] text-[#5C685E]",
                }
            ),
            "initial_kg": forms.HiddenInput(),
            "reference_value": forms.NumberInput(
                attrs={"step": "0.01", "min": "0.01", "placeholder": "Ex.: 120000.00"}
            ),
            "financial_index": forms.TextInput(
                attrs={"placeholder": "Ex.: CEPEA Paranaguá ou CDI + 2% a.a."}
            ),
            "delivery_location": forms.TextInput(
                attrs={
                    "placeholder": "Selecione um armazém ou unidade acima para exibir o endereço",
                    "readonly": "readonly",
                    "tabindex": "-1",
                    "class": f"{INPUT_CLASS} cursor-not-allowed bg-[#F9FAF7] text-[#5C685E]",
                }
            ),
            "issue_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "due_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "registered_at": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "registry_asset_code": forms.TextInput(
                attrs={"placeholder": "Ex.: B3-CPR-000123 / Protocolo"}
            ),
            "orders": forms.CheckboxSelectMultiple,
            "signed_document": forms.FileInput(attrs={"accept": ".pdf,application/pdf"}),
            "registration_certificate": forms.FileInput(
                attrs={"accept": ".pdf,application/pdf"}
            ),
        }

    def __init__(
        self,
        *args,
        company: Company,
        membership: CompanyMembership | None = None,
        initial_order: BarterOrder | None = None,
        initial_contract: TradingContract | None = None,
        **kwargs,
    ) -> None:
        self.company = company
        super().__init__(*args, **kwargs)
        self.instance.company = company
        _configure_ownership_fields(self, company=company, membership=membership)

        for optional_defaulted in (
            "modality",
            "original_creditor_type",
            "holder_status",
            "commodity",
            "currency",
            "registration_status",
            "registry_entity",
            "initial_kg",
            "issue_date",
            "delivery_location",
        ):
            self.fields[optional_defaulted].required = False

        company_name = company.trade_name or company.legal_name
        self.fields["original_creditor_type"] = forms.ChoiceField(
            label=_("Credor original"),
            choices=[
                (CPR.CreditorType.OWN_COMPANY, company_name),
                (CPR.CreditorType.THIRD_PARTY, _("Outros")),
            ],
            required=False,
        )
        creditor_filter = Q(is_active=True)
        if self.instance.pk and self.instance.original_creditor_id:
            creditor_filter |= Q(pk=self.instance.original_creditor_id)
        if self.instance.pk and self.instance.endorsed_to_creditor_id:
            creditor_filter |= Q(pk=self.instance.endorsed_to_creditor_id)
        creditor_qs = (
            ThirdPartyCreditor.objects.filter(company=company)
            .filter(creditor_filter)
            .select_related("trading_company")
            .order_by("name", "pk")
        )
        format_creditor_label = (
            lambda obj: f"{obj.name} — {obj.formatted_document} ({obj.get_category_display()})"
        )
        for creditor_field_name, empty_label in (
            ("original_creditor", _("Selecione o credor...")),
            ("endorsed_to_creditor", _("Selecione para quem endossar...")),
        ):
            self.fields[creditor_field_name].queryset = creditor_qs
            self.fields[creditor_field_name].required = False
            self.fields[creditor_field_name].empty_label = empty_label
            self.fields[creditor_field_name].label_from_instance = format_creditor_label

        if membership is not None:
            self.fields["participant"].queryset = visible_participants_for_membership(
                membership
            ).order_by("name")
        else:
            self.fields["participant"].queryset = Participant.objects.filter(
                company=company
            ).order_by("name")
        self.fields["participant"].label_from_instance = lambda obj: obj.name
        cpr_unit_filter = Q(active=True, is_warehouse=True)
        if self.instance.pk and self.instance.delivery_unit_id:
            cpr_unit_filter |= Q(pk=self.instance.delivery_unit_id)
        self.fields["delivery_unit"].queryset = (
            Unit.objects.filter(company=company)
            .filter(cpr_unit_filter)
            .order_by("name")
        )
        self.fields["delivery_unit"].required = False

        warehouse_filter = Q(is_active=True)
        if self.instance.pk and self.instance.delivery_warehouse_id:
            warehouse_filter |= Q(pk=self.instance.delivery_warehouse_id)
        self.fields["delivery_warehouse"].queryset = (
            TradingWarehouse.objects.filter(company=company)
            .filter(warehouse_filter)
            .select_related("trading_company")
            .order_by("name", "city")
        )
        self.fields["delivery_warehouse"].required = False
        self.fields["delivery_warehouse"].label_from_instance = (
            lambda wh: f"{wh.trading_company.name} — {wh.display_location}"
        )

        orders_qs = (
            BarterOrder.objects.filter(company=company)
            .exclude(status=BarterOrder.Status.CANCELED)
            .select_related("participant")
            .order_by("-created_at", "-pk")
        )
        if membership is not None:
            orders_qs = visible_queryset_for_membership(orders_qs, membership)
        self.fields["orders"].queryset = orders_qs
        self.fields["orders"].required = False
        self.fields["orders"].label_from_instance = (
            lambda obj: f"{obj.order_number} — {obj.participant.name} ({obj.locked_bags} sc)"
        )
        commodity_choices = [("Soja em grão", _("Soja em grão"))]
        current_commodity = (self.instance.commodity or "").strip() if self.instance.pk else ""
        if current_commodity and current_commodity != "Soja em grão":
            commodity_choices.insert(0, (current_commodity, current_commodity))
        self.fields["commodity"] = forms.ChoiceField(
            label=_("Cultura"),
            choices=commodity_choices,
            required=False,
        )
        self.fields["crop_year"] = forms.ChoiceField(
            label=_("Safra"),
            choices=get_crop_year_choices(
                self.instance.crop_year if self.instance.pk else ""
            ),
        )

        if self.instance.pk and not self.is_bound:
            if self.instance.initial_kg:
                self.initial.setdefault("initial_bags", self.instance.initial_bags)
            if self.instance.issuer_document:
                self.initial["issuer_document"] = self.instance.formatted_issuer_document
            if self.instance.delivery_warehouse_id:
                self.initial["delivery_location"] = (
                    self.instance.delivery_warehouse.formatted_address
                )
            elif self.instance.delivery_unit_id:
                self.initial["delivery_location"] = (
                    self.instance.delivery_unit.formatted_address
                )
        elif not self.instance.pk and not self.is_bound:
            self.initial.setdefault(
                "original_creditor_type", CPR.CreditorType.OWN_COMPANY
            )
            self.initial.setdefault("holder_status", CPR.HolderStatus.IN_PORTFOLIO)
            self.initial.setdefault("commodity", "Soja em grão")
            self.initial.setdefault("currency", Currency.BRL)
            self.initial.setdefault("issue_date", timezone.localdate())
            self._apply_inheritance_initials(
                initial_order=initial_order,
                initial_contract=initial_contract,
            )

        _apply_tailwind_widgets(self)
        self.fields["orders"].widget.attrs.update(
            {"class": "h-4 w-4 shrink-0 rounded border-[#D4DDD6] accent-[#1E6B3C]"}
        )

    def _apply_inheritance_initials(
        self,
        *,
        initial_order: BarterOrder | None,
        initial_contract: TradingContract | None,
    ) -> None:
        if initial_order is not None:
            defaults = resolve_order_cpr_defaults(
                initial_order, initial_contract=initial_contract
            )
            self.initial.setdefault("participant", initial_order.participant_id)
            self.initial.setdefault("issuer_name", defaults["participant_name"])
            if defaults.get("participant_document"):
                self.initial.setdefault(
                    "issuer_document", defaults["participant_document"]
                )
            self.initial.setdefault("crop_year", defaults["crop_year"])
            self.initial.setdefault("currency", defaults["currency"])
            self.initial.setdefault("orders", [initial_order.pk])
            if defaults["suggested_bags"]:
                self.initial.setdefault(
                    "initial_bags", Decimal(defaults["suggested_bags"])
                )
            if defaults["delivery_unit_id"]:
                self.initial.setdefault(
                    "delivery_unit", int(defaults["delivery_unit_id"])
                )
            if defaults["delivery_warehouse_id"]:
                self.initial.setdefault(
                    "delivery_warehouse", int(defaults["delivery_warehouse_id"])
                )
            if defaults["delivery_location"]:
                self.initial.setdefault(
                    "delivery_location", defaults["delivery_location"]
                )
            return

        if initial_contract is not None:
            if initial_contract.participant_id:
                self.initial.setdefault("participant", initial_contract.participant_id)
                self.initial.setdefault(
                    "issuer_name", initial_contract.participant.name
                )
                if initial_contract.participant.formatted_document:
                    self.initial.setdefault(
                        "issuer_document",
                        initial_contract.participant.formatted_document,
                    )
            self.initial.setdefault("crop_year", initial_contract.crop_year)
            self.initial.setdefault("currency", initial_contract.currency)
            if initial_contract.warehouse_id:
                self.initial.setdefault(
                    "delivery_warehouse", initial_contract.warehouse_id
                )
                self.initial.setdefault(
                    "delivery_location", initial_contract.warehouse.formatted_address
                )
            elif initial_contract.delivery_location:
                self.initial.setdefault(
                    "delivery_location", initial_contract.delivery_location
                )

    def clean_signed_document(self):
        return _validate_upload_extension(
            self.cleaned_data.get("signed_document"),
            ALLOWED_CPR_DOC_EXTS,
            _("Envie a CPR assinada em formato PDF."),
        )

    def clean_registration_certificate(self):
        return _validate_upload_extension(
            self.cleaned_data.get("registration_certificate"),
            ALLOWED_CPR_DOC_EXTS,
            _("Envie o Certificado de Registro em formato PDF."),
        )

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()
        _resolve_branch_unit_in_clean(self, cleaned_data)
        defaults = {
            "modality": CPR.Modality.PHYSICAL,
            "original_creditor_type": CPR.CreditorType.OWN_COMPANY,
            "holder_status": CPR.HolderStatus.IN_PORTFOLIO,
            "commodity": "Soja em grão",
            "currency": Currency.BRL,
            "registration_status": CPR.RegistrationStatus.AWAITING_SIGNATURE,
            "registry_entity": CPR.RegistryEntity.UNREGISTERED,
        }
        for field_name, default_val in defaults.items():
            val = cleaned_data.get(field_name)
            if not val:
                cleaned_data[field_name] = default_val
                setattr(self.instance, field_name, default_val)

        if "issue_date" in self.data and not cleaned_data.get("issue_date"):
            self.add_error("issue_date", _("Informe a data de emissão da CPR."))

        modality = cleaned_data["modality"]
        if modality == CPR.Modality.PHYSICAL:
            _resolve_bags_or_kg(
                self,
                cleaned_data,
                bags_field="initial_bags",
                kg_field="initial_kg",
                empty_error=_("Informe o volume comprometido em sacas."),
            )
        else:
            bags = cleaned_data.get("initial_bags")
            kg = cleaned_data.get("initial_kg")
            if bags is not None:
                computed_kg = int(
                    (bags * Decimal(KG_PER_BAG)).to_integral_value(
                        rounding=ROUND_HALF_UP
                    )
                )
                cleaned_data["initial_kg"] = computed_kg
                self.instance.initial_kg = computed_kg
            elif kg:
                cleaned_data["initial_kg"] = kg
                self.instance.initial_kg = kg
            else:
                cleaned_data["initial_kg"] = 0
                self.instance.initial_kg = 0

        participant = cleaned_data.get("participant")
        orders = cleaned_data.get("orders") or []
        if participant is not None:
            cleaned_data["issuer_name"] = participant.name
            self.instance.issuer_name = participant.name
            cleaned_data["issuer_document"] = participant.document or ""
            self.instance.issuer_document = participant.document or ""
        if participant and orders:
            if any(order.participant_id != participant.pk for order in orders):
                self.add_error(
                    "orders",
                    _("Todos os pedidos vinculados devem pertencer ao produtor selecionado."),
                )

        creditor_type = cleaned_data.get("original_creditor_type")
        selected_creditor = cleaned_data.get("original_creditor")
        if creditor_type == CPR.CreditorType.OWN_COMPANY:
            cleaned_data["original_creditor"] = None
            self.instance.original_creditor = None
            self.instance.original_creditor_name = (
                self.company.trade_name or self.company.legal_name
            )
        elif selected_creditor is not None:
            self.instance.original_creditor_name = selected_creditor.name
        elif not (self.instance.pk and self.instance.original_creditor_name):
            self.add_error("original_creditor", _("Selecione o credor terceiro."))

        holder_status = cleaned_data.get("holder_status")
        endorsed_creditor = cleaned_data.get("endorsed_to_creditor")
        if holder_status == CPR.HolderStatus.ENDORSED:
            if endorsed_creditor is not None:
                self.instance.endorsed_to_name = endorsed_creditor.name
            elif not (self.instance.pk and self.instance.endorsed_to_name):
                self.add_error(
                    "endorsed_to_creditor",
                    _("Selecione para quem a CPR foi endossada."),
                )
        else:
            cleaned_data["endorsed_to_creditor"] = None
            self.instance.endorsed_to_creditor = None
            self.instance.endorsed_to_name = ""

        delivery_warehouse = cleaned_data.get("delivery_warehouse")
        delivery_unit = cleaned_data.get("delivery_unit")
        if delivery_warehouse and delivery_unit:
            self.add_error(
                "delivery_unit",
                _("Escolha apenas um armazém da trading ou uma unidade própria."),
            )
        elif delivery_warehouse:
            cleaned_data["delivery_location"] = delivery_warehouse.formatted_address
            self.instance.delivery_location = delivery_warehouse.formatted_address
        elif delivery_unit:
            cleaned_data["delivery_location"] = delivery_unit.formatted_address
            self.instance.delivery_location = delivery_unit.formatted_address
        else:
            cleaned_data["delivery_location"] = ""
            self.instance.delivery_location = ""

        return cleaned_data


class ThirdPartyCreditorForm(forms.ModelForm):
    """Create a company-scoped external creditor (Trading, Cooperative, Bank, FII/FIDC, Other)."""

    class Meta:
        model = ThirdPartyCreditor
        fields = (
            "category",
            "trading_company",
            "name",
            "document",
            "phone",
            "email",
            "notes",
        )

    def __init__(self, *args, company: Company, created_by=None, **kwargs) -> None:
        self.company = company
        super().__init__(*args, **kwargs)
        self.instance.company = company
        if created_by is not None:
            self.instance.created_by = created_by
        self.fields["trading_company"].queryset = TradingCompany.objects.filter(
            company=company,
            is_active=True,
        ).order_by("name", "pk")
        for opt_field in ("trading_company", "name", "document", "phone", "email", "notes"):
            self.fields[opt_field].required = False

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()
        category = cleaned_data.get("category") or ThirdPartyCreditor.Category.OTHER
        if category == ThirdPartyCreditor.Category.TRADING:
            trading = cleaned_data.get("trading_company")
            if trading is None:
                self.add_error(
                    "trading_company",
                    _("Selecione uma trading cadastrada."),
                )
                return cleaned_data
            cleaned_data["name"] = trading.name
            cleaned_data["document"] = trading.cnpj
            self.instance.name = trading.name
            self.instance.document = trading.cnpj
            return cleaned_data

        cleaned_data["trading_company"] = None
        self.instance.trading_company = None
        name = (cleaned_data.get("name") or "").strip()
        document = normalize_cnpj(cleaned_data.get("document") or "")
        if not name:
            self.add_error("name", _("Informe o nome ou razão social do credor."))
        if not document or not is_valid_cpf_or_cnpj(document):
            self.add_error(
                "document",
                _("Informe um CPF (11 dígitos) ou CNPJ (14 dígitos) válido."),
            )
        elif (
            ThirdPartyCreditor.objects.filter(
                company=self.company,
                document=document,
            )
            .exclude(pk=self.instance.pk)
            .exists()
        ):
            self.add_error(
                "document",
                _("Já existe um credor cadastrado com este CPF/CNPJ."),
            )
        cleaned_data["name"] = name
        cleaned_data["document"] = document
        return cleaned_data


class CPRDocumentForm(forms.ModelForm):
    """Upload amendments, discharge terms, or supporting PDFs onto an existing CPR."""

    class Meta:
        model = CPRDocument
        fields = ("kind", "title", "document")
        widgets = {
            "title": forms.TextInput(
                attrs={"placeholder": "Opcional: ex. Aditivo nº 01 / Prorrogação"}
            ),
            "document": forms.FileInput(attrs={"accept": ".pdf,application/pdf"}),
        }

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        _apply_tailwind_widgets(self)

    def clean_document(self):
        return _validate_upload_extension(
            self.cleaned_data.get("document"),
            ALLOWED_CPR_DOC_EXTS,
            _("Envie o anexo da CPR em formato PDF."),
        )



class TradingCompanyForm(forms.ModelForm):
    """Create or edit an external Trading counterparty for the active company."""

    class Meta:
        model = TradingCompany
        fields = ("name", "cnpj", "is_active")
        widgets = {
            "name": forms.TextInput(
                attrs={"placeholder": "Ex.: Amaggi Exportação e Importação Ltda"}
            ),
            "cnpj": forms.TextInput(
                attrs={"placeholder": "00.000.000/0000-00", "inputmode": "numeric"}
            ),
        }

    def __init__(self, *args, company: Company, **kwargs) -> None:
        self.company = company
        super().__init__(*args, **kwargs)
        self.instance.company = company
        if self.instance.pk and self.instance.cnpj and not self.is_bound:
            self.initial["cnpj"] = self.instance.formatted_cnpj
        _apply_tailwind_widgets(self)

    def clean_cnpj(self) -> str:
        normalized = normalize_cnpj(self.cleaned_data.get("cnpj") or "")
        if len(normalized) != 14 or not is_valid_cnpj(normalized):
            raise ValidationError(_("Informe um CNPJ válido com 14 dígitos."))
        qs = TradingCompany.objects.filter(company=self.company, cnpj=normalized)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ValidationError(_("Já existe uma trading cadastrada com este CNPJ."))
        return normalized


class TradingWarehouseForm(forms.ModelForm):
    """Create or edit a warehouse belonging to a TradingCompany."""

    class Meta:
        model = TradingWarehouse
        fields = (
            "name",
            "city",
            "state",
            "cda_code",
            "branch_cnpj",
            "state_registration",
            "address",
            "latitude",
            "longitude",
            "contact_name",
            "contact_phone",
            "contact_email",
            "is_active",
        )
        widgets = {
            "name": forms.TextInput(
                attrs={"placeholder": "Ex.: Armazém Sorriso - Unidade I"}
            ),
            "city": forms.TextInput(attrs={"placeholder": "Ex.: Sorriso"}),
            "cda_code": forms.TextInput(
                attrs={"placeholder": "Ex.: CDA-123456 (opcional)"}
            ),
            "branch_cnpj": forms.TextInput(
                attrs={"placeholder": "00.000.000/0000-00", "inputmode": "numeric"}
            ),
            "state_registration": forms.TextInput(
                attrs={"placeholder": "Ex.: 13.456.789-0"}
            ),
            "address": forms.TextInput(
                attrs={"placeholder": "Ex.: Rodovia BR-163, Km 745"}
            ),
            "latitude": forms.NumberInput(
                attrs={"step": "0.000001", "placeholder": "Ex.: -12.740500"}
            ),
            "longitude": forms.NumberInput(
                attrs={"step": "0.000001", "placeholder": "Ex.: -55.712300"}
            ),
            "contact_name": forms.TextInput(
                attrs={"placeholder": "Ex.: João Silva (Mesa de Grãos)"}
            ),
            "contact_phone": forms.TextInput(
                attrs={"placeholder": "Ex.: (66) 99999-0000"}
            ),
            "contact_email": forms.EmailInput(
                attrs={"placeholder": "Ex.: nfe.sorriso@trading.com.br"}
            ),
        }

    def __init__(self, *args, trading_company: TradingCompany, **kwargs) -> None:
        self.trading_company = trading_company
        super().__init__(*args, **kwargs)
        self.instance.trading_company = trading_company
        self.instance.company = trading_company.company
        self.fields["state"] = forms.ChoiceField(
            label=_("UF"),
            choices=[("", "Selecione a UF..."), *Unit.BrazilianState.choices],
        )
        self.fields["branch_cnpj"].required = True
        self.fields["address"].required = True
        self.fields["state_registration"].required = True
        if not self.instance.pk:
            self.fields.pop("is_active", None)
        if self.instance.pk and self.instance.branch_cnpj and not self.is_bound:
            self.initial["branch_cnpj"] = self.instance.formatted_branch_cnpj
        _apply_tailwind_widgets(self)

    def clean_branch_cnpj(self) -> str:
        raw = (self.cleaned_data.get("branch_cnpj") or "").strip()
        if not raw:
            return ""
        normalized = normalize_cnpj(raw)
        if len(normalized) != 14 or not is_valid_cnpj(normalized):
            raise ValidationError(_("Informe um CNPJ de filial válido."))
        return normalized

    def clean(self) -> dict:
        cleaned_data = super().clean()
        name = (cleaned_data.get("name") or "").strip()
        city = (cleaned_data.get("city") or "").strip()
        state = (cleaned_data.get("state") or "").strip().upper()
        if name and city and state:
            qs = TradingWarehouse.objects.filter(
                trading_company=self.trading_company,
                name__iexact=name,
                city__iexact=city,
                state=state,
            )
            if self.instance.pk:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                self.add_error(
                    "name",
                    _("Já existe um armazém com este nome nesta cidade para esta trading."),
                )
        return cleaned_data
