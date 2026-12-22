"""Company-scoped participant records."""

from __future__ import annotations

from typing import Any, NoReturn

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from companies.models import Company
from utils.identifiers import is_valid_wallet_address, normalize_wallet_address


class TimestampedModel(models.Model):
    """Provide creation and update timestamps for participant records."""

    created_at = models.DateTimeField("Criado em", auto_now_add=True)
    updated_at = models.DateTimeField("Atualizado em", auto_now=True)

    class Meta:
        abstract = True


class Participant(TimestampedModel):
    """A company participant optionally associated with an EVM wallet address."""

    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="participants",
        verbose_name="Empresa",
    )
    name = models.CharField("Nome do participante", max_length=200)
    email = models.EmailField("E-mail do participante", max_length=254, blank=True)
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
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_participants",
        verbose_name="Criado por",
    )

    class Meta:
        ordering = ("name", "pk")
        verbose_name = "participante"
        verbose_name_plural = "participantes"
        constraints = [
            models.UniqueConstraint(
                fields=("company", "wallet_address_normalized"),
                condition=~Q(wallet_address_normalized=""),
                name="uniq_company_participant_wallet",
            ),
        ]

    def clean(self) -> None:
        """Normalize fields and validate EVM format when a wallet is provided."""

        super().clean()
        self.name = (self.name or "").strip()
        self.email = (self.email or "").strip().casefold()
        self.wallet_address = (self.wallet_address or "").strip()
        self.wallet_address_normalized = (
            normalize_wallet_address(self.wallet_address) if self.wallet_address else ""
        )
        if not self.name:
            raise ValidationError({"name": "Informe o nome do participante."})
        if self.wallet_address and not is_valid_wallet_address(self.wallet_address_normalized):
            raise ValidationError({"wallet_address": "Informe uma carteira EVM válida."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Keep normalized wallet address synced on every save path."""

        self.wallet_address = (self.wallet_address or "").strip()
        self.wallet_address_normalized = (
            normalize_wallet_address(self.wallet_address) if self.wallet_address else ""
        )
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Preserve participant audit history instead of deleting rows."""

        raise ValidationError("Registros de participantes não podem ser apagados.")

    def __str__(self) -> str:
        return f"{self.name} — {self.company}"
