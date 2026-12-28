"""Tests for ExecutionContext, permissive BaseDomainToolkit, and thin tool helpers."""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from pydantic import Field, ValidationError

from agents.exceptions import (
    DEFAULT_NOT_FOUND_MESSAGE,
    AgentContextError,
    AgentNotFoundError,
    AgentPermissionError,
    AgentUnsupportedOperationError,
    AgentValidationError,
)
from agents.runtime import ExecutionContext, load_execution_context
from agents.toolkits import BaseDomainToolkit
from agents.tools import (
    COMPANY_ID_CONFIG_KEY,
    EXECUTION_CONTEXT_CONFIG_KEY,
    USER_ID_CONFIG_KEY,
    StrictToolInput,
    execute_toolkit_action,
    format_tool_error,
    get_execution_context_from_config,
)
from companies.models import Company, CompanyMembership, MembershipRole, Unit, UnitAccess
from companies.services.workspaces import create_personal_workspace
from geomonitoring.models import FarmProperty
from participants.models import Participant

UserModel = get_user_model()


class _SummaryOnlyToolkit(BaseDomainToolkit):
    """Test toolkit implementing only summary() to verify permissive base behavior."""

    def summary(self) -> dict[str, int]:
        return {"company_id": self.ctx.company_id}


class _ProducerLookupToolkit(BaseDomainToolkit):
    """Test toolkit verifying scoped_participants, clamp_limit, and get_object_or_not_found."""

    def list(self, *, limit: int | None = None) -> list[int]:
        bounded = self.clamp_limit(limit)
        return list(
            self.scoped_participants()
            .order_by("pk")
            .values_list("pk", flat=True)[:bounded]
        )

    def get(self, *, participant_id: int) -> dict[str, object]:
        participant = self.get_object_or_not_found(
            self.scoped_participants(),
            pk=participant_id,
        )
        return {"id": participant.pk, "name": participant.name}


class _SummaryLookupInput(StrictToolInput):
    extra_note: str | None = Field(default=None)


@tool(args_schema=_SummaryLookupInput)
def _probe_summary_tool(
    config: RunnableConfig,
    extra_note: str | None = None,
) -> dict[str, object]:
    """Probe tool exercising StrictToolInput and execute_toolkit_action."""

    return execute_toolkit_action(
        config,
        _SummaryOnlyToolkit,
        lambda tk: {"note": extra_note, **tk.summary()},
    )


class ExecutionContextAndFoundationTests(TestCase):
    """Verify triple-gate validation, permissive toolkits, scoping, and thin @tool helpers."""

    def setUp(self) -> None:
        self.admin_user = UserModel.objects.create_user(
            username="agent_admin",
            password="secret",
            is_active=True,
        )
        self.branch_user = UserModel.objects.create_user(
            username="agent_branch",
            password="secret",
            is_active=True,
        )
        self.owner_user = UserModel.objects.create_user(
            username="agent_owner",
            password="secret",
            is_active=True,
        )
        self.outsider_user = UserModel.objects.create_user(
            username="agent_outsider",
            password="secret",
            is_active=True,
        )

        self.company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Fazenda Teste Ltda",
            cnpj="11222333000181",
            active=True,
        )
        self.other_company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Outra Empresa Ltda",
            cnpj="44555666000170",
            active=True,
        )
        self.unit_a = Unit.objects.create(
            company=self.company,
            name="Filial A",
            code="FILIAL-A",
            cnpj="11222333000262",
            active=True,
        )
        self.unit_b = Unit.objects.create(
            company=self.company,
            name="Filial B",
            code="FILIAL-B",
            cnpj="11222333000343",
            active=True,
        )

        self.admin_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.admin_user,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            active=True,
        )
        MembershipRole.objects.create(
            membership=self.admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            active=True,
        )

        self.branch_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.branch_user,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            can_manage_producers=True,
            active=True,
        )
        UnitAccess.objects.create(
            membership=self.branch_membership,
            unit=self.unit_a,
            can_view=True,
            active=True,
        )

        self.owner_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.owner_user,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            active=True,
        )

        self.outsider_membership = CompanyMembership.objects.create(
            company=self.other_company,
            user=self.outsider_user,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )

        self.personal_company, _personal_membership = create_personal_workspace(
            user=self.owner_user
        )

    def test_load_execution_context_enforces_three_active_gates(self) -> None:
        ctx = load_execution_context(
            user_id=self.admin_user.pk,
            company_id=self.company.pk,
        )
        self.assertTrue(ctx.is_admin)
        # Administrators always resolve to ALL_UNITS regardless of stored visibility_scope.
        self.assertEqual(ctx.visibility_scope, CompanyMembership.VisibilityScope.ALL_UNITS)
        self.assertTrue(ctx.can_manage_ownership)

        # Gate 1a: inactive profile blocks access even when user.is_active is True.
        self.branch_user.profile.active = False
        self.branch_user.profile.save(update_fields=("active",))
        with self.assertRaises(AgentContextError):
            load_execution_context(
                user_id=self.branch_user.pk,
                company_id=self.company.pk,
            )
        self.branch_user.profile.active = True
        self.branch_user.profile.save(update_fields=("active",))

        # Gate 1b: inactive Django user blocks access.
        self.branch_user.is_active = False
        self.branch_user.save(update_fields=("is_active",))
        with self.assertRaises(AgentContextError):
            load_execution_context(
                user_id=self.branch_user.pk,
                company_id=self.company.pk,
            )
        self.branch_user.is_active = True
        self.branch_user.save(update_fields=("is_active",))

        # Gate 2: inactive membership blocks corporate access while Personal Account works.
        self.owner_membership.active = False
        self.owner_membership.save(update_fields=("active",))
        with self.assertRaises(AgentContextError):
            load_execution_context(
                user_id=self.owner_user.pk,
                company_id=self.company.pk,
            )
        personal_ctx = load_execution_context(
            user_id=self.owner_user.pk,
            company_id=self.personal_company.pk,
        )
        self.assertTrue(personal_ctx.is_personal_workspace)
        self.assertFalse(personal_ctx.can_manage_ownership)

        # Gate 3: inactive company blocks access.
        self.company.active = False
        self.company.save(update_fields=("active",))
        with self.assertRaises(AgentContextError):
            load_execution_context(
                user_id=self.admin_user.pk,
                company_id=self.company.pk,
            )

        # Cross-company request returns the same neutral error without confirming existence.
        with self.assertRaises(AgentContextError) as exc_ctx:
            load_execution_context(
                user_id=self.outsider_user.pk,
                company_id=self.other_company.pk + 9999,
            )
        self.assertIn("indisponível", str(exc_ctx.exception))

    def test_permissive_base_domain_toolkit_supports_partial_verbs(self) -> None:
        ctx = load_execution_context(
            user_id=self.admin_user.pk,
            company_id=self.company.pk,
        )
        toolkit = _SummaryOnlyToolkit(ctx)
        self.assertEqual(toolkit.summary(), {"company_id": self.company.pk})

        for method_name in ("list", "get", "create", "update", "cancel"):
            with self.subTest(method=method_name):
                with self.assertRaises(AgentUnsupportedOperationError):
                    getattr(toolkit, method_name)()

    def test_toolkit_guardrails_scope_participants_by_unit_owner_and_clamp_limit(self) -> None:
        p_unit_a = Participant.objects.create(
            company=self.company,
            name="Produtor Filial A",
            wallet_address="0x1111111111111111111111111111111111111111",
            created_by=self.admin_user,
            responsible_user=self.admin_user,
        )
        p_unit_a.units.add(self.unit_a)

        p_unit_b_owned_by_owner = Participant.objects.create(
            company=self.company,
            name="Produtor Filial B",
            wallet_address="0x2222222222222222222222222222222222222222",
            created_by=self.admin_user,
            responsible_user=self.owner_user,
        )
        p_unit_b_owned_by_owner.units.add(self.unit_b)

        p_other_company = Participant.objects.create(
            company=self.other_company,
            name="Produtor Outra Empresa",
            wallet_address="0x3333333333333333333333333333333333333333",
            created_by=self.outsider_user,
            responsible_user=self.outsider_user,
        )

        # SELECTED_UNITS sees only Filial A; looking up Filial B or other company fails neutrally.
        branch_tk = _ProducerLookupToolkit(
            load_execution_context(user_id=self.branch_user.pk, company_id=self.company.pk)
        )
        self.assertEqual(branch_tk.list(), [p_unit_a.pk])
        for forbidden_pk in (p_unit_b_owned_by_owner.pk, p_other_company.pk):
            with self.assertRaises(AgentNotFoundError) as exc_ctx:
                branch_tk.get(participant_id=forbidden_pk)
            self.assertEqual(str(exc_ctx.exception), DEFAULT_NOT_FOUND_MESSAGE)

        # OWN_RECORDS sees responsible_user_id == owner_user.pk even when created_by == admin_user.
        owner_tk = _ProducerLookupToolkit(
            load_execution_context(user_id=self.owner_user.pk, company_id=self.company.pk)
        )
        self.assertEqual(owner_tk.list(), [p_unit_b_owned_by_owner.pk])

        # Permission & corporate ownership checks
        branch_tk.require_permission("can_manage_producers")
        with self.assertRaises(AgentPermissionError):
            branch_tk.require_permission("can_manage_cprs")
        with self.assertRaises(AgentPermissionError):
            branch_tk.require_corporate_ownership_admin()

        personal_tk = _ProducerLookupToolkit(
            load_execution_context(user_id=self.owner_user.pk, company_id=self.personal_company.pk)
        )
        with self.assertRaises(AgentPermissionError):
            personal_tk.require_business_workspace()

        # clamp_limit bounds
        with override_settings(AGENTS_TOOL_DEFAULT_LIMIT=10, AGENTS_TOOL_MAX_LIMIT=20):
            admin_tk = _ProducerLookupToolkit(
                load_execution_context(user_id=self.admin_user.pk, company_id=self.company.pk)
            )
            self.assertEqual(admin_tk.clamp_limit(None), 10)
            self.assertEqual(admin_tk.clamp_limit(0), 1)
            self.assertEqual(admin_tk.clamp_limit(999), 20)
            with self.assertRaises(AgentValidationError):
                admin_tk.clamp_limit(True)

    def test_scoped_queryset_isolates_company_unit_responsible_and_standalone_records(self) -> None:
        farm_unit_a = FarmProperty.objects.create(
            company=self.company,
            unit=self.unit_a,
            name="Fazenda Filial A",
            created_by=self.admin_user,
            responsible_user=self.admin_user,
        )
        farm_unit_b_owner = FarmProperty.objects.create(
            company=self.company,
            unit=self.unit_b,
            name="Fazenda Filial B",
            created_by=self.admin_user,
            responsible_user=self.owner_user,
        )
        FarmProperty.objects.create(
            company=self.other_company,
            name="Fazenda Outra Empresa",
            created_by=self.outsider_user,
            responsible_user=self.outsider_user,
        )
        # Standalone farm (company=None) created by admin must never leak into company scope.
        FarmProperty.objects.create(
            company=None,
            name="Fazenda Standalone",
            created_by=self.admin_user,
            responsible_user=self.admin_user,
        )

        admin_tk = BaseDomainToolkit(
            load_execution_context(user_id=self.admin_user.pk, company_id=self.company.pk)
        )
        self.assertEqual(
            set(admin_tk.scoped_queryset(FarmProperty.objects.all()).values_list("pk", flat=True)),
            {farm_unit_a.pk, farm_unit_b_owner.pk},
        )

        branch_tk = BaseDomainToolkit(
            load_execution_context(user_id=self.branch_user.pk, company_id=self.company.pk)
        )
        self.assertEqual(
            list(branch_tk.scoped_queryset(FarmProperty.objects.all()).values_list("pk", flat=True)),
            [farm_unit_a.pk],
        )

        owner_tk = BaseDomainToolkit(
            load_execution_context(user_id=self.owner_user.pk, company_id=self.company.pk)
        )
        self.assertEqual(
            list(owner_tk.scoped_queryset(FarmProperty.objects.all()).values_list("pk", flat=True)),
            [farm_unit_b_owner.pk],
        )

    def test_strict_tool_input_and_runnable_config_extraction(self) -> None:
        # StrictToolInput never exposes tenant/user fields and rejects unexpected keys.
        schema_fields = set(_probe_summary_tool.args_schema.model_fields.keys())
        self.assertEqual(schema_fields, {"extra_note"})
        with self.assertRaises(ValidationError):
            _probe_summary_tool.args_schema.model_validate(
                {"extra_note": "ok", "company_id": self.company.pk}
            )

        # Executing via RunnableConfig (user_id + company_id) loads fresh ExecutionContext.
        response = _probe_summary_tool.invoke(
            {"extra_note": "teste"},
            config={
                "configurable": {
                    USER_ID_CONFIG_KEY: self.admin_user.pk,
                    COMPANY_ID_CONFIG_KEY: self.company.pk,
                }
            },
        )
        self.assertEqual(
            response,
            {"ok": True, "data": {"note": "teste", "company_id": self.company.pk}},
        )

        # Passing preloaded ExecutionContext also validates active state cleanly.
        ctx = load_execution_context(user_id=self.admin_user.pk, company_id=self.company.pk)
        resolved = get_execution_context_from_config(
            {"configurable": {EXECUTION_CONTEXT_CONFIG_KEY: ctx}}
        )
        self.assertEqual(resolved.company_id, self.company.pk)

        # Missing config returns structured context_error without crashing.
        missing_response = _probe_summary_tool.invoke({"extra_note": "sem-config"})
        self.assertFalse(missing_response["ok"])
        self.assertEqual(missing_response["error_code"], "context_error")

        # Unexpected runtime exceptions are sanitized without leaking trace details.
        safe_err = format_tool_error(RuntimeError("SELECT * FROM secret_table"))
        self.assertEqual(safe_err["error_code"], "internal_error")
        self.assertNotIn("secret_table", safe_err["error"])
