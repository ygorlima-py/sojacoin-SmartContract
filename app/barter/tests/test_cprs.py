"""Tests for CPR lifecycle, registration status rules, creditors/endorsement, and attachments."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from barter.models import (
    CPR,
    CPRDocument,
    Currency,
    ThirdPartyCreditor,
    TradingCompany,
    TradingContract,
    TradingContractAllocation,
    TradingWarehouse,
)
from barter.tests.base import BarterViewTestCase


class CPRLifecycleTests(BarterViewTestCase):
    """Verify CPR prefill, creditor quick-create, registration rules, documents, and cancel."""

    def test_cpr_lifecycle_form_views_and_attachments(self) -> None:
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
        order = self.create_order(
            order_number="PED-CPR-01",
            due_date=timezone.localdate() + timedelta(days=90),
        )
        contract = self.create_contract(
            trading_company=trading,
            warehouse=warehouse,
            trading_name=trading.name,
            trading_cnpj=trading.cnpj,
            contract_number="CCV-CPR-01",
            delivery_location=warehouse.display_location,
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
