"""Tests for TradingContract physical delivery modals, HTMX edit/delete, and balance sync."""

from __future__ import annotations

from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from barter.models import (
    BarterOrder,
    TradingContract,
    TradingContractAllocation,
    TradingDelivery,
)
from barter.tests.base import BarterViewTestCase


class TradingContractDeliveryTests(BarterViewTestCase):
    """Verify contract delivery modals, drag-and-drop proofs, HTMX edit/delete, and sync."""

    def test_contract_delivery_modal_and_drag_and_drop_upload(self) -> None:
        contract = self.create_contract(contract_number="CCV-MODAL-01")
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
        order = self.create_order(
            order_number="PED-EDIT-DEL-01",
            due_date=timezone.localdate() + timedelta(days=30),
        )
        contract = self.create_contract(contract_number="CCV-EDIT-DEL-01")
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
        order = self.create_order(
            order_number="PED-DEL-01",
            due_date=timezone.localdate() + timedelta(days=30),
        )
        contract = self.create_contract(contract_number="CCV-DEL-01")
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
