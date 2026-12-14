"""Durable local records for SJC redemptions, return documents, links and attempts."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, NoReturn
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from web3 import Web3

from blockchain.models import (
    BlockchainTransaction,
    ContractInstance,
    Network,
    NonDeletableModel,
)
from companies.models import Company, Unit
from participants.models import Participant
from receipts.services.documents import read_valid_receipt_pdf, receipt_pdf_hash
from utils.identifiers import (
    is_valid_bytes32_hash,
    is_valid_wallet_address,
    normalize_bytes32_hash,
    normalize_wallet_address,
)


REDEMPTION_OPERATION_TYPE = "redemption"
"""Stable discriminator for all redemption-related BlockchainTransaction rows."""

MG_PER_SJC_UNIT = 60
"""Milligrams represented by one minimal unit of SJC (SojaCoinStorage.MG_PER_SJC_UNIT)."""

MG_PER_KG = 1_000_000
"""Milligrams in one kilogram (SojaCoinStorage.MG_PER_KG)."""

WITHDRAWAL_PERIOD_SECONDS = 7 * 24 * 60 * 60
"""Seven-day arbitration window after withdrawal authorization (SojaCoinStorage.WITHDRAWAL_PERIOD)."""

DEFAULT_TOKEN_DECIMALS = 6
"""Standard SojaCoin ERC-20 precision (1 SJC = 60 kg = 1_000_000 minimal units)."""

MAX_TOKEN_DECIMALS = 77
"""Upper ERC-20 uint256 decimal precision boundary."""

_HEX_DATA_RE = re.compile(r"0x(?:[0-9a-f]{2})+")
_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
_NFE_KEY_RE = re.compile(r"[0-9]{44}", flags=re.ASCII)


def redemption_document_upload_path(
    instance: RedemptionReturnDocument,
    filename: str,
) -> str:
    """Store outbound redemption PDFs under random paths inside private media."""

    return (
        f"redemptions/company_{instance.redemption.company_id}/"
        f"redemption_{instance.redemption_id}/{uuid4().hex}.pdf"
    )


class Redemption(NonDeletableModel):
    """Track the complete lifecycle of a physical soybean withdrawal and SJC burn.

    Redemptions are scoped to a company, physical unit and registered participant
    rather than individual receipts, because SJC is a fungible ERC-20 token
    backed by the unit's available physical inventory.
    """

    class Origin(models.TextChoices):
        """Identify how the redemption draft entered the platform."""

        WAREHOUSE_ERP = "warehouse_erp", _("ERP do armazém")
        PARTICIPANT_PORTAL = "participant_portal", _("Portal do participante")

    class Kind(models.TextChoices):
        """Classify the operational purpose of the SJC redemption."""

        PHYSICAL_WITHDRAWAL = "physical_withdrawal", _("Retirada física")
        FINANCIAL_SETTLEMENT = "financial_settlement", _("Liquidação financeira")

    class Status(models.TextChoices):
        """Synchronize local workflow states with RedemptionsModule on-chain states."""

        AWAITING_PARTICIPANT = (
            "awaiting_participant",
            _("Aguardando solicitação do participante"),
        )
        REQUEST_SUBMITTED = (
            "request_submitted",
            _("Solicitação enviada à blockchain"),
        )
        REQUESTED = "requested", _("Solicitado (SJC em custódia)")
        AUTHORIZATION_SUBMITTED = (
            "authorization_submitted",
            _("Autorização enviada à blockchain"),
        )
        AUTHORIZED = "authorized", _("Retirada autorizada")
        COMPLETION_SUBMITTED = (
            "completion_submitted",
            _("Conclusão e queima enviadas à blockchain"),
        )
        COMPLETED = "completed", _("Concluído (SJC queimado)")
        CANCEL_SUBMITTED = (
            "cancel_submitted",
            _("Cancelamento enviado à blockchain"),
        )
        CANCELED = "canceled", _("Cancelado")
        NEEDS_REVIEW = "needs_review", _("Precisa de conferência")

    _CHAIN_CREATED_STATUSES = frozenset({
        Status.REQUESTED,
        Status.AUTHORIZATION_SUBMITTED,
        Status.AUTHORIZED,
        Status.COMPLETION_SUBMITTED,
        Status.COMPLETED,
        Status.CANCEL_SUBMITTED,
    })

    _ALLOWED_TRANSITIONS = {
        (Status.AWAITING_PARTICIPANT, Status.REQUEST_SUBMITTED),
        (Status.AWAITING_PARTICIPANT, Status.CANCELED),
        (Status.AWAITING_PARTICIPANT, Status.NEEDS_REVIEW),
        (Status.REQUEST_SUBMITTED, Status.AWAITING_PARTICIPANT),
        (Status.REQUEST_SUBMITTED, Status.REQUESTED),
        (Status.REQUEST_SUBMITTED, Status.NEEDS_REVIEW),
        (Status.REQUESTED, Status.AUTHORIZATION_SUBMITTED),
        (Status.REQUESTED, Status.CANCEL_SUBMITTED),
        (Status.REQUESTED, Status.NEEDS_REVIEW),
        (Status.AUTHORIZATION_SUBMITTED, Status.REQUESTED),
        (Status.AUTHORIZATION_SUBMITTED, Status.AUTHORIZED),
        (Status.AUTHORIZATION_SUBMITTED, Status.NEEDS_REVIEW),
        (Status.AUTHORIZED, Status.COMPLETION_SUBMITTED),
        (Status.AUTHORIZED, Status.CANCEL_SUBMITTED),
        (Status.AUTHORIZED, Status.NEEDS_REVIEW),
        (Status.COMPLETION_SUBMITTED, Status.AUTHORIZED),
        (Status.COMPLETION_SUBMITTED, Status.COMPLETED),
        (Status.COMPLETION_SUBMITTED, Status.NEEDS_REVIEW),
        (Status.CANCEL_SUBMITTED, Status.REQUESTED),
        (Status.CANCEL_SUBMITTED, Status.AUTHORIZED),
        (Status.CANCEL_SUBMITTED, Status.CANCELED),
        (Status.CANCEL_SUBMITTED, Status.NEEDS_REVIEW),
        (Status.COMPLETED, Status.NEEDS_REVIEW),
        (Status.CANCELED, Status.NEEDS_REVIEW),
        (Status.NEEDS_REVIEW, Status.NEEDS_REVIEW),
    }

    # Company that owns the warehouse unit and scopes tenant access.
    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="redemptions",
        verbose_name="Empresa",
    )
    # Physical warehouse unit from which soybeans will be withdrawn.
    unit = models.ForeignKey(
        Unit,
        on_delete=models.PROTECT,
        related_name="redemptions",
        verbose_name="Unidade",
    )
    # Registered participant whose wallet holds and requests the SJC burn.
    participant = models.ForeignKey(
        Participant,
        on_delete=models.PROTECT,
        related_name="redemptions",
        verbose_name="Participante",
    )
    # Origin channel supporting both warehouse-initiated links and future participant login.
    origin = models.CharField(
        "Origem da solicitação",
        max_length=24,
        choices=Origin.choices,
        default=Origin.WAREHOUSE_ERP,
        help_text="Identifica se o pedido nasceu no ERP do armazém ou no portal do participante.",
    )
    # Operational classification distinguishing physical grain pickup from financial settlement.
    kind = models.CharField(
        "Tipo de resgate",
        max_length=24,
        choices=Kind.choices,
        default=Kind.PHYSICAL_WITHDRAWAL,
        help_text="Define se o resgate corresponde a retirada física de grão ou liquidação financeira.",
    )
    # ERP operator (or future authenticated participant user) who created the local record.
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_redemptions",
        null=True,
        blank=True,
        verbose_name="Criado por",
    )
    # Target EVM network pinned to the company's SojaCoin deployment.
    network = models.ForeignKey(
        Network,
        on_delete=models.PROTECT,
        related_name="redemptions",
        verbose_name="Rede",
    )
    # Proxy SojaCoin contract receiving requestRedemption / authorize / complete calls.
    soja_coin = models.ForeignKey(
        ContractInstance,
        on_delete=models.PROTECT,
        related_name="redemptions_as_token",
        verbose_name="SojaCoin",
    )
    # UnitRegistry contract validating unit inventory and withdrawal permissions.
    unit_registry = models.ForeignKey(
        ContractInstance,
        on_delete=models.PROTECT,
        related_name="redemptions_as_registry",
        verbose_name="UnitRegistry",
    )
    # Optional reference to the deployed RedemptionsModule implementation behind SojaCoin.
    redemptions_module = models.ForeignKey(
        ContractInstance,
        on_delete=models.PROTECT,
        related_name="redemptions_as_module",
        null=True,
        blank=True,
        verbose_name="Módulo de resgates",
    )
    # On-chain redemption identifier assigned by SojaCoin (nextRedemptionId).
    chain_redemption_id = models.PositiveBigIntegerField(
        "ID do resgate na rede",
        null=True,
        blank=True,
        help_text="Identificador sequencial emitido no evento RedemptionRequested.",
    )
    # Immutable snapshot of the unit's chain identifier used on requestRedemption.
    unit_chain_id = models.PositiveBigIntegerField(
        "ID da unidade na rede",
        help_text="Snapshot de unit.chain_unit_id no momento da criação do pedido.",
    )
    # Normalized participant wallet address expected as msg.sender on requestRedemption.
    holder_address = models.CharField(
        "Carteira do detentor",
        max_length=42,
        help_text="Snapshot da carteira do participante que colocará os SJC em custódia.",
    )
    # Requested SJC quantity in minimal ERC-20 integer units (avoiding float drift).
    requested_amount_sjc = models.PositiveBigIntegerField(
        "Quantidade solicitada (unidades mínimas SJC)",
        help_text="Valor inteiro enviado para requestRedemption(amountSJC, unitId).",
    )
    # Token decimals snapshot captured at creation (6 decimals => 1 SJC = 60 kg).
    token_decimals = models.PositiveSmallIntegerField(
        "Casas decimais do token",
        default=DEFAULT_TOKEN_DECIMALS,
        help_text="Precisão decimals() do contrato SojaCoin usada para exibição.",
    )
    # Exact physical mass in milligrams derived deterministically as requested_amount_sjc * 60.
    requested_mass_mg = models.PositiveBigIntegerField(
        "Massa solicitada (mg)",
        editable=False,
        help_text="Massa equivalente em miligramas (requested_amount_sjc * 60) validada pelo UnitRegistry.",
    )
    # Timestamp when requestRedemption was confirmed on-chain.
    requested_at = models.DateTimeField(
        "Solicitado na rede em",
        null=True,
        blank=True,
    )
    # ERP user who initiated authorizeWithdrawal.
    authorized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="authorized_redemptions",
        null=True,
        blank=True,
        verbose_name="Autorizado por",
    )
    # Wallet with PERMISSION_AUTHORIZE_WITHDRAWAL confirmed on WithdrawalAuthorized.
    authorized_by_address = models.CharField(
        "Carteira autorizadora",
        max_length=42,
        blank=True,
        help_text="Carteira da unidade que assinou authorizeWithdrawal.",
    )
    # Local confirmation timestamp for withdrawal authorization.
    authorized_at = models.DateTimeField(
        "Autorizado em",
        null=True,
        blank=True,
    )
    # Block timestamp recorded in Redemption.authorizedIn on-chain.
    authorized_block_timestamp = models.PositiveBigIntegerField(
        "Timestamp do bloco da autorização (Unix)",
        null=True,
        blank=True,
        help_text="Valor de authorizedIn no contrato, base para o prazo de 7 dias.",
    )
    # Precomputed deadline (authorized_block_timestamp + 7 days) for arbitration queries.
    arbitration_eligible_at = models.DateTimeField(
        "Prazo para arbitragem",
        null=True,
        blank=True,
        help_text="Data limite (authorizedIn + 7 dias) após a qual o owner pode arbitrar.",
    )
    # ERP user who submitted completeWithdrawal or resolveAsArbitrator.
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="completed_redemptions",
        null=True,
        blank=True,
        verbose_name="Concluído por",
    )
    # Wallet with PERMISSION_COMPLETE_WITHDRAWAL (or contract owner during arbitration).
    completed_by_address = models.CharField(
        "Carteira concluinte",
        max_length=42,
        blank=True,
        help_text="Carteira distinta da autorizadora que assinou a entrega e queima.",
    )
    # Whole kilograms physically released at the unit scale.
    delivered_weight_kg = models.PositiveBigIntegerField(
        "Peso físico entregue (kg)",
        null=True,
        blank=True,
        help_text="Peso inteiro em kg informado para completeWithdrawal.",
    )
    # Minimal SJC units permanently burned on-chain (ceil(deliveredWeightKg * 1e6 / 60)).
    burned_amount_sjc = models.PositiveBigIntegerField(
        "Quantidade queimada (unidades mínimas SJC)",
        null=True,
        blank=True,
        help_text="Tokens destruídos conforme evento WithdrawalCompleted.",
    )
    # Minimal SJC units returned to holder when delivered weight is below requested mass.
    returned_amount_sjc = models.PositiveBigIntegerField(
        "Quantidade devolvida ao detentor (unidades mínimas SJC)",
        null=True,
        blank=True,
        help_text="Sobra de SJC devolvida automaticamente ao participante na liquidação.",
    )
    # Brazilian 44-digit NF-e access key for the outbound return tax invoice (Option A).
    return_tax_invoice_key = models.CharField(
        "Chave de acesso da NF-e de retorno",
        max_length=44,
        blank=True,
        help_text="Chave de 44 dígitos cujo Keccak-256 é registrado on-chain.",
    )
    # Lowercase bytes32 Keccak-256 hash submitted as returnTaxInvoiceHash on-chain.
    return_tax_invoice_hash = models.CharField(
        "Hash bytes32 da NF-e de retorno",
        max_length=66,
        blank=True,
        help_text="Keccak-256 da chave de acesso enviado em completeWithdrawal.",
    )
    # Local confirmation timestamp when SJC burn was finalized.
    completed_at = models.DateTimeField(
        "Concluído em",
        null=True,
        blank=True,
    )
    # Marks settlements or cancellations decided through owner arbitration after 7 days.
    resolved_by_arbitrator = models.BooleanField(
        "Resolvido por árbitro",
        default=False,
    )
    # Mirrors resolveAsArbitrator(..., soybeansWasDelivered, ...) when arbitrated.
    arbitration_soybeans_delivered = models.BooleanField(
        "Soja entregue segundo arbitragem",
        null=True,
        blank=True,
    )
    # ERP operator who triggered an operator/owner cancellation; null when canceled by holder or portal.
    canceled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="canceled_redemptions",
        null=True,
        blank=True,
        verbose_name="Cancelado por",
    )
    # Wallet that signed on-chain cancellation; empty when canceled locally before chain submission.
    canceled_by_address = models.CharField(
        "Carteira que cancelou",
        max_length=42,
        blank=True,
    )
    # Timestamp when local or on-chain cancellation became final.
    canceled_at = models.DateTimeField(
        "Cancelado em",
        null=True,
        blank=True,
    )
    # Operational justification captured on local or on-chain cancellation.
    cancel_reason = models.TextField(
        "Motivo do cancelamento",
        blank=True,
    )
    # Operational notes (e.g. pickup schedule or truck reference) preserved locally.
    notes = models.TextField(
        "Observações operacionais",
        blank=True,
    )
    # First mismatch that paused synchronization for manual operational verification.
    review_reason = models.TextField(
        "Motivo da conferência",
        blank=True,
    )
    # Canonical local lifecycle state.
    status = models.CharField(
        "Situação",
        max_length=32,
        choices=Status.choices,
        default=Status.AWAITING_PARTICIPANT,
    )

    class Meta:
        """Order newest redemptions first and enforce chain uniqueness and invariants."""

        ordering = ("-created_at", "-pk")
        verbose_name = "resgate de tokens"
        verbose_name_plural = "resgates de tokens"
        indexes = [
            models.Index(
                fields=("company", "status", "created_at"),
                name="redemp_company_state_idx",
            ),
            models.Index(
                fields=("unit", "status", "created_at"),
                name="redemp_unit_state_idx",
            ),
            models.Index(
                fields=("participant", "status"),
                name="redemp_participant_state_idx",
            ),
            models.Index(
                fields=("status", "arbitration_eligible_at"),
                name="redemp_arbitration_due_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=("network", "soja_coin", "chain_redemption_id"),
                condition=Q(chain_redemption_id__isnull=False),
                name="uniq_redemption_chain_id",
            ),
            models.UniqueConstraint(
                fields=("return_tax_invoice_key",),
                condition=~Q(return_tax_invoice_key=""),
                name="uniq_redemption_return_tax_invoice_key",
            ),
            models.UniqueConstraint(
                fields=("return_tax_invoice_hash",),
                condition=~Q(return_tax_invoice_hash=""),
                name="uniq_redemption_return_tax_invoice_hash",
            ),
            models.CheckConstraint(
                condition=Q(requested_amount_sjc__gt=0),
                name="redemp_requested_amount_positive",
            ),
            models.CheckConstraint(
                condition=Q(requested_mass_mg=F("requested_amount_sjc") * MG_PER_SJC_UNIT),
                name="redemp_requested_mass_matches_sjc",
            ),
            models.CheckConstraint(
                condition=Q(delivered_weight_kg__isnull=True) | Q(delivered_weight_kg__gt=0),
                name="redemp_delivered_weight_positive",
            ),
        ]

    def _normalize_fields(self) -> None:
        """Normalize wallet addresses, tax key, bytes32 hash and derived mass."""

        self.holder_address = normalize_wallet_address(self.holder_address)
        self.authorized_by_address = normalize_wallet_address(self.authorized_by_address)
        self.completed_by_address = normalize_wallet_address(self.completed_by_address)
        self.canceled_by_address = normalize_wallet_address(self.canceled_by_address)
        self.return_tax_invoice_key = (self.return_tax_invoice_key or "").strip()
        self.return_tax_invoice_hash = normalize_bytes32_hash(self.return_tax_invoice_hash)
        self.cancel_reason = (self.cancel_reason or "").strip()
        self.notes = (self.notes or "").strip()
        self.review_reason = (self.review_reason or "").strip()

        if self.requested_amount_sjc and self.requested_amount_sjc > 0:
            self.requested_mass_mg = self.requested_amount_sjc * MG_PER_SJC_UNIT
        if self.authorized_block_timestamp is not None:
            self.arbitration_eligible_at = datetime.fromtimestamp(
                self.authorized_block_timestamp + WITHDRAWAL_PERIOD_SECONDS,
                tz=timezone.get_current_timezone(),
            )
        if self.return_tax_invoice_key and _NFE_KEY_RE.fullmatch(self.return_tax_invoice_key):
            derived_hash = Web3.to_hex(Web3.keccak(text=self.return_tax_invoice_key)).lower()
            if self.return_tax_invoice_hash and self.return_tax_invoice_hash != derived_hash:
                raise ValidationError({
                    "return_tax_invoice_hash": (
                        "A hash da NF-e de retorno não corresponde à chave de acesso informada."
                    )
                })
            self.return_tax_invoice_hash = derived_hash

    def _validate_ownership_and_contracts(self) -> None:
        """Verify tenant scoping, wallet format, unit ID and contract kinds."""

        if self.origin == self.Origin.WAREHOUSE_ERP and self.created_by_id is None:
            raise ValidationError({
                "created_by": "Pedidos criados no ERP exigem o usuário responsável."
            })
        if self.requested_amount_sjc is None or self.requested_amount_sjc < 1:
            raise ValidationError({
                "requested_amount_sjc": "A quantidade solicitada de SJC deve ser positiva."
            })
        if self.token_decimals > MAX_TOKEN_DECIMALS:
            raise ValidationError({"token_decimals": "A precisão do token é inválida."})
        if self.unit_chain_id is None or self.unit_chain_id < 1:
            raise ValidationError({
                "unit_chain_id": "O ID da unidade na rede deve ser positivo."
            })
        if not is_valid_wallet_address(self.holder_address):
            raise ValidationError({"holder_address": "A carteira do detentor é inválida."})

        if self.unit_id and self.company_id:
            if self.unit.company_id != self.company_id:
                raise ValidationError({"unit": "A unidade precisa pertencer à empresa do resgate."})
            if self.unit.chain_unit_id and self.unit.chain_unit_id != self.unit_chain_id:
                raise ValidationError({
                    "unit_chain_id": "O snapshot da unidade diverge do ID registrado na rede."
                })

        if self.participant_id and self.company_id:
            if self.participant.company_id != self.company_id:
                raise ValidationError({
                    "participant": "O participante precisa pertencer à empresa do resgate."
                })
            if self.holder_address != self.participant.wallet_address_normalized:
                raise ValidationError({
                    "holder_address": "A carteira do detentor precisa corresponder à do participante."
                })

        contract_checks = (
            (self.soja_coin, ContractInstance.Kind.SOJA_COIN),
            (self.unit_registry, ContractInstance.Kind.UNIT_REGISTRY),
            (self.redemptions_module, ContractInstance.Kind.SOJA_COIN_REDEMPTIONS),
        )
        for instance, expected_kind in contract_checks:
            if instance and (
                instance.company_id != self.company_id
                or instance.network_id != self.network_id
                or instance.kind != expected_kind
            ):
                raise ValidationError(
                    "Os contratos selecionados precisam pertencer à empresa e à rede do resgate."
                )

    def _validate_chain_and_settlement(self) -> None:
        """Enforce authorization, completion, tax invoice and arbitration invariants."""

        if self.chain_redemption_id is not None and self.chain_redemption_id < 1:
            raise ValidationError({
                "chain_redemption_id": "O ID do resgate na rede deve ser positivo."
            })
        if self.status in self._CHAIN_CREATED_STATUSES and self.chain_redemption_id is None:
            raise ValidationError(
                "Um resgate confirmado na rede precisa do chain_redemption_id preenchido."
            )

        for addr_field in ("authorized_by_address", "completed_by_address", "canceled_by_address"):
            addr_value = getattr(self, addr_field)
            if addr_value and not is_valid_wallet_address(addr_value):
                raise ValidationError({addr_field: "Informe um endereço de carteira válido."})

        if self.authorized_block_timestamp is not None and self.authorized_block_timestamp < 1:
            raise ValidationError({
                "authorized_block_timestamp": "Informe um timestamp de autorização válido."
            })

        if self.status == self.Status.AUTHORIZED:
            if not self.authorized_by_address or self.authorized_block_timestamp is None:
                raise ValidationError(
                    "Uma retirada autorizada precisa da carteira autorizadora e do timestamp on-chain."
                )

        if self.return_tax_invoice_key and not _NFE_KEY_RE.fullmatch(self.return_tax_invoice_key):
            raise ValidationError({
                "return_tax_invoice_key": "A chave de acesso da NF-e de retorno deve ter 44 dígitos."
            })
        if self.return_tax_invoice_hash and not is_valid_bytes32_hash(self.return_tax_invoice_hash):
            raise ValidationError({
                "return_tax_invoice_hash": "Informe uma hash bytes32 válida para a NF-e de retorno."
            })

        settlement_values = (
            self.delivered_weight_kg,
            self.burned_amount_sjc,
            self.returned_amount_sjc,
        )
        if any(value is not None for value in settlement_values) and not all(
            value is not None for value in settlement_values
        ):
            raise ValidationError(
                "Peso entregue, SJC queimado e SJC devolvido precisam ser registrados em conjunto."
            )

        if self.delivered_weight_kg is not None:
            if self.delivered_weight_kg < 1:
                raise ValidationError({
                    "delivered_weight_kg": "O peso entregue deve ser positivo."
                })
            delivered_mass_mg = self.delivered_weight_kg * MG_PER_KG
            if delivered_mass_mg > self.requested_mass_mg:
                raise ValidationError({
                    "delivered_weight_kg": "O peso entregue excede a massa equivalente ao SJC autorizado."
                })
            expected_burned = (delivered_mass_mg + MG_PER_SJC_UNIT - 1) // MG_PER_SJC_UNIT
            if self.burned_amount_sjc != expected_burned:
                raise ValidationError({
                    "burned_amount_sjc": (
                        "A quantidade queimada diverge do arredondamento contratual por 60 mg."
                    )
                })
            if self.burned_amount_sjc + self.returned_amount_sjc != self.requested_amount_sjc:
                raise ValidationError(
                    "A soma de SJC queimado e devolvido deve igualar a quantidade solicitada."
                )

        if (
            not self.resolved_by_arbitrator
            and self.authorized_by_address
            and self.completed_by_address
            and self.authorized_by_address == self.completed_by_address
        ):
            raise ValidationError(
                "A carteira que conclui a retirada não pode ser a mesma que autorizou."
            )

        if self.status == self.Status.COMPLETED and (
            self.chain_redemption_id is None
            or self.delivered_weight_kg is None
            or not self.return_tax_invoice_key
            or not self.return_tax_invoice_hash
            or not self.completed_by_address
            or self.completed_at is None
        ):
            raise ValidationError(
                "Um resgate concluído exige peso entregue, NF-e de retorno, carteira concluinte e timestamp."
            )

        if self.resolved_by_arbitrator and self.arbitration_soybeans_delivered is None:
            raise ValidationError({
                "arbitration_soybeans_delivered": (
                    "Informe a decisão de entrega da arbitragem (soybeansWasDelivered)."
                )
            })
        if self.arbitration_soybeans_delivered is not None and not self.resolved_by_arbitrator:
            raise ValidationError(
                "O resultado da arbitragem só pode ser gravado quando resolved_by_arbitrator=True."
            )

    def _validate_update_immutability(self) -> None:
        """Protect snapshots and enforce monotonic status transitions on updates."""

        previous = type(self).objects.get(pk=self.pk)
        immutable_fields = (
            "company_id",
            "unit_id",
            "participant_id",
            "origin",
            "created_by_id",
            "network_id",
            "soja_coin_id",
            "unit_registry_id",
            "redemptions_module_id",
            "unit_chain_id",
            "holder_address",
            "requested_amount_sjc",
            "token_decimals",
            "requested_mass_mg",
        )
        if any(getattr(previous, field) != getattr(self, field) for field in immutable_fields):
            raise ValidationError("Os dados iniciais e o snapshot do resgate são imutáveis.")

        write_once_fields = (
            "chain_redemption_id",
            "requested_at",
            "authorized_by_address",
            "authorized_at",
            "authorized_block_timestamp",
            "completed_by_address",
            "delivered_weight_kg",
            "burned_amount_sjc",
            "returned_amount_sjc",
            "return_tax_invoice_key",
            "return_tax_invoice_hash",
            "completed_at",
            "canceled_by_address",
            "canceled_at",
            "review_reason",
        )
        for field_name in write_once_fields:
            previous_value = getattr(previous, field_name)
            if previous_value not in (None, "") and previous_value != getattr(self, field_name):
                raise ValidationError(f"O campo confirmado '{field_name}' não pode ser alterado.")

        if previous.status != self.status and (
            previous.status,
            self.status,
        ) not in self._ALLOWED_TRANSITIONS:
            raise ValidationError(f"Transição de resgate inválida: {previous.status} → {self.status}.")

    def clean(self) -> None:
        """Validate domain invariants, contract math and immutable state transitions."""

        super().clean()
        self._normalize_fields()
        self._validate_ownership_and_contracts()
        self._validate_chain_and_settlement()
        if self.pk:
            self._validate_update_immutability()

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Normalize and enforce full model validation before every write."""

        self._normalize_fields()
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Preserve redemption lifecycle and audit history."""

        raise ValidationError("Registros de resgate não podem ser apagados.")

    @property
    def requested_amount_decimal(self) -> Decimal:
        """Return the requested SJC quantity formatted in human-readable token units."""

        return Decimal(self.requested_amount_sjc) / (Decimal(10) ** self.token_decimals)

    @property
    def is_local_only_cancellation(self) -> bool:
        """Return whether cancellation happened before any on-chain redemption existed."""

        return self.status == self.Status.CANCELED and self.chain_redemption_id is None

    @property
    def arbitration_deadline_reached(self) -> bool:
        """Return whether the 7-day withdrawal period has elapsed for owner arbitration."""

        return (
            self.status == self.Status.AUTHORIZED
            and self.arbitration_eligible_at is not None
            and timezone.now() >= self.arbitration_eligible_at
        )

    @property
    def withdrawal_deadline_delta(self) -> timedelta | None:
        """Return remaining time until arbitration eligibility, or None if not authorized."""

        if self.status != self.Status.AUTHORIZED or self.arbitration_eligible_at is None:
            return None
        return self.arbitration_eligible_at - timezone.now()

    def __str__(self) -> str:
        """Return a readable identifier for Admin and logs."""

        return f"Resgate #{self.chain_redemption_id or f'local-{self.pk}'} — {self.participant.name}"


class RedemptionReturnDocument(NonDeletableModel):
    """Store private outbound PDFs (return NF-e and optional weighing ticket)."""

    class Kind(models.TextChoices):
        """Distinguish outbound fiscal documents from physical scale tickets."""

        RETURN_TAX_INVOICE = "return_tax_invoice", _("NF-e de retorno")
        OUTBOUND_WEIGHING_TICKET = "outbound_weighing_ticket", _("Romaneio de saída")

    _ATTACHABLE_STATUSES = frozenset({
        Redemption.Status.AUTHORIZED,
        Redemption.Status.COMPLETION_SUBMITTED,
        Redemption.Status.NEEDS_REVIEW,
    })

    # Parent redemption this document proves.
    redemption = models.ForeignKey(
        Redemption,
        on_delete=models.PROTECT,
        related_name="return_documents",
        verbose_name="Resgate",
    )
    # Outbound document role (required return tax invoice or optional weighing ticket).
    kind = models.CharField(
        "Tipo de documento",
        max_length=32,
        choices=Kind.choices,
    )
    # Sanitized filename supplied on upload.
    original_filename = models.CharField("Nome original", max_length=255)
    # Private-storage reference to the uploaded PDF file.
    pdf_file = models.FileField(
        "PDF",
        upload_to=redemption_document_upload_path,
        max_length=300,
    )
    # Lowercase Keccak-256 digest identifying the exact stored PDF bytes.
    file_hash = models.CharField(
        "Hash Keccak-256 do PDF",
        max_length=66,
        editable=False,
    )
    # File size in bytes captured during PDF validation.
    size_bytes = models.PositiveBigIntegerField("Tamanho em bytes", editable=False)
    # Operator who uploaded this outbound document.
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="uploaded_redemption_documents",
        verbose_name="Enviado por",
    )

    class Meta:
        """Allow at most one private PDF per kind per redemption."""

        ordering = ("kind", "pk")
        verbose_name = "documento de saída do resgate"
        verbose_name_plural = "documentos de saída dos resgates"
        constraints = [
            models.UniqueConstraint(
                fields=("redemption", "kind"),
                name="uniq_redemption_document_kind",
            ),
        ]

    def clean(self) -> None:
        """Validate the PDF payload, parent state and immutable document metadata."""

        super().clean()
        self.original_filename = Path(
            (self.original_filename or "").replace("\\", "/")
        ).name.strip()[:255]
        if not self.original_filename:
            raise ValidationError({
                "original_filename": "O nome original do documento não pode ficar vazio."
            })
        if not self.pdf_file:
            raise ValidationError({"pdf_file": "Envie o documento em PDF."})
        if self.redemption_id and self.pk is None:
            if self.redemption.status not in self._ATTACHABLE_STATUSES:
                raise ValidationError(
                    "Documentos de saída só podem ser anexados após a autorização da retirada."
                )

        pdf_bytes = read_valid_receipt_pdf(self.pdf_file.file)
        calculated_hash = receipt_pdf_hash(pdf_bytes)
        if self.file_hash and normalize_bytes32_hash(self.file_hash) != calculated_hash:
            raise ValidationError({
                "file_hash": "A hash não corresponde aos bytes do PDF armazenado."
            })
        self.file_hash = calculated_hash
        self.size_bytes = len(pdf_bytes)

        if self.pk:
            previous = type(self).objects.get(pk=self.pk)
            immutable_fields = (
                "redemption_id",
                "kind",
                "original_filename",
                "file_hash",
                "size_bytes",
                "uploaded_by_id",
            )
            if any(getattr(previous, field) != getattr(self, field) for field in immutable_fields):
                raise ValidationError("Documentos de saída do resgate são imutáveis.")
            if previous.pdf_file.name != self.pdf_file.name:
                raise ValidationError("O arquivo PDF do resgate não pode ser substituído.")

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Validate and persist an immutable outbound PDF record."""

        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Preserve outbound PDFs for settlement and audit verification."""

        raise ValidationError("Documentos de saída do resgate não podem ser apagados.")

    def __str__(self) -> str:
        """Return a readable summary of the stored outbound document."""

        return f"{self.get_kind_display()} — Resgate #{self.redemption_id}"


class RedemptionParticipantLink(NonDeletableModel):
    """Single-use bearer link enabling a participant without login to sign on-chain."""

    class Purpose(models.TextChoices):
        """Specify which participant-signed contract call this link authorizes."""

        REQUEST_REDEMPTION = "request_redemption", _("Solicitar resgate")
        CANCEL_REQUEST = "cancel_request", _("Cancelar solicitação")

    # Redemption accessed by this bearer token.
    redemption = models.ForeignKey(
        Redemption,
        on_delete=models.PROTECT,
        related_name="participant_links",
        verbose_name="Resgate",
    )
    # Allowed participant action on the tokenized page.
    purpose = models.CharField(
        "Finalidade",
        max_length=24,
        choices=Purpose.choices,
        default=Purpose.REQUEST_REDEMPTION,
    )
    # SHA-256 digest of the raw bearer secret; raw token is never persisted.
    token_hash = models.CharField(
        "Hash do token",
        max_length=64,
        unique=True,
        help_text="SHA-256 do código secreto exibido uma única vez ao operador.",
    )
    # Link expiration deadline independent from on-chain state.
    expires_at = models.DateTimeField("Expira em")
    # Normalized participant email address recorded when the operator sends this link.
    email_recipient = models.EmailField("E-mail destinatário", max_length=254, blank=True)
    # Timestamp recorded when the configured mail backend accepts the link delivery.
    email_sent_at = models.DateTimeField("E-mail enviado em", null=True, blank=True)
    # Warehouse operator who generated the bearer link.
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_redemption_links",
        verbose_name="Criado por",
    )
    # Timestamp recorded once the participant's transaction confirms or consumes the link.
    used_at = models.DateTimeField("Usado em", null=True, blank=True)
    # Timestamp when an unused link was superseded or revoked.
    canceled_at = models.DateTimeField("Cancelado em", null=True, blank=True)

    class Meta:
        """Keep at most one open bearer link per redemption and purpose."""

        ordering = ("-created_at", "-pk")
        verbose_name = "link do participante no resgate"
        verbose_name_plural = "links dos participantes nos resgates"
        constraints = [
            models.UniqueConstraint(
                fields=("redemption", "purpose"),
                condition=Q(used_at__isnull=True, canceled_at__isnull=True),
                name="uniq_open_redemption_participant_link",
            ),
        ]

    def clean(self) -> None:
        """Validate token digest format, one-way usage timestamps and eligible status."""

        super().clean()
        self.email_recipient = (self.email_recipient or "").strip().casefold()
        if not _SHA256_HEX_RE.fullmatch(self.token_hash or ""):
            raise ValidationError({"token_hash": "A hash do link é inválida."})
        if self.email_sent_at and not self.email_recipient:
            raise ValidationError("O envio registrado precisa ter um destinatário.")
        if self.used_at and self.canceled_at:
            raise ValidationError("Um link já utilizado não pode ser cancelado.")

        if self.redemption_id and self.pk is None:
            eligible_statuses = (
                {Redemption.Status.AWAITING_PARTICIPANT}
                if self.purpose == self.Purpose.REQUEST_REDEMPTION
                else {Redemption.Status.REQUESTED}
            )
            if self.redemption.status not in eligible_statuses:
                raise ValidationError(
                    "O resgate não está na situação adequada para gerar este link."
                )

        if self.pk:
            previous = type(self).objects.get(pk=self.pk)
            immutable_fields = (
                "redemption_id",
                "purpose",
                "token_hash",
                "expires_at",
                "created_by_id",
            )
            if any(getattr(previous, field) != getattr(self, field) for field in immutable_fields):
                raise ValidationError("A identidade e validade original do link são imutáveis.")
            for field in ("used_at", "canceled_at"):
                if getattr(previous, field) and getattr(previous, field) != getattr(self, field):
                    raise ValidationError("As datas de uso e cancelamento não podem ser alteradas.")

    @property
    def is_usable(self) -> bool:
        """Return whether the bearer link can still display or submit its action."""

        eligible_statuses = (
            {Redemption.Status.AWAITING_PARTICIPANT, Redemption.Status.REQUEST_SUBMITTED}
            if self.purpose == self.Purpose.REQUEST_REDEMPTION
            else {Redemption.Status.REQUESTED, Redemption.Status.CANCEL_SUBMITTED}
        )
        return (
            self.used_at is None
            and self.canceled_at is None
            and self.expires_at > timezone.now()
            and self.redemption.status in eligible_statuses
        )

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Validate bearer link lifecycle invariants before saving."""

        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Preserve link audit history."""

        raise ValidationError("Links de participante em resgates não podem ser apagados.")

    def __str__(self) -> str:
        """Return an admin-safe description without exposing any secret."""

        return f"{self.get_purpose_display()} — Resgate #{self.redemption_id}"


class RedemptionAttempt(NonDeletableModel):
    """Record immutable ABI calldata and transaction reconciliation for each action."""

    class Kind(models.TextChoices):
        """Enumerate every RedemptionsModule transaction callable from the platform."""

        REQUEST = "request", _("Solicitação de resgate")
        AUTHORIZE = "authorize", _("Autorização de retirada")
        COMPLETE = "complete", _("Conclusão e queima")
        CANCEL_REQUEST = "cancel_request", _("Cancelamento da solicitação")
        CANCEL_AUTHORIZED = "cancel_authorized", _("Cancelamento da autorização")
        ARBITRATE = "arbitrate", _("Resolução por árbitro")

    _LINK_ELIGIBLE_KINDS = frozenset({Kind.REQUEST, Kind.CANCEL_REQUEST})
    _OPERATOR_ONLY_KINDS = frozenset({
        Kind.AUTHORIZE,
        Kind.COMPLETE,
        Kind.CANCEL_AUTHORIZED,
        Kind.ARBITRATE,
    })

    # Parent redemption whose state transition this transaction triggers.
    redemption = models.ForeignKey(
        Redemption,
        on_delete=models.PROTECT,
        related_name="attempts",
        verbose_name="Resgate",
    )
    # Canonical blockchain transaction tracking submission, receipt and block confirmation.
    transaction = models.OneToOneField(
        BlockchainTransaction,
        on_delete=models.PROTECT,
        related_name="redemption_attempt",
        verbose_name="Transação blockchain",
    )
    # Authenticated ERP or future portal user who requested preparation; null for bearer-link flows.
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requested_redemption_attempts",
        null=True,
        blank=True,
        verbose_name="Solicitado por",
    )
    # Bearer link used when an unauthenticated participant signs via public URL.
    link = models.ForeignKey(
        RedemptionParticipantLink,
        on_delete=models.PROTECT,
        related_name="attempts",
        null=True,
        blank=True,
        verbose_name="Link do participante",
    )
    # Contract function targeted by this attempt.
    kind = models.CharField("Ação", max_length=24, choices=Kind.choices)
    # Expected EVM signer validated against the submitted transaction.
    sender_address = models.CharField("Carteira que envia", max_length=42)
    # Exact ABI-encoded calldata prepared server-side to prevent client tampering.
    prepared_data = models.TextField(
        "Calldata preparada",
        help_text="Payload ABI imutável conferido contra a transação transmitida pela carteira.",
    )
    # Structured arguments and expected event values used by confirmation reconciliation.
    expected_arguments = models.JSONField(
        "Argumentos e snapshot esperados",
        help_text="Parâmetros esperados na validação dos eventos on-chain.",
    )
    # Timestamp recorded when MetaMask submission is triggered from the client.
    submission_started_at = models.DateTimeField(
        "Envio iniciado em",
        null=True,
        blank=True,
    )
    # Ensures at most one active in-flight attempt exists per action on a redemption.
    is_open = models.BooleanField("Tentativa aberta", default=True)

    class Meta:
        """Prevent concurrent in-flight attempts for the same redemption action."""

        ordering = ("-created_at", "-pk")
        verbose_name = "tentativa de transação do resgate"
        verbose_name_plural = "tentativas de transação dos resgates"
        constraints = [
            models.UniqueConstraint(
                fields=("redemption", "kind"),
                condition=Q(is_open=True),
                name="uniq_open_redemption_action",
            ),
        ]

    def _validate_actor_and_link(self) -> None:
        """Ensure link, user and signer rules match the attempt kind."""

        if self.kind in self._OPERATOR_ONLY_KINDS:
            if self.link_id is not None:
                raise ValidationError("Ações operacionais não podem estar ligadas a link público.")
            if self.requested_by_id is None:
                raise ValidationError("Ações operacionais exigem um usuário autenticado.")

        if self.kind == self.Kind.REQUEST:
            if self.requested_by_id is None and self.link_id is None:
                raise ValidationError(
                    "A solicitação exige um usuário autenticado ou um link de participante."
                )
            if self.redemption_id and self.sender_address != self.redemption.holder_address:
                raise ValidationError(
                    "A solicitação de resgate deve ser assinada pela carteira do detentor."
                )

        if self.link_id is not None:
            if self.kind not in self._LINK_ELIGIBLE_KINDS:
                raise ValidationError("Somente ações do participante podem usar link público.")
            if self.redemption_id and self.link.redemption_id != self.redemption_id:
                raise ValidationError("O link informado pertence a outro resgate.")
            expected_purpose = (
                RedemptionParticipantLink.Purpose.REQUEST_REDEMPTION
                if self.kind == self.Kind.REQUEST
                else RedemptionParticipantLink.Purpose.CANCEL_REQUEST
            )
            if self.link.purpose != expected_purpose:
                raise ValidationError("A finalidade do link não corresponde à ação da tentativa.")

    def _validate_transaction_alignment(self) -> None:
        """Ensure the linked BlockchainTransaction matches scope and terminal flags."""

        record = self.transaction if self.transaction_id else None
        if record is None or not self.redemption_id:
            return

        if (
            record.operation_type != REDEMPTION_OPERATION_TYPE
            or record.company_id != self.redemption.company_id
            or record.network_id != self.redemption.network_id
            or record.contract_id != self.redemption.soja_coin_id
            or record.sender_address != self.sender_address
        ):
            raise ValidationError(
                "A transação blockchain precisa corresponder ao resgate, rede, contrato e carteira."
            )
        if self.submission_started_at is None and record.status != BlockchainTransaction.Status.PREPARED:
            raise ValidationError(
                "Uma transação transmitida exige o horário de início do envio salvo."
            )
        if record.status in {
            BlockchainTransaction.Status.CONFIRMED,
            BlockchainTransaction.Status.FAILED,
            BlockchainTransaction.Status.REORGED,
        } and self.is_open:
            raise ValidationError("Uma tentativa encerrada na blockchain não pode seguir aberta.")

    def clean(self) -> None:
        """Validate calldata format, signer alignment, transaction link and immutability."""

        super().clean()
        self.sender_address = normalize_wallet_address(self.sender_address)
        self.prepared_data = (self.prepared_data or "").strip().lower()
        
        if not is_valid_wallet_address(self.sender_address):
            raise ValidationError({"sender_address": "A carteira que envia é inválida."})
        if not _HEX_DATA_RE.fullmatch(self.prepared_data):
            raise ValidationError({"prepared_data": "A calldata preparada é inválida."})
        if not isinstance(self.expected_arguments, dict):
            raise ValidationError({"expected_arguments": "Os argumentos esperados são inválidos."})

        self._validate_actor_and_link()
        self._validate_transaction_alignment()

        if self.pk:
            previous = type(self).objects.get(pk=self.pk)
            immutable_fields = (
                "redemption_id",
                "transaction_id",
                "requested_by_id",
                "link_id",
                "kind",
                "sender_address",
                "prepared_data",
                "expected_arguments",
            )
            if any(getattr(previous, field) != getattr(self, field) for field in immutable_fields):
                raise ValidationError("Os dados preparados de uma tentativa são imutáveis.")
            if previous.submission_started_at and previous.submission_started_at != self.submission_started_at:
                raise ValidationError("O horário de início do envio não pode ser alterado.")
            if not previous.is_open and self.is_open:
                raise ValidationError("Uma tentativa encerrada não pode ser reaberta.")

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Normalize and validate immutable attempt state before persistence."""

        self.sender_address = normalize_wallet_address(self.sender_address)
        self.prepared_data = (self.prepared_data or "").strip().lower()
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Preserve submitted, rejected and confirmed transaction attempts."""

        raise ValidationError("As tentativas de resgate não podem ser apagadas.")

    @property
    def status(self) -> str:
        """Expose the canonical BlockchainTransaction lifecycle status."""

        return self.transaction.status

    def __str__(self) -> str:
        """Return an admin-friendly summary of the attempted action."""

        return f"{self.get_kind_display()} — Resgate #{self.redemption.chain_redemption_id or self.redemption_id}"
