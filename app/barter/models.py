"""Models for commercial barter orders, CPR guarantees, and external trading settlements."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from companies.models import Company, Unit
from geomonitoring.models import FarmProperty
from participants.models import Participant
from receipts.models import Receipt
from utils.identifiers import (
    format_cnpj_display,
    format_tax_document_display,
    is_valid_cnpj,
    is_valid_cpf,
    is_valid_cpf_or_cnpj as _is_valid_cpf_or_cnpj,
    normalize_cnpj,
)
from utils.ownership import ResponsibleOwnershipMixin

KG_PER_BAG = 60


def kg_to_bags(kg: int) -> Decimal:
    """Convert integer kilograms to soybean bags (60 kg/bag) rounded to 2 decimals."""

    return (Decimal(kg) / Decimal(KG_PER_BAG)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


def barter_document_upload_path(instance: Any, filename: str) -> str:
    """Store barter PDFs/XMLs under non-guessable company-scoped private media paths."""

    ext = ""
    if "." in filename:
        ext = "." + filename.rsplit(".", 1)[-1].lower()[:10]
    company_id = getattr(instance, "company_id", None)
    if company_id is None and hasattr(instance, "trading_contract"):
        company_id = instance.trading_contract.company_id
    elif company_id is None and hasattr(instance, "cpr") and instance.cpr_id:
        company_id = instance.cpr.company_id
    elif company_id is None and hasattr(instance, "barter_order") and instance.barter_order_id:
        company_id = instance.barter_order.company_id
    return f"barter/company_{company_id or 'shared'}/{uuid4().hex}{ext}"


class Currency(models.TextChoices):
    """Supported commercial currencies for barter orders and trading contracts."""

    BRL = "BRL", _("Real (R$)")
    USD = "USD", _("Dólar (US$)")


class TimestampedModel(models.Model):
    """Abstract base providing creation and update timestamps."""

    created_at = models.DateTimeField(_("Criado em"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Atualizado em"), auto_now=True)

    class Meta:
        abstract = True


class BarterOrder(ResponsibleOwnershipMixin, TimestampedModel):
    """Commercial input package order locked in soybean bags between Revenda and Producer."""

    class DeliveryMode(models.TextChoices):
        OWN_UNIT = "own_unit", _("Armazém próprio")
        EXTERNAL_TRADING = "external_trading", _("Trading externa (triangular)")

    class Status(models.TextChoices):
        DRAFT = "draft", _("Rascunho")
        ACTIVE = "active", _("Ativo")
        PARTIAL_DELIVERY = "partial_delivery", _("Entrega parcial")
        SETTLED = "settled", _("Liquidado")
        DEFAULTED = "defaulted", _("Inadimplente")
        CANCELED = "canceled", _("Cancelado")

    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="barter_orders",
        verbose_name=_("Empresa"),
    )
    unit = models.ForeignKey(
        Unit,
        on_delete=models.PROTECT,
        related_name="owned_barter_orders",
        null=True,
        blank=True,
        verbose_name=_("Unidade / Filial"),
    )
    participant = models.ForeignKey(
        Participant,
        on_delete=models.PROTECT,
        related_name="barter_orders",
        verbose_name=_("Produtor"),
    )
    farm_property = models.ForeignKey(
        FarmProperty,
        on_delete=models.PROTECT,
        related_name="barter_orders",
        null=True,
        blank=True,
        verbose_name=_("Fazenda"),
    )
    order_number = models.CharField(_("Número do pedido"), max_length=64)
    crop_year = models.CharField(_("Safra"), max_length=32)
    package_description = models.CharField(
        _("Descrição do pacote de insumos"), max_length=500, blank=True
    )
    order_document = models.FileField(
        _("Documento do pedido (PDF ou foto)"),
        upload_to=barter_document_upload_path,
        max_length=300,
        blank=True,
    )
    currency = models.CharField(
        _("Moeda"),
        max_length=3,
        choices=Currency.choices,
        default=Currency.BRL,
    )
    package_value = models.DecimalField(
        _("Valor do pacote"), max_digits=14, decimal_places=2
    )
    locked_price_per_bag = models.DecimalField(
        _("Preço travado por saca"), max_digits=12, decimal_places=2
    )
    locked_kg = models.PositiveBigIntegerField(_("Volume travado (kg)"))
    delivery_mode = models.CharField(
        _("Modalidade de entrega"),
        max_length=24,
        choices=DeliveryMode.choices,
        default=DeliveryMode.EXTERNAL_TRADING,
    )
    delivery_unit = models.ForeignKey(
        Unit,
        on_delete=models.PROTECT,
        related_name="barter_orders",
        null=True,
        blank=True,
        verbose_name=_("Unidade de entrega"),
    )
    due_date = models.DateField(_("Vencimento"))
    delivered_physical_kg = models.PositiveBigIntegerField(
        _("Entregue físico (kg)"), default=0
    )
    settled_financial_kg = models.PositiveBigIntegerField(
        _("Liquidado financeiro (kg)"), default=0
    )
    status = models.CharField(
        _("Situação"),
        max_length=24,
        choices=Status.choices,
        default=Status.ACTIVE,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_barter_orders",
        verbose_name=_("Criado por"),
    )
    # Current portfolio owner for OWN_RECORDS visibility; defaults from created_by
    # while leaving created_by immutable for audit.
    responsible_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="responsible_barter_orders",
        verbose_name=_("Responsável"),
    )

    class Meta:
        ordering = ("-created_at", "-pk")
        verbose_name = _("pedido em barter")
        verbose_name_plural = _("pedidos em barter")
        constraints = [
            models.UniqueConstraint(
                fields=("company", "order_number"),
                name="uniq_barter_order_number_per_company",
            ),
        ]
        indexes = [
            models.Index(fields=("company", "status", "crop_year")),
            models.Index(fields=("company", "participant")),
            models.Index(fields=("company", "unit")),
            models.Index(fields=("company", "responsible_user"), name="barter_order_resp_idx"),
        ]

    @property
    def currency_symbol(self) -> str:
        return "US$" if self.currency == Currency.USD else "R$"

    @property
    def locked_bags(self) -> Decimal:
        return kg_to_bags(self.locked_kg)

    @property
    def delivered_physical_bags(self) -> Decimal:
        return kg_to_bags(self.delivered_physical_kg)

    @property
    def settled_financial_bags(self) -> Decimal:
        return kg_to_bags(self.settled_financial_kg)

    @property
    def pending_physical_kg(self) -> int:
        return max(0, self.locked_kg - self.delivered_physical_kg)

    @property
    def pending_financial_kg(self) -> int:
        return max(0, self.locked_kg - self.settled_financial_kg)

    def clean(self) -> None:
        super().clean()
        self.order_number = (self.order_number or "").strip()
        self.crop_year = (self.crop_year or "").strip()
        if not self.order_number:
            raise ValidationError({"order_number": _("Informe o número do pedido.")})
        if not self.crop_year:
            raise ValidationError({"crop_year": _("Informe a safra.")})
        if self.package_value is None or self.package_value <= 0:
            raise ValidationError(
                {"package_value": _("O valor do pacote deve ser maior que zero.")}
            )
        if self.locked_price_per_bag is None or self.locked_price_per_bag <= 0:
            raise ValidationError(
                {"locked_price_per_bag": _("O preço por saca deve ser maior que zero.")}
            )
        if not self.locked_kg or self.locked_kg <= 0:
            raise ValidationError({"locked_kg": _("O volume travado em kg deve ser positivo.")})
        if self.participant_id and self.participant.company_id != self.company_id:
            raise ValidationError(
                {"participant": _("O produtor deve pertencer à mesma empresa.")}
            )
        if self.farm_property_id and self.farm_property.company_id != self.company_id:
            raise ValidationError(
                {"farm_property": _("A fazenda deve pertencer à mesma empresa.")}
            )
        if self.unit_id and self.unit.company_id != self.company_id:
            raise ValidationError(
                {"unit": _("A filial deve pertencer à mesma empresa.")}
            )
        if self.unit_id and self.unit.company_id != self.company_id:
            raise ValidationError(
                {"unit": _("A filial deve pertencer à mesma empresa.")}
            )
        if self.delivery_unit_id and self.delivery_unit.company_id != self.company_id:
            raise ValidationError(
                {"delivery_unit": _("A unidade de entrega deve pertencer à mesma empresa.")}
            )
        if self.delivery_mode == self.DeliveryMode.OWN_UNIT and not self.delivery_unit_id:
            raise ValidationError(
                {
                    "delivery_unit": _(
                        "Selecione o armazém próprio para pedidos na modalidade armazém próprio."
                    )
                }
            )
        if self.delivery_mode == self.DeliveryMode.OWN_UNIT and self.delivery_unit_id:
            if self._state.adding:
                unit_is_warehouse = self.delivery_unit.is_warehouse
            else:
                previous = (
                    type(self)
                    .objects.only("delivery_mode", "delivery_unit_id")
                    .filter(pk=self.pk)
                    .first()
                )
                selection_changed = (
                    previous is None
                    or previous.delivery_mode != self.delivery_mode
                    or previous.delivery_unit_id != self.delivery_unit_id
                )
                unit_is_warehouse = (
                    self.delivery_unit.is_warehouse if selection_changed else True
                )
            if not unit_is_warehouse:
                raise ValidationError(
                    {
                        "delivery_unit": _(
                            "Selecione uma unidade configurada como armazém próprio."
                        )
                    }
                )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"Pedido {self.order_number} ({self.participant.name})"


class BarterOrderInvoice(TimestampedModel):
    """Input NF-e invoice attached to a BarterOrder (1 order -> N invoices)."""

    barter_order = models.ForeignKey(
        BarterOrder,
        on_delete=models.CASCADE,
        related_name="invoices",
        verbose_name=_("Pedido em barter"),
    )
    invoice_number = models.CharField(_("Número da NF-e"), max_length=64)
    access_key = models.CharField(
        _("Chave de acesso (44 dígitos)"), max_length=44, blank=True
    )
    issued_at = models.DateField(_("Data de emissão"))
    invoice_value = models.DecimalField(
        _("Valor da nota"), max_digits=14, decimal_places=2, null=True, blank=True
    )
    document = models.FileField(
        _("Arquivo da NF-e (PDF, imagem ou XML)"),
        upload_to=barter_document_upload_path,
        max_length=300,
        blank=True,
    )
    notes = models.CharField(_("Observações"), max_length=300, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_barter_order_invoices",
        verbose_name=_("Registrado por"),
    )

    class Meta:
        ordering = ("-issued_at", "-pk")
        verbose_name = _("nota fiscal do pedido")
        verbose_name_plural = _("notas fiscais do pedido")
        constraints = [
            models.UniqueConstraint(
                fields=("barter_order", "access_key"),
                condition=Q(access_key__gt=""),
                name="uniq_barter_order_invoice_access_key",
            ),
        ]

    @property
    def formatted_access_key(self) -> str:
        digits = self.access_key or ""
        return " ".join(digits[i : i + 4] for i in range(0, len(digits), 4))

    def clean(self) -> None:
        super().clean()
        self.invoice_number = (self.invoice_number or "").strip()
        self.access_key = "".join(ch for ch in (self.access_key or "") if ch.isdigit())
        self.notes = (self.notes or "").strip()

        if not self.invoice_number:
            raise ValidationError({"invoice_number": _("Informe o número da NF-e.")})
        if not self.issued_at:
            raise ValidationError({"issued_at": _("Informe a data de emissão da NF-e.")})
        if self.access_key and len(self.access_key) != 44:
            raise ValidationError(
                {"access_key": _("A chave de acesso da NF-e deve ter exatamente 44 dígitos.")}
            )
        if self.invoice_value is not None and self.invoice_value <= 0:
            raise ValidationError(
                {"invoice_value": _("O valor da nota deve ser maior que zero.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"NF-e {self.invoice_number} — {self.barter_order.order_number}"


class ThirdPartyCreditor(TimestampedModel):
    """External creditor (Trading, Cooperative, Bank, FII/FIDC, or Other) for CPR guarantees."""

    class Category(models.TextChoices):
        TRADING = "trading", _("Trading")
        COOPERATIVE = "cooperative", _("Cooperativa")
        BANK = "bank", _("Banco / Financeira")
        FII_FIDC = "fii_fidc", _("FII / FIDC")
        OTHER = "other", _("Outro")

    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name="third_party_creditors",
        verbose_name=_("Empresa"),
    )
    category = models.CharField(
        _("Tipo de credor"),
        max_length=16,
        choices=Category.choices,
        default=Category.OTHER,
    )
    trading_company = models.ForeignKey(
        "TradingCompany",
        on_delete=models.SET_NULL,
        related_name="cpr_creditors",
        null=True,
        blank=True,
        verbose_name=_("Trading cadastrada"),
    )
    name = models.CharField(_("Nome / Razão Social"), max_length=200)
    document = models.CharField(_("CPF/CNPJ"), max_length=18)
    phone = models.CharField(_("Telefone / Contato"), max_length=40, blank=True)
    email = models.EmailField(_("E-mail"), blank=True)
    notes = models.TextField(_("Observações"), blank=True)
    is_active = models.BooleanField(_("Ativo"), default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_third_party_creditors",
        verbose_name=_("Criado por"),
    )

    class Meta:
        ordering = ("name", "pk")
        verbose_name = _("credor terceiro")
        verbose_name_plural = _("credores terceiros")
        constraints = [
            models.UniqueConstraint(
                fields=("company", "document"),
                name="uniq_third_party_creditor_doc_per_company",
            ),
        ]

    @property
    def formatted_document(self) -> str:
        return format_tax_document_display(self.document)

    def clean(self) -> None:
        super().clean()
        self.phone = (self.phone or "").strip()
        self.email = (self.email or "").strip()
        self.notes = (self.notes or "").strip()

        if self.category == self.Category.TRADING:
            if not self.trading_company_id:
                raise ValidationError(
                    {"trading_company": _("Selecione uma trading cadastrada.")}
                )
            if self.trading_company.company_id != self.company_id:
                raise ValidationError(
                    {"trading_company": _("A trading deve pertencer à mesma empresa.")}
                )
            self.name = self.trading_company.name
            self.document = self.trading_company.cnpj
        else:
            self.trading_company = None
            self.name = (self.name or "").strip()
            self.document = normalize_cnpj(self.document or "")
            if not self.name:
                raise ValidationError(
                    {"name": _("Informe o nome ou razão social do credor.")}
                )
            if not self.document or not _is_valid_cpf_or_cnpj(self.document):
                raise ValidationError(
                    {"document": _("Informe um CPF (11 dígitos) ou CNPJ (14 dígitos) válido.")}
                )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.name} ({self.get_category_display()} · {self.formatted_document})"


class CPR(ResponsibleOwnershipMixin, TimestampedModel):
    """Physical or financial CPR guarantee backing one or more barter orders."""

    class Modality(models.TextChoices):
        PHYSICAL = "physical", _("Física")
        FINANCIAL = "financial", _("Financeira (CPR-F)")

    class CreditorType(models.TextChoices):
        OWN_COMPANY = "own_company", _("Própria empresa")
        THIRD_PARTY = "third_party", _("Outros")

    class HolderStatus(models.TextChoices):
        IN_PORTFOLIO = "in_portfolio", _("Em carteira")
        ENDORSED = "endorsed", _("Endossada")

    class RegistrationStatus(models.TextChoices):
        AWAITING_SIGNATURE = "awaiting_signature", _("Aguardando assinatura")
        SIGNED = "signed", _("Assinada")
        REGISTERED = "registered", _("Registrada")

    class RegistryEntity(models.TextChoices):
        UNREGISTERED = "unregistered", _("Não registrada")
        B3 = "B3", _("B3")
        CERC = "CERC", _("CERC")
        CRDC = "CRDC", _("CRDC")

    class Status(models.TextChoices):
        OPEN = "open", _("Em aberto")
        PARTIAL = "partial", _("Parcialmente liquidada")
        SETTLED = "settled", _("Quitada / Baixada")
        OVERDUE = "overdue", _("Vencida / Em Execução")
        CANCELED = "canceled", _("Cancelada")

    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="cprs",
        verbose_name=_("Empresa"),
    )
    unit = models.ForeignKey(
        Unit,
        on_delete=models.PROTECT,
        related_name="owned_cprs",
        null=True,
        blank=True,
        verbose_name=_("Unidade / Filial"),
    )
    participant = models.ForeignKey(
        Participant,
        on_delete=models.PROTECT,
        related_name="cprs",
        verbose_name=_("Produtor (Cliente)"),
    )
    orders = models.ManyToManyField(
        BarterOrder,
        related_name="cprs",
        blank=True,
        verbose_name=_("Pedidos vinculados"),
    )
    cpr_number = models.CharField(_("Número da CPR"), max_length=64)
    modality = models.CharField(
        _("Modalidade"),
        max_length=16,
        choices=Modality.choices,
        default=Modality.PHYSICAL,
    )
    issuer_name = models.CharField(
        _("Emitente (Nome / Razão Social)"), max_length=200, blank=True
    )
    issuer_document = models.CharField(
        _("CPF/CNPJ do emitente"), max_length=18, blank=True
    )
    original_creditor_type = models.CharField(
        _("Credor original"),
        max_length=16,
        choices=CreditorType.choices,
        default=CreditorType.OWN_COMPANY,
    )
    original_creditor = models.ForeignKey(
        ThirdPartyCreditor,
        on_delete=models.PROTECT,
        related_name="cprs",
        null=True,
        blank=True,
        verbose_name=_("Credor (Terceiro)"),
    )
    original_creditor_name = models.CharField(
        _("Nome do credor original"), max_length=200, blank=True
    )
    holder_status = models.CharField(
        _("Titular atual / endosso"),
        max_length=16,
        choices=HolderStatus.choices,
        default=HolderStatus.IN_PORTFOLIO,
    )
    endorsed_to_creditor = models.ForeignKey(
        ThirdPartyCreditor,
        on_delete=models.PROTECT,
        related_name="endorsed_cprs",
        null=True,
        blank=True,
        verbose_name=_("Endossada para (Terceiro)"),
    )
    endorsed_to_name = models.CharField(
        _("Endossada para"), max_length=200, blank=True
    )
    commodity = models.CharField(
        _("Cultura"), max_length=80, default="Soja em grão"
    )
    crop_year = models.CharField(_("Safra"), max_length=32)
    delivery_unit = models.ForeignKey(
        Unit,
        on_delete=models.PROTECT,
        related_name="cprs",
        null=True,
        blank=True,
        verbose_name=_("Unidade própria de entrega"),
    )
    delivery_warehouse = models.ForeignKey(
        "TradingWarehouse",
        on_delete=models.PROTECT,
        related_name="cprs",
        null=True,
        blank=True,
        verbose_name=_("Armazém de entrega (Trading)"),
    )
    delivery_location = models.CharField(
        _("Local de entrega"), max_length=200, blank=True
    )
    initial_kg = models.PositiveBigIntegerField(
        _("Volume comprometido (kg)"), default=0
    )
    settled_kg = models.PositiveBigIntegerField(
        _("Quantidade baixada (kg)"), default=0
    )
    currency = models.CharField(
        _("Moeda referencial"),
        max_length=3,
        choices=Currency.choices,
        default=Currency.BRL,
    )
    reference_value = models.DecimalField(
        _("Valor referencial / financeiro"),
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
    )
    financial_index = models.CharField(
        _("Índice / preço de referência (CPR-F)"), max_length=120, blank=True
    )
    issue_date = models.DateField(_("Data de emissão"), null=True, blank=True)
    due_date = models.DateField(_("Data de vencimento"))
    priority = models.PositiveIntegerField(_("Prioridade"), default=1)
    registration_status = models.CharField(
        _("Status formal / registro"),
        max_length=24,
        choices=RegistrationStatus.choices,
        default=RegistrationStatus.AWAITING_SIGNATURE,
    )
    registry_entity = models.CharField(
        _("Entidade registradora"),
        max_length=16,
        choices=RegistryEntity.choices,
        default=RegistryEntity.UNREGISTERED,
    )
    registry_asset_code = models.CharField(
        _("Código do ativo / protocolo"), max_length=120, blank=True
    )
    registered_at = models.DateField(_("Data do registro"), null=True, blank=True)
    signed_document = models.FileField(
        _("CPR assinada (PDF)"),
        upload_to=barter_document_upload_path,
        max_length=300,
        blank=True,
    )
    registration_certificate = models.FileField(
        _("Certificado de registro (PDF)"),
        upload_to=barter_document_upload_path,
        max_length=300,
        blank=True,
    )
    document_hash = models.CharField(_("Hash do documento"), max_length=66, blank=True)
    status = models.CharField(
        _("Situação"),
        max_length=24,
        choices=Status.choices,
        default=Status.OPEN,
    )
    onchain_cpr_id = models.PositiveBigIntegerField(
        _("ID on-chain da CPR"), null=True, blank=True
    )
    tx_hash = models.CharField(_("Hash da transação"), max_length=66, blank=True)
    onchain_status = models.CharField(_("Status on-chain"), max_length=32, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_cprs",
        verbose_name=_("Criado por"),
    )
    # Current portfolio owner for OWN_RECORDS visibility; defaults from created_by
    # while leaving created_by immutable for audit.
    responsible_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="responsible_cprs",
        verbose_name=_("Responsável"),
    )

    class Meta:
        ordering = ("priority", "due_date", "pk")
        verbose_name = _("CPR")
        verbose_name_plural = _("CPRs")
        constraints = [
            models.UniqueConstraint(
                fields=("company", "cpr_number"),
                name="uniq_cpr_number_per_company",
            ),
        ]
        indexes = [
            models.Index(fields=("company", "status", "crop_year")),
            models.Index(fields=("company", "participant")),
            models.Index(fields=("company", "unit")),
            models.Index(fields=("company", "responsible_user"), name="barter_cpr_resp_idx"),
        ]

    @property
    def currency_symbol(self) -> str:
        return "US$" if self.currency == Currency.USD else "R$"

    @property
    def formatted_issuer_document(self) -> str:
        return format_tax_document_display(self.issuer_document)

    @property
    def original_creditor_display(self) -> str:
        if self.original_creditor_type == self.CreditorType.OWN_COMPANY and self.company_id:
            return self.company.trade_name or self.company.legal_name
        if self.original_creditor_id:
            return self.original_creditor.name
        return self.original_creditor_name or self.get_original_creditor_type_display()

    @property
    def endorsed_to_display(self) -> str:
        if self.endorsed_to_creditor_id:
            return self.endorsed_to_creditor.name
        return self.endorsed_to_name

    @property
    def outstanding_kg(self) -> int:
        return max(0, (self.initial_kg or 0) - self.settled_kg)

    @property
    def initial_bags(self) -> Decimal:
        return kg_to_bags(self.initial_kg or 0)

    @property
    def outstanding_bags(self) -> Decimal:
        return kg_to_bags(self.outstanding_kg)

    @property
    def needs_registration_alert(self) -> bool:
        return (
            self.status not in (self.Status.CANCELED, self.Status.SETTLED)
            and (
                self.registration_status != self.RegistrationStatus.REGISTERED
                or self.registry_entity == self.RegistryEntity.UNREGISTERED
            )
        )

    def clean(self) -> None:
        super().clean()
        self.cpr_number = (self.cpr_number or "").strip()
        self.commodity = (self.commodity or "").strip()
        self.crop_year = (self.crop_year or "").strip()
        self.issuer_name = (self.issuer_name or "").strip()
        self.original_creditor_name = (self.original_creditor_name or "").strip()
        self.endorsed_to_name = (self.endorsed_to_name or "").strip()
        self.financial_index = (self.financial_index or "").strip()
        self.delivery_location = (self.delivery_location or "").strip()
        self.registry_asset_code = (self.registry_asset_code or "").strip()

        raw_doc = (self.issuer_document or "").strip()
        self.issuer_document = normalize_cnpj(raw_doc) if raw_doc else ""
        if self.issuer_document and not _is_valid_cpf_or_cnpj(self.issuer_document):
            raise ValidationError(
                {"issuer_document": _("Informe um CPF (11 dígitos) ou CNPJ (14 dígitos) válido.")}
            )

        if not self.cpr_number:
            raise ValidationError({"cpr_number": _("Informe o número da CPR.")})
        if not self.commodity:
            raise ValidationError({"commodity": _("Informe a cultura da CPR.")})
        if not self.crop_year:
            raise ValidationError({"crop_year": _("Informe a safra.")})

        if self.participant_id:
            if self.participant.company_id != self.company_id:
                raise ValidationError(
                    {"participant": _("O emitente deve pertencer à mesma empresa.")}
                )
            if not self.issuer_name:
                self.issuer_name = self.participant.name
            if not self.issuer_document and self.participant.document:
                self.issuer_document = self.participant.document

        if self.original_creditor_type == self.CreditorType.OWN_COMPANY:
            self.original_creditor = None
            if self.company_id:
                self.original_creditor_name = (
                    self.company.trade_name or self.company.legal_name
                )
        else:
            if self.original_creditor_id:
                if self.original_creditor.company_id != self.company_id:
                    raise ValidationError(
                        {"original_creditor": _("O credor deve pertencer à mesma empresa.")}
                    )
                self.original_creditor_name = self.original_creditor.name
            elif not self.original_creditor_name:
                raise ValidationError(
                    {"original_creditor": _("Selecione o credor terceiro.")}
                )

        if self.holder_status == self.HolderStatus.ENDORSED:
            if self.endorsed_to_creditor_id:
                if self.endorsed_to_creditor.company_id != self.company_id:
                    raise ValidationError(
                        {"endorsed_to_creditor": _("O endossatário deve pertencer à mesma empresa.")}
                    )
                self.endorsed_to_name = self.endorsed_to_creditor.name
            elif not self.endorsed_to_name:
                raise ValidationError(
                    {"endorsed_to_creditor": _("Selecione para quem a CPR foi endossada.")}
                )
        else:
            self.endorsed_to_creditor = None
            self.endorsed_to_name = ""

        if self.modality == self.Modality.PHYSICAL:
            if not self.initial_kg or self.initial_kg <= 0:
                raise ValidationError(
                    {"initial_kg": _("A quantidade inicial em kg deve ser positiva.")}
                )
        else:
            if self.reference_value is None or self.reference_value <= 0:
                raise ValidationError(
                    {
                        "reference_value": _(
                            "Informe o valor referencial financeiro maior que zero para CPR-F."
                        )
                    }
                )

        if self.reference_value is not None and self.reference_value <= 0:
            raise ValidationError(
                {"reference_value": _("O valor referencial deve ser maior que zero.")}
            )

        if self.initial_kg and self.settled_kg > self.initial_kg:
            raise ValidationError(
                {"settled_kg": _("O volume baixado não pode exceder o volume inicial da CPR.")}
            )

        if self.issue_date and self.due_date and self.due_date < self.issue_date:
            raise ValidationError(
                {"due_date": _("O vencimento não pode ser anterior à data de emissão.")}
            )

        if self.unit_id and self.unit.company_id != self.company_id:
            raise ValidationError(
                {"unit": _("A filial deve pertencer à mesma empresa.")}
            )
        if self.delivery_unit_id and self.delivery_unit.company_id != self.company_id:
            raise ValidationError(
                {"delivery_unit": _("A unidade de entrega deve pertencer à mesma empresa.")}
            )
        if (
            self.delivery_warehouse_id
            and self.delivery_warehouse.company_id != self.company_id
        ):
            raise ValidationError(
                {
                    "delivery_warehouse": _(
                        "O armazém de entrega deve pertencer à mesma empresa."
                    )
                }
            )
        if self.delivery_warehouse_id and self.delivery_unit_id:
            raise ValidationError(
                {
                    "delivery_unit": _(
                        "Escolha apenas um armazém da trading ou uma unidade própria."
                    )
                }
            )
        if self.delivery_warehouse_id:
            self.delivery_location = self.delivery_warehouse.formatted_address
        elif self.delivery_unit_id:
            self.delivery_location = self.delivery_unit.formatted_address
        elif not self.delivery_location:
            self.delivery_location = ""

        if self.registration_status in (
            self.RegistrationStatus.SIGNED,
            self.RegistrationStatus.REGISTERED,
        ):
            if not self.signed_document:
                raise ValidationError(
                    {
                        "signed_document": _(
                            "Anexe o PDF da CPR assinada quando o status sair de Aguardando assinatura."
                        )
                    }
                )

        if self.registration_status == self.RegistrationStatus.REGISTERED:
            if self.registry_entity == self.RegistryEntity.UNREGISTERED:
                raise ValidationError(
                    {
                        "registry_entity": _(
                            "Selecione a entidade registradora (B3, CERC ou CRDC)."
                        )
                    }
                )
            if not self.registry_asset_code:
                raise ValidationError(
                    {
                        "registry_asset_code": _(
                            "Informe o código do ativo ou protocolo na registradora."
                        )
                    }
                )
            if not self.registered_at:
                raise ValidationError(
                    {"registered_at": _("Informe a data do registro na registradora.")}
                )
            if self.issue_date and self.registered_at < self.issue_date:
                raise ValidationError(
                    {
                        "registered_at": _(
                            "A data do registro não pode ser anterior à data de emissão."
                        )
                    }
                )
            if not self.registration_certificate:
                raise ValidationError(
                    {
                        "registration_certificate": _(
                            "Anexe o Certificado de Registro em PDF."
                        )
                    }
                )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        issuer = self.issuer_name or (self.participant.name if self.participant_id else "-")
        return f"CPR {self.cpr_number} ({issuer})"


class CPRDocument(TimestampedModel):
    """Additional amendments, discharge terms, or supporting PDFs attached to a CPR."""

    class Kind(models.TextChoices):
        AMENDMENT = "amendment", _("Aditivo")
        DISCHARGE_TERM = "discharge_term", _("Termo de Baixa")
        OTHER = "other", _("Outro anexo")

    cpr = models.ForeignKey(
        CPR,
        on_delete=models.CASCADE,
        related_name="documents",
        verbose_name=_("CPR"),
    )
    kind = models.CharField(
        _("Tipo de documento"),
        max_length=24,
        choices=Kind.choices,
        default=Kind.AMENDMENT,
    )
    title = models.CharField(_("Título / Observação"), max_length=160, blank=True)
    document = models.FileField(
        _("Arquivo (PDF)"),
        upload_to=barter_document_upload_path,
        max_length=300,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_cpr_documents",
        verbose_name=_("Enviado por"),
    )

    class Meta:
        ordering = ("-created_at", "-pk")
        verbose_name = _("anexo da CPR")
        verbose_name_plural = _("anexos da CPR")

    def clean(self) -> None:
        super().clean()
        self.title = (self.title or "").strip()
        if not self.document:
            raise ValidationError({"document": _("Selecione o arquivo PDF do anexo.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.get_kind_display()} — CPR {self.cpr.cpr_number}"



class TradingCompany(TimestampedModel):
    """External grain trading counterparty registered per company."""

    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name="trading_companies",
        verbose_name=_("Empresa"),
    )
    name = models.CharField(_("Nome / Razão Social"), max_length=200)
    cnpj = models.CharField(_("CNPJ"), max_length=18)
    is_active = models.BooleanField(_("Ativa"), default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_trading_companies",
        verbose_name=_("Criado por"),
    )

    class Meta:
        ordering = ("name", "pk")
        verbose_name = _("trading")
        verbose_name_plural = _("tradings")
        constraints = [
            models.UniqueConstraint(
                fields=("company", "cnpj"),
                name="uniq_trading_company_cnpj_per_company",
            ),
        ]

    @property
    def formatted_cnpj(self) -> str:
        return format_cnpj_display(self.cnpj)

    def clean(self) -> None:
        super().clean()
        self.name = (self.name or "").strip()
        self.cnpj = normalize_cnpj(self.cnpj or "")
        if not self.name:
            raise ValidationError({"name": _("Informe o nome ou razão social da trading.")})
        if len(self.cnpj) != 14 or not is_valid_cnpj(self.cnpj):
            raise ValidationError({"cnpj": _("Informe um CNPJ válido.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.name} ({self.formatted_cnpj})"


class TradingWarehouse(TimestampedModel):
    """Delivery warehouse / grain elevator belonging to a registered TradingCompany."""

    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name="trading_warehouses",
        verbose_name=_("Empresa"),
    )
    trading_company = models.ForeignKey(
        TradingCompany,
        on_delete=models.CASCADE,
        related_name="warehouses",
        verbose_name=_("Trading"),
    )
    name = models.CharField(_("Nome do armazém / unidade"), max_length=200)
    cda_code = models.CharField(_("Código CDA (CONAB)"), max_length=32, blank=True)
    branch_cnpj = models.CharField(_("CNPJ da filial"), max_length=18, blank=True)
    state_registration = models.CharField(_("Inscrição Estadual (IE)"), max_length=32, blank=True)
    city = models.CharField(_("Município"), max_length=120)
    state = models.CharField(
        _("UF"),
        max_length=2,
        choices=Unit.BrazilianState.choices,
    )
    address = models.CharField(_("Endereço / Rodovia"), max_length=255, blank=True)
    latitude = models.DecimalField(_("Latitude"), max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(_("Longitude"), max_digits=9, decimal_places=6, null=True, blank=True)
    contact_name = models.CharField(_("Contato / Originador"), max_length=120, blank=True)
    contact_phone = models.CharField(_("Telefone / WhatsApp"), max_length=32, blank=True)
    contact_email = models.EmailField(_("E-mail para NF-e / fixação"), blank=True)
    is_active = models.BooleanField(_("Ativo"), default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_trading_warehouses",
        verbose_name=_("Criado por"),
    )

    class Meta:
        ordering = ("name", "city", "pk")
        verbose_name = _("armazém da trading")
        verbose_name_plural = _("armazéns da trading")
        constraints = [
            models.UniqueConstraint(
                fields=("trading_company", "name", "city", "state"),
                name="uniq_warehouse_per_trading_location",
            ),
        ]

    @property
    def display_location(self) -> str:
        if self.city and self.state:
            return f"{self.name} ({self.city}/{self.state})"
        return self.name

    @property
    def formatted_address(self) -> str:
        """Return the street/highway and municipality/UF without repeating warehouse name."""
        city_uf = f"{self.city}/{self.state}" if self.city and self.state else (self.city or self.state)
        return " — ".join(p for p in (self.address, city_uf) if p)

    @property
    def formatted_branch_cnpj(self) -> str:
        return format_cnpj_display(self.branch_cnpj) if self.branch_cnpj else ""

    def clean(self) -> None:
        super().clean()
        self.name = (self.name or "").strip()
        self.cda_code = (self.cda_code or "").strip().upper()
        self.state_registration = (self.state_registration or "").strip().upper()
        self.city = (self.city or "").strip()
        self.state = (self.state or "").strip().upper()
        self.address = (self.address or "").strip()
        self.contact_name = (self.contact_name or "").strip()
        self.contact_phone = (self.contact_phone or "").strip()
        self.contact_email = (self.contact_email or "").strip().casefold()
        raw_branch = (self.branch_cnpj or "").strip()
        self.branch_cnpj = normalize_cnpj(raw_branch) if raw_branch else ""
        if self.trading_company_id and self.company_id is None:
            self.company_id = self.trading_company.company_id
        if self.trading_company_id and self.trading_company.company_id != self.company_id:
            raise ValidationError({"trading_company": _("Trading e empresa devem coincidir.")})
        if not self.name:
            raise ValidationError({"name": _("Informe o nome do armazém.")})
        if not self.city:
            raise ValidationError({"city": _("Informe o município do armazém.")})
        if not self.state:
            raise ValidationError({"state": _("Selecione a UF do armazém.")})
        if not self.address:
            raise ValidationError({"address": _("Informe o endereço do armazém.")})
        if not self.branch_cnpj:
            raise ValidationError({"branch_cnpj": _("Informe o CNPJ da filial.")})
        if len(self.branch_cnpj) != 14 or not is_valid_cnpj(self.branch_cnpj):
            raise ValidationError({"branch_cnpj": _("Informe um CNPJ de filial válido.")})
        if not self.state_registration:
            raise ValidationError({"state_registration": _("Informe a Inscrição Estadual (IE).")})
        if self.latitude is not None and (self.latitude < -90 or self.latitude > 90):
            raise ValidationError({"latitude": _("A latitude deve estar entre -90 e 90.")})
        if self.longitude is not None and (self.longitude < -180 or self.longitude > 180):
            raise ValidationError({"longitude": _("A longitude deve estar entre -180 e 180.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.display_location


class TradingContract(ResponsibleOwnershipMixin, TimestampedModel):
    """Grain purchase/sale contract (CCV) at an external Trading (Producer-assigned or Revenda-owned)."""

    class ContractHolder(models.TextChoices):
        PRODUCER = "producer", _("Produtor (com cessão de crédito)")
        REVENDA = "revenda", _("Própria Revenda (CNPJ da empresa)")

    class AssignmentType(models.TextChoices):
        IRREVOCABLE_PAYMENT_ORDER = (
            "irrevocable_payment_order",
            _("Cessão de crédito / Ordem irrevogável de pagamento"),
        )
        CPR_ENDORSEMENT = "cpr_endorsement", _("Endosso de CPR")
        FIDUCIARY_ASSIGNMENT = (
            "fiduciary_assignment",
            _("Cessão fiduciária de direitos creditórios"),
        )

    class PricingType(models.TextChoices):
        FIXED = "fixed", _("Preço fixo")
        FORMULA = "formula", _("A fixar (fórmula / bolsa)")

    class FormulaTemplate(models.TextChoices):
        CBOT_PREMIUM = "cbot_premium", _("CBOT + Prêmio − Frete")
        MARKET_INDEX = "market_index", _("Indicador (CEPEA / ESALQ / IMEA)")
        TRADING_DESK = "trading_desk", _("Balcão da Trading")
        OTHER = "other", _("Outro (personalizado)")

    class FreightMode(models.TextChoices):
        CIF = "CIF", _("CIF (entrega pelo produtor na trading)")
        CIF_REVENDA = "CIF_REV", _("CIF — Coleta pela revenda na fazenda")
        FOB = "FOB", _("FOB (retirada pela trading na fazenda)")

    class Status(models.TextChoices):
        ACTIVE = "active", _("Ativo")
        PARTIAL_DELIVERY = "partial_delivery", _("Entrega parcial")
        DELIVERED = "delivered", _("Entregue físico")
        SETTLED = "settled", _("Liquidado financeiro")
        CANCELED = "canceled", _("Cancelado")

    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="trading_contracts",
        verbose_name=_("Empresa"),
    )
    unit = models.ForeignKey(
        Unit,
        on_delete=models.PROTECT,
        related_name="owned_trading_contracts",
        null=True,
        blank=True,
        verbose_name=_("Unidade / Filial"),
    )
    contract_holder = models.CharField(
        _("Titular do contrato (CCV)"),
        max_length=16,
        choices=ContractHolder.choices,
        default=ContractHolder.PRODUCER,
    )
    participant = models.ForeignKey(
        Participant,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="trading_contracts",
        verbose_name=_("Titular do contrato (Produtor)"),
    )
    origin_farms = models.ManyToManyField(
        FarmProperty,
        related_name="trading_contracts",
        blank=True,
        verbose_name=_("Fazendas de origem (CAR)"),
    )
    orders = models.ManyToManyField(
        BarterOrder,
        through="TradingContractAllocation",
        related_name="trading_contracts",
        verbose_name=_("Pedidos alocados"),
    )
    trading_company = models.ForeignKey(
        TradingCompany,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="contracts",
        verbose_name=_("Trading cadastrada"),
    )
    warehouse = models.ForeignKey(
        TradingWarehouse,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="contracts",
        verbose_name=_("Armazém de entrega"),
    )
    trading_name = models.CharField(_("Trading"), max_length=200)
    trading_cnpj = models.CharField(_("CNPJ da Trading"), max_length=18)
    contract_number = models.CharField(_("Número do contrato (CCV)"), max_length=64)
    delivery_location = models.CharField(_("Praça / Armazém de entrega"), max_length=200)
    freight_mode = models.CharField(
        _("Modalidade de frete"),
        max_length=8,
        choices=FreightMode.choices,
        default=FreightMode.CIF,
    )
    delivery_start_date = models.DateField(
        _("Início da janela de entrega"), null=True, blank=True
    )
    delivery_end_date = models.DateField(
        _("Fim da janela de entrega"), null=True, blank=True
    )
    crop_year = models.CharField(_("Safra"), max_length=32)
    total_contract_kg = models.PositiveBigIntegerField(_("Volume total do contrato (kg)"))
    assigned_to_revenda_kg = models.PositiveBigIntegerField(
        _("Volume cedido à revenda (kg)")
    )
    delivered_physical_kg = models.PositiveBigIntegerField(
        _("Entregue físico na trading (kg)"), default=0
    )
    settled_financial_kg = models.PositiveBigIntegerField(
        _("Liquidado financeiro pela trading (kg)"), default=0
    )
    currency = models.CharField(
        _("Moeda"),
        max_length=3,
        choices=Currency.choices,
        default=Currency.BRL,
    )
    pricing_type = models.CharField(
        _("Tipo de preço"),
        max_length=16,
        choices=PricingType.choices,
        default=PricingType.FIXED,
    )
    price_per_bag = models.DecimalField(
        _("Preço por saca"), max_digits=12, decimal_places=2, null=True, blank=True
    )
    ptax_rule = models.CharField(
        _("Regra PTAX"), max_length=120, blank=True
    )
    fixing_deadline = models.DateField(
        _("Prazo limite de fixação"), null=True, blank=True
    )
    pricing_formula_template = models.CharField(
        _("Modelo de fórmula"),
        max_length=24,
        choices=FormulaTemplate.choices,
        blank=True,
    )
    pricing_formula_params = models.JSONField(
        _("Parâmetros da fórmula"),
        default=dict,
        blank=True,
    )
    pricing_formula_notes = models.TextField(
        _("Critério / Fórmula de fixação"), blank=True
    )
    assignment_type = models.CharField(
        _("Instrumento de cessão"),
        max_length=32,
        choices=AssignmentType.choices,
        default=AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
        blank=True,
    )
    withholding_notes = models.TextField(
        _("Retenções contratuais (Funrural, FETHAB/MT, FITHA/RO)"), blank=True
    )
    ccv_document = models.FileField(
        _("Contrato CCV (PDF)"),
        upload_to=barter_document_upload_path,
        max_length=300,
        blank=True,
    )
    assignment_document = models.FileField(
        _("Termo de cessão de crédito (PDF)"),
        upload_to=barter_document_upload_path,
        max_length=300,
        blank=True,
    )
    status = models.CharField(
        _("Situação"),
        max_length=24,
        choices=Status.choices,
        default=Status.ACTIVE,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_trading_contracts",
        verbose_name=_("Criado por"),
    )
    # Current portfolio owner for OWN_RECORDS visibility; defaults from created_by
    # while leaving created_by immutable for audit.
    responsible_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="responsible_trading_contracts",
        verbose_name=_("Responsável"),
    )

    class Meta:
        ordering = ("-created_at", "-pk")
        verbose_name = _("contrato na trading")
        verbose_name_plural = _("contratos na trading")
        constraints = [
            models.UniqueConstraint(
                fields=("company", "trading_cnpj", "contract_number"),
                name="uniq_trading_contract_per_company",
            ),
        ]
        indexes = [
            models.Index(fields=("company", "status", "crop_year")),
            models.Index(fields=("company", "participant")),
            models.Index(fields=("company", "unit")),
            models.Index(fields=("company", "responsible_user"), name="barter_contract_resp_idx"),
        ]

    @property
    def currency_symbol(self) -> str:
        return "US$" if self.currency == Currency.USD else "R$"

    @property
    def holder_display(self) -> str:
        if self.contract_holder == self.ContractHolder.REVENDA:
            return (self.company.trade_name or self.company.legal_name) if self.company_id else _("Própria Revenda")
        if self.participant_id:
            return self.participant.name
        return "-"

    @property
    def total_contract_bags(self) -> Decimal:
        return kg_to_bags(self.total_contract_kg)

    @property
    def total_contract_value(self) -> Decimal | None:
        """Gross contract value based on total_contract_kg and price_per_bag (None when to-be-fixed)."""
        if not self.price_per_bag or not self.total_contract_kg:
            return None
        return (
            (Decimal(self.total_contract_kg) / Decimal(KG_PER_BAG))
            * self.price_per_bag
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @property
    def assigned_to_revenda_bags(self) -> Decimal:
        return kg_to_bags(self.assigned_to_revenda_kg)

    @property
    def delivered_physical_bags(self) -> Decimal:
        return kg_to_bags(self.delivered_physical_kg)

    @property
    def settled_financial_bags(self) -> Decimal:
        return kg_to_bags(self.settled_financial_kg)

    @property
    def pending_physical_kg(self) -> int:
        return max(0, self.assigned_to_revenda_kg - self.delivered_physical_kg)

    @property
    def pending_financial_kg(self) -> int:
        return max(0, self.assigned_to_revenda_kg - self.settled_financial_kg)

    @property
    def pending_financial_bags(self) -> Decimal:
        return kg_to_bags(self.pending_financial_kg)

    @property
    def producer_surplus_kg(self) -> int:
        """Kilograms delivered beyond the volume assigned to the Revenda."""
        return max(0, self.delivered_physical_kg - self.assigned_to_revenda_kg)

    def clean(self) -> None:
        super().clean()
        if self.unit_id and self.unit.company_id != self.company_id:
            raise ValidationError(
                {"unit": _("A filial deve pertencer à mesma empresa.")}
            )
        if self.trading_company_id:
            if self.trading_company.company_id != self.company_id:
                raise ValidationError(
                    {"trading_company": _("A trading deve pertencer à mesma empresa.")}
                )
            self.trading_name = self.trading_company.name
            self.trading_cnpj = self.trading_company.cnpj
        if self.warehouse_id:
            if self.warehouse.company_id != self.company_id:
                raise ValidationError(
                    {"warehouse": _("O armazém deve pertencer à mesma empresa.")}
                )
            if self.trading_company_id and self.warehouse.trading_company_id != self.trading_company_id:
                raise ValidationError(
                    {"warehouse": _("O armazém selecionado não pertence à trading informada.")}
                )
            self.delivery_location = self.warehouse.display_location
        self.trading_name = (self.trading_name or "").strip()
        self.trading_cnpj = (self.trading_cnpj or "").strip()
        self.contract_number = (self.contract_number or "").strip()
        self.delivery_location = (self.delivery_location or "").strip()
        self.crop_year = (self.crop_year or "").strip()
        if not self.trading_name:
            raise ValidationError({"trading_name": _("Informe o nome da Trading.")})
        if not self.trading_cnpj:
            raise ValidationError({"trading_cnpj": _("Informe o CNPJ da Trading.")})
        if not self.contract_number:
            raise ValidationError({"contract_number": _("Informe o número do contrato (CCV).")})
        if not self.total_contract_kg or self.total_contract_kg <= 0:
            raise ValidationError(
                {"total_contract_kg": _("O volume total do contrato deve ser positivo.")}
            )
        if not self.assigned_to_revenda_kg or self.assigned_to_revenda_kg <= 0:
            raise ValidationError(
                {"assigned_to_revenda_kg": _("O volume cedido à revenda deve ser positivo.")}
            )
        if self.assigned_to_revenda_kg > self.total_contract_kg:
            raise ValidationError(
                {
                    "assigned_to_revenda_kg": _(
                        "O volume cedido não pode ser maior que o volume total do contrato."
                    )
                }
            )
        self.pricing_formula_notes = (self.pricing_formula_notes or "").strip()
        if self.pricing_type == self.PricingType.FIXED:
            if self.price_per_bag is None or self.price_per_bag <= 0:
                raise ValidationError(
                    {"price_per_bag": _("O preço por saca deve ser maior que zero para contratos de preço fixo.")}
                )
        else:
            if self.price_per_bag is not None and self.price_per_bag <= 0:
                raise ValidationError(
                    {"price_per_bag": _("O preço de referência por saca deve ser maior que zero.")}
                )
            if not self.pricing_formula_notes:
                raise ValidationError(
                    {"pricing_formula_notes": _("Informe o critério objetivo ou fórmula de fixação do preço.")}
                )
        if (
            self.delivery_start_date
            and self.delivery_end_date
            and self.delivery_end_date < self.delivery_start_date
        ):
            raise ValidationError(
                {"delivery_end_date": _("O fim da janela de entrega não pode ser anterior ao início.")}
            )
        if self.contract_holder == self.ContractHolder.REVENDA:
            self.participant = None
            if self.total_contract_kg:
                self.assigned_to_revenda_kg = self.total_contract_kg
            self.assignment_type = ""
        else:
            if not self.participant_id:
                raise ValidationError(
                    {"participant": _("Informe o produtor titular do contrato.")}
                )
            if self.participant.company_id != self.company_id:
                raise ValidationError(
                    {"participant": _("O titular do contrato deve pertencer à mesma empresa.")}
                )
            if not self.assignment_type:
                self.assignment_type = self.AssignmentType.IRREVOCABLE_PAYMENT_ORDER

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"CCV {self.contract_number} — {self.trading_name}"


class TradingContractAllocation(TimestampedModel):
    """Links a specific BarterOrder bag/kg quota to an assigned TradingContract."""

    trading_contract = models.ForeignKey(
        TradingContract,
        on_delete=models.CASCADE,
        related_name="allocations",
        verbose_name=_("Contrato na trading"),
    )
    barter_order = models.ForeignKey(
        BarterOrder,
        on_delete=models.PROTECT,
        related_name="trading_allocations",
        verbose_name=_("Pedido em barter"),
    )
    allocated_kg = models.PositiveBigIntegerField(_("Volume alocado (kg)"))

    class Meta:
        verbose_name = _("alocação de contrato na trading")
        verbose_name_plural = _("alocações de contratos na trading")
        constraints = [
            models.UniqueConstraint(
                fields=("trading_contract", "barter_order"),
                name="uniq_trading_contract_barter_order_allocation",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if not self.allocated_kg or self.allocated_kg <= 0:
            raise ValidationError({"allocated_kg": _("O volume alocado deve ser positivo.")})
        if self.trading_contract_id and self.barter_order_id:
            if not self.pk:
                if self.barter_order.delivery_mode != BarterOrder.DeliveryMode.EXTERNAL_TRADING:
                    raise ValidationError(
                        {
                            "barter_order": _(
                                "Apenas pedidos de entrega em trading externa podem ser alocados em contratos."
                            )
                        }
                    )
                if self.barter_order.status == BarterOrder.Status.CANCELED:
                    raise ValidationError(
                        {"barter_order": _("Pedidos cancelados não podem ser alocados em contratos.")}
                    )
                if (
                    self.barter_order.status == BarterOrder.Status.SETTLED
                    or self.barter_order.settled_financial_kg > 0
                    or self.barter_order.settlement_allocations.exists()
                ):
                    raise ValidationError(
                        {
                            "barter_order": _(
                                "Pedidos que já iniciaram pagamento ou foram quitados não podem ser alocados em contratos."
                            )
                        }
                    )
                if (
                    self.barter_order.status == BarterOrder.Status.PARTIAL_DELIVERY
                    or self.barter_order.delivered_physical_kg > 0
                ):
                    raise ValidationError(
                        {
                            "barter_order": _(
                                "Pedidos que já possuem entrega física registrada não podem ser alocados em contratos."
                            )
                        }
                    )
            if self.trading_contract.company_id != self.barter_order.company_id:
                raise ValidationError(
                    _("Contrato na trading e pedido devem pertencer à mesma empresa.")
                )
            if (
                self.trading_contract.contract_holder == TradingContract.ContractHolder.PRODUCER
                and self.trading_contract.participant_id != self.barter_order.participant_id
            ):
                raise ValidationError(
                    _("Contrato na trading e pedido devem pertencer ao mesmo produtor.")
                )
            other_allocated = (
                TradingContractAllocation.objects.filter(
                    trading_contract_id=self.trading_contract_id
                )
                .exclude(pk=self.pk)
                .aggregate(total=models.Sum("allocated_kg"))["total"]
                or 0
            )
            if other_allocated + self.allocated_kg > self.trading_contract.assigned_to_revenda_kg:
                raise ValidationError(
                    {
                        "allocated_kg": _(
                            "A soma alocada nos pedidos não pode ultrapassar o volume cedido no contrato."
                        )
                    }
                )
            order_allocated = (
                TradingContractAllocation.objects.filter(
                    barter_order_id=self.barter_order_id
                )
                .exclude(pk=self.pk)
                .exclude(trading_contract__status=TradingContract.Status.CANCELED)
                .aggregate(total=models.Sum("allocated_kg"))["total"]
                or 0
            )
            if order_allocated + self.allocated_kg > self.barter_order.locked_kg:
                raise ValidationError(
                    {
                        "allocated_kg": _(
                            "A soma alocada deste pedido entre contratos não pode ultrapassar o volume travado do pedido."
                        )
                    }
                )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.trading_contract.contract_number} -> {self.barter_order.order_number} ({self.allocated_kg} kg)"


class TradingDelivery(TimestampedModel):
    """Physical delivery, trading statement, and optional Revenda NF-e on a TradingContract."""

    trading_contract = models.ForeignKey(
        TradingContract,
        on_delete=models.PROTECT,
        related_name="deliveries",
        verbose_name=_("Contrato na trading"),
    )
    farm_property = models.ForeignKey(
        FarmProperty,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="trading_deliveries",
        verbose_name=_("Fazenda / CAR de origem"),
    )
    romaneio_number = models.CharField(
        _("Nº do romaneio / referência"), max_length=64, blank=True
    )
    delivered_at = models.DateTimeField(_("Data da entrega"))
    net_weight_kg = models.PositiveBigIntegerField(_("Volume líquido entregue (kg)"))
    romaneio_document = models.FileField(
        _("Documento comprobatório (PDF/Planilha/Imagem)"),
        upload_to=barter_document_upload_path,
        max_length=300,
        blank=True,
    )
    nfe_number = models.CharField(_("Número da NF-e"), max_length=32, blank=True)
    
    nfe_document = models.FileField(
        _("Arquivo da NF-e (PDF/XML)"),
        upload_to=barter_document_upload_path,
        max_length=300,
        blank=True,
    )
    notes = models.CharField(_("Observações"), max_length=500, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_trading_deliveries",
        verbose_name=_("Criado por"),
    )

    class Meta:
        ordering = ("-delivered_at", "-pk")
        verbose_name = _("entrega na trading")
        verbose_name_plural = _("entregas na trading")
        constraints = [
            models.UniqueConstraint(
                fields=("trading_contract", "romaneio_number"),
                condition=~Q(romaneio_number=""),
                name="uniq_romaneio_per_trading_contract",
            ),
        ]

    @property
    def net_bags(self) -> Decimal:
        return kg_to_bags(self.net_weight_kg)

    def clean(self) -> None:
        super().clean()
        self.romaneio_number = (self.romaneio_number or "").strip()
        self.nfe_number = (self.nfe_number or "").strip()
        self.notes = (self.notes or "").strip()

        if self.farm_property_id and self.trading_contract_id:
            if self.farm_property.company_id != self.trading_contract.company_id:
                raise ValidationError(
                    {"farm_property": _("A fazenda de origem deve pertencer à mesma empresa.")}
                )

        if not self.net_weight_kg or self.net_weight_kg <= 0:
            raise ValidationError(
                {"net_weight_kg": _("O volume líquido entregue deve ser positivo.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        label = self.romaneio_number or _("Extrato")
        return f"Entrega {label} ({self.net_weight_kg} kg)"


class TradingSettlement(TimestampedModel):
    """Financial TED/PIX settlement received by the Revenda from an external Trading."""

    trading_contract = models.ForeignKey(
        TradingContract,
        on_delete=models.PROTECT,
        related_name="settlements",
        verbose_name=_("Contrato na trading"),
    )
    deliveries = models.ManyToManyField(
        TradingDelivery,
        related_name="settlements",
        blank=True,
        verbose_name=_("Romaneios liquidados"),
    )
    barter_orders = models.ManyToManyField(
        BarterOrder,
        through="SettlementOrderAllocation",
        related_name="trading_settlements",
        verbose_name=_("Pedidos abatidos"),
    )
    cprs = models.ManyToManyField(
        CPR,
        through="SettlementCPRAllocation",
        related_name="trading_settlements",
        verbose_name=_("CPRs baixadas"),
    )
    settled_at = models.DateField(_("Data da liquidação"))
    settled_kg = models.PositiveBigIntegerField(_("Volume liquidado (kg)"))
    net_received_brl = models.DecimalField(
        _("Valor recebido (R$)"),
        max_digits=14,
        decimal_places=2,
    )
    ptax_rate = models.DecimalField(
        _("PTAX aplicada (R$/US$)"),
        max_digits=8,
        decimal_places=4,
        null=True,
        blank=True,
        help_text=_("Opcional para contratos em dólar: taxa PTAX usada na conversão para R$."),
    )
    payment_proof = models.FileField(
        _("Comprovante de pagamento (PDF/Imagem)"),
        upload_to=barter_document_upload_path,
        max_length=300,
        blank=True,
    )
    notes = models.TextField(_("Observações"), blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_trading_settlements",
        verbose_name=_("Criado por"),
    )

    class Meta:
        ordering = ("-settled_at", "-pk")
        verbose_name = _("liquidação da trading")
        verbose_name_plural = _("liquidações da trading")

    @property
    def settled_bags(self) -> Decimal:
        return kg_to_bags(self.settled_kg)

    def clean(self) -> None:
        super().clean()
        if not self.settled_kg or self.settled_kg <= 0:
            raise ValidationError({"settled_kg": _("O volume liquidado em kg deve ser positivo.")})
        if self.net_received_brl is None or self.net_received_brl <= 0:
            raise ValidationError(
                {"net_received_brl": _("O valor recebido deve ser maior que zero.")}
            )
        if self.ptax_rate is not None and self.ptax_rate <= 0:
            raise ValidationError(
                {"ptax_rate": _("A taxa PTAX deve ser maior que zero.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"Liquidação {self.trading_contract.contract_number} — R$ {self.net_received_brl}"


class SettlementOrderAllocation(TimestampedModel):
    """Tracks how much of a TradingSettlement is applied to each BarterOrder."""

    settlement = models.ForeignKey(
        TradingSettlement,
        on_delete=models.CASCADE,
        related_name="order_allocations",
        verbose_name=_("Liquidação"),
    )
    barter_order = models.ForeignKey(
        BarterOrder,
        on_delete=models.PROTECT,
        related_name="settlement_allocations",
        verbose_name=_("Pedido em barter"),
    )
    settled_kg = models.PositiveBigIntegerField(_("Volume abatido (kg)"))

    class Meta:
        verbose_name = _("abatimento de pedido na liquidação")
        verbose_name_plural = _("abatimentos de pedidos nas liquidações")
        constraints = [
            models.UniqueConstraint(
                fields=("settlement", "barter_order"),
                name="uniq_settlement_barter_order",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if not self.settled_kg or self.settled_kg <= 0:
            raise ValidationError({"settled_kg": _("O volume abatido deve ser positivo.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)


class SettlementCPRAllocation(TimestampedModel):
    """Tracks how much of a TradingSettlement is applied to each CPR."""

    settlement = models.ForeignKey(
        TradingSettlement,
        on_delete=models.CASCADE,
        related_name="cpr_allocations",
        verbose_name=_("Liquidação"),
    )
    cpr = models.ForeignKey(
        CPR,
        on_delete=models.PROTECT,
        related_name="settlement_allocations",
        verbose_name=_("CPR"),
    )
    settled_kg = models.PositiveBigIntegerField(_("Volume baixado (kg)"))

    class Meta:
        verbose_name = _("baixa de CPR na liquidação")
        verbose_name_plural = _("baixas de CPRs nas liquidações")
        constraints = [
            models.UniqueConstraint(
                fields=("settlement", "cpr"),
                name="uniq_settlement_cpr",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if not self.settled_kg or self.settled_kg <= 0:
            raise ValidationError({"settled_kg": _("O volume baixado deve ser positivo.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)


class OwnUnitOrderDelivery(TimestampedModel):
    """Links a physical Receipt at an own Unit to a BarterOrder."""

    barter_order = models.ForeignKey(
        BarterOrder,
        on_delete=models.PROTECT,
        related_name="own_unit_deliveries",
        verbose_name=_("Pedido em barter"),
    )
    receipt = models.ForeignKey(
        Receipt,
        on_delete=models.PROTECT,
        related_name="barter_deliveries",
        verbose_name=_("Recebimento"),
    )
    allocated_kg = models.PositiveBigIntegerField(_("Volume alocado (kg)"))
    physical_applied = models.BooleanField(
        _("Entrega física aplicada"), default=False, editable=False
    )
    financial_settled = models.BooleanField(
        _("Liquidação por SJC aplicada"), default=False, editable=False
    )

    class Meta:
        ordering = ("-created_at", "-pk")
        verbose_name = _("entrega em armazém próprio")
        verbose_name_plural = _("entregas em armazém próprio")
        constraints = [
            models.UniqueConstraint(
                fields=("barter_order", "receipt"),
                name="uniq_own_unit_order_receipt",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if not self.allocated_kg or self.allocated_kg <= 0:
            raise ValidationError({"allocated_kg": _("O volume alocado deve ser positivo.")})
        if self.barter_order_id and self.receipt_id:
            if self.barter_order.delivery_mode != BarterOrder.DeliveryMode.OWN_UNIT:
                raise ValidationError(
                    _("Apenas pedidos na modalidade armazém próprio aceitam vínculo com recebimento.")
                )
            if self.receipt.company_id != self.barter_order.company_id:
                raise ValidationError(_("Recebimento e pedido devem pertencer à mesma empresa."))
            if self.receipt.participant_id != self.barter_order.participant_id:
                raise ValidationError(_("Recebimento e pedido devem pertencer ao mesmo produtor."))
            if self.receipt.unit_id != self.barter_order.delivery_unit_id:
                raise ValidationError(
                    {"receipt": _("O recebimento deve ser na mesma unidade de entrega do pedido.")}
                )
            if not self.receipt.unit.is_warehouse:
                raise ValidationError(
                    {"receipt": _("A unidade do recebimento deve estar configurada como armazém próprio.")}
                )
            if self.receipt.crop_year != self.barter_order.crop_year:
                raise ValidationError(
                    {"receipt": _("O recebimento deve pertencer à mesma safra do pedido.")}
                )
            ticket = getattr(self.receipt, "weighing_ticket", None)
            if ticket is not None:
                other_allocated = (
                    OwnUnitOrderDelivery.objects.filter(receipt_id=self.receipt_id)
                    .exclude(pk=self.pk)
                    .aggregate(total=models.Sum("allocated_kg"))["total"]
                    or 0
                )
                if other_allocated + self.allocated_kg > ticket.net_weight_kg:
                    raise ValidationError(
                        {
                            "allocated_kg": _(
                                "A soma alocada nos pedidos não pode exceder o peso líquido do romaneio."
                            )
                        }
                    )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.barter_order.order_number} <- Recebimento #{self.receipt_id} ({self.allocated_kg} kg)"
