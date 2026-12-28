"""Company-scoped participant records."""

from __future__ import annotations

from typing import Any, NoReturn

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from companies.models import Company, Unit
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
from utils.ownership import ResponsibleOwnershipMixin, sync_default_responsible_user


class TimestampedModel(models.Model):
    """Provide creation and update timestamps for participant records."""

    created_at = models.DateTimeField("Criado em", auto_now_add=True)
    updated_at = models.DateTimeField("Atualizado em", auto_now=True)

    class Meta:
        abstract = True


class Participant(ResponsibleOwnershipMixin, TimestampedModel):
    """A company participant (rural producer or legal entity)."""

    class PersonType(models.TextChoices):
        INDIVIDUAL = "PF", "Pessoa Física (PF)"
        COMPANY = "PJ", "Pessoa Jurídica (PJ)"

    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="participants",
        verbose_name="Empresa",
    )
    person_type = models.CharField(
        "Tipo de pessoa",
        max_length=2,
        choices=PersonType.choices,
        default=PersonType.INDIVIDUAL,
    )
    name = models.CharField("Nome / Razão social", max_length=200)
    trade_name = models.CharField(
        "Nome fantasia / Apelido",
        max_length=200,
        blank=True,
        default="",
    )
    document = models.CharField(
        "CPF / CNPJ",
        max_length=14,
        blank=True,
        default="",
        db_index=True,
    )
    phone = models.CharField(
        "Telefone / WhatsApp",
        max_length=32,
        blank=True,
        default="",
    )
    email = models.EmailField("E-mail", max_length=254, blank=True)
    postal_code = models.CharField("CEP", max_length=8, blank=True, default="")
    street_address = models.CharField(
        "Endereço",
        max_length=255,
        blank=True,
        default="",
    )
    address_number = models.CharField(
        "Número",
        max_length=64,
        blank=True,
        default="",
    )
    neighborhood = models.CharField(
        "Bairro / Localidade",
        max_length=150,
        blank=True,
        default="",
    )
    city = models.CharField(
        "Município",
        max_length=150,
        blank=True,
        default="",
    )
    state_uf = models.CharField(
        "UF",
        max_length=2,
        choices=Unit.BrazilianState.choices,
        blank=True,
        default="",
    )
    wallet_address = models.CharField(
        "Carteira",
        max_length=42,
        blank=True,
        default="",
    )
    wallet_address_normalized = models.CharField(
        "Carteira normalizada",
        max_length=42,
        blank=True,
        default="",
        editable=False,
    )
    notes = models.TextField("Observações", blank=True, default="")
    units = models.ManyToManyField(
        Unit,
        related_name="participants",
        blank=True,
        verbose_name="Unidades / Filiais",
    )
    active = models.BooleanField("Ativo", default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_participants",
        verbose_name="Criado por",
    )
    # Current portfolio owner for OWN_RECORDS visibility; defaults from created_by
    # while leaving created_by immutable for historical audit.
    responsible_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="responsible_participants",
        verbose_name="Responsável",
    )

    class Meta:
        ordering = ("name", "pk")
        verbose_name = "participante"
        verbose_name_plural = "participantes"
        indexes = [
            models.Index(
                fields=("company", "responsible_user"),
                name="participant_company_resp_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=("company", "wallet_address_normalized"),
                condition=~Q(wallet_address_normalized=""),
                name="uniq_company_participant_wallet",
            ),
            models.UniqueConstraint(
                fields=("company", "document"),
                condition=~Q(document=""),
                name="uniq_company_participant_document",
            ),
        ]

    @property
    def formatted_document(self) -> str:
        """Return CPF/CNPJ formatted for UI display."""

        return format_tax_document_display(self.document)

    @property
    def formatted_postal_code(self) -> str:
        """Return CEP formatted as XXXXX-XXX when complete."""

        return format_postal_code_display(self.postal_code)

    def _normalize_fields(self) -> None:
        sync_default_responsible_user(self)
        self.name = (self.name or "").strip()
        self.trade_name = (self.trade_name or "").strip()
        self.document = normalize_cnpj(self.document) if (self.document or "").strip() else ""
        self.phone = (self.phone or "").strip()
        self.email = (self.email or "").strip().casefold()
        self.postal_code = normalize_postal_code(self.postal_code)
        self.street_address = (self.street_address or "").strip()
        self.address_number = (self.address_number or "").strip()
        self.neighborhood = (self.neighborhood or "").strip()
        self.city = (self.city or "").strip()
        self.state_uf = (self.state_uf or "").strip().upper()
        self.wallet_address = (self.wallet_address or "").strip()
        self.wallet_address_normalized = (
            normalize_wallet_address(self.wallet_address) if self.wallet_address else ""
        )
        self.notes = (self.notes or "").strip()

    def clean(self) -> None:
        """Normalize fields and validate document, postal code, and wallet formats."""

        super().clean()
        self._normalize_fields()
        if not self.name:
            raise ValidationError({"name": "Informe o nome do participante."})
        if self.document:
            if self.person_type == self.PersonType.INDIVIDUAL and not is_valid_cpf(self.document):
                raise ValidationError({"document": "Informe um CPF válido (11 dígitos)."})
            if self.person_type == self.PersonType.COMPANY and not is_valid_cnpj(self.document):
                raise ValidationError({"document": "Informe um CNPJ válido (14 caracteres)."})
        if self.postal_code and len(self.postal_code) != 8:
            raise ValidationError({"postal_code": "Informe um CEP válido com 8 dígitos."})
        if self.wallet_address and not is_valid_wallet_address(self.wallet_address_normalized):
            raise ValidationError({"wallet_address": "Informe uma carteira EVM válida."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Keep normalized fields synced on every save path."""

        self._normalize_fields()
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Preserve participant audit history instead of deleting rows."""

        raise ValidationError("Registros de participantes não podem ser apagados.")

    def __str__(self) -> str:
        return f"{self.name} — {self.company}"
