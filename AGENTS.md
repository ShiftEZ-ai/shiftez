# Engineering Guide

If this file disagrees with code or config, code wins; update this file in the same PR.

## Overview

ShiftEZ (`ShiftEZ-ai/shiftez`) is an open-source, multi-tenant shift & rota planning and CP-SAT auto-scheduling system built to serve any organisation, sector, or clinical department without hard-coding institution, industry, department, clinic, rank, or person specifics.

- **Backend & worker:** FastAPI (`apps/api`), background worker (`apps/worker`), CP-SAT scheduling & domain logic (`packages/domain`), shared contracts (`packages/contracts`), SQLAlchemy + Alembic (`migrations/`).
- **Frontend:** Vanilla TypeScript (`apps/web`) compiled directly with `tsc` (`apps/web/dist`), strict CSP (no inline styles; see [DESIGN.md](DESIGN.md)).
- **Scope:** Phone view covers daily essentials only (schedule, duties/colleagues, inbox/announcements, requests/swaps, calendar sync); configuration, rules authoring and auto-scheduling are desktop-only.
- **Data-driven rules:** Rules and settings span person, rank, skill, programme, rotation type, cohort, tag, clinic, location (+ descendants), duty type, weekday, and time at duty time. Operator settings are edited in-app (with defaults, validation, Undo, and audit); deployment values live in environment/config only.

## Single Sources

- **Contracts:** `packages/contracts/schemas.py` is the single source for `apps/web/src/generated.ts` (run `npm run contracts` after schema changes). Never duplicate kinds, fields, limits, or `ROLE_NAMES` in web code.
- **Branding:** Brand strings live in `BRANDING_DEFAULTS` only.
- **Conditions:** Rule evaluation uses `conditions.active_rules` (`packages/domain/conditions.py` and `apps/web/src/conditions.ts`).
- **UI helpers:** Vanilla TypeScript DOM helpers live in `apps/web/src/dom.ts`.
- **Immutability:** Domain readers and evaluators (rule lines, conditions, validation, scoring, solver) never mutate caller snapshots; return caches/findings or copy.

## Commands

- **Setup:**
  - `npm ci`
  - `pip install --require-hashes -r requirements/build.lock -r requirements/test.lock -r requirements/postgres.lock`
- **Build web:** `npm run build`
- **Run API + worker (dev):** `python scripts/dev.py` (requires `npm run build` first; initialize local DB with `python scripts/manage.py migrate` or `python scripts/manage.py init-demo`)
- **Regenerate contracts:** `npm run contracts`
- **Typecheck & contract check:** `npm run typecheck` · `npm run check`
- **Lint:** `python -m ruff check --select F821,F822,F823 .`
- **Tenancy ownership check:** `python -m scripts.check_tenancy`
- **Every screen, compared with a base commit:** `python scripts/route_screens.py against origin/main --out .run/screens` (build the web client first; `--only people,rules` for a few screens). The report is `.run/screens/report.html`. Keep the pictures out of public CI artifacts; `--no-images` writes words and numbers only.
- **Fast pytest:** `python -m pytest tests -m "not (browser or postgres or cpu_budget or wall_benchmark)"`
- **Single-file pytest:** `python -m pytest tests/test_data_safety.py -m "not (browser or postgres or cpu_budget or wall_benchmark)"`

## Hard Product Invariants

1. **Mandatory clinical safety rules are never relaxed.**
   Safety kinds in `ALWAYS_MANDATORY_KINDS` (including duty-run rest and consecutive duty caps) are always hard constraints. Reject advisory authoring for safety kinds and enforce mandatory effective severity for stored safety rules (only cover targets may be advisory and must surface their weaker status). Report CP-SAT solver status verbatim (`OPTIMAL`, `FEASIBLE`, `INFEASIBLE`, `UNKNOWN`); `FEASIBLE` is not `OPTIMAL` and never weakens constraints.
   Tests: `tests/test_mandatory_safety_rules.py`, `tests/test_mandatory_duty_runs.py`, `tests/test_cp_sat_generation.py`, `tests/test_golden_scenarios.py`.

2. **Strict multi-tenant organisation isolation.**
   Every tenant-owned record belongs to one organisation, scoped per transaction via the tenant context and protected by composite foreign keys and PostgreSQL row-level security. Follow `packages/contracts/tenancy.py` and declare ownership for every new table, cache namespace, and job payload.
   Tests: `tests/test_organisation_isolation.py`, `python -m scripts.check_tenancy`.

3. **Append-only, expand/contract migrations.**
   Never edit, rename, or delete landed migrations, and never erase production data on release. Always add a new migration using expand/contract steps for breaking schema changes.
   Guardrails: `migrations/safety.py`, `tests/test_data_safety.py`.

4. **Synthetic data only in repository, tests, and PRs.**
   Never commit real tenant data, personal details, deployment secrets, or private host configuration. All fixtures and samples must be synthetic; real data and secrets stay strictly on deployment hosts.

## Working Practices

- **Keep it simple:** Make the smallest correct change, reuse existing helpers, and avoid speculative abstractions or bug workarounds.
- **Focused PRs with product tests:** Keep pull requests small, self-contained, and backed by tests covering the changed behavior.
- **No process bloat:** Never add custom agent hooks, custom git publishers, or process-policing CI scripts.
- **Related docs:** [DELIVERY.md](DELIVERY.md) (branching, CI, releases, backups), [DESIGN.md](DESIGN.md) (UI design system), [SECURITY.md](SECURITY.md) (vulnerability reporting).
