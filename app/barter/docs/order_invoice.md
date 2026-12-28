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
  - Guarded by `get_barter_order_invoice_add_block_reason`: blocked if `order.status` is `CANCELED` or `SETTLED` (remains open during `DRAFT`, `ACTIVE`, `PARTIAL_DELIVERY`, and `DEFAULTED` so late/staged NF-es can be attached).
  - Validates `BarterOrderInvoiceForm(request.POST, request.FILES, barter_order=self.object, created_by=request.user)`.
  - On validation error, re-renders `order_detail.html` with `invoice_form` in context so `#invoice-modal` opens automatically (`data-open-on-load="1"`) showing field/form errors.
- **`delete_invoice`:**
  - Executed atomically via `delete_barter_order_invoice` (`select_for_update()` on `BarterOrder`) and guarded by `get_barter_order_invoice_delete_block_reason`: blocked when `order.status` is `CANCELED` or `SETTLED`, when financial settlement has started (`settled_financial_kg > 0` or `settlement_allocations.exists()`), or when physical delivery has completed (`delivered_physical_kg >= locked_kg`).
- **Template Flags:** `can_add_invoices` controls the **"Adicionar nota fiscal"** button and `#invoice-modal`; `can_delete_invoices` controls per-row **"Remover"** vs. **"Bloqueada"** indicator (`delete_invoice_block_reason` tooltip).

---

## 3. Automatic NF-e Extraction (XML + OpenRouter AI OCR)

When a file is selected or dropped into the single upload dropzone of `#invoice-modal`, the backend extracts metadata before the user saves the form.

### 3.1 Extraction Service & Async Queue (`app/barter/services/invoices.py`, `app/integrations/ocr_queue.py`)
`start_barter_order_invoice_extraction(uploaded_file, *, user_id, company_id)` (and its synchronous sibling `extract_barter_order_invoice_data`) enforces a **15 MB** file limit (`BARTER_INVOICE_MAX_BYTES = 15 * 1024 * 1024`) and dispatches by extension:

1. **XML Files (`.xml` -> `parse_nfe_xml`):**
   - Parsed deterministically on the server (always synchronous, no OpenRouter API call or external credentials required).
   - Rejects empty payloads and blocks `<!DOCTYPE` / `<!ENTITY` declarations (`_UNSAFE_XML_DECL_RE`) before parsing with `xml.etree.ElementTree`.
   - Uses namespace-agnostic tag traversal (`_local_name`) to locate `<infNFe>` and extract:
     - `access_key`: 44 digits from `<infNFe Id="...">`, falling back to `<protNFe>/<infProt>/<chNFe>`.
     - `invoice_number`: digits from `<ide>/<nNF>`.
     - `issued_at`: ISO `YYYY-MM-DD` date parsed from `<ide>/<dhEmi>` or `<ide>/<dEmi>`.
     - `invoice_value`: positive decimal parsed from `<total>/<ICMSTot>/<vNF>`.
2. **PDF & Image Files (`.pdf`, `.jpg`, `.jpeg`, `.png`, `.webp`) via Claim-Check Queue (`app/integrations/ocr_queue.py` & `app/integrations/tasks.py`):**
   - When `OCR_ASYNC_QUEUE_ENABLED` is enabled (default at runtime, off during tests unless overridden), validates signature bytes up front (`validate_pdf_bytes` / `validate_image_bytes`), stores the upload under `default_storage` (`tmp_ocr/<uuid>.<ext>`), caches `{user_id, company_id}` task ownership in Redis, and enqueues `extract_document_ocr_task` onto the dedicated `ocr` Celery queue served by the `celery-ocr` Docker container.
   - The worker reads from `default_storage`, calls `integrations.ocr.extract_document_fields` (PDF `"type": "file"`) or `extract_document_fields_from_image` (`"type": "image_url"`), returns a JSON-serializable result envelope, and deletes the temporary file in a `finally` block (with `cleanup_stale_ocr_temp_files_task` scheduled daily via `celery-beat` as a safety sweep).
   - When `OCR_ASYNC_QUEUE_ENABLED=False` (sync mode), `extract_document_fields` / `extract_document_fields_from_image` execute inline.

### 3.2 Structured OCR Schema (`app/integrations/ocr.py`)
- `BarterOrderInvoiceOCRResult(OCRResult)` (`extra="forbid"`):
  - `invoice_number: str | None`
  - `issued_at: date | None`
  - `invoice_value: float | None` (`gt=0`)
  - `access_key: str | None` (`pattern=r"^[0-9]{44}$"`)
- Shared `_send_openrouter_ocr` sends `response_format={"type": "json_schema", ...}` with `strict: True` and `provider={"require_parameters": True}` using `settings.OPENROUTER_API_KEY` and `settings.OPENROUTER_OCR_MODEL`.

### 3.3 AJAX Extraction & Status Polling (`BarterOrderInvoiceOCRView` & `OCRTaskStatusView`)
- **Upload Route:** `POST /barter/company/<company_id>/orders/<order_id>/invoices/extract/` (`barter:order_invoice_extract`).
- **Status Route:** `GET /integrations/ocr/tasks/<task_id>/` (`integrations:ocr_task_status`) — reusable polling view scoped to the requesting user (and active `CompanyMembership` when `company_id` is bound).
- **Access & Scoping:** Upload protected by `ActiveCompanyRequiredMixin` and `get_object_or_404(BarterOrder, pk=order_id, company=self.company)` (returns `404` across companies).
- **Request & Status Codes:**
  - `415`: request `content_type` is not `multipart/form-data`.
  - `400`: missing `document` upload or `ValidationError` (invalid extension, empty file, > 15 MB, malformed/unsafe XML, corrupt PDF/image signature).
  - `503`: missing `OPENROUTER_API_KEY` or `OPENROUTER_OCR_MODEL` (`ImproperlyConfigured`).
  - `502`: OpenRouter transport/runtime failure, broker dispatch failure (`OCRQueueError`), or structured schema validation failure (`OCRValidationError`).
  - `202`: `JsonResponse` returning `{"status": "pending", "task_id": ..., "status_url": ...}` when dispatched to the `ocr` queue.
  - `200`: `JsonResponse` returning `{invoice_number, issued_at, invoice_value, access_key}` immediately for XML / synchronous mode.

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
| **Routes (`urls.py`)** | `barter:order_invoice_extract`, `barter:order_invoice_document`, `barter:order_detail`, `integrations:ocr_task_status` (`app/integrations/urls.py`) |
| **Views** | `BarterOrderDetailView`, `BarterOrderInvoiceOCRView`, `BarterOrderInvoiceDocumentView` (`app/barter/views/orders.py`), `OCRTaskStatusView` (`app/integrations/views.py`) |
| **Forms (`app/barter/forms.py`)** | `BarterOrderInvoiceForm` |
| **Services, Queue & OCR** | `app/barter/services/invoices.py` (`parse_nfe_xml`, `extract_barter_order_invoice_data`, `start_barter_order_invoice_extraction`), `app/integrations/ocr_queue.py` (`enqueue_ocr_extraction`, `run_ocr_extraction`, `cleanup_stale_ocr_temp_files`), `app/integrations/tasks.py` (`extract_document_ocr_task`, `cleanup_stale_ocr_temp_files_task`), `app/integrations/ocr.py` |
| **Templates (`app/barter/templates/barter/`)** | `order_detail.html` (`#invoice-modal`, `#invoice-form`, `#invoice-ocr-status`), `_dropzone_field.html` |
| **Static JS** | `app/static/js/ocr_poller.js` (`SojacoinOCR.submitAndPoll`), `app/barter/static/barter/order_detail.js` (`bindModal`, `bindInvoiceDropzone`, OCR autofill with `AbortController`), `app/barter/static/barter/utils.js` (`BarterUI.initDropzone`) |
| **Tests** | `app/barter/tests/test_orders.py` (`test_order_document_view_and_link`), `app/barter/tests/test_order_invoices.py` (`test_order_invoice_extract_*`, `test_order_invoice_document_*`), `app/integrations/tests.py` (`BarterOrderInvoiceOCRTests`, `OCRQueueTests`, `OCRTaskStatusViewTests`) |
