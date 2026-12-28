from typing import Any, NoReturn
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from utils.identifiers import (
    is_valid_bytes32_hash,
    is_valid_cnpj,
    is_valid_transaction_hash,
    is_valid_wallet_address,
    normalize_cnpj,
    normalize_transaction_hash,
    normalize_wallet_address,
)


class TimestampedModel(models.Model):
    """Abstract base that gives every persisted record audit timestamps."""

    # Timestamp set once when this record is first inserted.
    created_at = models.DateTimeField("Criada em", auto_now_add=True)
    # Timestamp refreshed whenever this record is saved by Django.
    updated_at = models.DateTimeField("Atualizada em", auto_now=True)

    class Meta:
        abstract = True


class ImmutableHistoryQuerySet(models.QuerySet):
    """QuerySet that cannot remove or mutate an audit record in bulk."""

    def delete(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Reject bulk deletion so history cannot disappear accidentally."""

        raise ValidationError("History records cannot be deleted.")

    def update(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Reject bulk updates so an audit record remains immutable."""

        raise ValidationError("History records cannot be updated.")

    def bulk_update(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Reject bulk updates for the same reason as ``update``."""

        raise ValidationError("History records cannot be updated.")


class ImmutableHistoryManager(models.Manager):
    """Manager used by records that must be append-only."""

    def get_queryset(self) -> ImmutableHistoryQuerySet:
        """Return a queryset that rejects destructive bulk operations."""

        return ImmutableHistoryQuerySet(self.model, using=self._db)


class ImmutableHistoryModel(TimestampedModel):
    """Append-only base for local audit records."""

    objects = ImmutableHistoryManager()

    class Meta:
        abstract = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Allow creation only and validate the complete audit record."""

        if not self._state.adding:
            raise ValidationError("History records cannot be updated.")
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(
        self,
        using: str | None = None,
        keep_parents: bool = False,
    ) -> tuple[int, dict[str, int]]:
        """Reject deletion of an individual audit record."""

        raise ValidationError("History records cannot be deleted.")


class Company(TimestampedModel):
    """A SaaS customer workspace, isolated from other workspaces.

    Workspaces exist as either a single-owner Personal Account (``PERSONAL``,
    with ``cnpj=None``) or a multi-user Business Account (``COMPANY``, with a
    canonical 14-character CNPJ). Full validation runs through ``full_clean()``,
    which Django forms and the Django Admin call before saving.
    """

    class WorkspaceType(models.TextChoices):
        """Distinguishes individual self-service workspaces from corporate accounts."""

        PERSONAL = "personal", _("Conta Pessoal")
        COMPANY = "company", _("Conta Empresarial")

    # Distinguishes single-owner personal accounts from corporate accounts.
    workspace_type = models.CharField(
        "Tipo de conta",
        max_length=16,
        choices=WorkspaceType.choices,
        default=WorkspaceType.COMPANY,
    )
    # Guarantees at most one active Personal Account per user at DB level.
    personal_owner = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="personal_workspace",
        verbose_name="Titular da conta pessoal",
    )
    # Registered legal name used in official and contractual records.
    legal_name = models.CharField("Razão social", max_length=200)
    # Optional public-facing name used in the SaaS interface.
    trade_name = models.CharField("Nome fantasia", max_length=200, blank=True)
    # Unique corporate identifier (normalized 14 chars). Always NULL for PERSONAL workspaces.
    cnpj = models.CharField(
        "CNPJ",
        max_length=18,
        null=True,
        blank=True,
        default=None,
        help_text="Pode ser informado com ou sem pontuação; será armazenado normalizado.",
    )
    # Disabled companies keep their records but cannot operate in the SaaS.
    active = models.BooleanField("Ativa", default=True)

    class Meta:
        ordering = ["legal_name"]
        verbose_name = "empresa"
        verbose_name_plural = "empresas"
        constraints = [
            # Conditional uniqueness lets multiple PERSONAL accounts keep cnpj=NULL
            # while still enforcing global uniqueness across non-empty corporate CNPJs.
            models.UniqueConstraint(
                fields=("cnpj",),
                condition=Q(cnpj__isnull=False) & ~Q(cnpj=""),
                name="uniq_company_non_empty_cnpj",
            ),
            # Enforces the workspace identity invariant even on direct save()/bulk calls:
            # PERSONAL owns personal_owner with cnpj=NULL; COMPANY owns non-empty cnpj without personal_owner.
            models.CheckConstraint(
                condition=(
                    Q(
                        workspace_type="personal",
                        personal_owner__isnull=False,
                        cnpj__isnull=True,
                    )
                    | (
                        Q(
                            workspace_type="company",
                            personal_owner__isnull=True,
                            cnpj__isnull=False,
                        )
                        & ~Q(cnpj="")
                    )
                ),
                name="company_workspace_identity_valid",
            ),
        ]

    def clean(self) -> None:
        """Validate workspace identity rules and normalize corporate CNPJs."""
        super().clean()
        if self.workspace_type == self.WorkspaceType.PERSONAL:
            normalized = normalize_cnpj(self.cnpj or "")
            # Reject arbitrary/fake strings passed to a Personal Account instead of silently dropping them.
            if normalized:
                raise ValidationError(
                    {"cnpj": "Contas pessoais não devem possuir CNPJ."}
                )
            self.cnpj = None
            if not self.personal_owner_id:
                raise ValidationError(
                    {"personal_owner": "Uma conta pessoal precisa de um usuário titular."}
                )
            return

        if self.personal_owner_id is not None:
            raise ValidationError(
                {"personal_owner": "Contas empresariais não podem possuir titular de conta pessoal."}
            )
        self.cnpj = normalize_cnpj(self.cnpj or "")
        if len(self.cnpj) != 14 or not is_valid_cnpj(self.cnpj):
            raise ValidationError({"cnpj": "Informe um CNPJ válido com 14 caracteres."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Keep the CNPJ normalized for direct saves as well.

        Code that does not use a ModelForm or the Django Admin should call
        ``full_clean()`` before ``save()`` to run full validation.
        """
        if self.workspace_type == self.WorkspaceType.PERSONAL:
            if self.cnpj is not None:
                normalized = normalize_cnpj(self.cnpj)
                self.cnpj = normalized or None
        else:
            self.cnpj = normalize_cnpj(self.cnpj or "")
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        name = self.trade_name or self.legal_name
        if self.workspace_type == self.WorkspaceType.PERSONAL or not self.cnpj:
            return name
        return f"{name} ({self.cnpj})"


class CompanyMembership(TimestampedModel):
    """Connect a Django user to one company without sharing company scope."""

    class VisibilityScope(models.TextChoices):
        """Controls which records inside the company a member can view."""

        ALL_UNITS = "all_units", _("Tudo da empresa")
        SELECTED_UNITS = "selected_units", _("Só das unidades marcadas")
        OWN_RECORDS = "own_records", _("Só registros sob sua responsabilidade")

    # Company that owns this membership and all records accessed through it.
    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="memberships",
        verbose_name="Empresa",
    )
    # Django account that receives this company's SaaS access.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="company_memberships",
        verbose_name="Usuário",
    )
    # Visibility scope inside the company (all units, assigned units, or own records).
    visibility_scope = models.CharField(
        "Visibilidade na empresa",
        max_length=24,
        choices=VisibilityScope.choices,
        default=VisibilityScope.SELECTED_UNITS,
    )
    # Simplified module permissions configured directly per member.
    can_manage_producers = models.BooleanField(
        "Cadastrar e editar produtores",
        default=False,
    )
    can_manage_orders = models.BooleanField(
        "Fazer pedidos",
        default=False,
    )
    can_manage_cprs = models.BooleanField(
        "Fazer CPR",
        default=False,
    )
    can_manage_contracts = models.BooleanField(
        "Fazer contratos com trading",
        default=False,
    )
    can_receive_grains = models.BooleanField(
        "Receber grãos no armazém (NF-e e romaneio)",
        default=False,
    )
    # Deactivation removes application access without deleting the audit trail.
    active = models.BooleanField("Ativo", default=True)

    class Meta:
        ordering = ["company", "user"]
        verbose_name = "vínculo com empresa"
        verbose_name_plural = "vínculos com empresas"
        constraints = [
            models.UniqueConstraint(
                fields=("company", "user"),
                name="uniq_company_membership_user",
            ),
        ]

    def clean(self) -> None:
        """Prevent secondary or non-owner memberships inside Personal Accounts."""
        super().clean()
        if (
            self.company_id
            and self.company.workspace_type == Company.WorkspaceType.PERSONAL
            and self.user_id != self.company.personal_owner_id
        ):
            raise ValidationError(
                {
                    "user": (
                        "Contas pessoais permitem apenas o usuário titular. "
                        "Migre para Conta Empresarial para adicionar membros."
                    )
                }
            )

    def __str__(self):
        return f"{self.user} — {self.company}"


class MembershipRole(TimestampedModel):
    """Assign one or more SaaS functions to a company membership."""

    class Role(models.TextChoices):
        # Company-level administrator who manages staff and configuration.
        ADMINISTRATOR = "administrator", _("Administrator")
        # Legacy operational roles retained for backwards migration compatibility.
        REGISTRATION = "registration", _("Registration operator")
        RECEIVING = "receiving", _("Receiving operator")

    # Membership to which this role belongs.
    membership = models.ForeignKey(
        CompanyMembership,
        on_delete=models.PROTECT,
        related_name="roles",
        verbose_name="Vínculo",
    )
    # SaaS function assigned to the membership.
    role = models.CharField("Função", max_length=32, choices=Role.choices)
    
    # Inactive roles remain stored for audit but grant no application access.
    active = models.BooleanField("Ativa", default=True)
    
    # User who granted or last re-granted this role.
    # Nullable strictly for self-provisioned founder / Personal Account bootstrap;
    # team-member role grants continue requiring an explicit actor (and non-self grantor).
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="granted_membership_roles",
        verbose_name="Concedida por",
        null=True,
        blank=True,
    )
    
    # Time at which an inactive role was revoked; null while active.
    revoked_at = models.DateTimeField("Revogada em", null=True, blank=True)

    class Meta:
        ordering = ["membership", "role"]
        verbose_name = "função do vínculo"
        verbose_name_plural = "funções dos vínculos"
        constraints = [
            models.UniqueConstraint(
                fields=("membership", "role"),
                condition=Q(active=True),
                name="uniq_active_membership_role",
            ),
            # Only founder administrator bootstrap may omit granted_by.
            models.CheckConstraint(
                condition=Q(granted_by__isnull=False) | Q(role="administrator"),
                name="membership_role_null_grantor_admin_only",
            ),
        ]

    def clean(self) -> None:
        """Keep the active flag, founder grantor invariant, and revocation timestamp consistent."""
        super().clean()
        if self.granted_by_id is None and self.role != self.Role.ADMINISTRATOR:
            raise ValidationError(
                {"granted_by": "Somente o papel inicial de administrador pode ser criado sem concedente."}
            )
        if self.membership_id and self.granted_by_id:
            if self.membership.user_id == self.granted_by_id:
                raise ValidationError(
                    {"granted_by": "A user cannot grant a function to themselves."}
                )
        if self.active:
            self.revoked_at = None
        
        elif self.revoked_at is None:
            self.revoked_at = timezone.now()

    def save(self, *args, **kwargs):
        """Validate the grant and preserve revocation history."""
        self.full_clean()
        if self.active:
            self.revoked_at = None
        elif self.revoked_at is None:
            self.revoked_at = timezone.now()
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.membership} — {self.get_role_display()}"


class Unit(TimestampedModel):
    """A warehouse or other registered physical unit of a company."""

    class BrazilianState(models.TextChoices):
        """Brazilian state abbreviations accepted by the unit address form."""

        AC = "AC", "Acre"
        AL = "AL", "Alagoas"
        AP = "AP", "Amapá"
        AM = "AM", "Amazonas"
        BA = "BA", "Bahia"
        CE = "CE", "Ceará"
        DF = "DF", "Distrito Federal"
        ES = "ES", "Espírito Santo"
        GO = "GO", "Goiás"
        MA = "MA", "Maranhão"
        MT = "MT", "Mato Grosso"
        MS = "MS", "Mato Grosso do Sul"
        MG = "MG", "Minas Gerais"
        PA = "PA", "Pará"
        PB = "PB", "Paraíba"
        PR = "PR", "Paraná"
        PE = "PE", "Pernambuco"
        PI = "PI", "Piauí"
        RJ = "RJ", "Rio de Janeiro"
        RN = "RN", "Rio Grande do Norte"
        RS = "RS", "Rio Grande do Sul"
        RO = "RO", "Rondônia"
        RR = "RR", "Roraima"
        SC = "SC", "Santa Catarina"
        SP = "SP", "São Paulo"
        SE = "SE", "Sergipe"
        TO = "TO", "Tocantins"

    # Company that owns this unit and its operational history.
    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="units",
        verbose_name="Empresa",
    )
    # Human-readable name shown in the SaaS.
    name = models.CharField("Nome", max_length=200)

    # Legacy internal identifier; auto-generated from CNPJ when omitted by the form.
    code = models.CharField("Código", max_length=64, blank=True)

    # Structured location fields support both urban addresses and rural references.
    postal_code = models.CharField("CEP", max_length=8, blank=True)
    state = models.CharField(
        "Estado",
        max_length=2,
        choices=BrazilianState.choices,
        blank=True,
    )
    municipality = models.CharField("Município", max_length=150, blank=True)
    neighborhood = models.CharField("Bairro ou localidade", max_length=150, blank=True)
    street_address = models.CharField("Endereço", max_length=255, blank=True)
    # A text value is intentional: rural sites may use S/N, a kilometer marker, etc.
    address_number = models.CharField("Número ou referência", max_length=64, blank=True)
    latitude = models.DecimalField(
        "Latitude",
        max_digits=8,
        decimal_places=6,
        null=True,
        blank=True,
        validators=(MinValueValidator(-90), MaxValueValidator(90)),
    )
    longitude = models.DecimalField(
        "Longitude",
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        validators=(MinValueValidator(-180), MaxValueValidator(180)),
    )
    contact_email = models.EmailField("E-mail da unidade", max_length=254, blank=True)
    contact_phone = models.CharField("Telefone da unidade", max_length=32, blank=True)

    # Canonical CNPJ uniquely identifies the unit throughout the SaaS.
    cnpj = models.CharField("CNPJ da unidade", max_length=14, unique=True)

    # State registration entered in the form and included in its hash.
    state_registration = models.CharField(
        "Inscrição estadual",
        max_length=32,
        blank=True,
    )

    # Keccak-256 of the canonical registration fields sent to the unit registry.
    registration_hash = models.CharField(
        "Hash do registro",
        max_length=66,
        blank=True,
        editable=False,
    )

    # Inactive units remain queryable but cannot receive new operations.
    active = models.BooleanField("Ativa", default=True)

    # Distinguishes commercial branch offices from units with own grain storage.
    is_warehouse = models.BooleanField("Possui armazém próprio", default=False)

    # Unit ID returned by the on-chain unit registry after confirmation.
    chain_unit_id = models.PositiveBigIntegerField(
        "ID da unidade na rede",
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ["company", "name"]
        verbose_name = "unidade"
        verbose_name_plural = "unidades"
        constraints = [
            models.CheckConstraint(
                condition=Q(cnpj__regex=r"^[A-Z0-9]{12}[0-9]{2}$"),
                name="unit_cnpj_canonical_format",
            ),
            models.UniqueConstraint(
                fields=("company", "code"),
                name="uniq_company_unit_code",
            ),
            models.UniqueConstraint(
                fields=("company", "chain_unit_id"),
                condition=Q(chain_unit_id__isnull=False),
                name="uniq_company_chain_unit",
            ),
            models.CheckConstraint(
                condition=(
                    Q(latitude__isnull=True, longitude__isnull=True)
                    | Q(latitude__isnull=False, longitude__isnull=False)
                ),
                name="unit_coordinates_both_or_none",
            ),
            models.CheckConstraint(
                condition=Q(latitude__isnull=True)
                | Q(latitude__gte=-90, latitude__lte=90),
                name="unit_latitude_in_range",
            ),
            models.CheckConstraint(
                condition=Q(longitude__isnull=True)
                | Q(longitude__gte=-180, longitude__lte=180),
                name="unit_longitude_in_range",
            ),
        ]

    def _resolved_internal_code(self) -> str:
        """Preserve an explicit code or derive an internal unique value from CNPJ."""
        explicit = (self.code or "").strip().upper()
        if explicit:
            return explicit
        if self.cnpj:
            return f"U-{self.cnpj}"
        return f"U-{uuid4().hex[:12].upper()}"

    def clean(self) -> None:
        """Normalize unit identifiers, enforce corporate workspace, and validate coordinates."""
        super().clean()
        if (
            self.company_id
            and self.company.workspace_type == Company.WorkspaceType.PERSONAL
        ):
            raise ValidationError(
                "Contas pessoais não permitem cadastrar unidades ou armazéns. "
                "Migre para Conta Empresarial para continuar."
            )
        self.cnpj = normalize_cnpj(self.cnpj or "")
        self.code = self._resolved_internal_code()
        self.postal_code = "".join(
            character
            for character in (self.postal_code or "")
            if character in "0123456789"
        )
        self.state = (self.state or "").strip().upper()
        self.municipality = " ".join((self.municipality or "").split())
        self.neighborhood = " ".join((self.neighborhood or "").split())
        self.street_address = " ".join((self.street_address or "").split())
        self.address_number = " ".join((self.address_number or "").split())
        self.contact_email = (self.contact_email or "").strip()
        self.contact_phone = (self.contact_phone or "").strip()

        if self.postal_code and len(self.postal_code) != 8:
            raise ValidationError({"postal_code": "Informe um CEP com oito dígitos."})

        if (self.latitude is None) != (self.longitude is None):
            raise ValidationError(
                {
                    "latitude": "Informe latitude e longitude juntas.",
                    "longitude": "Informe latitude e longitude juntas.",
                }
            )

        if not is_valid_cnpj(self.cnpj):
            raise ValidationError({"cnpj": "Informe um CNPJ válido."})

        self.registration_hash = (self.registration_hash or "").strip().lower()
        if self.registration_hash and not is_valid_bytes32_hash(self.registration_hash):
            raise ValidationError(
                {"registration_hash": "Informe uma hash hexadecimal de 32 bytes válida."}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Keep identifiers normalized for direct saves as well."""
        self.cnpj = normalize_cnpj(self.cnpj or "")
        self.code = self._resolved_internal_code()
        self.postal_code = "".join(
            character
            for character in (self.postal_code or "")
            if character in "0123456789"
        )
        self.state = (self.state or "").strip().upper()
        self.municipality = " ".join((self.municipality or "").split())
        self.neighborhood = " ".join((self.neighborhood or "").split())
        self.street_address = " ".join((self.street_address or "").split())
        self.address_number = " ".join((self.address_number or "").split())
        self.contact_email = (self.contact_email or "").strip()
        self.contact_phone = (self.contact_phone or "").strip()
        self.registration_hash = (self.registration_hash or "").strip().lower()
        return super().save(*args, **kwargs)

    @property
    def has_coordinates(self) -> bool:
        """Return whether a complete map point is stored for the unit."""
        return self.latitude is not None and self.longitude is not None

    @property
    def formatted_postal_code(self) -> str:
        """Format the canonical eight-digit postal code for display."""
        if len(self.postal_code) != 8:
            return self.postal_code
        return f"{self.postal_code[:5]}-{self.postal_code[5:]}"

    @property
    def formatted_address(self) -> str:
        """Return a readable unit address without repeating the unit name."""
        street_part = ", ".join(p for p in (self.street_address, self.address_number) if p)
        place_part = " — ".join(p for p in (street_part, self.neighborhood) if p)
        city_uf = "/".join(p for p in (self.municipality, self.state) if p)
        cep_part = f"CEP {self.formatted_postal_code}" if self.postal_code else ""
        return " · ".join(p for p in (place_part, city_uf, cep_part) if p)

    def __str__(self) -> str:
        return self.name


class UnitAccess(TimestampedModel):
    """Grant a membership scoped access to one physical unit."""

    # Staff membership receiving this unit-level grant.
    membership = models.ForeignKey(
        CompanyMembership,
        on_delete=models.PROTECT,
        related_name="unit_accesses",
        verbose_name="Vínculo",
    )
    # Unit to which the grant applies.
    unit = models.ForeignKey(
        Unit,
        on_delete=models.PROTECT,
        related_name="access_grants",
        verbose_name="Unidade",
    )
    # Allows reading data without authorizing an operational blockchain call.
    can_view = models.BooleanField("Pode visualizar", default=False)
    # Allows preparation of receiving operations in the SaaS; the wallet rule is separate.
    can_receive = models.BooleanField("Pode receber", default=False)
    # Allows preparation of issuance operations in the SaaS; the wallet rule is separate.
    can_issue = models.BooleanField("Pode emitir", default=False)
    # Allows reading and submitting audit records for this unit.
    can_audit = models.BooleanField("Pode auditar", default=False)
    # Allows authorizing withdrawal requests in the SaaS; the wallet rule is separate.
    can_authorize_withdrawal = models.BooleanField("Pode autorizar retiradas", default=False)
    # Allows completing withdrawals and burning SJC in the SaaS; the wallet rule is separate.
    can_complete_withdrawal = models.BooleanField("Pode concluir retiradas", default=False)
    # Inactive grants are preserved but do not authorize application actions.
    active = models.BooleanField("Ativo", default=True)

    class Meta:
        ordering = ["unit", "membership"]
        verbose_name = "acesso à unidade"
        verbose_name_plural = "acessos às unidades"
        constraints = [
            models.UniqueConstraint(
                fields=("membership", "unit"),
                name="uniq_membership_unit_access",
            ),
        ]

    def clean(self):
        """Prevent a membership from crossing company boundaries."""
        super().clean()
        if self.membership_id and self.unit_id:
            if self.membership.company_id != self.unit.company_id:
                raise ValidationError(
                    "O vínculo e a unidade devem pertencer à mesma empresa."
                )

    def save(self, *args, **kwargs):
        """Validate the company boundary on every persistence path."""

        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.membership} — {self.unit}"


class CompanyInvitation(TimestampedModel):
    """Store a company-scoped invitation until its recipient accepts it.

    Only a SHA-256 digest of the one-time token is persisted. The plaintext
    token is generated by the invitation service and is used only to build the
    test email sent through Django's console email backend.
    """

    class Status(models.TextChoices):
        """Lifecycle states for an invitation record."""

        PENDING = "pending", _("Pending")
        ACCEPTED = "accepted", _("Accepted")
        REVOKED = "revoked", _("Revoked")
        EXPIRED = "expired", _("Expired")

    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="invitations",
        verbose_name="Empresa",
    )
    email = models.EmailField("E-mail", max_length=254)
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="company_invitations_sent",
        verbose_name="Convidado por",
    )
    token_digest = models.CharField(
        "Hash do token",
        max_length=64,
        unique=True,
        editable=False,
    )
    status = models.CharField(
        "Situação",
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
    )
    expires_at = models.DateTimeField("Expira em")
    email_sent_at = models.DateTimeField("E-mail impresso em", null=True, blank=True)
    accepted_at = models.DateTimeField("Aceito em", null=True, blank=True)
    accepted_membership = models.ForeignKey(
        CompanyMembership,
        on_delete=models.PROTECT,
        related_name="accepted_invitations",
        verbose_name="Vínculo criado pelo aceite",
        null=True,
        blank=True,
    )
    revoked_at = models.DateTimeField("Revogado em", null=True, blank=True)
    expired_at = models.DateTimeField("Expirado em", null=True, blank=True)
    visibility_scope = models.CharField(
        "Visibilidade na empresa",
        max_length=24,
        choices=CompanyMembership.VisibilityScope.choices,
        default=CompanyMembership.VisibilityScope.SELECTED_UNITS,
    )
    is_admin = models.BooleanField(
        "Também administra a empresa, unidades e equipe",
        default=False,
    )
    can_manage_producers = models.BooleanField(
        "Cadastrar e editar produtores",
        default=False,
    )
    can_manage_orders = models.BooleanField(
        "Fazer pedidos",
        default=False,
    )
    can_manage_cprs = models.BooleanField(
        "Fazer CPR",
        default=False,
    )
    can_manage_contracts = models.BooleanField(
        "Fazer contratos com trading",
        default=False,
    )
    can_receive_grains = models.BooleanField(
        "Receber grãos no armazém (NF-e e romaneio)",
        default=False,
    )

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "convite de equipe"
        verbose_name_plural = "convites de equipe"
        constraints = [
            models.UniqueConstraint(
                fields=("company", "email"),
                condition=Q(status="pending"),
                name="uniq_pending_invite_email",
            ),
        ]
        indexes = [
            models.Index(
                fields=("company", "status", "expires_at"),
                name="company_invite_status_expiry",
            ),
        ]

    def clean(self) -> None:
        """Normalize the recipient and keep lifecycle timestamps consistent."""

        super().clean()
        if (
            self.company_id
            and self.company.workspace_type == Company.WorkspaceType.PERSONAL
        ):
            raise ValidationError(
                "Contas pessoais não permitem convites de equipe. "
                "Migre para Conta Empresarial para adicionar membros."
            )
        self.email = (self.email or "").strip().casefold()
        self.token_digest = (self.token_digest or "").strip().lower()
        if len(self.token_digest) != 64 or any(
            character not in "0123456789abcdef" for character in self.token_digest
        ):
            raise ValidationError({"token_digest": "Informe um digest SHA-256 hexadecimal válido."})

        if self.status == self.Status.ACCEPTED:
            if self.accepted_at is None or self.accepted_membership_id is None:
                raise ValidationError(
                    "Um convite aceito deve apontar para o vínculo criado no aceite."
                )
            if self.accepted_membership.company_id != self.company_id:
                raise ValidationError(
                    {"accepted_membership": "O vínculo aceito deve pertencer à mesma empresa."}
                )
        elif self.accepted_at is not None or self.accepted_membership_id is not None:
            raise ValidationError(
                "Somente convites aceitos podem ter vínculo e data de aceite."
            )

        if self.status == self.Status.REVOKED and self.revoked_at is None:
            raise ValidationError({"revoked_at": "Informe quando o convite foi revogado."})
        if self.status != self.Status.REVOKED and self.revoked_at is not None:
            raise ValidationError("Somente convites revogados podem ter data de revogação.")
        if self.status == self.Status.EXPIRED and self.expired_at is None:
            raise ValidationError({"expired_at": "Informe quando o convite expirou."})
        if self.status != self.Status.EXPIRED and self.expired_at is not None:
            raise ValidationError("Somente convites expirados podem ter data de expiração.")

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Normalize and validate the invitation before persisting it."""

        self.email = (self.email or "").strip().casefold()
        self.token_digest = (self.token_digest or "").strip().lower()
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.email} — {self.company} ({self.get_status_display()})"


class CompanyInvitationUnitAccess(TimestampedModel):
    """Capture the initial SaaS permissions selected for one invited unit."""

    invitation = models.ForeignKey(
        CompanyInvitation,
        on_delete=models.PROTECT,
        related_name="unit_accesses",
        verbose_name="Convite",
    )
    unit = models.ForeignKey(
        Unit,
        on_delete=models.PROTECT,
        related_name="invitation_accesses",
        verbose_name="Unidade",
    )
    can_view = models.BooleanField("Pode visualizar", default=True)
    can_receive = models.BooleanField("Pode registrar recebimentos", default=False)
    can_issue = models.BooleanField("Pode criar emissões", default=False)
    can_audit = models.BooleanField("Pode registrar auditorias", default=False)
    can_authorize_withdrawal = models.BooleanField("Pode autorizar retiradas", default=False)
    can_complete_withdrawal = models.BooleanField("Pode concluir retiradas", default=False)

    class Meta:
        ordering = ["unit__name"]
        verbose_name = "acesso inicial do convite à unidade"
        verbose_name_plural = "acessos iniciais do convite às unidades"
        constraints = [
            models.UniqueConstraint(
                fields=("invitation", "unit"),
                name="uniq_invite_unit_access",
            ),
            models.CheckConstraint(
                condition=(
                    Q(can_view=True)
                    | Q(can_receive=True)
                    | Q(can_issue=True)
                    | Q(can_audit=True)
                    | Q(can_authorize_withdrawal=True)
                    | Q(can_complete_withdrawal=True)
                ),
                name="invite_unit_access_has_perm",
            ),
        ]

    def clean(self) -> None:
        """Keep each invited unit inside the invitation's company."""

        super().clean()
        if self.invitation_id and self.unit_id:
            if self.invitation.company_id != self.unit.company_id:
                raise ValidationError(
                    "A unidade e o convite devem pertencer à mesma empresa."
                )
            if self._state.adding and not self.unit.active:
                raise ValidationError({"unit": "Não é possível convidar acesso a uma unidade inativa."})
        if not any((
            self.can_view,
            self.can_receive,
            self.can_issue,
            self.can_audit,
            self.can_authorize_withdrawal,
            self.can_complete_withdrawal,
        )):
            raise ValidationError("Selecione ao menos uma permissão para a unidade.")

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Validate the invitation and unit scope before saving the grant."""

        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.invitation.email} — {self.unit}"


class CompanyInvitationRole(TimestampedModel):
    """Record each company-level role that will be granted after acceptance."""

    invitation = models.ForeignKey(
        CompanyInvitation,
        on_delete=models.PROTECT,
        related_name="roles",
        verbose_name="Convite",
    )
    role = models.CharField(
        "Função",
        max_length=32,
        choices=MembershipRole.Role.choices,
    )

    class Meta:
        ordering = ["role"]
        verbose_name = "função inicial do convite"
        verbose_name_plural = "funções iniciais do convite"
        constraints = [
            models.UniqueConstraint(
                fields=("invitation", "role"),
                name="uniq_invitation_role",
            ),
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Validate the role choice before storing it with the invitation."""

        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.invitation.email} — {self.get_role_display()}"


class AccessChange(ImmutableHistoryModel):
    """Immutable-style audit record for SaaS and wallet access changes."""

    class Action(models.TextChoices):
        # A company membership was created or reactivated.
        MEMBERSHIP_GRANTED = "membership_granted", _("Membership granted")
        # A company membership was deactivated.
        MEMBERSHIP_REVOKED = "membership_revoked", _("Membership revoked")
        # A role was granted to a membership.
        ROLE_GRANTED = "role_granted", _("Role granted")
        # A role was revoked from a membership.
        ROLE_REVOKED = "role_revoked", _("Role revoked")
        # Unit-level SaaS access flags changed.
        UNIT_ACCESS_UPDATED = "unit_access_updated", _("Unit access updated")
        # An on-chain wallet permission mask changed or was synchronized.
        WALLET_PERMISSION_UPDATED = "wallet_permission_updated", _("Wallet permission updated")
        # A Personal Account workspace was upgraded to a Business Account.
        WORKSPACE_MIGRATED = "workspace_migrated", _("Workspace migrated to business")
        # Portfolio ownership (responsible_user) was reassigned inside a Business Account.
        PORTFOLIO_TRANSFERRED = "portfolio_transferred", _("Portfolio transferred")

    # Company scope used to prevent cross-company audit records.
    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="access_changes",
        verbose_name="Empresa",
    )
    
    # Membership affected by this access event.
    membership = models.ForeignKey(
        CompanyMembership,
        on_delete=models.PROTECT,
        related_name="access_changes",
        verbose_name="Vínculo",
    )
    
    # Optional unit scope for unit-specific changes.
    unit = models.ForeignKey(
        Unit,
        on_delete=models.PROTECT,
        related_name="access_changes",
        verbose_name="Unidade",
        null=True,
        blank=True,
    )
    
    # Django user who initiated or recorded the change.
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="performed_access_changes",
        verbose_name="Responsável",
    )
    
    # Kind of access change represented by this record.
    action = models.CharField("Ação", max_length=40, choices=Action.choices)
    
    # Previous serialized values, kept for an auditable before/after view.
    previous_value = models.JSONField("Valor anterior", default=dict, blank=True)
    
    # New serialized values, kept for an auditable before/after view.
    new_value = models.JSONField("Novo valor", default=dict, blank=True)
    
    # Blockchain transaction hash when this event tracks an on-chain change.
    transaction = models.CharField("Transação", max_length=66, blank=True)
    
    # Business time of the access event; unlike updated_at, it is not refreshed on edits.
    occurred_at = models.DateTimeField("Ocorrido em", default=timezone.now)

    class Meta:
        ordering = ["-occurred_at"]
        verbose_name = "alteração de acesso"
        verbose_name_plural = "alterações de acesso"
        indexes = [
            models.Index(fields=("company", "occurred_at"), name="access_change_company_time"),
            models.Index(fields=("membership", "occurred_at"), name="access_change_member_time"),
        ]

    def clean(self) -> None:
        """Ensure the recorded company matches the affected objects."""
        super().clean()
        self.transaction = normalize_transaction_hash(self.transaction)
        if self.transaction and not is_valid_transaction_hash(self.transaction):
            raise ValidationError({"transaction": "Informe um hash de transação válido."})
        if self.membership_id and self.company_id:
            if self.membership.company_id != self.company_id:
                raise ValidationError(
                    "O vínculo do histórico deve pertencer à empresa informada."
                )
        if self.unit_id and self.company_id:
            if self.unit.company_id != self.company_id:
                raise ValidationError(
                    "A unidade do histórico deve pertencer à empresa informada."
                )

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Keep an optional transaction hash normalized for direct saves."""
        self.transaction = normalize_transaction_hash(self.transaction)
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.get_action_display()} — {self.company}"
