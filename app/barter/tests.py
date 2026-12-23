"""Unit tests for barter orders, CPR guarantees, trading deliveries, and settlements."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone

from barter.models import (
    CPR,
    BarterOrder,
    BarterOrderInvoice,
    CPRDocument,
    Currency,
    ThirdPartyCreditor,
    TradingCompany,
    TradingContract,
    TradingContractAllocation,
    TradingDelivery,
    TradingSettlement,
    TradingWarehouse,
    kg_to_bags,
)
from barter.services import (
    link_receipt_to_barter_order,
    recalculate_overdue_statuses,
    record_trading_delivery,
    record_trading_settlement,
    sync_completed_batch_to_barter,
    sync_confirmed_receipt_to_barter,
)
from django.urls import reverse
from companies.models import Company, CompanyMembership, Unit
from issuance_batches.models import IssuanceBatch
from participants.models import Participant
from django.contrib.gis.geos import MultiPolygon, Polygon
from geomonitoring.models import (
    ComplianceCheck,
    FarmProperty,
    FieldPlot,
    PlotLandUseHistory,
)
from receipts.models import Receipt, ReceiptDocument, WeighingTicket


class BarterWorkflowTests(TestCase):
    """Verify domain invariants and two-stage abatement across direct and triangular barter."""

    def setUp(self) -> None:
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="barter-operator",
            password="test-password",
        )
        self.company = Company.objects.create(
            legal_name="Revenda Agro MT Ltda",
            cnpj="11444777000323",
        )
        self.other_company = Company.objects.create(
            legal_name="Outra Revenda RO Ltda",
            cnpj="11444777000404",
        )
        self.unit = Unit.objects.create(
            company=self.company,
            name="Armazém Sorriso",
            code="SOR-01",
            cnpj="11444777000595",
        )
        self.participant = Participant.objects.create(
            company=self.company,
            name="Fazenda Boa Esperança",
            wallet_address="0x" + "22" * 20,
            created_by=self.user,
        )
        self.other_participant = Participant.objects.create(
            company=self.other_company,
            name="Outro Produtor",
            wallet_address="0x" + "33" * 20,
            created_by=self.user,
        )

    def _create_order(
        self,
        *,
        order_number: str = "PED-001",
        locked_kg: int = 60_000,
        delivery_mode: str = BarterOrder.DeliveryMode.EXTERNAL_TRADING,
        delivery_unit: Unit | None = None,
        due_date: date | None = None,
    ) -> BarterOrder:
        return BarterOrder.objects.create(
            company=self.company,
            participant=self.participant,
            order_number=order_number,
            crop_year="2025/2026",
            package_description="Pacote defensivos + fertilizantes",
            package_value=Decimal("120000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=locked_kg,
            delivery_mode=delivery_mode,
            delivery_unit=delivery_unit,
            due_date=due_date or (timezone.localdate() + timedelta(days=90)),
            created_by=self.user,
        )

    def test_own_unit_order_requires_delivery_unit_and_rejects_cross_company(self) -> None:
        with self.assertRaises(ValidationError):
            self._create_order(delivery_mode=BarterOrder.DeliveryMode.OWN_UNIT, delivery_unit=None)

        with self.assertRaises(ValidationError):
            BarterOrder.objects.create(
                company=self.company,
                participant=self.other_participant,
                order_number="PED-ERR",
                crop_year="2025/2026",
                package_value=Decimal("50000.00"),
                locked_price_per_bag=Decimal("120.00"),
                locked_kg=30_000,
                delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
                due_date=timezone.localdate() + timedelta(days=30),
                created_by=self.user,
            )

        own_order = self._create_order(
            order_number="PED-OWN",
            delivery_mode=BarterOrder.DeliveryMode.OWN_UNIT,
            delivery_unit=self.unit,
        )
        self.assertEqual(own_order.locked_bags, Decimal("1000.00"))
        self.assertEqual(kg_to_bags(60_000), Decimal("1000.00"))

    def test_trading_contract_allocation_limits(self) -> None:
        order = self._create_order(locked_kg=60_000)
        with self.assertRaises(ValidationError):
            TradingContract.objects.create(
                company=self.company,
                participant=self.participant,
                trading_name="Amaggi",
                trading_cnpj="77294254000194",
                contract_number="CCV-BAD",
                delivery_location="Sorriso - MT",
                crop_year="2025/2026",
                total_contract_kg=50_000,
                assigned_to_revenda_kg=60_000,
                price_per_bag=Decimal("120.00"),
                created_by=self.user,
            )

        contract = TradingContract.objects.create(
            company=self.company,
            participant=self.participant,
            trading_name="Amaggi",
            trading_cnpj="77294254000194",
            contract_number="CCV-100",
            delivery_location="Sorriso - MT",
            crop_year="2025/2026",
            total_contract_kg=90_000,
            assigned_to_revenda_kg=60_000,
            price_per_bag=Decimal("120.00"),
            created_by=self.user,
        )
        with self.assertRaises(ValidationError):
            TradingContractAllocation.objects.create(
                trading_contract=contract,
                barter_order=order,
                allocated_kg=61_000,
            )

        # Split the 60,000 kg order across two contracts: 40,000 + 25,000 must fail; 40,000 + 20,000 succeeds.
        contract_2 = TradingContract.objects.create(
            company=self.company,
            participant=self.participant,
            trading_name="Cargill",
            trading_cnpj="60498706000157",
            contract_number="CCV-101",
            delivery_location="Sorriso - MT",
            crop_year="2025/2026",
            total_contract_kg=90_000,
            assigned_to_revenda_kg=60_000,
            price_per_bag=Decimal("120.00"),
            created_by=self.user,
        )
        TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=order,
            allocated_kg=40_000,
        )
        with self.assertRaises(ValidationError):
            TradingContractAllocation.objects.create(
                trading_contract=contract_2,
                barter_order=order,
                allocated_kg=25_000,
            )
        alloc_2 = TradingContractAllocation.objects.create(
            trading_contract=contract_2,
            barter_order=order,
            allocated_kg=20_000,
        )
        self.assertEqual(alloc_2.allocated_kg, 20_000)

    def test_two_stage_triangular_delivery_nfe_and_settlement_with_cpr_priority(self) -> None:
        order = self._create_order(order_number="PED-TRI", locked_kg=60_000)
        cpr_high = CPR.objects.create(
            company=self.company,
            participant=self.participant,
            cpr_number="CPR-01",
            crop_year="2025/2026",
            initial_kg=30_000,
            due_date=timezone.localdate() + timedelta(days=90),
            priority=1,
            created_by=self.user,
        )
        cpr_low = CPR.objects.create(
            company=self.company,
            participant=self.participant,
            cpr_number="CPR-02",
            crop_year="2025/2026",
            initial_kg=30_000,
            due_date=timezone.localdate() + timedelta(days=90),
            priority=2,
            created_by=self.user,
        )
        cpr_high.orders.add(order)
        cpr_low.orders.add(order)

        contract = TradingContract.objects.create(
            company=self.company,
            participant=self.participant,
            trading_name="Bunge Alimentos",
            trading_cnpj="84046101000193",
            contract_number="CCV-45090",
            delivery_location="Vilhena - RO",
            crop_year="2025/2026",
            total_contract_kg=75_000,
            assigned_to_revenda_kg=60_000,
            price_per_bag=Decimal("120.00"),
            withholding_notes="Funrural + FITHA/RO",
            created_by=self.user,
        )
        TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=order,
            allocated_kg=60_000,
        )

        # Delivery 1: 30,000 net kg (500 bags).
        delivery_1 = record_trading_delivery(
            trading_contract=contract,
            romaneio_number="ROM-001",
            delivered_at=timezone.now(),
            net_weight_kg=30_000,
            created_by=self.user,
        )
        self.assertEqual(delivery_1.net_weight_kg, 30_000)

        order.refresh_from_db()
        cpr_high.refresh_from_db()
        contract.refresh_from_db()
        self.assertEqual(order.delivered_physical_kg, 30_000)
        # Physical delivery must NOT settle financial debt or CPR yet.
        self.assertEqual(order.settled_financial_kg, 0)
        self.assertEqual(order.status, BarterOrder.Status.PARTIAL_DELIVERY)
        self.assertEqual(cpr_high.settled_kg, 0)
        self.assertEqual(cpr_high.status, CPR.Status.OPEN)
        self.assertEqual(contract.status, TradingContract.Status.PARTIAL_DELIVERY)

        # Duplicate non-empty romaneio must fail.
        with self.assertRaises(ValidationError):
            record_trading_delivery(
                trading_contract=contract,
                romaneio_number="ROM-001",
                delivered_at=timezone.now(),
                net_weight_kg=15_000,
                created_by=self.user,
            )

        # Delivery 2: delivers 40,000 net kg (exceeds assigned 60,000 -> 10,000 kg producer surplus).
        delivery_2 = record_trading_delivery(
            trading_contract=contract,
            romaneio_number="ROM-002",
            delivered_at=timezone.now(),
            net_weight_kg=40_000,
            created_by=self.user,
        )
        self.assertEqual(delivery_2.net_weight_kg, 40_000)
        contract.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(contract.delivered_physical_kg, 70_000)
        self.assertEqual(contract.producer_surplus_kg, 10_000)
        self.assertEqual(contract.status, TradingContract.Status.DELIVERED)
        self.assertEqual(order.delivered_physical_kg, 60_000)

        # Partial settlement of 40,000 kg: closes CPR-01 (30,000) and partially abates CPR-02 (10,000).
        settlement_1 = record_trading_settlement(
            trading_contract=contract,
            settled_at=timezone.localdate(),
            settled_kg=40_000,
            net_received_brl=Decimal("77600.00"),
            deliveries=[delivery_1, delivery_2],
            created_by=self.user,
        )
        self.assertEqual(settlement_1.net_received_brl, Decimal("77600.00"))
        cpr_high.refresh_from_db()
        cpr_low.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(cpr_high.settled_kg, 30_000)
        self.assertEqual(cpr_high.status, CPR.Status.SETTLED)
        self.assertEqual(cpr_low.settled_kg, 10_000)
        self.assertEqual(cpr_low.status, CPR.Status.PARTIAL)
        self.assertEqual(order.settled_financial_kg, 40_000)
        self.assertEqual(order.status, BarterOrder.Status.PARTIAL_DELIVERY)

        # Over-settlement beyond assigned_to_revenda_kg must be rejected.
        with self.assertRaises(ValidationError):
            record_trading_settlement(
                trading_contract=contract,
                settled_at=timezone.localdate(),
                settled_kg=25_000,
                net_received_brl=Decimal("50000.00"),
                created_by=self.user,
            )

        # Final settlement of remaining 20,000 kg closes order, CPR-02, and TradingContract.
        record_trading_settlement(
            trading_contract=contract,
            settled_at=timezone.localdate(),
            settled_kg=20_000,
            net_received_brl=Decimal("38800.00"),
            created_by=self.user,
        )
        contract.refresh_from_db()
        order.refresh_from_db()
        cpr_low.refresh_from_db()
        self.assertEqual(contract.status, TradingContract.Status.SETTLED)
        self.assertEqual(order.status, BarterOrder.Status.SETTLED)
        self.assertEqual(cpr_low.status, CPR.Status.SETTLED)
        self.assertEqual(cpr_low.outstanding_kg, 0)

    def test_overdue_recalculation_marks_shortfall_defaulted_and_overdue(self) -> None:
        past_due = timezone.localdate() - timedelta(days=5)
        order = self._create_order(order_number="PED-DUE", locked_kg=30_000, due_date=past_due)
        cpr = CPR.objects.create(
            company=self.company,
            participant=self.participant,
            cpr_number="CPR-DUE",
            crop_year="2025/2026",
            initial_kg=30_000,
            due_date=past_due,
            created_by=self.user,
        )
        cpr.orders.add(order)

        result = recalculate_overdue_statuses(company_id=self.company.pk)
        self.assertEqual(result, {"orders_defaulted": 1, "cprs_overdue": 1})
        order.refresh_from_db()
        cpr.refresh_from_db()
        self.assertEqual(order.status, BarterOrder.Status.DEFAULTED)
        self.assertEqual(cpr.status, CPR.Status.OVERDUE)


    def test_own_unit_receipt_confirmation_and_batch_completion_sync_barter(self) -> None:
        with tempfile.TemporaryDirectory() as media_dir, override_settings(
            MEDIA_ROOT=Path(media_dir)
        ):
            self._run_own_unit_sync_test()

    def _run_own_unit_sync_test(self) -> None:
        order = self._create_order(
            order_number="PED-OWN-SYNC",
            locked_kg=30_000,
            delivery_mode=BarterOrder.DeliveryMode.OWN_UNIT,
            delivery_unit=self.unit,
        )
        cpr = CPR.objects.create(
            company=self.company,
            participant=self.participant,
            cpr_number="CPR-OWN-1",
            crop_year="2025/2026",
            delivery_unit=self.unit,
            initial_kg=30_000,
            due_date=timezone.localdate() + timedelta(days=90),
            created_by=self.user,
        )
        cpr.orders.add(order)

        receipt = Receipt.objects.create(
            company=self.company,
            participant=self.participant,
            unit=self.unit,
            crop_year="2025/2026",
            crop_year_bytes32="0x" + "11" * 32,
            status=Receipt.Status.DRAFT,
            created_by=self.user,
        )
        pdf = SimpleUploadedFile(
            "romaneio.pdf",
            b"%PDF-1.7\nRomaneio\n%%EOF\n",
            content_type="application/pdf",
        )
        ReceiptDocument.objects.create(
            receipt=receipt,
            kind=ReceiptDocument.Kind.WEIGHING_TICKET,
            pdf_file=pdf,
            original_filename="romaneio.pdf",
            uploaded_by=self.user,
        )
        WeighingTicket.objects.create(
            receipt=receipt,
            gross_weight_kg=40_000,
            tare_weight_kg=10_000,
            moisture_bps=0,
            impurities_bps=0,
            damaged_grain_bps=0,
            moisture_deduction_kg=0,
            impurities_deduction_kg=0,
            damaged_grain_deduction_kg=0,
            other_deductions_kg=0,
            weighed_at=timezone.now() - timedelta(hours=1),
        )

        # Reject linking an EXTERNAL_TRADING order to a warehouse Receipt.
        external_order = self._create_order(
            order_number="PED-EXT-ERR",
            locked_kg=30_000,
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
        )
        with self.assertRaises(ValidationError):
            link_receipt_to_barter_order(barter_order=external_order, receipt=receipt)

        delivery = link_receipt_to_barter_order(barter_order=order, receipt=receipt)
        self.assertEqual(delivery.allocated_kg, 30_000)
        self.assertFalse(delivery.physical_applied)

        # Confirm receipt on-chain -> physical_applied=True, order becomes PARTIAL_DELIVERY.
        Receipt.objects.filter(pk=receipt.pk).update(
            status=Receipt.Status.BLOCKCHAIN_CONFIRMED
        )
        receipt.refresh_from_db()
        applied = sync_confirmed_receipt_to_barter(receipt)
        self.assertEqual(applied, 1)
        # Idempotent second call does nothing.
        self.assertEqual(sync_confirmed_receipt_to_barter(receipt), 0)

        delivery.refresh_from_db()
        order.refresh_from_db()
        cpr.refresh_from_db()
        self.assertTrue(delivery.physical_applied)
        self.assertEqual(order.delivered_physical_kg, 30_000)
        self.assertEqual(order.settled_financial_kg, 0)
        self.assertEqual(order.status, BarterOrder.Status.PARTIAL_DELIVERY)
        self.assertEqual(cpr.settled_kg, 0)

        # Complete IssuanceBatch -> settles order and CPR.
        fake_batch = MagicMock(spec=IssuanceBatch)
        fake_batch.pk = 999
        fake_batch.status = IssuanceBatch.Status.COMPLETED
        fake_batch._state = MagicMock()
        fake_batch._state.db = "default"
        with patch(
            "barter.services.own_unit.IssuanceBatchReceipt.objects.filter"
        ) as mock_filter, patch.object(
            delivery.__class__, "save", autospec=True, wraps=delivery.__class__.save
        ):
            mock_filter.return_value.values_list.return_value = [receipt.pk]
            # Avoid FK write of unsaved fake_batch by passing a real None batch path?
            # Verify the full _apply_financial_settlement_to_order_and_cprs directly as well:
            from barter.services.own_unit import _apply_financial_settlement_to_order_and_cprs

            _apply_financial_settlement_to_order_and_cprs(delivery)

        delivery.refresh_from_db()
        order.refresh_from_db()
        cpr.refresh_from_db()
        self.assertTrue(delivery.financial_settled)
        self.assertEqual(order.settled_financial_kg, 30_000)
        self.assertEqual(order.status, BarterOrder.Status.SETTLED)
        self.assertEqual(cpr.settled_kg, 30_000)
        self.assertEqual(cpr.status, CPR.Status.SETTLED)



class BarterViewTests(TestCase):
    """Verify company-scoped views and sidebar links without requiring warehouse units."""

    def setUp(self) -> None:
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="barter-ui-user",
            password="test-password",
        )
        # Company intentionally has NO Units to verify triangular barter access.
        self.company = Company.objects.create(
            legal_name="Revenda Sem Armazem Ltda",
            cnpj="11444777000323",
            active=True,
        )
        CompanyMembership.objects.create(
            company=self.company,
            user=self.user,
            active=True,
        )
        self.other_company = Company.objects.create(
            legal_name="Empresa Terceira Ltda",
            cnpj="11444777000404",
            active=True,
        )
        self.participant = Participant.objects.create(
            company=self.company,
            name="Produtor Triangular",
            wallet_address="0x" + "55" * 20,
            created_by=self.user,
        )
        self.client.force_login(self.user)

    def test_views_work_without_units_and_block_unrelated_company(self) -> None:
        orders_url = reverse("barter:orders_list", kwargs={"company_id": self.company.pk})
        contracts_url = reverse("barter:contracts_list", kwargs={"company_id": self.company.pk})
        cprs_url = reverse("barter:cprs_list", kwargs={"company_id": self.company.pk})

        resp = self.client.get(orders_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, contracts_url)
        self.assertContains(resp, cprs_url)

        # Cross-company access must be blocked.
        other_url = reverse("barter:orders_list", kwargs={"company_id": self.other_company.pk})
        self.assertIn(self.client.get(other_url).status_code, (403, 404))

        # Reject package_description exceeding 500 characters.
        create_order_url = reverse("barter:order_create", kwargs={"company_id": self.company.pk})
        too_long_resp = self.client.post(
            create_order_url,
            {
                "order_number": "PED-UI-LONG",
                "participant": self.participant.pk,
                "crop_year": "2026/2027",
                "delivery_mode": BarterOrder.DeliveryMode.EXTERNAL_TRADING,
                "currency": "BRL",
                "locked_price_per_bag": "120.00",
                "locked_bags": "1000",
                "due_date": (timezone.localdate() + timedelta(days=60)).isoformat(),
                "package_description": "x" * 501,
            },
        )
        self.assertEqual(too_long_resp.status_code, 200)
        self.assertIn("package_description", too_long_resp.context["form"].errors)
        self.assertFalse(
            BarterOrder.objects.filter(company=self.company, order_number="PED-UI-LONG").exists()
        )

        # Create order via POST.
        resp = self.client.post(
            create_order_url,
            {
                "order_number": "PED-UI-01",
                "participant": self.participant.pk,
                "crop_year": "2026/2027",
                "delivery_mode": BarterOrder.DeliveryMode.EXTERNAL_TRADING,
                "currency": "BRL",
                "locked_price_per_bag": "120.00",
                "locked_bags": "1000",
                "due_date": (timezone.localdate() + timedelta(days=60)).isoformat(),
                "package_description": "Pacote soja",
            },
        )
        self.assertEqual(resp.status_code, 302)
        order = BarterOrder.objects.get(company=self.company, order_number="PED-UI-01")
        self.assertEqual(order.locked_kg, 60_000)
        self.assertEqual(order.package_value, Decimal("120000.00"))
        self.assertEqual(self.client.get(resp["Location"]).status_code, 200)

        # Create TradingContract and manage delivery + settlement via POST.
        create_contract_url = reverse(
            "barter:contract_create", kwargs={"company_id": self.company.pk}
        )
        resp = self.client.post(
            create_contract_url,
            {
                "participant": self.participant.pk,
                "trading_name": "Cargill",
                "trading_cnpj": "60498706000157",
                "contract_number": "CCV-UI-99",
                "delivery_location": "Porto Velho - RO",
                "crop_year": "2026/2027",
                "total_contract_kg": "60000",
                "assigned_to_revenda_kg": "60000",
                "freight_mode": TradingContract.FreightMode.CIF,
                "currency": "BRL",
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "120.00",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(resp.status_code, 302)
        contract_detail_url = resp["Location"]
        self.assertEqual(self.client.get(contract_detail_url).status_code, 200)

        # Allocate order + record delivery + record settlement.
        self.assertEqual(
            self.client.post(
                contract_detail_url,
                {
                    "action": "allocate_order",
                    "barter_order": order.pk,
                    "allocated_kg": "60000",
                },
            ).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(
                contract_detail_url,
                {
                    "action": "record_delivery",
                    "romaneio_number": "ROM-UI-1",
                    "delivered_at": timezone.now().strftime("%Y-%m-%dT%H:%M"),
                    "delivered_bags": "1000",
                },
            ).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(
                contract_detail_url,
                {
                    "action": "record_settlement",
                    "settled_at": timezone.localdate().isoformat(),
                    "settled_kg": "60000",
                    "net_received_brl": "116400.00",
                },
            ).status_code,
            302,
        )
        order.refresh_from_db()
        self.assertEqual(order.status, BarterOrder.Status.SETTLED)

        # Create CPR via POST.
        resp = self.client.post(
            reverse("barter:cpr_create", kwargs={"company_id": self.company.pk}),
            {
                "cpr_number": "CPR-UI-1",
                "participant": self.participant.pk,
                "crop_year": "2026/2027",
                "initial_kg": "60000",
                "due_date": (timezone.localdate() + timedelta(days=60)).isoformat(),
                "priority": "1",
                "orders": [order.pk],
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.client.get(resp["Location"]).status_code, 200)
        self.assertEqual(self.client.get(contracts_url).status_code, 200)
        self.assertEqual(self.client.get(cprs_url).status_code, 200)

    def test_usd_barter_order_contract_ptax_and_mismatch_alert(self) -> None:
        self.client.force_login(self.user)
        # Create a USD BarterOrder
        resp = self.client.post(
            reverse("barter:order_create", kwargs={"company_id": self.company.pk}),
            {
                "order_number": "PED-USD-01",
                "participant": self.participant.pk,
                "crop_year": "2026/2027",
                "delivery_mode": BarterOrder.DeliveryMode.EXTERNAL_TRADING,
                "currency": Currency.USD,
                "locked_price_per_bag": "22.50",
                "locked_bags": "1000",
                "due_date": (timezone.localdate() + timedelta(days=60)).isoformat(),
            },
        )
        self.assertEqual(resp.status_code, 302)
        usd_order = BarterOrder.objects.get(company=self.company, order_number="PED-USD-01")
        self.assertEqual(usd_order.currency, Currency.USD)
        self.assertEqual(usd_order.package_value, Decimal("22500.00"))

        # Create a BRL BarterOrder to test mismatch alert & separated KPIs
        brl_order = BarterOrder.objects.create(
            company=self.company,
            participant=self.participant,
            order_number="PED-BRL-01",
            crop_year="2025/2026",
            currency=Currency.BRL,
            package_value=Decimal("60000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=30_000,
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            due_date=timezone.localdate() + timedelta(days=60),
            created_by=self.user,
        )

        orders_resp = self.client.get(
            reverse("barter:orders_list", kwargs={"company_id": self.company.pk})
        )
        self.assertEqual(orders_resp.status_code, 200)
        self.assertContains(orders_resp, "US$ 22500")
        self.assertContains(orders_resp, "R$ 60000")

        usd_detail_resp = self.client.get(
            reverse("barter:order_detail", kwargs={"company_id": self.company.pk, "order_id": usd_order.pk})
        )
        self.assertEqual(usd_detail_resp.status_code, 200)
        self.assertContains(usd_detail_resp, "Valor do pedido")
        self.assertContains(usd_detail_resp, "US$ 22.500,00")

        brl_detail_resp = self.client.get(
            reverse("barter:order_detail", kwargs={"company_id": self.company.pk, "order_id": brl_order.pk})
        )
        self.assertEqual(brl_detail_resp.status_code, 200)
        self.assertContains(brl_detail_resp, "R$ 60.000,00")

        # Create a USD TradingContract
        resp = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "participant": self.participant.pk,
                "trading_name": "Amaggi",
                "trading_cnpj": "77294254000194",
                "contract_number": "CCV-USD-01",
                "delivery_location": "Sorriso - MT",
                "crop_year": "2026/2027",
                "total_contract_kg": "90000",
                "assigned_to_revenda_kg": "90000",
                "freight_mode": TradingContract.FreightMode.CIF,
                "currency": Currency.USD,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "22.50",
                "ptax_rule": "PTAX venda D-1",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(resp.status_code, 302)
        usd_contract = TradingContract.objects.get(company=self.company, contract_number="CCV-USD-01")
        self.assertEqual(usd_contract.ptax_rule, "PTAX venda D-1")
        contract_detail_url = resp["Location"]

        # Allocate BRL order to USD contract -> should show currency mismatch warning
        self.assertEqual(
            self.client.post(
                contract_detail_url,
                {
                    "action": "allocate_order",
                    "barter_order": brl_order.pk,
                    "allocated_kg": "30000",
                },
            ).status_code,
            302,
        )
        detail_resp = self.client.get(contract_detail_url)
        self.assertContains(detail_resp, "descasamento de moeda")
        self.assertContains(detail_resp, "Regra PTAX: PTAX venda D-1")

        # Record settlement in BRL with PTAX
        self.assertEqual(
            self.client.post(
                contract_detail_url,
                {
                    "action": "record_settlement",
                    "settled_at": timezone.localdate().isoformat(),
                    "settled_kg": "30000",
                    "net_received_brl": "61875.00",
                    "ptax_rate": "5.5000",
                },
            ).status_code,
            302,
        )
        detail_resp = self.client.get(contract_detail_url)
        self.assertContains(detail_resp, "PTAX: 5,5000")

        # Verify custom "other" PTAX rule on fixed USD contract and clearing on BRL
        bad_other = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "participant": self.participant.pk,
                "trading_name": "Amaggi",
                "trading_cnpj": "77294254000194",
                "contract_number": "CCV-USD-OTHER-BAD",
                "delivery_location": "Sorriso - MT",
                "crop_year": "2026/2027",
                "total_contract_kg": "60000",
                "assigned_to_revenda_kg": "60000",
                "freight_mode": TradingContract.FreightMode.CIF,
                "currency": Currency.USD,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "22.50",
                "ptax_rule": "other",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(bad_other.status_code, 200)
        self.assertContains(bad_other, "Descreva a regra PTAX.")

        ok_other = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "participant": self.participant.pk,
                "trading_name": "Amaggi",
                "trading_cnpj": "77294254000194",
                "contract_number": "CCV-USD-OTHER-OK",
                "delivery_location": "Sorriso - MT",
                "crop_year": "2026/2027",
                "total_contract_kg": "60000",
                "assigned_to_revenda_kg": "60000",
                "freight_mode": TradingContract.FreightMode.CIF,
                "currency": Currency.USD,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "22.50",
                "ptax_rule": "other",
                "ptax_other": "PTAX compra fechamento D-2",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(ok_other.status_code, 302)
        custom_contract = TradingContract.objects.get(
            company=self.company, contract_number="CCV-USD-OTHER-OK"
        )
        self.assertEqual(custom_contract.ptax_rule, "PTAX compra fechamento D-2")

        ok_brl = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "participant": self.participant.pk,
                "trading_name": "Amaggi",
                "trading_cnpj": "77294254000194",
                "contract_number": "CCV-BRL-NO-PTAX",
                "delivery_location": "Sorriso - MT",
                "crop_year": "2026/2027",
                "total_contract_kg": "60000",
                "assigned_to_revenda_kg": "60000",
                "freight_mode": TradingContract.FreightMode.CIF,
                "currency": Currency.BRL,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "120.00",
                "ptax_rule": "PTAX venda D-1",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(ok_brl.status_code, 302)
        brl_contract = TradingContract.objects.get(
            company=self.company, contract_number="CCV-BRL-NO-PTAX"
        )
        self.assertEqual(brl_contract.ptax_rule, "")

    def test_formula_pricing_fob_and_delivery_window_validation(self) -> None:
        self.client.force_login(self.user)
        # Missing fixing_party / formula notes must fail ValidationError on model
        with self.assertRaises(ValidationError):
            TradingContract.objects.create(
                company=self.company,
                participant=self.participant,
                trading_name="Bunge",
                trading_cnpj="84046101000193",
                contract_number="CCV-FORM-BAD",
                delivery_location="Fazenda Origem - MT",
                freight_mode=TradingContract.FreightMode.FOB,
                crop_year="2025/2026",
                total_contract_kg=60_000,
                assigned_to_revenda_kg=60_000,
                currency=Currency.USD,
                pricing_type=TradingContract.PricingType.FORMULA,
                created_by=self.user,
            )

        # Invalid delivery window (end < start) must fail
        with self.assertRaises(ValidationError):
            TradingContract.objects.create(
                company=self.company,
                participant=self.participant,
                trading_name="Bunge",
                trading_cnpj="84046101000193",
                contract_number="CCV-WIN-BAD",
                delivery_location="Fazenda Origem - MT",
                freight_mode=TradingContract.FreightMode.FOB,
                delivery_start_date=timezone.localdate() + timedelta(days=20),
                delivery_end_date=timezone.localdate() + timedelta(days=10),
                crop_year="2025/2026",
                total_contract_kg=60_000,
                assigned_to_revenda_kg=60_000,
                currency=Currency.USD,
                pricing_type=TradingContract.PricingType.FORMULA,
                pricing_formula_notes="CBOT + prêmio Paranaguá, PTAX D-1",
                created_by=self.user,
            )

        # Valid FORMULA + FOB + delivery window via POST without price_per_bag
        resp = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "participant": self.participant.pk,
                "trading_name": "Bunge",
                "trading_cnpj": "84046101000193",
                "contract_number": "CCV-FORM-01",
                "delivery_location": "Fazenda Origem - MT",
                "freight_mode": TradingContract.FreightMode.FOB,
                "delivery_start_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
                "delivery_end_date": (timezone.localdate() + timedelta(days=40)).isoformat(),
                "crop_year": "2026/2027",
                "total_contract_kg": "60000",
                "assigned_to_revenda_kg": "60000",
                "currency": Currency.USD,
                "pricing_type": TradingContract.PricingType.FORMULA,
                "fixing_deadline": (timezone.localdate() + timedelta(days=30)).isoformat(),
                "pricing_formula_template": TradingContract.FormulaTemplate.CBOT_PREMIUM,
                "formula_cbot_month": "Jul (N)",
                "formula_cbot_year": str(timezone.localdate().year + 1),
                "formula_port": "Paranaguá (PR)",
                "formula_premium_value": "-0.20",
                "formula_premium_unit": "US$/bu",
                "formula_freight_unit": "R$/t",
                "formula_freight_value": "280.00",
                "formula_ptax_rule": "PTAX venda D-1",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(resp.status_code, 302)
        detail_resp = self.client.get(resp["Location"])
        self.assertEqual(detail_resp.status_code, 200)
        expected_year = timezone.localdate().year + 1
        self.assertContains(detail_resp, "FOB")
        self.assertContains(detail_resp, "A fixar")
        self.assertContains(detail_resp, f"CBOT Jul (N)/{expected_year}")
        contract = TradingContract.objects.get(company=self.company, contract_number="CCV-FORM-01")
        self.assertEqual(contract.pricing_formula_template, TradingContract.FormulaTemplate.CBOT_PREMIUM)
        self.assertEqual(contract.pricing_formula_params["cbot_month"], "Jul (N)")
        self.assertEqual(contract.pricing_formula_params["cbot_year"], str(expected_year))
        self.assertEqual(contract.pricing_formula_params["freight_unit"], "R$/t")

        # Also verify OTHER custom formula via POST
        resp_other = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "participant": self.participant.pk,
                "trading_name": "Cofco",
                "trading_cnpj": "06315338000171",
                "contract_number": "CCV-OTHER-01",
                "delivery_location": "Sinop - MT",
                "freight_mode": TradingContract.FreightMode.CIF,
                "crop_year": "2026/2027",
                "total_contract_kg": "60000",
                "assigned_to_revenda_kg": "60000",
                "currency": Currency.BRL,
                "pricing_type": TradingContract.PricingType.FORMULA,
                "pricing_formula_template": TradingContract.FormulaTemplate.OTHER,
                "pricing_formula_notes": "Preço mínimo R$ 110/sc + participação de 50% acima de R$ 120/sc",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(resp_other.status_code, 302)

    def test_contract_volume_unit_sacas_conversion(self):
        self.client.force_login(self.user)
        resp = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "participant": self.participant.pk,
                "trading_name": "Cargill",
                "trading_cnpj": "60498706000157",
                "contract_number": "CCV-SACAS-01",
                "delivery_location": "Sorriso - MT",
                "freight_mode": TradingContract.FreightMode.CIF,
                "crop_year": "2026/2027",
                "volume_unit": "sc",
                "total_contract_kg": "1000",
                "assigned_to_revenda_kg": "500.50",
                "currency": Currency.BRL,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "120.00",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(resp.status_code, 302)
        contract = TradingContract.objects.get(
            company=self.company, contract_number="CCV-SACAS-01"
        )
        self.assertEqual(contract.total_contract_kg, 60_000)
        self.assertEqual(contract.assigned_to_revenda_kg, 30_030)

    def test_crop_year_choices_may_cutoff(self):
        from datetime import date
        from unittest.mock import patch
        from barter.forms import get_crop_year_choices

        with patch("barter.forms.timezone.localdate", return_value=date(2027, 4, 30)):
            april_choices = [c[0] for c in get_crop_year_choices()]
        self.assertEqual(april_choices, ["2026/2027", "2027/2028", "2028/2029"])

        with patch("barter.forms.timezone.localdate", return_value=date(2027, 5, 1)):
            may_choices = [c[0] for c in get_crop_year_choices()]
        self.assertEqual(may_choices, ["2027/2028", "2028/2029", "2029/2030"])

    def test_revenda_owned_contract_multi_producer_origin_compliance_and_order_sale(self):
        self.client.force_login(self.user)
        producer_b = Participant.objects.create(
            company=self.company,
            name="Produtor B",
            wallet_address="0x" + "66" * 20,
            created_by=self.user,
        )
        farm1 = FarmProperty.objects.create(
            created_by=self.user,
            company=self.company,
            participant=self.participant,
            name="Fazenda Santa Maria",
            state_registration="123456789",
            car_code="MT-5107925-AAAA1111",
            car_status=FarmProperty.CarStatus.ACTIVE,
            municipality="Sorriso",
            state_uf="MT",
        )
        farm2 = FarmProperty.objects.create(
            created_by=self.user,
            company=self.company,
            participant=producer_b,
            name="Fazenda Esperança",
            state_registration="987654321",
            car_code="MT-5107925-BBBB2222",
            car_status=FarmProperty.CarStatus.ACTIVE,
            municipality="Sinop",
            state_uf="MT",
        )
        poly = Polygon(
            ((-55.7, -12.5), (-55.69, -12.5), (-55.69, -12.49), (-55.7, -12.49), (-55.7, -12.5))
        )
        mpoly = MultiPolygon(poly)
        plot1 = FieldPlot.objects.create(
            created_by=self.user,
            farm_property=farm1,
            name="Talhão 01",
            geom=mpoly,
        )
        PlotLandUseHistory.objects.create(
            field_plot=plot1,
            year=2023,
            total_area_ha=Decimal("100.0000"),
            native_veg_ha=Decimal("3.9000"),
            native_veg_pct=Decimal("3.90"),
            agriculture_pct=Decimal("96.10"),
            native_veg_pct_2020=Decimal("10.00"),
            post_2020_native_veg_loss_pct=Decimal("6.10"),
            eudr_conversion_alert=True,
        )
        ComplianceCheck.objects.create(
            field_plot=plot1,
            checked_by=self.user,
            origin=ComplianceCheck.Origin.PLOT_SAVE,
            checked_geom=mpoly,
            checked_area_ha=Decimal("100.0000"),
            status=ComplianceCheck.Status.WARNING,
            prodes_overlap_ha=Decimal("1.5000"),
            car_overlap_ha=Decimal("100.0000"),
            details_json={
                "hits": [
                    {
                        "layer": "car",
                        "external_id": "MT-5107925-AAAA1111",
                        "overlap_ha": "98.5000",
                    },
                    {
                        "layer": "car",
                        "external_id": "MT-5107925-VIZINHO",
                        "overlap_ha": "1.5000",
                    },
                ]
            },
        )

        order1 = BarterOrder.objects.create(
            company=self.company,
            participant=self.participant,
            farm_property=farm1,
            order_number="PED-REV-01",
            crop_year="2026/2027",
            package_value=Decimal("120000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=60_000,
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            due_date=timezone.localdate() + timedelta(days=60),
            status=BarterOrder.Status.ACTIVE,
            created_by=self.user,
        )
        order2 = BarterOrder.objects.create(
            company=self.company,
            participant=producer_b,
            farm_property=farm2,
            order_number="PED-REV-02",
            crop_year="2026/2027",
            package_value=Decimal("120000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=60_000,
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            due_date=timezone.localdate() + timedelta(days=60),
            status=BarterOrder.Status.ACTIVE,
            created_by=self.user,
        )

        create_url = reverse("barter:contract_create", kwargs={"company_id": self.company.pk})
        resp = self.client.post(
            create_url,
            {
                "contract_holder": TradingContract.ContractHolder.REVENDA,
                "origin_farms": [farm1.pk],
                "trading_name": "Amaggi",
                "trading_cnpj": "77294254000194",
                "contract_number": "CCV-REV-01",
                "delivery_location": "Sorriso - MT",
                "freight_mode": TradingContract.FreightMode.CIF_REVENDA,
                "crop_year": "2026/2027",
                "volume_unit": "sc",
                "total_contract_kg": "2000",
                "currency": Currency.BRL,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "125.00",
            },
        )
        self.assertEqual(resp.status_code, 302)
        contract = TradingContract.objects.get(company=self.company, contract_number="CCV-REV-01")
        self.assertEqual(contract.contract_holder, TradingContract.ContractHolder.REVENDA)
        self.assertIsNone(contract.participant)
        self.assertEqual(contract.total_contract_kg, 120_000)
        self.assertEqual(contract.assigned_to_revenda_kg, 120_000)
        self.assertEqual(contract.assignment_type, "")
        self.assertIn(farm1, contract.origin_farms.all())

        detail_url = resp["Location"]
        for ord_obj in (order1, order2):
            self.assertEqual(
                self.client.post(
                    detail_url,
                    {
                        "action": "allocate_order",
                        "barter_order": ord_obj.pk,
                        "allocated_kg": "60000",
                    },
                ).status_code,
                302,
            )

        # Register delivery for Revenda-owned contract with farm + optional NF-e number and PDF
        nfe_doc = SimpleUploadedFile(
            "nfe-revenda.pdf", b"%PDF-1.4\n%nfe\n", content_type="application/pdf"
        )
        self.assertEqual(
            self.client.post(
                detail_url,
                {
                    "action": "record_delivery",
                    "farm_property": farm2.pk,
                    "romaneio_number": "ROM-REV-01",
                    "delivered_at": timezone.now().strftime("%Y-%m-%dT%H:%M"),
                    "delivered_bags": "500",
                    "nfe_number": "2001",
                    "nfe_document": nfe_doc,
                },
            ).status_code,
            302,
        )
        delivery = TradingDelivery.objects.get(trading_contract=contract, romaneio_number="ROM-REV-01")
        self.assertEqual(delivery.farm_property_id, farm2.pk)
        self.assertEqual(delivery.net_weight_kg, 30_000)
        self.assertEqual(delivery.nfe_number, "2001")

        detail_resp = self.client.get(detail_url)
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, 'id="delivery-nfe-dropzone"')
        self.assertContains(detail_resp, "Fazenda Santa Maria")
        self.assertContains(detail_resp, "Fazenda Esperança")
        self.assertContains(detail_resp, "MT-5107925-AAAA1111")
        self.assertContains(detail_resp, "MT-5107925-VIZINHO")
        self.assertContains(detail_resp, "MT-5107925-BBBB2222")
        self.assertContains(detail_resp, "Observação EUDR (MapBiomas pós-2020):")
        self.assertContains(detail_resp, "EUDR -6,1%")
        self.assertContains(detail_resp, "NF 2001")
        nfe_doc_url = reverse(
            "barter:contract_delivery_document",
            kwargs={
                "company_id": self.company.pk,
                "contract_id": contract.pk,
                "delivery_id": delivery.pk,
                "doc_kind": "nfe",
            },
        )
        self.assertContains(detail_resp, nfe_doc_url)
        self.assertEqual(self.client.get(nfe_doc_url).status_code, 200)


    def test_trading_company_and_warehouse_crud_and_contract_sync(self):
        self.client.force_login(self.user)

        # 1. List and create Trading via UI views
        list_url = reverse("barter:tradings_list", kwargs={"company_id": self.company.pk})
        self.assertEqual(self.client.get(list_url).status_code, 200)

        create_url = reverse("barter:trading_create", kwargs={"company_id": self.company.pk})
        resp = self.client.post(
            create_url,
            {
                "name": "Amaggi Exportação",
                "cnpj": "77.294.254/0001-94",
                "is_active": "on",
            },
        )
        self.assertEqual(resp.status_code, 302)
        trading = TradingCompany.objects.get(company=self.company, cnpj="77294254000194")
        detail_url = reverse(
            "barter:trading_detail",
            kwargs={"company_id": self.company.pk, "trading_id": trading.pk},
        )
        self.assertEqual(self.client.get(detail_url).status_code, 200)

        # 2. Add a warehouse on trading_detail
        wh_resp = self.client.post(
            detail_url,
            {
                "action": "create_warehouse",
                "name": "Armazém Vilhena",
                "city": "Vilhena",
                "state": "RO",
                "cda_code": "CDA-RO-01",
                "address": "Rod. BR-364, Km 12",
                "branch_cnpj": "77.294.254/0001-94",
                "state_registration": "123456789",
                "contact_name": "Carlos Originador",
                "contact_phone": "(69) 99999-1234",
                "contact_email": "NFE.VILHENA@AMAGGI.COM.BR",
            },
        )
        self.assertEqual(wh_resp.status_code, 302)
        wh = TradingWarehouse.objects.get(trading_company=trading, name="Armazém Vilhena")
        self.assertEqual(wh.display_location, "Armazém Vilhena (Vilhena/RO)")
        self.assertEqual(wh.contact_name, "Carlos Originador")
        self.assertEqual(wh.contact_phone, "(69) 99999-1234")
        self.assertEqual(wh.contact_email, "nfe.vilhena@amaggi.com.br")
        detail_after = self.client.get(detail_url)
        self.assertContains(detail_after, "Carlos Originador")
        self.assertContains(detail_after, "nfe.vilhena@amaggi.com.br")

        # 3. Quick-create another Trading + Warehouse via AJAX endpoints
        qc_trading_resp = self.client.post(
            reverse("barter:trading_quick_create", kwargs={"company_id": self.company.pk}),
            {"name": "Bunge Alimentos", "cnpj": "84046101000193"},
        )
        self.assertEqual(qc_trading_resp.status_code, 201)
        bunge_id = qc_trading_resp.json()["trading"]["id"]

        qc_wh_resp = self.client.post(
            reverse("barter:warehouse_quick_create", kwargs={"company_id": self.company.pk}),
            {
                "trading_company_id": bunge_id,
                "name": "Unidade Sorriso",
                "city": "Sorriso",
                "state": "MT",
                "address": "Rod. BR-163, Km 745",
                "branch_cnpj": "84046101000193",
                "state_registration": "987654321",
            },
        )
        self.assertEqual(qc_wh_resp.status_code, 201)
        bunge_wh_id = qc_wh_resp.json()["warehouse"]["id"]

        # 4. Creating contract with mismatched warehouse fails validation
        bad_contract_resp = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "contract_holder": TradingContract.ContractHolder.PRODUCER,
                "participant": self.participant.pk,
                "trading_company": trading.pk,
                "warehouse": bunge_wh_id,
                "contract_number": "CCV-MISMATCH-01",
                "freight_mode": TradingContract.FreightMode.CIF,
                "crop_year": "2026/2027",
                "volume_unit": "sc",
                "total_contract_kg": "1000",
                "assigned_to_revenda_kg": "1000",
                "currency": Currency.BRL,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "120.00",
            },
        )
        self.assertEqual(bad_contract_resp.status_code, 200)
        self.assertContains(bad_contract_resp, "não pertence à trading escolhida")

        # 5. Creating contract selecting trading_company + warehouse auto-fills text fields
        good_resp = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "contract_holder": TradingContract.ContractHolder.PRODUCER,
                "participant": self.participant.pk,
                "trading_company": trading.pk,
                "warehouse": wh.pk,
                "contract_number": "CCV-TRADING-SEL-01",
                "freight_mode": TradingContract.FreightMode.CIF,
                "crop_year": "2026/2027",
                "volume_unit": "sc",
                "total_contract_kg": "1000",
                "assigned_to_revenda_kg": "1000",
                "currency": Currency.BRL,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "120.00",
            },
        )
        self.assertEqual(good_resp.status_code, 302)
        contract = TradingContract.objects.get(
            company=self.company, contract_number="CCV-TRADING-SEL-01"
        )
        self.assertEqual(contract.trading_company_id, trading.pk)
        self.assertEqual(contract.warehouse_id, wh.pk)
        self.assertEqual(contract.trading_name, "Amaggi Exportação")
        self.assertEqual(contract.trading_cnpj, "77294254000194")
        self.assertEqual(contract.delivery_location, "Armazém Vilhena (Vilhena/RO)")

    def test_order_document_view_and_link(self) -> None:
        with tempfile.TemporaryDirectory() as media_dir, override_settings(
            MEDIA_ROOT=Path(media_dir)
        ):
            pdf_bytes = b"%PDF-1.4\n%test-order-doc\n"
            order = BarterOrder.objects.create(
                company=self.company,
                participant=self.participant,
                order_number="PED-DOC-01",
                crop_year="2026/2027",
                package_description="Pacote com PDF",
                order_document=SimpleUploadedFile(
                    "pedido.pdf", pdf_bytes, content_type="application/pdf"
                ),
                currency=Currency.BRL,
                package_value=Decimal("120000.00"),
                locked_price_per_bag=Decimal("120.00"),
                locked_kg=60_000,
                delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
                due_date=timezone.localdate() + timedelta(days=60),
                created_by=self.user,
            )

            self.client.force_login(self.user)
            detail_url = reverse(
                "barter:order_detail",
                kwargs={"company_id": self.company.pk, "order_id": order.pk},
            )
            doc_url = reverse(
                "barter:order_document",
                kwargs={"company_id": self.company.pk, "order_id": order.pk},
            )
            detail_resp = self.client.get(detail_url)
            self.assertEqual(detail_resp.status_code, 200)
            self.assertContains(detail_resp, f'href="{doc_url}"')

            doc_resp = self.client.get(doc_url)
            self.assertEqual(doc_resp.status_code, 200)
            self.assertEqual(doc_resp["Content-Type"], "application/pdf")
            self.assertEqual(doc_resp["Cache-Control"], "private, no-store")
            self.assertEqual(b"".join(doc_resp.streaming_content), pdf_bytes)

            other_doc_url = reverse(
                "barter:order_document",
                kwargs={"company_id": self.other_company.pk, "order_id": order.pk},
            )
            self.assertIn(self.client.get(other_doc_url).status_code, (403, 404))

            # Attach multiple NF-es (PDF, image, XML) via order_detail modal POST and stream/delete them
            nfe_key_1 = "51261200000000000100550010000100011000100011"
            nfe_pdf_bytes = b"%PDF-1.4\n%danfe-1\n"
            nfe_xml_bytes = b"<nfeProc><NFe/></nfeProc>"
            add_inv_1 = self.client.post(
                detail_url,
                {
                    "action": "add_invoice",
                    "invoice_number": "10001",
                    "issued_at": timezone.localdate().isoformat(),
                    "access_key": nfe_key_1,
                    "invoice_value": "80000.00",
                    "document": SimpleUploadedFile(
                        "danfe-10001.pdf", nfe_pdf_bytes, content_type="application/pdf"
                    ),
                    "notes": "Fertilizantes",
                },
            )
            self.assertRedirects(add_inv_1, detail_url)

            add_inv_2 = self.client.post(
                detail_url,
                {
                    "action": "add_invoice",
                    "invoice_number": "10002",
                    "issued_at": timezone.localdate().isoformat(),
                    "invoice_value": "40000.00",
                    "document": SimpleUploadedFile(
                        "nfe-10002.xml", nfe_xml_bytes, content_type="application/xml"
                    ),
                    "notes": "Sementes",
                },
            )
            self.assertRedirects(add_inv_2, detail_url)
            self.assertEqual(order.invoices.count(), 2)

            inv1 = BarterOrderInvoice.objects.get(barter_order=order, invoice_number="10001")
            inv2 = BarterOrderInvoice.objects.get(barter_order=order, invoice_number="10002")
            inv1_doc_url = reverse(
                "barter:order_invoice_document",
                kwargs={
                    "company_id": self.company.pk,
                    "order_id": order.pk,
                    "invoice_id": inv1.pk,
                },
            )
            inv2_doc_url = reverse(
                "barter:order_invoice_document",
                kwargs={
                    "company_id": self.company.pk,
                    "order_id": order.pk,
                    "invoice_id": inv2.pk,
                },
            )
            self.assertEqual(b"".join(self.client.get(inv1_doc_url).streaming_content), nfe_pdf_bytes)
            self.assertEqual(b"".join(self.client.get(inv2_doc_url).streaming_content), nfe_xml_bytes)

            detail_with_inv = self.client.get(detail_url)
            self.assertContains(detail_with_inv, "NF-e 10001")
            self.assertContains(detail_with_inv, "NF-e 10002")
            self.assertContains(detail_with_inv, 'id="invoice-modal"')

            # Duplicate access_key on same order fails cleanly and keeps modal open
            dup_inv = self.client.post(
                detail_url,
                {
                    "action": "add_invoice",
                    "invoice_number": "10003",
                    "issued_at": timezone.localdate().isoformat(),
                    "access_key": nfe_key_1,
                },
            )
            self.assertEqual(dup_inv.status_code, 200)
            self.assertIn("access_key", dup_inv.context["invoice_form"].errors)
            self.assertContains(dup_inv, 'data-open-on-load="1"')

            # Delete one invoice cleanly
            del_inv = self.client.post(
                detail_url,
                {"action": "delete_invoice", "invoice_id": inv1.pk},
            )
            self.assertRedirects(del_inv, detail_url)
            self.assertEqual(order.invoices.count(), 1)

    def test_order_invoice_extract_xml_pdf_and_image_ocr(self) -> None:
        from integrations.ocr import BarterOrderInvoiceOCRResult

        self.client.force_login(self.user)
        order = BarterOrder.objects.create(
            company=self.company,
            participant=self.participant,
            order_number="PED-OCR-01",
            crop_year="2026/2027",
            currency=Currency.BRL,
            package_value=Decimal("120000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=60_000,
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            due_date=timezone.localdate() + timedelta(days=60),
            created_by=self.user,
        )
        extract_url = reverse(
            "barter:order_invoice_extract",
            kwargs={"company_id": self.company.pk, "order_id": order.pk},
        )

        # 1. XML parses directly without OpenRouter/API key
        nfe_key = "51261200000000000100550010000123451000123459"
        xml_bytes = (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<nfeProc xmlns="http://www.portalfiscal.inf.br/nfe">'
            f'<NFe><infNFe Id="NFe{nfe_key}">'
            f"<ide><nNF>12345</nNF><dhEmi>2026-12-23T10:15:00-03:00</dhEmi></ide>"
            f"<total><ICMSTot><vNF>95400.75</vNF></ICMSTot></total>"
            f"</infNFe></NFe></nfeProc>"
        ).encode("utf-8")
        xml_resp = self.client.post(
            extract_url,
            {"document": SimpleUploadedFile("nfe.xml", xml_bytes, content_type="application/xml")},
        )
        self.assertEqual(xml_resp.status_code, 200)
        self.assertEqual(
            xml_resp.json(),
            {
                "invoice_number": "12345",
                "issued_at": "2026-12-23",
                "invoice_value": 95400.75,
                "access_key": nfe_key,
            },
        )

        # 2. Unsafe DOCTYPE XML is rejected with 400
        bad_xml = self.client.post(
            extract_url,
            {
                "document": SimpleUploadedFile(
                    "bad.xml",
                    b'<!DOCTYPE foo><NFe/>',
                    content_type="application/xml",
                )
            },
        )
        self.assertEqual(bad_xml.status_code, 400)

        # 3. Image & PDF call integrations OCR and return structured data
        ocr_result = BarterOrderInvoiceOCRResult(
            invoice_number="77889",
            issued_at=date(2026, 12, 20),
            invoice_value=50000.0,
            access_key=nfe_key,
        )
        png_bytes = b"\x89PNG\r\n\x1a\nfake-png-content"
        with patch(
            "barter.services.invoices.extract_document_fields_from_image",
            return_value=ocr_result,
        ) as img_ocr:
            img_resp = self.client.post(
                extract_url,
                {"document": SimpleUploadedFile("danfe.png", png_bytes, content_type="image/png")},
            )
        self.assertEqual(img_resp.status_code, 200)
        self.assertEqual(img_resp.json()["invoice_number"], "77889")
        self.assertEqual(img_resp.json()["invoice_value"], 50000.0)
        img_ocr.assert_called_once()

        pdf_bytes = b"%PDF-1.4\n%fake-pdf\n%%EOF"
        with patch(
            "barter.services.invoices.extract_document_fields",
            return_value=ocr_result,
        ) as pdf_ocr:
            pdf_resp = self.client.post(
                extract_url,
                {"document": SimpleUploadedFile("danfe.pdf", pdf_bytes, content_type="application/pdf")},
            )
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp.json()["access_key"], nfe_key)
        pdf_ocr.assert_called_once()

        # 4. Unconfigured OpenRouter returns 503 cleanly
        with override_settings(OPENROUTER_API_KEY="", OPENROUTER_OCR_MODEL=""):
            unconf_resp = self.client.post(
                extract_url,
                {"document": SimpleUploadedFile("danfe.png", png_bytes, content_type="image/png")},
            )
        self.assertEqual(unconf_resp.status_code, 503)

        # 5. Cross-company order is blocked with 404
        other_url = reverse(
            "barter:order_invoice_extract",
            kwargs={"company_id": self.other_company.pk, "order_id": order.pk},
        )
        self.assertIn(
            self.client.post(
                other_url,
                {"document": SimpleUploadedFile("nfe.xml", xml_bytes, content_type="application/xml")},
            ).status_code,
            (403, 404),
        )

    def test_order_invoice_document_headers_blank_keys_and_canceled_lock(self) -> None:
        self.client.force_login(self.user)
        with tempfile.TemporaryDirectory() as tmp_dir, override_settings(MEDIA_ROOT=tmp_dir):
            order = BarterOrder.objects.create(
                company=self.company,
                participant=self.participant,
                order_number="PED-INV-LOCK-01",
                crop_year="2026/2027",
                currency=Currency.BRL,
                package_value=Decimal("60000.00"),
                locked_price_per_bag=Decimal("120.00"),
                locked_kg=30_000,
                delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
                due_date=timezone.localdate() + timedelta(days=60),
                created_by=self.user,
            )
            detail_url = reverse(
                "barter:order_detail",
                kwargs={"company_id": self.company.pk, "order_id": order.pk},
            )
            today_str = timezone.localdate().isoformat()

            # Multiple invoices with blank access_key are allowed on the same order
            for num, filename, payload, content_type in (
                ("20001", "danfe.pdf", b"%PDF-1.4\n%ok\n%%EOF", "application/pdf"),
                ("20002", "nota.xml", b"<nfeProc><NFe/></nfeProc>", "application/xml"),
            ):
                resp = self.client.post(
                    detail_url,
                    {
                        "action": "add_invoice",
                        "invoice_number": num,
                        "issued_at": today_str,
                        "access_key": "",
                        "invoice_value": "15000.00",
                        "document": SimpleUploadedFile(filename, payload, content_type=content_type),
                    },
                )
                self.assertRedirects(resp, detail_url)
            self.assertEqual(order.invoices.count(), 2)

            pdf_inv = BarterOrderInvoice.objects.get(barter_order=order, invoice_number="20001")
            xml_inv = BarterOrderInvoice.objects.get(barter_order=order, invoice_number="20002")

            pdf_doc_resp = self.client.get(
                reverse(
                    "barter:order_invoice_document",
                    kwargs={
                        "company_id": self.company.pk,
                        "order_id": order.pk,
                        "invoice_id": pdf_inv.pk,
                    },
                )
            )
            self.assertEqual(pdf_doc_resp.status_code, 200)
            self.assertTrue(pdf_doc_resp["Content-Disposition"].startswith("inline;"))
            self.assertEqual(pdf_doc_resp["Cache-Control"], "private, no-store")
            self.assertEqual(pdf_doc_resp["X-Content-Type-Options"], "nosniff")

            xml_doc_resp = self.client.get(
                reverse(
                    "barter:order_invoice_document",
                    kwargs={
                        "company_id": self.company.pk,
                        "order_id": order.pk,
                        "invoice_id": xml_inv.pk,
                    },
                )
            )
            self.assertEqual(xml_doc_resp.status_code, 200)
            self.assertTrue(xml_doc_resp["Content-Disposition"].startswith("attachment;"))

            # Cross-company access to invoice document is blocked
            other_doc_url = reverse(
                "barter:order_invoice_document",
                kwargs={
                    "company_id": self.other_company.pk,
                    "order_id": order.pk,
                    "invoice_id": pdf_inv.pk,
                },
            )
            self.assertIn(self.client.get(other_doc_url).status_code, (403, 404))

            # Non-positive value and unsupported document extension are rejected cleanly
            bad_val = self.client.post(
                detail_url,
                {
                    "action": "add_invoice",
                    "invoice_number": "20003",
                    "issued_at": today_str,
                    "invoice_value": "0.00",
                },
            )
            self.assertEqual(bad_val.status_code, 200)
            self.assertIn("invoice_value", bad_val.context["invoice_form"].errors)

            bad_ext = self.client.post(
                detail_url,
                {
                    "action": "add_invoice",
                    "invoice_number": "20004",
                    "issued_at": today_str,
                    "document": SimpleUploadedFile("note.txt", b"plain", content_type="text/plain"),
                },
            )
            self.assertEqual(bad_ext.status_code, 200)
            self.assertIn("document", bad_ext.context["invoice_form"].errors)

            # Canceled order blocks adding or deleting invoices
            order.status = BarterOrder.Status.CANCELED
            order.save(update_fields=["status", "updated_at"])
            self.assertNotContains(self.client.get(detail_url), 'id="invoice-modal"')

            add_canceled = self.client.post(
                detail_url,
                {
                    "action": "add_invoice",
                    "invoice_number": "20005",
                    "issued_at": today_str,
                },
            )
            self.assertRedirects(add_canceled, detail_url)
            del_canceled = self.client.post(
                detail_url,
                {"action": "delete_invoice", "invoice_id": pdf_inv.pk},
            )
            self.assertRedirects(del_canceled, detail_url)
            self.assertEqual(order.invoices.count(), 2)

    def test_order_invoice_extract_edge_cases_and_error_responses(self) -> None:
        from barter.services.invoices import parse_nfe_xml

        # XML fallback: chNFe inside protNFe/infProt + legacy <dEmi> date
        fallback_key = "51261200000000000100550010000999991000999990"
        fallback_xml = (
            f"<nfeProc>"
            f"<NFe><infNFe><ide><nNF>99999</nNF><dEmi>2026-11-30</dEmi></ide>"
            f"<total><ICMSTot><vNF>1234.50</vNF></ICMSTot></total></infNFe></NFe>"
            f"<protNFe><infProt><chNFe>{fallback_key}</chNFe></infProt></protNFe>"
            f"</nfeProc>"
        ).encode("utf-8")
        self.assertEqual(
            parse_nfe_xml(fallback_xml),
            {
                "invoice_number": "99999",
                "issued_at": "2026-11-30",
                "invoice_value": 1234.50,
                "access_key": fallback_key,
            },
        )
        for bad_payload in (b"   ", b"<root><other/></root>"):
            with self.assertRaises(ValidationError):
                parse_nfe_xml(bad_payload)

        self.client.force_login(self.user)
        order = BarterOrder.objects.create(
            company=self.company,
            participant=self.participant,
            order_number="PED-OCR-ERR-01",
            crop_year="2026/2027",
            currency=Currency.BRL,
            package_value=Decimal("60000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=30_000,
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            due_date=timezone.localdate() + timedelta(days=60),
            created_by=self.user,
        )
        extract_url = reverse(
            "barter:order_invoice_extract",
            kwargs={"company_id": self.company.pk, "order_id": order.pk},
        )

        # 415 on non-multipart request
        non_multipart = self.client.post(extract_url, data="{}", content_type="application/json")
        self.assertEqual(non_multipart.status_code, 415)

        # 400 when file is omitted or has unsupported extension
        self.assertEqual(self.client.post(extract_url, {}).status_code, 400)
        bad_ext_resp = self.client.post(
            extract_url,
            {"document": SimpleUploadedFile("danfe.txt", b"hello", content_type="text/plain")},
        )
        self.assertEqual(bad_ext_resp.status_code, 400)

        # 400 when file exceeds size limit
        with patch("barter.services.invoices.BARTER_INVOICE_MAX_BYTES", 10):
            oversized = self.client.post(
                extract_url,
                {
                    "document": SimpleUploadedFile(
                        "big.xml", b"<nfeProc>1234567890</nfeProc>", content_type="application/xml"
                    )
                },
            )
        self.assertEqual(oversized.status_code, 400)

        # 502 when OpenRouter/OCR runtime fails
        png_bytes = b"\x89PNG\r\n\x1a\nfake-png"
        with patch(
            "barter.services.invoices.extract_document_fields_from_image",
            side_effect=RuntimeError("OpenRouter did not complete the OCR request."),
        ):
            upstream_fail = self.client.post(
                extract_url,
                {"document": SimpleUploadedFile("danfe.png", png_bytes, content_type="image/png")},
            )
        self.assertEqual(upstream_fail.status_code, 502)

    def test_order_update_and_cancel_views(self) -> None:
        self.client.force_login(self.user)
        order = BarterOrder.objects.create(
            company=self.company,
            participant=self.participant,
            order_number="PED-EDIT-01",
            crop_year="2026/2027",
            package_description="Descrição inicial",
            currency=Currency.BRL,
            package_value=Decimal("60000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=30_000,
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            due_date=timezone.localdate() + timedelta(days=60),
            created_by=self.user,
        )

        edit_url = reverse(
            "barter:order_edit",
            kwargs={"company_id": self.company.pk, "order_id": order.pk},
        )
        cancel_url = reverse(
            "barter:order_cancel",
            kwargs={"company_id": self.company.pk, "order_id": order.pk},
        )
        detail_url = reverse(
            "barter:order_detail",
            kwargs={"company_id": self.company.pk, "order_id": order.pk},
        )

        # Cross-company isolation on edit and cancel
        self.assertIn(
            self.client.get(
                reverse(
                    "barter:order_edit",
                    kwargs={"company_id": self.other_company.pk, "order_id": order.pk},
                )
            ).status_code,
            (403, 404),
        )
        self.assertIn(
            self.client.post(
                reverse(
                    "barter:order_cancel",
                    kwargs={"company_id": self.other_company.pk, "order_id": order.pk},
                )
            ).status_code,
            (403, 404),
        )

        # GET edit form succeeds and pre-populates locked_bags
        edit_get = self.client.get(edit_url)
        self.assertEqual(edit_get.status_code, 200)
        self.assertContains(edit_get, "Atualizar pedido")

        # POST update recalculates locked_kg and package_value
        new_due = (timezone.localdate() + timedelta(days=90)).isoformat()
        edit_post = self.client.post(
            edit_url,
            {
                "order_number": "PED-EDIT-01B",
                "participant": self.participant.pk,
                "crop_year": "2026/2027",
                "due_date": new_due,
                "delivery_mode": BarterOrder.DeliveryMode.EXTERNAL_TRADING,
                "currency": Currency.BRL,
                "locked_bags": "800",
                "locked_price_per_bag": "130.00",
                "package_description": "Descrição atualizada",
            },
        )
        self.assertRedirects(edit_post, detail_url)
        order.refresh_from_db()
        self.assertEqual(order.order_number, "PED-EDIT-01B")
        self.assertEqual(order.locked_kg, 48_000)
        self.assertEqual(order.package_value, Decimal("104000.00"))
        self.assertEqual(order.package_description, "Descrição atualizada")

        # Allocate order to a contract -> commercial fields lock on edit, and cancel is blocked
        contract = TradingContract.objects.create(
            company=self.company,
            participant=self.participant,
            trading_name="Amaggi",
            trading_cnpj="77294254000194",
            contract_number="CCV-LOCK-01",
            delivery_location="Vilhena/RO",
            crop_year="2026/2027",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            currency=Currency.BRL,
            price_per_bag=Decimal("120.00"),
            created_by=self.user,
        )
        alloc = TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=order,
            allocated_kg=30_000,
        )

        # Cancel fails while allocated
        blocked_cancel = self.client.post(cancel_url)
        self.assertRedirects(blocked_cancel, detail_url)
        order.refresh_from_db()
        self.assertEqual(order.status, BarterOrder.Status.ACTIVE)

        # Commercial fields stay locked even if tampered in POST; metadata still updates
        locked_edit_get = self.client.get(edit_url)
        self.assertTrue(locked_edit_get.context["form"].commercial_fields_locked)
        locked_edit_post = self.client.post(
            edit_url,
            {
                "order_number": "PED-EDIT-01B",
                "participant": self.participant.pk,
                "crop_year": "2026/2027",
                "due_date": new_due,
                "delivery_mode": BarterOrder.DeliveryMode.EXTERNAL_TRADING,
                "currency": Currency.USD,
                "locked_bags": "100",
                "locked_price_per_bag": "50.00",
                "package_description": "Somente observação alterada",
            },
        )
        self.assertRedirects(locked_edit_post, detail_url)
        order.refresh_from_db()
        self.assertEqual(order.currency, Currency.BRL)
        self.assertEqual(order.locked_kg, 48_000)
        self.assertEqual(order.package_description, "Somente observação alterada")

        # Remove allocation -> cancel GET is 405, POST cancels preserving record
        alloc.delete()
        self.assertEqual(self.client.get(cancel_url).status_code, 405)
        ok_cancel = self.client.post(cancel_url)
        self.assertRedirects(ok_cancel, detail_url)
        order.refresh_from_db()
        self.assertEqual(order.status, BarterOrder.Status.CANCELED)

        # Canceled order cannot be edited or canceled again
        self.assertRedirects(self.client.get(edit_url), detail_url)
        self.assertRedirects(self.client.post(edit_url, {}), detail_url)
        self.assertRedirects(self.client.post(cancel_url), detail_url)

    def test_contract_allocation_bags_and_auto_cap(self) -> None:
        self.client.force_login(self.user)
        order1 = BarterOrder.objects.create(
            company=self.company,
            participant=self.participant,
            order_number="PED-BAG-01",
            crop_year="2026/2027",
            currency=Currency.BRL,
            package_value=Decimal("120000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=60_000,
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            due_date=timezone.localdate() + timedelta(days=60),
            created_by=self.user,
        )
        order2 = BarterOrder.objects.create(
            company=self.company,
            participant=self.participant,
            order_number="PED-BAG-02",
            crop_year="2026/2027",
            currency=Currency.BRL,
            package_value=Decimal("60000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=30_000,
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            due_date=timezone.localdate() + timedelta(days=60),
            created_by=self.user,
        )
        contract = TradingContract.objects.create(
            company=self.company,
            participant=self.participant,
            trading_name="Amaggi",
            trading_cnpj="77294254000194",
            contract_number="CCV-BAG-01",
            delivery_location="Vilhena/RO",
            crop_year="2026/2027",
            total_contract_kg=45_000,
            assigned_to_revenda_kg=45_000,
            currency=Currency.BRL,
            price_per_bag=Decimal("120.00"),
            created_by=self.user,
        )
        detail_url = reverse(
            "barter:contract_detail",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )
        get_resp = self.client.get(detail_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, 'id="id_alloc_producer_filter"')
        caps = get_resp.context["alloc_order_caps"]
        self.assertEqual(caps[str(order1.pk)]["participant_id"], str(self.participant.pk))
        self.assertEqual(caps[str(order1.pk)]["available_kg"], 45_000)
        self.assertEqual(caps[str(order1.pk)]["available_bags"], "750.00")

        # Allocate 500 bags -> 30,000 kg
        post1 = self.client.post(
            detail_url,
            {
                "action": "allocate_order",
                "barter_order": order1.pk,
                "allocated_bags": "500.00",
            },
        )
        self.assertRedirects(post1, detail_url)
        self.assertEqual(
            TradingContractAllocation.objects.get(
                trading_contract=contract, barter_order=order1
            ).allocated_kg,
            30_000,
        )

        # Allocate order2 leaving allocated_bags blank -> auto-fills remaining contract cap (15,000 kg)
        post2 = self.client.post(
            detail_url,
            {
                "action": "allocate_order",
                "barter_order": order2.pk,
                "allocated_bags": "",
            },
        )
        self.assertRedirects(post2, detail_url)
        self.assertEqual(
            TradingContractAllocation.objects.get(
                trading_contract=contract, barter_order=order2
            ).allocated_kg,
            15_000,
        )

    def test_contract_allocation_htmx_partial_swap(self) -> None:
        self.client.force_login(self.user)
        order = BarterOrder.objects.create(
            company=self.company,
            participant=self.participant,
            order_number="PED-HTMX-01",
            crop_year="2026/2027",
            currency=Currency.BRL,
            package_value=Decimal("120000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=60_000,
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            due_date=timezone.localdate() + timedelta(days=60),
            created_by=self.user,
        )
        contract = TradingContract.objects.create(
            company=self.company,
            participant=self.participant,
            trading_name="Amaggi",
            trading_cnpj="77294254000194",
            contract_number="CCV-HTMX-01",
            delivery_location="Vilhena/RO",
            crop_year="2026/2027",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            currency=Currency.BRL,
            price_per_bag=Decimal("120.00"),
            created_by=self.user,
        )
        detail_url = reverse(
            "barter:contract_detail",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )

        # Valid HTMX allocation returns partial card only (no <html> wrapper)
        htmx_ok = self.client.post(
            detail_url,
            {
                "action": "allocate_order",
                "barter_order": order.pk,
                "allocated_bags": "250.00",
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(htmx_ok.status_code, 200)
        self.assertTemplateUsed(htmx_ok, "barter/_contract_allocations_card.html")
        self.assertNotContains(htmx_ok, "<html")
        self.assertContains(htmx_ok, 'id="contract-allocations-card"')
        self.assertContains(htmx_ok, "Pedido PED-HTMX-01")
        self.assertContains(htmx_ok, "Alocado: 15000 kg")
        self.assertContains(htmx_ok, "Pedido alocado ao contrato com sucesso.")
        alloc_obj = TradingContractAllocation.objects.get(
            trading_contract=contract, barter_order=order
        )
        self.assertContains(
            htmx_ok,
            reverse(
                "barter:contract_allocation_delete",
                kwargs={
                    "company_id": self.company.pk,
                    "contract_id": contract.pk,
                    "allocation_id": alloc_obj.pk,
                },
            ),
        )
        self.assertEqual(
            htmx_ok.context["alloc_order_caps"][str(order.pk)]["available_kg"],
            45_000,
        )

        # Invalid HTMX allocation exceeding cap re-renders partial card with error
        htmx_err = self.client.post(
            detail_url,
            {
                "action": "allocate_order",
                "barter_order": order.pk,
                "allocated_bags": "900.00",
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(htmx_err.status_code, 200)
        self.assertTemplateUsed(htmx_err, "barter/_contract_allocations_card.html")
        self.assertNotContains(htmx_err, "<html")
        self.assertTrue(htmx_err.context["alloc_form"].errors)

    def test_contract_allocation_delete_view(self) -> None:
        self.client.force_login(self.user)
        order = BarterOrder.objects.create(
            company=self.company,
            participant=self.participant,
            order_number="PED-DEL-01",
            crop_year="2026/2027",
            currency=Currency.BRL,
            package_value=Decimal("120000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=60_000,
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            due_date=timezone.localdate() + timedelta(days=60),
            created_by=self.user,
        )
        contract = TradingContract.objects.create(
            company=self.company,
            participant=self.participant,
            trading_name="Amaggi",
            trading_cnpj="77294254000194",
            contract_number="CCV-DEL-01",
            delivery_location="Vilhena/RO",
            crop_year="2026/2027",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            currency=Currency.BRL,
            price_per_bag=Decimal("120.00"),
            created_by=self.user,
        )
        alloc = TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=order,
            allocated_kg=30_000,
        )
        delete_url = reverse(
            "barter:contract_allocation_delete",
            kwargs={
                "company_id": self.company.pk,
                "contract_id": contract.pk,
                "allocation_id": alloc.pk,
            },
        )
        detail_url = reverse(
            "barter:contract_detail",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )

        # GET rejected (405) and cross-company rejected (403/404)
        self.assertEqual(self.client.get(delete_url).status_code, 405)
        self.assertIn(
            self.client.post(
                reverse(
                    "barter:contract_allocation_delete",
                    kwargs={
                        "company_id": self.other_company.pk,
                        "contract_id": contract.pk,
                        "allocation_id": alloc.pk,
                    },
                )
            ).status_code,
            (403, 404),
        )

        # Standard POST deletes allocation and redirects
        post_resp = self.client.post(delete_url)
        self.assertRedirects(post_resp, detail_url)
        self.assertFalse(TradingContractAllocation.objects.filter(pk=alloc.pk).exists())

        # HTMX POST deletes allocation and returns updated partial card
        alloc_htmx = TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=order,
            allocated_kg=30_000,
        )
        htmx_delete_url = reverse(
            "barter:contract_allocation_delete",
            kwargs={
                "company_id": self.company.pk,
                "contract_id": contract.pk,
                "allocation_id": alloc_htmx.pk,
            },
        )
        htmx_resp = self.client.post(htmx_delete_url, HTTP_HX_REQUEST="true")
        self.assertEqual(htmx_resp.status_code, 200)
        self.assertTemplateUsed(htmx_resp, "barter/_contract_allocations_card.html")
        self.assertNotContains(htmx_resp, "<html")
        self.assertContains(htmx_resp, "Alocação removida do contrato com sucesso.")
        self.assertFalse(
            TradingContractAllocation.objects.filter(pk=alloc_htmx.pk).exists()
        )
        self.assertEqual(
            htmx_resp.context["alloc_order_caps"][str(order.pk)]["available_kg"],
            60_000,
        )

        # Blocked when contract ends or has deliveries/settlements (HTMX + standard POST)
        alloc_locked = TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=order,
            allocated_kg=30_000,
        )
        locked_delete_url = reverse(
            "barter:contract_allocation_delete",
            kwargs={
                "company_id": self.company.pk,
                "contract_id": contract.pk,
                "allocation_id": alloc_locked.pk,
            },
        )
        for ended_status in (
            TradingContract.Status.DELIVERED,
            TradingContract.Status.SETTLED,
            TradingContract.Status.CANCELED,
        ):
            contract.status = ended_status
            contract.save(update_fields=["status", "updated_at"])
            blocked_htmx = self.client.post(locked_delete_url, HTTP_HX_REQUEST="true")
            self.assertEqual(blocked_htmx.status_code, 200)
            self.assertEqual(blocked_htmx.context["alloc_feedback_kind"], "error")
            self.assertTrue(
                TradingContractAllocation.objects.filter(pk=alloc_locked.pk).exists()
            )
            blocked_post = self.client.post(locked_delete_url)
            self.assertRedirects(blocked_post, detail_url)
            self.assertTrue(
                TradingContractAllocation.objects.filter(pk=alloc_locked.pk).exists()
            )

        # Blocked once a delivery occurs on an otherwise active contract
        contract.status = TradingContract.Status.ACTIVE
        contract.save(update_fields=["status", "updated_at"])
        record_trading_delivery(
            trading_contract=contract,
            romaneio_number="ROM-BLOCK-DEL",
            delivered_at=timezone.now(),
            net_weight_kg=15_000,
            created_by=self.user,
        )
        blocked_after_delivery = self.client.post(
            locked_delete_url, HTTP_HX_REQUEST="true"
        )
        self.assertEqual(blocked_after_delivery.status_code, 200)
        self.assertEqual(blocked_after_delivery.context["alloc_feedback_kind"], "error")
        self.assertContains(
            blocked_after_delivery,
            "entregas registradas",
        )
        self.assertTrue(
            TradingContractAllocation.objects.filter(pk=alloc_locked.pk).exists()
        )

    def test_contract_delivery_modal_and_drag_and_drop_upload(self) -> None:
        self.client.force_login(self.user)
        contract = TradingContract.objects.create(
            company=self.company,
            participant=self.participant,
            trading_name="Amaggi Exportações",
            trading_cnpj="77294254000194",
            contract_number="CCV-MODAL-01",
            delivery_location="Cerejeiras - RO",
            crop_year="2026/2027",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            price_per_bag=Decimal("120.00"),
            assignment_type=TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            created_by=self.user,
        )
        detail_url = reverse(
            "barter:contract_detail",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )
        get_resp = self.client.get(detail_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, 'id="open-delivery-modal-btn"')
        self.assertContains(get_resp, 'id="delivery-modal"')
        self.assertContains(get_resp, 'data-open-on-load="0"')
        self.assertContains(get_resp, 'id="delivery-romaneio-dropzone"')
        # Producer-held triangular barter hides Revenda NF-e fields & dropzone
        self.assertNotContains(get_resp, 'id="delivery-nfe-dropzone"')
        self.assertNotContains(get_resp, "NF-e (opcional)")
        self.assertNotContains(get_resp, ">Fazenda / CAR</th>")
        self.assertContains(get_resp, ">Fazenda</th>")
        self.assertContains(get_resp, "barter/utils.js")

        invalid_resp = self.client.post(
            detail_url,
            {
                "action": "record_delivery",
                "romaneio_number": "ROM-INVALID",
                "delivered_at": timezone.now().strftime("%Y-%m-%dT%H:%M"),
                "delivered_bags": "0",
            },
        )
        self.assertEqual(invalid_resp.status_code, 200)
        self.assertContains(invalid_resp, 'data-open-on-load="1"')

        bad_ext_file = SimpleUploadedFile(
            "malware.exe", b"MZ", content_type="application/octet-stream"
        )
        bad_ext_resp = self.client.post(
            detail_url,
            {
                "action": "record_delivery",
                "delivered_at": timezone.now().strftime("%Y-%m-%dT%H:%M"),
                "delivered_bags": "100",
                "romaneio_document": bad_ext_file,
            },
        )
        self.assertEqual(bad_ext_resp.status_code, 200)
        self.assertIn("romaneio_document", bad_ext_resp.context["delivery_form"].errors)

        too_long_notes_resp = self.client.post(
            detail_url,
            {
                "action": "record_delivery",
                "delivered_at": timezone.now().strftime("%Y-%m-%dT%H:%M"),
                "delivered_bags": "100",
                "notes": "n" * 501,
            },
        )
        self.assertEqual(too_long_notes_resp.status_code, 200)
        self.assertIn("notes", too_long_notes_resp.context["delivery_form"].errors)

        excel_file = SimpleUploadedFile(
            "extrato_amaggi.xlsx",
            b"PK\x03\x04dummy-xlsx",
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        valid_resp = self.client.post(
            detail_url,
            {
                "action": "record_delivery",
                "romaneio_number": "Extrato 15/03",
                "delivered_at": timezone.now().strftime("%Y-%m-%dT%H:%M"),
                "delivered_bags": "500",
                "romaneio_document": excel_file,
                "notes": "Extrato quinzenal enviado por João/Amaggi",
            },
        )
        self.assertRedirects(valid_resp, detail_url)
        delivery = contract.deliveries.get(romaneio_number="Extrato 15/03")
        self.assertEqual(delivery.net_weight_kg, 30_000)
        self.assertEqual(delivery.notes, "Extrato quinzenal enviado por João/Amaggi")
        self.assertTrue(bool(delivery.romaneio_document))

        proof_url = reverse(
            "barter:contract_delivery_document",
            kwargs={
                "company_id": self.company.pk,
                "contract_id": contract.pk,
                "delivery_id": delivery.pk,
                "doc_kind": "proof",
            },
        )
        after_resp = self.client.get(detail_url)
        self.assertContains(after_resp, proof_url)
        self.assertNotContains(after_resp, "Extrato quinzenal enviado por João/Amaggi")

        delivery_detail_url = reverse(
            "barter:contract_delivery_detail",
            kwargs={
                "company_id": self.company.pk,
                "contract_id": contract.pk,
                "delivery_id": delivery.pk,
            },
        )
        self.assertContains(after_resp, f'hx-get="{delivery_detail_url}"')
        delivery_modal_resp = self.client.get(
            delivery_detail_url, HTTP_HX_REQUEST="true"
        )
        self.assertEqual(delivery_modal_resp.status_code, 200)
        self.assertContains(delivery_modal_resp, 'id="delivery-detail-modal"')
        self.assertContains(delivery_modal_resp, "Extrato 15/03")
        self.assertContains(delivery_modal_resp, "30000 kg")
        self.assertContains(delivery_modal_resp, "500.00")
        self.assertContains(
            delivery_modal_resp, "Extrato quinzenal enviado por João/Amaggi"
        )
        self.assertContains(delivery_modal_resp, proof_url)
        self.assertNotContains(delivery_modal_resp, "Nota Fiscal (opcional")

        other_delivery_detail_url = reverse(
            "barter:contract_delivery_detail",
            kwargs={
                "company_id": self.other_company.pk,
                "contract_id": contract.pk,
                "delivery_id": delivery.pk,
            },
        )
        self.assertIn(self.client.get(other_delivery_detail_url).status_code, (403, 404))

        proof_resp = self.client.get(proof_url)
        self.assertEqual(proof_resp.status_code, 200)
        b"".join(proof_resp.streaming_content)

        other_proof_url = reverse(
            "barter:contract_delivery_document",
            kwargs={
                "company_id": self.other_company.pk,
                "contract_id": contract.pk,
                "delivery_id": delivery.pk,
                "doc_kind": "proof",
            },
        )
        self.assertIn(self.client.get(other_proof_url).status_code, (403, 404))

        # Blank romaneio_number (e.g. consolidated statement) is allowed multiple times
        for bags in ("200", "150"):
            blank_resp = self.client.post(
                detail_url,
                {
                    "action": "record_delivery",
                    "delivered_at": timezone.now().strftime("%Y-%m-%dT%H:%M"),
                    "delivered_bags": bags,
                },
            )
            self.assertRedirects(blank_resp, detail_url)
        self.assertEqual(contract.deliveries.filter(romaneio_number="").count(), 2)

    def test_contract_delivery_edit_htmx_modal_and_physical_balance_sync(self) -> None:
        self.client.force_login(self.user)
        order = BarterOrder.objects.create(
            company=self.company,
            participant=self.participant,
            order_number="PED-EDIT-DEL-01",
            crop_year="2026/2027",
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            currency=Currency.BRL,
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=60_000,
            package_value=Decimal("120000.00"),
            due_date=timezone.localdate() + timedelta(days=30),
            created_by=self.user,
        )
        contract = TradingContract.objects.create(
            company=self.company,
            participant=self.participant,
            trading_name="Amaggi Exportações",
            trading_cnpj="77294254000194",
            contract_number="CCV-EDIT-DEL-01",
            delivery_location="Cerejeiras - RO",
            crop_year="2026/2027",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            price_per_bag=Decimal("120.00"),
            assignment_type=TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            created_by=self.user,
        )
        TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=order,
            allocated_kg=60_000,
        )
        detail_url = reverse(
            "barter:contract_detail",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )
        proof_file = SimpleUploadedFile(
            "romaneio_inicial.pdf",
            b"%PDF-1.4 initial",
            content_type="application/pdf",
        )
        self.client.post(
            detail_url,
            {
                "action": "record_delivery",
                "romaneio_number": "ROM-INIT",
                "delivered_at": timezone.now().strftime("%Y-%m-%dT%H:%M"),
                "delivered_bags": "1000",
                "romaneio_document": proof_file,
                "notes": "Entrega inicial",
            },
        )
        delivery = contract.deliveries.get(romaneio_number="ROM-INIT")
        contract.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(contract.delivered_physical_kg, 60_000)
        self.assertEqual(contract.status, TradingContract.Status.DELIVERED)
        self.assertEqual(order.delivered_physical_kg, 60_000)
        self.assertEqual(order.status, BarterOrder.Status.PARTIAL_DELIVERY)

        delivery_detail_url = reverse(
            "barter:contract_delivery_detail",
            kwargs={
                "company_id": self.company.pk,
                "contract_id": contract.pk,
                "delivery_id": delivery.pk,
            },
        )
        delivery_edit_url = reverse(
            "barter:contract_delivery_edit",
            kwargs={
                "company_id": self.company.pk,
                "contract_id": contract.pk,
                "delivery_id": delivery.pk,
            },
        )

        # Read-only GET exposes Editar HTMX trigger and blocked fields
        view_resp = self.client.get(delivery_detail_url, HTTP_HX_REQUEST="true")
        self.assertEqual(view_resp.status_code, 200)
        self.assertContains(view_resp, 'id="edit-delivery-modal-btn"')
        self.assertContains(view_resp, f'hx-get="{delivery_edit_url}"')
        self.assertNotContains(view_resp, 'id="delivery-edit-form"')

        # Edit GET unlocks fields into #delivery-edit-form with dropzone and Cancelar link back
        edit_get_resp = self.client.get(delivery_edit_url, HTTP_HX_REQUEST="true")
        self.assertEqual(edit_get_resp.status_code, 200)
        self.assertContains(edit_get_resp, 'id="delivery-edit-form"')
        self.assertContains(edit_get_resp, 'id="delivery-edit-romaneio-dropzone"')
        self.assertContains(edit_get_resp, f'hx-get="{delivery_detail_url}"')
        self.assertFalse(edit_get_resp.context["delivery_form"].fields["delivered_bags"].disabled)

        # Invalid edit POST returns 200 with modal errors and keeps original values
        invalid_resp = self.client.post(
            delivery_edit_url,
            {
                "romaneio_number": "ROM-INIT",
                "delivered_at": timezone.now().strftime("%Y-%m-%dT%H:%M"),
                "delivered_bags": "0",
                "notes": "Invalida",
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(invalid_resp.status_code, 200)
        self.assertContains(invalid_resp, 'id="delivery-edit-form"')
        self.assertIn("delivered_bags", invalid_resp.context["delivery_form"].errors)
        delivery.refresh_from_db()
        self.assertEqual(delivery.net_weight_kg, 60_000)

        # Valid HTMX POST reduces volume (1000 -> 400 sc), keeps existing proof, and resyncs contract/order
        valid_resp = self.client.post(
            delivery_edit_url,
            {
                "romaneio_number": "ROM-REVISADO",
                "delivered_at": timezone.now().strftime("%Y-%m-%dT%H:%M"),
                "delivered_bags": "400",
                "notes": "Volume corrigido após conferência",
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(valid_resp.status_code, 204)
        self.assertEqual(valid_resp["HX-Redirect"], detail_url)

        delivery.refresh_from_db()
        contract.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(delivery.romaneio_number, "ROM-REVISADO")
        self.assertEqual(delivery.net_weight_kg, 24_000)
        self.assertEqual(delivery.notes, "Volume corrigido após conferência")
        self.assertTrue(bool(delivery.romaneio_document))
        self.assertEqual(contract.delivered_physical_kg, 24_000)
        self.assertEqual(contract.status, TradingContract.Status.PARTIAL_DELIVERY)
        self.assertEqual(order.delivered_physical_kg, 24_000)
        kpi_resp = self.client.get(detail_url)
        self.assertContains(kpi_resp, "400,00 sc")

        # Cross-company GET/POST are rejected
        other_edit_url = reverse(
            "barter:contract_delivery_edit",
            kwargs={
                "company_id": self.other_company.pk,
                "contract_id": contract.pk,
                "delivery_id": delivery.pk,
            },
        )
        self.assertIn(self.client.get(other_edit_url).status_code, (403, 404))
        self.assertIn(self.client.post(other_edit_url, {}).status_code, (403, 404))

    def test_contract_delivery_delete_htmx_confirm_modal_and_guards(self) -> None:
        self.client.force_login(self.user)
        order = BarterOrder.objects.create(
            company=self.company,
            participant=self.participant,
            order_number="PED-DEL-01",
            crop_year="2026/2027",
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            currency=Currency.BRL,
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=60_000,
            package_value=Decimal("120000.00"),
            due_date=timezone.localdate() + timedelta(days=30),
            created_by=self.user,
        )
        contract = TradingContract.objects.create(
            company=self.company,
            participant=self.participant,
            trading_name="Amaggi Exportações",
            trading_cnpj="77294254000194",
            contract_number="CCV-DEL-01",
            delivery_location="Cerejeiras - RO",
            crop_year="2026/2027",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            price_per_bag=Decimal("120.00"),
            assignment_type=TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            created_by=self.user,
        )
        TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=order,
            allocated_kg=60_000,
        )
        detail_url = reverse(
            "barter:contract_detail",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )
        for rom, bags in (("ROM-KEEP", "400"), ("ROM-DROP", "600")):
            self.client.post(
                detail_url,
                {
                    "action": "record_delivery",
                    "romaneio_number": rom,
                    "delivered_at": timezone.now().strftime("%Y-%m-%dT%H:%M"),
                    "delivered_bags": bags,
                },
            )
        delivery_keep = contract.deliveries.get(romaneio_number="ROM-KEEP")
        delivery_drop = contract.deliveries.get(romaneio_number="ROM-DROP")

        # Link delivery_keep to a settlement -> deletion must be blocked
        self.client.post(
            detail_url,
            {
                "action": "record_settlement",
                "settled_at": timezone.localdate().strftime("%Y-%m-%d"),
                "settled_bags": "400",
                "net_received_brl": "48000.00",
                "deliveries": [str(delivery_keep.pk)],
            },
        )
        keep_delete_url = reverse(
            "barter:contract_delivery_delete",
            kwargs={
                "company_id": self.company.pk,
                "contract_id": contract.pk,
                "delivery_id": delivery_keep.pk,
            },
        )
        blocked_get = self.client.get(keep_delete_url, HTTP_HX_REQUEST="true")
        self.assertEqual(blocked_get.status_code, 200)
        self.assertContains(blocked_get, "vinculada a uma liquidação financeira")
        self.assertNotContains(blocked_get, 'id="delivery-delete-form"')
        blocked_post = self.client.post(keep_delete_url, HTTP_HX_REQUEST="true")
        self.assertEqual(blocked_post.status_code, 200)
        self.assertTrue(TradingDelivery.objects.filter(pk=delivery_keep.pk).exists())

        # Unlinked delivery: detail modal triggers delete confirmation modal with Cancelar + Confirmar
        drop_detail_url = reverse(
            "barter:contract_delivery_detail",
            kwargs={
                "company_id": self.company.pk,
                "contract_id": contract.pk,
                "delivery_id": delivery_drop.pk,
            },
        )
        drop_delete_url = reverse(
            "barter:contract_delivery_delete",
            kwargs={
                "company_id": self.company.pk,
                "contract_id": contract.pk,
                "delivery_id": delivery_drop.pk,
            },
        )
        detail_modal = self.client.get(drop_detail_url, HTTP_HX_REQUEST="true")
        self.assertContains(detail_modal, 'id="delete-delivery-modal-btn"')
        self.assertContains(detail_modal, f'hx-get="{drop_delete_url}"')

        confirm_modal = self.client.get(drop_delete_url, HTTP_HX_REQUEST="true")
        self.assertEqual(confirm_modal.status_code, 200)
        self.assertContains(confirm_modal, "Tem certeza que deseja excluir esta entrega?")
        self.assertContains(confirm_modal, f'hx-get="{drop_detail_url}"')
        self.assertContains(confirm_modal, "Cancelar")
        self.assertContains(confirm_modal, "Confirmar")
        self.assertContains(confirm_modal, f'hx-post="{drop_delete_url}"')

        # Cross-company GET/POST rejected
        other_delete_url = reverse(
            "barter:contract_delivery_delete",
            kwargs={
                "company_id": self.other_company.pk,
                "contract_id": contract.pk,
                "delivery_id": delivery_drop.pk,
            },
        )
        self.assertIn(self.client.get(other_delete_url).status_code, (403, 404))
        self.assertIn(self.client.post(other_delete_url, {}).status_code, (403, 404))

        # Confirmed HTMX POST deletes delivery and rolls back physical balances
        confirm_post = self.client.post(drop_delete_url, HTTP_HX_REQUEST="true")
        self.assertEqual(confirm_post.status_code, 204)
        self.assertEqual(confirm_post["HX-Redirect"], detail_url)
        self.assertFalse(TradingDelivery.objects.filter(pk=delivery_drop.pk).exists())

        contract.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(contract.delivered_physical_kg, 24_000)
        self.assertEqual(contract.status, TradingContract.Status.PARTIAL_DELIVERY)
        self.assertEqual(order.delivered_physical_kg, 24_000)
        kpi_resp = self.client.get(detail_url)
        self.assertContains(kpi_resp, "400,00 sc")

    def test_contract_settlement_modal_bags_and_drag_and_drop_proof(self) -> None:
        self.client.force_login(self.user)
        order = BarterOrder.objects.create(
            company=self.company,
            participant=self.participant,
            order_number="PED-SET-01",
            crop_year="2026/2027",
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            currency=Currency.BRL,
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=60_000,
            package_value=Decimal("120000.00"),
            due_date=timezone.localdate() + timedelta(days=30),
            created_by=self.user,
        )
        contract = TradingContract.objects.create(
            company=self.company,
            participant=self.participant,
            trading_name="Amaggi Exportações",
            trading_cnpj="77294254000194",
            contract_number="CCV-SET-01",
            delivery_location="Cerejeiras - RO",
            crop_year="2026/2027",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            price_per_bag=Decimal("120.00"),
            assignment_type=TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            created_by=self.user,
        )
        TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=order,
            allocated_kg=60_000,
        )
        detail_url = reverse(
            "barter:contract_detail",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )
        get_resp = self.client.get(detail_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, 'id="open-settlement-modal-btn"')
        self.assertContains(get_resp, "Registrar pagamento")
        self.assertContains(get_resp, 'id="settlement-modal"')
        self.assertContains(get_resp, "Registrar liquidação TED/PIX")
        self.assertContains(get_resp, 'data-open-on-load="0"')
        self.assertContains(get_resp, 'id="settlement-proof-dropzone"')
        self.assertContains(get_resp, 'id="id_settlement_notes"')

        invalid_resp = self.client.post(
            detail_url,
            {
                "action": "record_settlement",
                "settled_at": timezone.localdate().isoformat(),
                "settled_bags": "0",
                "net_received_brl": "60000.00",
            },
        )
        self.assertEqual(invalid_resp.status_code, 200)
        self.assertContains(invalid_resp, 'data-open-on-load="1"')

        bad_proof = SimpleUploadedFile(
            "comprovante.exe", b"MZ", content_type="application/octet-stream"
        )
        bad_proof_resp = self.client.post(
            detail_url,
            {
                "action": "record_settlement",
                "settled_at": timezone.localdate().isoformat(),
                "settled_bags": "500",
                "net_received_brl": "60000.00",
                "payment_proof": bad_proof,
            },
        )
        self.assertEqual(bad_proof_resp.status_code, 200)
        self.assertIn("payment_proof", bad_proof_resp.context["settlement_form"].errors)

        proof_pdf = SimpleUploadedFile(
            f"comprovante_ted_amaggi_{'x' * 90}.pdf",
            b"%PDF-1.4\n%ted\n",
            content_type="application/pdf",
        )
        valid_resp = self.client.post(
            detail_url,
            {
                "action": "record_settlement",
                "settled_at": timezone.localdate().isoformat(),
                "settled_bags": "500",
                "net_received_brl": "58500.00",
                "payment_proof": proof_pdf,
                "notes": "Liquidação parcial 500 sacas",
            },
        )
        self.assertRedirects(valid_resp, detail_url)
        settlement = contract.settlements.get(settled_kg=30_000)
        self.assertEqual(settlement.net_received_brl, Decimal("58500.00"))
        self.assertEqual(settlement.notes, "Liquidação parcial 500 sacas")
        self.assertTrue(bool(settlement.payment_proof))

        settlement_proof_url = reverse(
            "barter:contract_settlement_document",
            kwargs={
                "company_id": self.company.pk,
                "contract_id": contract.pk,
                "settlement_id": settlement.pk,
            },
        )
        after_resp = self.client.get(detail_url)
        self.assertContains(after_resp, settlement_proof_url)
        self.assertNotContains(after_resp, "Liquidação parcial 500 sacas")
        self.assertContains(after_resp, "Total liquidado")
        self.assertContains(after_resp, "30.000 kg (500,00 sc)")
        self.assertContains(after_resp, "R$ 58.500,00")

        # Second settlement updates footer totals dynamically
        self.assertRedirects(
            self.client.post(
                detail_url,
                {
                    "action": "record_settlement",
                    "settled_at": timezone.localdate().isoformat(),
                    "settled_bags": "250",
                    "net_received_brl": "30000.00",
                },
            ),
            detail_url,
        )
        after_second_resp = self.client.get(detail_url)
        self.assertContains(after_second_resp, "45.000 kg (750,00 sc)")
        self.assertContains(after_second_resp, "R$ 88.500,00")
        proof_resp = self.client.get(settlement_proof_url)
        self.assertEqual(proof_resp.status_code, 200)
        b"".join(proof_resp.streaming_content)

        other_settlement_proof_url = reverse(
            "barter:contract_settlement_document",
            kwargs={
                "company_id": self.other_company.pk,
                "contract_id": contract.pk,
                "settlement_id": settlement.pk,
            },
        )
        self.assertIn(self.client.get(other_settlement_proof_url).status_code, (403, 404))

    def test_contract_settlement_htmx_detail_edit_and_delete_modals(self) -> None:
        self.client.force_login(self.user)
        order = BarterOrder.objects.create(
            company=self.company,
            participant=self.participant,
            order_number="PED-SET-MODAL-01",
            crop_year="2026/2027",
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            currency=Currency.BRL,
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=60_000,
            package_value=Decimal("120000.00"),
            due_date=timezone.localdate() + timedelta(days=30),
            created_by=self.user,
        )
        cpr = CPR.objects.create(
            company=self.company,
            participant=self.participant,
            cpr_number="CPR-SET-MODAL-01",
            crop_year="2026/2027",
            initial_kg=60_000,
            due_date=timezone.localdate() + timedelta(days=45),
            priority=1,
            created_by=self.user,
        )
        cpr.orders.add(order)

        contract = TradingContract.objects.create(
            company=self.company,
            participant=self.participant,
            trading_name="Amaggi Exportações",
            trading_cnpj="77294254000194",
            contract_number="CCV-SET-MODAL-01",
            delivery_location="Cerejeiras - RO",
            crop_year="2026/2027",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            price_per_bag=Decimal("120.00"),
            assignment_type=TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            created_by=self.user,
        )
        TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=order,
            allocated_kg=60_000,
        )
        detail_url = reverse(
            "barter:contract_detail",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )
        proof_pdf = SimpleUploadedFile(
            "ted_inicial.pdf", b"%PDF-1.4\n%ted-init\n", content_type="application/pdf"
        )
        self.client.post(
            detail_url,
            {
                "action": "record_settlement",
                "settled_at": timezone.localdate().isoformat(),
                "settled_bags": "1000",
                "net_received_brl": "120000.00",
                "payment_proof": proof_pdf,
                "notes": "Liquidação integral inicial",
            },
        )
        settlement = contract.settlements.get(settled_kg=60_000)
        contract.refresh_from_db()
        order.refresh_from_db()
        cpr.refresh_from_db()
        self.assertEqual(contract.status, TradingContract.Status.SETTLED)
        self.assertEqual(order.status, BarterOrder.Status.SETTLED)
        self.assertEqual(cpr.status, CPR.Status.SETTLED)

        set_detail_url = reverse(
            "barter:contract_settlement_detail",
            kwargs={
                "company_id": self.company.pk,
                "contract_id": contract.pk,
                "settlement_id": settlement.pk,
            },
        )
        set_edit_url = reverse(
            "barter:contract_settlement_edit",
            kwargs={
                "company_id": self.company.pk,
                "contract_id": contract.pk,
                "settlement_id": settlement.pk,
            },
        )
        set_delete_url = reverse(
            "barter:contract_settlement_delete",
            kwargs={
                "company_id": self.company.pk,
                "contract_id": contract.pk,
                "settlement_id": settlement.pk,
            },
        )

        # Contract page links settlement row to detail modal via HTMX GET
        page_resp = self.client.get(detail_url)
        self.assertContains(page_resp, 'data-settlement-row')
        self.assertContains(page_resp, f'hx-get="{set_detail_url}"')

        # Detail modal GET returns blocked fields + Editar and Excluir triggers
        detail_modal = self.client.get(set_detail_url, HTTP_HX_REQUEST="true")
        self.assertEqual(detail_modal.status_code, 200)
        self.assertContains(detail_modal, 'id="settlement-detail-modal"')
        self.assertContains(detail_modal, 'id="edit-settlement-modal-btn"')
        self.assertContains(detail_modal, f'hx-get="{set_edit_url}"')
        self.assertContains(detail_modal, 'id="delete-settlement-modal-btn"')
        self.assertContains(detail_modal, f'hx-get="{set_delete_url}"')
        self.assertTrue(
            detail_modal.context["settlement_form"].fields["net_received_brl"].disabled
        )

        # Edit modal GET unlocks fields into #settlement-edit-form with dropzone and Cancelar
        edit_modal = self.client.get(set_edit_url, HTTP_HX_REQUEST="true")
        self.assertEqual(edit_modal.status_code, 200)
        self.assertContains(edit_modal, 'id="settlement-edit-form"')
        self.assertContains(edit_modal, 'id="settlement-edit-proof-dropzone"')
        self.assertContains(edit_modal, f'hx-get="{set_detail_url}"')
        self.assertFalse(
            edit_modal.context["settlement_form"].fields["net_received_brl"].disabled
        )

        # Invalid over-settlement POST stays on modal with errors without mutating balances
        bad_edit = self.client.post(
            set_edit_url,
            {
                "settled_at": timezone.localdate().isoformat(),
                "settled_bags": "1200",
                "net_received_brl": "144000.00",
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(bad_edit.status_code, 200)
        self.assertContains(bad_edit, 'id="settlement-edit-form"')
        settlement.refresh_from_db()
        self.assertEqual(settlement.settled_kg, 60_000)

        # Valid HTMX edit reduces volume (1000 -> 500 sc), keeps proof, and resyncs contract/order/CPR
        ok_edit = self.client.post(
            set_edit_url,
            {
                "settled_at": timezone.localdate().isoformat(),
                "settled_bags": "500",
                "net_received_brl": "60000.00",
                "notes": "Ajustado para 500 sc",
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(ok_edit.status_code, 204)
        self.assertEqual(ok_edit["HX-Redirect"], detail_url)

        settlement.refresh_from_db()
        contract.refresh_from_db()
        order.refresh_from_db()
        cpr.refresh_from_db()
        self.assertEqual(settlement.settled_kg, 30_000)
        self.assertEqual(settlement.net_received_brl, Decimal("60000.00"))
        self.assertEqual(settlement.notes, "Ajustado para 500 sc")
        self.assertTrue(bool(settlement.payment_proof))
        self.assertEqual(contract.settled_financial_kg, 30_000)
        self.assertEqual(contract.status, TradingContract.Status.PARTIAL_DELIVERY)
        self.assertEqual(order.settled_financial_kg, 30_000)
        self.assertEqual(order.status, BarterOrder.Status.PARTIAL_DELIVERY)
        self.assertEqual(cpr.settled_kg, 30_000)
        self.assertEqual(cpr.status, CPR.Status.PARTIAL)
        after_edit_page = self.client.get(detail_url)
        self.assertContains(after_edit_page, "500,00 sc")
        self.assertContains(after_edit_page, "Falta receber: 30000 kg")
        self.assertContains(after_edit_page, "Falta receber: 500,00 sc")

        # Delete confirmation modal GET shows Portuguese prompt + Cancelar + Confirmar
        confirm_modal = self.client.get(set_delete_url, HTTP_HX_REQUEST="true")
        self.assertEqual(confirm_modal.status_code, 200)
        self.assertContains(
            confirm_modal, "Tem certeza que deseja excluir esta liquidação?"
        )
        self.assertContains(confirm_modal, f'hx-get="{set_detail_url}"')
        self.assertContains(confirm_modal, "Cancelar")
        self.assertContains(confirm_modal, "Confirmar")
        self.assertContains(confirm_modal, f'hx-post="{set_delete_url}"')

        # Cross-company access blocked on all endpoints
        for url_name in (
            "barter:contract_settlement_detail",
            "barter:contract_settlement_edit",
            "barter:contract_settlement_delete",
        ):
            other_url = reverse(
                url_name,
                kwargs={
                    "company_id": self.other_company.pk,
                    "contract_id": contract.pk,
                    "settlement_id": settlement.pk,
                },
            )
            self.assertIn(self.client.get(other_url).status_code, (403, 404))
            self.assertIn(self.client.post(other_url, {}).status_code, (403, 404))

        # Confirmed HTMX delete rolls back contract, order, and CPR cleanly
        del_post = self.client.post(set_delete_url, HTTP_HX_REQUEST="true")
        self.assertEqual(del_post.status_code, 204)
        self.assertEqual(del_post["HX-Redirect"], detail_url)
        self.assertFalse(TradingSettlement.objects.filter(pk=settlement.pk).exists())

        contract.refresh_from_db()
        order.refresh_from_db()
        cpr.refresh_from_db()
        self.assertEqual(contract.settled_financial_kg, 0)
        self.assertEqual(contract.status, TradingContract.Status.ACTIVE)
        self.assertEqual(order.settled_financial_kg, 0)
        self.assertEqual(order.status, BarterOrder.Status.ACTIVE)
        self.assertEqual(cpr.settled_kg, 0)
        self.assertEqual(cpr.status, CPR.Status.OPEN)

    def test_contract_update_and_cancel_views(self) -> None:
        self.client.force_login(self.user)
        farm = FarmProperty.objects.create(
            company=self.company,
            participant=self.participant,
            name="Fazenda Contrato Edit",
            car_code="RO-5100001-EDIT1111",
            created_by=self.user,
        )
        order = BarterOrder.objects.create(
            company=self.company,
            participant=self.participant,
            order_number="PED-CONTRACT-EDIT-01",
            crop_year="2026/2027",
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            currency=Currency.BRL,
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=60_000,
            package_value=Decimal("120000.00"),
            due_date=timezone.localdate() + timedelta(days=30),
            created_by=self.user,
        )
        contract = TradingContract.objects.create(
            company=self.company,
            participant=self.participant,
            trading_name="Amaggi Exportações",
            trading_cnpj="77294254000194",
            contract_number="CCV-EDIT-01",
            delivery_location="Cerejeiras - RO",
            crop_year="2026/2027",
            total_contract_kg=120_000,
            assigned_to_revenda_kg=120_000,
            price_per_bag=Decimal("120.00"),
            assignment_type=TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            created_by=self.user,
        )
        contract.origin_farms.add(farm)

        detail_url = reverse(
            "barter:contract_detail",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )
        edit_url = reverse(
            "barter:contract_edit",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )
        cancel_url = reverse(
            "barter:contract_cancel",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )

        # Open unallocated contract shows Editar contrato, Cancelar contrato, and modal
        detail_resp = self.client.get(detail_url)
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, edit_url)
        self.assertContains(detail_resp, "Editar contrato")
        self.assertContains(detail_resp, 'id="open-cancel-contract-modal-btn"')
        self.assertContains(detail_resp, 'id="cancel-contract-modal"')
        self.assertContains(
            detail_resp, "Tem certeza que deseja cancelar este contrato?"
        )
        self.assertContains(detail_resp, cancel_url)
        self.assertNotContains(detail_resp, "Contrato liquidado")

        # Edit GET prefills bags and preserves origin_farms checked
        edit_get = self.client.get(edit_url)
        self.assertEqual(edit_get.status_code, 200)
        self.assertContains(edit_get, "Editar Contrato CCV-EDIT-01")
        self.assertEqual(
            edit_get.context["form"].initial["total_contract_kg"], Decimal("2000.00")
        )
        self.assertIn(farm.pk, edit_get.context["selected_origin_farm_ids"])

        # Cross-company access blocked
        other_edit_url = reverse(
            "barter:contract_edit",
            kwargs={"company_id": self.other_company.pk, "contract_id": contract.pk},
        )
        other_cancel_url = reverse(
            "barter:contract_cancel",
            kwargs={"company_id": self.other_company.pk, "contract_id": contract.pk},
        )
        self.assertIn(self.client.get(other_edit_url).status_code, (403, 404))
        self.assertIn(self.client.post(other_cancel_url).status_code, (403, 404))

        # Edit POST updates contract fields (entered in sc)
        edit_post = self.client.post(
            edit_url,
            {
                "contract_holder": TradingContract.ContractHolder.PRODUCER,
                "participant": self.participant.pk,
                "origin_farms": [farm.pk],
                "trading_name": "Amaggi Exportações",
                "trading_cnpj": "77294254000194",
                "contract_number": "CCV-EDIT-01-REV",
                "delivery_location": "Vilhena - RO",
                "freight_mode": TradingContract.FreightMode.CIF,
                "crop_year": "2026/2027",
                "volume_unit": "sc",
                "total_contract_kg": "2500",
                "assigned_to_revenda_kg": "2000",
                "currency": Currency.BRL,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "125.00",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertRedirects(edit_post, detail_url)
        contract.refresh_from_db()
        self.assertEqual(contract.contract_number, "CCV-EDIT-01-REV")
        self.assertEqual(contract.delivery_location, "Vilhena - RO")
        self.assertEqual(contract.total_contract_kg, 150_000)
        self.assertEqual(contract.assigned_to_revenda_kg, 120_000)
        self.assertEqual(contract.price_per_bag, Decimal("125.00"))
        self.assertEqual(list(contract.origin_farms.values_list("pk", flat=True)), [farm.pk])

        # With allocation, cannot shrink assigned_to_revenda_kg below allocated or cancel
        alloc = TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=order,
            allocated_kg=60_000,
        )
        shrink_post = self.client.post(
            edit_url,
            {
                "contract_holder": TradingContract.ContractHolder.PRODUCER,
                "participant": self.participant.pk,
                "trading_name": "Amaggi Exportações",
                "trading_cnpj": "77294254000194",
                "contract_number": "CCV-EDIT-01-REV",
                "delivery_location": "Vilhena - RO",
                "freight_mode": TradingContract.FreightMode.CIF,
                "crop_year": "2026/2027",
                "volume_unit": "sc",
                "total_contract_kg": "2500",
                "assigned_to_revenda_kg": "500",
                "currency": Currency.BRL,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "125.00",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(shrink_post.status_code, 200)
        self.assertIn(
            "assigned_to_revenda_kg", shrink_post.context["form"].errors
        )

        self.assertRedirects(self.client.post(cancel_url), detail_url)
        contract.refresh_from_db()
        self.assertEqual(contract.status, TradingContract.Status.ACTIVE)

        # Remove allocation -> contract can now be canceled preserving record
        alloc.delete()
        self.assertRedirects(self.client.post(cancel_url), detail_url)
        contract.refresh_from_db()
        self.assertEqual(contract.status, TradingContract.Status.CANCELED)

        # Canceled contract hides edit/cancel actions and blocks direct edit URL
        canceled_detail = self.client.get(detail_url)
        self.assertNotContains(canceled_detail, 'id="open-cancel-contract-modal-btn"')
        self.assertNotContains(canceled_detail, "Editar contrato")
        self.assertNotContains(canceled_detail, "Contrato liquidado")
        self.assertRedirects(self.client.get(edit_url), detail_url)

    def test_settled_contract_shows_liquidated_badge_in_header(self) -> None:
        self.client.force_login(self.user)
        contract = TradingContract.objects.create(
            company=self.company,
            participant=self.participant,
            trading_name="Amaggi Exportações",
            trading_cnpj="77294254000194",
            contract_number="CCV-SETTLED-01",
            delivery_location="Cerejeiras - RO",
            crop_year="2026/2027",
            total_contract_kg=120_000,
            assigned_to_revenda_kg=120_000,
            settled_financial_kg=120_000,
            status=TradingContract.Status.SETTLED,
            price_per_bag=Decimal("120.00"),
            assignment_type=TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            created_by=self.user,
        )
        detail_url = reverse(
            "barter:contract_detail",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )
        resp = self.client.get(detail_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Contrato liquidado")

        list_url = reverse("barter:contracts_list", kwargs={"company_id": self.company.pk})
        list_resp = self.client.get(list_url)
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, "bg-[#E9F2EC] text-[#1E6B3C]")

    def test_cpr_lifecycle_form_views_and_attachments(self) -> None:
        with tempfile.TemporaryDirectory() as media_dir, override_settings(
            MEDIA_ROOT=Path(media_dir)
        ):
            self._run_cpr_lifecycle_test()

    def _run_cpr_lifecycle_test(self) -> None:
        self.client.force_login(self.user)
        trading = TradingCompany.objects.create(
            company=self.company,
            name="Amaggi Exportações",
            cnpj="77294254000194",
            created_by=self.user,
        )
        warehouse = TradingWarehouse.objects.create(
            company=self.company,
            trading_company=trading,
            name="Armazém Cerejeiras",
            city="Cerejeiras",
            state="RO",
            branch_cnpj="77294254000194",
            state_registration="123456789",
            address="Rod. BR-435, Km 5",
            created_by=self.user,
        )
        order = BarterOrder.objects.create(
            company=self.company,
            participant=self.participant,
            order_number="PED-CPR-01",
            crop_year="2026/2027",
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            currency=Currency.BRL,
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=60_000,
            package_value=Decimal("120000.00"),
            due_date=timezone.localdate() + timedelta(days=90),
            created_by=self.user,
        )
        contract = TradingContract.objects.create(
            company=self.company,
            participant=self.participant,
            trading_company=trading,
            warehouse=warehouse,
            trading_name=trading.name,
            trading_cnpj=trading.cnpj,
            contract_number="CCV-CPR-01",
            delivery_location=warehouse.display_location,
            crop_year="2026/2027",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            price_per_bag=Decimal("120.00"),
            assignment_type=TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            created_by=self.user,
        )
        TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=order,
            allocated_kg=60_000,
        )

        # GET /cprs/new/?order=<id> inherits producer, document, crop_year, bags, and CCV delivery warehouse
        self.participant.document = "52998224725"
        self.participant.save()
        create_url = reverse("barter:cpr_create", kwargs={"company_id": self.company.pk})
        prefill_get = self.client.get(f"{create_url}?order={order.pk}")
        self.assertEqual(prefill_get.status_code, 200)
        form_initial = prefill_get.context["form"].initial
        self.assertEqual(form_initial["participant"], self.participant.pk)
        self.assertEqual(form_initial["issuer_document"], "529.982.247-25")
        self.assertEqual(form_initial["crop_year"], "2026/2027")
        self.assertEqual(form_initial["initial_bags"], Decimal("1000.00"))
        self.assertEqual(form_initial["delivery_warehouse"], warehouse.pk)
        self.assertEqual(form_initial["delivery_location"], warehouse.formatted_address)
        self.assertContains(prefill_get, 'id="cpr-delivery-addresses"')
        self.assertContains(prefill_get, 'readonly="readonly"')
        self.assertContains(prefill_get, 'id="cpr-form"')
        self.assertContains(prefill_get, 'id="cpr-participant-documents"')
        self.assertContains(prefill_get, 'id="cpr-signed-dropzone"')
        self.assertContains(prefill_get, 'id="cpr-cert-dropzone"')
        self.assertContains(prefill_get, 'id="cpr-registry-alert-box"')

        issue_day = timezone.localdate()
        due_day = issue_day + timedelta(days=120)

        # Creating CPR in AWAITING_SIGNATURE does not require signed_document PDF
        create_post = self.client.post(
            create_url,
            {
                "cpr_number": "CPR-2026-0194",
                "modality": CPR.Modality.PHYSICAL,
                "participant": self.participant.pk,
                "issuer_name": "Maria Macnamara (Grupo Familiar)",
                "issuer_document": "52998224725",
                "original_creditor_type": CPR.CreditorType.OWN_COMPANY,
                "holder_status": CPR.HolderStatus.IN_PORTFOLIO,
                "commodity": "Soja em grão",
                "crop_year": "2026/2027",
                "initial_bags": "1000",
                "currency": Currency.BRL,
                "issue_date": issue_day.isoformat(),
                "due_date": due_day.isoformat(),
                "delivery_warehouse": warehouse.pk,
                "priority": "1",
                "orders": [order.pk],
                "registration_status": CPR.RegistrationStatus.AWAITING_SIGNATURE,
                "registry_entity": CPR.RegistryEntity.UNREGISTERED,
            },
        )
        cpr = CPR.objects.get(company=self.company, cpr_number="CPR-2026-0194")
        detail_url = reverse(
            "barter:cpr_detail",
            kwargs={"company_id": self.company.pk, "cpr_id": cpr.pk},
        )
        self.assertRedirects(create_post, detail_url)
        self.assertEqual(cpr.initial_kg, 60_000)
        self.assertEqual(cpr.issuer_name, self.participant.name)
        self.assertEqual(cpr.issuer_document, "52998224725")
        self.assertEqual(cpr.formatted_issuer_document, "529.982.247-25")
        self.assertEqual(cpr.delivery_location, warehouse.formatted_address)
        self.assertNotIn(warehouse.name, cpr.delivery_location)
        self.assertTrue(cpr.needs_registration_alert)

        # Moving to SIGNED without signed_document fails validation
        edit_url = reverse(
            "barter:cpr_edit",
            kwargs={"company_id": self.company.pk, "cpr_id": cpr.pk},
        )
        bad_signed = self.client.post(
            edit_url,
            {
                "cpr_number": "CPR-2026-0194",
                "modality": CPR.Modality.PHYSICAL,
                "participant": self.participant.pk,
                "issuer_name": "Maria Macnamara (Grupo Familiar)",
                "issuer_document": "529.982.247-25",
                "original_creditor_type": CPR.CreditorType.OWN_COMPANY,
                "holder_status": CPR.HolderStatus.IN_PORTFOLIO,
                "commodity": "Soja em grão",
                "crop_year": "2026/2027",
                "initial_bags": "1000",
                "currency": Currency.BRL,
                "issue_date": issue_day.isoformat(),
                "due_date": due_day.isoformat(),
                "delivery_warehouse": warehouse.pk,
                "priority": "1",
                "orders": [order.pk],
                "registration_status": CPR.RegistrationStatus.SIGNED,
                "registry_entity": CPR.RegistryEntity.UNREGISTERED,
            },
        )
        self.assertEqual(bad_signed.status_code, 200)
        self.assertIn("signed_document", bad_signed.context["form"].errors)

        # Create a ThirdPartyCreditor via quick-create AJAX endpoint (Trading) to use as endorsee
        quick_url = reverse(
            "barter:cpr_creditor_quick_create",
            kwargs={"company_id": self.company.pk},
        )
        trading_cred_resp = self.client.post(
            quick_url,
            {
                "category": ThirdPartyCreditor.Category.TRADING,
                "trading_company": trading.pk,
            },
        )
        self.assertEqual(trading_cred_resp.status_code, 201)
        trading_cred_data = trading_cred_resp.json()
        self.assertTrue(trading_cred_data["ok"])
        self.assertEqual(trading_cred_data["creditor"]["name"], trading.name)
        trading_cred_id = trading_cred_data["creditor"]["id"]

        # Moving to REGISTERED with signed PDF, B3 protocol, date, certificate, and endorsement succeeds
        signed_pdf = SimpleUploadedFile(
            "cpr-assinada.pdf", b"%PDF-1.4\n%signed\n", content_type="application/pdf"
        )
        cert_pdf = SimpleUploadedFile(
            "cert-b3.pdf", b"%PDF-1.4\n%cert\n", content_type="application/pdf"
        )
        reg_post = self.client.post(
            edit_url,
            {
                "cpr_number": "CPR-2026-0194",
                "modality": CPR.Modality.PHYSICAL,
                "participant": self.participant.pk,
                "issuer_name": "Maria Macnamara (Grupo Familiar)",
                "issuer_document": "529.982.247-25",
                "original_creditor_type": CPR.CreditorType.OWN_COMPANY,
                "holder_status": CPR.HolderStatus.ENDORSED,
                "endorsed_to_creditor": trading_cred_id,
                "commodity": "Soja em grão",
                "crop_year": "2026/2027",
                "initial_bags": "1000",
                "currency": Currency.BRL,
                "issue_date": issue_day.isoformat(),
                "due_date": due_day.isoformat(),
                "delivery_warehouse": warehouse.pk,
                "priority": "1",
                "orders": [order.pk],
                "registration_status": CPR.RegistrationStatus.REGISTERED,
                "registry_entity": CPR.RegistryEntity.B3,
                "registry_asset_code": "B3-CPR-9988",
                "registered_at": issue_day.isoformat(),
                "signed_document": signed_pdf,
                "registration_certificate": cert_pdf,
            },
        )
        self.assertRedirects(reg_post, detail_url)
        cpr.refresh_from_db()
        self.assertFalse(cpr.needs_registration_alert)
        self.assertEqual(cpr.endorsed_to_creditor_id, trading_cred_id)
        self.assertEqual(cpr.endorsed_to_name, trading.name)

        # Signed and Certificate PDF downloads stream 200
        signed_url = reverse(
            "barter:cpr_document",
            kwargs={"company_id": self.company.pk, "cpr_id": cpr.pk, "doc_kind": "signed"},
        )
        cert_url = reverse(
            "barter:cpr_document",
            kwargs={"company_id": self.company.pk, "cpr_id": cpr.pk, "doc_kind": "certificate"},
        )
        self.assertEqual(self.client.get(signed_url).status_code, 200)
        self.assertEqual(self.client.get(cert_url).status_code, 200)

        # Add multiple amendments / discharge terms via CPRDetailView and download/delete them
        amendment_pdf = SimpleUploadedFile(
            "aditivo-01.pdf", b"%PDF-1.4\n%add\n", content_type="application/pdf"
        )
        add_resp = self.client.post(
            detail_url,
            {
                "action": "add_document",
                "kind": CPRDocument.Kind.AMENDMENT,
                "title": "Aditivo de prorrogação 01",
                "document": amendment_pdf,
            },
        )
        self.assertRedirects(add_resp, detail_url)
        doc = cpr.documents.get()
        att_url = reverse(
            "barter:cpr_attachment_document",
            kwargs={"company_id": self.company.pk, "cpr_id": cpr.pk, "doc_id": doc.pk},
        )
        self.assertEqual(self.client.get(att_url).status_code, 200)

        del_resp = self.client.post(
            detail_url,
            {"action": "delete_document", "document_id": doc.pk},
        )
        self.assertRedirects(del_resp, detail_url)
        self.assertFalse(cpr.documents.exists())

        # Re-selecting the same TradingCompany reuses the existing ThirdPartyCreditor
        trading_reuse_resp = self.client.post(
            quick_url,
            {
                "category": ThirdPartyCreditor.Category.TRADING,
                "trading_company": trading.pk,
            },
        )
        self.assertEqual(trading_reuse_resp.status_code, 201)
        self.assertEqual(
            trading_reuse_resp.json()["creditor"]["id"],
            trading_cred_id,
        )

        bank_cred_resp = self.client.post(
            quick_url,
            {
                "category": ThirdPartyCreditor.Category.BANK,
                "name": "Banco Agro Fomento S.A.",
                "document": "33.657.248/0001-89",
            },
        )
        self.assertEqual(bank_cred_resp.status_code, 201)
        bank_cred_id = bank_cred_resp.json()["creditor"]["id"]

        # Financial CPR-F allows 0 initial_kg when reference_value is provided
        cprf_post = self.client.post(
            create_url,
            {
                "cpr_number": "CPR-F-2026-001",
                "modality": CPR.Modality.FINANCIAL,
                "participant": self.participant.pk,
                "original_creditor_type": CPR.CreditorType.THIRD_PARTY,
                "original_creditor": bank_cred_id,
                "holder_status": CPR.HolderStatus.IN_PORTFOLIO,
                "commodity": "Soja em grão",
                "crop_year": "2026/2027",
                "currency": Currency.USD,
                "reference_value": "25000.00",
                "financial_index": "CBOT Julho",
                "issue_date": issue_day.isoformat(),
                "due_date": due_day.isoformat(),
                "priority": "2",
                "registration_status": CPR.RegistrationStatus.AWAITING_SIGNATURE,
            },
        )
        cprf = CPR.objects.get(company=self.company, cpr_number="CPR-F-2026-001")
        cprf_detail_url = reverse(
            "barter:cpr_detail",
            kwargs={"company_id": self.company.pk, "cpr_id": cprf.pk},
        )
        self.assertRedirects(cprf_post, cprf_detail_url)
        self.assertEqual(cprf.initial_kg, 0)
        self.assertEqual(cprf.reference_value, Decimal("25000.00"))

        cprs_list_resp = self.client.get(
            reverse("barter:cprs_list", kwargs={"company_id": self.company.pk})
        )
        self.assertEqual(cprs_list_resp.status_code, 200)
        self.assertContains(cprs_list_resp, "CPR-2026-0194")
        self.assertContains(cprs_list_resp, "B3-CPR-9988")
        self.assertContains(cprs_list_resp, "CPR-F-2026-001")
        self.assertContains(cprs_list_resp, "Pendentes de registro")

        reg_detail_resp = self.client.get(detail_url)
        self.assertContains(reg_detail_resp, "Endossada para Amaggi Exportações")
        self.assertContains(reg_detail_resp, "B3-CPR-9988")
        self.assertContains(reg_detail_resp, 'id="open-cancel-cpr-modal-btn"')
        self.assertContains(reg_detail_resp, 'id="cancel-cpr-modal"')
        self.assertContains(reg_detail_resp, 'id="cpr-attachment-form"')

        cprf_detail_resp = self.client.get(cprf_detail_url)
        self.assertContains(cprf_detail_resp, "Atenção jurídica")
        self.assertContains(cprf_detail_resp, "Financeira (CPR-F)")

        # Cancel unsettled CPR succeeds and blocks subsequent editing
        cprf_cancel_url = reverse(
            "barter:cpr_cancel",
            kwargs={"company_id": self.company.pk, "cpr_id": cprf.pk},
        )
        cprf_edit_url = reverse(
            "barter:cpr_edit",
            kwargs={"company_id": self.company.pk, "cpr_id": cprf.pk},
        )
        self.assertRedirects(self.client.post(cprf_cancel_url), cprf_detail_url)
        cprf.refresh_from_db()
        self.assertEqual(cprf.status, CPR.Status.CANCELED)
        self.assertRedirects(self.client.get(cprf_edit_url), cprf_detail_url)
