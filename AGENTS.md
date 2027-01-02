# Engineering Guide

If this file disagrees with code or config, code wins; update this file in the same PR.

## Overview

ShiftEZ (`ShiftEZ-ai/shiftez`) is an open-source, multi-tenant shift & rota planning and CP-SAT auto-scheduling system built to serve any organisation, sector, or clinical department without hard-coding tenant or domain specifics (e.g., institution, industry, department, clinic, rank, or person).

- **Backend & worker:** FastAPI (`apps/api`), background worker (`apps/worker`), CP-SAT scheduling & domain logic (`packages/domain`), shared contracts (`packages/contracts`), SQLAlchemy + Alembic (`migrations/`).
- **Frontend:** Legacy `apps/web/` (v1, vanilla TypeScript bundled with `esbuild` via `scripts/bundle_web.mjs`, `apps/web/dist`) is frozen for net-new features/perf — build new UI in `apps/web-v2/` (bug/safety/privacy/security fixes remain allowed; strict CSP, no inline styles; see [DESIGN.md](DESIGN.md)).
- **Scope:** Phone view covers daily essentials only (schedule, duties/colleagues, inbox/announcements, requests/swaps, calendar sync); configuration, rules authoring and auto-scheduling are desktop-only (billing-only accounts may open Plan & billing on a phone).
- **Dynamic, row-driven configuration:** Prefer structured, row-driven records and in-app configuration over hardcoded branches or static special cases. Rules and settings evaluate dynamically at duty time across dimensions including person, rank, skill, programme, rotation type, cohort, tag, clinic, location (+ descendants), duty type, weekday, and time. Operator settings are edited in-app (with defaults, validation, Undo, and audit); deployment values live in environment/config only.

## Single Sources

Define every shared concept once across backend and frontend—never duplicate domain logic, schemas, permissions, limits, or labels. Key canonical sources include (not limited to):

- **Contracts:** `npm run contracts` regenerates both web clients from `packages/contracts/schemas.py` and the API definitions. It updates `apps/web/src/generated.ts`, `apps/web/src/generated_tables.ts`, `apps/web-v2/src/contracts/`, `packages/contracts/public-schemas.json` and `packages/contracts/agent-tools.json`. Never duplicate kinds, fields, limits, permissions, or `ROLE_NAMES` in web code.
- **Domain logic:** Shared scheduling, validation, scoring, and condition evaluation live once in `packages/domain` (e.g., `conditions.active_rules`, mirrored by `apps/web/src/conditions.ts`)—do not duplicate across `apps/api` and `apps/worker`.
- **Branding & UI:** Brand strings live in `BRANDING_DEFAULTS` only; shared DOM helpers live in `apps/web/src/dom.ts` and design tokens in [DESIGN.md](DESIGN.md).
- **Icons & marks:** All SVG icon paths live once in `apps/web/src/icons.ts` and pure marks/legend labels live once in `apps/web/src/marks.ts` (zero-DOM leaf modules imported by both app UI and standalone exports).
- **Code on demand:** `app.ts` loads a page's own code with its first visit (`page_code.ts`) and a form, check or bulk change with its first press (`openers.ts`), and warms the likely next ones while idle (`lazy.ts`). Import from those files, not from the module behind them; `tests/test_web_lazy_code.py` holds the list.
- **Immutability:** Domain readers and evaluators (rule lines, conditions, validation, scoring, solver) never mutate caller snapshots; return caches/findings or copy.

## Commands

- **Setup:**
  - `npm ci --ignore-scripts`
  - `pip install --require-hashes -r requirements/build.lock -r requirements/test.lock -r requirements/postgres.lock -r requirements/policy.lock -r requirements/hosted-lint.lock` (Linux x86-64, Python 3.13; otherwise see README)
- **Build web:** `npm run build` (the compiled modules are in `.run/web-build/modules`; the build also adds one file per module, such as `dom.js`, so a browser test can import the running app's own modules. The app never loads those files, and the image has none)
- **Run API + worker (dev):** `python scripts/dev.py` (requires `npm run build` first; initialize local DB with `python scripts/manage.py migrate` or `python scripts/manage.py init-demo`)
- **Seed a synthetic department (local):** `python -m scripts.golden_department --local http://127.0.0.1:8000 --size s --shape clinic --seed 0` (sizes, shapes and the test helper: README, Synthetic Departments)
- **Regenerate contracts for both web clients:** `npm run contracts`
- **Typecheck `apps/web`:** `npm run typecheck`. Use `npm run check` to also check both clients for contract drift.
- **Lint:** `python -m ruff check .` (repo-wide clean bug/security rules; pull requests also enforce `E,B,UP,S` on added lines in changed Python files)
- **Tenancy & web static checks:** `python -m scripts.check_tenancy` · `python scripts/check_web_import_cycles.py` · `python scripts/check_web_permission_literals.py` · `python scripts/check_web_save_base.py`
- **Every screen, compared with a base commit:** `python scripts/route_screens.py against origin/main --out .run/screens` (build the web client first; `--only people,rules` for a few screens). The report is `.run/screens/report.html`; it also counts each screen's words, sentences and repeats at rest ([DESIGN.md](DESIGN.md), Quiet screens). Keep the pictures out of public CI artifacts; `--no-images` writes words and numbers only.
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
   Guardrails: `migrations/safety.py`, `migrations/safety_declarations.json`, `python scripts/manage.py check-migrations`, `tests/test_data_safety.py`.

4. **Synthetic data only in repository, tests, and PRs.**
   Never commit real tenant data, personal details, deployment secrets, or private host configuration. All fixtures and samples must be synthetic; real data and secrets stay strictly on deployment hosts.

## Working Practices

- **Keep it simple:** Make the smallest correct change, reuse existing helpers, and avoid speculative abstractions or bug workarounds.
- **Fast by default:** Keep API queries, web rendering, and solver paths fast—avoid N+1 queries, unnecessary full-snapshot recomputation, and blocking hot paths; respect the p75 page budgets in [DESIGN.md](DESIGN.md) and the `cpu_budget` / `wall_benchmark` tests.
- **Focused PRs with product tests:** Keep pull requests small, self-contained, and backed by tests covering the changed behavior. Include `Closes #N`, `Refs #N`, or `No issue: <reason>` in the PR body and attach at least one `kind:*` label; Ready PRs must also set a Milestone matching their linked open issue so `ot3-ci-scheduler` prioritizes accurately (`review-gate` enforces metadata, milestones, and the `apps/web/src/` freeze on non-bot PRs).
- **No process bloat:** Never add custom agent hooks, custom git publishers, or process-policing CI scripts.
- **Related docs:** [DELIVERY.md](DELIVERY.md) (branching, CI, releases, backups), [DESIGN.md](DESIGN.md) (UI design system), [SECURITY.md](SECURITY.md) (vulnerability reporting).
