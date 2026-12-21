# SojaCoin

[**English**](README.md) | [Português](README.pt-BR.md)

SojaCoin connects soybean warehouse operations to an EVM blockchain. The application manages company units and role-segregated operators, audits, participant onboarding and terms, physical soybean receipts with optional OCR extraction, SJC token issuance batches, and physical withdrawal redemptions (including authorization, settlement/burn, cancellations, and post-deadline arbitration). It is designed for the Brazilian agricultural market and demonstrated on BNB Smart Chain Testnet (and local Anvil).

**One SJC represents 60 kg of recorded net soybean weight.** The token has six decimal places (`1000000` minimal units = `1.000000 SJC`, and `1` minimal unit = `60 mg`). Blockchain records make submitted information traceable; they do not independently verify the physical inventory or establish legal rights over it.

## What the application does

1. **Company, units, and role-based on-chain permissions:** A company administrator creates warehouse units, registers them on-chain, invites or assigns staff across segregated roles (**Administrator**, **Registration**, **Receiving**, **Issuance**, **Auditor**, **Withdrawal authorizer**, and **Withdrawal completer**), and grants verified employee wallets unit-level permissions on `UnitRegistry` via guided onboarding.
2. **Unit stock audits:** The administrator assigns an auditor wallet on-chain (`setUnitAuditor`). The auditor drafts inventory reports, compares against the live blockchain stock, attaches a report PDF, and records `recordUnitAudit` on-chain.
3. **Participant onboarding & terms:** The company publishes a terms PDF, proposes a participant's registration on-chain, and sends a public acceptance link so the participant connects their wallet and confirms acceptance.
4. **Soybean receiving (`receipts`):** A receiving employee records load weighing data, deductions, a weighing ticket PDF, and an outbound/inbound NF-e PDF (with optional OpenRouter OCR field extraction), and registers the receipt atomically on-chain.
5. **SJC issuance (`issuance_batches`):** An issuance employee groups confirmed receipts into an issuance batch with an approval deadline. The participant reviews the link and signs one transaction that approves the batch and issues SJC tokens.
6. **Physical withdrawal & token burn (`redemptions`):**
   - **Request:** A redemption request is prepared for the holder (or public link), who signs `requestRedemption` via MetaMask to lock SJC in escrow.
   - **Warehouse authorization & completion:** An authorizer wallet calls `authorizeWithdrawal`, reserving physical unit inventory. A **distinct** completer wallet uploads the return NF-e PDF (with optional OCR extraction for the 44-digit access key and net kg, and uniqueness enforcement on NF-e key/hash) and optional weighing ticket PDF, calling `completeWithdrawal` to burn delivered SJC, reduce unit inventory, and return any remainder SJC as change to the holder.
   - **Cancellations & arbitration:** Pending requests can be canceled locally before chain submission or on-chain via `cancelRequest` (by the holder or an authorized operator with a mandatory reason). Authorized withdrawals can be canceled before delivery via `cancelAuthorizedWithdrawal` (requiring a mandatory audit reason and returning 100% of SJC). Backend logic and routes are also implemented for `resolveAsArbitrator` after the 7-day `WITHDRAWAL_PERIOD` window (arbitration UI pending).
7. **Geospatial & satellite monitoring (`geomonitoring`):** Off-chain farm and field-plot monitoring per company using PostGIS and Google Earth Engine. Tracks local socioenvironmental compliance (IBAMA, SICAR/CAR, PRODES, FUNAI, ICMBio), weekly Sentinel-2 optical indices (`NDVI`, `NDMI`, `NDRE`, `EVI`, `BSI`, `NBR`), Sentinel-1 SAR radar, annual MapBiomas / EUDR land-use history, multi-season comparisons, and on-demand pixel-level vigor maps queued asynchronously via Celery and Redis (with `django-celery-beat` schedules managed in Django Admin).

PDF files are stored privately by the application in `app/private_media/`. The smart contracts store Keccak-256 hashes of PDFs and NF-e access keys rather than raw PDF bytes.

## Requirements

- Python **3.14** and [uv](https://docs.astral.sh/uv/getting-started/installation/).
- Node.js and npm for the Tailwind CSS v4 frontend build.
- [Foundry](https://getfoundry.sh/introduction/installation/) for Anvil and contract tests.
- A browser with MetaMask or another compatible browser wallet. Use separate test accounts for the contract owner/company administrator, receiver, issuer, auditor, withdrawal authorizer, withdrawal completer, and participant.
- Optional: `OPENROUTER_API_KEY` and `OPENROUTER_OCR_MODEL` in `app/.env` to enable PDF OCR extraction on weighing tickets and NF-e documents.
- Optional (for geospatial monitoring): Docker / PostgreSQL + PostGIS, Redis + Celery worker/beat, and Google Earth Engine service account credentials (`GEE_SERVICE_ACCOUNT_EMAIL`, `GEE_PRIVATE_KEY_PATH`) in `app/.env`.
- Git to clone the repository.

## Run the application

From a terminal, clone the repository and install the application dependencies:

```bash
git clone https://github.com/ygorlima-py/sojacoin-SmartContract.git
cd sojacoin-SmartContract/app
uv sync
npm ci
npm run css:build
uv run python manage.py migrate
uv run python manage.py createsuperuser
uv run python manage.py runserver 127.0.0.1:8001
```

Keep this terminal open. Visit **http://127.0.0.1:8001/admin/** and sign in with the superuser just created. The regular application login is at **http://127.0.0.1:8001/accounts/login/**. To use port 8000 instead, run `uv run python manage.py runserver` and replace `8001` in the URLs.

The database is `app/db.sqlite3`; private uploads are stored in `app/private_media/`. These files are local and are not included in the repository. Run `migrate` again after pulling changes that add migrations. The default Django configuration is for local development, not production.

## Prepare a local blockchain

In a second terminal, start Anvil and keep it running:

```bash
anvil --chain-id 31337 --state /tmp/sojacoin-anvil.json
```

Anvil listens at `http://127.0.0.1:8545` and prints funded test accounts and their private keys. These keys are public test credentials: use them only on the local chain. The state file preserves the chain when Anvil exits normally; keep the Django database and private uploads as well if you want to resume the same demonstration.

Add a custom network to MetaMask with RPC URL `http://127.0.0.1:8545`, chain ID `31337`, and currency symbol `ETH`. Import the Anvil test accounts you need and select the owner account for deployment. MetaMask and Django must reach the same Anvil instance. If Anvil is reset but MetaMask still has activity from the old chain, clear the local network's activity/nonce data in MetaMask.

Alternatively, configure BNB Smart Chain Testnet (chain ID `97`) in MetaMask and Django, using an accessible testnet RPC. Each wallet that sends a transaction needs testnet BNB for fees.

## First-time company and contract setup

1. In Django Admin, create an active **Company** and an active user for the company administrator under **Users** (or invite/onboard via the SaaS setup). Use a valid test CNPJ for the company.
2. Under **Company memberships**, create an active membership linking that user to the company and grant the **Administrator** role (`granted_by` cannot be the same user). A Django superuser alone does not automatically have a company membership or company role.
3. Under **Blockchain → Networks**, create an active network with the same chain ID and RPC as the wallet: `31337` and `http://127.0.0.1:8545` for local Anvil, or `97` and the selected RPC for BNB Testnet.
4. Under **Blockchain → Deployment processes**, start a deployment for the company and network, entering the public address that will own `SojaCoin` and `UnitRegistry`. Follow the [deployment steps below](#deploy-and-link-the-contracts).
5. Sign in to the SaaS as the company administrator, select the company under **Companies**, and create a unit under **Units**. Register it on the blockchain from its detail page with the `UnitRegistry` owner wallet, then confirm the transaction.
6. Create or invite staff users, assign their company roles (**Receiving**, **Issuance**, **Auditor**, **Withdrawal authorizer**, **Withdrawal completer**, **Registration**) and grant access to the unit. Each employee verifies their wallet under **My profile → My wallet**. From the unit page (or via the guided prompt after saving unit access), the administrator grants each verified wallet its on-chain permissions using the `UnitRegistry` owner wallet.
7. Under **Companies → Units → open unit → Audit**, assign an auditor wallet (`setUnitAuditor`) and submit a physical inventory audit report (`recordUnitAudit`). Every active unit must have a current audit (within 60 days) for issuance and withdrawal authorization.

The full deployment procedure is documented in the [blockchain app README](app/blockchain/README.md#how-to-run-the-local-deployment-flow).

### Deploy and link the contracts

1. In MetaMask, select the owner wallet and the same network configured in Django Admin. Make sure the wallet has native test currency for deployment fees.
2. Open **Blockchain → Deployment processes → Start deployment** in Django Admin. Select the company and network, enter the owner's public address and start the process.
3. On the process page, click **Connect wallet and deploy** for the available contract. Confirm the request in MetaMask, then click **Check confirmation**. Wait until the contract is confirmed before proceeding to the next available step.
4. Repeat until all **nine contracts** are confirmed. Their addresses appear in the process and in the contract records in Django Admin. The application prepares each contract and its constructor arguments; no manual constructor input is needed in MetaMask.
5. In **Contract links setup**, click **Configure link** for `UnitRegistry` and confirm the transaction. Check its confirmation, then repeat for `TokenIssuanceBatches`. Both links must be confirmed before the deployment is ready.

This requires **11 transactions** in total: nine deployments and two configuration calls. If the wallet returns a transaction hash but the application cannot confirm it yet, use the existing confirmation or hash-recovery control rather than submitting a second transaction.

## Walk through the flows

1. **Participants:** As the company administrator, publish a test terms PDF under **Company → Manage terms**, register a participant with name, email and public wallet, propose their registration on-chain, and send the public acceptance link so they sign and confirm acceptance.
2. **Receipts:** Sign in as the receiving employee. Under **Receipts**, create a receipt with the confirmed participant, authorized unit, crop season, weights, deductions, NF-e key, and PDFs (with optional OCR auto-fill), then register it on-chain.
3. **Issuance:** Sign in as the issuance employee. Under **Issuances**, select confirmed receipts and create a batch with an approval deadline, then generate/send the participant approval link. The participant opens the link and confirms **Approve and receive tokens** (`SJC`, 6 decimals).
4. **Redemptions (Physical withdrawal):**
   - Create a redemption request under **Redemptions** and share/open the participant request link so the holder signs `requestRedemption` via MetaMask.
   - A **Withdrawal authorizer** signs `authorizeWithdrawal` on the unit (or cancels the request via `cancelRequest` with a mandatory reason).
   - After loading, a **distinct Withdrawal completer** attaches the return NF-e PDF (with optional OCR extraction and duplicate NF-e protection) and optional weighing ticket PDF, and signs `completeWithdrawal` to burn the delivered SJC and return any unused SJC to the holder.
   - Before delivery, a unit authorizer can still cancel an authorized withdrawal via `cancelAuthorizedWithdrawal` (with a mandatory reason) to release the reservation and return 100% of the SJC.

The local URLs above work on the computer running Django. On another device, `127.0.0.1` points to that device itself. Remote testing requires setting `PARTICIPANT_PUBLIC_BASE_URL` and an accessible RPC; see the [participant link documentation](app/participants/README.md#public-link-and-phone-testing).

Contract changes require compiling and updating the application's packaged ABI and bytecode before a new SaaS deployment. Previously deployed contracts and their on-chain state do not update automatically.

## Project structure and documentation

- [`app/`](app/) — Django application, Tailwind frontend build, templates, and EN/PT-BR translations (`app/README.md`).
- [`app/accounts/`](app/accounts/README.md) — user authentication, profiles, and wallet verification.
- [`app/audits/`](app/audits/README.md) — unit auditor assignments and inventory audit reports.
- [`app/blockchain/`](app/blockchain/README.md) — networks, contract deployments, and transaction lifecycle.
- [`app/companies/`](app/companies/README.md) — companies, units, invitations, staff roles, and unit wallet permissions.
- [`app/dashboard/`](app/dashboard/README.md) — company overview metrics and operational shortcuts.
- [`app/geomonitoring/`](app/geomonitoring/README.md) — off-chain PostGIS compliance, Sentinel-2/SAR satellite monitoring, MapBiomas/EUDR history, on-demand GEE vigor tile maps, and Celery/Beat background jobs.
- [`app/integrations/`](app/integrations/) — OpenRouter structured PDF OCR extraction and Google Earth Engine satellite/tile connectors.
- [`app/issuance_batches/`](app/issuance_batches/README.md) — receipt-backed batches and token issuance.
- [`app/participants/`](app/participants/README.md) — participant registration, terms, and public acceptance links.
- [`app/receipts/`](app/receipts/README.md) — soybean load receipts, documents, and on-chain registration.
- [`app/redemptions/`](app/redemptions/) — SJC redemption requests, authorizations, return NF-e settlement/burn, cancellations, and arbitration backend.
- [`contracts/`](contracts/README.md) — Solidity contracts and Foundry walkthrough ([Português](contracts/README.pt-BR.md)).
- [Contract architecture](contracts/docs/arquitetura.md) — Portuguese design documentation.

The interface supports Portuguese (`pt-br`) and English (`en`). See the [application README](app/README.md) for frontend builds and translations.

## License

SojaCoin is available under the [MIT License](LICENSE).
