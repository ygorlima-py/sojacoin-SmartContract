"""Tests for TradingContract order allocations, HTMX partial swaps, and deletion guards."""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from barter.models import (
    BarterOrder,
    TradingContract,
    TradingContractAllocation,
)
from barter.services import record_trading_delivery
from barter.tests.base import BarterViewTestCase


class TradingContractAllocationTests(BarterViewTestCase):
    """Verify contract allocation bag caps, auto-cap fill, HTMX swaps, and deletion guards."""

    def test_contract_allocation_bags_and_auto_cap(self) -> None:
        order1 = self.create_order(order_number="PED-BAG-01", locked_kg=60_000)
        order2 = self.create_order(order_number="PED-BAG-02", locked_kg=30_000)
        contract = self.create_contract(
            trading_name="Amaggi",
            contract_number="CCV-BAG-01",
            delivery_location="Vilhena/RO",
            total_contract_kg=45_000,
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
        order = self.create_order(order_number="PED-HTMX-01")
        order2 = self.create_order(order_number="PED-HTMX-02")
        contract = self.create_contract(
            trading_name="Amaggi",
            contract_number="CCV-HTMX-01",
            delivery_location="Vilhena/RO",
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
        # Order already allocated to this contract is hidden from select/caps
        self.assertNotIn(str(order.pk), htmx_ok.context["alloc_order_caps"])
        self.assertEqual(
            htmx_ok.context["alloc_order_caps"][str(order2.pk)]["available_kg"],
            45_000,
        )

        # Invalid HTMX allocation exceeding cap re-renders partial card with error
        htmx_err = self.client.post(
            detail_url,
            {
                "action": "allocate_order",
                "barter_order": order2.pk,
                "allocated_bags": "900.00",
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(htmx_err.status_code, 200)
        self.assertTemplateUsed(htmx_err, "barter/_contract_allocations_card.html")
        self.assertNotContains(htmx_err, "<html")
        self.assertTrue(htmx_err.context["alloc_form"].errors)

    def test_contract_allocation_blocks_paid_delivered_and_fully_allocated_orders(self) -> None:
        contract = self.create_contract(
            trading_name="Amaggi",
            contract_number="CCV-GUARD-01",
            delivery_location="Vilhena/RO",
            total_contract_kg=120_000,
        )
        other_contract = self.create_contract(
            trading_name="Cargill",
            contract_number="CCV-GUARD-02",
            delivery_location="Sorriso/MT",
            total_contract_kg=120_000,
        )
        eligible_order = self.create_order(order_number="PED-LIVRE-01")
        already_here = self.create_order(order_number="PED-JA-NO-CCV")
        TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=already_here,
            allocated_kg=30_000,
        )
        fully_allocated = self.create_order(order_number="PED-100-ALOC")
        TradingContractAllocation.objects.create(
            trading_contract=other_contract,
            barter_order=fully_allocated,
            allocated_kg=60_000,
        )
        partial_delivered = self.create_order(
            order_number="PED-ENT-PARCIAL",
            delivered_physical_kg=15_000,
            status=BarterOrder.Status.PARTIAL_DELIVERY,
        )
        partial_settled = self.create_order(
            order_number="PED-LIQ-PARCIAL",
            settled_financial_kg=15_000,
            status=BarterOrder.Status.PARTIAL_DELIVERY,
        )
        settled_order = self.create_order(
            order_number="PED-QUITADO",
            delivered_physical_kg=60_000,
            settled_financial_kg=60_000,
            status=BarterOrder.Status.SETTLED,
        )

        detail_url = reverse(
            "barter:contract_detail",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )
        get_resp = self.client.get(detail_url)
        select_pks = set(
            get_resp.context["alloc_form"].fields["barter_order"].queryset.values_list(
                "pk", flat=True
            )
        )
        self.assertEqual(select_pks, {eligible_order.pk})

        # Model-level guard also rejects direct allocation of delivered/paid orders
        for blocked_order in (partial_delivered, partial_settled, settled_order):
            with self.subTest(order=blocked_order.order_number):
                with self.assertRaises(ValidationError):
                    TradingContractAllocation.objects.create(
                        trading_contract=contract,
                        barter_order=blocked_order,
                        allocated_kg=15_000,
                    )
                post_resp = self.client.post(
                    detail_url,
                    {
                        "action": "allocate_order",
                        "barter_order": blocked_order.pk,
                        "allocated_bags": "250.00",
                    },
                )
                self.assertEqual(post_resp.status_code, 200)
                self.assertTrue(post_resp.context["alloc_form"].errors)
                self.assertFalse(
                    TradingContractAllocation.objects.filter(
                        trading_contract=contract, barter_order=blocked_order
                    ).exists()
                )

    def test_contract_allocation_delete_view(self) -> None:
        order = self.create_order(order_number="PED-DEL-01")
        contract = self.create_contract(
            trading_name="Amaggi",
            contract_number="CCV-DEL-01",
            delivery_location="Vilhena/RO",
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
