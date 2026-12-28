"""Tests for the reusable OpenRouter OCR integration."""

import base64
from datetime import timedelta
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from kombu.exceptions import KombuError
from pydantic import ValidationError

from companies.models import Company, CompanyMembership
from integrations.ocr import (
    BarterOrderInvoiceOCRResult,
    OCRDocumentType,
    TaxInvoiceOCRResult,
    WeighingTicketOCRResult,
    extract_document_fields,
    extract_document_fields_from_image,
    get_ocr_result_model,
)
from integrations.ocr_queue import (
    OCRExtractionJob,
    OCRMediaKind,
    OCRQueueError,
    cleanup_stale_ocr_temp_files,
    enqueue_ocr_extraction,
    get_ocr_task_owner,
    is_safe_ocr_temp_storage_key,
)
from integrations.tasks import (
    cleanup_stale_ocr_temp_files_task,
    extract_document_ocr_task,
)


PDF_BYTES = b"%PDF-1.7\nminimal test document\n%%EOF"
PDF_BASE64 = base64.b64encode(PDF_BYTES).decode("ascii")
INVOICE_ACCESS_KEY = "0" * 43 + "1"


def _response(content, finish_reason="stop", choices=1):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason=finish_reason,
                message=SimpleNamespace(content=content),
            )
            for _ in range(choices)
        ]
    )


def _mock_openrouter(response):
    client = MagicMock()
    client.__enter__.return_value = client
    client.chat.send.return_value = response
    return client


def _weighing_ticket_data():
    return {
        "gross_weight_kg": 32500,
        "tare_weight_kg": 9000,
        "weighed_at": "2025-05-01T10:30:00",
        "moisture_percent": 13.5,
        "moisture_deduction_kg": 700,
        "impurities_percent": 1.2,
        "impurities_deduction_kg": 100,
        "damaged_grain_percent": 2.0,
        "damaged_grain_deduction_kg": 200,
        "other_deductions_kg": 0,
    }


@override_settings(
    OPENROUTER_API_KEY="test-api-key",
    OPENROUTER_OCR_MODEL="test/ocr-model",
)
class OCRRequestTests(SimpleTestCase):
    def test_extracts_weighing_ticket_and_sends_its_schema(self):
        response = _response(json.dumps(_weighing_ticket_data()))
        client = _mock_openrouter(response)

        with patch("integrations.ocr.OpenRouter", return_value=client) as sdk:
            result = extract_document_fields(
                PDF_BASE64,
                OCRDocumentType.WEIGHING_TICKET,
            )

        self.assertIsInstance(result, WeighingTicketOCRResult)
        self.assertEqual(result.gross_weight_kg, 32500)
        self.assertEqual(result.tare_weight_kg, 9000)
        self.assertEqual(result.moisture_percent, 13.5)
        self.assertEqual(result.weighed_at.isoformat(), "2025-05-01T10:30:00")
        sdk.assert_called_once_with(api_key="test-api-key")
        client.__exit__.assert_called_once()

        request = client.chat.send.call_args.kwargs
        self.assertEqual(request["model"], "test/ocr-model")
        self.assertEqual(request["provider"], {"require_parameters": True})
        self.assertEqual(
            request["response_format"]["json_schema"]["schema_"],
            WeighingTicketOCRResult.model_json_schema(),
        )
        self.assertTrue(request["response_format"]["json_schema"]["strict"])
        file_part = request["messages"][1]["content"][0]
        self.assertEqual(file_part["type"], "file")
        self.assertEqual(
            file_part["file"]["file_data"],
            f"data:application/pdf;base64,{PDF_BASE64}",
        )

    def test_extracts_invoice_from_a_pdf_data_url_and_preserves_leading_zeroes(self):
        invoice_data = {"invoice_access_key": INVOICE_ACCESS_KEY}
        client = _mock_openrouter(_response(json.dumps(invoice_data)))
        pdf_data_url = f"data:application/pdf;base64,{PDF_BASE64}"

        with patch("integrations.ocr.OpenRouter", return_value=client):
            result = extract_document_fields(
                pdf_data_url,
                OCRDocumentType.TAX_INVOICE,
            )

        self.assertIsInstance(result, TaxInvoiceOCRResult)
        self.assertEqual(result.invoice_access_key, INVOICE_ACCESS_KEY)
        request = client.chat.send.call_args.kwargs
        self.assertEqual(
            request["response_format"]["json_schema"]["schema_"],
            TaxInvoiceOCRResult.model_json_schema(),
        )
        self.assertEqual(
            request["messages"][1]["content"][0]["file"]["file_data"],
            pdf_data_url,
        )
        client.__exit__.assert_called_once()

    def test_accepts_null_for_values_that_are_missing_or_illegible(self):
        null_ticket = {field: None for field in _weighing_ticket_data()}
        client = _mock_openrouter(_response(json.dumps(null_ticket)))

        with patch("integrations.ocr.OpenRouter", return_value=client):
            result = extract_document_fields(PDF_BASE64, "weighing_ticket")

        self.assertIsInstance(result, WeighingTicketOCRResult)
        self.assertTrue(
            all(value is None for value in result.model_dump().values())
        )

    def test_rejects_invalid_pdf_input_without_calling_openrouter(self):
        incomplete_pdf = base64.b64encode(b"%PDF-1.7\ntruncated").decode("ascii")
        non_pdf = base64.b64encode(b"plain text").decode("ascii")
        invalid_inputs = (
            "",
            "   ",
            "not-base64!",
            non_pdf,
            incomplete_pdf,
            "data:image/png;base64," + PDF_BASE64,
            None,
        )

        with patch("integrations.ocr.OpenRouter") as sdk:
            for file_base64 in invalid_inputs:
                with self.subTest(file_base64=file_base64):
                    with self.assertRaises(ValueError):
                        extract_document_fields(file_base64, "weighing_ticket")

        sdk.assert_not_called()

    def test_rejects_unknown_document_type_without_calling_openrouter(self):
        with patch("integrations.ocr.OpenRouter") as sdk:
            with self.assertRaises(ValueError):
                extract_document_fields(PDF_BASE64, "unknown")

        sdk.assert_not_called()
        self.assertIs(
            get_ocr_result_model("weighing_ticket"),
            WeighingTicketOCRResult,
        )
        self.assertIs(
            get_ocr_result_model("tax_invoice"),
            TaxInvoiceOCRResult,
        )

    def test_requires_api_key_and_model_without_calling_openrouter(self):
        missing_configurations = (
            {"OPENROUTER_API_KEY": "", "OPENROUTER_OCR_MODEL": "test/model"},
            {"OPENROUTER_API_KEY": "test-api-key", "OPENROUTER_OCR_MODEL": ""},
        )

        with patch("integrations.ocr.OpenRouter") as sdk:
            for configuration in missing_configurations:
                with self.subTest(configuration=configuration):
                    with override_settings(**configuration):
                        with self.assertRaises(ImproperlyConfigured):
                            extract_document_fields(PDF_BASE64, "weighing_ticket")

        sdk.assert_not_called()

    def test_rejects_incomplete_openrouter_responses(self):
        invalid_responses = (
            SimpleNamespace(choices=[]),
            _response("{}", finish_reason="length"),
            _response("{}", finish_reason="content_filter"),
            _response(None),
            _response(""),
        )

        for response in invalid_responses:
            with self.subTest(response=response):
                client = _mock_openrouter(response)
                with patch("integrations.ocr.OpenRouter", return_value=client):
                    with self.assertRaises(RuntimeError):
                        extract_document_fields(PDF_BASE64, "tax_invoice")
                client.__exit__.assert_called_once()

    def test_rejects_invalid_json_and_schema_mismatches(self):
        invalid_outputs = (
            "not json",
            json.dumps({"invoice_access_key": "1" * 43}),
            json.dumps({"invoice_access_key": INVOICE_ACCESS_KEY, "extra": "value"}),
            json.dumps({}),
        )

        for output in invalid_outputs:
            with self.subTest(output=output):
                client = _mock_openrouter(_response(output))
                with patch("integrations.ocr.OpenRouter", return_value=client):
                    with self.assertRaises(ValidationError):
                        extract_document_fields(PDF_BASE64, "tax_invoice")

    def test_propagates_sdk_errors_and_closes_the_client(self):
        client = _mock_openrouter(_response("{}"))
        client.chat.send.side_effect = OSError("connection failed")

        with patch("integrations.ocr.OpenRouter", return_value=client):
            with self.assertRaises(OSError):
                extract_document_fields(PDF_BASE64, "tax_invoice")

        client.__exit__.assert_called_once()


class OCRSchemaBoundaryTests(SimpleTestCase):
    def test_accepts_percentage_boundaries_and_zero_deductions(self):
        ticket = _weighing_ticket_data()
        ticket.update(
            gross_weight_kg=0,
            tare_weight_kg=0,
            moisture_percent=0,
            moisture_deduction_kg=0,
            impurities_percent=100,
            impurities_deduction_kg=0,
            damaged_grain_percent=100,
            damaged_grain_deduction_kg=0,
            other_deductions_kg=0,
        )

        result = WeighingTicketOCRResult.model_validate(ticket)

        self.assertEqual(result.moisture_percent, 0)
        self.assertEqual(result.impurities_percent, 100)
        self.assertEqual(result.damaged_grain_percent, 100)

    def test_rejects_negative_weights_deductions_and_out_of_range_percentages(self):
        invalid_values = (
            ("gross_weight_kg", -1),
            ("tare_weight_kg", -1),
            ("moisture_percent", -0.1),
            ("moisture_percent", 100.1),
            ("moisture_deduction_kg", -1),
            ("impurities_percent", -0.1),
            ("impurities_percent", 100.1),
            ("impurities_deduction_kg", -1),
            ("damaged_grain_percent", -0.1),
            ("damaged_grain_percent", 100.1),
            ("damaged_grain_deduction_kg", -1),
            ("other_deductions_kg", -1),
        )

        for field, value in invalid_values:
            with self.subTest(field=field, value=value):
                ticket = _weighing_ticket_data()
                ticket[field] = value
                with self.assertRaises(ValidationError):
                    WeighingTicketOCRResult.model_validate(ticket)

    def test_invoice_access_key_accepts_null_and_requires_44_digits(self):
        self.assertIsNone(
            TaxInvoiceOCRResult.model_validate(
                {"invoice_access_key": None}
            ).invoice_access_key
        )

        invalid_keys = ("1" * 43, "1" * 45, "1" * 43 + "A")
        for access_key in invalid_keys:
            with self.subTest(access_key=access_key):
                with self.assertRaises(ValidationError):
                    TaxInvoiceOCRResult.model_validate(
                        {"invoice_access_key": access_key}
                    )

    def test_result_schemas_require_all_fields_and_reject_extra_fields(self):
        ticket = _weighing_ticket_data()
        ticket.pop("gross_weight_kg")
        with self.assertRaises(ValidationError):
            WeighingTicketOCRResult.model_validate(ticket)

        invoice = {"invoice_access_key": INVOICE_ACCESS_KEY, "extra": "value"}
        with self.assertRaises(ValidationError):
            TaxInvoiceOCRResult.model_validate(invoice)


@override_settings(
    OPENROUTER_API_KEY="test-api-key",
    OPENROUTER_OCR_MODEL="test/ocr-model",
)
class BarterOrderInvoiceOCRTests(SimpleTestCase):
    PNG_BYTES = b"\x89PNG\r\n\x1a\nminimal-png"
    JPEG_BYTES = b"\xff\xd8\xff\xe0minimal-jpg"
    WEBP_BYTES = b"RIFF\x00\x00\x00\x00WEBP"

    def test_extracts_barter_invoice_from_pdf(self):
        payload = {
            "invoice_number": "98765",
            "issued_at": "2026-12-23",
            "invoice_value": 85000.0,
            "access_key": INVOICE_ACCESS_KEY,
        }
        client = _mock_openrouter(_response(json.dumps(payload)))
        with patch("integrations.ocr.OpenRouter", return_value=client):
            result = extract_document_fields(
                PDF_BASE64,
                OCRDocumentType.BARTER_ORDER_INVOICE,
            )
        self.assertIsInstance(result, BarterOrderInvoiceOCRResult)
        self.assertEqual(result.invoice_number, "98765")
        self.assertEqual(result.issued_at.isoformat(), "2026-12-23")
        self.assertEqual(result.invoice_value, 85000.0)
        self.assertEqual(result.access_key, INVOICE_ACCESS_KEY)

    def test_extracts_barter_invoice_from_png_and_jpeg_images(self):
        payload = {
            "invoice_number": "12345",
            "issued_at": "2026-12-23",
            "invoice_value": 125000.50,
            "access_key": INVOICE_ACCESS_KEY,
        }
        for label, raw_bytes, expected_mime in (
            ("png", self.PNG_BYTES, "image/png"),
            ("jpeg", self.JPEG_BYTES, "image/jpeg"),
            ("webp", self.WEBP_BYTES, "image/webp"),
        ):
            with self.subTest(image=label):
                encoded = base64.b64encode(raw_bytes).decode("ascii")
                client = _mock_openrouter(_response(json.dumps(payload)))
                with patch("integrations.ocr.OpenRouter", return_value=client):
                    result = extract_document_fields_from_image(
                        encoded,
                        OCRDocumentType.BARTER_ORDER_INVOICE,
                    )
                self.assertIsInstance(result, BarterOrderInvoiceOCRResult)
                self.assertEqual(result.invoice_number, "12345")
                self.assertEqual(result.issued_at.isoformat(), "2026-12-23")
                self.assertEqual(result.invoice_value, 125000.50)
                self.assertEqual(result.access_key, INVOICE_ACCESS_KEY)

                req = client.chat.send.call_args.kwargs
                image_part = req["messages"][1]["content"][0]
                self.assertEqual(image_part["type"], "image_url")
                self.assertTrue(
                    image_part["image_url"]["url"].startswith(f"data:{expected_mime};base64,")
                )

    def test_rejects_non_image_bytes_without_calling_openrouter(self):
        fake_b64 = base64.b64encode(b"plain text").decode("ascii")
        with patch("integrations.ocr.OpenRouter") as sdk:
            for invalid in ("", "not-base64!", fake_b64, "data:application/pdf;base64," + PDF_BASE64):
                with self.subTest(invalid=invalid):
                    with self.assertRaises(ValueError):
                        extract_document_fields_from_image(
                            invalid, OCRDocumentType.BARTER_ORDER_INVOICE
                        )
        sdk.assert_not_called()

    def test_barter_invoice_schema_validation(self):
        self.assertIs(
            get_ocr_result_model(OCRDocumentType.BARTER_ORDER_INVOICE),
            BarterOrderInvoiceOCRResult,
        )
        with self.assertRaises(ValidationError):
            BarterOrderInvoiceOCRResult.model_validate(
                {
                    "invoice_number": "1",
                    "issued_at": "2026-12-23",
                    "invoice_value": 0,
                    "access_key": None,
                }
            )
        with self.assertRaises(ValidationError):
            BarterOrderInvoiceOCRResult.model_validate(
                {
                    "invoice_number": "1",
                    "issued_at": "2026-12-23",
                    "invoice_value": 100.0,
                    "access_key": "123",
                }
            )


@override_settings(
    OPENROUTER_API_KEY="test-api-key",
    OPENROUTER_OCR_MODEL="test/ocr-model",
    OCR_CELERY_QUEUE="ocr",
    OCR_TEMP_STORAGE_PREFIX="tmp_ocr",
)
class OCRQueueTests(TestCase):
    """Edge-case tests for portable Claim-Check OCR queue and Celery worker tasks."""

    PNG_BYTES = b"\x89PNG\r\n\x1a\nminimal-png"

    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.media_dir = tempfile.TemporaryDirectory()
        self.media_override = override_settings(MEDIA_ROOT=Path(self.media_dir.name))
        self.media_override.enable()
        self.addCleanup(self.media_dir.cleanup)
        self.addCleanup(self.media_override.disable)
        self.addCleanup(cache.clear)

    def test_enqueue_ocr_extraction_claim_check_and_task_execution(self) -> None:
        captured: dict[str, object] = {}

        def _fake_apply_async(*, kwargs, task_id, queue):
            captured["kwargs"] = kwargs
            captured["task_id"] = task_id
            captured["queue"] = queue

        with patch(
            "integrations.tasks.extract_document_ocr_task.apply_async",
            side_effect=_fake_apply_async,
        ):
            job = enqueue_ocr_extraction(
                self.PNG_BYTES,
                extension=".PNG",
                document_type=OCRDocumentType.BARTER_ORDER_INVOICE,
                media_kind=OCRMediaKind.IMAGE,
                user_id=7,
                company_id=3,
            )

        self.assertIsInstance(job, OCRExtractionJob)
        self.assertEqual(job.task_id, captured["task_id"])
        self.assertEqual(captured["queue"], "ocr")
        self.assertEqual(
            job.status_url,
            reverse("integrations:ocr_task_status", kwargs={"task_id": job.task_id}),
        )

        task_kwargs = captured["kwargs"]
        storage_key = task_kwargs["storage_key"]
        self.assertTrue(storage_key.startswith("tmp_ocr/"))
        self.assertTrue(storage_key.endswith(".png"))
        self.assertTrue(default_storage.exists(storage_key))
        self.assertEqual(
            get_ocr_task_owner(job.task_id),
            {
                "user_id": 7,
                "company_id": 3,
                "document_type": str(OCRDocumentType.BARTER_ORDER_INVOICE),
            },
        )

        payload = {
            "invoice_number": "44556",
            "issued_at": "2026-12-23",
            "invoice_value": 12000.5,
            "access_key": INVOICE_ACCESS_KEY,
        }
        client = _mock_openrouter(_response(json.dumps(payload)))
        with patch("integrations.ocr.OpenRouter", return_value=client):
            task_result = extract_document_ocr_task(**task_kwargs)

        self.assertEqual(
            task_result,
            {
                "ok": True,
                "data": payload,
            },
        )
        self.assertFalse(default_storage.exists(storage_key))

    def test_enqueue_cleans_up_temp_file_and_cache_when_broker_fails(self) -> None:
        with patch(
            "integrations.tasks.extract_document_ocr_task.apply_async",
            side_effect=KombuError("redis unavailable"),
        ):
            with self.assertRaises(OCRQueueError):
                enqueue_ocr_extraction(
                    PDF_BYTES,
                    extension=".pdf",
                    document_type=OCRDocumentType.BARTER_ORDER_INVOICE,
                    media_kind=OCRMediaKind.PDF,
                    user_id=1,
                )

        # No orphaned temp files may remain after broker dispatch error
        try:
            _dirs, files = default_storage.listdir("tmp_ocr")
        except FileNotFoundError:
            files = []
        self.assertEqual(files, [])

    def test_enqueue_fails_fast_on_unconfigured_or_invalid_payloads(self) -> None:
        with override_settings(OPENROUTER_API_KEY="", OPENROUTER_OCR_MODEL=""):
            with self.assertRaises(ImproperlyConfigured):
                enqueue_ocr_extraction(
                    PDF_BYTES,
                    extension=".pdf",
                    document_type=OCRDocumentType.BARTER_ORDER_INVOICE,
                    media_kind=OCRMediaKind.PDF,
                    user_id=1,
                )

        for bad_bytes, kind in (
            (b"", OCRMediaKind.PDF),
            (b"%PDF-1.4 truncated without EOF", OCRMediaKind.PDF),
            (b"plain text", OCRMediaKind.IMAGE),
        ):
            with self.subTest(bad_bytes=bad_bytes, kind=kind):
                with self.assertRaises(ValueError):
                    enqueue_ocr_extraction(
                        bad_bytes,
                        extension=".pdf" if kind == OCRMediaKind.PDF else ".png",
                        document_type=OCRDocumentType.BARTER_ORDER_INVOICE,
                        media_kind=kind,
                        user_id=1,
                    )

        with self.assertRaises(ValueError):
            enqueue_ocr_extraction(
                PDF_BYTES,
                extension=".pdf",
                document_type="unknown_doc",
                media_kind=OCRMediaKind.PDF,
                user_id=1,
            )

    def test_task_rejects_traversal_keys_missing_files_and_deletes_temp_on_error(self) -> None:
        for bad_key in (
            "",
            "../secret.pdf",
            "/etc/passwd",
            "other_dir/file.pdf",
            "tmp_ocr/nested/file.pdf",
            "tmp_ocr/..hidden.pdf",
            "tmp_ocr\\win.pdf",
        ):
            with self.subTest(bad_key=bad_key):
                self.assertFalse(is_safe_ocr_temp_storage_key(bad_key))
                res = extract_document_ocr_task(
                    storage_key=bad_key,
                    document_type=OCRDocumentType.BARTER_ORDER_INVOICE,
                    media_kind=OCRMediaKind.PDF,
                )
                self.assertEqual(res["ok"], False)
                self.assertEqual(res["status_code"], 400)

        missing_res = extract_document_ocr_task(
            storage_key="tmp_ocr/doesnotexist.pdf",
            document_type=OCRDocumentType.BARTER_ORDER_INVOICE,
            media_kind=OCRMediaKind.PDF,
        )
        self.assertEqual(missing_res["ok"], False)
        self.assertEqual(missing_res["status_code"], 400)

        saved = default_storage.save("tmp_ocr/failcase.png", ContentFile(self.PNG_BYTES))
        with patch(
            "integrations.ocr_queue.extract_document_fields_from_image",
            side_effect=RuntimeError("OpenRouter upstream timeout"),
        ):
            fail_res = extract_document_ocr_task(
                storage_key=saved,
                document_type=OCRDocumentType.BARTER_ORDER_INVOICE,
                media_kind=OCRMediaKind.IMAGE,
            )
        self.assertEqual(fail_res["ok"], False)
        self.assertEqual(fail_res["status_code"], 502)
        self.assertFalse(default_storage.exists(saved))

        saved_unconf = default_storage.save("tmp_ocr/unconf.png", ContentFile(self.PNG_BYTES))
        with override_settings(OPENROUTER_API_KEY="", OPENROUTER_OCR_MODEL=""):
            unconf_res = extract_document_ocr_task(
                storage_key=saved_unconf,
                document_type=OCRDocumentType.BARTER_ORDER_INVOICE,
                media_kind=OCRMediaKind.IMAGE,
            )
        self.assertEqual(unconf_res["ok"], False)
        self.assertEqual(unconf_res["status_code"], 503)
        self.assertFalse(default_storage.exists(saved_unconf))

    def test_cleanup_stale_ocr_temp_files_sweeps_only_expired_files(self) -> None:
        old_key = default_storage.save("tmp_ocr/old.pdf", ContentFile(PDF_BYTES))
        fresh_key = default_storage.save("tmp_ocr/fresh.pdf", ContentFile(PDF_BYTES))
        now = timezone.now()

        def _fake_mtime(name: str):
            if name == old_key:
                return now - timedelta(hours=30)
            return now - timedelta(minutes=10)

        with patch.object(default_storage, "get_modified_time", side_effect=_fake_mtime):
            removed = cleanup_stale_ocr_temp_files_task()

        self.assertEqual(removed, 1)
        self.assertFalse(default_storage.exists(old_key))
        self.assertTrue(default_storage.exists(fresh_key))
        self.assertEqual(cleanup_stale_ocr_temp_files(max_age_hours=24), 0)


class OCRTaskStatusViewTests(TestCase):
    """Verify polling security guards, company membership checks, and Celery states."""

    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="ocr-owner",
            password="test-password",
        )
        self.other_user = user_model.objects.create_user(
            username="ocr-stranger",
            password="test-password",
        )
        self.company = Company.objects.create(
            legal_name="OCR Agro Ltda",
            cnpj="11444777000323",
            active=True,
        )
        self.membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.user,
            active=True,
        )

    def test_task_status_access_isolation_and_state_mapping(self) -> None:
        task_id = str(uuid4())
        status_url = reverse("integrations:ocr_task_status", kwargs={"task_id": task_id})

        # Unauthenticated request redirects to login
        anon_resp = self.client.get(status_url)
        self.assertIn(anon_resp.status_code, (302, 403))

        self.client.force_login(self.user)

        # Malformed or unknown task_id -> 404
        self.assertEqual(
            self.client.get(
                reverse("integrations:ocr_task_status", kwargs={"task_id": "not-a-uuid"})
            ).status_code,
            404,
        )
        self.assertEqual(self.client.get(status_url).status_code, 404)

        # Register owner for task_id
        from integrations.ocr_queue import build_ocr_task_owner_cache_key

        cache.set(
            build_ocr_task_owner_cache_key(task_id),
            {"user_id": self.user.pk, "company_id": self.company.pk},
            timeout=600,
        )

        # Cross-user access -> 404
        self.client.force_login(self.other_user)
        self.assertEqual(self.client.get(status_url).status_code, 404)
        self.client.force_login(self.user)

        # State PENDING -> 200 {"status": "pending"}
        fake_async = MagicMock()
        fake_async.state = "PENDING"
        with patch("integrations.views.AsyncResult", return_value=fake_async):
            pending_resp = self.client.get(status_url)
        self.assertEqual(pending_resp.status_code, 200)
        self.assertEqual(pending_resp.json()["status"], "pending")

        # State STARTED -> 200 {"status": "pending"}
        fake_async.state = "STARTED"
        with patch("integrations.views.AsyncResult", return_value=fake_async):
            started_resp = self.client.get(status_url)
        self.assertEqual(started_resp.status_code, 200)
        self.assertEqual(started_resp.json()["status"], "pending")

        # State SUCCESS (ok=True) -> 200 {"status": "completed", "data": ...}
        fake_async.state = "SUCCESS"
        fake_async.result = {"ok": True, "data": {"invoice_number": "991"}}
        with patch("integrations.views.AsyncResult", return_value=fake_async):
            ok_resp = self.client.get(status_url)
        self.assertEqual(ok_resp.status_code, 200)
        self.assertEqual(
            ok_resp.json(),
            {"status": "completed", "task_id": task_id, "data": {"invoice_number": "991"}},
        )

        # State SUCCESS (ok=False) preserves status_code (e.g. 503/502/400)
        fake_async.result = {"ok": False, "status_code": 503, "error": "Indisponível"}
        with patch("integrations.views.AsyncResult", return_value=fake_async):
            unconf_resp = self.client.get(status_url)
        self.assertEqual(unconf_resp.status_code, 503)
        self.assertEqual(unconf_resp.json()["status"], "failed")

        # State FAILURE or REVOKED -> 502 {"status": "failed"}
        for bad_state in ("FAILURE", "REVOKED"):
            fake_async.state = bad_state
            with patch("integrations.views.AsyncResult", return_value=fake_async):
                fail_resp = self.client.get(status_url)
            self.assertEqual(fail_resp.status_code, 502)
            self.assertEqual(fail_resp.json()["status"], "failed")

        # Deactivated company membership revokes access -> 404
        self.membership.active = False
        self.membership.save(update_fields=["active"])
        self.assertEqual(self.client.get(status_url).status_code, 404)
