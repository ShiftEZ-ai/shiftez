# ShiftEZ

Open-source, multi-tenant shift & rota planning and CP-SAT auto-scheduling system.

ShiftEZ is built to support any organisation across sectors—including clinical departments, operations teams, and shift-based workplaces—without hard-coding institution, industry, specialty, clinic, or rank specifics. Rules, staffing structures, roles, preferences, fairness ledgers, and approval workflows are stored as data.

## Features

- **Sector- and department-agnostic scheduling** — Configure people, roles, skills, locations, duty/shift types, rotations, and versioned rules per organisation or department.
- **CP-SAT auto-scheduling** — Generates rotas with OR-Tools CP-SAT while evaluating fairness, staff preferences, and staffing coverage, and reports solver status verbatim (`OPTIMAL`, `FEASIBLE`, `INFEASIBLE`, `UNKNOWN`).
- **Desktop planner & mobile daily view** — Desktop UI for configuration, rule authoring, review, approval, and auto-scheduling; mobile-friendly view for daily staff essentials (personal schedule, duties and permitted colleague contacts, inbox/announcements, leave requests, swaps, and calendar sync).
- **Audited governance** — Versioned rules with propose/approve/activate separation, undo support, and immutable audit events.

## Core Safety & Architecture

- **Mandatory safety rules** — Safety rule kinds in `ALWAYS_MANDATORY_KINDS` (including clinical duty-run rest and consecutive duty limits) are strictly enforced as hard constraints and can never be weakened to advisory.
- **Strict multi-tenant isolation** — Organisations are isolated tenants backed by per-transaction tenant scoping, composite tenant foreign keys, and PostgreSQL row-level security (`packages/contracts/tenancy.py`).
- **Append-only migrations** — Schema changes follow expand/contract discipline using Alembic (`migrations/`), protecting live production data during upgrades.
- **Single-source contracts** — Python schemas in `packages/contracts/schemas.py` generate the TypeScript types in `apps/web/src/generated.ts` with zero runtime frontend CDN or npm dependencies.

## Stack

- **Backend & Worker:** Python (`>=3.12,<3.14`), FastAPI, SQLAlchemy, Alembic, OR-Tools CP-SAT (`apps/api`, `apps/worker`, `packages/domain`, `packages/contracts`)
- **Frontend:** Vanilla TypeScript compiled with `tsc` and bundled with `esbuild` (`apps/web`, Node.js `>=22,<25`)
- **Database:** PostgreSQL (production) / SQLite (local development and fast tests)

## Local Development Quickstart

### Prerequisites

- Python `3.12` or `3.13` (`3.13` on Linux x86-64 for the full install command below)
- Node.js `22`–`24`

### 1. Install dependencies

```bash
python3.13 -m venv .venv && . .venv/bin/activate
npm ci --ignore-scripts
pip install --require-hashes -r requirements/build.lock -r requirements/test.lock -r requirements/postgres.lock -r requirements/policy.lock -r requirements/hosted-lint.lock
```

`policy.lock` (PyYAML, which the fast test suite imports) and `hosted-lint.lock` (Ruff) pin only Linux x86-64 wheels, PyYAML's for Python 3.13. On another platform or Python 3.12, leave these two out and install PyYAML and Ruff separately, at the versions the two files name.

### 2. Build the frontend

```bash
npm run build
```

### 3. Initialize a local database

Create the SQLite database (`var/rota.db` by default) with a small fictional department and its accounts (development only):

```bash
python scripts/manage.py init-demo
```

The sign-in names (such as `admin`, `coordinator` and `staff`) and their generated passwords are in `.run/demo-credentials.json`.

For the tables alone, run `python scripts/manage.py migrate` instead. It creates no account, so nobody can sign in.

### 4. Start the API and worker

```bash
python scripts/dev.py
```

The development server listens on `http://127.0.0.1:8000` (pass `--port <port>` to change it) and runs both the FastAPI app and the background worker in the foreground.

After modifying shared contracts in `packages/contracts/schemas.py`, regenerate the TypeScript definitions:

```bash
npm run contracts
```

## Synthetic Departments

Seed a fictional department of any size and shape into a fresh local instance (steps 3 and 4 above), for manual checks:

```bash
python -m scripts.golden_department --local http://127.0.0.1:8000 --size m --shape multi-site --seed 7
```

- **Size:** `s` (20 people), `m` (60), `l` (160) or `xl` (480, with a year of published history).
- **Shape:** `clinic` in any size, or `round-the-clock`, `multi-site`, `trainee-heavy`, `service-desk` (not clinical) and `rtl-clock-change` in `s` or `m`. The last one needs `python scripts/manage.py init-demo --timezone America/New_York`.
- **Seed:** `0` is the reviewed set, another number varies it, and `random` draws one. The seed is printed, so the same options repeat the set exactly.

Use a fresh demo database for each set. The seeder waits whenever the server's rate limit asks, so `xl` takes several minutes. Tests use the same sets through `seed_synthetic(h, size, shape, seed)` in `tests/synthetic_departments.py`.

## Running Tests & Checks

```bash
# TypeScript typecheck + contract sync check
npm run check

# Individual frontend checks
npm run typecheck
npm run build

# Python lint
python -m ruff check --select F821,F822,F823 .

# Fast test suite (excludes browser and PostgreSQL-only tests)
python -m pytest tests -m "not (browser or postgres or cpu_budget or wall_benchmark)"

# Single test file
python -m pytest tests/test_data_safety.py -m "not (browser or postgres or cpu_budget or wall_benchmark)"
```

PostgreSQL integration tests (`-m postgres`) create and drop databases, schemas and roles. Point `TEST_POSTGRES_URL` (`postgresql+psycopg://…`) at a disposable server, and set `ROTA_ALLOW_DISPOSABLE_TEST_DB=yes` and `ROTA_ALLOW_TEST_ROLES=yes`. End-to-end UI tests (`-m browser`) need `python -m playwright install --with-deps chromium` once.

## Self-Hosting with Docker Compose

A hardened production Compose definition is provided in [infra/compose.yml](infra/compose.yml), running:

- `db` — PostgreSQL. Create the roles `rota_migrator`, `rota_app` and `rota_worker` yourself, and apply the grants in `infra/database-roles.sql` after every migration
- `api` — FastAPI application (`apps.api.main:app`), plus optional `api-next` (`swap` profile) for rolling restarts
- `worker` — Background scheduling and notification worker (`apps.worker.main`)
- `migration` — One-shot migration runner (`ops` profile). By default it only checks (`check-migrations`); run it with `python scripts/manage.py migrate` to upgrade
- `edge` — Reverse proxy and TLS termination, with your own Caddyfile. No service publishes a host port

Container images are published on annotated release tags (`vX.Y.Z`) to `ghcr.io/shiftez-ai/shiftez-public` and pinned by SHA-256 digest in deployment configuration.

All environment files, database URLs, encryption keys, TLS certificates, and backup schedules live outside this repository on the deployment host. Never commit secrets or real tenant data to git.

### Organisation storage region

A deployment declares one storage region. Leave both variables unset on an existing single-region installation to use the opaque key `default`. To declare a named region, supply both values consistently to the API, worker and setup commands. For example, a deployment whose storage is in `north-1` can use

```sh
export ROTA_STORAGE_REGION=north-1
export ROTA_DATA_REGIONS='[{"key":"north-1"},{"key":"south-2"},{"key":"retired","enabled":false}]'
```

Use public, unique keys of 1–64 lowercase ASCII letters, digits or interior hyphens. Keep hostnames, account identifiers and secrets out of keys. Each row has a `key`, an optional boolean `enabled` (defaults to true) and an optional `providers` array (defaults to empty). Startup rejects partial configuration, invalid rows and missing or disabled storage keys.

Bootstrap and initial seeding record the deployment key. On `POST /api/platform/organisations`, omitting `data_region` or passing null selects this same key. An explicit key must be enabled and match storage, including on retries. Earlier organisations with no recorded key inherit deployment storage without a database rewrite. Organisation administrators can read the effective key on `GET /api/organisation`. Operator organisation responses include the same fields. A matching assignment reports `data_region_constraint=deployment_storage`. If a recorded key conflicts with storage, reads return `incompatible` and a null key, and creation replay fails. Verify the deployment configuration before proceeding.

When the stored key conflicts with deployment storage, the API refuses schedule downloads, publication reports, diagnostics, quotas, audit downloads, calendar subscriptions, email draft files, feedback screenshots and bulk staff invitation files. The response is HTTP 409 (`INCOMPATIBLE_DATA_REGION`) without either key. This includes conditional calendar requests. Ordinary application reads and administration remain available.

The API checks the current organisation of the signed-in department before parsing multipart Score Check uploads and leave spreadsheets, since parsing can use temporary files. Leave previews do not retain the spreadsheet. The API rechecks storage in the transaction that creates a Score Check import or adds files, including legacy uploads. Feedback submissions with or without screenshots use the same check before duplicate matching. A mismatch returns the same 409 without saving a file or report, queueing extraction, counting a duplicate or notifying the reporter. Retries and command status requests recheck storage before returning a saved submission result.

This check covers tenant uploads at the application boundary. It does not control request buffering by proxies or servers, installation-wide branding, or where temporary files are located.

These declarations neither verify physical location nor route traffic or move data. There is no region edit operation. Changing configuration cannot migrate an organisation. Check database and file placement, backups, log destinations, exports and external processors separately.

#### Outbound notification, feedback, Score Check and payment providers

With both region variables unset, the existing single-region installation keeps its configured providers. With explicit regions, even a key named `default`, declare each approved destination on its verified region row. Omitted destinations are blocked. For example, with `ROTA_STORAGE_REGION=north-1` the following permits six destinations in `north-1`.

```sh
export ROTA_DATA_REGIONS='[
  {"key":"north-1","providers":[
    {"kind":"smtp","target":"relay.example.test:587"},
    {"kind":"microsoft","target":"global/synthetic-tenant"},
    {"kind":"push","target":"push.example.test"},
    {"kind":"github","target":"example/feedback"},
    {"kind":"score_check","target":"https://ai.example.test/v1/chat/completions"},
    {"kind":"payment","target":"https://api.moyasar.com/v1"}
  ]},
  {"key":"south-2"}
]'
```

Use lowercase ASCII names and exact targets. SMTP uses the effective relay host and port, including the deployment relay for authenticated mail. Microsoft uses the configured cloud and tenant ID or verified tenant domain, separated by `/`. Web Push uses the exact host of the validated subscription, including any subdomain. Do not include credentials or wildcards. Score Check uses a full endpoint URL and payment uses the registered API base URL. Each kind and target pair may appear only once across all rows. Existing provider and sender restrictions still apply.

On every dispatch, including retries and claimed pushes, the worker checks the organisation against storage and the destination against that same enabled region. A mismatch records `INCOMPATIBLE_DATA_REGION` before contacting the provider. The delivery follows its normal retry limits and expiry. Check the deployment declarations and restart the workers after correcting configuration. No alternate destination is selected.

For GitHub feedback exports, declare the exact lowercase `owner/repository`. The API matches names case-insensitively. A department connection takes precedence over `FEEDBACK_GITHUB_REPO`. Approving the environment repository does not authorise a different department repository. Verify the repository's access and data handling separately. This declaration covers issue creation and recovery only, and does not verify GitHub's physical storage location or control connection tests.

Preview, export and receipt replay require compatible organisation storage. Local previews and saved results need no provider approval. Before creating an issue or searching for an earlier attempt, the API also checks the repository. A mismatch returns HTTP 409 (`INCOMPATIBLE_DATA_REGION`) without disclosing region keys or repository details. A denied first attempt reserves nothing. An uncertain attempt stays bound to its original repository. After correcting declarations and restarting the API, retry to look up that issue without creating a second one.

For Score Check, declare the final request URL with kind `score_check`. Include the scheme, lowercase host, any non-default port and the exact case-sensitive path. The worker appends `/chat/completions`, `/responses` or `/messages` to the base URL unless that suffix is already present. Include the Azure API version when configured, for example `https://ai.example.test/openai/deployments/TeamA/chat/completions?api-version=2024-10-21`. Approving one path or version does not approve another. Targets are limited to 512 ASCII characters. Use nonempty path segments made of letters, digits, dots, underscores, hyphens or tildes. Dot segments, escapes, fragments and queries other than a single non-secret `api-version` (letters, digits, dots, underscores or hyphens) are refused.

The worker checks the current organisation, profile and endpoint before sending a file or testing a connection, including each repair attempt. Queueing and profile setup do not grant approval. A regional refusal fails the job with `INCOMPATIBLE_DATA_REGION` and reserves no call for that attempt. Earlier calls remain recorded. After correcting declarations, restart the workers and submit a new job. Existing consent, HTTPS, private-network and address checks still apply. Verify the provider’s processing region, model routing and retention separately. Endpoint approval cannot establish those facts or recall a request already sent.

For hosted checkout, declare the exact payment adapter API base URL, including its version. Verify the provider’s processing location separately. The API and worker check the organisation and provider before opening or returning a page and before each lookup, including notice callbacks. A refusal returns HTTP 409 or logs `payment_sync_failed` with `INCOMPATIBLE_DATA_REGION`. A payment already confirmed by an authorised lookup still counts once. Correct the declarations and restart the API and workers to resume reconciliation within the existing seven-day window after page expiry. Review outstanding payments with the provider before that window closes.

### First Administrator

On an empty installation, create the organisation, its first department and the first administrator with the API's settings (database, `PUBLIC_ORIGIN`, data key and `ROTA_IDENTITY_USERS_FILE`):

```bash
python scripts/manage.py init-institution \
  --organisation "Example Organisation" --department "Example Department" \
  --username first.admin --email first.admin@example.org --display-name "First Admin" \
  --reason "Initial setup" --output /path/to/private-directory/setup-link
```

- `ROTA_IDENTITY_USERS_FILE` must be the absolute path of an existing, writable users file. A new one holds `{"users": {}}`.
- `ROTA_SMTP_SENDER_ALLOWLIST` (optional) lists the addresses or domains, separated by commas, that departments may send as through the installation's own mail account or a private relay. Empty allows any.
- `--output` must be a new file in an existing directory that only the user running the command can access. The setup link is written there, not emailed, and is valid for 72 hours.
- `--timezone` (IANA name) and `--week-start` (`0` Monday to `6` Sunday, default `6`) are optional.
- The command applies pending migrations first, so it then needs the database role that owns the schema. It refuses an installation that already has an organisation.

If the link expires before it is used, `python scripts/manage.py reissue-first-admin --reason "…" --output <new file>` writes a new one ([limits](DELIVERY.md#data-safety--backups)).

### More Organisations

One deployment holds any number of organisations. Someone with the Developer role adds the next one at **Console › Organisations** and gives its first administrator the one-time link. The same page pauses an organisation (nobody there can sign in or work, and nothing is deleted) and reactivates it. The Developer role therefore reaches every organisation on the deployment, whichever organisation it was given in: keep it to the people who run the platform.

That role does not show anyone's rotas. To look at a customer's department, open the organisation in the Console, choose **Request access** and say why and for how long (72 hours at most). An administrator there approves or declines it at **Access & approvals › Support access**, and can end it at any time. While it is approved you read what an auditor of that one department reads, except why anyone is away (the kind of leave and the typed reasons), the details of an event for certain people, the link to join an online event, and the plan and billing. If an event for certain people blocks duties, you do read its title and who is busy with it. You can change nothing; every step is in that organisation's audit log.

If no Developer can sign in to reactivate an organisation, `python scripts/manage.py reactivate-organisation --organisation "<id or name>" --reason "…"` does it on the host, and records it in that organisation's audit log.

## Documentation & Contributing

- [AGENTS.md](AGENTS.md) — Architecture, commands, invariants, and coding conventions
- [DELIVERY.md](DELIVERY.md) — Branching, CI, releases, and data safety
- [DESIGN.md](DESIGN.md) — UI design system and mobile/desktop scope
- [SECURITY.md](SECURITY.md) — Private vulnerability reporting

Contributions are welcome via GitHub pull requests. Keep PRs small and focused, use synthetic data only, and include tests for behavior changes.

## License

Licensed under the [Apache License 2.0](LICENSE). Third-party notices are listed in [THIRD-PARTY-NOTICES](THIRD-PARTY-NOTICES).
