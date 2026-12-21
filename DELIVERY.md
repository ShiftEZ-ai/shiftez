# Delivery & Release Guide

## Branching & Merging

- **Trunk-based development:** `main` is the single long-lived branch and stays releasable.
- **Pull requests:** Open focused PRs from short-lived topic branches into `main` using standard GitHub pull requests.
- **Merge strategy:** Squash merge once required checks pass. Keep commits clean and atomic so any change is easy to review or revert.

## Continuous Integration

Every pull request and push to `main` runs the GitHub Actions CI suite:

- **Static checks:** TypeScript typecheck (`npm run typecheck`), contract sync (`python scripts/generate_contracts.py --check`), frontend build (`npm run build`), Python lint (`ruff`), and tenancy/migration safety checks.
- **Python test suite:** Unit and integration tests via `pytest` (including PostgreSQL and migration/safety tests).
- **Browser tests:** End-to-end UI journeys via Playwright against a running API and database.
- **`ci-gate`:** Single aggregate status check gating merges into `main`.

## Releases & Continuous Deployment

### Immutable LKGR Pointer & Change-Aware Releases (`main` -> `stg`)

Every push to `main` is verified by the full `CI` workflow (`static`, `tests`, `full-suite`, `browser`, `ci-gate`). Only when the entire `CI` workflow finishes with `conclusion == 'success'` and `github.sha == workflow_run.head_sha` does `.github/workflows/release.yml` run for that exact verified commit SHA:

1. **`plan-release` (change-aware gate, `< 15s`):** Reads the prior Last Known Good Release (LKGR) JSON record from repository variable `vars.SHIFTEZ_LKGR_STATE` (`scripts/ci_lkgr_revert.py lkgr-check`) and runs `scripts/ci_change_scope.py` against `prior_lkgr_sha..GITHUB_SHA` (failing closed as `deployable_changed=true` whenever `SHIFTEZ_LKGR_STATE` is unset, invalid, or the diff cannot be computed).
   - **Docs/tests-only green `main` commits (`deployable_changed=false` with valid prior LKGR):** Enters `mode=skip_build`, skips `build-and-publish` and `deploy-staging` in seconds, and advances the LKGR commit pointer while reusing the existing verified immutable `@sha256:...` digest.
   - **Deployable changes (`deployable_changed=true`):** Enters `mode=build` and runs the full build, scan, attest, and staging deployment pipeline.
2. **`build-and-publish`:** Builds the production container image once from `infra/Dockerfile`, scans it with Trivy (`CRITICAL,HIGH`, ignoring unfixed), generates an SPDX SBOM, runs an import smoke check (`apps.api.main`), publishes to `ghcr.io/shiftez-ai/shiftez:sha-<short>` (+ `:vX.Y.Z` on version tags), extracts its exact registry `@sha256:...` digest, and attaches build provenance + SBOM attestations.
3. **`deploy-staging`:** Automatically deploys that exact `@sha256:...` digest (zero rebuild) to the `stg` GitHub Environment when `vars.DEPLOY_ENABLED == 'true'`, running pre-migration checks (`check-migrations`), additive migrations (`migrate`), zero-downtime `api-next` swap (`infra/compose.yml`), `/health/ready` + worker heartbeat verification, and schema-pinned automatic rollback (`PRIOR_SCHEMA_REV == SCHEMA_REV_AFTER` with no migration applied; failing closed loudly for roll-forward whenever a migration ran or the prior schema revision is missing/mismatched) (`scripts/deploy_digest.sh`).
4. **`record-lkgr`:** Runs only on verified green `main` after `build-and-publish` + `deploy-staging` succeed (or cleanly skip on `skip_build`), computes the immutable LKGR JSON record via `scripts/ci_lkgr_revert.py lkgr-advance`, writes it to the Step Summary, uploads the `lkgr-state` workflow artifact, and optionally updates repository variable `SHIFTEZ_LKGR_STATE` when `secrets.SHIFTEZ_LKGR_VAR_TOKEN` is configured (logging a one-line note without failing the run if the token is unset or lacks repository variable write scope).

### Red-`main` Fail-Closed Gate & Guarded Revert Engine

Red `main` CI runs fail closed: `release.yml` never builds, deploys, or advances the LKGR pointer (LKGR stays frozen on the last verified green `main` digest). For confirmed red `main` commits (`scripts/ci_lkgr_revert.py red-main-action`):

- **Single-retry flake filter:** Retries only the failing test nodeids once; transient flakes that pass on retry (`retry_exit_code == 0`) are logged as warnings without opening a revert PR.
- **Migration safety guard (Hard Product Invariant #3):** If the offending commit touches `migrations/versions/` or `migrations/safety_declarations.json` (or cannot be inspected cleanly / produces a revert conflict), automated revert is **blocked** in favor of an idempotent high-priority roll-forward alert issue.
- **Guarded Revert PR:** Confirmed non-migration failures open an idempotent Pull Request from `revert/auto-<short_sha>` targeting `main` — never pushing directly to `main`.

### Production Releases (Owner-Approved `prod` Promotion)

Production releases are cut from verified commits on `main` (or emergency `release/vX.Y` backport branches) using annotated semantic version tags, or manually triggered via `workflow_dispatch` with `promote_production=true`:

```bash
git tag -a vX.Y.Z -m "Release vX.Y.Z"
git push origin vX.Y.Z
```

1. `build-and-publish` verifies the tag matches `apps/api/version.py` (`vX.Y.Z` and patch tags `vX.Y.(Z+1)`), builds once, scans with Trivy, generates the SPDX SBOM, runs the import smoke check, publishes, and attests the immutable digest.
2. `deploy-staging` deploys and verifies that exact `@sha256:...` digest on `stg`.
3. `deploy-production` targets the protected `prod` GitHub Environment and pauses for required owner approval before promoting the exact same `@sha256:...` digest (zero rebuild) via `api-next` zero-downtime swap, health/worker verification, and schema-pinned automatic rollback (`PRIOR_SCHEMA_REV == SCHEMA_REV_AFTER` with no migration applied; failing closed loudly for roll-forward whenever a migration already upgraded `alembic_version` or the prior schema pin is missing/mismatched). Pre-release `-rc.*` tags stop at `stg` and never queue `deploy-production`.

Self-hosted deployments pull published images strictly by SHA-256 digest (`infra/compose.yml`). Deployment configuration, environment files, host addresses, and secrets live solely in GitHub Environments and on deployment hosts—never in this repository.

## 3-Tier Hotfix & Emergency Rollback Runbook

When a production incident occurs, choose the lowest tier that safely restores service without violating Hard Product Invariants (clinical safety rules, multi-tenant isolation, append-only migrations):

### Tier 0 — Instant Recovery (`< 60s`, Zero Rebuild)

Use when service must be restored immediately and the target image is compatible with the current database schema:

1. **Feature-flag off** (if the faulty behavior is guarded by a runtime setting/flag), **or**
2. **Instant LKGR `@sha256:...` digest rollback** via the **Release** workflow (`workflow_dispatch`):
   - Set `rollback_digest` to the verified `sha256:<64hex>` digest from `SHIFTEZ_LKGR_STATE`, the `lkgr-state` artifact, or the previous verified release summary.
   - Leave `promote_production=false` to roll back `stg` only, or set `promote_production=true` to verify on `stg` and queue owner-approved `prod` rollback (`environment: prod` required reviewer gate remains enforced).
   - `plan-release` strictly validates `^sha256:[0-9a-f]{64}$`, verifies the digest exists in `ghcr.io/shiftez-ai/shiftez` via `docker buildx imagetools inspect`, skips `build-and-publish` completely (zero rebuild), and routes the exact verified digest directly to `deploy-staging` (and owner-approved `deploy-production`).
   - `scripts/deploy_digest.sh` swaps cleanly via `api-next` when the database `alembic_version` matches the rollback digest's schema. Under expand/contract migrations, if the database schema already moved forward to a revision the older image does not contain, `check-migrations` fails closed loudly before touching live containers — proceed to Tier 1 or Tier 2 to roll forward.

### Tier 1 — Default Hotfix (Roll Forward from `main`)

Use whenever `main` is releasable (the default path, and mandatory whenever an irreversible/forward schema migration already ran):

1. Open a minimal fix PR + regression test targeting `main` and merge once `ci-gate` is green.
2. Full `main` CI runs and triggers `.github/workflows/release.yml` automatically, advancing LKGR and deploying the new verified digest to `stg` with smoke verification.
3. Cut and push the next annotated release tag `vX.Y.Z` (or run `Release` `workflow_dispatch` with `promote_production=true`) to queue owner-approved promotion of that exact verified digest to `prod`.

### Tier 2 — Emergency Backport (`release/vX.Y` When `main` Cannot Ship)

Use only when `main` contains unshippable work and production requires an urgent patch on top of the currently deployed release:

1. **Fix on `main` first:** Merge the fix + regression test into `main` so `main` never regresses.
2. **Cut maintenance branch:** An Org Admin cuts `release/vX.Y` from the deployed production tag `vX.Y.Z`.
3. **Backport PR:** Open a cherry-pick PR onto `release/vX.Y` that backports the fix from `main` and bumps `apps/api/version.py` to `X.Y.(Z+1)`.
4. **Verify:** Wait for `ci-gate` and full `release/*` verification checks to pass before merging into `release/vX.Y`.
5. **Tag & promote:** Push the annotated patch tag `vX.Y.(Z+1)` from `release/vX.Y`:
   ```bash
   git tag -a vX.Y.(Z+1) -m "Hotfix release vX.Y.(Z+1)"
   git push origin vX.Y.(Z+1)
   ```
   `release.yml` verifies the tag matches `apps/api/version.py`, builds/scans/attests the immutable digest, verifies it on `stg` with smoke checks, and queues owner-approved `prod` promotion (without overwriting `main`'s LKGR pointer).

## Environments

Every environment (`development`, `staging`, `production`) runs the same immutable container image with environment-specific limits and runtime inputs supplied on the host. `infra/compose.yml` requires explicit container CPU and memory limits (`WORKER_CPUS`, `WORKER_MEMORY`) on every worker service and loads host-only runtime configuration from `WORKER_ENV_FILE`.

### CP-SAT Worker Sizing

Each worker determines its CP-SAT search worker count at startup (`apps/worker/main.py`):

1. **Explicit override:** if `ROTA_SOLVER_WORKERS` is set, it must be an integer from `1` to `8` and takes precedence over CPU detection.
2. **Container CPU quota fallback:** if `ROTA_SOLVER_WORKERS` is unset, the worker reads the strictest finite cgroup v2 `cpu.max` quota on its cgroup path (combined with process CPU affinity) and clamps the result to `1..8`.
3. **Interactive lane headroom:** long auto-schedule solves are further capped by `(ROTA_WORKER_CPU_CAP - ROTA_WORKER_INTERACTIVE_SLOTS) // ROTA_WORKER_LONG_SOLVE_SLOTS` (default `(8 - 2) // 1 = 6`) so short interactive and check lanes retain CPU capacity beside an active solve.

Every environment must set either a container CPU limit or an explicit `ROTA_SOLVER_WORKERS` count (and always a container memory limit):

- **Development:** relies on its container CPU limit (`WORKER_CPUS`, typically 1 CPU → 1 search worker) so local and shared hosts stay bounded without extra configuration.
- **Staging:** relies on its container CPU limit (or development limits when sharing a host) to keep CPU and memory use proportional to the host allocation.
- **Production:** sets both container limits (`WORKER_CPUS`, `WORKER_MEMORY`) and an explicit `ROTA_SOLVER_WORKERS` in `WORKER_ENV_FILE` (defaulting to `1` until memory headroom is verified for a higher count on the target host), preventing multi-worker contention if host CPU capacity or co-located services change.

### Worker Memory Headroom

CP-SAT search memory scales with worker count because each search worker maintains its own search state alongside the shared model. Measured peak process RSS for a synthetic department-scale auto-schedule (150 people, 532 sessions, 28 days, full rule set, 60 s search budget, isolated subprocess per run on a 16-vCPU / 62 GiB Linux host):

| Search workers | Peak RSS | Recommended `WORKER_MEMORY` floor |
|---:|---:|---:|
| 1 | ~1.04 GiB (1,062 MiB) | 2–3 GiB |
| 2 | ~1.10 GiB (1,123 MiB) | 2–3 GiB |
| 4 | ~1.49 GiB (1,530 MiB) | 3–4 GiB |
| 8 | ~2.71 GiB (2,776 MiB) | 5–6 GiB |

The recommended floors leave margin for allocator overhead, longer search budgets, and concurrent interactive or check lanes. Applying `WORKER_CPUS`, `WORKER_MEMORY`, and `ROTA_SOLVER_WORKERS` on real staging or production hosts is a host-side operational step outside this repository; verify cgroup peak memory on the target host before raising `ROTA_SOLVER_WORKERS` above `1`.

## Data Safety & Backups

- **Expand/contract migrations:** Never edit, rename, or delete landed migrations. Introduce schema changes additively, deploy code that supports both shapes, backfill safely, and only remove legacy columns or tables in a later release.
- **Pre-migration checks:** Run `python scripts/manage.py check-migrations` before applying upgrades in production (`python scripts/manage.py migrate`).
- **Host-side backups:** Deployment hosts must run automated, encrypted PostgreSQL backups stored off-host and verified with periodic restore drills (`scripts/backup.py`, `scripts/restore_drill.py`) before and between releases.
- **Schema-pinned rollback:** Because migrations are additive and images are immutable by digest, application rollbacks redeploy the previous verified `@sha256:...` digest without destructive database downgrades whenever the prior digest's recorded schema revision matches the current database (`PRIOR_SCHEMA_REV == SCHEMA_REV_AFTER` and no schema migration was applied). If a migration already advanced `alembic_version` or the schema pin is missing/mismatched, `scripts/deploy_digest.sh` refuses automatic downgrade and fails loudly for roll-forward.
- **Known limitation (first administrator recovery):** `python scripts/manage.py reissue-first-admin` works only on installations initialised with v0.1.2 or later (which record verifiable bootstrap setup evidence). On older installations, the command refuses with: "No unique pending first administrator with verifiable setup evidence. Use the original setup link if it still works. Otherwise ask the installation owner for verified recovery before upgrading."
