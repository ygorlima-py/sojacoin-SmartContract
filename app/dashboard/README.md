# Dashboard

The company dashboard is the landing page after a new member accepts an
invitation. It also checks existing memberships, so a member who has not yet
verified a wallet sees the same onboarding prompt on a later visit.

## Wallet onboarding

`WalletOnboardingView` serves the HTMX fragment at
`/dashboard/<company_id>/wallet-onboarding/`. The dashboard requests it when the
page loads. The view authorizes the company through `CompanyAccessMixin` and
skips the prompt when the account already has an active verified wallet link.

The network comes from confirmed `UnitRegistrationAttempt` records for active
units assigned to the member. One network enables the wallet action. No
registered network or multiple networks shows a short explanation and disables
the action; the browser never chooses a chain on the member's behalf.

The browser reuses the account endpoints to create and verify a short-lived
`WalletVerificationChallenge` with `personal_sign`. This is an off-chain
signature. The success state is rendered only after the dashboard confirms that
the challenge was consumed for the signed-in user, that user's wallet link is
verified, and the challenge uses the resolved chain. No private key is sent to
Django and no blockchain transaction is created.

Closing the prompt suppresses it for the current browser session. Successful
verification is retained by the existing `UserWallet` record, so the prompt
does not return after a later login.

Run the focused tests from `app/` with:

```sh
.venv/bin/python manage.py test dashboard.tests
```
