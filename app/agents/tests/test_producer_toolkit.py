"""Unit and security tests for ``ProducerToolkit``."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from agents.exceptions import (
    DEFAULT_NOT_FOUND_MESSAGE,
    AgentNotFoundError,
    AgentUnsupportedOperationError,
    AgentValidationError,
)
from agents.runtime import load_execution_context
from agents.toolkits import ProducerToolkit
from barter.models import CPR, BarterOrder, TradingContract
from companies.models import Company, CompanyMembership, MembershipRole, Unit, UnitAccess
from companies.services.ownership import transfer_participant_portfolio
from companies.services.workspaces import create_personal_workspace
from geomonitoring.models import FarmProperty
from participants.models import Participant

UserModel = get_user_model()


class ProducerToolkitTests(TestCase):
    """Verify ProducerToolkit filtering, pagination, dossier scoping, and IDOR safety."""

    def setUp(self) -> None:
        self.admin = UserModel.objects.create_user(
            username="prod_tk_admin",
            password="secret",
        )
        self.branch_user = UserModel.objects.create_user(
            username="prod_tk_branch",
            password="secret",
        )
        self.owner_a = UserModel.objects.create_user(
            username="prod_tk_owner_a",
            password="secret",
        )
        self.owner_b = UserModel.objects.create_user(
            username="prod_tk_owner_b",
            password="secret",
        )
        self.empty_unit_user = UserModel.objects.create_user(
            username="prod_tk_empty_branch",
            password="secret",
        )
        self.outsider = UserModel.objects.create_user(
            username="prod_tk_outsider",
            password="secret",
        )

        self.company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Agro Produtores Ltda",
            cnpj="11222333000181",
            active=True,
        )
        self.other_company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Concorrente Ltda",
            cnpj="44555666000170",
            active=True,
        )
        self.unit_a = Unit.objects.create(
            company=self.company,
            name="Filial Sorriso",
            code="SOR",
            cnpj="11222333000262",
            active=True,
        )
        self.unit_b = Unit.objects.create(
            company=self.company,
            name="Filial Sinop",
            code="SNP",
            cnpj="11222333000343",
            active=True,
        )

        self.admin_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.admin,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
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
            active=True,
        )
        UnitAccess.objects.create(
            membership=self.branch_membership,
            unit=self.unit_a,
            can_view=True,
            active=True,
        )

        CompanyMembership.objects.create(
            company=self.company,
            user=self.owner_a,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            active=True,
        )
        CompanyMembership.objects.create(
            company=self.company,
            user=self.owner_b,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            active=True,
        )
        CompanyMembership.objects.create(
            company=self.company,
            user=self.empty_unit_user,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            active=True,
        )
        CompanyMembership.objects.create(
            company=self.other_company,
            user=self.outsider,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )

        # Linked to both Filial Sorriso & Filial Sinop, owned by owner_a
        self.producer_alfa = Participant.objects.create(
            company=self.company,
            person_type=Participant.PersonType.INDIVIDUAL,
            name="Ana Clara Produtora",
            trade_name="Fazenda Esperança",
            document="52998224725",
            city="Sorriso",
            state_uf="MT",
            phone="66999990001",
            email="ana@example.com",
            wallet_address="0x1111111111111111111111111111111111111111",
            created_by=self.admin,
            responsible_user=self.owner_a,
            active=True,
        )
        self.producer_alfa.units.add(self.unit_a, self.unit_b)

        # Linked only to Filial Sinop, owned by admin, PJ, inactive
        self.producer_beta = Participant.objects.create(
            company=self.company,
            person_type=Participant.PersonType.COMPANY,
            name="Agropecuária Beta Ltda",
            document="11444777000161",
            city="Sinop",
            state_uf="MT",
            created_by=self.admin,
            responsible_user=self.admin,
            active=False,
        )
        self.producer_beta.units.add(self.unit_b)

        # Other company producer
        self.producer_outsider = Participant.objects.create(
            company=self.other_company,
            person_type=Participant.PersonType.INDIVIDUAL,
            name="Produtor Externo",
            document="52998224725",
            created_by=self.outsider,
            responsible_user=self.outsider,
            active=True,
        )

        # Farms and Barter operations linked to producer_alfa with split units/owners
        self.farm_visible_to_owner = FarmProperty.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_alfa,
            name="Fazenda Visível",
            car_status=FarmProperty.CarStatus.ACTIVE,
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.farm_other_owner = FarmProperty.objects.create(
            company=self.company,
            unit=self.unit_b,
            participant=self.producer_alfa,
            name="Fazenda Outro Responsável",
            created_by=self.admin,
            responsible_user=self.admin,
        )
        BarterOrder.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_alfa,
            order_number="PED-PROD-01",
            crop_year="2025/2026",
            package_value=Decimal("50000.00"),
            locked_price_per_bag=Decimal("100.00"),
            locked_kg=30_000,
            due_date=date.today() + timedelta(days=20),
            status=BarterOrder.Status.ACTIVE,
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        CPR.objects.create(
            company=self.company,
            unit=self.unit_b,
            participant=self.producer_alfa,
            cpr_number="CPR-PROD-02",
            crop_year="2025/2026",
            initial_kg=30_000,
            due_date=date.today() + timedelta(days=30),
            status=CPR.Status.OPEN,
            created_by=self.admin,
            responsible_user=self.admin,
        )
        TradingContract.objects.create(
            company=self.company,
            unit=self.unit_a,
            contract_holder=TradingContract.ContractHolder.PRODUCER,
            participant=self.producer_alfa,
            trading_name="Trading Sul",
            trading_cnpj="22333444000155",
            contract_number="CCV-PROD-01",
            delivery_location="Sorriso/MT",
            crop_year="2025/2026",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            price_per_bag=Decimal("120.00"),
            created_by=self.admin,
            responsible_user=self.owner_a,
        )

    def test_list_filters_search_status_and_clamps_pagination(self) -> None:
        admin_tk = ProducerToolkit(
            load_execution_context(user_id=self.admin.pk, company_id=self.company.pk)
        )

        # Default status="active" returns only active producer in this company.
        active_res = admin_tk.list()
        self.assertEqual(active_res["total_matching"], 1)
        self.assertFalse(active_res["truncated"])
        self.assertEqual([item["id"] for item in active_res["items"]], [self.producer_alfa.pk])

        # status="all" returns both active and inactive, never outsider company.
        all_res = admin_tk.list(status="all")
        self.assertEqual(all_res["total_matching"], 2)

        # Search by formatted CPF with punctuation matches normalized stored digits.
        doc_res = admin_tk.list(search="529.982.247-25")
        self.assertEqual([item["id"] for item in doc_res["items"]], [self.producer_alfa.pk])

        # Search inactive PJ by person_type and city
        pj_res = admin_tk.list(status="inactive", person_type="pj", state_uf="mt", search="Sinop")
        self.assertEqual([item["id"] for item in pj_res["items"]], [self.producer_beta.pk])

        # Pagination clamping + total_matching / truncated accuracy
        with override_settings(AGENTS_TOOL_MAX_LIMIT=1):
            capped_tk = ProducerToolkit(
                load_execution_context(user_id=self.admin.pk, company_id=self.company.pk)
            )
            capped_res = capped_tk.list(status="all", limit=50)
            self.assertEqual(capped_res["total_matching"], 2)
            self.assertEqual(capped_res["returned"], 1)
            self.assertTrue(capped_res["truncated"])

        # Permissive contract: unsupported verbs raise AgentUnsupportedOperationError.
        for verb in ("summary", "create", "update", "cancel"):
            with self.assertRaises(AgentUnsupportedOperationError):
                getattr(admin_tk, verb)()

        # Validation errors on invalid filters
        with self.assertRaises(AgentValidationError):
            admin_tk.list(status="archived")
        with self.assertRaises(AgentValidationError):
            admin_tk.list(person_type="NGO")
        with self.assertRaises(AgentValidationError):
            admin_tk.list(state_uf="XX")
        with self.assertRaises(AgentValidationError):
            admin_tk.list(unit_id=True)

    def test_selected_units_masks_unassigned_unit_names_and_empty_units_see_none(self) -> None:
        branch_tk = ProducerToolkit(
            load_execution_context(user_id=self.branch_user.pk, company_id=self.company.pk)
        )
        res = branch_tk.list(status="all")
        self.assertEqual(res["total_matching"], 1)
        # producer_alfa belongs to Sorriso & Sinop, but branch_user only sees Filial Sorriso.
        self.assertEqual(res["items"][0]["unit_names"], ["Filial Sorriso"])

        # Passing an unassigned unit_id yields zero results without leakage.
        self.assertEqual(branch_tk.list(unit_id=self.unit_b.pk)["total_matching"], 0)

        # User in SELECTED_UNITS with zero UnitAccess rows sees zero producers.
        empty_tk = ProducerToolkit(
            load_execution_context(
                user_id=self.empty_unit_user.pk,
                company_id=self.company.pk,
            )
        )
        self.assertEqual(empty_tk.list(status="all")["total_matching"], 0)

    def test_get_dossier_enforces_idor_and_scopes_nested_farms_and_operations(self) -> None:
        owner_tk = ProducerToolkit(
            load_execution_context(user_id=self.owner_a.pk, company_id=self.company.pk)
        )
        detail = owner_tk.get(participant_id=self.producer_alfa.pk)
        self.assertEqual(detail["name"], "Ana Clara Produtora")
        self.assertTrue(detail["has_wallet"])
        # Only farm_visible_to_owner & owner_a's order/contract appear; admin's farm & CPR stay hidden!
        self.assertEqual(detail["farms_summary"]["count"], 1)
        self.assertEqual(
            [farm["id"] for farm in detail["farms_summary"]["items"]],
            [self.farm_visible_to_owner.pk],
        )
        self.assertEqual(
            detail["operations_summary"],
            {"active_orders": 1, "open_cprs": 0, "active_contracts": 1},
        )

        # IDOR attempts (outsider company, wrong unit, or other responsible_user) fail neutrally.
        for forbidden_id in (self.producer_beta.pk, self.producer_outsider.pk, 999999):
            with self.assertRaises(AgentNotFoundError) as exc_ctx:
                owner_tk.get(participant_id=forbidden_id)
            self.assertEqual(str(exc_ctx.exception), DEFAULT_NOT_FOUND_MESSAGE)

        # owner_b cannot see producer_alfa until administrator transfers portfolio.
        owner_b_tk = ProducerToolkit(
            load_execution_context(user_id=self.owner_b.pk, company_id=self.company.pk)
        )
        with self.assertRaises(AgentNotFoundError):
            owner_b_tk.get(participant_id=self.producer_alfa.pk)

        transfer_participant_portfolio(
            participant=self.producer_alfa,
            actor=self.admin,
            target_user=self.owner_b,
            cascade_related=False,
        )
        owner_a_after = ProducerToolkit(
            load_execution_context(user_id=self.owner_a.pk, company_id=self.company.pk)
        )
        owner_b_after = ProducerToolkit(
            load_execution_context(user_id=self.owner_b.pk, company_id=self.company.pk)
        )
        with self.assertRaises(AgentNotFoundError):
            owner_a_after.get(participant_id=self.producer_alfa.pk)
        self.assertEqual(
            owner_b_after.get(participant_id=self.producer_alfa.pk)["id"],
            self.producer_alfa.pk,
        )

    def test_personal_workspace_hides_corporate_fields_and_isolates_records(self) -> None:
        personal_company, _ = create_personal_workspace(user=self.owner_a)
        personal_producer = Participant.objects.create(
            company=personal_company,
            person_type=Participant.PersonType.INDIVIDUAL,
            name="Produtor Pessoal",
            created_by=self.owner_a,
            responsible_user=self.owner_a,
        )

        personal_tk = ProducerToolkit(
            load_execution_context(user_id=self.owner_a.pk, company_id=personal_company.pk)
        )
        res = personal_tk.list()
        self.assertEqual(res["total_matching"], 1)
        item = res["items"][0]
        self.assertEqual(item["id"], personal_producer.pk)
        self.assertNotIn("unit_names", item)
        self.assertNotIn("responsible_name", item)

        with self.assertRaises(AgentNotFoundError):
            personal_tk.get(participant_id=self.producer_alfa.pk)
