"""Tests for barter order views, documents, forms, and lifecycle actions."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from barter.forms import get_crop_year_choices
from barter.models import (
    BarterOrder,
    BarterOrderInvoice,
    Currency,
    TradingContract,
    TradingContractAllocation,
)
from barter.tests.base import BarterViewTestCase


class BarterOrderTests(BarterViewTestCase):
    """Verify order CRUD, document streaming, crop-year choices, and triangular view access."""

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

    def test_crop_year_choices_may_cutoff(self) -> None:
        with patch("barter.forms.timezone.localdate", return_value=date(2027, 4, 30)):
            april_choices = [c[0] for c in get_crop_year_choices()]
        self.assertEqual(april_choices, ["2026/2027", "2027/2028", "2028/2029"])

        with patch("barter.forms.timezone.localdate", return_value=date(2027, 5, 1)):
            may_choices = [c[0] for c in get_crop_year_choices()]
        self.assertEqual(may_choices, ["2027/2028", "2028/2029", "2029/2030"])

    def test_order_document_view_and_link(self) -> None:
        pdf_bytes = b"%PDF-1.4\n%test-order-doc\n"
        order = self.create_order(
            order_number="PED-DOC-01",
            package_description="Pacote com PDF",
            order_document=SimpleUploadedFile(
                "pedido.pdf", pdf_bytes, content_type="application/pdf"
            ),
        )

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

        # Attach multiple NF-es (PDF and XML) via order_detail modal POST and stream/delete them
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
                "notes": "Observacao interna lote alpha",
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
                "notes": "Observacao interna lote beta",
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
        self.assertContains(detail_with_inv, "Valor faturado")
        self.assertNotContains(detail_with_inv, "Liquidado financeiro")
        self.assertEqual(detail_with_inv.context["invoiced_total_value"], Decimal("120000.00"))
        self.assertEqual(detail_with_inv.context["invoiced_pct"], 100)
        self.assertContains(detail_with_inv, 'style="width: 100%"')
        self.assertNotContains(detail_with_inv, "Observacao interna lote alpha")
        self.assertNotContains(detail_with_inv, "Observacao interna lote beta")
        self.assertContains(detail_with_inv, 'id="invoice-modal"')

        # Listagem exibe card de faturado no topo (sem liquidado financeiro) e barras por pedido
        list_resp = self.client.get(
            reverse("barter:orders_list", kwargs={"company_id": self.company.pk})
        )
        self.assertNotContains(list_resp, "Liquidado financeiro")
        self.assertContains(list_resp, "100% faturado")
        self.assertEqual(list_resp.context["kpis"]["invoiced_brl"], Decimal("120000.00"))
        self.assertEqual(list_resp.context["kpis"]["invoiced_pct"], 100)
        self.assertContains(list_resp, "Faturado: R$ 120.000,00")
        self.assertContains(list_resp, "Pago:")
        listed = list_resp.context["orders"][0]
        self.assertEqual(listed.invoiced_value, Decimal("120000.00"))
        self.assertEqual(listed.invoiced_pct, 100)
        self.assertEqual(listed.physical_pct, 0)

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

    def test_order_update_and_cancel_views(self) -> None:
        order = self.create_order(
            order_number="PED-EDIT-01",
            package_description="Descrição inicial",
            locked_kg=30_000,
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
        contract = self.create_contract(
            trading_name="Amaggi",
            contract_number="CCV-LOCK-01",
            delivery_location="Vilhena/RO",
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
