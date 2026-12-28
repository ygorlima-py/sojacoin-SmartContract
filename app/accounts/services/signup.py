"""Atomic self-service signup service that provisions a Personal Account."""

from __future__ import annotations

from typing import TypedDict

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AbstractBaseUser
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction

from companies.models import Company, CompanyMembership
from companies.services.workspaces import create_personal_workspace

User = get_user_model()


class NormalizedSignupData(TypedDict):
    """Normalized inputs produced before persisting a new independent user."""

    full_name: str
    email: str
    username: str
    phone: str


def validate_independent_signup_data(
    *,
    full_name: str,
    email: str,
    username: str,
    password: str,
    phone: str = "",
) -> NormalizedSignupData:
    """Validate and normalize self-service signup inputs across form and service."""

    clean_full_name = " ".join((full_name or "").split())
    clean_email = (email or "").strip().casefold()
    clean_username = (username or "").strip()
    clean_phone = (phone or "").strip()

    errors: dict[str, list[str]] = {}

    if not clean_full_name:
        errors.setdefault("full_name", []).append("Informe seu nome completo.")

    if not clean_email:
        errors.setdefault("email", []).append("Informe seu e-mail.")
    else:
        try:
            validate_email(clean_email)
        except ValidationError as error:
            errors.setdefault("email", []).extend(error.messages)
        else:
            if User._default_manager.filter(email__iexact=clean_email).exists():
                errors.setdefault("email", []).append(
                    "Já existe uma conta cadastrada com este e-mail."
                )

    if not clean_username:
        errors.setdefault("username", []).append("Informe um nome de usuário.")
    else:
        username_field = User._meta.get_field("username")
        try:
            username_field.run_validators(clean_username)
        except ValidationError as error:
            errors.setdefault("username", []).extend(error.messages)
        else:
            if User._default_manager.filter(username__iexact=clean_username).exists():
                errors.setdefault("username", []).append(
                    "Este nome de usuário já está em uso."
                )

    if not password:
        errors.setdefault("password", []).append("Informe uma senha.")
    else:
        candidate_user = User(username=clean_username, email=clean_email)
        try:
            validate_password(password, user=candidate_user)
        except ValidationError as error:
            errors.setdefault("password", []).extend(error.messages)

    if errors:
        raise ValidationError(errors)

    return NormalizedSignupData(
        full_name=clean_full_name,
        email=clean_email,
        username=clean_username,
        phone=clean_phone,
    )


def register_independent_account(
    *,
    full_name: str,
    email: str,
    username: str,
    password: str,
    phone: str = "",
) -> tuple[AbstractBaseUser, Company, CompanyMembership]:
    """Atomically create User, UserProfile, and Personal Account workspace."""

    normalized = validate_independent_signup_data(
        full_name=full_name,
        email=email,
        username=username,
        password=password,
        phone=phone,
    )

    try:
        with transaction.atomic():
            if User._default_manager.filter(email__iexact=normalized["email"]).exists():
                raise ValidationError(
                    {"email": "Já existe uma conta cadastrada com este e-mail."}
                )

            user = User._default_manager.create_user(
                username=normalized["username"],
                email=normalized["email"],
                password=password,
            )
            profile = user.profile
            profile.full_name = normalized["full_name"]
            profile.phone = normalized["phone"]
            profile.active = True
            profile.save(update_fields=("full_name", "phone", "active", "updated_at"))

            personal_company, membership = create_personal_workspace(user=user)
            return user, personal_company, membership
    except IntegrityError as error:
        raise ValidationError(
            "Não foi possível concluir o cadastro com os dados informados. "
            "Verifique se o usuário ou e-mail já está em uso."
        ) from error
