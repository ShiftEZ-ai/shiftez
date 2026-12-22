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
- **Single-source contracts** — Python schemas in `packages/contracts/schemas.py` generate the TypeScript types in `apps/web/src/generated.ts` with zero runtime frontend CDN or bundler dependencies.

## Stack

- **Backend & Worker:** Python (`>=3.12,<3.14`), FastAPI, SQLAlchemy, Alembic, OR-Tools CP-SAT (`apps/api`, `apps/worker`, `packages/domain`, `packages/contracts`)
- **Frontend:** Vanilla TypeScript compiled with `tsc` (`apps/web`, Node.js `>=22,<25`)
- **Database:** PostgreSQL (production) / SQLite (local development and fast tests)

## Local Development Quickstart

### Prerequisites

- Python `3.12` or `3.13`
- Node.js `22`–`24`

### 1. Install dependencies

```bash
npm ci
pip install --require-hashes -r requirements/build.lock -r requirements/test.lock -r requirements/postgres.lock
```

### 2. Build the frontend

```bash
npm run build
```

### 3. Initialize a local database

Run migrations for a clean SQLite database (`var/rota.db` by default):

```bash
python scripts/manage.py migrate
```

Or initialize a local fictional demo dataset (development only; writes generated demo credentials to `.run/demo-credentials.json`):

```bash
python scripts/manage.py init-demo
```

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

PostgreSQL integration tests use `-m postgres` with `TEST_POSTGRES_URL` pointed at a disposable database. End-to-end UI tests use `-m browser` with Playwright.

## Self-Hosting with Docker Compose

A hardened production Compose definition is provided in [infra/compose.yml](infra/compose.yml), running:

- `db` — PostgreSQL with non-privileged runtime roles (`infra/database-roles.sql`)
- `api` — FastAPI application (`apps.api.main:app`), plus optional `api-next` (`swap` profile) for rolling restarts
- `worker` — Background scheduling and notification worker (`apps.worker.main`)
- `migration` — One-shot migration runner (`ops` profile)
- `edge` — Reverse proxy and TLS termination

Container images are published on annotated release tags (`vX.Y.Z`) to `ghcr.io/shiftez-ai/shiftez-public` and pinned by SHA-256 digest in deployment configuration.

All environment files, database URLs, encryption keys, TLS certificates, and backup schedules live outside this repository on the deployment host. Never commit secrets or real tenant data to git.

## Documentation & Contributing

- [AGENTS.md](AGENTS.md) — Architecture, commands, invariants, and coding conventions
- [DELIVERY.md](DELIVERY.md) — Branching, CI, releases, and data safety
- [DESIGN.md](DESIGN.md) — UI design system and mobile/desktop scope
- [SECURITY.md](SECURITY.md) — Private vulnerability reporting

Contributions are welcome via GitHub pull requests. Keep PRs small and focused, use synthetic data only, and include tests for behavior changes.

## License

Licensed under the [Apache License 2.0](LICENSE). Third-party notices are listed in [THIRD-PARTY-NOTICES](THIRD-PARTY-NOTICES).
