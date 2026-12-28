# Companies (`companies`) — Overview

The `companies` app is the multi-tenant backbone of the SojaCoin SaaS. Every operational module (`participants`, `geomonitoring`, `barter`, `receipts`, `dashboard`) isolates its queries and mutations through a validated `Company` + `CompanyMembership` pair managed by this app.

## Documentation Map

| File | Scope |
| --- | --- |
| [overview.md](overview.md) | Architecture overview, context resolution, navigation helpers, and URL map. |
| [workspaces.md](workspaces.md) | Personal Accounts (`PERSONAL`), Business Accounts (`COMPANY`), creation, migration, and guardrails. |
| [units.md](units.md) | Branches & warehouses (`Unit`), canonical CNPJ rules, local registration hashing, and reconciliation. |
| [permissions_and_roles.md](permissions_and_roles.md) | 2-axis permissions (`visibility_scope` + module flags), access mixins, `MembershipRole`, and `UnitAccess`. |
| [invitations_and_history.md](invitations_and_history.md) | Tokenized team invitations, acceptance/resending, Django Admin hooks, and immutable `AccessChange` history. |

---

## Core Data Models (`app/companies/models.py`)

| Model | Purpose |
| --- | --- |
| `Company` | Tenant workspace (`PERSONAL` single-owner or `COMPANY` corporate account with unique CNPJ). |
| `CompanyMembership` | Links a Django `User` to one `Company`, storing `visibility_scope`, module flags, and `active` state. |
| `MembershipRole` | Stores company-level roles (`administrator`, plus legacy `registration`/`receiving` for backwards compatibility). |
| `Unit` | Commercial branch or physical warehouse (`is_warehouse=True`) with normalized address, CNPJ, and Keccak-256 `registration_hash`. |
| `UnitAccess` | Scopes which units a member can view or operate on (`can_view`, `can_receive`, `can_issue`, `can_audit`, withdrawal flags). |
| `CompanyInvitation` | 7-day SHA-256-hashed email invite capturing initial scope, admin flag, module permissions, and unit grants. |
| `CompanyInvitationRole` / `CompanyInvitationUnitAccess` | Snapshot of roles and unit grants attached to a pending `CompanyInvitation`. |
| `AccessChange` | Append-only audit log (`ImmutableHistoryModel`) recording membership, role, unit-access, portfolio-transfer, and workspace-migration events. |

---

## Navigation & Context Resolution (`navigation.py`, `context_processors.py`)

- **Session preference is never authorization:** `companies.navigation.remember_company_selection` stores `active_company_id` in the session strictly for UI switcher convenience. Every company-scoped view receives `company_id` in the URL and revalidates active membership in the database.
- **Landing behavior:** `get_company_landing_url` routes authenticated members to `dashboard:home` for the selected `company_id`.
- **Context processor (`companies.context_processors.company_navigation`):** exposes UI-visibility flags (`company_memberships`, `selected_company_membership`, `has_multiple_companies`, `selected_workspace_is_personal`, `company_has_units`, `company_has_warehouses`, `can_browse_receipts_nav`, `can_manage_company`) across templates.

---

## URL Routes (`app/companies/urls.py`)

All routes except `invitation_accept` require an authenticated active account; company-scoped routes enforce active `CompanyMembership` via URL `company_id`.

| Route | Name (`companies:*`) | View | Access Requirement |
| --- | --- | --- | --- |
| `/companies/` | `list` | `CompanyListView` | Active account (auto-redirects when unambiguous or lists memberships). |
| `/companies/new/` | `create` | `CompanyCreateView` | Active account (creates a new Business Account). |
| `/companies/invitations/<token>/` | `invitation_accept` | `CompanyInvitationAcceptView` | Public token view (signs in existing email owner or registers new user). |
| `/companies/<company_id>/select/` | `select` | `CompanySelectView` | Active membership (`POST` switcher selection). |
| `/companies/<company_id>/` | `detail` | `CompanyDetailView` | Active membership (renders Personal vs Business summary). |
| `/companies/<company_id>/edit/` | `edit` | `CompanyUpdateView` | Active admin; Personal Accounts redirect to `accounts:profile`. |
| `/companies/<company_id>/migrate/` | `migrate_to_business` | `CompanyMigrateToBusinessView` | Active admin on `PERSONAL` workspace. |
| `/companies/<company_id>/members/` | `member_list` | `MemberListView` | Active membership (admins see full team; members see own row). |
| `/companies/<company_id>/members/new/` | `member_new` | `MemberCreateView` | `CorporateAdministratorRequiredMixin` (`403` on Personal Account). |
| `/companies/<company_id>/members/transfer/` | `portfolio_transfer` | `PortfolioTransferView` | `CorporateAdministratorRequiredMixin` (full atomic portfolio transfer `De -> Para`). |
| `/companies/<company_id>/invitations/<invitation_id>/resend/` | `invitation_resend` | `CompanyInvitationResendView` | `CorporateAdministratorRequiredMixin` (`POST`). |
| `/companies/<company_id>/members/<membership_id>/deactivate/` | `member_deactivate` | `MemberDeactivateView` | `CorporateAdministratorRequiredMixin` (`POST`, blocks self/last admin). |
| `/companies/<company_id>/members/<membership_id>/reactivate/` | `member_reactivate` | `MemberReactivateView` | `CorporateAdministratorRequiredMixin` (`POST`). |
| `/companies/<company_id>/members/<membership_id>/` | `member_detail` | `MemberDetailView` | Active membership (admins view & edit 2-axis permissions, deactivate/reactivate, and link to transfer; others view own). |
| `/companies/<company_id>/members/<membership_id>/roles/new/` | `member_role_new` | `MemberRoleCreateView` | Active admin (legacy direct role grant endpoint). |
| `/companies/<company_id>/members/<membership_id>/roles/<role_id>/revoke/` | `member_role_revoke` | `MemberRoleRevokeView` | Active admin (`POST`). |
| `/companies/<company_id>/members/<membership_id>/units/<unit_id>/access/` | `member_unit_access` | `MemberUnitAccessUpdateView` | Active admin (per-unit flag editor). |
| `/companies/<company_id>/history/` | `history` | `AccessHistoryListView` | Active admin (`50` entries/page, human-readable diffs). |
| `/companies/<company_id>/units/` | `unit_list` | `UnitListView` | Active membership. |
| `/companies/<company_id>/units/new/` | `unit_new` | `UnitCreateView` | `CorporateAdministratorRequiredMixin` (`403` on Personal Account). |
| `/companies/<company_id>/units/<unit_id>/` | `unit_detail` | `UnitDetailView` | Active membership (`404` across companies). |
| `/companies/<company_id>/units/<unit_id>/edit/` | `unit_edit` | `UnitUpdateView` | Active admin (`404` across companies). |
