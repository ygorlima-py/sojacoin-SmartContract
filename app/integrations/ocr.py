"""OpenRouter OCR schemas and extraction helpers for receipt documents."""

import base64
import binascii
from datetime import datetime
from enum import StrEnum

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


class OCRDocumentType(StrEnum):
    """Supported receipt and redemption document types."""

    WEIGHING_TICKET = "weighing_ticket"
    TAX_INVOICE = "tax_invoice"
    REDEMPTION_RETURN_INVOICE = "redemption_return_invoice"
    REDEMPTION_WEIGHING_TICKET = "redemption_weighing_ticket"


type OCRResultValue = (
    WeighingTicketOCRResult
    | TaxInvoiceOCRResult
    | RedemptionReturnInvoiceOCRResult
    | RedemptionWeighingTicketOCRResult
)

_OCR_RESULT_MODELS: dict[str, type[OCRResultValue]] = {
    OCRDocumentType.WEIGHING_TICKET: WeighingTicketOCRResult,
    OCRDocumentType.TAX_INVOICE: TaxInvoiceOCRResult,
    OCRDocumentType.REDEMPTION_RETURN_INVOICE: RedemptionReturnInvoiceOCRResult,
    OCRDocumentType.REDEMPTION_WEIGHING_TICKET: RedemptionWeighingTicketOCRResult,
}

_OCR_INSTRUCTIONS = (
    "Extract only the fields defined by the output schema from the attached PDF. "
    "Follow the field descriptions for units and formatting. "
    "Return null for missing or illegible values. Do not infer or calculate values."
)
_PDF_DATA_URL_PREFIX = "data:application/pdf;base64,"


def get_ocr_result_model(
    document_type: OCRDocumentType | str,
) -> type[OCRResultValue]:
    """Return the Pydantic output model for a supported receipt document type."""

    result_model = _OCR_RESULT_MODELS.get(document_type)
    if result_model is None:
        raise ValueError(
            "The OCR document type must be weighing_ticket or tax_invoice."
        )
    return result_model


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

    if not pdf_bytes.startswith(b"%PDF-") or b"%%EOF" not in pdf_bytes[-2048:]:
        raise ValueError("The decoded file is not a complete PDF.")

    return f"{_PDF_DATA_URL_PREFIX}{encoded_data}"


def extract_document_fields(
    file_base64: str,
    document_type: OCRDocumentType | str,
) -> OCRResultValue:
    """Extract and validate the fields of a base64 PDF using OpenRouter."""

    result_model = get_ocr_result_model(document_type)
    api_key = settings.OPENROUTER_API_KEY
    model = settings.OPENROUTER_OCR_MODEL
    if not api_key or not model:
        raise ImproperlyConfigured(
            "Set OPENROUTER_API_KEY and OPENROUTER_OCR_MODEL to use document OCR."
        )

    pdf_data_url = _as_pdf_data_url(file_base64)
    with OpenRouter(api_key=api_key) as client:
        response = client.chat.send(
            model=model,
            messages=[
                {"role": "system", "content": _OCR_INSTRUCTIONS},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "file",
                            "file": {
                                "filename": "receipt.pdf",
                                "file_data": pdf_data_url,
                            },
                        }
                    ],
                },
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

