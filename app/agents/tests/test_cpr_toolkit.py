"""Unit and security tests for ``CPRToolkit``."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import json
from pathlib import Path
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone

from agents.exceptions import (
    DEFAULT_NOT_FOUND_MESSAGE,
    AgentNotFoundError,
    AgentUnsupportedOperationError,
    AgentValidationError,
)
from agents.runtime import load_execution_context
from agents.toolkits import CPRToolkit
from barter.models import (
    CPR,
    BarterOrder,
    CPRDocument,
    Currency,
    SettlementCPRAllocation,
    ThirdPartyCreditor,
    TradingCompany,
    TradingContract,
    TradingSettlement,
    TradingWarehouse,
)
from companies.models import Company, CompanyMembership, MembershipRole, Unit, UnitAccess
from companies.services.ownership import transfer_user_portfolio
from companies.services.workspaces import create_personal_workspace
from participants.models import Participant

UserModel = get_user_model()


class CPRToolkitTests(TestCase):
    """Verify CPRToolkit scoping, formalization alerts, nested masking, and IDOR."""

    def setUp(self) -> None:
        self._media_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._media_dir.cleanup)
        media_override = override_settings(MEDIA_ROOT=Path(self._media_dir.name))
        media_override.enable()
        self.addCleanup(media_override.disable)

        self.admin = UserModel.objects.create_user(
            username="cpr_tk_admin",
            password="secret",
        )
        self.branch_user = UserModel.objects.create_user(
            username="cpr_tk_branch",
            password="secret",
        )
        self.owner_a = UserModel.objects.create_user(
            username="cpr_tk_owner_a",
            password="secret",
        )
        self.owner_b = UserModel.objects.create_user(
            username="cpr_tk_owner_b",
            password="secret",
        )
        self.outsider = UserModel.objects.create_user(
            username="cpr_tk_outsider",
            password="secret",
        )

        self.company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Revenda CPR S.A.",
            trade_name="Revenda CPR",
            cnpj="11222333000181",
            active=True,
        )
        self.other_company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Outra Revenda S.A.",
            cnpj="44555666000170",
            active=True,
        )
        self.unit_a = Unit.objects.create(
            company=self.company,
            name="Filial Sorriso",
            code="SOR",
            cnpj="11222333000262",
            is_warehouse=True,
            active=True,
        )
        self.unit_b = Unit.objects.create(
            company=self.company,
            name="Filial Lucas",
            code="LVR",
            cnpj="11222333000343",
            is_warehouse=True,
            active=True,
        )

        admin_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.admin,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )
        MembershipRole.objects.create(
            membership=admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            active=True,
        )

        branch_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.branch_user,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            active=True,
        )
        UnitAccess.objects.create(
            membership=branch_membership,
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
        other_admin = CompanyMembership.objects.create(
            company=self.other_company,
            user=self.outsider,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )
        MembershipRole.objects.create(
            membership=other_admin,
            role=MembershipRole.Role.ADMINISTRATOR,
            active=True,
        )

        self.producer_a = Participant.objects.create(
            company=self.company,
            name="Fazenda Boa Esperança",
            person_type=Participant.PersonType.INDIVIDUAL,
            document="52998224725",
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.producer_a.units.add(self.unit_a)

        self.producer_b = Participant.objects.create(
            company=self.company,
            name="Agro Serra Azul",
            person_type=Participant.PersonType.INDIVIDUAL,
            document="11144477735",
            created_by=self.admin,
            responsible_user=self.owner_b,
        )
        self.producer_b.units.add(self.unit_b)

        self.other_producer = Participant.objects.create(
            company=self.other_company,
            name="Produtor Externo",
            person_type=Participant.PersonType.INDIVIDUAL,
            document="52998224725",
            created_by=self.outsider,
            responsible_user=self.outsider,
        )

        self.trading = TradingCompany.objects.create(
            company=self.company,
            name="Cargill Agrícola",
            cnpj="60498706000157",
            created_by=self.admin,
        )
        self.warehouse = TradingWarehouse.objects.create(
            company=self.company,
            trading_company=self.trading,
            name="Terminal Sorriso",
            branch_cnpj="60498706000157",
            state_registration="123456789",
            city="Sorriso",
            state="MT",
            address="Rodovia BR-163, km 740",
            created_by=self.admin,
        )
        self.creditor = ThirdPartyCreditor.objects.create(
            company=self.company,
            category=ThirdPartyCreditor.Category.TRADING,
            trading_company=self.trading,
            name=self.trading.name,
            document=self.trading.cnpj,
            created_by=self.admin,
        )

        self.order_a = BarterOrder.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_a,
            order_number="PED-CPR-001",
            crop_year="2025/2026",
            package_value=Decimal("120000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=60000,
            due_date=date(2026, 4, 30),
            status=BarterOrder.Status.ACTIVE,
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.order_b = BarterOrder.objects.create(
            company=self.company,
            unit=self.unit_b,
            participant=self.producer_b,
            order_number="PED-CPR-002",
            crop_year="2025/2026",
            package_value=Decimal("80000.00"),
            locked_price_per_bag=Decimal("100.00"),
            locked_kg=48000,
            due_date=date(2026, 4, 30),
            status=BarterOrder.Status.ACTIVE,
            created_by=self.admin,
            responsible_user=self.owner_b,
        )

        self.contract_b = TradingContract.objects.create(
            company=self.company,
            unit=self.unit_b,
            contract_holder=TradingContract.ContractHolder.REVENDA,
            contract_number="CCV-REV-B",
            trading_company=self.trading,
            trading_name=self.trading.name,
            trading_cnpj=self.trading.cnpj,
            warehouse=self.warehouse,
            crop_year="2025/2026",
            delivery_location=self.warehouse.display_location,
            total_contract_kg=60000,
            assigned_to_revenda_kg=60000,
            settled_financial_kg=6000,
            currency=Currency.BRL,
            pricing_type=TradingContract.PricingType.FIXED,
            price_per_bag=Decimal("130.00"),
            created_by=self.admin,
            responsible_user=self.owner_b,
        )

        today = timezone.localdate()
        signed_pdf = SimpleUploadedFile(
            "cpr-signed.pdf",
            b"%PDF-1.4\n%signed",
            content_type="application/pdf",
        )
        cert_pdf = SimpleUploadedFile(
            "cpr-cert.pdf",
            b"%PDF-1.4\n%cert",
            content_type="application/pdf",
        )

        # CPR 1: Physical, registered at B3, endorsed, partially settled by contract_b, Unit A, owner_a
        self.cpr_registered = CPR.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_a,
            cpr_number="CPR-001",
            modality=CPR.Modality.PHYSICAL,
            holder_status=CPR.HolderStatus.ENDORSED,
            endorsed_to_creditor=self.creditor,
            crop_year="2025/2026",
            delivery_warehouse=self.warehouse,
            initial_kg=30000,
            settled_kg=6000,
            currency=Currency.BRL,
            issue_date=today - timedelta(days=30),
            due_date=today + timedelta(days=60),
            priority=1,
            registration_status=CPR.RegistrationStatus.REGISTERED,
            registry_entity=CPR.RegistryEntity.B3,
            registry_asset_code="B3-2026-001",
            registered_at=today - timedelta(days=20),
            signed_document=signed_pdf,
            registration_certificate=cert_pdf,
            status=CPR.Status.PARTIAL,
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.cpr_registered.orders.add(self.order_a, self.order_b)

        settlement = TradingSettlement.objects.create(
            trading_contract=self.contract_b,
            settled_at=today - timedelta(days=5),
            settled_kg=6000,
            net_received_brl=Decimal("13000.00"),
            created_by=self.admin,
        )
        SettlementCPRAllocation.objects.create(
            settlement=settlement,
            cpr=self.cpr_registered,
            settled_kg=6000,
        )
        CPRDocument.objects.create(
            cpr=self.cpr_registered,
            kind=CPRDocument.Kind.AMENDMENT,
            title="Aditivo de prazo",
            document=SimpleUploadedFile(
                "aditivo.pdf",
                b"%PDF-1.4\n%amendment",
                content_type="application/pdf",
            ),
            created_by=self.admin,
        )

        # CPR 2: Financial (CPR-F), open & past due (unregistered), Unit A, owner_a
        self.cpr_financial = CPR.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_a,
            cpr_number="CPR-002",
            modality=CPR.Modality.FINANCIAL,
            crop_year="2025/2026",
            delivery_unit=self.unit_a,
            initial_kg=0,
            settled_kg=0,
            currency=Currency.USD,
            reference_value=Decimal("25000.00"),
            financial_index="CBOT Soybeans",
            issue_date=today - timedelta(days=90),
            due_date=today - timedelta(days=5),
            priority=2,
            registration_status=CPR.RegistrationStatus.AWAITING_SIGNATURE,
            registry_entity=CPR.RegistryEntity.UNREGISTERED,
            status=CPR.Status.OPEN,
            created_by=self.admin,
            responsible_user=self.owner_a,
        )

        # CPR 3: Overdue, unregistered, Unit B, owner_b
        self.cpr_overdue = CPR.objects.create(
            company=self.company,
            unit=self.unit_b,
            participant=self.producer_b,
            cpr_number="CPR-003",
            modality=CPR.Modality.PHYSICAL,
            crop_year="2024/2025",
            initial_kg=12000,
            settled_kg=0,
            currency=Currency.BRL,
            reference_value=Decimal("18000.00"),
            issue_date=today - timedelta(days=120),
            due_date=today - timedelta(days=10),
            priority=3,
            status=CPR.Status.OVERDUE,
            created_by=self.admin,
            responsible_user=self.owner_b,
        )

        # CPR 4: Canceled CPR on Unit A (must be excluded from volume/financial/alert summaries)
        self.cpr_canceled = CPR.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_a,
            cpr_number="CPR-CAN",
            modality=CPR.Modality.PHYSICAL,
            crop_year="2025/2026",
            initial_kg=60000,
            settled_kg=0,
            currency=Currency.BRL,
            reference_value=Decimal("99999.00"),
            due_date=today + timedelta(days=30),
            priority=4,
            status=CPR.Status.CANCELED,
            created_by=self.admin,
            responsible_user=self.owner_a,
        )

        # CPR in another company
        self.cpr_other = CPR.objects.create(
            company=self.other_company,
            participant=self.other_producer,
            cpr_number="CPR-EXT-1",
            modality=CPR.Modality.PHYSICAL,
            crop_year="2025/2026",
            initial_kg=15000,
            due_date=today + timedelta(days=45),
            status=CPR.Status.OPEN,
            created_by=self.outsider,
            responsible_user=self.outsider,
        )

    def _toolkit(self, user, company=None) -> CPRToolkit:
        ctx = load_execution_context(
            user_id=user.pk,
            company_id=(company or self.company).pk,
        )
        return CPRToolkit(ctx)

    def test_summary_aggregates_volumes_modalities_and_alerts_excluding_canceled(self):
        data = self._toolkit(self.admin).summary()
        json.dumps(data)

        self.assertEqual(data["counts"]["total"], 4)
        self.assertEqual(data["counts"]["non_canceled"], 3)
        self.assertEqual(data["counts"]["by_status"]["partial"], 1)
        self.assertEqual(data["counts"]["by_status"]["open"], 1)
        self.assertEqual(data["counts"]["by_status"]["overdue"], 1)
        self.assertEqual(data["counts"]["by_status"]["canceled"], 1)
        self.assertEqual(data["counts"]["by_modality"]["physical"], 2)
        self.assertEqual(data["counts"]["by_modality"]["financial"], 1)

        # Non-canceled: 30000 + 0 + 12000 = 42000 kg (700 sacas); settled = 6000 kg (100 sacas)
        self.assertEqual(data["volumes"]["initial_kg"], 42000)
        self.assertEqual(data["volumes"]["initial_bags"], 700.0)
        self.assertEqual(data["volumes"]["settled_kg"], 6000)
        self.assertEqual(data["volumes"]["settled_bags"], 100.0)
        self.assertEqual(data["volumes"]["outstanding_kg"], 36000)
        self.assertEqual(data["volumes"]["outstanding_bags"], 600.0)
        self.assertEqual(data["volumes"]["settled_pct"], 14)

        self.assertEqual(data["financials"]["reference_brl"], 18000.0)
        self.assertEqual(data["financials"]["reference_usd"], 25000.0)

        self.assertEqual(data["alerts"]["overdue_count"], 1)
        self.assertEqual(data["alerts"]["past_due_open_count"], 1)
        self.assertEqual(data["alerts"]["unregistered_count"], 2)
        self.assertEqual(data["alerts"]["endorsed_count"], 1)

        filtered = self._toolkit(self.admin).summary(crop_year="2025/2026")
        self.assertEqual(filtered["counts"]["total"], 3)
        self.assertEqual(filtered["counts"]["non_canceled"], 2)

    def test_list_search_filters_ordering_and_clamping(self):
        tk = self._toolkit(self.admin)

        res_b3 = tk.list(search="b3")
        json.dumps(res_b3)
        self.assertEqual(res_b3["total_matching"], 1)
        self.assertEqual(res_b3["items"][0]["cpr_number"], "CPR-001")
        self.assertFalse(res_b3["items"][0]["needs_registration_alert"])
        self.assertEqual(res_b3["items"][0]["holder_status"], "endorsed")

        res_unreg = tk.list(unregistered_only=True)
        self.assertEqual(
            [item["cpr_number"] for item in res_unreg["items"]],
            ["CPR-002", "CPR-003"],
        )
        self.assertTrue(res_unreg["items"][0]["is_overdue"])
        self.assertEqual(res_unreg["items"][0]["days_overdue"], 5)

        res_fin = tk.list(modality="financial")
        self.assertEqual([item["cpr_number"] for item in res_fin["items"]], ["CPR-002"])
        self.assertEqual(res_fin["items"][0]["reference_value"], 25000.0)

        res_sorted = tk.list()
        self.assertEqual(
            [item["cpr_number"] for item in res_sorted["items"]],
            ["CPR-001", "CPR-002", "CPR-003", "CPR-CAN"],
        )

        with override_settings(AGENTS_TOOL_MAX_LIMIT=2):
            capped = self._toolkit(self.admin).list(limit=10)
            self.assertEqual(capped["total_matching"], 4)
            self.assertEqual(capped["returned"], 2)
            self.assertTrue(capped["truncated"])

    def test_get_returns_dossier_with_nested_isolation_and_safe_document_flags(self):
        # owner_a owns cpr_registered & order_a, but NOT order_b or contract_b (owned by owner_b)
        detail = self._toolkit(self.owner_a).get(cpr_id=self.cpr_registered.pk)
        json.dumps(detail)

        self.assertEqual(detail["cpr_number"], "CPR-001")
        self.assertEqual(detail["endorsed_to_name"], "Cargill Agrícola")
        self.assertEqual(detail["delivery_warehouse_name"], "Cargill Agrícola — Terminal Sorriso")
        self.assertTrue(detail["has_signed_document"])
        self.assertTrue(detail["has_registration_certificate"])

        # Only order_a is visible to owner_a; order_b is masked out
        self.assertEqual(
            [o["order_number"] for o in detail["orders"]],
            ["PED-CPR-001"],
        )

        # Settlement math stays intact while out-of-scope contract metadata is masked
        self.assertEqual(len(detail["settlement_allocations"]), 1)
        alloc = detail["settlement_allocations"][0]
        self.assertEqual(alloc["settled_kg"], 6000)
        self.assertEqual(alloc["settled_bags"], 100.0)
        self.assertIsNone(alloc["contract_id"])
        self.assertEqual(alloc["contract_number"], "")
        self.assertEqual(alloc["trading_name"], "")

        # Additional documents expose only safe metadata
        self.assertEqual(len(detail["documents"]), 1)
        self.assertEqual(detail["documents"][0]["kind"], "amendment")
        self.assertEqual(detail["documents"][0]["title"], "Aditivo de prazo")
        self.assertTrue(detail["documents"][0]["has_document"])

        # Admin sees full linked orders and trading contract metadata
        admin_detail = self._toolkit(self.admin).get(cpr_id=self.cpr_registered.pk)
        self.assertEqual(
            {o["order_number"] for o in admin_detail["orders"]},
            {"PED-CPR-001", "PED-CPR-002"},
        )
        self.assertEqual(
            admin_detail["settlement_allocations"][0]["contract_id"],
            self.contract_b.pk,
        )
        self.assertEqual(
            admin_detail["settlement_allocations"][0]["contract_number"],
            "CCV-REV-B",
        )

    def test_scoping_and_portfolio_transfer(self):
        # SELECTED_UNITS sees only Unit A CPRs
        branch_res = self._toolkit(self.branch_user).list()
        self.assertEqual(
            {item["cpr_number"] for item in branch_res["items"]},
            {"CPR-001", "CPR-002", "CPR-CAN"},
        )

        # Zero assigned units -> empty
        no_units_user = UserModel.objects.create_user(
            username="cpr_tk_nounits", password="secret"
        )
        CompanyMembership.objects.create(
            company=self.company,
            user=no_units_user,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            active=True,
        )
        self.assertEqual(self._toolkit(no_units_user).list()["total_matching"], 0)
        self.assertEqual(self._toolkit(no_units_user).summary()["counts"]["total"], 0)

        # OWN_RECORDS sees only responsible_user CPRs
        self.assertEqual(
            {item["cpr_number"] for item in self._toolkit(self.owner_b).list()["items"]},
            {"CPR-003"},
        )
        # Anti-probing for out-of-scope participant_id
        self.assertEqual(
            self._toolkit(self.owner_a).list(participant_id=self.producer_b.pk)[
                "total_matching"
            ],
            0,
        )

        # Portfolio transfer shifts CPR ownership immediately
        transfer_user_portfolio(
            company=self.company,
            actor=self.admin,
            source_user=self.owner_b,
            target_user=self.owner_a,
        )
        self.assertEqual(self._toolkit(self.owner_b).list()["total_matching"], 0)
        self.assertIn(
            "CPR-003",
            {item["cpr_number"] for item in self._toolkit(self.owner_a).list()["items"]},
        )

    def test_personal_workspace_hides_corporate_fields(self):
        personal, _ = create_personal_workspace(user=self.owner_a)
        personal_prod = Participant.objects.create(
            company=personal,
            name="Produtor Pessoal",
            person_type=Participant.PersonType.INDIVIDUAL,
            document="52998224725",
            created_by=self.owner_a,
            responsible_user=self.owner_a,
        )
        cpr = CPR.objects.create(
            company=personal,
            participant=personal_prod,
            cpr_number="CPR-PF-1",
            modality=CPR.Modality.PHYSICAL,
            crop_year="2025/2026",
            initial_kg=6000,
            due_date=date(2026, 5, 1),
            status=CPR.Status.OPEN,
            created_by=self.owner_a,
            responsible_user=self.owner_a,
        )

        res = self._toolkit(self.owner_a, company=personal).list()
        self.assertEqual(res["total_matching"], 1)
        self.assertNotIn("unit_name", res["items"][0])
        self.assertNotIn("responsible_name", res["items"][0])

        detail = self._toolkit(self.owner_a, company=personal).get(cpr_id=cpr.pk)
        self.assertNotIn("unit_name", detail)
        self.assertNotIn("responsible_name", detail)

    def test_idor_neutral_errors_validation_and_unsupported_ops(self):
        with self.assertRaisesMessage(AgentNotFoundError, DEFAULT_NOT_FOUND_MESSAGE):
            self._toolkit(self.admin).get(cpr_id=self.cpr_other.pk)

        with self.assertRaisesMessage(AgentNotFoundError, DEFAULT_NOT_FOUND_MESSAGE):
            self._toolkit(self.branch_user).get(cpr_id=self.cpr_overdue.pk)

        with self.assertRaisesMessage(AgentNotFoundError, DEFAULT_NOT_FOUND_MESSAGE):
            self._toolkit(self.owner_a).get(cpr_id=self.cpr_overdue.pk)

        tk = self._toolkit(self.admin)
        with self.assertRaises(AgentValidationError):
            tk.summary(status="invalido")
        with self.assertRaises(AgentValidationError):
            tk.list(modality="cripto")
        with self.assertRaises(AgentValidationError):
            tk.list(unregistered_only="sim")  # type: ignore[arg-type]
        with self.assertRaises(AgentValidationError):
            tk.list(participant_id=True)  # type: ignore[arg-type]
        with self.assertRaises(AgentValidationError):
            tk.get(cpr_id=0)
        with self.assertRaises(AgentValidationError):
            tk.list(limit=True)  # type: ignore[arg-type]
        with self.assertRaises(AgentUnsupportedOperationError):
            tk.create()
