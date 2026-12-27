"""Domain workflow and service tests for barter operations, CPR priority, and own-unit sync."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from celery.schedules import crontab
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from barter.models import (
    CPR,
    BarterOrder,
    SettlementCPRAllocation,
    SettlementOrderAllocation,
    TradingContract,
    TradingContractAllocation,
    kg_to_bags,
)
from barter.services import (
    delete_trading_settlement,
    link_receipt_to_barter_order,
    recalculate_overdue_statuses,
    record_trading_delivery,
    record_trading_settlement,
    sync_confirmed_receipt_to_barter,
    update_trading_settlement,
)
from barter.tasks import recalculate_all_companies_overdue_statuses_task
from barter.tests.base import BarterWorkflowTestCase
from companies.models import Company, Unit
from participants.models import Participant
from receipts.models import Receipt, ReceiptDocument, WeighingTicket


class BarterWorkflowTests(BarterWorkflowTestCase):
    """Verify domain invariants and two-stage abatement across direct and triangular barter."""

    def test_own_unit_order_requires_warehouse_and_rejects_cross_company(self) -> None:
        with self.assertRaises(ValidationError):
            self._create_order(delivery_mode=BarterOrder.DeliveryMode.OWN_UNIT, delivery_unit=None)

        branch_only = Unit.objects.create(
            company=self.company,
            name="Filial Comercial",
            code="FIL-01",
            cnpj="11444777000757",
            is_warehouse=False,
        )
        with self.assertRaises(ValidationError):
            self._create_order(
                order_number="PED-BRANCH-ERR",
                delivery_mode=BarterOrder.DeliveryMode.OWN_UNIT,
                delivery_unit=branch_only,
            )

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

    def test_own_unit_offchain_receipt_confirmation_settles_order_and_cpr(self) -> None:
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
            status=Receipt.Status.READY_FOR_BLOCKCHAIN,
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
        self.assertFalse(delivery.financial_settled)

        # Confirm receipt off-chain -> applies physical AND settles order + CPR immediately (no SJC batch).
        receipt.status = Receipt.Status.CONFIRMED
        receipt.save(update_fields=("status", "updated_at"))
        applied = sync_confirmed_receipt_to_barter(receipt)
        self.assertEqual(applied, 1)
        # Idempotent second call does nothing.
        self.assertEqual(sync_confirmed_receipt_to_barter(receipt), 0)

        delivery.refresh_from_db()
        order.refresh_from_db()
        cpr.refresh_from_db()
        self.assertTrue(delivery.physical_applied)
        self.assertTrue(delivery.financial_settled)
        self.assertIsNone(delivery.issuance_batch_id)
        self.assertEqual(order.delivered_physical_kg, 30_000)
        self.assertEqual(order.settled_financial_kg, 30_000)
        self.assertEqual(order.status, BarterOrder.Status.SETTLED)
        self.assertEqual(cpr.settled_kg, 30_000)
        self.assertEqual(cpr.status, CPR.Status.SETTLED)

        # Linking an already confirmed off-chain receipt to a second order settles immediately on link.
        partial_order = self._create_order(
            order_number="PED-OWN-PARTIAL",
            locked_kg=15_000,
            delivery_mode=BarterOrder.DeliveryMode.OWN_UNIT,
            delivery_unit=self.unit,
        )
        confirmed_receipt = Receipt.objects.create(
            company=self.company,
            participant=self.participant,
            unit=self.unit,
            crop_year="2025/2026",
            crop_year_bytes32="0x" + "22" * 32,
            status=Receipt.Status.CONFIRMED,
            created_by=self.user,
        )
        ReceiptDocument.objects.create(
            receipt=confirmed_receipt,
            kind=ReceiptDocument.Kind.WEIGHING_TICKET,
            pdf_file=SimpleUploadedFile(
                "romaneio2.pdf", b"%PDF-1.7\nRomaneio2\n%%EOF\n", content_type="application/pdf"
            ),
            original_filename="romaneio2.pdf",
            uploaded_by=self.user,
        )
        WeighingTicket.objects.create(
            receipt=confirmed_receipt,
            gross_weight_kg=25_000,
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
        immediate_delivery = link_receipt_to_barter_order(
            barter_order=partial_order, receipt=confirmed_receipt
        )
        partial_order.refresh_from_db()
        self.assertTrue(immediate_delivery.physical_applied)
        self.assertTrue(immediate_delivery.financial_settled)
        self.assertEqual(partial_order.status, BarterOrder.Status.SETTLED)
        self.assertEqual(cpr.status, CPR.Status.SETTLED)

    def test_revenda_multi_producer_settlement_isolates_cprs_by_order_and_producer(self) -> None:
        producer_b = Participant.objects.create(
            company=self.company,
            name="Maria Produtora",
            wallet_address="0x" + "44" * 20,
            created_by=self.user,
        )
        today = timezone.localdate()

        # Producer A's order matures first, even though Producer B's CPR has lower priority number (1 < 2).
        order_a = self._create_order(
            order_number="PED-REV-A",
            locked_kg=60_000,
            due_date=today + timedelta(days=10),
        )
        cpr_a = CPR.objects.create(
            company=self.company,
            participant=self.participant,
            cpr_number="CPR-REV-A",
            crop_year="2025/2026",
            initial_kg=60_000,
            due_date=today + timedelta(days=30),
            priority=2,
            created_by=self.user,
        )
        cpr_a.orders.add(order_a)

        order_b = BarterOrder.objects.create(
            company=self.company,
            participant=producer_b,
            order_number="PED-REV-B",
            crop_year="2025/2026",
            package_description="Pacote Producer B",
            package_value=Decimal("80000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=40_000,
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            due_date=today + timedelta(days=20),
            created_by=self.user,
        )
        cpr_b = CPR.objects.create(
            company=self.company,
            participant=producer_b,
            cpr_number="CPR-REV-B",
            crop_year="2025/2026",
            initial_kg=40_000,
            due_date=today + timedelta(days=30),
            priority=1,
            created_by=self.user,
        )
        cpr_b.orders.add(order_b)

        contract = TradingContract.objects.create(
            company=self.company,
            contract_holder=TradingContract.ContractHolder.REVENDA,
            participant=None,
            trading_name="Amaggi Exportações",
            trading_cnpj="77294254000194",
            contract_number="CCV-REV-MULTI",
            delivery_location="Sorriso - MT",
            crop_year="2025/2026",
            total_contract_kg=120_000,
            assigned_to_revenda_kg=120_000,
            price_per_bag=Decimal("120.00"),
            created_by=self.user,
        )
        TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=order_a,
            allocated_kg=60_000,
        )
        TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=order_b,
            allocated_kg=40_000,
        )

        # Partial settlement of 70,000 kg: settles 60,000 kg of A and 10,000 kg of B.
        # Each producer's CPR must be abated strictly up to that producer's settled order delta.
        settlement_1 = record_trading_settlement(
            trading_contract=contract,
            settled_at=today,
            settled_kg=70_000,
            net_received_brl=Decimal("140000.00"),
            created_by=self.user,
        )
        order_a.refresh_from_db()
        order_b.refresh_from_db()
        cpr_a.refresh_from_db()
        cpr_b.refresh_from_db()

        self.assertEqual(order_a.settled_financial_kg, 60_000)
        self.assertEqual(order_a.status, BarterOrder.Status.SETTLED)
        self.assertEqual(cpr_a.settled_kg, 60_000)
        self.assertEqual(cpr_a.status, CPR.Status.SETTLED)

        self.assertEqual(order_b.settled_financial_kg, 10_000)
        self.assertEqual(order_b.status, BarterOrder.Status.PARTIAL_DELIVERY)
        self.assertEqual(cpr_b.settled_kg, 10_000)
        self.assertEqual(cpr_b.status, CPR.Status.PARTIAL)

        self.assertEqual(
            SettlementOrderAllocation.objects.get(
                settlement=settlement_1, barter_order=order_a
            ).settled_kg,
            60_000,
        )
        self.assertEqual(
            SettlementOrderAllocation.objects.get(
                settlement=settlement_1, barter_order=order_b
            ).settled_kg,
            10_000,
        )
        self.assertEqual(
            SettlementCPRAllocation.objects.get(settlement=settlement_1, cpr=cpr_a).settled_kg,
            60_000,
        )
        self.assertEqual(
            SettlementCPRAllocation.objects.get(settlement=settlement_1, cpr=cpr_b).settled_kg,
            10_000,
        )

        # Updating settlement down to 50,000 kg cleanly rolls back B and adjusts A.
        update_trading_settlement(
            settlement=settlement_1,
            settled_at=today,
            settled_kg=50_000,
            net_received_brl=Decimal("100000.00"),
        )
        order_a.refresh_from_db()
        order_b.refresh_from_db()
        cpr_a.refresh_from_db()
        cpr_b.refresh_from_db()
        self.assertEqual(order_a.settled_financial_kg, 50_000)
        self.assertEqual(cpr_a.settled_kg, 50_000)
        self.assertEqual(cpr_a.status, CPR.Status.PARTIAL)
        self.assertEqual(order_b.settled_financial_kg, 0)
        self.assertEqual(order_b.status, BarterOrder.Status.ACTIVE)
        self.assertEqual(cpr_b.settled_kg, 0)
        self.assertEqual(cpr_b.status, CPR.Status.OPEN)

        # Deleting settlement restores everything cleanly.
        delete_trading_settlement(settlement=settlement_1)
        order_a.refresh_from_db()
        cpr_a.refresh_from_db()
        self.assertEqual(order_a.settled_financial_kg, 0)
        self.assertEqual(cpr_a.settled_kg, 0)
        self.assertEqual(cpr_a.status, CPR.Status.OPEN)

    def test_revenda_settlement_shared_cpr_across_two_orders_caps_by_order_deltas(self) -> None:
        today = timezone.localdate()
        order_1 = self._create_order(
            order_number="PED-SH-1",
            locked_kg=30_000,
            due_date=today + timedelta(days=10),
        )
        order_2 = self._create_order(
            order_number="PED-SH-2",
            locked_kg=30_000,
            due_date=today + timedelta(days=20),
        )
        # Third order is covered by the same shared CPR, but is NOT allocated to this contract.
        order_3 = self._create_order(
            order_number="PED-SH-3",
            locked_kg=30_000,
            due_date=today + timedelta(days=30),
        )
        cpr_shared = CPR.objects.create(
            company=self.company,
            participant=self.participant,
            cpr_number="CPR-SHARED-01",
            crop_year="2025/2026",
            initial_kg=90_000,
            due_date=today + timedelta(days=45),
            priority=1,
            created_by=self.user,
        )
        cpr_shared.orders.add(order_1, order_2, order_3)

        # Contract capacity (80,000 kg) exceeds allocated orders (60,000 kg) by 20,000 kg surplus.
        contract = TradingContract.objects.create(
            company=self.company,
            contract_holder=TradingContract.ContractHolder.REVENDA,
            participant=None,
            trading_name="Cargill Agrícola",
            trading_cnpj="60498706000157",
            contract_number="CCV-SHARED-01",
            delivery_location="Sorriso - MT",
            crop_year="2025/2026",
            total_contract_kg=80_000,
            assigned_to_revenda_kg=80_000,
            price_per_bag=Decimal("120.00"),
            created_by=self.user,
        )
        TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=order_1,
            allocated_kg=30_000,
        )
        TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=order_2,
            allocated_kg=30_000,
        )

        # Settling 75,000 kg settles order_1 (30t) + order_2 (30t) = 60t.
        # Unallocated 15t contract surplus must NOT over-abate cpr_shared beyond 60t,
        # and both orders must aggregate into a single SettlementCPRAllocation row.
        settlement = record_trading_settlement(
            trading_contract=contract,
            settled_at=today,
            settled_kg=75_000,
            net_received_brl=Decimal("150000.00"),
            created_by=self.user,
        )
        order_1.refresh_from_db()
        order_2.refresh_from_db()
        order_3.refresh_from_db()
        cpr_shared.refresh_from_db()

        self.assertEqual(order_1.settled_financial_kg, 30_000)
        self.assertEqual(order_2.settled_financial_kg, 30_000)
        self.assertEqual(order_3.settled_financial_kg, 0)
        self.assertEqual(cpr_shared.settled_kg, 60_000)
        self.assertEqual(cpr_shared.outstanding_kg, 30_000)
        self.assertEqual(cpr_shared.status, CPR.Status.PARTIAL)

        cpr_allocs = SettlementCPRAllocation.objects.filter(
            settlement=settlement, cpr=cpr_shared
        )
        self.assertEqual(cpr_allocs.count(), 1)
        self.assertEqual(cpr_allocs.get().settled_kg, 60_000)

    def test_daily_overdue_celery_task_processes_active_companies_and_beat_schedule(self) -> None:
        schedule = settings.CELERY_BEAT_SCHEDULE
        self.assertIn("barter-daily-overdue-recalculation", schedule)
        beat_entry = schedule["barter-daily-overdue-recalculation"]
        self.assertEqual(
            beat_entry["task"],
            "barter.tasks.recalculate_all_companies_overdue_statuses_task",
        )
        self.assertIsInstance(beat_entry["schedule"], crontab)

        today = timezone.localdate()
        past_due = today - timedelta(days=3)
        future_due = today + timedelta(days=3)

        # Active company overdue + future records
        overdue_order = self._create_order(
            order_number="PED-TASK-DUE", locked_kg=30_000, due_date=past_due
        )
        future_order = self._create_order(
            order_number="PED-TASK-FUT", locked_kg=30_000, due_date=future_due
        )
        overdue_cpr = CPR.objects.create(
            company=self.company,
            participant=self.participant,
            cpr_number="CPR-TASK-DUE",
            crop_year="2025/2026",
            initial_kg=30_000,
            due_date=past_due,
            created_by=self.user,
        )
        overdue_cpr.orders.add(overdue_order)

        # Inactive company overdue record must be skipped
        Company.objects.filter(pk=self.other_company.pk).update(active=False)
        inactive_order = BarterOrder.objects.create(
            company=self.other_company,
            participant=self.other_participant,
            order_number="PED-INACTIVE-DUE",
            crop_year="2025/2026",
            package_value=Decimal("60000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=30_000,
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            due_date=past_due,
            created_by=self.user,
        )

        summary = recalculate_all_companies_overdue_statuses_task()
        self.assertEqual(
            summary,
            {
                "companies_processed": 1,
                "orders_defaulted": 1,
                "cprs_overdue": 1,
            },
        )
        overdue_order.refresh_from_db()
        future_order.refresh_from_db()
        overdue_cpr.refresh_from_db()
        inactive_order.refresh_from_db()
        self.assertEqual(overdue_order.status, BarterOrder.Status.DEFAULTED)
        self.assertEqual(future_order.status, BarterOrder.Status.ACTIVE)
        self.assertEqual(overdue_cpr.status, CPR.Status.OVERDUE)
        self.assertEqual(inactive_order.status, BarterOrder.Status.ACTIVE)

        # Explicit as_of_iso moves reference clock forward to mark future_order overdue too
        forward_summary = recalculate_all_companies_overdue_statuses_task(
            as_of_iso=(future_due + timedelta(days=1)).isoformat()
        )
        self.assertEqual(forward_summary["orders_defaulted"], 1)
        future_order.refresh_from_db()
        self.assertEqual(future_order.status, BarterOrder.Status.DEFAULTED)
