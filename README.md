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

### Planned contractual compensation

In Configuration › Duty types, an administrator can set mandatory compensation for a staffed duty without extra cover. Select an active date set with entries, choose the participation role and enter the total rate in whole basis points. The editor shows the equivalent percentage of ordinary pay, including base pay. Select **Clear mandatory compensation** and save a version to remove the setting.

The catalogue API uses `definition.mandatory_compensation`. Choose a department `date_set_id`, a `participation` role and the contract's total overtime-equivalent rate in `overtime_rate_bps` (basis points of ordinary pay, including base pay). This designates regular placements in that role on matching local duty start dates as mandatory. Extra cover and voluntary overtime are excluded. Omission preserves an existing setting on edit. Explicit `null` clears it.

Administrators and team publication readers can see current and historical terms in the catalogue. Only team publication readers can see those terms alongside assignments. A staffing reduction and an explicit rate removal take effect together after independent approval.

`GET /api/reports/{publication_id}?format=compensation` returns planned presence and the equivalent hours at ordinary pay using the issued duty type and date set revisions. Staff see their own rows. Team publication readers may filter by `person_id`. Replace the report on amendment or cancellation, matching a duty by `duty_lineage_id` and `person_id`. Repeated reads create no credits. Only current, unarchived publications qualify. The report makes no changes to offers, eligibility, quotas, hours or safety checks and processes no attendance, money or payroll.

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

After changing shared schemas or API definitions, regenerate the contracts for both `apps/web` and `apps/web-v2` and commit the updated files.

```bash
npm run contracts
```

## Internal metrics

Set a random `METRICS_TOKEN` of at least 32 characters or mount it with `METRICS_TOKEN_FILE`.
Without a token, the API returns 404 for `GET /metrics`. Scrape with bearer authentication over a protected
connection. The default format is Prometheus text 0.0.4. Request `application/openmetrics-text` for OpenMetrics 1.0.

Scrape each long-running job worker separately. Set its token and `ROTA_WORKER_METRICS_PORT` (default 0, disabled)
and collect `/metrics` on loopback from the same network namespace. The API and workers keep separate counters
that reset on restart. Queue depth and oldest queued age cover the same shared backlog on every worker, so use
the maximum across workers. The same applies to `worker_delivery_backlog`, which counts failed and retrying
email and push deliveries by channel and state. Heartbeat age is per worker and reports `+Inf` until its first recorded heartbeat.
Use `http_requests_total` and `worker_retry_events_total` for service alerts. They aggregate across organisations
so a full per-organisation counter cannot hide new errors or retries. When route detail fills, HTTP counters and
latency histograms retain each status class under method `OTHER` and route `/api/__overflow__` or `/__overflow__`.
Worker retries exclude earlier scheduling steps, manual continuations and orderly handovers.
Restrict scrape access to trusted operators
because `organisation_resource_requests_total` and `worker_job_attempts_total` can include organisation IDs.

## Optional API request timings

The API sends no timing datagrams by default. To opt in, set `ROTA_REQUEST_TIMING_SOCKET` to the
absolute path of a dedicated local Unix datagram socket ending in `.sock` (up to 103 ASCII bytes).
Use a private directory controlled by the collector, with no symlinks or untrusted writers.
The collector must bind the socket and grant the API permission to send. The API never creates
the destination or reads from stdout, stderr or the host journal. Leave the setting empty to disable it.

Each datagram contains one compact UTF-8 JSON object with exactly these fields.

| Field | Value |
| --- | --- |
| `logger` | `rota.api` |
| `message` | `http_request` or `client_aborted` (499) |
| `ts` | UTC completion time in ISO 8601, to milliseconds |
| `method` | GET, HEAD, OPTIONS, POST, PUT, PATCH or DELETE |
| `route` | Registered template from the full router match, or `unmatched` |
| `status` | Integer HTTP status from 100 through 599 |
| `duration_ms` | Elapsed time until the middleware has a response, before streaming its body |
| `db_time_ms` | Sum of completed database statement timings |
| `write_lock_wait_ms` | Time acquiring the writer lock across attempts, including interrupted waits |

The lock phase can overlap statement time. Never add the two. Timings are nonnegative numbers
rounded to hundredths of a millisecond. No identifiers, request values, SQL or log extras are forwarded.
The ordinary request log keeps its correlation fields and also reports `write_lock_wait_ms`.

Delivery is best effort. Each API process uses one nonblocking socket and never buffers or replays
events. Invalid events, backpressure and collector failures increment a local counter. The API logs
`request_timing_dropped` on the first loss and each doubling with the cumulative count only.
After connection errors the next request at least one second later can reconnect. A successful send
does not confirm that the collector stored the event.

For an instrumented synthetic run, use one fresh API process generation per phase. Stop admission,
drain all work before ASGI shutdown, then call `app.state.request_timing_receipt()` in that process
after the lifespan call returns and all work has stopped. A clean run yields two nonnegative integer
counts once, for example `{"attempted": 7, "dropped": 1}`. Attempts include invalid events and
reconnect backoff. Disabled, early, repeated or uncertain reads return `None`.

The harness must track the process generation independently, capture its receipt before exit and
verify a clean exit without restart. Reconcile independently counted expected completions with
`attempted` and independently counted collector records with `attempted - dropped`. Reject missing
or duplicate receipts, any mismatch or any loss for a lossless run. The receipt is in memory only
and proves neither persistence nor live performance.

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
# Typecheck apps/web and check both web clients for contract drift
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
- New organisations use the installation’s `default_timezone`. If it is absent or set to inherit, the fallback is `ROTA_DEFAULT_TIMEZONE`, then `UTC`. The console, bootstrap commands and initial seed accept a different IANA time zone unless the installation default is locked. Existing organisations keep their scheduling time zone, shared by all their departments.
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
