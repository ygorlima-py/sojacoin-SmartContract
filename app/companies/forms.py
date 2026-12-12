"""Forms for assisted company administration and team access."""

from typing import Any

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import AbstractBaseUser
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
        self.fields["cnpj"].widget.attrs["inputmode"] = "numeric"

    def clean_cnpj(self) -> str:
        """Normalize, validate and make the CNPJ unique before saving."""

        normalized = normalize_cnpj(self.cleaned_data.get("cnpj", ""))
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
        company.cnpj = normalize_cnpj(company.cnpj)
        company.full_clean()
        if commit:
            company.save()
        return company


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
            "code",
            "cnpj",
            "state_registration",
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
            "code": "Código",
            "cnpj": "CNPJ",
            "state_registration": "Inscrição estadual",
            "neighborhood": "Bairro ou localidade",
            "street_address": "Endereço",
            "contact_email": "E-mail da unidade",
            "contact_phone": "Telefone da unidade",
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

    def clean_code(self) -> str:
        """Return the company-scoped unit code in canonical uppercase form."""

        normalized = (self.cleaned_data.get("code") or "").strip().upper()
        existing = Unit.objects.filter(
            company_id=self.instance.company_id,
            code=normalized,
        )
        if self.instance.pk:
            existing = existing.exclude(pk=self.instance.pk)
        if normalized and existing.exists():
            raise forms.ValidationError("Já existe uma unidade com este código.")
        return normalized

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


class CompanyInvitationForm(forms.Form):
    """Collect an email invitation and its initial SaaS access settings.

    The company and actor are supplied by the authorized view, never by POST
    data. Dynamic permission fields are built only for active units belonging
    to that company.
    """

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
    can_manage_company = forms.BooleanField(
        label=_("Administrar equipe e unidades"),
        required=False,
        widget=forms.CheckboxInput(
            attrs={"class": "h-4 w-4 rounded border-[#CCD3C9] accent-[#1E6B3C]"}
        ),
    )
    can_register_participants = forms.BooleanField(
        label=_("Cadastrar participantes"),
        required=False,
        widget=forms.CheckboxInput(
            attrs={"class": "h-4 w-4 rounded border-[#CCD3C9] accent-[#1E6B3C]"}
        ),
    )

    UNIT_PERMISSION_FIELDS = (
        ("receive", "can_receive", _("Registrar recebimentos")),
        ("issue", "can_issue", _("Criar lotes de emissão")),
        ("audit", "can_audit", _("Registrar auditorias")),
        ("authorize_withdrawal", "can_authorize_withdrawal", _("Autorizar retiradas")),
        ("complete_withdrawal", "can_complete_withdrawal", _("Concluir retiradas")),
    )

    def __init__(
        self,
        *args: Any,
        company: Company,
        actor: AbstractBaseUser,
        **kwargs: Any,
    ) -> None:
        """Bind company units to explicit, server-defined permission fields."""

        self.company = company
        self.actor = actor
        super().__init__(*args, **kwargs)

        self.units = list(company.units.order_by("name", "pk"))
        self.unit_access_rows: list[dict[str, Any]] = []
        for unit in self.units:
            row: dict[str, Any] = {"unit": unit, "permissions": []}

            if unit.active:
                for suffix, _permission_name, label in self.UNIT_PERMISSION_FIELDS:
                    field_name = f"unit_{unit.pk}_{suffix}"
                    self.fields[field_name] = forms.BooleanField(
                        required=False,
                        label=label,
                        widget=forms.CheckboxInput(
                            attrs={
                                "class": "h-4 w-4 rounded border-[#CCD3C9] accent-[#1E6B3C]"
                            }
                        ),
                    )
                    row["permissions"].append(
                        {"field": self[field_name], "label": label}
                    )
            self.unit_access_rows.append(row)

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
        """Require at least one company role or unit action in the invitation."""

        cleaned_data = super().clean()
        has_company_role = any(
            cleaned_data.get(field_name, False)
            for field_name in ("can_manage_company", "can_register_participants")
        )
        has_unit_permission = any(
            any(
                cleaned_data.get(f"unit_{unit.pk}_{suffix}", False)
                for suffix, _permission_name, _label in self.UNIT_PERMISSION_FIELDS
            )
            for unit in self.units
            if unit.active
        )
        if not has_company_role and not has_unit_permission:
            raise forms.ValidationError(
                _("Escolha ao menos uma função da empresa ou uma ação em uma unidade.")
            )
        return cleaned_data

    def get_company_roles(self) -> list[str]:
        """Return company-wide roles selected separately from unit actions."""

        roles: list[str] = []
        if self.cleaned_data.get("can_manage_company"):
            roles.append(MembershipRole.Role.ADMINISTRATOR)
        if self.cleaned_data.get("can_register_participants"):
            roles.append(MembershipRole.Role.REGISTRATION)
        return roles

    def get_unit_permissions(self) -> dict[int, dict[str, bool]]:
        """Return selected flags keyed by active unit ID for the service layer."""

        selected: dict[int, dict[str, bool]] = {}
        for unit in self.units:
            if not unit.active:
                continue

            permissions = {
                permission_name: bool(
                    self.cleaned_data.get(f"unit_{unit.pk}_{suffix}", False)
                )
                for suffix, permission_name, _label in self.UNIT_PERMISSION_FIELDS
            }
            if any(permissions.values()):
                selected[unit.pk] = permissions
        return selected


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

    ROLE_CHOICES = MembershipRole.Role.choices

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
