# Team Invitations & Immutable Access History

Business Accounts onboard staff through tokenized invitations (`CompanyInvitation`) and track every access change in an append-only audit ledger (`AccessChange`).

---

## 1. Team Invitations (`services/invitations.py`, `services/invitation_acceptance.py`)

### Security & Storage Invariants (`CompanyInvitation`)
- Only a **SHA-256 hex digest** (`token_digest`) is stored in the database; the raw URL token (`secrets.token_urlsafe(32)`) is sent in the invitation link and never persisted.
- Invitations expire after **7 days** (`INVITATION_VALIDITY = timedelta(days=7)`).
- `uniq_pending_invite_email` guarantees at most one active `PENDING` invitation per `(company, email)`. Sending a new invite automatically expires any past-due pending row first, but never silently invalidates an unexpired pending invite.
- `CompanyInvitation.clean()` and service functions reject `PERSONAL` workspaces.

### Sending & Resending (`MemberCreateView`, `CompanyInvitationResendView`)
- Protected by `CorporateAdministratorRequiredMixin` (`403` on Personal Accounts).
- `CompanyInvitationForm` captures email + the 2-axis permission selection (`visibility_scope`, `is_admin`, `units`, and the 5 module flags).
- Rejects inviting inactive companies, one's own email, or emails that already hold a `CompanyMembership` in the same company.
- Stores `CompanyInvitation`, optional `CompanyInvitationRole` rows, and `CompanyInvitationUnitAccess` snapshots, then prints/sends the invite via `send_company_invitation_email` (console email backend in local dev).
- **`resend_company_invitation`**: rotates the raw token (`token_digest`), invalidates the old link, preserves the original `expires_at` and selected permissions, and updates `email_sent_at`.

### Accepting (`/companies/invitations/<token>/`, `CompanyInvitationAcceptView`)
- `get_company_invitation(token)` locks the invitation row and transitions expired `PENDING` invites to `EXPIRED` atomically.
- **If the invited email already has an account:** the user must authenticate with that exact account (`_has_invited_email`); creating a duplicate account for the same email is blocked.
- **If the email has no account yet:** renders `CompanyInvitationAcceptanceForm` (`full_name`, optional `phone`, `username`, `password1`, `password2`; `email` stays read-only from the invitation).
- `accept_company_invitation()` locks the row, verifies the company is active (`COMPANY` workspace) and the original inviter is still an active `ADMINISTRATOR`, creates the `User` if needed, provisions `CompanyMembership` + roles + `UnitAccess` grants + `AccessChange` rows (`actor=invitation.invited_by`), and marks the invitation `ACCEPTED` in one transaction.
- Signs in newly created users and redirects to the company dashboard (`get_company_landing_url`).

---

## 2. Adding Existing Members Directly (`services/membership.py`)

`add_company_membership(company, user, actor)` validates an active `COMPANY` workspace, active target account, and uniqueness (`uniq_company_membership_user`), creating an active `CompanyMembership` and recording `AccessChange.Action.MEMBERSHIP_GRANTED`.

Business Account Administrators can also deactivate (`deactivate_membership`, `MemberDeactivateView`) or reactivate (`reactivate_membership`, `MemberReactivateView`) individual members from `MemberDetailView` without deleting audit trails, Personal Accounts, or company records, while blocking self-deactivation and protecting the last active company administrator.

---

## 3. Immutable Access History (`AccessChange`, `services/access_history.py`, `admin.py`)

### Append-Only Model Protection (`ImmutableHistoryModel`)
- Overrides `save()` to reject updates (`not self._state.adding`) and calls `full_clean()`.
- Overrides `delete()` and uses `ImmutableHistoryQuerySet` to raise `ValidationError` on individual `.delete()`, `.update()`, and bulk `.delete()` / `.update()` / `.bulk_update()`.
- `AccessChange.Action` tracks:
  - `MEMBERSHIP_GRANTED`, `MEMBERSHIP_REVOKED`
  - `ROLE_GRANTED`, `ROLE_REVOKED`
  - `UNIT_ACCESS_UPDATED`
  - `WALLET_PERMISSION_UPDATED`
  - `WORKSPACE_MIGRATED`
  - `PORTFOLIO_TRANSFERRED`

### Django Admin Audit Hooks (`app/companies/admin.py`)
- `CompanyMembershipAdmin`, `MembershipRoleAdmin`, and `UnitAccessAdmin` disable deletion (`has_delete_permission = False`), lock immutable target relations after creation, and append `AccessChange` rows inside `save_model()` whenever assisted edits occur in Admin.
- `AccessChangeAdmin` is completely read-only (no add, change, or delete permissions).

### Consulting History (`AccessHistoryListView`)
- Served at `/companies/<company_id>/history/` under `CompanyAdministratorRequiredMixin`, paginated at 50 rows per page.
- Translates stored `previous_value` and `new_value` JSON snapshots into plain Portuguese/localized labels (`Visibilidade`, module flags, `Concedida` / `Não concedida`, unit flags, workspace migration, portfolio transfers) without exposing raw JSON keys in templates.
