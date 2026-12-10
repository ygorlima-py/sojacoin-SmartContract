"""Boundary tests for receipt PDF, hash, crop-year, and upload preparation helpers."""

from __future__ import annotations

from io import BytesIO

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.test import SimpleTestCase
from web3 import Web3

from receipts.models import ReceiptDocument
from receipts.services.document_storage import prepare_receipt_document
from receipts.services.documents import (
    crop_year_to_bytes32,
    read_valid_receipt_pdf,
    receipt_pdf_hash,
    receipt_pdf_max_size,
)

from .base import VALID_PDF, uploaded_pdf


class SeekableDocument(BytesIO):
    """Expose the file metadata required by the bounded PDF reader."""

    def __init__(self, content: bytes, *, name: str, declared_size: int | None = None) -> None:
        super().__init__(content)
        self.name = name
        self.size = len(content) if declared_size is None else declared_size


class ReceiptDocumentHelperTests(SimpleTestCase):
    """Test pure receipt document helpers and their input boundaries."""

    def test_pdf_limit_uses_configured_positive_value(self) -> None:
        """A positive deployment setting becomes the exact maximum PDF size."""

        with self.settings(RECEIPT_DOCUMENT_MAX_PDF_SIZE=37):
            self.assertEqual(receipt_pdf_max_size(), 37)

    def test_pdf_limit_rejects_zero_and_negative_configuration(self) -> None:
        """A zero or negative PDF cap fails fast as a deployment configuration error."""

        for maximum in (0, -1):
            with self.subTest(maximum=maximum), self.settings(
                RECEIPT_DOCUMENT_MAX_PDF_SIZE=maximum
            ):
                with self.assertRaises(ImproperlyConfigured):
                    receipt_pdf_max_size()

    def test_pdf_reader_accepts_the_exact_limit_and_restores_file_position(self) -> None:
        """A valid PDF at the configured byte limit is returned unchanged and rewound back."""

        content = b"%PDF-1.7\n%%EOF"
        document = SeekableDocument(content, name="../../ticket.PDF")
        document.seek(4)

        with self.settings(RECEIPT_DOCUMENT_MAX_PDF_SIZE=len(content)):
            self.assertEqual(read_valid_receipt_pdf(document), content)

        self.assertEqual(document.tell(), 4)

    def test_pdf_reader_rejects_empty_oversized_and_malformed_documents(self) -> None:
        """Empty, too-large, wrong-signature, and missing-EOF inputs never pass PDF validation."""

        late_eof = b"%PDF-1.7\n%%EOF" + b"x" * 2049
        cases = (
            (b"", "empty.pdf", 128, 0),
            (VALID_PDF + b"x", "large.pdf", len(VALID_PDF), None),
            (b"plain text %%EOF", "text.pdf", 128, None),
            (b"%PDF-1.7 truncated", "truncated.pdf", 128, None),
            (late_eof, "late-eof.pdf", len(late_eof) + 1, None),
        )
        for content, name, maximum_size, declared_size in cases:
            with self.subTest(name=name):
                document = SeekableDocument(
                    content,
                    name=name,
                    declared_size=declared_size,
                )
                with self.settings(RECEIPT_DOCUMENT_MAX_PDF_SIZE=maximum_size):
                    with self.assertRaises(ValidationError):
                        read_valid_receipt_pdf(document)

    def test_pdf_reader_checks_actual_bytes_when_reported_size_is_smaller(self) -> None:
        """The bounded read rejects content exceeding the cap even if the file reports a small size."""

        content = b"%PDF-1.7\n" + b"x" * 30 + b"%%EOF"
        document = SeekableDocument(content, name="ticket.pdf", declared_size=1)

        with self.settings(RECEIPT_DOCUMENT_MAX_PDF_SIZE=20):
            with self.assertRaises(ValidationError):
                read_valid_receipt_pdf(document)

    def test_pdf_reader_rejects_non_pdf_extensions(self) -> None:
        """A valid PDF payload with a non-PDF suffix is not accepted as a receipt document."""

        for name in ("ticket.png", "ticket", "invoice.pdf.exe"):
            with self.subTest(name=name):
                with self.assertRaises(ValidationError):
                    read_valid_receipt_pdf(SeekableDocument(VALID_PDF, name=name))

    def test_pdf_hash_is_keccak_of_exact_unmodified_bytes(self) -> None:
        """The stored digest matches Ethereum Keccak-256 and changes when one byte changes."""

        expected = Web3.to_hex(Web3.keccak(primitive=VALID_PDF)).lower()

        self.assertEqual(receipt_pdf_hash(VALID_PDF), expected)
        self.assertNotEqual(receipt_pdf_hash(VALID_PDF), receipt_pdf_hash(VALID_PDF + b" "))

    def test_crop_year_encodes_utf8_at_the_32_byte_boundary(self) -> None:
        """Crop years are trimmed and right-padded, including a multibyte value at 32 bytes."""

        self.assertEqual(crop_year_to_bytes32(" 2026/2027 "), crop_year_to_bytes32("2026/2027"))
        self.assertEqual(len(bytes.fromhex(crop_year_to_bytes32("á" * 16)[2:])), 32)
        self.assertEqual(len(bytes.fromhex(crop_year_to_bytes32("a" * 32)[2:])), 32)

    def test_crop_year_rejects_blank_nul_and_more_than_32_utf8_bytes(self) -> None:
        """Blank, embedded-NUL, and overlong UTF-8 crop-year identifiers are validation errors."""

        for value in ("", "  ", "2026\x00/2027", "a" * 33, "á" * 17):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    crop_year_to_bytes32(value)

    def test_receipt_upload_preparation_handles_required_and_optional_files(self) -> None:
        """Optional missing files return None; required files fail and valid files include exact metadata."""

        self.assertIsNone(
            prepare_receipt_document(
                kind=ReceiptDocument.Kind.CLASSIFICATION_REPORT,
                upload=None,
                required=False,
            )
        )
        with self.assertRaises(ValidationError):
            prepare_receipt_document(
                kind=ReceiptDocument.Kind.TAX_INVOICE,
                upload=None,
                required=True,
            )

        payload = prepare_receipt_document(
            kind=ReceiptDocument.Kind.WEIGHING_TICKET,
            upload=uploaded_pdf("folder\\ticket.pdf"),
            required=True,
        )

        self.assertIsNotNone(payload)
        assert payload is not None
        self.assertEqual(payload.kind, ReceiptDocument.Kind.WEIGHING_TICKET)
        self.assertEqual(payload.original_filename, "ticket.pdf")
        self.assertEqual(payload.content, VALID_PDF)
        self.assertEqual(payload.content_hash, receipt_pdf_hash(VALID_PDF))
