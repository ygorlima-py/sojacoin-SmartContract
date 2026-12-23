# Barter Order Invoices (`BarterOrderInvoice`)

The **Order Invoice** feature tracks **input supply NF-e records** (DANFE PDF, image, or NF-e XML) issued under a `BarterOrder`, supporting multiple invoices per order (`1 BarterOrder -> N BarterOrderInvoice`), private document streaming, and automatic field extraction from XML or AI-powered OCR via OpenRouter.

---

## 1. Data Model (`app/barter/models.py`)

### 1.1 `BarterOrderInvoice`
Inherits `TimestampedModel` (`created_at`, `updated_at`) and links multiple NF-e attachments to a single `BarterOrder`.

- **Relationships:**
  - `barter_order` (`ForeignKey(BarterOrder, on_delete=CASCADE)`, `related_name="invoices"`): parent barter order.
  - `created_by` (`ForeignKey(AUTH_USER_MODEL, on_delete=PROTECT)`, `related_name="created_barter_order_invoices"`): user who registered the invoice.
- **Core Fields:**
  - `invoice_number` (`CharField(max_length=64)`): **required** NF-e number (stripped in `clean()`).
  - `issued_at` (`DateField`): **required** issue date.
  - `access_key` (`CharField(max_length=44)`, optional): 44-digit NF-e access key; non-digit characters are stripped on `clean()`, and when provided it must contain **exactly 44 digits**.
  - `invoice_value` (`DecimalField(max_digits=14, decimal_places=2)`, optional): total NF-e amount; when provided it must be strictly **greater than zero** (`> 0`). Displayed in `order_detail.html` alongside `order.currency_symbol`.
  - `document` (`FileField(max_length=300, blank=True)`, `upload_to=barter_document_upload_path`): optional private attachment stored under an obfuscated UUID path (`.pdf`, `.jpg`, `.jpeg`, `.png`, `.webp`, or `.xml`).
  - `notes` (`CharField(max_length=300, blank=True)`): optional observations (e.g., input category such as seeds, fertilizers, or crop protection).
- **Computed Properties:**
  - `formatted_access_key`: groups the 44-digit `access_key` in space-separated 4-digit blocks for readability.
- **Ordering, Save & Constraints:**
  - Ordered by `("-issued_at", "-pk")`.
  - `save()` always calls `self.full_clean()` before persisting.
  - Conditional `UniqueConstraint` `uniq_barter_order_invoice_access_key` on `(barter_order, access_key)` with `condition=Q(access_key__gt="")`: prevents duplicate 44-digit access keys within the same order while allowing multiple invoices with an empty `access_key`.
- **Admin Integration (`app/barter/admin.py`):**
  - Registered via `BarterOrderInvoiceInline` (`TabularInline`) inside `BarterOrderAdmin`.

---

## 2. Form Validation & Management Lifecycle

### 2.1 `BarterOrderInvoiceForm` (`app/barter/forms.py`)
- **Fields:** `invoice_number`, `issued_at`, `access_key`, `invoice_value`, `document`, `notes`.
- **Defaults & Widgets:**
  - `issued_at` defaults to `timezone.localdate()` on unbound creation forms and renders an HTML `<input type="date">`.
  - `access_key` uses `inputmode="numeric"` and `maxlength="44"`.
  - `document` sets `accept=".pdf,.jpg,.jpeg,.png,.webp,.xml,application/pdf,image/*,text/xml,application/xml"`.
- **Validation Rules:**
  - `clean_access_key`: strips non-digits, accepts blank (`""`), enforces `len == 44` when populated, and checks uniqueness within `self.barter_order` (`"Esta chave de acesso NF-e já foi cadastrada neste pedido."`).
  - `clean_document`: validates extension against `ALLOWED_ORDER_DOC_EXTS | {".xml"}` (`.pdf`, `.jpg`, `.jpeg`, `.png`, `.webp`, `.xml`).

### 2.2 Order Detail Actions (`BarterOrderDetailView` — `app/barter/views/orders.py`)
Invoices are managed directly on `barter:order_detail` via `#invoice-modal` (`POST` `action`):
- **`add_invoice`:**
  - Blocked if `order.status == BarterOrder.Status.CANCELED`.
  - Validates `BarterOrderInvoiceForm(request.POST, request.FILES, barter_order=self.object, created_by=request.user)`.
  - On validation error, re-renders `order_detail.html` with `invoice_form` in context so `#invoice-modal` opens automatically (`data-open-on-load="1"`) showing field/form errors.
- **`delete_invoice`:**
  - Blocked if `order.status == BarterOrder.Status.CANCELED`.
  - Fetches `BarterOrderInvoice` scoped to `barter_order=self.object` and deletes the invoice record.
- **Template Flag (`can_manage_invoices`):** `order.status != BarterOrder.Status.CANCELED` controls rendering of the **"Adicionar nota fiscal"** button, `#invoice-modal`, and per-row **"Remover"** buttons.

---

## 3. Automatic NF-e Extraction (XML + OpenRouter AI OCR)

When a file is selected or dropped into the single upload dropzone of `#invoice-modal`, the backend extracts metadata before the user saves the form.

### 3.1 Extraction Service (`app/barter/services/invoices.py`)
`extract_barter_order_invoice_data(uploaded_file)` enforces a **15 MB** file limit (`BARTER_INVOICE_MAX_BYTES = 15 * 1024 * 1024`) and dispatches by extension:

1. **XML Files (`.xml` -> `parse_nfe_xml`):**
   - Parsed deterministically on the server (no OpenRouter API call or external credentials required).
   - Rejects empty payloads and blocks `<!DOCTYPE` / `<!ENTITY` declarations (`_UNSAFE_XML_DECL_RE`) before parsing with `xml.etree.ElementTree`.
   - Uses namespace-agnostic tag traversal (`_local_name`) to locate `<infNFe>` and extract:
     - `access_key`: 44 digits from `<infNFe Id="...">`, falling back to `<protNFe>/<infProt>/<chNFe>`.
     - `invoice_number`: digits from `<ide>/<nNF>`.
     - `issued_at`: ISO `YYYY-MM-DD` date parsed from `<ide>/<dhEmi>` or `<ide>/<dEmi>`.
     - `invoice_value`: positive decimal parsed from `<total>/<ICMSTot>/<vNF>`.
2. **PDF Files (`.pdf` -> `integrations.ocr.extract_document_fields`):**
   - Base64-encodes the file and sends it using `OCRDocumentType.BARTER_ORDER_INVOICE`.
   - `_as_pdf_data_url` verifies `%PDF-` header and `%%EOF` trailer before sending a `"type": "file"` data URL to OpenRouter.
3. **Image Files (`.jpg`, `.jpeg`, `.png`, `.webp` -> `integrations.ocr.extract_document_fields_from_image`):**
   - Isolated from `extract_document_fields` (which remains strictly PDF-only for existing `receipts` and `redemptions` contracts).
   - `_as_image_data_url` verifies binary magic signatures (`_detect_image_mime`: JPEG `\xff\xd8\xff`, PNG `\x89PNG\r\n\x1a\n`, WEBP `RIFF....WEBP`) and sends an `"type": "image_url"` data URL to OpenRouter.

### 3.2 Structured OCR Schema (`app/integrations/ocr.py`)
- `BarterOrderInvoiceOCRResult(OCRResult)` (`extra="forbid"`):
  - `invoice_number: str | None`
  - `issued_at: date | None`
  - `invoice_value: float | None` (`gt=0`)
  - `access_key: str | None` (`pattern=r"^[0-9]{44}$"`)
- Shared `_send_openrouter_ocr` sends `response_format={"type": "json_schema", ...}` with `strict: True` and `provider={"require_parameters": True}` using `settings.OPENROUTER_API_KEY` and `settings.OPENROUTER_OCR_MODEL`.

### 3.3 AJAX Extraction Endpoint (`BarterOrderInvoiceOCRView`)
- **Route:** `POST /barter/company/<company_id>/orders/<order_id>/invoices/extract/` (`barter:order_invoice_extract`).
- **Access & Scoping:** Protected by `ActiveCompanyRequiredMixin` and `get_object_or_404(BarterOrder, pk=order_id, company=self.company)` (returns `404` across companies).
- **Request & Status Codes:**
  - `415`: request `content_type` is not `multipart/form-data`.
  - `400`: missing `document` upload or `ValidationError` (invalid extension, empty file, > 15 MB, malformed/unsafe XML).
  - `503`: missing `OPENROUTER_API_KEY` or `OPENROUTER_OCR_MODEL` (`ImproperlyConfigured`).
  - `502`: OpenRouter transport/runtime failure or structured schema validation failure (`OCRValidationError`).
  - `200`: `JsonResponse` returning `{invoice_number, issued_at, invoice_value, access_key}`.

---

## 4. Private Document Streaming & Modal Dropzone UX

### 4.1 Private File Access (`BarterOrderInvoiceDocumentView`)
- **Route:** `GET /barter/company/<company_id>/orders/<order_id>/invoices/<invoice_id>/document/` (`barter:order_invoice_document`).
- Scoped by `(pk=invoice_id, barter_order_id=order_id, barter_order__company=self.company)` and streamed through `stream_private_document` (`app/barter/views/common.py`) with `DELIVERY_DOC_CONTENT_TYPES` and strict security headers (`Cache-Control: private, no-store`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: SAMEORIGIN`, `Content-Security-Policy: frame-ancestors 'self'`, `Referrer-Policy: no-referrer`).
- **Inline vs. Download:** `.pdf`, `.jpg`, `.jpeg`, `.png`, `.webp` are served **inline** in a new tab (`INLINE_DOC_EXTS`); `.xml` files are served with **`as_attachment=True`** (`filename="nfe-<invoice_number>.xml"`) so clicking **"Abrir arquivo"** downloads the XML safely without executing inline browser XML rendering.

### 4.2 Single Dropzone & Non-Destructive Autofill (`order_detail.html`, `order_detail.js`, `utils.js`)
- `#invoice-modal` places a **single dropzone** (`#invoice-doc-dropzone`) at the top of `#invoice-form` above the metadata fields (`invoice_number`, `issued_at`, `invoice_value`, `access_key`, `notes`).
- `BarterUI.initDropzone` in `app/barter/static/barter/utils.js` dispatches a bubbling `"change"` event both on file drag-and-drop and when clicking the clear button (`#invoice-doc-file-clear`), ensuring drag-and-drop and file picker selection behave identically.
- `app/barter/static/barter/order_detail.js`:
  - Restricts `access_key` input to digits only (max 44).
  - Cancels stale in-flight extraction requests via `AbortController` if the user swaps or clears the file.
  - Posts `FormData` with `X-CSRFToken` to `data-invoice-ocr-url`, updates the accessible live region `#invoice-ocr-status` (`role="status"`, `aria-live="polite"`), and applies **non-destructive autofill**: a field is updated only if the user has not edited it while extraction was running (`field.value === originalValues.get(field)`), formatting `invoice_value` to 2 decimals, `issued_at` to `YYYY-MM-DD`, and `access_key` to validated 44 digits.

---

## 5. URLs, Views, Forms, Services, Templates & Frontend Assets

| Component | Files / Symbols |
| :--- | :--- |
| **Model & Migration (`app/barter/`)** | `BarterOrderInvoice` (`models.py`), `migrations/0029_barterorderinvoice.py`, `BarterOrderInvoiceInline` (`admin.py`) |
| **Routes (`app/barter/urls.py`)** | `barter:order_invoice_extract`, `barter:order_invoice_document`, `barter:order_detail` (`add_invoice` / `delete_invoice` actions) |
| **Views (`app/barter/views/orders.py`, `common.py`)** | `BarterOrderDetailView`, `BarterOrderInvoiceOCRView`, `BarterOrderInvoiceDocumentView` |
| **Forms (`app/barter/forms.py`)** | `BarterOrderInvoiceForm` |
| **Services & OCR** | `app/barter/services/invoices.py` (`parse_nfe_xml`, `extract_barter_order_invoice_data`), `app/integrations/ocr.py` (`BarterOrderInvoiceOCRResult`, `OCRDocumentType.BARTER_ORDER_INVOICE`, `extract_document_fields`, `extract_document_fields_from_image`) |
| **Templates (`app/barter/templates/barter/`)** | `order_detail.html` (`#invoice-modal`, `#invoice-form`, `#invoice-ocr-status`), `_dropzone_field.html` |
| **Static JS (`app/barter/static/barter/`)** | `order_detail.js` (`bindModal`, `bindInvoiceDropzone`, OCR autofill with `AbortController`), `utils.js` (`BarterUI.initDropzone`) |
| **Tests** | `app/barter/tests/test_orders.py` (`test_order_document_view_and_link`), `app/barter/tests/test_order_invoices.py` (`test_order_invoice_extract_xml_pdf_and_image_ocr`, `test_order_invoice_document_headers_blank_keys_and_canceled_lock`, `test_order_invoice_extract_edge_cases_and_error_responses`), `app/integrations/tests.py` (`BarterOrderInvoiceOCRTests`) |
