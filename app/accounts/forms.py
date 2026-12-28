from django import forms
from django.contrib.auth.forms import (
    AuthenticationForm,
    PasswordChangeForm,
    PasswordResetForm,
    SetPasswordForm,
)
from django.core.exceptions import ValidationError

from .models import UserProfile
from .rules.account_access import is_active_account
from .services.signup import validate_independent_signup_data


COMPACT_INPUT_CLASSES = (
    "h-[38px] w-full rounded-[7px] border border-[#E2E5DE] bg-white "
    "px-[11px] text-[13px] text-[#17211A] outline-none transition "
    "focus:border-[#1E6B3C] focus:ring-2 focus:ring-[#1E6B3C]/15"
)

PASSWORD_INPUT_CLASSES = COMPACT_INPUT_CLASSES


class CompactPasswordFieldsMixin:
    """Apply the compact field style shared by account password screens."""

    def style_visible_fields(self):
        """Add consistent sizing, labels, and browser autocomplete hints."""
        for field in self.fields.values():
            field.widget.attrs["class"] = PASSWORD_INPUT_CLASSES


class AccountPasswordChangeForm(CompactPasswordFieldsMixin, PasswordChangeForm):
    """Change a password with labels and fields styled for the SaaS UI."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["old_password"].label = "Senha atual"
        self.fields["new_password1"].label = "Nova senha"
        self.fields["new_password2"].label = "Confirme a nova senha"
        self.style_visible_fields()


class AccountPasswordResetForm(CompactPasswordFieldsMixin, PasswordResetForm):
    """Request a password reset without exposing whether an account exists."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["email"].label = "E-mail"
        self.fields["email"].widget.attrs["autocomplete"] = "email"
        self.style_visible_fields()


class AccountSetPasswordForm(CompactPasswordFieldsMixin, SetPasswordForm):
    """Set a new password after a valid reset token is opened."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["new_password1"].label = "Nova senha"
        self.fields["new_password2"].label = "Confirme a nova senha"
        self.style_visible_fields()


class AccountAuthenticationForm(AuthenticationForm):
    """Authenticate Django users only when their application profile is active."""

    error_messages = {
        "invalid_login": "Usuário ou senha inválidos.",
        "inactive": "Esta conta está inativa.",
    }

    def confirm_login_allowed(self, user):
        """Reject inactive users and users without an active profile."""

        super().confirm_login_allowed(user)
        if not is_active_account(user):
            raise forms.ValidationError(self.error_messages["invalid_login"], code="invalid_login")


class UserProfileForm(forms.ModelForm):
    """Expose only the fields a user may edit on their own profile."""

    class Meta:
        model = UserProfile
        fields = ("full_name", "phone")
        labels = {"full_name": "Nome completo", "phone": "Telefone"}

    def __init__(self, *args, **kwargs):
        """Add the shared compact input style and browser hints."""
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = COMPACT_INPUT_CLASSES
        self.fields["full_name"].widget.attrs["autocomplete"] = "name"
        self.fields["phone"].widget.attrs["autocomplete"] = "tel"


class SignupForm(forms.Form):
    """Collect only personal account identity fields for self-service signup."""

    full_name = forms.CharField(
        label="Nome completo",
        max_length=255,
    )
    email = forms.EmailField(
        label="E-mail",
        max_length=254,
    )
    username = forms.CharField(
        label="Usuário",
        max_length=150,
    )
    password1 = forms.CharField(
        label="Senha",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    password2 = forms.CharField(
        label="Confirme a senha",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def __init__(self, *args, **kwargs):
        """Apply consistent compact input styling and autocomplete hints."""
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = COMPACT_INPUT_CLASSES
        self.fields["full_name"].widget.attrs["autocomplete"] = "name"
        self.fields["email"].widget.attrs["autocomplete"] = "email"
        self.fields["username"].widget.attrs["autocomplete"] = "username"

    def clean(self):
        """Validate password match and delegate domain checks to the signup service."""
        cleaned_data = super().clean()
        password1 = cleaned_data.get("password1") or ""
        password2 = cleaned_data.get("password2") or ""
        if password1 and password2 and password1 != password2:
            self.add_error("password2", "As duas senhas não conferem.")
            return cleaned_data

        # Wait until field-level required checks pass before running cross-field signup checks.
        if self.errors:
            return cleaned_data

        try:
            normalized = validate_independent_signup_data(
                full_name=cleaned_data.get("full_name", ""),
                email=cleaned_data.get("email", ""),
                username=cleaned_data.get("username", ""),
                password=password1,
            )
        except ValidationError as error:
            for field_name, messages in getattr(error, "message_dict", {}).items():
                target_field = "password1" if field_name == "password" else field_name
                if target_field not in self.fields:
                    target_field = None
                for message in messages:
                    self.add_error(target_field, message)
            return cleaned_data

        cleaned_data.update(normalized)
        return cleaned_data
