"""OpenRouter OCR schemas and extraction helpers for receipt documents."""

import base64
import binascii
from datetime import date, datetime
from enum import StrEnum
from typing import Any

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from openrouter import OpenRouter
from pydantic import BaseModel, ConfigDict, Field


class OCRResult(BaseModel):
    """Base schema for structured OCR results."""

    model_config = ConfigDict(extra="forbid")


class WeighingTicketOCRResult(OCRResult):
    """Values entered in the receipt weighing and classification fields."""

    gross_weight_kg: int | None = Field(
        ge=0,
        description="Vehicle gross weight in whole kilograms; null if missing or illegible."
    )
    tare_weight_kg: int | None = Field(
        ge=0,
        description="Vehicle tare weight in whole kilograms; null if missing or illegible."
    )
    weighed_at: datetime | None = Field(
        description=(
            "Weighing date and time as recorded on the ticket; do not infer a time zone. "
            "Use null if missing or illegible."
        )
    )
    moisture_percent: float | None = Field(
        ge=0,
        le=100,
        description="Moisture percentage from 0 to 100; null if missing or illegible.",
    )
    moisture_deduction_kg: int | None = Field(
        ge=0,
        description="Moisture deduction in whole kilograms; null if missing or illegible.",
    )
    impurities_percent: float | None = Field(
        ge=0,
        le=100,
        description="Impurities percentage from 0 to 100; null if missing or illegible.",
    )
    impurities_deduction_kg: int | None = Field(
        ge=0,
        description="Impurities deduction in whole kilograms; null if missing or illegible.",
    )
    damaged_grain_percent: float | None = Field(
        ge=0,
        le=100,
        description="Damaged grain percentage from 0 to 100; null if missing or illegible.",
    )
    damaged_grain_deduction_kg: int | None = Field(
        ge=0,
        description=(
            "Damaged grain deduction in whole kilograms; null if missing or illegible."
        ),
    )
    other_deductions_kg: int | None = Field(
        ge=0,
        description="Other deductions in whole kilograms; null if not stated on the ticket.",
    )


class TaxInvoiceOCRResult(OCRResult):
    """NF-e value required by the receipt form."""

    invoice_access_key: str | None = Field(
        pattern=r"^[0-9]{44}$",
        description=(
            "The NF-e access key, exactly 44 digits with no spaces or punctuation. "
            "Preserve leading zeros; use null if missing or illegible."
        ),
    )


class RedemptionReturnInvoiceOCRResult(OCRResult):
    """Return NF-e fields extracted for redemption completion."""

    return_tax_invoice_key: str | None = Field(
        pattern=r"^[0-9]{44}$",
        description=(
            "The NF-e access key, exactly 44 digits with no spaces or punctuation. "
            "Preserve leading zeros; use null if missing or illegible."
        ),
    )
    delivered_weight_kg: int | None = Field(
        ge=1,
        description=(
            "Net soybean weight delivered in whole kilograms (e.g. from Peso Liquido "
            "or total quantity in kg; if stated in tons or 60 kg bags, convert to kg). "
            "Use null if missing or illegible."
        ),
    )


class RedemptionWeighingTicketOCRResult(OCRResult):
    """Outbound weighing ticket field extracted for redemption completion."""

    delivered_weight_kg: int | None = Field(
        ge=1,
        description=(
            "Net delivered soybean weight in whole kilograms (Peso Liquido after tare "
            "and classification deductions). Use null if missing or illegible."
        ),
    )


class BarterOrderInvoiceOCRResult(OCRResult):
    """NF-e metadata extracted from a DANFE PDF or image for a BarterOrderInvoice."""

    invoice_number: str | None = Field(
        description=(
            "The NF-e number (Número da NF-e), digits only without leading zeros or formatting; "
            "null if missing or illegible."
        )
    )
    issued_at: date | None = Field(
        description=(
            "Invoice issue date (Data de Emissão) in YYYY-MM-DD format; "
            "null if missing or illegible."
        )
    )
    invoice_value: float | None = Field(
        gt=0,
        description=(
            "Total invoice value (Valor Total da Nota / vNF) as a positive decimal number; "
            "null if missing or illegible."
        ),
    )
    access_key: str | None = Field(
        pattern=r"^[0-9]{44}$",
        description=(
            "The NF-e access key (Chave de Acesso), exactly 44 digits with no spaces or punctuation. "
            "Preserve leading zeros; use null if missing or illegible."
        ),
    )


class OCRDocumentType(StrEnum):
    """Supported receipt, redemption, and barter document types."""

    WEIGHING_TICKET = "weighing_ticket"
    TAX_INVOICE = "tax_invoice"
    REDEMPTION_RETURN_INVOICE = "redemption_return_invoice"
    REDEMPTION_WEIGHING_TICKET = "redemption_weighing_ticket"
    BARTER_ORDER_INVOICE = "barter_order_invoice"


type OCRResultValue = (
    WeighingTicketOCRResult
    | TaxInvoiceOCRResult
    | RedemptionReturnInvoiceOCRResult
    | RedemptionWeighingTicketOCRResult
    | BarterOrderInvoiceOCRResult
)

_OCR_RESULT_MODELS: dict[str, type[OCRResultValue]] = {
    OCRDocumentType.WEIGHING_TICKET: WeighingTicketOCRResult,
    OCRDocumentType.TAX_INVOICE: TaxInvoiceOCRResult,
    OCRDocumentType.REDEMPTION_RETURN_INVOICE: RedemptionReturnInvoiceOCRResult,
    OCRDocumentType.REDEMPTION_WEIGHING_TICKET: RedemptionWeighingTicketOCRResult,
    OCRDocumentType.BARTER_ORDER_INVOICE: BarterOrderInvoiceOCRResult,
}

_OCR_INSTRUCTIONS = (
    "Extract only the fields defined by the output schema from the attached document. "
    "Follow the field descriptions for units and formatting. "
    "Return null for missing or illegible values. Do not infer or calculate values."
)
_PDF_DATA_URL_PREFIX = "data:application/pdf;base64,"
_ALLOWED_IMAGE_MIME_TYPES = frozenset({"image/jpeg", "image/jpg", "image/png", "image/webp"})


def get_ocr_result_model(
    document_type: OCRDocumentType | str,
) -> type[OCRResultValue]:
    """Return the Pydantic output model for a supported receipt or barter document type."""

    result_model = _OCR_RESULT_MODELS.get(document_type)
    if result_model is None:
        raise ValueError(
            "Unsupported OCR document type."
        )
    return result_model


def _detect_image_mime(raw_bytes: bytes) -> str | None:
    """Detect JPEG, PNG, or WEBP MIME type strictly from binary file signatures."""

    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    return None


def validate_pdf_bytes(pdf_bytes: bytes) -> None:
    """Verify raw bytes have a valid PDF header and EOF trailer."""

    if not pdf_bytes.startswith(b"%PDF-") or b"%%EOF" not in pdf_bytes[-2048:]:
        raise ValueError("The decoded file is not a complete PDF.")


def validate_image_bytes(image_bytes: bytes) -> str:
    """Verify raw bytes match a supported JPEG, PNG, or WEBP signature and return its MIME."""

    detected_mime = _detect_image_mime(image_bytes)
    if detected_mime is None:
        raise ValueError("The decoded file is not a supported JPEG, PNG, or WEBP image.")
    return detected_mime


def _as_pdf_data_url(file_base64: str) -> str:
    """Validate base64 PDF data and format it as an OpenRouter data URL."""

    if not isinstance(file_base64, str) or not file_base64.strip():
        raise ValueError("The PDF must be provided as a non-empty base64 string.")

    file_data = file_base64.strip()
    if file_data.lower().startswith("data:"):
        if not file_data.lower().startswith(_PDF_DATA_URL_PREFIX):
            raise ValueError(
                "The document data URL must use the application/pdf MIME type."
            )
        file_data = file_data[len(_PDF_DATA_URL_PREFIX):]

    encoded_data = "".join(file_data.split())
    try:
        pdf_bytes = base64.b64decode(encoded_data, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError("The PDF must contain valid base64 data.") from error

    validate_pdf_bytes(pdf_bytes)
    return f"{_PDF_DATA_URL_PREFIX}{encoded_data}"


def _as_image_data_url(file_base64: str) -> str:
    """Validate base64 image data (JPEG/PNG/WEBP) and format it as an OpenRouter data URL."""

    if not isinstance(file_base64, str) or not file_base64.strip():
        raise ValueError("The image must be provided as a non-empty base64 string.")

    file_data = file_base64.strip()
    if file_data.lower().startswith("data:"):
        header, sep, payload = file_data.partition(";base64,")
        mime = header[5:].lower() if sep and header.lower().startswith("data:") else ""
        if mime not in _ALLOWED_IMAGE_MIME_TYPES:
            raise ValueError(
                "The image data URL must use JPEG, PNG, or WEBP MIME type."
            )
        file_data = payload

    encoded_data = "".join(file_data.split())
    try:
        image_bytes = base64.b64decode(encoded_data, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError("The image must contain valid base64 data.") from error

    detected_mime = validate_image_bytes(image_bytes)
    return f"data:{detected_mime};base64,{encoded_data}"


def _send_openrouter_ocr(
    content_part: dict[str, Any],
    result_model: type[OCRResultValue],
) -> OCRResultValue:
    """Execute structured-output OpenRouter OCR request for a validated content block."""

    api_key = settings.OPENROUTER_API_KEY
    model = settings.OPENROUTER_OCR_MODEL
    if not api_key or not model:
        raise ImproperlyConfigured(
            "Set OPENROUTER_API_KEY and OPENROUTER_OCR_MODEL to use document OCR."
        )

    with OpenRouter(api_key=api_key) as client:
        response = client.chat.send(
            model=model,
            messages=[
                {"role": "system", "content": _OCR_INSTRUCTIONS},
                {"role": "user", "content": [content_part]},
            ],
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": result_model.__name__,
                    "schema_": result_model.model_json_schema(),
                    "strict": True,
                },
            },
            provider={"require_parameters": True},
        )

    if not response.choices or response.choices[0].finish_reason != "stop":
        raise RuntimeError("OpenRouter did not complete the OCR request.")
    content = response.choices[0].message.content
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("OpenRouter returned no structured OCR result.")

    return result_model.model_validate_json(content)


def extract_document_fields(
    file_base64: str,
    document_type: OCRDocumentType | str,
) -> OCRResultValue:
    """Extract and validate the fields of a base64 PDF using OpenRouter."""

    result_model = get_ocr_result_model(document_type)
    pdf_data_url = _as_pdf_data_url(file_base64)
    return _send_openrouter_ocr(
        {
            "type": "file",
            "file": {
                "filename": "receipt.pdf",
                "file_data": pdf_data_url,
            },
        },
        result_model,
    )


def extract_document_fields_from_image(
    file_base64: str,
    document_type: OCRDocumentType | str,
) -> OCRResultValue:
    """Extract and validate the fields of a base64 JPEG/PNG/WEBP image using OpenRouter."""

    result_model = get_ocr_result_model(document_type)
    image_data_url = _as_image_data_url(file_base64)
    return _send_openrouter_ocr(
        {
            "type": "image_url",
            "image_url": {"url": image_data_url},
        },
        result_model,
    )

