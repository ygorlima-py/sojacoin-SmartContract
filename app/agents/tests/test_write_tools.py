"""Tests for Phase 2 write tool schemas, permissions, previews, and LangGraph interrupt()."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase
from langchain_core.messages import AIMessage
from langgraph.types import Command
from pydantic import ValidationError as PydanticValidationError

from agents.chat import ChatAgent
from agents.exceptions import DEFAULT_NOT_FOUND_MESSAGE
from agents.runtime import load_execution_context, open_checkpointer
from agents.tools.base import COMPANY_ID_CONFIG_KEY, EXECUTION_CONTEXT_CONFIG_KEY, USER_ID_CONFIG_KEY
from agents.tools.read_tools import READ_TOOLS
from agents.tools.write_tools import (
    WRITE_TOOLS,
    cancel_barter_order,
    update_producer,
)
from agents.tests.test_base_and_chat_agent import _ScriptedChatModel
from barter.models import (
    CPR,
    BarterOrder,
    Currency,
    TradingContract,
    TradingContractAllocation,
)
from companies.models import Company, CompanyMembership, MembershipRole, Unit, UnitAccess
from geomonitoring.models import FarmProperty
from participants.models import Participant

User = get_user_model()


def _valid_cpf(prefix: str = "529982247") -> str:
    digits = [int(ch) for ch in prefix]
    for weight in (10, 11):
        total = sum(d * (weight - i) for i, d in enumerate(digits))
        rem = (total * 10) % 11
        digits.append(0 if rem == 10 else rem)
    return "".join(str(d) for d in digits)


class WriteToolsSchemaAndHITLTests(TestCase):
    """Covers strict write schemas, tool visibility, previews, and interrupt()/resume."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.admin = User.objects.create_user(username="wtool_admin", password="pw")
        cls.readonly = User.objects.create_user(username="wtool_readonly", password="pw")
        cls.producer_only = User.objects.create_user(username="wtool_prod_only", password="pw")
        cls.outsider = User.objects.create_user(username="wtool_outsider", password="pw")

        cls.company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Agro Write Tools Ltda",
            cnpj="11222333000181",
            active=True,
        )
        cls.other_company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Outra Write Ltda",
            cnpj="44555666000170",
            active=True,
        )
        cls.unit = Unit.objects.create(
            company=cls.company,
            name="Filial Matriz",
            code="MTZ",
            cnpj="11222333000262",
            is_warehouse=True,
            active=True,
        )

        m_admin = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.admin,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )
        MembershipRole.objects.create(
            membership=m_admin,
            role=MembershipRole.Role.ADMINISTRATOR,
            active=True,
        )
        CompanyMembership.objects.create(
            company=cls.company,
            user=cls.readonly,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )
        m_prod = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.producer_only,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            can_manage_producers=True,
            active=True,
        )
        UnitAccess.objects.create(
            membership=m_prod,
            unit=cls.unit,
            can_view=True,
            active=True,
        )
        m_out = CompanyMembership.objects.create(
            company=cls.other_company,
            user=cls.outsider,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )
        MembershipRole.objects.create(
            membership=m_out,
            role=MembershipRole.Role.ADMINISTRATOR,
            active=True,
        )

        cls.producer = Participant.objects.create(
            company=cls.company,
            created_by=cls.admin,
            responsible_user=cls.admin,
            name="Marcos Macnamara",
            document=_valid_cpf("529982247"),
            postal_code="78890000",
            street_address="Rua 1",
            address_number="10",
            neighborhood="Centro",
            city="Sorriso",
            state_uf="MT",
            active=True,
        )
        cls.producer.units.add(cls.unit)

        cls.farm = FarmProperty.objects.create(
            company=cls.company,
            created_by=cls.admin,
            responsible_user=cls.admin,
            unit=cls.unit,
            participant=cls.producer,
            name="Fazenda Rancho Alegre",
            producer_name=cls.producer.name,
            municipality="Sorriso",
            state_uf="MT",
        )

        today = date.today()
        cls.order_blocked = BarterOrder.objects.create(
            company=cls.company,
            unit=cls.unit,
            created_by=cls.admin,
            responsible_user=cls.admin,
            participant=cls.producer,
            order_number="PED-BLK-1",
            crop_year="2026/2027",
            currency=Currency.BRL,
            package_value=Decimal("100000.00"),
            locked_price_per_bag=Decimal("100.00"),
            locked_kg=60000,
            due_date=today + timedelta(days=60),
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            status=BarterOrder.Status.ACTIVE,
        )
        cls.contract = TradingContract.objects.create(
            company=cls.company,
            unit=cls.unit,
            created_by=cls.admin,
            responsible_user=cls.admin,
            contract_holder=TradingContract.ContractHolder.PRODUCER,
            participant=cls.producer,
            trading_name="Amaggi",
            trading_cnpj="11222333000424",
            delivery_location="Sorriso/MT",
            freight_mode=TradingContract.FreightMode.CIF,
            contract_number="CCV-WT-1",
            crop_year="2026/2027",
            currency=Currency.BRL,
            pricing_type=TradingContract.PricingType.FIXED,
            price_per_bag=Decimal("120.00"),
            total_contract_kg=60000,
            assigned_to_revenda_kg=60000,
            status=TradingContract.Status.ACTIVE,
        )
        TradingContractAllocation.objects.create(
            trading_contract=cls.contract,
            barter_order=cls.order_blocked,
            allocated_kg=60000,
        )
        cls.cpr = CPR.objects.create(
            company=cls.company,
            unit=cls.unit,
            created_by=cls.admin,
            responsible_user=cls.admin,
            participant=cls.producer,
            cpr_number="CPR-WT-1",
            crop_year="2026/2027",
            modality=CPR.Modality.PHYSICAL,
            issue_date=today - timedelta(days=2),
            due_date=today + timedelta(days=90),
            initial_kg=30000,
            status=CPR.Status.OPEN,
        )

    def _ctx(self, user, company=None):
        return load_execution_context(
            user_id=user.pk,
            company_id=(company or self.company).pk,
        )

    def _config(self, ctx, *, thread_id: str | None = None):
        return {
            "configurable": {
                "thread_id": thread_id or f"wt-{uuid.uuid4().hex}",
                EXECUTION_CONTEXT_CONFIG_KEY: ctx,
                USER_ID_CONFIG_KEY: ctx.user_id,
                COMPANY_ID_CONFIG_KEY: ctx.company_id,
            }
        }

    def test_all_write_schemas_forbid_extra_and_identity_fields(self) -> None:
        self.assertEqual(len(WRITE_TOOLS), 7)
        for tool_obj in WRITE_TOOLS:
            schema = tool_obj.args_schema
            self.assertIsNotNone(schema)
            fields = set(schema.model_fields.keys())
            for forbidden in ("user_id", "company_id", "membership_id", "can_manage_producers"):
                self.assertNotIn(forbidden, fields, f"{tool_obj.name} leaked {forbidden}")
            with self.assertRaises(PydanticValidationError):
                schema.model_validate({"company_id": 1})

    def test_chat_agent_filters_write_tools_by_module_permissions(self) -> None:
        agent = ChatAgent()
        write_names = {t.name for t in WRITE_TOOLS}

        ro_names = {t.name for t in agent.resolve_tools(self._ctx(self.readonly))}
        self.assertEqual(len(ro_names), len(READ_TOOLS))
        self.assertFalse(ro_names & write_names)

        prod_names = {t.name for t in agent.resolve_tools(self._ctx(self.producer_only))}
        self.assertEqual(
            prod_names & write_names,
            {"create_producer", "update_producer", "create_farm", "update_farm"},
        )

        admin_names = {t.name for t in agent.resolve_tools(self._ctx(self.admin))}
        self.assertTrue(write_names.issubset(admin_names))

    def test_precheck_blocks_idor_and_ineligible_cancel_before_interrupt(self) -> None:
        outsider_cfg = self._config(self._ctx(self.outsider, self.other_company))
        idor_res = update_producer.invoke(
            {"participant_id": self.producer.pk, "city": "Invasão"},
            config=outsider_cfg,
        )
        self.assertFalse(idor_res["ok"])
        self.assertEqual(idor_res["error"], DEFAULT_NOT_FOUND_MESSAGE)

        admin_cfg = self._config(self._ctx(self.admin))
        blocked_res = cancel_barter_order.invoke(
            {"order_id": self.order_blocked.pk},
            config=admin_cfg,
        )
        self.assertFalse(blocked_res["ok"])
        self.assertIn("alocado", blocked_res["error"].lower())

    def test_langgraph_interrupt_pauses_rejects_safely_and_approves_mutation(self) -> None:
        agent = ChatAgent()
        admin_ctx = self._ctx(self.admin)

        # Reject path: zero DB mutation.
        reject_thread = f"hitl-rej-{uuid.uuid4().hex}"
        reject_model = _ScriptedChatModel(
            scripted_responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "call_upd_rej",
                            "name": "update_producer",
                            "args": {"participant_id": self.producer.pk, "city": "Sinop"},
                        }
                    ],
                ),
                AIMessage(content="Alteração cancelada conforme solicitado."),
            ]
        )
        with open_checkpointer(backend="memory") as checkpointer:
            graph = agent.build_graph(ctx=admin_ctx, checkpointer=checkpointer, model=reject_model)
            cfg = agent.build_run_config(admin_ctx, thread_id=reject_thread)
            paused = graph.invoke(
                {"messages": [("user", "Muda a cidade do Marcos para Sinop")]},
                config=cfg,
            )
            self.assertIn("__interrupt__", paused)
            interrupt_payload = paused["__interrupt__"][0].value
            self.assertEqual(interrupt_payload["action"], "update_producer")
            self.assertEqual(interrupt_payload["fields"][0]["before"], "Sorriso")
            self.assertEqual(interrupt_payload["fields"][0]["after"], "Sinop")

            graph.invoke(Command(resume={"approved": False}), config=cfg)
            self.producer.refresh_from_db()
            self.assertEqual(self.producer.city, "Sorriso")

        # Approve path: executes mutation on resume.
        approve_thread = f"hitl-app-{uuid.uuid4().hex}"
        approve_model = _ScriptedChatModel(
            scripted_responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "call_upd_app",
                            "name": "update_producer",
                            "args": {"participant_id": self.producer.pk, "city": "Sinop"},
                        }
                    ],
                ),
                AIMessage(content="Cidade atualizada para Sinop."),
            ]
        )
        with open_checkpointer(backend="memory") as checkpointer:
            graph = agent.build_graph(ctx=admin_ctx, checkpointer=checkpointer, model=approve_model)
            cfg = agent.build_run_config(admin_ctx, thread_id=approve_thread)
            paused = graph.invoke(
                {"messages": [("user", "Muda a cidade do Marcos para Sinop")]},
                config=cfg,
            )
            self.assertIn("__interrupt__", paused)
            graph.invoke(Command(resume={"approved": True}), config=cfg)
            self.producer.refresh_from_db()
            self.assertEqual(self.producer.city, "Sinop")
