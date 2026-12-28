"""NF-e metadata extraction helpers (direct XML parsing and OpenRouter PDF/image OCR)."""

from __future__ import annotations

from base64 import b64encode
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
from typing import Any
import xml.etree.ElementTree as ET

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _

from barter.models import BarterOrder, BarterOrderInvoice
from integrations.ocr import (
    OCRDocumentType,
    extract_document_fields,
    extract_document_fields_from_image,
)
from integrations.ocr_queue import (
    OCRExtractionJob,
    OCRMediaKind,
    enqueue_ocr_extraction,
    validate_ocr_bytes,
)

BARTER_INVOICE_MAX_BYTES = 15 * 1024 * 1024
_PDF_EXT = ".pdf"
_XML_EXT = ".xml"
_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
_UNSAFE_XML_DECL_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _find_descendant_text(root: ET.Element, *path: str) -> str:
    node: ET.Element | None = root
    for segment in path:
        if node is None:
            return ""
        node = next((child for child in node if _local_name(child.tag) == segment), None)
    return (node.text or "").strip() if node is not None else ""


def _find_first_tag(root: ET.Element, tag_name: str) -> ET.Element | None:
    if _local_name(root.tag) == tag_name:
        return root
    for elem in root.iter():
        if _local_name(elem.tag) == tag_name:
            return elem
    return None


def parse_nfe_xml(xml_bytes: bytes) -> dict[str, Any]:
    """Parse NF-e metadata (`invoice_number`, `issued_at`, `invoice_value`, `access_key`) from XML."""

    if not xml_bytes or not xml_bytes.strip():
        raise ValidationError(_("O arquivo XML está vazio."))
    if _UNSAFE_XML_DECL_RE.search(xml_bytes):
        raise ValidationError(_("Arquivo XML não permitido (declaração DOCTYPE/ENTITY)."))

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ValidationError(_("Não foi possível interpretar o arquivo XML da NF-e.")) from exc

    inf_nfe = _find_first_tag(root, "infNFe")
    if inf_nfe is None:
        raise ValidationError(_("XML inválido: bloco <infNFe> não encontrado."))

    raw_id = (inf_nfe.attrib.get("Id") or "").strip()
    digits_id = "".join(ch for ch in raw_id if ch.isdigit())
    access_key = digits_id if len(digits_id) == 44 else None
    if access_key is None:
        prot_ch = _find_descendant_text(root, "protNFe", "infProt", "chNFe")
        prot_digits = "".join(ch for ch in prot_ch if ch.isdigit())
        if len(prot_digits) == 44:
            access_key = prot_digits

    raw_nnf = _find_descendant_text(inf_nfe, "ide", "nNF")
    nnf_digits = "".join(ch for ch in raw_nnf if ch.isdigit())
    invoice_number = nnf_digits or None

    raw_date = (
        _find_descendant_text(inf_nfe, "ide", "dhEmi")
        or _find_descendant_text(inf_nfe, "ide", "dEmi")
    )
    issued_at: str | None = None
    if len(raw_date) >= 10:
        try:
            issued_at = date.fromisoformat(raw_date[:10]).isoformat()
        except ValueError:
            issued_at = None

    raw_vnf = _find_descendant_text(inf_nfe, "total", "ICMSTot", "vNF").replace(",", ".")
    invoice_value: float | None = None
    if raw_vnf:
        try:
            parsed_val = Decimal(raw_vnf)
            if parsed_val > 0:
                invoice_value = float(parsed_val)
        except InvalidOperation:
            invoice_value = None

    return {
        "invoice_number": invoice_number,
        "issued_at": issued_at,
        "invoice_value": invoice_value,
        "access_key": access_key,
    }


def _read_and_validate_invoice_upload(uploaded_file: Any) -> tuple[bytes, str]:
    """Validate invoice upload presence, size limit, and supported extension."""

    if uploaded_file is None or not getattr(uploaded_file, "name", ""):
        raise ValidationError(_("Envie um arquivo PDF, imagem ou XML."))

    ext = Path(uploaded_file.name).suffix.lower()
    if ext != _XML_EXT and ext != _PDF_EXT and ext not in _IMAGE_EXTS:
        raise ValidationError(
            _("Envie a nota fiscal em PDF, imagem (JPG, PNG, WEBP) ou XML.")
        )

    raw_bytes = uploaded_file.read(BARTER_INVOICE_MAX_BYTES + 1)
    if not raw_bytes:
        raise ValidationError(_("O arquivo enviado está vazio."))
    if len(raw_bytes) > BARTER_INVOICE_MAX_BYTES:
        raise ValidationError(_("O arquivo excede o limite de 15 MB para leitura."))

    return raw_bytes, ext


def _run_sync_invoice_extraction(raw_bytes: bytes, ext: str) -> dict[str, Any]:
    """Run synchronous OpenRouter PDF or image OCR using module-level helpers."""

    encoded = b64encode(raw_bytes).decode("ascii")
    if ext == _PDF_EXT:
        result = extract_document_fields(
            encoded, OCRDocumentType.BARTER_ORDER_INVOICE
        )
        return result.model_dump(mode="json")

    result = extract_document_fields_from_image(
        encoded, OCRDocumentType.BARTER_ORDER_INVOICE
    )
    return result.model_dump(mode="json")


def extract_barter_order_invoice_data(uploaded_file: Any) -> dict[str, Any]:
    """Extract NF-e fields synchronously from an uploaded PDF, image, or XML."""

    raw_bytes, ext = _read_and_validate_invoice_upload(uploaded_file)
    if ext == _XML_EXT:
        return parse_nfe_xml(raw_bytes)
    return _run_sync_invoice_extraction(raw_bytes, ext)


def start_barter_order_invoice_extraction(
    uploaded_file: Any,
    *,
    user_id: int | None = None,
    company_id: int | None = None,
    async_enabled: bool | None = None,
) -> dict[str, Any] | OCRExtractionJob:
    """Extract NF-e metadata immediately (XML/sync) or queue async OCR on Redis.

    XML payloads are always parsed locally in-process. PDF and image uploads
    dispatch to the dedicated ``ocr`` Celery queue via
    :func:`~integrations.ocr_queue.enqueue_ocr_extraction` when
    ``OCR_ASYNC_QUEUE_ENABLED`` is enabled.
    """

    raw_bytes, ext = _read_and_validate_invoice_upload(uploaded_file)
    if ext == _XML_EXT:
        return parse_nfe_xml(raw_bytes)

    use_async = (
        bool(getattr(settings, "OCR_ASYNC_QUEUE_ENABLED", False))
        if async_enabled is None
        else async_enabled
    )
    if not use_async:
        return _run_sync_invoice_extraction(raw_bytes, ext)

    media_kind = OCRMediaKind.PDF if ext == _PDF_EXT else OCRMediaKind.IMAGE
    try:
        validate_ocr_bytes(raw_bytes, media_kind)
    except ValueError as exc:
        raise ValidationError(_("Arquivo PDF ou imagem inválido para leitura OCR.")) from exc

    return enqueue_ocr_extraction(
        raw_bytes,
        extension=ext,
        document_type=OCRDocumentType.BARTER_ORDER_INVOICE,
        media_kind=media_kind,
        user_id=user_id,
        company_id=company_id,
    )


def get_barter_order_invoice_add_block_reason(order: BarterOrder) -> str | None:
    """Return the reason adding an NF-e to ``order`` is blocked, or ``None`` if allowed."""

    if order.status == BarterOrder.Status.CANCELED:
        return _("Não é possível adicionar nota fiscal a pedido cancelado.")
    if order.status == BarterOrder.Status.SETTLED:
        return _("Não é possível adicionar nota fiscal a pedido liquidado.")
    return None


def get_barter_order_invoice_delete_block_reason(order: BarterOrder) -> str | None:
    """Return the reason deleting an NF-e from ``order`` is blocked, or ``None`` if allowed.

    Deletion is locked once the order is canceled/settled, has financial settlement
    backing it, or has completed its physical grain delivery so fiscal backing
    remains auditable.
    """

    if order.status == BarterOrder.Status.CANCELED:
        return _("Não é possível remover nota fiscal de pedido cancelado.")
    if order.status == BarterOrder.Status.SETTLED:
        return _("Não é possível remover nota fiscal de pedido liquidado.")
    if order.settled_financial_kg > 0 or order.settlement_allocations.exists():
        return _("Não é possível remover nota fiscal após o início da liquidação financeira.")
    if order.locked_kg > 0 and order.delivered_physical_kg >= order.locked_kg:
        return _("Não é possível remover nota fiscal após a conclusão da entrega física do pedido.")
    return None


@transaction.atomic
def delete_barter_order_invoice(*, order: BarterOrder, invoice_id: Any) -> None:
    """Atomically lock the parent BarterOrder, check deletion guards, and delete an NF-e."""

    locked_order = BarterOrder.objects.select_for_update().get(pk=order.pk)
    block_reason = get_barter_order_invoice_delete_block_reason(locked_order)
    if block_reason:
        raise ValidationError(block_reason)
    invoice = get_object_or_404(
        BarterOrderInvoice,
        pk=invoice_id,
        barter_order=locked_order,
    )
    invoice.delete()
