"""Persistence models for the unit audit workflow."""

from __future__ import annotations

import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from blockchain.models import (
    BlockchainTransaction,
    ContractInstance,
    NonDeletableModel,
    UNIT_AUDITOR_ASSIGNMENT_OPERATION_TYPE,
    UNIT_AUDIT_SUBMISSION_OPERATION_TYPE,
    UnitRegistrationAttempt,
)
from companies.models import CompanyMembership, Unit
from utils.identifiers import (
    is_valid_transaction_hash,
    is_valid_bytes32_hash,
    is_valid_wallet_address,
    normalize_transaction_hash,
    normalize_wallet_address,
)


class UnitAuditorAssignmentAttempt(NonDeletableModel):
    """Preserve one owner's request to assign an auditor to a registered unit.

    The selected member, verified wallet, original auditor and exact calldata
    are fixed before the browser opens its wallet. Later transaction state and
    block evidence remain on the protected ``BlockchainTransaction`` record.
    """

    unit = models.ForeignKey(
        Unit,
        on_delete=models.PROTECT,
        related_name="auditor_assignment_attempts",
        verbose_name=_("Unidade"),
    )
    registration_attempt = models.ForeignKey(
        UnitRegistrationAttempt,
        on_delete=models.PROTECT,
        related_name="auditor_assignment_attempts",
        verbose_name=_("Registro confirmado da unidade"),
    )
    membership = models.ForeignKey(
        CompanyMembership,
        on_delete=models.PROTECT,
        related_name="auditor_assignment_attempts",
        verbose_name=_("Auditor selecionado"),
    )
    user_wallet = models.ForeignKey(
        "accounts.UserWallet",
        on_delete=models.PROTECT,
        related_name="auditor_assignment_attempts",
        verbose_name=_("Carteira verificada"),
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requested_auditor_assignments",
        verbose_name=_("Administrador responsável"),
    )
    transaction = models.OneToOneField(
        BlockchainTransaction,
        on_delete=models.PROTECT,
        related_name="unit_auditor_assignment_attempt",
        verbose_name=_("Transação blockchain"),
    )
    chain_unit_id = models.PositiveBigIntegerField(_("ID da unidade na rede"))
    auditor_address = models.CharField(_("Carteira designada"), max_length=42)
    previous_auditor_address = models.CharField(
        _("Carteira anteriormente designada"),
        max_length=42,
        blank=True,
    )
    prepared_data = models.TextField(_("Dados preparados da chamada"))
    # Keep a hash returned by MetaMask even when the RPC has not indexed it yet.
    returned_transaction_hash = models.CharField(
        _("Hash retornada pela carteira"),
        max_length=66,
        blank=True,
    )
    is_open = models.BooleanField(_("Tentativa aberta"), default=True)
    submission_started_at = models.DateTimeField(
        _("Solicitação aberta na carteira em"), null=True, blank=True
    )
    needs_review = models.BooleanField(_("Precisa de conferência"), default=False)
    review_reason = models.CharField(_("Motivo da conferência"), max_length=500, blank=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        verbose_name = _("tentativa de designação de auditor")
        verbose_name_plural = _("tentativas de designação de auditor")
        constraints = [
            models.UniqueConstraint(
                fields=("registration_attempt",),
                condition=Q(is_open=True),
                name="uniq_open_unit_auditor_assignment",
            ),
        ]

    def clean(self) -> None:
        """Validate that the attempt retains one company, deployment and wallet."""

        super().clean()
        self.auditor_address = normalize_wallet_address(self.auditor_address)
        self.previous_auditor_address = normalize_wallet_address(
            self.previous_auditor_address
        )
        self.prepared_data = (self.prepared_data or "").strip().lower()
        self.returned_transaction_hash = normalize_transaction_hash(
            self.returned_transaction_hash
        )
        self.review_reason = (self.review_reason or "").strip()

        if not is_valid_wallet_address(self.auditor_address):
            raise ValidationError({"auditor_address": _("Informe uma carteira válida.")})

        if self.previous_auditor_address and not is_valid_wallet_address(
            self.previous_auditor_address
        ):
            raise ValidationError(
                {"previous_auditor_address": _("A carteira anterior é inválida.")}
            )

        if self.previous_auditor_address == self.auditor_address:
            raise ValidationError(_("A carteira selecionada já está designada."))

        if not re.fullmatch(r"0x(?:[0-9a-f]{2})+", self.prepared_data):
            raise ValidationError({"prepared_data": _("Os dados preparados são inválidos.")})

        if self.returned_transaction_hash and not is_valid_transaction_hash(
            self.returned_transaction_hash
        ):
            raise ValidationError(
                {"returned_transaction_hash": _("A hash retornada pela carteira é inválida.")}
            )
        if self.needs_review and not self.review_reason:
            raise ValidationError(
                {"review_reason": _("Informe por que esta tentativa precisa de conferência.")}
            )

        if self.unit_id and self.registration_attempt_id:
            if self.registration_attempt.unit_id != self.unit_id:
                raise ValidationError(_("O registro confirmado pertence a outra unidade."))

        if self.unit_id and self.membership_id:
            if self.membership.company_id != self.unit.company_id:
                raise ValidationError(_("O auditor e a unidade devem pertencer à mesma empresa."))

        if self.membership_id and self.user_wallet_id:
            if self.membership.user_id != self.user_wallet.user_id:
                raise ValidationError(_("A carteira não pertence ao auditor selecionado."))

            if self.user_wallet.wallet.address_normalized != self.auditor_address:
                raise ValidationError(_("A carteira difere do vínculo selecionado."))

        if self.transaction_id and self.registration_attempt_id:
            transaction_record = self.transaction
            registration_transaction = self.registration_attempt.transaction
            contract = transaction_record.contract if transaction_record.contract_id else None
            if (
                transaction_record.operation_type != UNIT_AUDITOR_ASSIGNMENT_OPERATION_TYPE
                or transaction_record.company_id != self.unit.company_id
                or transaction_record.network_id != registration_transaction.network_id
                or contract is None
                or contract.company_id != self.unit.company_id
                or contract.network_id != transaction_record.network_id
                or contract.kind != ContractInstance.Kind.UNIT_REGISTRY
                or contract_id_mismatch(contract, registration_transaction.contract)
            ):
                raise ValidationError(
                    _("A transação precisa usar o registro da unidade e a rede correspondentes.")
                )
            if self.chain_unit_id != self.unit.chain_unit_id:
                raise ValidationError(_("O ID da unidade na tentativa mudou."))

        if self.pk:
            previous = type(self).objects.get(pk=self.pk)
            immutable_fields = (
                previous.unit_id == self.unit_id,
                previous.registration_attempt_id == self.registration_attempt_id,
                previous.membership_id == self.membership_id,
                previous.user_wallet_id == self.user_wallet_id,
                previous.requested_by_id == self.requested_by_id,
                previous.transaction_id == self.transaction_id,
                previous.chain_unit_id == self.chain_unit_id,
                previous.auditor_address == self.auditor_address,
                previous.previous_auditor_address == self.previous_auditor_address,
                previous.prepared_data == self.prepared_data,
            )
            if not all(immutable_fields):
                raise ValidationError(_("Os dados preparados desta tentativa não podem mudar."))
            if previous.submission_started_at and (
                previous.submission_started_at != self.submission_started_at
            ):
                raise ValidationError(_("O início do envio não pode ser alterado."))
            if previous.returned_transaction_hash and (
                previous.returned_transaction_hash != self.returned_transaction_hash
            ):
                raise ValidationError(_("A hash retornada pela carteira não pode ser trocada."))
            if not previous.is_open and self.is_open:
                raise ValidationError(_("Uma tentativa encerrada não pode ser reaberta."))
            if previous.needs_review and not self.needs_review:
                raise ValidationError(_("Uma tentativa em conferência não pode ser reaberta."))

    def save(self, *args, **kwargs) -> None:
        """Normalize addresses and hashes before saving the attempt."""

        self.auditor_address = normalize_wallet_address(self.auditor_address)
        self.previous_auditor_address = normalize_wallet_address(
            self.previous_auditor_address
        )
        self.prepared_data = (self.prepared_data or "").strip().lower()
        self.returned_transaction_hash = normalize_transaction_hash(
            self.returned_transaction_hash
        )
        self.full_clean()
        super().save(*args, **kwargs)

    @property
    def status(self) -> str:
        """Expose the state owned by the corresponding transaction record."""

        return self.transaction.status


def audit_report_upload_path(instance: "UnitAuditReport", filename: str) -> str:
    """Place audit PDFs under the private media root with an opaque filename."""

    from uuid import uuid4

    return (
        f"audits/company_{instance.unit.company_id}/unit_{instance.unit_id}/"
        f"reports/{uuid4().hex}.pdf"
    )


def audit_attempt_upload_path(
    instance: "UnitAuditTransactionAttempt",
    filename: str,
) -> str:
    """Keep the exact PDF version used by a blockchain attempt immutable."""

    from uuid import uuid4

    return (
        f"audits/company_{instance.unit.company_id}/unit_{instance.unit_id}/"
        f"attempts/{uuid4().hex}.pdf"
    )


class UnitAuditReport(NonDeletableModel):
    """Store a unit's editable audit draft and its eventual chain confirmation."""

    class Status(models.TextChoices):
        DRAFT = "draft", _("Rascunho")
        PREPARED = "prepared", _("Aguardando envio")
        CONFIRMED = "confirmed", _("Confirmada")
        NEEDS_REVIEW = "needs_review", _("Precisa de conferência")
        ARCHIVED = "archived", _("Arquivada")

    unit = models.ForeignKey(
        Unit,
        on_delete=models.PROTECT,
        related_name="audit_reports",
        verbose_name=_("Unidade"),
    )
    registration_attempt = models.ForeignKey(
        UnitRegistrationAttempt,
        on_delete=models.PROTECT,
        related_name="audit_reports",
        verbose_name=_("Registro confirmado da unidade"),
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_unit_audit_reports",
        verbose_name=_("Criado por"),
    )
    physical_inventory_kg = models.PositiveBigIntegerField(
        _("Estoque físico contado (kg)"),
        null=True,
        blank=True,
    )
    report_pdf = models.FileField(
        _("Relatório PDF"),
        upload_to=audit_report_upload_path,
        max_length=500,
        blank=True,
    )
    original_filename = models.CharField(_("Nome original do PDF"), max_length=255, blank=True)
    size_bytes = models.PositiveBigIntegerField(_("Tamanho do PDF em bytes"), default=0)
    report_hash = models.CharField(_("Hash do relatório"), max_length=66, blank=True)
    status = models.CharField(
        _("Situação"),
        max_length=16,
        choices=Status.choices,
        default=Status.DRAFT,
    )
    confirmed_at = models.DateTimeField(_("Data da auditoria no bloco"), null=True, blank=True)
    archived_at = models.DateTimeField(_("Arquivado em"), null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        verbose_name = _("relatório de auditoria")
        verbose_name_plural = _("relatórios de auditoria")

    def clean(self) -> None:
        """Keep the report, unit registration and uploaded-file metadata consistent."""

        super().clean()
        self.original_filename = (self.original_filename or "").strip()[:255]
        self.report_hash = (self.report_hash or "").strip().lower()
        if self.unit_id and self.registration_attempt_id:
            if self.registration_attempt.unit_id != self.unit_id:
                raise ValidationError(_("O registro blockchain pertence a outra unidade."))
        if self.report_hash and not is_valid_bytes32_hash(self.report_hash):
            raise ValidationError({"report_hash": _("A hash do relatório é inválida.")})
        if self.report_pdf and (
            not self.original_filename or self.size_bytes <= 0 or not self.report_hash
        ):
            raise ValidationError(_("O PDF precisa ter nome, tamanho e hash registrados."))
        if self.status in {self.Status.PREPARED, self.Status.CONFIRMED} and (
            self.physical_inventory_kg is None or not self.report_pdf
        ):
            raise ValidationError(_("Informe o estoque e anexe o PDF antes do envio."))
        if self.status == self.Status.CONFIRMED and self.confirmed_at is None:
            raise ValidationError(_("Uma auditoria confirmada precisa da data do bloco."))
        if self.status == self.Status.ARCHIVED and self.archived_at is None:
            raise ValidationError(_("Informe quando o rascunho foi arquivado."))

        if self.pk:
            previous = type(self).objects.get(pk=self.pk)
            if (
                previous.unit_id != self.unit_id
                or previous.registration_attempt_id != self.registration_attempt_id
                or previous.created_by_id != self.created_by_id
            ):
                raise ValidationError(_("A unidade e a autoria do relatório não podem mudar."))
            allowed_transitions = {
                self.Status.DRAFT: {self.Status.PREPARED, self.Status.ARCHIVED},
                self.Status.PREPARED: {
                    self.Status.DRAFT,
                    self.Status.CONFIRMED,
                    self.Status.NEEDS_REVIEW,
                },
                self.Status.CONFIRMED: {self.Status.NEEDS_REVIEW},
                self.Status.NEEDS_REVIEW: set(),
                self.Status.ARCHIVED: set(),
            }
            if (
                self.status != previous.status
                and self.status not in allowed_transitions[previous.status]
            ):
                raise ValidationError(
                    _("A situação deste relatório não pode voltar para um estado anterior.")
                )
            if previous.status != self.Status.DRAFT:
                if (
                    previous.physical_inventory_kg != self.physical_inventory_kg
                    or previous.report_pdf.name != self.report_pdf.name
                    or previous.original_filename != self.original_filename
                    or previous.size_bytes != self.size_bytes
                    or previous.report_hash != self.report_hash
                ):
                    raise ValidationError(_("Os dados enviados de um relatório não podem mudar."))

    def save(self, *args, **kwargs) -> None:
        """Validate every state transition before storing the report."""

        self.full_clean()
        super().save(*args, **kwargs)

    @property
    def is_complete(self) -> bool:
        """Return whether a draft contains the two values required for submission."""

        return self.physical_inventory_kg is not None and bool(self.report_pdf)


class UnitAuditTransactionAttempt(NonDeletableModel):
    """Preserve the exact PDF, count, wallet and calldata for one audit submission."""

    report = models.ForeignKey(
        UnitAuditReport,
        on_delete=models.PROTECT,
        related_name="transaction_attempts",
        verbose_name=_("Relatório"),
    )
    unit = models.ForeignKey(
        Unit,
        on_delete=models.PROTECT,
        related_name="audit_transaction_attempts",
        verbose_name=_("Unidade"),
    )
    registration_attempt = models.ForeignKey(
        UnitRegistrationAttempt,
        on_delete=models.PROTECT,
        related_name="audit_transaction_attempts",
        verbose_name=_("Registro confirmado da unidade"),
    )
    membership = models.ForeignKey(
        CompanyMembership,
        on_delete=models.PROTECT,
        related_name="audit_transaction_attempts",
        verbose_name=_("Auditor"),
    )
    user_wallet = models.ForeignKey(
        "accounts.UserWallet",
        on_delete=models.PROTECT,
        related_name="audit_transaction_attempts",
        verbose_name=_("Carteira verificada"),
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requested_unit_audits",
        verbose_name=_("Solicitado por"),
    )
    transaction = models.OneToOneField(
        BlockchainTransaction,
        on_delete=models.PROTECT,
        related_name="unit_audit_attempt",
        verbose_name=_("Transação blockchain"),
    )
    chain_unit_id = models.PositiveBigIntegerField(_("ID da unidade na rede"))
    auditor_address = models.CharField(_("Carteira do auditor"), max_length=42)
    physical_inventory_kg = models.PositiveBigIntegerField(_("Estoque contado (kg)"))
    report_hash = models.CharField(_("Hash enviada"), max_length=66)
    pdf_snapshot = models.FileField(
        _("PDF desta tentativa"),
        upload_to=audit_attempt_upload_path,
        max_length=500,
    )
    original_filename = models.CharField(_("Nome original do PDF"), max_length=255)
    size_bytes = models.PositiveBigIntegerField(_("Tamanho do PDF em bytes"))
    prepared_data = models.TextField(_("Dados preparados da chamada"))
    returned_transaction_hash = models.CharField(
        _("Hash retornada pela carteira"), max_length=66, blank=True
    )
    is_open = models.BooleanField(_("Tentativa aberta"), default=True)
    submission_started_at = models.DateTimeField(
        _("Solicitação aberta na carteira em"), null=True, blank=True
    )
    needs_review = models.BooleanField(_("Precisa de conferência"), default=False)
    review_reason = models.CharField(_("Motivo da conferência"), max_length=500, blank=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        verbose_name = _("tentativa de envio de auditoria")
        verbose_name_plural = _("tentativas de envio de auditoria")
        constraints = [
            models.UniqueConstraint(
                fields=("registration_attempt",),
                condition=Q(is_open=True),
                name="uniq_open_unit_audit_submission",
            ),
        ]

    def clean(self) -> None:
        """Validate immutable call data and all company/deployment relationships."""

        super().clean()
        self.report_hash = (self.report_hash or "").strip().lower()
        self.auditor_address = normalize_wallet_address(self.auditor_address)
        self.prepared_data = (self.prepared_data or "").strip().lower()
        self.returned_transaction_hash = normalize_transaction_hash(
            self.returned_transaction_hash
        )
        self.original_filename = (self.original_filename or "").strip()[:255]
        self.review_reason = (self.review_reason or "").strip()[:500]
        if not is_valid_bytes32_hash(self.report_hash):
            raise ValidationError({"report_hash": _("A hash do relatório é inválida.")})
        if not is_valid_wallet_address(self.auditor_address):
            raise ValidationError({"auditor_address": _("A carteira do auditor é inválida.")})
        if not re.fullmatch(r"0x(?:[0-9a-f]{2})+", self.prepared_data):
            raise ValidationError({"prepared_data": _("Os dados preparados são inválidos.")})
        if self.returned_transaction_hash and not is_valid_transaction_hash(
            self.returned_transaction_hash
        ):
            raise ValidationError(
                {"returned_transaction_hash": _("A hash da transação é inválida.")}
            )
        if self.needs_review and not self.review_reason:
            raise ValidationError({"review_reason": _("Informe o motivo da conferência.")})
        if self.unit_id and self.registration_attempt_id:
            if self.registration_attempt.unit_id != self.unit_id:
                raise ValidationError(_("O registro blockchain pertence a outra unidade."))
        if self.report_id and (
            self.report.unit_id != self.unit_id
            or self.report.registration_attempt_id != self.registration_attempt_id
            or self.report.physical_inventory_kg != self.physical_inventory_kg
            or self.report.report_hash != self.report_hash
        ):
            raise ValidationError(_("A tentativa não corresponde à versão preparada do relatório."))
        if self.membership_id and self.membership.company_id != self.unit.company_id:
            raise ValidationError(_("O auditor e a unidade devem pertencer à mesma empresa."))
        if self.user_wallet_id and (
            self.membership.user_id != self.user_wallet.user_id
            or self.user_wallet.wallet.address_normalized != self.auditor_address
            or self.user_wallet.wallet.address_normalized != self.transaction.sender_address
        ):
            raise ValidationError(_("A carteira não corresponde ao auditor desta tentativa."))
        if self.transaction_id:
            contract = self.transaction.contract
            registration_transaction = self.registration_attempt.transaction
            if (
                self.transaction.operation_type != UNIT_AUDIT_SUBMISSION_OPERATION_TYPE
                or self.transaction.company_id != self.unit.company_id
                or self.transaction.network_id != registration_transaction.network_id
                or contract is None
                or contract.kind != ContractInstance.Kind.UNIT_REGISTRY
                or contract_id_mismatch(contract, registration_transaction.contract)
                or self.chain_unit_id != self.unit.chain_unit_id
            ):
                raise ValidationError(_("A transação não corresponde ao registro desta unidade."))
        if self.pk:
            previous = type(self).objects.get(pk=self.pk)
            immutable_fields = (
                previous.report_id == self.report_id,
                previous.unit_id == self.unit_id,
                previous.registration_attempt_id == self.registration_attempt_id,
                previous.membership_id == self.membership_id,
                previous.user_wallet_id == self.user_wallet_id,
                previous.requested_by_id == self.requested_by_id,
                previous.transaction_id == self.transaction_id,
                previous.chain_unit_id == self.chain_unit_id,
                previous.auditor_address == self.auditor_address,
                previous.physical_inventory_kg == self.physical_inventory_kg,
                previous.report_hash == self.report_hash,
                previous.pdf_snapshot.name == self.pdf_snapshot.name,
                previous.original_filename == self.original_filename,
                previous.size_bytes == self.size_bytes,
                previous.prepared_data == self.prepared_data,
            )
            if not all(immutable_fields):
                raise ValidationError(_("Os dados preparados desta tentativa não podem mudar."))
            if (
                previous.submission_started_at
                and previous.submission_started_at != self.submission_started_at
            ):
                raise ValidationError(_("O início do envio não pode ser alterado."))
            if (
                previous.returned_transaction_hash
                and previous.returned_transaction_hash != self.returned_transaction_hash
            ):
                raise ValidationError(_("A hash retornada pela carteira não pode ser trocada."))
            if not previous.is_open and self.is_open:
                raise ValidationError(_("Uma tentativa encerrada não pode ser reaberta."))

    def save(self, *args, **kwargs) -> None:
        """Normalize network identifiers and validate before saving the attempt."""

        self.report_hash = (self.report_hash or "").strip().lower()
        self.auditor_address = normalize_wallet_address(self.auditor_address)
        self.prepared_data = (self.prepared_data or "").strip().lower()
        self.returned_transaction_hash = normalize_transaction_hash(
            self.returned_transaction_hash
        )
        self.full_clean()
        super().save(*args, **kwargs)

    @property
    def status(self) -> str:
        """Expose the transaction state without duplicating it in this record."""

        return self.transaction.status


def contract_id_mismatch(
    current: ContractInstance,
    registered: ContractInstance | None,
) -> bool:
    """Return whether two saved references point to different deployments."""

    return (
        registered is None
        or current.pk != registered.pk
        or current.address_normalized != registered.address_normalized
    )
