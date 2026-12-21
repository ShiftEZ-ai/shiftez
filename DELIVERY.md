# Delivery & Release Guide

## Branching & Merging

- **Trunk-based development:** `main` is the single long-lived branch and stays releasable.
- **Pull requests:** Open focused PRs from short-lived topic branches into `main` using standard GitHub pull requests.
- **Merge strategy:** Squash merge once required checks pass. Keep commits clean and atomic so any change is easy to review or revert.

## Continuous Integration

Every pull request and every push to `main` or a `release/*` hotfix branch runs the GitHub Actions CI suite. Pushes are never cancelled part way:

- **Static checks:** TypeScript typecheck (`npm run typecheck`), contract sync (`python scripts/generate_contracts.py --check`), frontend build (`npm run build`), Python lint (`ruff`), and tenancy/migration safety checks.
- **Plan:** `scripts/ci_select_tests.py` chooses the tests and `scripts/ci_shard_tests.py` packs them into shards of equal duration, using the durations and file use recorded by the last `main` run (a committed seed in `scripts/ci_test_durations.json` until then).
- **Python test suite:** Unit and integration tests via `pytest` (including PostgreSQL and migration/safety tests). Pushes to `main` and `release/*`, nightly and manual runs run every file. A pull request runs the tests marked `invariant`, the test files it changes, and the tests closest to its changed code.
- **Browser tests:** End-to-end UI journeys via Playwright against a running API and database. A pull request runs those it changes, plus those specific to the web files it changes.
- **`ci-gate`:** Single aggregate status check gating merges into `main`.

Repository variables size the runs: `CI_MAIN_MAX_WORKERS` (120, for full runs), `CI_PR_MAX_WORKERS` (16) and `CI_TARGET_SHARD_SECONDS` (120 on full runs, 60 on pull requests).

Mark a guard that every pull request must run with `pytest.mark.invariant`. With `guards=(...)`, its integration layer runs only when a path with one of those prefixes changes.

## Releases & Continuous Deployment

### Continuous Release Candidates (`main` -> `stg`)

Every push to `main` is verified by the full `CI` workflow (`static`, `tests`, `full-suite`, `browser`, `ci-gate`). Only when the entire `CI` workflow finishes with `conclusion == 'success'` does `.github/workflows/release.yml` run for that exact verified commit SHA (`workflow_run.head_sha`):

1. Builds the production container image once from `infra/Dockerfile`.
2. Scans the built image with Trivy (`CRITICAL,HIGH`, ignoring unfixed) and generates an SPDX SBOM.
3. Runs an import smoke check (`apps.api.main`).
4. Publishes the immutable image to `ghcr.io/shiftez-ai/shiftez:sha-<short>` (+ `:vX.Y.Z` on version tags), extracts its exact registry `@sha256:...` digest, and attaches build provenance + SBOM attestations.
5. Automatically deploys that exact `@sha256:...` digest (zero rebuild) to the `stg` GitHub Environment when `vars.DEPLOY_ENABLED == 'true'`, running pre-migration checks, additive migrations, zero-downtime `api-next` swap (`infra/compose.yml`), `/health/ready` + worker heartbeat verification, and automatic rollback to the prior verified digest on failure when no schema migration was applied (failing loudly for roll-forward if a migration already upgraded `alembic_version`) (`scripts/deploy_digest.sh`).

Red `main` CI runs fail closed and never publish or deploy.

### Production Releases (Owner-Approved `prod` Promotion)

Production releases are cut from verified commits on `main` using annotated semantic version tags (or manually triggered via `workflow_dispatch` with `promote_production=true`):

```bash
git tag -a vX.Y.Z -m "Release vX.Y.Z"
git push origin vX.Y.Z
```

1. `build-and-publish` verifies the tag matches `apps/api/version.py`, builds once, scans, attests, and publishes the immutable digest.
2. `deploy-staging` deploys and verifies that exact `@sha256:...` digest on `stg`.
3. `deploy-production` targets the protected `prod` GitHub Environment and pauses for required owner approval before promoting the exact same `@sha256:...` digest (zero rebuild) via `api-next` zero-downtime swap, health/worker verification, and automatic rollback on breach when no schema migration was applied (or roll-forward if a migration already upgraded `alembic_version`).

Self-hosted deployments pull published images strictly by SHA-256 digest (`infra/compose.yml`). Deployment configuration, environment files, host addresses, and secrets live solely in GitHub Environments and on deployment hosts—never in this repository.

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
- **Rollback:** Because migrations are additive and images are immutable by digest, application rollbacks redeploy the previous image digest without destructive database downgrades.
- **Known limitation (first administrator recovery):** `python scripts/manage.py reissue-first-admin` works only on installations initialised with v0.1.2 or later (which record verifiable bootstrap setup evidence). On older installations, the command refuses with: "No unique pending first administrator with verifiable setup evidence. Use the original setup link if it still works. Otherwise ask the installation owner for verified recovery before upgrading."
