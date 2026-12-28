"""Local receipt, weighing, invoice and private-document records."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from decimal import Decimal
from typing import Any, NoReturn
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.db import DEFAULT_DB_ALIAS, models, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from web3 import Web3

from blockchain.models import (
    BlockchainTransaction,
    ContractInstance,
    Network,
    NonDeletableModel,
    RECEIPT_COMPLETE_OPERATION_TYPE,
)
from companies.models import Company, Unit
from participants.models import Participant
from utils.identifiers import (
    is_valid_bytes32_hash,
    is_valid_wallet_address,
    normalize_bytes32_hash,
    normalize_wallet_address,
)
from utils.ownership import ResponsibleOwnershipMixin

from .services.documents import (
    ZERO_BYTES32,
    crop_year_to_bytes32,
    read_valid_receipt_pdf,
    receipt_pdf_hash,
)


class TimestampedModel(models.Model):
    """Provide consistent creation and update timestamps to receipt records."""

    # Time when this record was first inserted into the database.
    created_at = models.DateTimeField("Criado em", auto_now_add=True)
    # Time when this record was most recently saved.
    updated_at = models.DateTimeField("Atualizado em", auto_now=True)

    class Meta:
        abstract = True


logger = logging.getLogger(__name__)

RECEIPT_CALL_CANCELLED_ERROR = "Envio cancelado antes de abrir a carteira."


def _delete_private_file_after_commit(file_name: str) -> None:
    """Remove a private receipt file without undoing a committed database delete."""

    try:
        default_storage.delete(file_name)
    except Exception:
        logger.exception("Could not remove a private receipt file after commit.")


def _lock_deletable_draft(*, receipt_id: int, using: str) -> Receipt:
    """Lock and validate a draft parent before changing its local record set."""

    receipt = (
        Receipt.objects.using(using)
        .select_for_update()
        .filter(pk=receipt_id)
        .first()
    )
    if receipt is None:
        raise ValidationError("O rascunho não foi encontrado.")
    if receipt.status != Receipt.Status.DRAFT:
        raise ValidationError("Somente um rascunho pode ser alterado ou excluído.")
    if ReceiptBlockchainOperation.objects.using(using).filter(receipt_id=receipt_id).exists():
        raise ValidationError("Um recebimento com histórico blockchain não pode ser alterado ou excluído.")
    return receipt


class GuardedDeleteQuerySet(models.QuerySet):
    """Route bulk deletion through per-record draft lifecycle validation."""

    def delete(self) -> tuple[int, dict[str, int]]:
        """Delete records individually so bulk ORM calls cannot bypass draft rules."""

        total_deleted = 0
        deleted_by_model: dict[str, int] = {}
        with transaction.atomic(using=self.db):
            for instance in self.order_by("pk"):
                deleted, details = instance.delete()
                total_deleted += deleted
                for model_label, count in details.items():
                    deleted_by_model[model_label] = deleted_by_model.get(model_label, 0) + count
        return total_deleted, deleted_by_model


GuardedDeleteManager = models.Manager.from_queryset(GuardedDeleteQuerySet)


def receipt_document_upload_path(instance: ReceiptDocument, filename: str) -> str:
    """Store PDFs under random names inside the configured private media root."""

    return (
        f"receipts/company_{instance.receipt.company_id}/"
        f"receipt_{instance.receipt_id}/{uuid4().hex}.pdf"
    )


class Receipt(ResponsibleOwnershipMixin, TimestampedModel):
    """A locally recorded soybean load awaiting the later blockchain workflow."""

    class Status(models.TextChoices):
        DRAFT = "draft", _("Rascunho")
        READY_FOR_BLOCKCHAIN = "ready_for_blockchain", _("Aguardando confirmação")
        BLOCKCHAIN_IN_PROGRESS = "blockchain_in_progress", _("Envio à blockchain em andamento")
        CONFIRMED = "confirmed", _("Confirmado")
        BLOCKCHAIN_CONFIRMED = "blockchain_confirmed", _("Confirmado")
        NEEDS_REVIEW = "needs_review", _("Precisa de conferência")
        CANCELLED = "cancelled", _("Cancelado")

    # Company that owns and scopes this receipt.
    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="receipts",
        verbose_name="Empresa",
    )
    # Registered participant who delivered the load.
    participant = models.ForeignKey(
        Participant,
        on_delete=models.PROTECT,
        related_name="receipts",
        verbose_name="Participante",
    )
    # Receiving facility where the load was delivered.
    unit = models.ForeignKey(
        Unit,
        on_delete=models.PROTECT,
        related_name="receipts",
        verbose_name="Unidade",
    )
    # Human-readable crop year associated with the delivered load.
    crop_year = models.CharField("Safra", max_length=32)
    # Crop year encoded as bytes32 for the contract call.
    crop_year_bytes32 = models.CharField(
        "Safra codificada para bytes32",
        max_length=66,
        editable=False,
    )
    # Current local lifecycle state of the receipt.
    status = models.CharField(
        "Situação",
        max_length=32,
        choices=Status.choices,
        default=Status.READY_FOR_BLOCKCHAIN,
    )
    # User who created the local receipt record.
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_receipts",
        verbose_name="Criado por",
    )
    # Current portfolio owner for OWN_RECORDS visibility; defaults from created_by
    # while leaving created_by immutable for audit.
    responsible_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="responsible_receipts",
        verbose_name="Responsável",
    )
    objects = GuardedDeleteManager()

    class Meta:
        ordering = ("-created_at", "-pk")
        verbose_name = "recebimento"
        verbose_name_plural = "recebimentos"
        indexes = [
            models.Index(
                fields=("company", "status", "created_at"),
                name="receipt_company_state_idx",
            ),
            models.Index(fields=("unit", "created_at"), name="receipt_unit_date_idx"),
            models.Index(
                fields=("company", "responsible_user"),
                name="receipt_company_resp_idx",
            ),
        ]

    def clean(self) -> None:
        """Validate company ownership and derive the deterministic crop-year word."""

        super().clean()
        self.crop_year = (self.crop_year or "").strip()
        if self.company_id and self.participant_id:
            if self.participant.company_id != self.company_id:
                raise ValidationError({"participant": "O participante precisa pertencer à empresa."})
        if self.company_id and self.unit_id:
            if self.unit.company_id != self.company_id:
                raise ValidationError({"unit": "A unidade precisa pertencer à empresa."})
        self.crop_year_bytes32 = crop_year_to_bytes32(self.crop_year)
        if self.status not in self.Status.values:
            raise ValidationError({"status": "A situação do recebimento é inválida."})

        if self.pk:
            previous = type(self).objects.only(
                "company_id",
                "participant_id",
                "unit_id",
                "crop_year",
                "status",
            ).get(pk=self.pk)
            previous_status = previous.status
            if ReceiptBlockchainOperation.objects.filter(receipt_id=self.pk).exists():
                immutable_fields = (
                    "company_id",
                    "participant_id",
                    "unit_id",
                    "crop_year",
                )
                if any(getattr(previous, field) != getattr(self, field) for field in immutable_fields):
                    raise ValidationError(
                        "Os dados de identificação de um recebimento com histórico blockchain são imutáveis."
                    )
            allowed_transitions = {
                (self.Status.DRAFT, self.Status.BLOCKCHAIN_IN_PROGRESS),
                (self.Status.DRAFT, self.Status.NEEDS_REVIEW),
                (self.Status.READY_FOR_BLOCKCHAIN, self.Status.CONFIRMED),
                (self.Status.READY_FOR_BLOCKCHAIN, self.Status.CANCELLED),
                (self.Status.READY_FOR_BLOCKCHAIN, self.Status.BLOCKCHAIN_IN_PROGRESS),
                (self.Status.CONFIRMED, self.Status.NEEDS_REVIEW),
                (self.Status.BLOCKCHAIN_IN_PROGRESS, self.Status.BLOCKCHAIN_CONFIRMED),
                (self.Status.BLOCKCHAIN_IN_PROGRESS, self.Status.NEEDS_REVIEW),
                (self.Status.BLOCKCHAIN_CONFIRMED, self.Status.NEEDS_REVIEW),
            }
            if previous_status != self.status and (
                previous_status,
                self.status,
            ) not in allowed_transitions:
                raise ValidationError("A situação do recebimento não pode voltar a uma etapa anterior.")
            if self.status == self.Status.CANCELLED and ReceiptBlockchainOperation.objects.filter(
                receipt_id=self.pk
            ).exists():
                raise ValidationError(
                    _("Um recebimento com operação blockchain não pode ser cancelado.")
                )

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Recalculate the encoded crop year on every persistence path."""

        self.crop_year_bytes32 = crop_year_to_bytes32(self.crop_year)
        self.full_clean()
        super().save(*args, **kwargs)

    @property
    def is_confirmed(self) -> bool:
        """Return whether this receipt has been confirmed off-chain or on-chain."""

        return self.status in (self.Status.CONFIRMED, self.Status.BLOCKCHAIN_CONFIRMED)

    def can_edit_before_blockchain(self) -> bool:
        """Allow changes to a saved receipt until it is confirmed or dispatched."""

        return self.status == self.Status.READY_FOR_BLOCKCHAIN and not hasattr(
            self, "blockchain_operation"
        )

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        """Allow removal only for an unsent draft with no blockchain history."""

        using = kwargs.get("using") or self._state.db or DEFAULT_DB_ALIAS
        if self.pk is None:
            raise ValidationError("Um recebimento ainda não salvo não pode ser excluído.")
        with transaction.atomic(using=using):
            _lock_deletable_draft(receipt_id=self.pk, using=using)
            return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return f"Recebimento #{self.pk} — {self.participant.name} — {self.unit.name}"


class ReceiptDocument(TimestampedModel):
    """A private PDF attached to a receipt and frozen once a blockchain operation exists."""

    class Kind(models.TextChoices):
        WEIGHING_TICKET = "weighing_ticket", _("Romaneio")
        CLASSIFICATION_REPORT = "classification_report", _("Laudo de classificação")
        TAX_INVOICE = "tax_invoice", _("Nota fiscal")

    # Receipt this private document belongs to.
    receipt = models.ForeignKey(
        Receipt,
        on_delete=models.PROTECT,
        related_name="documents",
        verbose_name="Recebimento",
    )
    # Document role, such as weighing ticket, classification report, or invoice.
    kind = models.CharField("Tipo de documento", max_length=32, choices=Kind.choices)
    # Sanitized filename originally supplied by the uploader.
    original_filename = models.CharField("Nome original", max_length=255)
    # Private-storage reference to the uploaded PDF file.
    pdf_file = models.FileField("PDF", upload_to=receipt_document_upload_path, max_length=300)
    # Keccak-256 hash identifying the exact PDF bytes stored for this document.
    file_hash = models.CharField("Hash Keccak-256 do PDF", max_length=66, editable=False)
    # Size of the stored PDF in bytes.
    size_bytes = models.PositiveBigIntegerField("Tamanho em bytes", editable=False)
    # User who uploaded the document.
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="uploaded_receipt_documents",
        verbose_name="Enviado por",
    )
    objects = GuardedDeleteManager()

    class Meta:
        ordering = ("kind", "pk")
        verbose_name = "documento do recebimento"
        verbose_name_plural = "documentos do recebimento"
        constraints = [
            models.UniqueConstraint(
                fields=("receipt", "kind"),
                name="uniq_receipt_document_kind",
            ),
        ]

    def clean(self) -> None:
        """Validate the PDF and derive its exact content hash and byte size."""

        super().clean()
        self.original_filename = Path(
            (self.original_filename or "").replace("\\", "/")
        ).name.strip()[:255]
        if not self.original_filename:
            raise ValidationError({"original_filename": "O nome do documento não pode ficar vazio."})
        if not self.pdf_file:
            raise ValidationError({"pdf_file": "Envie o documento em PDF."})

        pdf_bytes = read_valid_receipt_pdf(self.pdf_file.file)
        calculated_hash = receipt_pdf_hash(pdf_bytes)
        if self.file_hash and normalize_bytes32_hash(self.file_hash) != calculated_hash:
            raise ValidationError({"file_hash": "A hash não corresponde aos bytes armazenados."})
        self.file_hash = calculated_hash
        self.size_bytes = len(pdf_bytes)

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Validate document identity and prohibit replacing an uploaded file."""

        if self.pk:
            previous = type(self).objects.get(pk=self.pk)
            immutable_fields = (
                "receipt_id",
                "kind",
                "original_filename",
                "file_hash",
                "size_bytes",
                "uploaded_by_id",
            )
            if any(getattr(previous, field) != getattr(self, field) for field in immutable_fields):
                raise ValidationError("Documentos do recebimento são imutáveis após o envio.")
            if previous.pdf_file.name != self.pdf_file.name:
                raise ValidationError("O PDF do recebimento não pode ser substituído.")
        self.full_clean()
        super().save(*args, **kwargs)

    def replace_pdf_before_blockchain(self) -> None:
        """Write a replacement PDF under the receipt lock and clean up the old file on commit."""

        using = self._state.db or DEFAULT_DB_ALIAS
        with transaction.atomic(using=using):
            receipt = Receipt.objects.using(using).select_for_update().get(pk=self.receipt_id)
            if not receipt.can_edit_before_blockchain():
                raise ValidationError(_("Este recebimento não está mais disponível para edição."))
            previous = type(self).objects.using(using).get(
                pk=self.pk, receipt_id=self.receipt_id, kind=self.kind
            )
            self.full_clean()
            super().save(using=using)
            old_name = previous.pdf_file.name
            if old_name and old_name != self.pdf_file.name:
                transaction.on_commit(
                    lambda: _delete_private_file_after_commit(old_name),
                    using=using,
                )

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        """Allow draft document cleanup while retaining files used by a chain action."""

        using = kwargs.get("using") or self._state.db or DEFAULT_DB_ALIAS
        if self.pk is None:
            raise ValidationError("Um documento ainda não salvo não pode ser excluído.")
        with transaction.atomic(using=using):
            _lock_deletable_draft(receipt_id=self.receipt_id, using=using)
            stored_name = self.pdf_file.name
            result = super().delete(*args, **kwargs)
            if stored_name:
                transaction.on_commit(
                    lambda: _delete_private_file_after_commit(stored_name),
                    using=using,
                )
            return result

    def __str__(self) -> str:
        return f"{self.get_kind_display()} — recebimento #{self.receipt_id}"


class WeighingTicket(TimestampedModel):
    """Store the weighing and classification values used by contract calldata."""

    # Receipt whose weighing and classification values are recorded here.
    receipt = models.OneToOneField(
        Receipt,
        on_delete=models.PROTECT,
        related_name="weighing_ticket",
        verbose_name="Recebimento",
    )
    # Total loaded vehicle weight before subtracting the tare.
    gross_weight_kg = models.PositiveBigIntegerField("Peso bruto (kg)")
    # Empty vehicle weight, subtracted from the gross weight.
    tare_weight_kg = models.PositiveBigIntegerField("Tara (kg)")
    # Final net weight after tare and all deductions; calculated on save.
    net_weight_kg = models.PositiveBigIntegerField("Peso líquido (kg)", editable=False)
    # Moisture percentage stored in basis points (100 = 1%).
    moisture_bps = models.PositiveSmallIntegerField("Umidade (centésimos de %)")
    # Impurities percentage stored in basis points (100 = 1%).
    impurities_bps = models.PositiveSmallIntegerField("Impurezas (centésimos de %)")
    # Damaged-grain percentage stored in basis points (100 = 1%).
    damaged_grain_bps = models.PositiveSmallIntegerField("Grãos avariados (centésimos de %)")
    # Kilograms deducted because of excess moisture.
    moisture_deduction_kg = models.PositiveBigIntegerField("Desconto de umidade (kg)")
    # Kilograms deducted because of impurities.
    impurities_deduction_kg = models.PositiveBigIntegerField("Desconto de impurezas (kg)")
    # Kilograms deducted because of damaged grains.
    damaged_grain_deduction_kg = models.PositiveBigIntegerField("Desconto de avariados (kg)")
    # Additional kilograms deducted for reasons outside the named categories.
    other_deductions_kg = models.PositiveBigIntegerField("Outros descontos (kg)", default=0)
    # Keccak-256 hash of the weighing-ticket PDF associated with the receipt.
    weighing_ticket_hash = models.CharField("Hash do romaneio", max_length=66, editable=False)
    # Keccak-256 hash of the classification report, or zero bytes32 when absent.
    report_hash = models.CharField(
        "Hash do laudo",
        max_length=66,
        default=ZERO_BYTES32,
        blank=True,
        editable=False,
    )
    # Date and time when the load was weighed.
    weighed_at = models.DateTimeField("Pesado em")

    class Meta:
        ordering = ("-weighed_at", "-pk")
        verbose_name = "romaneio de pesagem"
        verbose_name_plural = "romaneios de pesagem"

    objects = GuardedDeleteManager()

    @property
    def total_deductions_kg(self) -> int:
        """Return all deductions in kilograms using the contract's integer units."""

        return (
            self.moisture_deduction_kg
            + self.impurities_deduction_kg
            + self.damaged_grain_deduction_kg
            + self.other_deductions_kg
        )

    @property
    def moisture_percent(self) -> Decimal:
        """Return stored hundredths-of-percent as a display-ready Decimal."""

        return Decimal(self.moisture_bps) / 100

    @property
    def impurities_percent(self) -> Decimal:
        """Return stored impurities basis points as a percentage."""

        return Decimal(self.impurities_bps) / 100

    @property
    def damaged_grain_percent(self) -> Decimal:
        """Return stored damaged-grain basis points as a percentage."""

        return Decimal(self.damaged_grain_bps) / 100

    def clean(self) -> None:
        """Enforce contract-compatible weights, basis points, hashes and dates."""

        super().clean()
        if self.gross_weight_kg <= self.tare_weight_kg:
            raise ValidationError({"gross_weight_kg": "O peso bruto precisa ser maior que a tara."})
        if self.gross_weight_kg - self.tare_weight_kg <= self.total_deductions_kg:
            raise ValidationError("Os descontos precisam ser menores que o peso bruto líquido da tara.")
        for field_name in ("moisture_bps", "impurities_bps", "damaged_grain_bps"):
            value = getattr(self, field_name)
            if value > 10_000:
                raise ValidationError({field_name: "O percentual deve ficar entre 0% e 100%."})
        if self.weighed_at and self.weighed_at > timezone.now():
            raise ValidationError({"weighed_at": "A pesagem não pode estar no futuro."})

        self.net_weight_kg = self.gross_weight_kg - self.tare_weight_kg - self.total_deductions_kg
        ticket_document = self.receipt.documents.filter(
            kind=ReceiptDocument.Kind.WEIGHING_TICKET
        ).first()
        if ticket_document is None:
            raise ValidationError("O PDF do romaneio é obrigatório.")
        self.weighing_ticket_hash = normalize_bytes32_hash(ticket_document.file_hash)

        report_document = self.receipt.documents.filter(
            kind=ReceiptDocument.Kind.CLASSIFICATION_REPORT
        ).first()
        self.report_hash = (
            normalize_bytes32_hash(report_document.file_hash) if report_document else ZERO_BYTES32
        )
        if not is_valid_bytes32_hash(self.weighing_ticket_hash) or not is_valid_bytes32_hash(
            self.report_hash
        ):
            raise ValidationError("Hashes dos documentos precisam ter 32 bytes.")
        if self.pk and ReceiptBlockchainOperation.objects.filter(
            receipt_id=self.receipt_id
        ).exists():
            previous = type(self).objects.get(pk=self.pk)
            immutable_fields = (
                "receipt_id",
                "gross_weight_kg",
                "tare_weight_kg",
                "net_weight_kg",
                "moisture_bps",
                "impurities_bps",
                "damaged_grain_bps",
                "moisture_deduction_kg",
                "impurities_deduction_kg",
                "damaged_grain_deduction_kg",
                "other_deductions_kg",
                "weighing_ticket_hash",
                "report_hash",
                "weighed_at",
            )
            if any(getattr(previous, field) != getattr(self, field) for field in immutable_fields):
                raise ValidationError(
                    "A pesagem de um recebimento com histórico blockchain é imutável."
                )

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Recompute derived weight and hashes before each database write."""

        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        """Allow removal only while the parent is an unsent draft."""

        using = kwargs.get("using") or self._state.db or DEFAULT_DB_ALIAS
        if self.pk is None:
            raise ValidationError("Uma pesagem ainda não salva não pode ser apagada.")
        with transaction.atomic(using=using):
            _lock_deletable_draft(receipt_id=self.receipt_id, using=using)
            return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return f"Romaneio — recebimento #{self.receipt_id}"


class TaxInvoice(TimestampedModel):
    """Store the NF-e access key and document reference for a receipt.

    The contract's invoice hash is derived from the 44-digit access key, not
    from the PDF bytes. The associated ``ReceiptDocument.file_hash`` separately
    identifies the exact PDF saved in private storage.
    """

    # Receipt this tax invoice documents.
    receipt = models.OneToOneField(
        Receipt,
        on_delete=models.PROTECT,
        related_name="tax_invoice",
        verbose_name="Recebimento",
    )
    # Brazilian NF-e access key, consisting of 44 digits.
    access_key = models.CharField("Chave de acesso da NF-e", max_length=44)
    # Keccak-256 hash of the access key stored for the contract call.
    access_key_hash = models.CharField(
        "Hash Keccak-256 da chave de acesso",
        max_length=66,
        editable=False,
    )
    # Private PDF document record associated with this invoice.
    document = models.OneToOneField(
        ReceiptDocument,
        on_delete=models.PROTECT,
        related_name="tax_invoice",
        verbose_name="PDF da nota fiscal",
    )

    class Meta:
        verbose_name = "nota fiscal do recebimento"
        verbose_name_plural = "notas fiscais dos recebimentos"

    objects = GuardedDeleteManager()

    def clean(self) -> None:
        """Validate the Brazilian 44-digit access key and matching private PDF."""

        super().clean()
        self.access_key = (self.access_key or "").strip()
        if not re.fullmatch(r"[0-9]{44}", self.access_key, flags=re.ASCII):
            raise ValidationError({"access_key": "A chave de acesso da NF-e deve ter 44 dígitos."})
        if self.document_id:
            if (
                self.document.receipt_id != self.receipt_id
                or self.document.kind != ReceiptDocument.Kind.TAX_INVOICE
            ):
                raise ValidationError("O PDF da nota precisa pertencer a este recebimento.")
        self.access_key_hash = Web3.to_hex(Web3.keccak(text=self.access_key)).lower()
        if self.pk and ReceiptBlockchainOperation.objects.filter(
            receipt_id=self.receipt_id
        ).exists():
            previous = type(self).objects.get(pk=self.pk)
            immutable_fields = (
                "receipt_id",
                "access_key",
                "access_key_hash",
                "document_id",
            )
            if any(getattr(previous, field) != getattr(self, field) for field in immutable_fields):
                raise ValidationError(
                    "A nota fiscal de um recebimento com histórico blockchain é imutável."
                )

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Keep the on-chain key hash derived from the exact normalized key."""

        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        """Allow removal only while the parent is an unsent draft."""

        using = kwargs.get("using") or self._state.db or DEFAULT_DB_ALIAS
        if self.pk is None:
            raise ValidationError("Uma nota ainda não salva não pode ser apagada.")
        with transaction.atomic(using=using):
            _lock_deletable_draft(receipt_id=self.receipt_id, using=using)
            return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return f"NF-e do recebimento #{self.receipt_id}"


class ReceiptBlockchainOperation(NonDeletableModel):
    """Pin a receipt to one network, deployment, sender and confirmed deposit."""

    class Status(models.TextChoices):
        IN_PROGRESS = "in_progress", _("Em andamento")
        CONFIRMED = "confirmed", _("Confirmado na blockchain")
        NEEDS_REVIEW = "needs_review", _("Precisa de conferência")

    # Receipt whose blockchain lifecycle is tracked by this operation.
    receipt = models.OneToOneField(
        Receipt,
        on_delete=models.PROTECT,
        related_name="blockchain_operation",
        verbose_name="Recebimento",
    )
    # Blockchain network permanently selected for this receipt operation.
    network = models.ForeignKey(
        Network,
        on_delete=models.PROTECT,
        related_name="receipt_operations",
        verbose_name="Rede",
    )
    # SojaCoin contract deployment used to register the receipt.
    soja_coin = models.ForeignKey(
        ContractInstance,
        on_delete=models.PROTECT,
        related_name="receipt_operations",
        verbose_name="SojaCoin",
    )
    # UnitRegistry deployment used to validate the receiving unit.
    unit_registry = models.ForeignKey(
        ContractInstance,
        on_delete=models.PROTECT,
        related_name="unit_receipt_operations",
        verbose_name="UnitRegistry",
    )
    # User who initiated the blockchain operation.
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="started_receipt_blockchain_operations",
        verbose_name="Iniciado por",
    )
    # These values are snapshots: retries must keep the original on-chain intent.
    # Receiving wallet address expected to submit the contract transaction.
    sender_address = models.CharField("Carteira que enviou o registro", max_length=42)
    # Participant wallet address captured when the operation was prepared.
    participant_address = models.CharField("Carteira do participante", max_length=42)
    # Hash of the participant terms authorizing receipt registration.
    participant_terms_hash = models.CharField("Hash dos termos aceitos", max_length=66)
    # Participant's unit identifier as registered in the blockchain registry.
    unit_chain_id = models.PositiveBigIntegerField("ID da unidade na rede")
    # Contract-encoded crop year captured for this operation.
    crop_year_bytes32 = models.CharField("Safra codificada", max_length=66)
    # Deposit identifier assigned by the contract after confirmation.
    deposit_id = models.PositiveBigIntegerField(
        "ID do recebimento na rede",
        null=True,
        blank=True,
    )
    # Current state of the receipt's blockchain operation.
    status = models.CharField(
        "Situação",
        max_length=16,
        choices=Status.choices,
        default=Status.IN_PROGRESS,
    )
    # Time the application verified the operation as confirmed on-chain.
    confirmed_at = models.DateTimeField("Confirmado em", null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        verbose_name = "operação blockchain do recebimento"
        verbose_name_plural = "operações blockchain dos recebimentos"
        constraints = [
            models.UniqueConstraint(
                fields=("network", "soja_coin", "deposit_id"),
                condition=Q(deposit_id__isnull=False),
                name="uniq_receipt_chain_deposit",
            ),
        ]

    def clean(self) -> None:
        """Validate all deployment references and canonical public identifiers."""

        super().clean()
        self.sender_address = normalize_wallet_address(self.sender_address)
        self.participant_address = normalize_wallet_address(self.participant_address)
        self.participant_terms_hash = normalize_bytes32_hash(self.participant_terms_hash)
        self.crop_year_bytes32 = normalize_bytes32_hash(self.crop_year_bytes32)

        if not is_valid_wallet_address(self.sender_address):
            raise ValidationError({"sender_address": "Informe uma carteira EVM válida."})
        if not is_valid_wallet_address(self.participant_address):
            raise ValidationError({"participant_address": "A carteira do participante é inválida."})
        for field_name in ("participant_terms_hash", "crop_year_bytes32"):
            if not is_valid_bytes32_hash(getattr(self, field_name)):
                raise ValidationError({field_name: "Informe uma hash bytes32 válida."})
        if self.unit_chain_id < 1:
            raise ValidationError({"unit_chain_id": "A unidade precisa ter ID confirmado na rede."})

        if self._state.adding and self.receipt_id:
            if self.receipt.participant.wallet_address_normalized != self.participant_address:
                raise ValidationError("A carteira precisa corresponder ao participante do recebimento.")
            if self.receipt.unit.chain_unit_id != self.unit_chain_id:
                raise ValidationError("O ID informado não corresponde à unidade registrada na blockchain.")
            if self.receipt.crop_year_bytes32 != self.crop_year_bytes32:
                raise ValidationError("A safra codificada precisa corresponder ao recebimento local.")
        if self.network_id and self.soja_coin_id and self.unit_registry_id:
            if (
                self.soja_coin.company_id != self.receipt.company_id
                or self.unit_registry.company_id != self.receipt.company_id
                or self.soja_coin.network_id != self.network_id
                or self.unit_registry.network_id != self.network_id
                or self.network_id != self.soja_coin.network_id
                or self.soja_coin.kind != ContractInstance.Kind.SOJA_COIN
                or self.unit_registry.kind != ContractInstance.Kind.UNIT_REGISTRY
            ):
                raise ValidationError("A operação deve usar os contratos da empresa e da rede escolhidas.")

        if self.status == self.Status.CONFIRMED:
            if self.deposit_id is None or self.confirmed_at is None:
                raise ValidationError("A operação confirmada precisa de ID e data de confirmação.")

        if self.pk:
            previous = type(self).objects.get(pk=self.pk)
            immutable_fields = (
                "receipt_id",
                "network_id",
                "soja_coin_id",
                "unit_registry_id",
                "started_by_id",
                "sender_address",
                "participant_address",
                "participant_terms_hash",
                "unit_chain_id",
                "crop_year_bytes32",
            )
            if any(getattr(previous, field) != getattr(self, field) for field in immutable_fields):
                raise ValidationError("O contexto de uma operação blockchain não pode ser alterado.")
            if previous.deposit_id is not None and previous.deposit_id != self.deposit_id:
                raise ValidationError("O ID confirmado do recebimento não pode ser substituído.")
            if previous.status == self.Status.CONFIRMED and self.status != self.Status.NEEDS_REVIEW:
                raise ValidationError("Uma operação confirmada não pode voltar ao andamento.")

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Normalize snapshots and validate the operation before persisting."""

        self.sender_address = normalize_wallet_address(self.sender_address)
        self.participant_address = normalize_wallet_address(self.participant_address)
        self.participant_terms_hash = normalize_bytes32_hash(self.participant_terms_hash)
        self.crop_year_bytes32 = normalize_bytes32_hash(self.crop_year_bytes32)
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Preserve the chain binding and its transaction evidence."""

        raise ValidationError("Operações blockchain de recebimentos não podem ser apagadas.")

    def __str__(self) -> str:
        return f"Recebimento #{self.receipt_id} — {self.get_status_display()}"


class ReceiptBlockchainAttempt(NonDeletableModel):
    """Keep an immutable calldata snapshot for atomic receipt registration."""

    # Parent blockchain operation this submission attempt belongs to.
    operation = models.ForeignKey(
        ReceiptBlockchainOperation,
        on_delete=models.PROTECT,
        related_name="attempts",
        verbose_name="Operação blockchain",
    )
    # Shared blockchain transaction record for this specific attempt.
    transaction = models.OneToOneField(
        BlockchainTransaction,
        on_delete=models.PROTECT,
        related_name="receipt_chain_attempt",
        verbose_name="Transação blockchain",
    )
    # User who prepared this transaction attempt.
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requested_receipt_blockchain_attempts",
        verbose_name="Preparada por",
    )
    # Wallet address expected to sign and submit this attempt.
    sender_address = models.CharField("Carteira que enviou a transação", max_length=42)
    # ABI-encoded contract call saved before the wallet is opened.
    prepared_data = models.TextField("Calldata preparada")
    # JSON snapshot of expected contract arguments, used to verify the submitted call.
    expected_arguments = models.JSONField("Argumentos preparados")
    # Whether this attempt remains active and eligible for continuation.
    is_open = models.BooleanField("Tentativa aberta", default=True)
    # Time the application recorded just before requesting wallet submission.
    submission_started_at = models.DateTimeField("Envio iniciado em", null=True, blank=True)

    class Meta:
        ordering = ("created_at", "pk")
        verbose_name = "tentativa blockchain do recebimento"
        verbose_name_plural = "tentativas blockchain do recebimento"
        constraints = [
            models.UniqueConstraint(
                fields=("operation",),
                condition=Q(is_open=True),
                name="uniq_open_atomic_receipt_attempt",
            ),
        ]

    def clean(self) -> None:
        """Enforce matching company, network, deployment, and transaction sender."""

        super().clean()
        self.sender_address = normalize_wallet_address(self.sender_address)
        self.prepared_data = (self.prepared_data or "").strip().lower()
        if not is_valid_wallet_address(self.sender_address):
            raise ValidationError({"sender_address": "Informe uma carteira EVM válida."})
        if not re.fullmatch(r"0x(?:[0-9a-f]{2})+", self.prepared_data):
            raise ValidationError({"prepared_data": "O calldata preparado é inválido."})
        if not isinstance(self.expected_arguments, dict):
            raise ValidationError({"expected_arguments": "Os argumentos preparados são inválidos."})

        if self.operation_id and self.transaction_id:
            operation = self.operation
            record = self.transaction
            if (
                record.operation_type != RECEIPT_COMPLETE_OPERATION_TYPE
                or record.company_id != operation.receipt.company_id
                or record.network_id != operation.network_id
                or record.contract_id != operation.soja_coin_id
                or record.sender_address != self.sender_address
            ):
                raise ValidationError("A tentativa deve usar o contrato, rede e carteira da operação.")
            if self.sender_address != operation.sender_address:
                raise ValidationError("A carteira deve corresponder à operação salva.")
            cancelled_before_submission = (
                record.status == BlockchainTransaction.Status.FAILED
                and record.error_message == RECEIPT_CALL_CANCELLED_ERROR
            )
            if (
                self.submission_started_at is None
                and record.status != BlockchainTransaction.Status.PREPARED
                and not cancelled_before_submission
            ):
                raise ValidationError("Uma transação enviada precisa ter horário de início salvo.")
            if record.status in {
                BlockchainTransaction.Status.CONFIRMED,
                BlockchainTransaction.Status.FAILED,
                BlockchainTransaction.Status.REORGED,
            } and self.is_open:
                raise ValidationError("Uma tentativa encerrada não pode continuar aberta.")

        if self.pk:
            previous = type(self).objects.get(pk=self.pk)
            immutable_fields = (
                "operation_id",
                "transaction_id",
                "requested_by_id",
                "sender_address",
                "prepared_data",
                "expected_arguments",
            )
            if any(getattr(previous, field) != getattr(self, field) for field in immutable_fields):
                raise ValidationError("Os dados preparados de uma tentativa não podem ser alterados.")
            if previous.submission_started_at and previous.submission_started_at != self.submission_started_at:
                raise ValidationError("O início do envio não pode ser alterado.")
            if not previous.is_open and self.is_open:
                raise ValidationError("Uma tentativa encerrada não pode ser reaberta.")

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Normalize calldata and validate the immutable transaction snapshot."""

        self.sender_address = normalize_wallet_address(self.sender_address)
        self.prepared_data = (self.prepared_data or "").strip().lower()
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Preserve each submitted or rejected call for audit and recovery."""

        raise ValidationError("Tentativas blockchain de recebimentos não podem ser apagadas.")

    @property
    def status(self) -> str:
        """Expose the underlying transaction state without duplicating it."""

        return self.transaction.status

    def __str__(self) -> str:
        return f"Registro completo — {self.transaction}"
