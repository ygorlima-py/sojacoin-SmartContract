"""Tests for barter order NF-e attachments, XML parsing, and OCR extraction."""

from __future__ import annotations

from datetime import date
import json
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from kombu.exceptions import KombuError

from barter.models import BarterOrder, BarterOrderInvoice
from barter.services.invoices import parse_nfe_xml
from barter.tests.base import BarterViewTestCase
from integrations.ocr import BarterOrderInvoiceOCRResult
from integrations.tasks import extract_document_ocr_task


class BarterOrderInvoiceTests(BarterViewTestCase):
    """Verify NF-e XML/OCR extraction, document security headers, and canceled-order locks."""

    def test_order_invoice_extract_xml_pdf_and_image_ocr(self) -> None:
        order = self.create_order(order_number="PED-OCR-01")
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
                    b"<!DOCTYPE foo><NFe/>",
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
        order = self.create_order(order_number="PED-INV-LOCK-01", locked_kg=30_000)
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

        too_long_notes = self.client.post(
            detail_url,
            {
                "action": "add_invoice",
                "invoice_number": "20006",
                "issued_at": today_str,
                "notes": "x" * 301,
            },
        )
        self.assertEqual(too_long_notes.status_code, 200)
        self.assertIn("notes", too_long_notes.context["invoice_form"].errors)

        # Partial physical delivery without settlement still allows adding AND deleting invoices
        order.delivered_physical_kg = 15_000
        order.status = BarterOrder.Status.PARTIAL_DELIVERY
        order.save(update_fields=["delivered_physical_kg", "status", "updated_at"])
        partial_resp = self.client.get(detail_url)
        self.assertContains(partial_resp, 'id="invoice-modal"')
        self.assertContains(partial_resp, "Remover")

        # Full physical delivery blocks deletion while still allowing adding late NF-es
        order.delivered_physical_kg = 30_000
        order.save(update_fields=["delivered_physical_kg", "updated_at"])
        full_phys_resp = self.client.get(detail_url)
        self.assertContains(full_phys_resp, 'id="invoice-modal"')
        self.assertContains(full_phys_resp, "Bloqueada")
        self.assertNotContains(full_phys_resp, 'value="delete_invoice"')

        del_after_phys = self.client.post(
            detail_url,
            {"action": "delete_invoice", "invoice_id": pdf_inv.pk},
        )
        self.assertRedirects(del_after_phys, detail_url)
        self.assertEqual(order.invoices.count(), 2)

        add_after_phys = self.client.post(
            detail_url,
            {
                "action": "add_invoice",
                "invoice_number": "20007",
                "issued_at": today_str,
            },
        )
        self.assertRedirects(add_after_phys, detail_url)
        self.assertEqual(order.invoices.count(), 3)

        # Any financial settlement blocks deletion even if physical delivery is partial
        order.delivered_physical_kg = 15_000
        order.settled_financial_kg = 15_000
        order.save(update_fields=["delivered_physical_kg", "settled_financial_kg", "updated_at"])
        del_after_partial_settle = self.client.post(
            detail_url,
            {"action": "delete_invoice", "invoice_id": pdf_inv.pk},
        )
        self.assertRedirects(del_after_partial_settle, detail_url)
        self.assertEqual(order.invoices.count(), 3)

        # Settled order blocks both adding and deleting invoices
        order.delivered_physical_kg = 30_000
        order.settled_financial_kg = 30_000
        order.status = BarterOrder.Status.SETTLED
        order.save(
            update_fields=[
                "delivered_physical_kg",
                "settled_financial_kg",
                "status",
                "updated_at",
            ]
        )
        self.assertNotContains(self.client.get(detail_url), 'id="invoice-modal"')
        add_settled = self.client.post(
            detail_url,
            {
                "action": "add_invoice",
                "invoice_number": "20008",
                "issued_at": today_str,
            },
        )
        self.assertRedirects(add_settled, detail_url)
        del_settled = self.client.post(
            detail_url,
            {"action": "delete_invoice", "invoice_id": pdf_inv.pk},
        )
        self.assertRedirects(del_settled, detail_url)
        self.assertEqual(order.invoices.count(), 3)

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
        self.assertEqual(order.invoices.count(), 3)

    def test_order_invoice_extract_edge_cases_and_error_responses(self) -> None:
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

        order = self.create_order(order_number="PED-OCR-ERR-01", locked_kg=30_000)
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

    @override_settings(
        OCR_ASYNC_QUEUE_ENABLED=True,
        OCR_CELERY_QUEUE="ocr",
        OCR_TEMP_STORAGE_PREFIX="tmp_ocr",
        OPENROUTER_API_KEY="test-key",
        OPENROUTER_OCR_MODEL="test/ocr-model",
    )
    def test_order_invoice_extract_async_queue_and_status_polling(self) -> None:
        cache.clear()
        self.addCleanup(cache.clear)
        order = self.create_order(order_number="PED-OCR-ASYNC-01")
        extract_url = reverse(
            "barter:order_invoice_extract",
            kwargs={"company_id": self.company.pk, "order_id": order.pk},
        )
        nfe_key = "51261200000000000100550010000543211000543219"

        # 1. XML remains instant (HTTP 200) even when async queue is active
        xml_bytes = (
            f'<nfeProc><NFe><infNFe Id="NFe{nfe_key}">'
            f"<ide><nNF>54321</nNF><dhEmi>2026-12-23T09:00:00-03:00</dhEmi></ide>"
            f"<total><ICMSTot><vNF>42100.00</vNF></ICMSTot></total>"
            f"</infNFe></NFe></nfeProc>"
        ).encode("utf-8")
        xml_resp = self.client.post(
            extract_url,
            {"document": SimpleUploadedFile("nota.xml", xml_bytes, content_type="application/xml")},
        )
        self.assertEqual(xml_resp.status_code, 200)
        self.assertEqual(xml_resp.json()["invoice_number"], "54321")

        # 2. Invalid/spoofed PNG fails fast with 400 before queueing
        bad_png = self.client.post(
            extract_url,
            {"document": SimpleUploadedFile("fake.png", b"not-a-png", content_type="image/png")},
        )
        self.assertEqual(bad_png.status_code, 400)

        # 3. Unconfigured OpenRouter returns 503 immediately without queueing
        png_bytes = b"\x89PNG\r\n\x1a\nfake-png"
        with override_settings(OPENROUTER_API_KEY="", OPENROUTER_OCR_MODEL=""):
            unconf_resp = self.client.post(
                extract_url,
                {"document": SimpleUploadedFile("danfe.png", png_bytes, content_type="image/png")},
            )
        self.assertEqual(unconf_resp.status_code, 503)

        # 4. Valid PDF enqueues onto `ocr` queue via Claim-Check and returns 202 + status_url
        pdf_bytes = b"%PDF-1.4\n%async-pdf\n%%EOF"
        dispatched: dict[str, object] = {}

        def _capture_apply_async(*, kwargs, task_id, queue):
            dispatched["kwargs"] = kwargs
            dispatched["task_id"] = task_id
            dispatched["queue"] = queue

        with patch(
            "integrations.tasks.extract_document_ocr_task.apply_async",
            side_effect=_capture_apply_async,
        ):
            queued_resp = self.client.post(
                extract_url,
                {"document": SimpleUploadedFile("danfe.pdf", pdf_bytes, content_type="application/pdf")},
            )

        self.assertEqual(queued_resp.status_code, 202)
        queued_json = queued_resp.json()
        self.assertEqual(queued_json["status"], "pending")
        self.assertEqual(queued_json["task_id"], dispatched["task_id"])
        self.assertEqual(dispatched["queue"], "ocr")
        storage_key = dispatched["kwargs"]["storage_key"]
        self.assertTrue(default_storage.exists(storage_key))

        # 5. Simulate polling pending -> worker completion -> completed JSON
        fake_async = MagicMock()
        fake_async.state = "PENDING"
        with patch("integrations.views.AsyncResult", return_value=fake_async):
            poll_pending = self.client.get(queued_json["status_url"])
        self.assertEqual(poll_pending.status_code, 200)
        self.assertEqual(poll_pending.json()["status"], "pending")

        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.chat.send.return_value = type(
            "Resp",
            (),
            {
                "choices": [
                    type(
                        "Choice",
                        (),
                        {
                            "finish_reason": "stop",
                            "message": type(
                                "Msg",
                                (),
                                {
                                    "content": json.dumps(
                                        {
                                            "invoice_number": "88990",
                                            "issued_at": "2026-12-23",
                                            "invoice_value": 64200.0,
                                            "access_key": nfe_key,
                                        }
                                    )
                                },
                            )(),
                        },
                    )()
                ]
            },
        )()
        with patch("integrations.ocr.OpenRouter", return_value=mock_client):
            worker_output = extract_document_ocr_task(**dispatched["kwargs"])
        self.assertTrue(worker_output["ok"])
        self.assertFalse(default_storage.exists(storage_key))

        fake_async.state = "SUCCESS"
        fake_async.result = worker_output
        with patch("integrations.views.AsyncResult", return_value=fake_async):
            poll_done = self.client.get(queued_json["status_url"])
        self.assertEqual(poll_done.status_code, 200)
        self.assertEqual(
            poll_done.json(),
            {
                "status": "completed",
                "task_id": queued_json["task_id"],
                "data": {
                    "invoice_number": "88990",
                    "issued_at": "2026-12-23",
                    "invoice_value": 64200.0,
                    "access_key": nfe_key,
                },
            },
        )

        # 6. Broker outage returns 502 and leaves no orphaned temp files
        with patch(
            "integrations.tasks.extract_document_ocr_task.apply_async",
            side_effect=KombuError("broker unreachable"),
        ):
            broker_err = self.client.post(
                extract_url,
                {"document": SimpleUploadedFile("danfe.png", png_bytes, content_type="image/png")},
            )
        self.assertEqual(broker_err.status_code, 502)
        try:
            _dirs, remaining = default_storage.listdir("tmp_ocr")
        except FileNotFoundError:
            remaining = []
        self.assertEqual(remaining, [])
