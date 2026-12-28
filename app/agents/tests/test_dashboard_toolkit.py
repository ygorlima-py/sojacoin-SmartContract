"""Unit and security tests for ``DashboardToolkit``."""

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

from agents.exceptions import AgentUnsupportedOperationError
from agents.runtime import load_execution_context
from agents.toolkits import DashboardToolkit
from barter.models import CPR, BarterOrder, TradingContract
from companies.models import Company, CompanyMembership, MembershipRole, Unit, UnitAccess
from companies.services.ownership import transfer_user_portfolio
from companies.services.workspaces import create_personal_workspace
from participants.models import Participant
from receipts.models import Receipt, ReceiptDocument, WeighingTicket

UserModel = get_user_model()


class DashboardToolkitTests(TestCase):
    """Verify DashboardToolkit scoping, receipt gating, portfolio transfers, and payload shape."""

    def setUp(self) -> None:
        self._media_dir = tempfile.TemporaryDirectory()
        self._media_override = override_settings(
            MEDIA_ROOT=Path(self._media_dir.name),
            RECEIPT_DOCUMENT_MAX_PDF_SIZE=1024 * 1024,
        )
        self._media_override.enable()

        self.admin = UserModel.objects.create_user(
            username="dash_tk_admin",
            password="secret",
        )
        self.branch_user = UserModel.objects.create_user(
            username="dash_tk_branch",
            password="secret",
        )
        self.owner_a = UserModel.objects.create_user(
            username="dash_tk_owner_a",
            password="secret",
        )
        self.owner_b = UserModel.objects.create_user(
            username="dash_tk_owner_b",
            password="secret",
        )
        self.receiver = UserModel.objects.create_user(
            username="dash_tk_receiver",
            password="secret",
        )

        self.company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Cerealista Modelo Ltda",
            trade_name="Cerealista Modelo",
            cnpj="11222333000181",
            active=True,
        )
        self.unit_a = Unit.objects.create(
            company=self.company,
            name="Unidade A",
            code="UNIT-A",
            cnpj="11222333000262",
            is_warehouse=True,
            active=True,
        )
        self.unit_b = Unit.objects.create(
            company=self.company,
            name="Unidade B",
            code="UNIT-B",
            cnpj="11222333000343",
            is_warehouse=True,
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

        # SELECTED_UNITS without warehouse receiving permission -> zero receipt visibility.
        self.branch_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.branch_user,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            can_receive_grains=False,
            active=True,
        )
        UnitAccess.objects.create(
            membership=self.branch_membership,
            unit=self.unit_a,
            can_view=True,
            active=True,
        )

        # SELECTED_UNITS with warehouse receiving on unit_a only.
        self.receiver_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.receiver,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            can_receive_grains=True,
            active=True,
        )
        UnitAccess.objects.create(
            membership=self.receiver_membership,
            unit=self.unit_a,
            can_view=True,
            can_receive=True,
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

        # Producer & records in Unit A owned by owner_a
        self.producer_a = Participant.objects.create(
            company=self.company,
            name="Produtor Alfa",
            wallet_address="0x1111111111111111111111111111111111111111",
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.producer_a.units.add(self.unit_a)

        # Producer & records in Unit B owned by admin
        self.producer_b = Participant.objects.create(
            company=self.company,
            name="Produtor Beta",
            wallet_address="0x2222222222222222222222222222222222222222",
            created_by=self.admin,
            responsible_user=self.admin,
        )
        self.producer_b.units.add(self.unit_b)

        past_due = date.today() - timedelta(days=5)
        self.order_a = BarterOrder.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_a,
            order_number="PED-A-01",
            crop_year="2025/2026",
            package_value=Decimal("100000.00"),
            locked_price_per_bag=Decimal("100.00"),
            locked_kg=60_000,
            due_date=past_due,
            status=BarterOrder.Status.DEFAULTED,
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.order_b = BarterOrder.objects.create(
            company=self.company,
            unit=self.unit_b,
            participant=self.producer_b,
            order_number="PED-B-01",
            crop_year="2025/2026",
            package_value=Decimal("100000.00"),
            locked_price_per_bag=Decimal("100.00"),
            locked_kg=60_000,
            due_date=date.today() + timedelta(days=30),
            status=BarterOrder.Status.ACTIVE,
            created_by=self.admin,
            responsible_user=self.admin,
        )
        self.cpr_a = CPR.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_a,
            cpr_number="CPR-A-01",
            crop_year="2025/2026",
            initial_kg=60_000,
            due_date=past_due,
            status=CPR.Status.OVERDUE,
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        self.contract_b = TradingContract.objects.create(
            company=self.company,
            unit=self.unit_b,
            contract_holder=TradingContract.ContractHolder.PRODUCER,
            participant=self.producer_b,
            trading_name="Trading B",
            trading_cnpj="44555666000170",
            contract_number="CCV-B-01",
            delivery_location="Sorriso/MT",
            crop_year="2025/2026",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            price_per_bag=Decimal("120.00"),
            created_by=self.admin,
            responsible_user=self.admin,
        )

        self.receipt_a = Receipt.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.producer_a,
            crop_year="2025/2026",
            status=Receipt.Status.CONFIRMED,
            created_by=self.admin,
            responsible_user=self.owner_a,
        )
        ReceiptDocument.objects.create(
            receipt=self.receipt_a,
            kind=ReceiptDocument.Kind.WEIGHING_TICKET,
            original_filename="romaneio.pdf",
            pdf_file=SimpleUploadedFile(
                "romaneio.pdf",
                b"%PDF-1.7\nDashboard toolkit test document.\n%%EOF\n",
                content_type="application/pdf",
            ),
            uploaded_by=self.admin,
        )
        WeighingTicket.objects.create(
            receipt=self.receipt_a,
            gross_weight_kg=45_000,
            tare_weight_kg=15_000,
            moisture_bps=1400,
            impurities_bps=100,
            damaged_grain_bps=100,
            moisture_deduction_kg=300,
            impurities_deduction_kg=100,
            damaged_grain_deduction_kg=100,
            other_deductions_kg=0,
            weighing_ticket_hash="0x" + "a" * 64,
            weighed_at=timezone.now(),
        )
        self.receipt_b = Receipt.objects.create(
            company=self.company,
            unit=self.unit_b,
            participant=self.producer_b,
            crop_year="2025/2026",
            status=Receipt.Status.NEEDS_REVIEW,
            created_by=self.admin,
            responsible_user=self.admin,
        )

    def tearDown(self) -> None:
        self._media_override.disable()
        self._media_dir.cleanup()
        super().tearDown()

    def test_admin_summary_includes_all_scoped_counts_receipts_and_clean_payload(self) -> None:
        tk = DashboardToolkit(
            load_execution_context(user_id=self.admin.pk, company_id=self.company.pk)
        )
        data = tk.summary()

        # Payload must serialize cleanly and contain no HTML icons or URLs.
        serialized = json.dumps(data)
        self.assertNotIn("fa-solid", serialized)
        self.assertNotIn("quick_links", serialized)

        self.assertEqual(data["workspace"]["name"], "Cerealista Modelo")
        self.assertTrue(data["workspace"]["is_admin"])
        self.assertEqual(
            data["counts"],
            {
                "producers": 2,
                "active_orders": 2,
                "overdue_orders": 1,
                "open_cprs": 1,
                "overdue_cprs": 1,
                "active_contracts": 1,
            },
        )
        self.assertIsNotNone(data["receipts"])
        self.assertEqual(data["receipts"]["confirmed"], 1)
        self.assertEqual(data["receipts"]["needs_review"], 1)
        self.assertEqual(len(data["receipts"]["recent"]), 2)
        receipt_a_entry = next(
            item for item in data["receipts"]["recent"] if item["id"] == self.receipt_a.pk
        )
        self.assertEqual(receipt_a_entry["net_weight_kg"], 29_500)
        self.assertTrue(data["capabilities"]["can_manage_team"])

        # Permissive contract: unimplemented verbs raise AgentUnsupportedOperationError.
        with self.assertRaises(AgentUnsupportedOperationError):
            tk.list()
        with self.assertRaises(AgentUnsupportedOperationError):
            tk.get()

    def test_selected_units_and_receipt_permissions_hide_unauthorized_data(self) -> None:
        # branch_user has unit_a view access only, no can_receive_grains -> receipts hidden.
        branch_tk = DashboardToolkit(
            load_execution_context(user_id=self.branch_user.pk, company_id=self.company.pk)
        )
        branch_data = branch_tk.summary()
        self.assertEqual(
            branch_data["counts"],
            {
                "producers": 1,
                "active_orders": 1,
                "overdue_orders": 1,
                "open_cprs": 1,
                "overdue_cprs": 1,
                "active_contracts": 0,
            },
        )
        self.assertIsNone(branch_data["receipts"])
        self.assertFalse(branch_data["capabilities"]["can_browse_receipts"])
        self.assertFalse(branch_data["capabilities"]["can_manage_team"])
        alert_codes = {alert["code"] for alert in branch_data["alerts"]}
        self.assertEqual(alert_codes, {"overdue_orders", "overdue_cprs"})

        # receiver has unit_a receiving access -> sees receipt_a only, never receipt_b.
        receiver_tk = DashboardToolkit(
            load_execution_context(user_id=self.receiver.pk, company_id=self.company.pk)
        )
        receiver_data = receiver_tk.summary()
        self.assertEqual(receiver_data["receipts"]["confirmed"], 1)
        self.assertEqual(receiver_data["receipts"]["needs_review"], 0)
        self.assertEqual(
            [item["id"] for item in receiver_data["receipts"]["recent"]],
            [self.receipt_a.pk],
        )

    def test_own_records_follows_responsible_user_after_portfolio_transfer(self) -> None:
        owner_a_tk = DashboardToolkit(
            load_execution_context(user_id=self.owner_a.pk, company_id=self.company.pk)
        )
        owner_b_tk = DashboardToolkit(
            load_execution_context(user_id=self.owner_b.pk, company_id=self.company.pk)
        )

        self.assertEqual(owner_a_tk.summary()["counts"]["producers"], 1)
        self.assertEqual(owner_a_tk.summary()["counts"]["active_orders"], 1)
        self.assertEqual(owner_b_tk.summary()["counts"]["producers"], 0)
        self.assertEqual(owner_b_tk.summary()["counts"]["active_orders"], 0)

        transfer_user_portfolio(
            company=self.company,
            actor=self.admin,
            source_user=self.owner_a,
            target_user=self.owner_b,
        )

        # Fresh contexts reflect portfolio transfer immediately.
        owner_a_after = DashboardToolkit(
            load_execution_context(user_id=self.owner_a.pk, company_id=self.company.pk)
        )
        owner_b_after = DashboardToolkit(
            load_execution_context(user_id=self.owner_b.pk, company_id=self.company.pk)
        )
        self.assertEqual(owner_a_after.summary()["counts"]["producers"], 0)
        self.assertEqual(owner_a_after.summary()["counts"]["active_orders"], 0)
        self.assertEqual(owner_b_after.summary()["counts"]["producers"], 1)
        self.assertEqual(owner_b_after.summary()["counts"]["active_orders"], 1)
        self.assertEqual(owner_b_after.summary()["counts"]["open_cprs"], 1)

    def test_personal_workspace_summary_is_isolated_and_non_corporate(self) -> None:
        personal_company, _ = create_personal_workspace(user=self.owner_a)
        personal_tk = DashboardToolkit(
            load_execution_context(user_id=self.owner_a.pk, company_id=personal_company.pk)
        )
        data = personal_tk.summary()

        self.assertEqual(data["workspace"]["workspace_type"], Company.WorkspaceType.PERSONAL)
        self.assertFalse(data["capabilities"]["can_manage_team"])
        self.assertEqual(data["counts"]["producers"], 0)
        self.assertEqual(data["counts"]["active_orders"], 0)
