"""Tests for the reusable OpenRouter OCR integration."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings
from pydantic import ValidationError

from integrations.ocr import (
    BarterOrderInvoiceOCRResult,
    OCRDocumentType,
    TaxInvoiceOCRResult,
    WeighingTicketOCRResult,
    extract_document_fields,
    extract_document_fields_from_image,
    get_ocr_result_model,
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
