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

## Data Safety & Backups

- **Expand/contract migrations:** Never edit, rename, or delete landed migrations. Introduce schema changes additively, deploy code that supports both shapes, backfill safely, and only remove legacy columns or tables in a later release.
- **Pre-migration checks:** Run `python scripts/manage.py check-migrations` before applying upgrades in production (`python scripts/manage.py migrate`).
- **Host-side backups:** Deployment hosts must run automated, encrypted PostgreSQL backups stored off-host and verified with periodic restore drills (`scripts/backup.py`, `scripts/restore_drill.py`) before and between releases.
- **Rollback:** Because migrations are additive and images are immutable by digest, application rollbacks redeploy the previous image digest without destructive database downgrades.
