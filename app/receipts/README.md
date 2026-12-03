# Receipts

The `receipts` app stores a company's soybean load receipt in the SaaS. It
records the participant, an authorized storage unit, crop year, integer-kilogram
weighing values, classification percentages, applied deductions, invoice key and
the supporting PDFs.

The app saves the local record before any transaction. Complete receipts use
`registerCompleteReceipt`, which records the deposit, weighing ticket and NF-e
in one atomic SojaCoin transaction. The server reports confirmation only after
the saved RPC verifies the prepared transaction, all expected events and the
resulting contract state.

## Who can create and view receipts

The signed-in user must:

1. Have an active membership and the receiving role in the company from the URL.
2. Have active receiving access to the selected unit.
3. Select an active unit that already has a confirmed `chain_unit_id`.
4. Select a participant from that company whose registration status is confirmed.

Every list, detail and PDF request repeats the company and unit checks on the
server. IDs submitted by the browser do not establish access. PDFs are stored
under `DJANGO_PRIVATE_MEDIA_ROOT` and streamed only through the authorized
document route; do not publish that directory through a static or public media
URL.

## Receipt data and contract-compatible encoding

- `Receipt.crop_year` keeps the readable value, for example `2026/2027`.
- `Receipt.crop_year_bytes32` keeps the UTF-8 bytes right-padded to 32 bytes.
- Weights and applied deductions are integer kilograms. The server calculates
  `net_weight_kg = gross_weight_kg - tare_weight_kg - all_deductions_kg` and
  rejects a result of zero or less.
- Classification percentages use `Decimal` input and are saved as hundredths of
  a percent in `moisture_bps`, `impurities_bps` and `damaged_grain_bps`. Thus
  `15.50%` is stored as `1550`, matching the Solidity `uint16` fields.
- The weighing ticket PDF is required; a classification report PDF is optional.
  Their Keccak-256 hashes are calculated over the exact uploaded bytes.
- The NF-e access key is stored separately from its PDF. Its 44 digits are
  Keccak-256 hashed for the contract's `taxInvoiceKeyHash`; the PDF has its own
  independent hash in `ReceiptDocument.file_hash`.
- PDF files are limited by `RECEIPT_DOCUMENT_MAX_PDF_SIZE`, defaulting to 10 MiB.
  The server checks the `.pdf` extension, size and PDF markers, then stores a
  random path instead of the user-provided filename.

The hash identifies the submitted bytes; it does not prove that the document's
contents or the physical load are accurate.

## Draft API

Draft endpoints are available for the frontend to wire in a later change.
They require the same receiving role and unit access as receipt creation:

- `GET /receipts/<company_id>/drafts/` lists drafts in accessible units.
- `POST /receipts/<company_id>/drafts/` creates a draft from multipart form data.
- `GET /receipts/<company_id>/<receipt_id>/draft/` returns a draft for editing.
- `POST /receipts/<company_id>/<receipt_id>/draft/` updates a draft from multipart form data.
- `POST /receipts/<company_id>/<receipt_id>/draft/delete/` deletes a draft.

The detail response contains saved form values and authorized document URLs, not
the PDF bytes. The existing private-document route continues to enforce unit
access when a caller opens a PDF.

Participant, unit and crop year are required. Weighing values and the weighing
ticket PDF form one group: if any part is supplied, all required weighing fields
and the ticket PDF must be complete. The classification report is optional.
The NF-e access key and NF-e PDF are another group and must be supplied
together. An omitted group on update keeps its existing draft data. Requests
must include the normal Django CSRF token.

Draft responses include the receipt ID, `draft` status and any non-blocking
invoice duplicate warnings. A repeated invoice key or PDF is reported to the
caller, but does not prevent submission because one NF-e may cover multiple
deliveries. A repeated weighing-ticket hash is blocked before wallet submission
and checked again by the contract.

Drafts are hidden from the existing complete-receipt list until the UI is
updated to expose draft editing. The current frontend has not yet been changed
to display a Save draft or Delete draft action.

## Atomic blockchain flow

1. The operator completes the participant, unit, crop year, weighing values,
   weighing-ticket PDF, NF-e key and NF-e PDF. An incomplete draft cannot be
   prepared for blockchain submission.
2. The server rechecks company and unit access, participant terms, active
   deployments, live receive permission, PDF hashes, NF-e key hash and the
   weighing-ticket hash. It also rejects a weighing-ticket hash already used
   by another local receipt or by the contract.
3. The server saves one immutable `ReceiptBlockchainAttempt` and one prepared
   `BlockchainTransaction` before the wallet prompt. It pins the network and
   contract addresses and changes the receipt out of `draft` state.
4. The receiving wallet submits one `registerCompleteReceipt` transaction.
   Its arguments include the participant, unit, crop year, weighing struct,
   NF-e access-key hash and exact NF-e PDF hash. The PDF files remain private in
   SaaS storage.
5. The server checks the RPC transaction against the saved sender, network,
   contract and calldata. Confirmation requires `LoadReceiptOpened`,
   `LoadReceiptConfirmed`, `ReceiptClassified`, `TaxInvoiceLinked` and
   `TaxInvoicePdfRecorded` from the same transaction, then verifies the
   deposit, used weighing-ticket hash and NF-e PDF hash at the event block.
6. Only after those checks does the SaaS mark the receipt confirmed and make it
   eligible for an issuance batch.

The contract call is atomic: a failed weighing or invoice validation reverts
the complete registration. The contract permits a repeated invoice key for
distinct deliveries; the SaaS warning is advisory. The SaaS now prepares and
confirms only this single-call registration flow.

## Issuance batch handoff

After the receipt transaction is confirmed, a user with the company's issuance
role and issuance access to that unit can open the receipt detail and create a
batch. The user does not need the receiving role to view the receipt or start a
batch. The next step uses the separately configured `TokenIssuanceBatches`
contract and checks the load, unit, audit, issuance permission and deployment
links against the same saved network as the receipt. See
[`issuance_batches/README.md`](../issuance_batches/README.md) for the batch and
participant approval flow.

## Recovery and deletion rules

Once the server prepares a blockchain attempt, the receipt is no longer a
deletable or editable draft. This happens before MetaMask opens so the exact
calldata remains available if the wallet rejects it or the send result becomes
uncertain. An explicit rejection keeps its failed attempt in history; retrying
creates a new attempt. An uncertain send must recover the same attempt and hash
and is never submitted automatically again.

Every blockchain write requires a verified wallet owned by the signed-in
receiver, active unit access and live receive permission in `UnitRegistry`. No
private key is stored or sent to Django. Reorganizations or event/state
mismatches mark the operation for review rather than showing it as confirmed.
