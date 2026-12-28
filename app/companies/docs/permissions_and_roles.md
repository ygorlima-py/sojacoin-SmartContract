# Permissions, Roles & Access Isolation

The `companies` app enforces tenant isolation and user authorization on the server on every request. Menu filtering in templates is strictly cosmetic.

---

## 1. Company & Workspace Mixins (`app/companies/rules/company_access.py`)

Every company-scoped view loads its target `Company` via `company_id` in the URL:

1. `get_membership_for_user(user, company_id)`: requires an authenticated user and an **active** `CompanyMembership`; raises `404` otherwise (preventing cross-company enumeration).
2. **`CompanyContextMixin` / `CompanyAccessMixin`**: requires an active user account (`ActiveAccountRequiredMixin`) and valid membership; updates `active_company_id` session preference only after DB validation succeeds.
3. **`ActiveCompanyRequiredMixin`**: sets `require_active_company = True`, raising HTTP `403` (`PermissionDenied`) if `company.active` is `False`.
4. **`CompanyAdministratorRequiredMixin`**: requires an active `MembershipRole.Role.ADMINISTRATOR` role (`403` otherwise).
5. **`CorporateAdministratorRequiredMixin`**: requires active administrator **and** `company.workspace_type == Company.WorkspaceType.COMPANY`, raising `403` for corporate-only endpoints (invitations, team creation, unit creation) inside Personal Accounts.

---

## 2. Unified 2-Axis Member Permissions (`app/companies/rules/permissions.py`)

Instead of rigid job titles, team permissions are structured around two explicit axes configured on `CompanyMembership` (both when inviting via `CompanyInvitationForm` and when editing via `MemberPermissionsForm` / `MemberDetailView`):

### Axis 1 — Record Visibility (`CompanyMembership.visibility_scope`)
- `ALL_UNITS` (`"all_units"` — *Tudo da empresa*): member sees all units and records inside the company. Active administrators always resolve to `ALL_UNITS` via `effective_visibility_scope(membership)`.
- `SELECTED_UNITS` (`"selected_units"` — *Só das unidades marcadas*): member only sees records linked to units where they have an active `UnitAccess` row (`get_assigned_unit_ids(membership)`).
- `OWN_RECORDS` (`"own_records"` — *Só registros sob sua responsabilidade*): member only sees records where `responsible_user_id == membership.user_id`.

Reusable queryset & object guards in `permissions.py`:
- `get_accessible_units(membership, active_only=True, warehouses_only=False)`
- `visible_queryset_for_membership(queryset, membership, unit_field="unit_id", owner_field="responsible_user_id")`
- `visible_participants_for_membership(membership, queryset=None)`
- `can_membership_see_record(...)` and `can_membership_see_participant(...)`
- `resolve_unit_for_membership(membership, submitted_unit)`: validates/auto-resolves the owning branch `Unit` on creation (supports `None` in unitless `OWN_RECORDS` / Personal Accounts).

### Portfolio Ownership & Transfers (`app/companies/services/ownership.py`)
- `responsible_user` defaults from `created_by` at creation, keeping `created_by` immutable for audit and leaving `unit` unchanged during reassignments.
- Only active `ADMINISTRATOR` members in `WorkspaceType.COMPANY` Business Accounts can assign `responsible_user` on creation/edit (`resolve_assigned_responsible_user`, `resolve_form_responsible_user`), cascade producer transfers (`transfer_participant_portfolio`), or execute full member-to-member portfolio transfers (`transfer_user_portfolio` via `PortfolioTransferView` at `/companies/<company_id>/members/transfer/`).
- Non-administrators (including `SELECTED_UNITS` / `OWN_RECORDS` staff) and Personal Accounts (`WorkspaceType.PERSONAL`) never see ownership selectors or transfer actions and receive `403 PermissionDenied` on corporate transfer endpoints or tampered `responsible_user` POST payloads.

### Axis 2 — Operational Module Flags (`MODULE_PERMISSION_SPECS`)
- `can_manage_producers` — *Cadastrar e editar produtores*
- `can_manage_orders` — *Fazer pedidos*
- `can_manage_cprs` — *Fazer CPR*
- `can_manage_contracts` — *Fazer contratos com trading*
- `can_receive_grains` — *Receber grãos no armazém (NF-e e romaneio)*

Checked via `has_module_permission(membership, flag_name)` and `require_module_permission(user, company_id, flag_name)`:
- Active `ADMINISTRATOR` members automatically pass every module check.
- Legacy `MembershipRole.Role.REGISTRATION` and `MembershipRole.Role.RECEIVING` roles remain mapped cleanly for backwards compatibility with pre-existing rows (`_LEGACY_REGISTRATION_MODULES` and `can_receive_grains`).

---

## 3. Atomic Permission Updates (`services/access_history.py` -> `update_member_permissions`)

When an administrator saves `MemberPermissionsForm` in `MemberDetailView`:
- Prevents an administrator from removing their own admin access (`"Você não pode remover seu próprio acesso de administrador."`).
- Prevents revoking the last active administrator in the company (`"A empresa precisa manter pelo menos um administrador ativo."`).
- Validates selected `Unit` records belong to the same company and are active (or already linked).
- Forces `ALL_UNITS` and all module flags to `True` when `is_admin=True`.
- Syncs `MembershipRole.Role.ADMINISTRATOR`, revokes any obsolete legacy roles removed from the simplified UI, and creates/updates/deactivates `UnitAccess` rows (setting `can_view=True` and `can_receive=bool(can_receive_grains and unit.is_warehouse)`).
- Appends an `AccessChange` diff entry whenever the permission snapshot changed.

---

## 4. Legacy Role & Granular Unit Rules (`role_access.py`, `unit_access.py`)

- `role_access.py` (`require_company_action`, `require_administrator_access`, `require_registration_access`, `require_receiving_access`, `require_role_grant_access`) bridges older action constants (`CompanyAction.*`) to both `has_module_permission()` and `MembershipRole`, while guaranteeing administrators and HQ all-unit receivers can operate across active company units.
- `unit_access.py` (`get_unit_for_membership`, `require_active_unit`, `require_unit_access`) enforces company scoping, active unit state, and active `UnitAccess` flags (`can_view`, `can_receive`, `can_issue`, `can_audit`, `can_authorize_withdrawal`, `can_complete_withdrawal`).
- `MembershipRole` enforces non-self role grants (`granted_by != membership.user` whenever `granted_by` is set; `granted_by=None` is strictly restricted by DB `CheckConstraint` to founder `administrator` bootstrap).
