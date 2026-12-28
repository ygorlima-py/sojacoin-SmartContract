# Units, Warehouses & Local Registration Hashing

A `Unit` represents a corporate physical branch office or grain warehouse (`is_warehouse=True`) belonging to a Business Account (`WorkspaceType.COMPANY`). Personal Accounts cannot create units.

---

## 1. `Unit` Model & Constraints (`app/companies/models.py`)

- **Ownership & Identity:**
  - `company`: required `ForeignKey(Company, on_delete=PROTECT)`.
  - `name`: display name of the branch or elevator.
  - `code`: optional internal identifier; when omitted in `UnitForm`, `_resolved_internal_code()` derives `U-<cnpj>`. Unique per company (`uniq_company_unit_code`).
  - `cnpj`: normalized 14-character canonical identifier, globally unique (`unique=True`) and validated at both model/service and database constraint level (`unit_cnpj_canonical_format`).
  - `state_registration`: Inscrição Estadual (IE), normalized uppercase and included in `registration_hash`.
- **Structured Location & Map Point:**
  - `postal_code` (8 digits), `state` (`Unit.BrazilianState`), `municipality`, `neighborhood`, `street_address`, `address_number` (free text supporting rural references like `S/N` or `Km 12`).
  - Optional `latitude` / `longitude`: `unit_coordinates_both_or_none`, `unit_latitude_in_range` (`[-90, 90]`), `unit_longitude_in_range` (`[-180, 180]`).
  - `contact_email`, `contact_phone`.
- **Operational Flags & Future On-Chain Reference:**
  - `is_warehouse`: separates offices from warehouses that hold physical inventory (`receipts` nav requires active warehouses when applicable).
  - `active`: deactivating a unit blocks new operations while preserving historical records.
  - `registration_hash`: `0x`-prefixed `bytes32` Keccak-256 hex digest (`editable=False`).
  - `chain_unit_id`: optional `PositiveBigIntegerField`, unique per company when present (`uniq_company_chain_unit`).

---

## 2. Forms & Admin (`forms.py`, `admin.py`)

- **`UnitForm`** exposes identity, address, coordinates, contacts, `is_warehouse`, and `active` (on edits), but **never** exposes `company`, `registration_hash`, or `chain_unit_id`.
- **`CompanyUnitInline`** inside `CompanyAdmin` uses `CompanyUnitInlineForm`, which delegates persistence to `save_unit_registration` so admin-created units follow the exact same normalization and hash calculation.

---

## 3. Local Registration & Keccak-256 Hash (`services/unit_registration.py`)

`save_unit_registration(unit, cleaned_data)` runs the canonical local persistence sequence without performing RPC calls or creating blockchain transactions:

1. Rejects `PERSONAL` workspaces (`Contas pessoais não permitem cadastrar unidades ou armazéns...`).
2. Builds `normalize_unit_registration_data()`:
   - Composes a deterministic address string (`street_address`, `address_number`, `neighborhood`, `municipality - state`, `CEP XXXXX-XXX`).
   - Collects strictly the 5 canonical registration keys (`address`, `cnpj`, `code`, `name`, `state_registration`). Database IDs, timestamps, coordinates, contacts, `active`, and `chain_unit_id` are excluded.
3. Serializes sorted compact JSON (`separators=(",", ":")`, `sort_keys=True`) and computes Ethereum-compatible **Keccak-256** (`keccak256()`), storing `0x...` in `unit.registration_hash`.
4. Clears `chain_unit_id` on creation; preserves an existing `chain_unit_id` on local edits while rejecting edits to registration-hashed fields if an open `UnitRegistrationAttempt` is still awaiting confirmation.

### Views (`views.py`)
- `UnitListView` (`/companies/<company_id>/units/`): lists all units owned by `self.company`.
- `UnitDetailView` (`/companies/<company_id>/units/<unit_id>/`): filters strictly by `self.company` (`404` across companies).
- `UnitCreateView` (`/companies/<company_id>/units/new/`): protected by `CorporateAdministratorRequiredMixin` (`403` on Personal Accounts).
- `UnitUpdateView` (`/companies/<company_id>/units/<unit_id>/edit/`): protected by `CompanyAdministratorRequiredMixin`.

---

## 4. Legacy / Deferred On-Chain Reconciliation Hook

The local SaaS unit flow does not submit blockchain transactions directly. When future background reconciliation is used, `handle_unit_registered_event(transaction, event)` in `services/unit_registration.py` (and `manage.py reconcile_unit_registrations`) locks the unit and verifies `UnitRegistry`, `sender_address`, `code`, `registrationHash`, and `UnitRegistered` before assigning `Unit.chain_unit_id`.
