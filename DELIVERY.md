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

## Releases

Releases are cut from verified commits on `main` using annotated semantic version tags:

```bash
git tag -a vX.Y.Z -m "Release vX.Y.Z"
git push origin vX.Y.Z
```

Pushing an annotated `vX.Y.Z` tag triggers the release pipeline, which:

1. Builds the production container image from `infra/Dockerfile`.
2. Scans the image for vulnerabilities with Trivy.
3. Generates build provenance attestations.
4. Publishes the image to GitHub Container Registry: `ghcr.io/shiftez-ai/shiftez`.

Self-hosted deployments pull published images by explicit version tag and SHA-256 digest (`infra/compose.yml`). Deployment configuration, environment files, and secrets live solely on the deployment host—never in this repository.

## Data Safety & Backups

- **Expand/contract migrations:** Never edit, rename, or delete landed migrations. Introduce schema changes additively, deploy code that supports both shapes, backfill safely, and only remove legacy columns or tables in a later release.
- **Pre-migration checks:** Run `python scripts/manage.py check-migrations` before applying upgrades in production (`python scripts/manage.py migrate`).
- **Host-side backups:** Deployment hosts must run automated, encrypted PostgreSQL backups stored off-host and verified with periodic restore drills (`scripts/backup.py`, `scripts/restore_drill.py`) before and between releases.
- **Rollback:** Because migrations are additive and images are immutable by digest, application rollbacks redeploy the previous image digest without destructive database downgrades.
- **Known limitation (first administrator recovery):** `python scripts/manage.py reissue-first-admin` works only on installations initialised with v0.1.2 or later (which record verifiable bootstrap setup evidence). On older installations, the command refuses with: "No unique pending first administrator with verifiable setup evidence. Use the original setup link if it still works. Otherwise ask the installation owner for verified recovery before upgrading."
