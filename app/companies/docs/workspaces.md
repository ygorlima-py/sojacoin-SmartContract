# Personal & Business Workspaces

`Company` models every tenant space via `Company.WorkspaceType` so individual users and multi-user companies share the exact same isolation, permission, and domain foreign-key architecture.

---

## 1. Workspace Modes & Database Invariants (`models.py`)

| Attribute | Personal Account (`WorkspaceType.PERSONAL`) | Business Account (`WorkspaceType.COMPANY`) |
| --- | --- | --- |
| `workspace_type` | `"personal"` (`Conta Pessoal`) | `"company"` (`Conta Empresarial`) |
| `personal_owner` | `OneToOneField` to `User` (`on_delete=PROTECT`, required) | Must be `None` |
| `cnpj` | Always `None` (arbitrary/fake CNPJs rejected in `clean()`) | Required, normalized 14-character CNPJ (`is_valid_cnpj`) |
| Team & Units | Blocked (`1` member only, `0` units/warehouses) | Multi-member teams, invitations, branches & warehouses |

### Enforced Constraints
- `uniq_company_non_empty_cnpj`: conditional `UniqueConstraint` on `cnpj` when `cnpj IS NOT NULL AND cnpj != ''`, allowing unlimited Personal Accounts with `cnpj=None` while guaranteeing globally unique corporate CNPJs.
- `company_workspace_identity_valid`: `CheckConstraint` requiring `(workspace_type='personal', personal_owner IS NOT NULL, cnpj IS NULL)` or `(workspace_type='company', personal_owner IS NULL, cnpj IS NOT NULL AND cnpj != '')`.
- `membership_role_null_grantor_admin_only`: `CheckConstraint` on `MembershipRole` allowing `granted_by=None` strictly for `role='administrator'` (used for founder bootstrap when creating a workspace).

---

## 2. Lifecycle Services (`app/companies/services/workspaces.py`)

All provisioning and upgrades execute inside `transaction.atomic()` and automatically attach a full founder `CompanyMembership` (`visibility_scope=ALL_UNITS`, all module flags `True`) plus active `MembershipRole.Role.ADMINISTRATOR` (`granted_by=None`) and `AccessChange` audit entries.

1. **`create_personal_workspace(user)`**
   - Atomically creates (or returns idempotently on concurrent calls) the user's sole Personal Account (`legal_name="Conta Pessoal"`, `cnpj=None`).
   - Invoked during self-service signup (`accounts/services/signup.py`).

2. **`create_business_workspace(user, legal_name, trade_name="", cnpj)`**
   - Normalizes and validates `legal_name` and `cnpj` (checking global CNPJ uniqueness).
   - Creates a `WorkspaceType.COMPANY` row with founder administrator membership.
   - Exposed via `CompanyCreateView` (`/companies/new/`, using `BusinessWorkspaceForm`).

3. **`migrate_to_business_workspace(membership, legal_name, trade_name="", cnpj, actor=None)`**
   - Uses `select_for_update()` on both `CompanyMembership` and `Company`.
   - Requires an active membership, active `ADMINISTRATOR` role, matching owner (`acting_user.pk == locked_membership.user_id`), active company, and `workspace_type == PERSONAL`.
   - Promotes the **same `Company` primary key** in place (`PERSONAL -> COMPANY`, clearing `personal_owner` and persisting corporate `legal_name`, `trade_name`, `cnpj`) so all producers, farms, plots, barter orders, CPRs, and trading contracts remain linked seamlessly.
   - Records `AccessChange.Action.WORKSPACE_MIGRATED` with before/after payloads.

---

## 3. UI & Guardrails Across Layers

- **Sidebar Switcher (`templates/includes/company_switcher.html`):**
  - Displays `Conta Pessoal` (titular name) vs corporate accounts (`Conta Empresarial` + company name), `Pessoal`/`Empresarial` badges in the dropdown, and `+ Criar conta empresarial`.
- **Account Details & Editing (`views.py`, `forms.py`):**
  - `CompanyDetailView`: for `PERSONAL`, displays user profile data (`Nome completo`, `E-mail`, `Telefone`, `Usuário`) with actions **Editar perfil** (`accounts:profile`) and **Migrar para Conta Empresarial** (`companies:migrate_to_business`). For `COMPANY`, displays `Razão social`, `Nome fantasia`, `CNPJ`, `Status`, and **Editar dados**.
  - `CompanyUpdateView` (`/companies/<company_id>/edit/`): redirects `PERSONAL` workspaces directly to `accounts:profile`; edits corporate accounts using `CompanyForm` (`legal_name`, `trade_name`, `cnpj`, preserving `active`).
- **Personal Account Guardrails (`403` / `ValidationError`):**
  - `CorporateAdministratorRequiredMixin` blocks `MemberCreateView`, `CompanyInvitationResendView`, and `UnitCreateView` with HTTP `403` inside Personal Accounts.
  - Secondary `CompanyMembership.clean()`, `Unit.clean()`, `CompanyInvitation.clean()`, `add_company_membership()`, `create_and_send_company_invitation()`, and `save_unit_registration()` independently reject corporate-only actions on `PERSONAL` workspaces.
