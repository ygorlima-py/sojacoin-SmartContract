"""Forms for assisted company administration and team access."""

from typing import Any

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import AbstractBaseUser
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .models import (
    Company,
    CompanyInvitation,
    CompanyMembership,
    MembershipRole,
    Unit,
    UnitAccess,
)
from .rules.permissions import (
    MODULE_PERMISSION_FIELDS,
    effective_visibility_scope,
    get_assigned_unit_ids,
    has_module_permission,
    is_company_admin,
)
from .services.ownership import (
    _user_display_label,
    active_company_responsible_users_queryset,
)
from utils.identifiers import is_valid_cnpj, normalize_cnpj


User = get_user_model()


COMPANY_INPUT_CLASSES = (
    "h-[38px] w-full rounded-[7px] border border-[#E2E5DE] bg-white "
    "px-[11px] text-[13px] text-[#17211A] outline-none transition "
    "focus:border-[#1E6B3C] focus:ring-2 focus:ring-[#1E6B3C]/15"
)


class CompanyForm(forms.ModelForm):
    """Create or edit company identity data in the assisted flow.

    ``active`` is deliberately absent from ``Meta.fields``. Company status is
    controlled by the platform workflow and cannot be changed through this
    form.
    """

    class Meta:
        model = Company
        fields = ("legal_name", "trade_name", "cnpj")
        labels = {
            "legal_name": "Razão social",
            "trade_name": "Nome fantasia",
            "cnpj": "CNPJ",
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Apply the compact Tailwind-compatible input style."""

        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = COMPANY_INPUT_CLASSES

        self.fields["legal_name"].widget.attrs["autocomplete"] = "organization"
        self.fields["trade_name"].widget.attrs["autocomplete"] = "organization"
        self.fields["cnpj"].required = True
        self.fields["cnpj"].widget.attrs["inputmode"] = "numeric"

    def clean_cnpj(self) -> str:
        """Normalize, validate and make the CNPJ unique before saving."""

        normalized = normalize_cnpj(self.cleaned_data.get("cnpj") or "")
        if len(normalized) != 14 or not is_valid_cnpj(normalized):
            raise forms.ValidationError("Informe um CNPJ válido.")

        existing = Company.objects.filter(cnpj=normalized)
        if self.instance.pk:
            existing = existing.exclude(pk=self.instance.pk)
        if existing.exists():
            raise forms.ValidationError("Já existe uma empresa com este CNPJ.")

        return normalized

    def save(self, commit: bool = True) -> Company:
        """Persist only the permitted company fields and preserve its status."""

        company = super().save(commit=False)
        company.cnpj = normalize_cnpj(company.cnpj or "")
        company.full_clean()
        if commit:
            company.save()
        return company


class BusinessWorkspaceForm(forms.Form):
    """Collect corporate identity data for creating or upgrading a Business Account."""

    legal_name = forms.CharField(
        label="Razão social",
        max_length=200,
    )
    trade_name = forms.CharField(
        label="Nome fantasia",
        max_length=200,
        required=False,
    )
    cnpj = forms.CharField(
        label="CNPJ",
        max_length=18,
    )

    def __init__(
        self,
        *args: Any,
        exclude_company_id: int | None = None,
        **kwargs: Any,
    ) -> None:
        """Store optional company PK exclusion and apply compact input styles."""
        self.exclude_company_id = exclude_company_id
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = COMPANY_INPUT_CLASSES
        self.fields["legal_name"].widget.attrs["autocomplete"] = "organization"
        self.fields["trade_name"].widget.attrs["autocomplete"] = "organization"
        self.fields["cnpj"].widget.attrs["inputmode"] = "numeric"

    def clean_legal_name(self) -> str:
        """Strip extra whitespace from corporate legal name."""
        legal_name = " ".join((self.cleaned_data.get("legal_name") or "").split())
        if not legal_name:
            raise forms.ValidationError("Informe a razão social da empresa.")
        return legal_name

    def clean_trade_name(self) -> str:
        """Strip extra whitespace from optional trade name."""
        return " ".join((self.cleaned_data.get("trade_name") or "").split())

    def clean_cnpj(self) -> str:
        """Normalize, validate checksum, and enforce corporate CNPJ uniqueness."""
        normalized = normalize_cnpj(self.cleaned_data.get("cnpj") or "")
        if len(normalized) != 14 or not is_valid_cnpj(normalized):
            raise forms.ValidationError("Informe um CNPJ válido.")

        existing = Company.objects.filter(cnpj=normalized)
        if self.exclude_company_id is not None:
            existing = existing.exclude(pk=self.exclude_company_id)
        if existing.exists():
            raise forms.ValidationError("Já existe uma empresa cadastrada com este CNPJ.")

        return normalized


class BrazilianStateChoiceField(forms.ChoiceField):
    """Normalize state abbreviations before checking the available choices."""

    def to_python(self, value: object) -> str:
        """Accept a state abbreviation regardless of its letter casing."""
        return super().to_python(value).upper()


class UnitForm(forms.ModelForm):
    """Collect the user-editable fields for a company's physical unit.

    The company is supplied by the server-side company context. Blockchain
    identifiers, the registration hash and the active flag are intentionally
    excluded so a submitted form cannot change system-controlled state.
    """

    # These overrides keep browser-friendly input while storing canonical values.
    cnpj = forms.CharField(max_length=18, label="CNPJ")
    postal_code = forms.CharField(max_length=9, required=False, label="CEP")
    state = BrazilianStateChoiceField(
        choices=(("", "Selecione o estado"), *Unit.BrazilianState.choices),
        label="Estado",
    )
    municipality = forms.CharField(max_length=150, label="Município")
    address_number = forms.CharField(
        max_length=64,
        required=False,
        label="Número ou referência",
    )
    latitude = forms.DecimalField(
        max_digits=8,
        decimal_places=6,
        min_value=-90,
        max_value=90,
        required=False,
    )
    longitude = forms.DecimalField(
        max_digits=9,
        decimal_places=6,
        min_value=-180,
        max_value=180,
        required=False,
    )

    class Meta:
        model = Unit
        fields = (
            "name",
            "cnpj",
            "state_registration",
            "is_warehouse",
            "postal_code",
            "state",
            "municipality",
            "neighborhood",
            "street_address",
            "address_number",
            "latitude",
            "longitude",
            "contact_email",
            "contact_phone",
        )
        labels = {
            "name": "Nome da unidade",
            "cnpj": "CNPJ",
            "state_registration": "Inscrição estadual",
            "is_warehouse": "Possui armazém próprio",
            "neighborhood": "Bairro ou localidade",
            "street_address": "Endereço",
            "contact_email": "E-mail da unidade",
            "contact_phone": "Telefone da unidade",
        }
        widgets = {
            "is_warehouse": forms.CheckboxInput(
                attrs={"class": "h-4 w-4 rounded border-[#CCD3C9] accent-[#1E6B3C]"}
            )
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Apply the shared compact field style and browser hints."""

        super().__init__(*args, **kwargs)
        location_fields = {
            "postal_code",
            "state",
            "municipality",
            "neighborhood",
            "street_address",
            "address_number",
            "latitude",
            "longitude",
            "contact_email",
            "contact_phone",
        }
        for field_name, field in self.fields.items():
            if field_name == "is_warehouse":
                continue
            field.widget.attrs["class"] = (
                "unit-form-input"
                if field_name in location_fields
                else COMPANY_INPUT_CLASSES
            )

        self.fields["name"].widget.attrs["autocomplete"] = "organization"
        self.fields["cnpj"].widget.attrs["inputmode"] = "numeric"
        self.fields["state_registration"].required = True

        # Preserve the IDs used by the CEP lookup and interactive map module.
        location_ids = {
            "postal_code": "unit-postal-code",
            "state": "unit-state",
            "municipality": "unit-city",
            "neighborhood": "unit-neighborhood",
            "street_address": "unit-street-address",
            "address_number": "unit-address-number",
            "latitude": "unit-map-latitude",
            "longitude": "unit-map-longitude",
            "contact_email": "unit-contact-email",
            "contact_phone": "unit-contact-phone",
        }
        for field_name, element_id in location_ids.items():
            self.fields[field_name].widget.attrs["id"] = element_id

        self.fields["postal_code"].widget.attrs.update(
            {
                "autocomplete": "postal-code",
                "inputmode": "numeric",
                "maxlength": "9",
                "placeholder": "00000-000",
            }
        )
        self.fields["state"].widget.attrs.update(
            {"autocomplete": "address-level1", "class": "unit-form-input unit-form-select"}
        )
        self.fields["municipality"].widget.attrs.update(
            {"autocomplete": "address-level2", "placeholder": _("Nome do município")}
        )
        self.fields["neighborhood"].widget.attrs.update(
            {"autocomplete": "address-level3", "placeholder": _("Bairro ou localidade")}
        )
        self.fields["street_address"].widget.attrs.update(
            {
                "autocomplete": "address-line1",
                "placeholder": _("Rua, avenida, rodovia ou estrada"),
            }
        )
        self.fields["address_number"].widget.attrs.update(
            {"autocomplete": "off", "placeholder": _("Ex.: 120, S/N ou km 12")}
        )
        self.fields["latitude"].widget = forms.NumberInput(
            attrs={
                "id": "unit-map-latitude",
                "class": "unit-form-input unit-coordinate",
                "readonly": True,
                "step": "0.000001",
                "aria-describedby": "unit-location-status",
                "placeholder": "—",
            }
        )
        self.fields["longitude"].widget = forms.NumberInput(
            attrs={
                "id": "unit-map-longitude",
                "class": "unit-form-input unit-coordinate",
                "readonly": True,
                "step": "0.000001",
                "aria-describedby": "unit-location-status",
                "placeholder": "—",
            }
        )
        self.fields["contact_email"].widget.attrs.update(
            {"autocomplete": "email", "placeholder": _("contato@empresa.com.br")}
        )
        self.fields["contact_phone"].widget.attrs.update(
            {"autocomplete": "tel", "placeholder": _("(00) 00000-0000")}
        )

    def clean_postal_code(self) -> str:
        """Store CEP as eight digits while accepting the common hyphen format."""

        postal_code = "".join(
            character
            for character in self.cleaned_data.get("postal_code", "")
            if character in "0123456789"
        )
        if postal_code and len(postal_code) != 8:
            raise forms.ValidationError("Informe um CEP com oito dígitos.")
        return postal_code

    def clean_state(self) -> str:
        """Return a canonical Brazilian state abbreviation."""

        return (self.cleaned_data.get("state") or "").strip().upper()

    def clean(self) -> dict[str, Any]:
        """Require both map coordinates or neither of them."""

        cleaned_data = super().clean()
        latitude = cleaned_data.get("latitude")
        longitude = cleaned_data.get("longitude")
        if (latitude is None) != (longitude is None):
            message = "Informe latitude e longitude juntas."
            self.add_error("latitude", message)
            self.add_error("longitude", message)
        return cleaned_data

    def clean_cnpj(self) -> str:
        """Normalize and validate the unit CNPJ before it is saved."""

        normalized = normalize_cnpj(self.cleaned_data.get("cnpj", ""))
        if len(normalized) != 14 or not is_valid_cnpj(normalized):
            raise forms.ValidationError("Informe um CNPJ válido.")

        existing = Unit.objects.filter(cnpj=normalized)
        if self.instance.pk:
            existing = existing.exclude(pk=self.instance.pk)
        if existing.exists():
            raise forms.ValidationError("Já existe uma unidade com este CNPJ.")

        return normalized


class CompanyMembershipForm(forms.Form):
    """Select an existing active Django user for a company membership.

    The company is supplied by the validated URL context. It is intentionally
    not a form field, so a submitted value cannot move the membership to a
    different company.
    """

    user = forms.ModelChoiceField(
        queryset=User.objects.none(),
        label="Usuário",
        empty_label=_("Selecione um usuário"),
    )

    def __init__(
        self,
        *args: Any,
        company: Company,
        **kwargs: Any,
    ) -> None:
        """Limit choices to active accounts not already linked to the company."""

        self.company = company
        super().__init__(*args, **kwargs)
        self.fields["user"].queryset = (
            User.objects.filter(
                is_active=True,
                profile__active=True,
            )
            .exclude(company_memberships__company=company)
            .select_related("profile")
            .order_by("username")
        )
        self.fields["user"].widget.attrs["class"] = (
            "h-[38px] w-full rounded-[7px] border border-[#E2E5DE] bg-white "
            "px-[11px] text-[13px] text-[#17211A] outline-none transition "
            "focus:border-[#1E6B3C] focus:ring-2 focus:ring-[#1E6B3C]/15"
        )

    def clean_user(self) -> AbstractBaseUser:
        """Reject duplicate memberships even if the list became stale."""

        user = self.cleaned_data["user"]
        if CompanyMembership.objects.filter(
            company=self.company,
            user=user,
        ).exists():
            raise forms.ValidationError(
                "Este usuário já está vinculado a esta empresa."
            )
        return user


_CHECKBOX_ATTRS = {"class": "h-4 w-4 rounded border-[#CCD3C9] accent-[#1E6B3C]"}


class _MemberPermissionFormMixin:
    """Shared 2-question permission fields and validation for invites and member edits."""

    VISIBILITY_OPTIONS: tuple[tuple[str, str, str], ...] = (
        (
            CompanyMembership.VisibilityScope.ALL_UNITS,
            _("Tudo da empresa"),
            _("Vê dados de todas as unidades e de toda a equipe."),
        ),
        (
            CompanyMembership.VisibilityScope.SELECTED_UNITS,
            _("Só das unidades marcadas"),
            _("Vê tudo o que acontecer dentro das filiais que você marcar (mesmo o que outro colega lançou lá)."),
        ),
        (
            CompanyMembership.VisibilityScope.OWN_RECORDS,
            _("Só registros sob sua responsabilidade"),
            _("Vê apenas os clientes, fazendas, pedidos, contratos e CPRs cadastrados por ela ou sob sua responsabilidade (não vê os dos colegas)."),
        ),
    )

    ACTION_OPTIONS: tuple[tuple[str, str], ...] = (
        ("can_manage_producers", _("Cadastrar e editar produtores")),
        ("can_manage_orders", _("Fazer pedidos")),
        ("can_manage_cprs", _("Fazer CPR")),
        ("can_manage_contracts", _("Fazer contratos com trading")),
        ("can_receive_grains", _("Receber grãos no armazém (NF-e e romaneio)")),
    )

    def _build_permission_fields(self, company: Company) -> None:
        self.company = company
        self.company_units = list(
            company.units.filter(active=True).order_by("name", "pk")
        )
        self.company_has_warehouses = any(u.is_warehouse for u in self.company_units)

        self.fields["visibility_scope"] = forms.ChoiceField(
            label=_("O que essa pessoa pode ver?"),
            choices=CompanyMembership.VisibilityScope.choices,
            initial=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            widget=forms.RadioSelect(
                attrs={"class": "h-4 w-4 border-[#CCD3C9] accent-[#1E6B3C]"}
            ),
        )
        self.fields["is_admin"] = forms.BooleanField(
            label=_("Também administra a empresa, unidades e equipe"),
            required=False,
            widget=forms.CheckboxInput(attrs=dict(_CHECKBOX_ATTRS)),
        )
        self.fields["units"] = forms.ModelMultipleChoiceField(
            label=_("Unidades"),
            queryset=Unit.objects.filter(company=company, active=True).order_by("name", "pk"),
            required=False,
            widget=forms.CheckboxSelectMultiple(attrs=dict(_CHECKBOX_ATTRS)),
        )
        for field_name, label in self.ACTION_OPTIONS:
            self.fields[field_name] = forms.BooleanField(
                label=label,
                required=False,
                widget=forms.CheckboxInput(attrs=dict(_CHECKBOX_ATTRS)),
            )

    def clean_permission_fields(self, cleaned_data: dict[str, Any]) -> dict[str, Any]:
        scope = cleaned_data.get("visibility_scope")
        is_admin = bool(cleaned_data.get("is_admin"))
        units = list(cleaned_data.get("units") or [])

        if is_admin and scope != CompanyMembership.VisibilityScope.ALL_UNITS:
            self.add_error(
                "is_admin",
                _("Para administrar a empresa e a equipe, selecione 'Tudo da empresa'."),
            )
            return cleaned_data

        if is_admin:
            cleaned_data["visibility_scope"] = CompanyMembership.VisibilityScope.ALL_UNITS
            cleaned_data["units"] = Unit.objects.none()
            for field_name in MODULE_PERMISSION_FIELDS:
                cleaned_data[field_name] = True
            return cleaned_data

        if scope == CompanyMembership.VisibilityScope.ALL_UNITS:
            cleaned_data["units"] = Unit.objects.none()
        elif scope == CompanyMembership.VisibilityScope.SELECTED_UNITS:
            if not units:
                self.add_error(
                    "units",
                    _("Selecione ao menos uma unidade para o membro visualizar."),
                )
        elif scope == CompanyMembership.VisibilityScope.OWN_RECORDS:
            if self.company_units and not units:
                self.add_error(
                    "units",
                    _("Selecione em qual unidade essa pessoa trabalha."),
                )
        return cleaned_data

    def get_visibility_option_rows(self) -> list[dict[str, Any]]:
        bound_field = self["visibility_scope"]
        subwidgets = {widget.data["value"]: widget for widget in bound_field}
        return [
            {
                "value": value,
                "label": label,
                "description": description,
                "widget": subwidgets.get(value),
            }
            for value, label, description in self.VISIBILITY_OPTIONS
        ]

    def get_action_option_rows(self) -> list[dict[str, Any]]:
        return [
            {"field": self[field_name], "label": label, "name": field_name}
            for field_name, label in self.ACTION_OPTIONS
        ]

    def get_module_permissions_dict(self) -> dict[str, bool]:
        return {
            field_name: bool(self.cleaned_data.get(field_name, False))
            for field_name in MODULE_PERMISSION_FIELDS
        }


class CompanyInvitationForm(_MemberPermissionFormMixin, forms.Form):
    """Collect an email invitation and its 2-question permissions."""

    email = forms.EmailField(
        label=_("E-mail do funcionário"),
        max_length=254,
        widget=forms.EmailInput(
            attrs={
                "class": COMPANY_INPUT_CLASSES,
                "autocomplete": "email",
                "placeholder": "nome@empresa.com",
            }
        ),
    )

    def __init__(
        self,
        *args: Any,
        company: Company,
        actor: AbstractBaseUser,
        **kwargs: Any,
    ) -> None:
        self.actor = actor
        super().__init__(*args, **kwargs)
        self._build_permission_fields(company)
        if not self.is_bound and len(self.company_units) == 1:
            self.initial["units"] = [self.company_units[0].pk]

    def clean_email(self) -> str:
        """Normalize the address and prevent self or duplicate invitations."""

        email = self.cleaned_data["email"].strip().casefold()
        actor_email = (getattr(self.actor, "email", "") or "").strip().casefold()
        if actor_email and email == actor_email:
            raise forms.ValidationError(_("Você não pode convidar o próprio e-mail."))

        if CompanyMembership.objects.filter(
            company=self.company,
            user__email__iexact=email,
        ).exists():
            raise forms.ValidationError(
                _("Este e-mail já pertence a uma pessoa vinculada a esta empresa.")
            )

        if CompanyInvitation.objects.filter(
            company=self.company,
            email=email,
            status=CompanyInvitation.Status.PENDING,
            expires_at__gt=timezone.now(),
        ).exists():
            raise forms.ValidationError(
                _("Já existe um convite pendente para este e-mail nesta empresa.")
            )
        return email

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()
        if self.company.workspace_type == Company.WorkspaceType.PERSONAL:
            raise forms.ValidationError(
                _("Contas pessoais não permitem convites de equipe. Migre para Conta Empresarial para adicionar membros.")
            )
        return self.clean_permission_fields(cleaned_data)

    def get_unit_ids(self) -> list[int]:
        return [unit.pk for unit in (self.cleaned_data.get("units") or [])]


class MemberPermissionsForm(_MemberPermissionFormMixin, forms.Form):
    """Edit an existing member's 2-question visibility and module permissions."""

    def __init__(
        self,
        *args: Any,
        membership: CompanyMembership,
        actor: AbstractBaseUser,
        **kwargs: Any,
    ) -> None:
        self.membership = membership
        self.actor = actor
        self.is_self_admin = (
            actor.pk == membership.user_id and is_company_admin(membership)
        )
        super().__init__(*args, **kwargs)
        self._build_permission_fields(membership.company)

        assigned_unit_ids = get_assigned_unit_ids(membership, active_units_only=False)
        self.fields["units"].queryset = (
            Unit.objects.filter(company=membership.company)
            .filter(Q(active=True) | Q(pk__in=assigned_unit_ids))
            .order_by("name", "pk")
        )
        if not self.is_bound:
            self.initial["visibility_scope"] = effective_visibility_scope(membership)
            self.initial["is_admin"] = is_company_admin(membership)
            self.initial["units"] = sorted(assigned_unit_ids)
            for field_name in MODULE_PERMISSION_FIELDS:
                self.initial[field_name] = has_module_permission(membership, field_name)

        if self.is_self_admin:
            self.fields["is_admin"].disabled = True

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()
        if self.is_self_admin:
            cleaned_data["is_admin"] = True
            cleaned_data["visibility_scope"] = CompanyMembership.VisibilityScope.ALL_UNITS
        return self.clean_permission_fields(cleaned_data)

    def get_unit_ids(self) -> list[int]:
        return [unit.pk for unit in (self.cleaned_data.get("units") or [])]


class CompanyInvitationAcceptanceForm(UserCreationForm):
    """Collect the account details for the recipient of a company invitation.

    The email address is intentionally absent from editable fields. The signed
    invitation token determines the address and the access granted on submit.
    Django's ``UserCreationForm`` applies the configured password validators
    and protects username uniqueness.
    """

    full_name = forms.CharField(
        label=_("Nome completo"),
        max_length=255,
        widget=forms.TextInput(
            attrs={
                "class": COMPANY_INPUT_CLASSES,
                "autocomplete": "name",
                "placeholder": _("Seu nome completo"),
            }
        ),
    )
    phone = forms.CharField(
        label=_("Telefone (opcional)"),
        max_length=32,
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": COMPANY_INPUT_CLASSES,
                "autocomplete": "tel",
                "inputmode": "tel",
                "placeholder": _("DDD + número"),
            }
        ),
    )

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("username",)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Set account-specific labels, autocomplete hints and shared styling."""

        super().__init__(*args, **kwargs)
        self.fields["username"].label = _("Usuário")
        self.fields["username"].widget.attrs.update(
            {
                "class": COMPANY_INPUT_CLASSES,
                "autocomplete": "username",
                "autocapitalize": "none",
                "spellcheck": "false",
                "placeholder": _("Escolha seu usuário"),
            }
        )
        self.fields["password1"].label = _("Senha")
        self.fields["password1"].widget.attrs.update(
            {
                "class": COMPANY_INPUT_CLASSES,
                "autocomplete": "new-password",
                "placeholder": _("Crie sua senha"),
            }
        )
        self.fields["password2"].label = _("Confirme a senha")
        self.fields["password2"].widget.attrs.update(
            {
                "class": COMPANY_INPUT_CLASSES,
                "autocomplete": "new-password",
                "placeholder": _("Digite a senha novamente"),
            }
        )

class MembershipRoleForm(forms.Form):
    """Select one SaaS function to grant to a company member."""

    ROLE_CHOICES = (
        (MembershipRole.Role.ADMINISTRATOR, _("Administrador")),
        (MembershipRole.Role.REGISTRATION, _("Cadastro")),
        (MembershipRole.Role.RECEIVING, _("Recebimento")),
    )

    role = forms.ChoiceField(
        choices=ROLE_CHOICES,
        label="Função",
        widget=forms.Select(
            attrs={
                "class": COMPANY_INPUT_CLASSES,
            }
        ),
    )

    def __init__(
        self,
        *args: Any,
        membership: CompanyMembership,
        **kwargs: Any,
    ) -> None:
        """Keep the target membership outside submitted form data."""

        self.membership = membership
        super().__init__(*args, **kwargs)

    def clean_role(self) -> str:
        """Reject a function that is already active for this member."""

        role = self.cleaned_data["role"]
        if MembershipRole.objects.filter(
            membership=self.membership,
            role=role,
            active=True,
        ).exists():
            raise forms.ValidationError(
                "Esta função já está ativa para este membro."
            )
        return role


class UnitAccessForm(forms.Form):
    """Set the SaaS permissions for one member and one company unit."""

    can_view = forms.BooleanField(
        required=False,
        label="Visualização",
        widget=forms.CheckboxInput(
            attrs={"class": "h-4 w-4 rounded border-[#CCD3C9] text-[#1E6B3C]"}
        ),
    )
    can_receive = forms.BooleanField(
        required=False,
        label="Recebimento",
        widget=forms.CheckboxInput(
            attrs={"class": "h-4 w-4 rounded border-[#CCD3C9] text-[#1E6B3C]"}
        ),
    )
    can_issue = forms.BooleanField(
        required=False,
        label="Emissão",
        widget=forms.CheckboxInput(
            attrs={"class": "h-4 w-4 rounded border-[#CCD3C9] text-[#1E6B3C]"}
        ),
    )
    can_audit = forms.BooleanField(
        required=False,
        label="Auditoria",
        widget=forms.CheckboxInput(
            attrs={"class": "h-4 w-4 rounded border-[#CCD3C9] text-[#1E6B3C]"}
        ),
    )
    can_authorize_withdrawal = forms.BooleanField(
        required=False,
        label="Autorizar retiradas",
        widget=forms.CheckboxInput(
            attrs={"class": "h-4 w-4 rounded border-[#CCD3C9] text-[#1E6B3C]"}
        ),
    )
    can_complete_withdrawal = forms.BooleanField(
        required=False,
        label="Concluir retiradas",
        widget=forms.CheckboxInput(
            attrs={"class": "h-4 w-4 rounded border-[#CCD3C9] text-[#1E6B3C]"}
        ),
    )

    def __init__(
        self,
        *args: Any,
        access: UnitAccess | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize checkboxes from the current active SaaS grant."""

        super().__init__(*args, **kwargs)
        if access is not None and access.active:
            for field_name in (
                "can_view",
                "can_receive",
                "can_issue",
                "can_audit",
                "can_authorize_withdrawal",
                "can_complete_withdrawal",
            ):
                self.initial[field_name] = getattr(access, field_name)


class PortfolioTransferForm(forms.Form):
    """Select source and active destination member for full company portfolio transfer."""

    source_user = forms.ModelChoiceField(
        queryset=User.objects.none(),
        label=_("De (membro atual ou desligado)"),
        widget=forms.Select(attrs={"class": COMPANY_INPUT_CLASSES}),
    )
    target_user = forms.ModelChoiceField(
        queryset=User.objects.none(),
        label=_("Para (novo responsável ativo)"),
        widget=forms.Select(attrs={"class": COMPANY_INPUT_CLASSES}),
    )

    def __init__(self, *args: Any, company: Company, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.company = company
        memberships = {
            m.user_id: m
            for m in CompanyMembership.objects.filter(company=company).select_related(
                "user", "user__profile"
            )
        }
        source_qs = (
            User.objects.filter(company_memberships__company=company)
            .distinct()
            .select_related("profile")
            .order_by("username", "pk")
        )
        target_qs = active_company_responsible_users_queryset(company)

        self.fields["source_user"].queryset = source_qs
        self.fields["target_user"].queryset = target_qs
        self.fields["source_user"].empty_label = _("Selecione o membro de origem...")
        self.fields["target_user"].empty_label = _("Selecione o novo responsável...")

        def format_source(user_obj: Any) -> str:
            membership = memberships.get(user_obj.pk)
            label = _user_display_label(user_obj)
            if membership is not None and not membership.active:
                return f"{label} — {_('Inativo')}"
            return label

        self.fields["source_user"].label_from_instance = format_source
        self.fields["target_user"].label_from_instance = _user_display_label

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        source = cleaned.get("source_user")
        target = cleaned.get("target_user")
        if source is not None and target is not None and source.pk == target.pk:
            self.add_error(
                "target_user",
                _("Selecione um membro de destino diferente do membro de origem."),
            )
        return cleaned
