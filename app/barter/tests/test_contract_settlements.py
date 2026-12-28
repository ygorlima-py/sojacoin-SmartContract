"""Tests for TradingContract financial settlements, proof uploads, and HTMX modals."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from barter.models import (
    CPR,
    BarterOrder,
    TradingContract,
    TradingContractAllocation,
    TradingSettlement,
)
from barter.tests.base import BarterViewTestCase


class TradingContractSettlementTests(BarterViewTestCase):
    """Verify settlement modals, bag inputs, proof uploads, HTMX edit/delete, and CPR rollback."""

    def test_contract_settlement_modal_bags_and_drag_and_drop_proof(self) -> None:
        order = self.create_order(
            order_number="PED-SET-01",
            due_date=timezone.localdate() + timedelta(days=30),
        )
        contract = self.create_contract(contract_number="CCV-SET-01")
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
        order = self.create_order(
            order_number="PED-SET-MODAL-01",
            due_date=timezone.localdate() + timedelta(days=30),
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

        contract = self.create_contract(contract_number="CCV-SET-MODAL-01")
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
        self.assertContains(page_resp, "data-settlement-row")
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
