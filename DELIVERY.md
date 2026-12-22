# Delivery & Release Guide

## Branching & Merging

- **Trunk-based development:** `main` is the single long-lived branch and stays releasable.
- **Pull requests:** Open focused PRs from short-lived topic branches into `main` using standard GitHub pull requests.
- **Merge strategy:** Squash merge once required checks pass. Keep commits clean and atomic so any change is easy to review or revert.

## Continuous Integration

Every pull request and every push to `main` or a `release/*` hotfix branch runs the GitHub Actions CI suite. Pushes are never cancelled part way:

- **Static checks:** TypeScript typecheck (`npm run typecheck`), contract sync (`python scripts/generate_contracts.py --check`), frontend build (`npm run build`), Python lint (`ruff`), and tenancy/migration safety checks.
- **Plan:** `scripts/ci_select_tests.py` chooses the tests and `scripts/ci_shard_tests.py` packs them into shards of equal duration, using the durations and file use recorded by recent `main` runs (a committed seed in `scripts/ci_test_durations.json` until then). A runner's speed varies, so a new measurement of an unchanged test is averaged with its history. A long file is split into test functions, and a long parametrised function into slices of its cases; the pieces go to different shards, and each shard starts its longest files first.
- **Python test suite:** Unit and integration tests via `pytest` (including PostgreSQL and migration/safety tests). Pushes to `main` and `release/*`, nightly and manual runs run every file. A pull request runs the tests marked `invariant`, the test files it changes, and the tests closest to its changed code. Closeness counts what a test shares with the change (words of the changed lines, imports, recorded file use), weighs each by how few tests share it, and prefers short tests. The tests named after a changed file always run, and the closest tests keep a quarter of the time budget when the required tests have used it up.
- **Browser tests:** End-to-end UI journeys via Playwright against a running API and database. A pull request runs those it changes. A change to `apps/web/` also runs the Schedule smoke and gets more workers. The time its required tests leave is split between the closest browser and Python tests in proportion to the related test time on each side, so a web-only change runs mostly browser tests. Python keeps a quarter of the budget if it has the related tests, and never gets more than it would without the web files. Any other product change runs only the closest few browser tests (`CI_PR_BROWSER_FLOOR`), and a docs or CI change none.
- **Other engines:** `python -m pytest tests/cross_browser_smoke.py --browser-engine webkit` (phone and tablet) and `--browser-engine firefox` (desktop) run the core journeys outside Chromium. The default run never collects them; install the engine first with `python -m playwright install --with-deps webkit` (or `firefox`).
- **`ci-gate`:** Single aggregate status check gating merges into `main`.
- **`release`:** On a push to `main`, calls `release.yml` once `ci-gate` has passed. `ci-gate` never waits for it.

A browser shard restores Chromium and its system packages from the cache. When the packages install and the cached browser is complete, it skips `playwright install`; otherwise it downloads the browser again.

Each shard's matrix entry says which services it needs. Only shards with `needs_web: true` install Node and build the web client. A file that runs Node or reads the web client (`WEB_REQUIRED` in `scripts/ci_select_tests.py`) always needs it, whatever its history says.

A test that hangs fails by name after 600 seconds, or 400 in a browser shard (`TEST_TIMEOUT_SECONDS` in `scripts/ci_shard_tests.py`). `@pytest.mark.timeout(...)` replaces the limit for one test, `PYTEST_TIMEOUT` for a whole run. A test stuck inside native code, such as a solver call, only ends with the 30-minute job limit.

Repository or organisation variables size the runs:

- `CI_MAIN_MAX_WORKERS` (120) and `CI_PR_MAX_WORKERS` (16): the most shards for a full run and for a pull request.
- `CI_PR_WEB_MAX_WORKERS` (32, from 1 to 256): replaces `CI_PR_MAX_WORKERS` for a pull request that changes `apps/web/`.
- `CI_PR_BROWSER_FLOOR` (0.0625, from 0 to 0.5): the share of the time budget that the closest browser tests always get when `apps/`, `packages/` or `migrations/` changes. An invalid value of this or `CI_PR_WEB_MAX_WORKERS` gives a warning and the default.
- `CI_MAIN_TARGET_SHARD_SECONDS` (90) and `CI_PR_TARGET_SHARD_SECONDS` (60), or `CI_TARGET_SHARD_SECONDS` for both: the wall time of a shard's pytest step, start-up included. The worker limit comes first, so shards of a full run take longer than this until there are enough runners. A pull request selects tests for its workers' whole target, without deducting start-up.
- `CI_ORG_CONCURRENCY` (unset): the organisation's limit on concurrent jobs. When set, a full run takes `CI_ORG_CONCURRENCY - busy and queued jobs - CI_PR_BUFFER` workers, from 60 up to the smaller of `CI_ORG_CONCURRENCY` and 256. It counts this repository's jobs only. If the value is invalid or GitHub does not answer in time, the run uses `CI_MAIN_MAX_WORKERS`.
- `CI_PR_BUFFER` (16): the runners such a run leaves free for pull requests.

Mark a guard that every pull request must run with `pytest.mark.invariant`. With `guards=(...)`, its integration layer runs only when a path with one of those prefixes changes. A guard that reads every test file needs `guards=("tests/",)`.

### Speed & Skew Budgets

Step summaries compare each run with these targets. They are information only: a missed target never fails a run.

| Measure | Target | Reported by |
|---|---:|---|
| Pull request run | 2 minutes | `ci-gate` |
| `main` run, up to `ci-gate` | 6 minutes | `ci-gate` |
| Shard skew (longest over average) | 1.35x | `ci-gate` by job time, `Save test history` by test time |
| Release | 8 minutes | `record-lkgr` |
| Deploy to one environment, any soak included | 2 minutes | `record-lkgr` and the deploy job |
| Rollback of one environment | 60 seconds | the deploy job |

When a target is missed, `ci-gate` names the slowest job or straggler shard, and `Save test history` names that shard's slowest test. Re-runs report no total time, because it would include the wait between attempts.

### Speed and Scale Tests

Tests marked `cpu_budget` or `wall_benchmark` measure time, so no pull request or `main` push runs them. They have their own lane in `ci.yml` (`scripts/ci_quality.py`): eight standard runners, one test at a time on each, never retried, balanced by recorded duration.

- **Daily:** every such test except the 480-person department, with the nightly CI run.
- **Weekly:** all of them, in the first nightly run that starts on or after Sunday (UTC). GitHub can start a nightly run many hours late or drop it, so the script reads the week from the date and the recorded runs, never from the hour. A test is weekly when its name matches `WEEKLY_ONLY` in the script.
- **On request:** `gh workflow run ci.yml -f quality=daily` (or `weekly`). This also runs the full suite.

The **Speed and scale report** job summary lists failed, slower and missing tests and every recorded value. "Slower" means over 1.5 times the median of up to ten recent runs of the same lane. It is a note, not a failure, because hosted runners differ. The history is the `quality-history` artifact, kept for 90 days; the next run on the same branch reads the newest one.

A failed test, a missing result or lost history opens one alert issue. Later runs update that issue, and the next green run closes it. A daily run never clears a failure of a weekly-only test.

The lane neither starts nor blocks a release. It runs only on `schedule` and `workflow_dispatch`, while the `release` and `red-main-guard` jobs run only on a push to `main` and do not wait for it. Each nightly or requested run has its own concurrency group, so it never holds up a `main` run. A failed lane job is marked red, but the CI run is not.

Add a job to the lane by giving it `needs: quality-plan`, uploading its results as `quality-records-<name>` in the same JSON lines, and listing it in the needs of `quality-report`.

## Releases & Continuous Deployment

### Immutable LKGR Pointer & Change-Aware Releases (`dev` -> `stg` -> `prod`, `dev >= stg >= prod`)

Deployments follow a strict 3-environment progression across the `dev`, `stg`, and `prod` GitHub Environments with **`dev >= stg >= prod`** monotonicity: `dev` tracks verified green `main` first, `stg` promotes the exact same verified `@sha256:...` digest after `dev` succeeds, and `prod` promotes that exact digest only behind required owner approval.

| Environment | When it deploys | On demand |
|---|---|---|
| `dev` | Every green `main` commit with deployable changes | `workflow_dispatch` from `main` |
| `stg` | Every 6 hours at minute 17 UTC (`17 */6 * * *`), from the LKGR image | `workflow_dispatch`, `v*` and `v*-rc.*` tags |
| `prod` | Never on a schedule | `workflow_dispatch` with `promote_production=true` or a `vX.Y.Z` tag, then owner approval |

Every push to `main` is verified by the full `CI` workflow (`static`, `tests`, `full-suite`, `browser`, `ci-gate`). Once `ci-gate` succeeds, the `release` job in `ci.yml` calls `.github/workflows/release.yml` (`workflow_call`) with its own run ID and commit. The release runs only when `github.ref == 'refs/heads/main'` and `github.sha == inputs.ci_head_sha`, so it always releases the exact commit that run verified, however many pull requests have merged since. The release is part of the `CI` run, so a failed release turns that run red, and the next `main` run starts only after the release ends. To retry, re-run the failed jobs.

A called workflow keeps its caller's event, so `github.event_name` is `push` in these releases. `release.yml` recognises them by `inputs.ci_run_id`.

The steps are:

1. **`plan-release` (change-aware gate, `< 15s`):** Checks out full git history (`fetch-depth: 0`), reads and snapshots the prior Last Known Good Release (LKGR) JSON record from repository variable `vars.SHIFTEZ_LKGR_STATE` (`scripts/ci_lkgr_revert.py lkgr-check`), and runs `scripts/ci_change_scope.py` against `prior_lkgr_sha..GITHUB_SHA` (failing closed as `deployable_changed=true` whenever `SHIFTEZ_LKGR_STATE` is unset, invalid, or the diff cannot be computed). Outputs explicit environment flags (`run_dev`, `run_stg`, `run_prod`) and the captured `prior_lkgr_json`.
   - **Docs/tests-only green `main` commits (`deployable_changed=false` with valid prior LKGR):** Enters `mode=skip_build`, skips `build-and-publish` and `deploy-dev` in seconds, and advances the LKGR commit pointer while reusing the existing verified immutable `@sha256:...` digest.
   - **Deployable changes (`deployable_changed=true`):** Enters `mode=build` and runs the build, scan, attest, and `deploy-dev` pipeline (`run_dev=true`, `run_stg=false`, `run_prod=false`). Staging follows on the schedule below.
2. **`build-and-publish`:** Builds the production container image once from `infra/Dockerfile`, scans it with Trivy (`CRITICAL,HIGH`, ignoring unfixed), generates an SPDX SBOM, runs an import smoke check (`apps.api.main`), publishes to `ghcr.io/shiftez-ai/shiftez-public:sha-<short>` (+ `:vX.Y.Z` on version tags), extracts its exact registry `@sha256:...` digest, and attaches build provenance + SBOM attestations. The image label `ai.shiftez.database-roles-sha256` holds the SHA-256 of `infra/database-roles.sql`, so a deploy host can confirm its own copy matches before it runs migrations.
3. **`deploy-dev`:** Automatically deploys that exact `@sha256:...` digest (zero rebuild) to the `dev` GitHub Environment when `run_dev == 'true'` and `vars.DEPLOY_ENABLED == 'true'`, emitting `dev_deployed=true` only after a live deploy succeeds (`false` on dry-run summary). Skipped automatically on `v*` tag pushes and non-`main` dispatches so backports never downgrade `dev`.
4. **`deploy-staging`:** Runs for scheduled promotions, manual dispatches, version tags, and rollbacks. Promotes that exact `@sha256:...` digest (zero rebuild) to the `stg` GitHub Environment after `deploy-dev` succeeds (or was intentionally skipped when `run_dev != 'true'`), emitting `staging_deployed=true` only after a live deploy succeeds (`false` on dry-run summary), running pre-migration checks (`check-migrations`), additive migrations (`migrate`), zero-downtime `api-next` swap (`infra/compose.yml`), `/health/ready` + worker heartbeat verification, and schema-pinned automatic rollback (`PRIOR_SCHEMA_REV == SCHEMA_REV_AFTER` with no migration applied; failing closed loudly for roll-forward whenever a migration ran or the prior schema revision is missing/mismatched) (`scripts/deploy_digest.sh`).
   - **Forward only (`deploy-dev` and `deploy-staging`):** Just before SSH, a release from `CI` or a scheduled promotion compares its commit with the LKGR commit read by `plan-release` and with `SHIFTEZ_LKGR_STATE` as the deploy job sees it. If either is not an ancestor (`git merge-base --is-ancestor`), the job skips the out-of-order deploy, reports `dev_deployed=false` or `staging_deployed=false`, and LKGR stays where it is. If the commits cannot be compared, the job fails. Tier 0 rollbacks, version tags, and manual dispatches skip this check. It needs `SHIFTEZ_LKGR_STATE`, so it does nothing until `SHIFTEZ_LKGR_VAR_TOKEN` is configured.
5. **`record-lkgr`:** Runs only on verified green `main` after `build-and-publish` + `deploy-dev` succeed with `deploy-staging` skipped (or all three cleanly skip on `skip_build`), verifies commit monotonicity (`git merge-base --is-ancestor "$PRIOR_SHA" "$GITHUB_SHA"`) using `plan-release`'s captured `prior_lkgr_json` so an older slower run can never move LKGR backwards, computes the immutable LKGR JSON record via `scripts/ci_lkgr_revert.py lkgr-advance`, records `dev_deployed` and `staging_deployed` explicitly in the Step Summary and `lkgr-metadata.json`, uploads `lkgr-state.json` + `lkgr-metadata.json` in the `lkgr-state` workflow artifact, and optionally updates repository variable `SHIFTEZ_LKGR_STATE` when `secrets.SHIFTEZ_LKGR_VAR_TOKEN` is configured (re-checking live monotonicity under the `lkgr-state-main` concurrency lock, and logging a one-line note without failing the run if the token is unset or lacks repository variable write scope).

### Scheduled Staging Promotion

Every 6 hours, `release.yml` promotes the LKGR image to `stg`. It never builds, and it can never deploy `dev` or `prod`.

1. `plan-release` reads `SHIFTEZ_LKGR_STATE`. If there is no valid record, it writes a note to the Step Summary and nothing else runs. The record exists only after `SHIFTEZ_LKGR_VAR_TOKEN` is configured and a release has finished.
2. It checks the digest in the registry and its build provenance (`gh attestation verify`), as a rollback does. Any mismatch fails the run.
3. `deploy-staging` deploys that digest (`mode=promote_lkgr`) with the deploy scripts from the LKGR commit, because the head of `main` may not be verified yet. If LKGR has moved on since the plan, it skips and the next run promotes the newer image.

After a docs-only commit, the LKGR commit is newer than the commit its image was built from. The host is given the image's own commit, because it checks that against the image label.

The schedule does not know what was deployed to `stg` by hand. A rollback, tag, or manual dispatch on `stg` is replaced by the LKGR image at the next run. To hold `stg`, set its `DEPLOY_ENABLED` variable to `false`; this also stops manual deploys and rollbacks there.

### Red-`main` Fail-Closed Gate & Guarded Revert Engine

Red `main` CI runs fail closed: `release.yml` never builds, deploys, or advances the LKGR pointer (LKGR stays frozen on the last verified green `main` digest). When `ci-gate` fails on a push to `main`, the `red-main-guard` job in `ci.yml` runs `scripts/ci_lkgr_revert.py red-main-action`:

- **Single-retry flake filter:** Retries only the failing test nodeids once (at most 25, and only when nothing but tests failed; otherwise it opens the alert issue without a retry); transient flakes that pass on retry (`retry_exit_code == 0`) are logged as warnings without opening a revert PR.
- **Migration safety guard (Hard Product Invariant #3):** If the offending commit touches `migrations/versions/` or `migrations/safety_declarations.json` (or cannot be inspected cleanly / produces a revert conflict), automated revert is **blocked** in favor of an idempotent high-priority roll-forward alert issue.
- **Guarded Revert PR:** Confirmed non-migration failures open an idempotent Pull Request from `revert/auto-<short_sha>` targeting `main` — never pushing directly to `main`.
- **Reviewing a revert PR:** A `main` run can cover several merges, so check that the reverted commit is the cause. GitHub may not start CI for a pull request opened with the workflow token; if `ci-gate` is missing, close and reopen it. The repository setting **Allow GitHub Actions to create and approve pull requests** must be on; while it is off, the job fails with a link to the pushed branch.

### Production Releases (Owner-Approved `prod` Promotion)

Production releases are cut from verified commits on `main` (or emergency `release/vX.Y` backport branches) using annotated semantic version tags, or manually triggered via `workflow_dispatch` with `promote_production=true`:

```bash
git tag -a vX.Y.Z -m "Release vX.Y.Z"
git push origin vX.Y.Z
```

1. `build-and-publish` verifies the tag matches `apps/api/version.py` (`vX.Y.Z` and patch tags `vX.Y.(Z+1)`), builds once, scans with Trivy, generates the SPDX SBOM, runs the import smoke check, publishes, and attests the immutable digest.
2. `deploy-dev` runs on `workflow_dispatch` from `main` (`dev` -> `stg` -> owner-approved `prod`), while `v*` tag pushes (including Tier 2 backport tags `vX.Y.(Z+1)`) intentionally **skip `deploy-dev`** (`run_dev=false`) so `dev` is never downgraded below `main` (`dev >= stg >= prod`).
3. `deploy-staging` deploys and verifies that exact `@sha256:...` digest on `stg`.
4. `deploy-production` targets the protected `prod` GitHub Environment and pauses for required owner approval before promoting the exact same `@sha256:...` digest (zero rebuild) via `api-next` zero-downtime swap, health/worker verification, and schema-pinned automatic rollback (`PRIOR_SCHEMA_REV == SCHEMA_REV_AFTER` with no migration applied; failing closed loudly for roll-forward whenever a migration already upgraded `alembic_version` or the prior schema pin is missing/mismatched). Pre-release `-rc.*` tags stop at `stg` and never queue `deploy-production`.

Self-hosted deployments pull published images strictly by SHA-256 digest (`infra/compose.yml`). Deployment configuration, environment files, host addresses, and secrets live solely in GitHub Environments and on deployment hosts—never in this repository.

### Private Deploy Settings & Public Logs

This repository's Actions logs are public, and GitHub prints variables in them. Store these as **secrets** on each GitHub Environment; `release.yml` never reads them from variables:

- Required: `DEPLOY_SSH_HOST`, `DEPLOY_SSH_USER`, `DEPLOY_SSH_KEY`, `DEPLOY_SSH_KNOWN_HOSTS`
- Optional: `DEPLOY_COMMAND`, `DEPLOY_SSH_PORT`, `DEPLOY_TAILSCALE_CLIENT_ID`, `DEPLOY_TAILSCALE_AUDIENCE`, `DEPLOY_TAILSCALE_TAG`

Use Environment secrets, not repository secrets. GitHub drops any job output that contains a secret's value, so a repository-wide port such as `22` could remove image digests from the release plan.

`DEPLOY_HEALTH_URL` and `DEPLOY_SMOKE_BASE_URL` can be secrets or variables; use secrets when the address is private. `DEPLOY_ENABLED`, `DEPLOY_REMOTE_DIR`, `DEPLOY_COMPOSE_*`, `DEPLOY_STATE_FILE`, `DEPLOY_READY_TIMEOUT`, `DEPLOY_SOAK_*`, and `DEPLOY_USE_SUDO` are variables.

The deploy jobs capture all SSH output in a private temporary file and delete it. The log shows only success or the exit code: `2` means the receiver refused the request, `3` that its deploy slot was busy, `255` usually that SSH could not connect. To see why a deploy failed, including whether it rolled back or needs a roll-forward, look on the host. `scripts/deploy_digest.sh` keeps no log of its own, so have a `DEPLOY_COMMAND` wrapper save its output there.

### Optional Post-Cutover Soak Check

After a deploy passes its readiness and smoke checks, `scripts/deploy_digest.sh` can keep watching it before recording it as good. Set these variables on each GitHub Environment:

| Variable | Value |
|---|---|
| `DEPLOY_SOAK_SECONDS` | How long to watch, from `0` to `1800`; the deploy jobs reject anything else before SSH. For example, `30` on `dev` and `180` on `stg` and `prod`. Unset or `0` turns the soak off. |
| `DEPLOY_SOAK_INTERVAL` | Seconds between checks, from `1` to `999` (default `10`). |

Each check needs HTTP 200 from `DEPLOY_HEALTH_URL` (when set) and healthy `api` and `worker` containers that have not restarted or been replaced. The first failure triggers the same schema-pinned rollback as a failed readiness check. Hosts can also pass `--service-health-url` to check the worker heartbeat through `/health/service`.

When `DEPLOY_COMMAND` is set, the soak values are not sent, because the host-local wrapper accepts a fixed set of arguments. To soak there, have the wrapper set `DEPLOY_SOAK_SECONDS` when it calls `scripts/deploy_digest.sh`.

### Optional Tailscale Connectivity (GitHub OIDC)

When a deploy host is reachable only over Tailscale, `deploy-dev`, `deploy-staging`, and `deploy-production` can join the tailnet for the length of the job. No Tailscale credential is stored: `scripts/ci_tailscale_oidc.py` exchanges the job's GitHub OIDC token for a short-lived API token, then mints a single-use, ephemeral, preauthorized auth key that expires after 5 minutes. The job checks that the host is reachable, deploys over SSH as usual, and always logs the node out.

Set these secrets on each GitHub Environment (`dev`, `stg`, `prod`):

| Secret | Value |
|---|---|
| `DEPLOY_TAILSCALE_CLIENT_ID` | Client ID of the Tailscale federated identity. Leave it unset to deploy over direct SSH. |
| `DEPLOY_TAILSCALE_AUDIENCE` | Audience shown for that identity, normally `api.tailscale.com/<client ID>`. |
| `DEPLOY_TAILSCALE_TAG` | Tag for the temporary node, such as `tag:ci-deploy`. |

Once the client ID is set, the other two are required, and the job stops before SSH if any value is missing or malformed. `DEPLOY_SSH_HOST` must then be the host's Tailscale name or IP address. Nothing here runs unless `DEPLOY_ENABLED` is `true`.

In Tailscale, for each environment:

1. Create a federated identity for the GitHub Actions issuer with only the `auth_keys` write scope and that environment's tag.
2. Restrict its subject to this repository and environment, never a wildcard. Repositories with immutable subjects use `repo:<owner>@<owner ID>/<repo>@<repo ID>:environment:<environment>`; others use `repo:<owner>/<repo>:environment:<environment>`.
3. Allow the tag to reach only the deploy host's SSH port in the tailnet policy.

## 3-Tier Hotfix & Emergency Rollback Runbook

When a production incident occurs, choose the lowest tier that safely restores service without violating Hard Product Invariants (clinical safety rules, multi-tenant isolation, append-only migrations):

### Tier 0 — Instant Recovery (`< 60s`, Zero Rebuild)

Use when service must be restored immediately and the target image is compatible with the current database schema:

1. **Feature-flag off** (if the faulty behavior is guarded by a runtime setting/flag), **or**
2. **Instant LKGR `@sha256:...` digest rollback** via the **Release** workflow (`workflow_dispatch`):
   - Set `rollback_digest` to the verified `sha256:<64hex>` digest from `SHIFTEZ_LKGR_STATE`, the `lkgr-state` artifact, or the previous verified release summary.
   - Select `rollback_target` (`dev`, `stg`, `prod`, or `all`; default `stg`, used only when `rollback_digest` is non-empty):
     - `dev`: rolls back `dev` only (`run_dev=true, run_stg=false, run_prod=false`).
     - `stg` (default): rolls back `stg` only (`run_dev=false, run_stg=true, run_prod=false`).
     - `prod`: rolls back `prod` directly after `plan-release` (`run_dev=false, run_stg=false, run_prod=true`) — still strictly gated on `environment: prod` required reviewer approval — without touching or downgrading `dev` or `stg`.
     - `all`: rolls back `dev` -> `stg` -> owner-approved `prod` (`run_dev=true, run_stg=true, run_prod=true`).
   - `plan-release` strictly validates `^sha256:[0-9a-f]{64}$` and `rollback_target`, verifies the digest exists in `ghcr.io/shiftez-ai/shiftez-public` via `docker buildx imagetools inspect`, verifies build provenance attestation via `gh attestation verify` against this repository (failing closed on unverified or foreign-repo images), skips `build-and-publish` completely (zero rebuild), and routes the exact verified digest directly to the selected environment(s).
   - `scripts/deploy_digest.sh` swaps cleanly via `api-next` when the database `alembic_version` matches the rollback digest's schema. Under expand/contract migrations, if the database schema already moved forward to a revision the older image does not contain, `check-migrations` fails closed loudly before touching live containers — proceed to Tier 1 or Tier 2 to roll forward.

### Tier 1 — Default Hotfix (Roll Forward from `main`)

Use whenever `main` is releasable (the default path, and mandatory whenever an irreversible/forward schema migration already ran):

1. Open a minimal fix PR + regression test targeting `main` and merge once `ci-gate` is green.
2. Full `main` CI runs and calls `.github/workflows/release.yml` automatically, deploying the new verified digest to `dev` and advancing LKGR. The next scheduled promotion takes it to `stg`; step 3 does so at once.
3. Cut and push the next annotated release tag `vX.Y.Z` (or run `Release` `workflow_dispatch` with `promote_production=true`) to deploy `stg` and queue owner-approved promotion of that exact verified digest to `prod`.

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
   `release.yml` verifies the tag matches `apps/api/version.py`, builds/scans/attests the immutable digest, skips `deploy-dev` (preserving `dev >= stg >= prod` monotonicity because the fix already landed on `main`), verifies it on `stg` with smoke checks, and queues owner-approved `prod` promotion (without overwriting `main`'s LKGR pointer).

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

## Load Testing

`python -m scripts.performance_load_self --profile smoke` starts its own API, worker and PostgreSQL database, seeds synthetic data, runs the load, checks the stored records against every acknowledged write, and removes the instance. It takes no address and refuses every target except the loopback port it opened. Build the web client first, and set `ROTA_ALLOW_TEST_ROLES=yes`, `ROTA_ALLOW_DISPOSABLE_TEST_DB=yes` and a loopback `TEST_POSTGRES_URL`.

| Profile | Load | Duration after seeding |
|---|---|---|
| `smoke` | 12 staff, 3 planners editing one rota | 30 seconds, plus the end of the auto-schedule run |
| `ramp` | 25 to 200 staff, 6 planners editing one rota | 7.5 minutes |
| `soak` | 60 staff, 4 planners editing one rota; reports growth in memory, connections and queues | 45 minutes |

The run writes `<profile>.json`, `<profile>.md` and `server.log` to `--out` (default `reports/load-self`). Wrong or lost data, data of another organisation, any 5xx and any unexpected refusal fail it. Times and growth are reported only. The solver uses one worker unless `ROTA_SOLVER_WORKERS` is set. `scripts/performance_load_200.py` remains the only harness for a deployed target.

## Data Safety & Backups

- **Expand/contract migrations:** Never edit, rename, or delete landed migrations. Introduce schema changes additively, deploy code that supports both shapes, backfill safely, and only remove legacy columns or tables in a later release.
- **Pre-migration checks:** Run `python scripts/manage.py check-migrations` before applying upgrades in production (`python scripts/manage.py migrate`).
- **Host-side backups:** Deployment hosts must run automated, encrypted PostgreSQL backups stored off-host and verified with periodic restore drills (`scripts/backup.py`, `scripts/restore_drill.py`) before and between releases.
- **Schema-pinned rollback:** Because migrations are additive and images are immutable by digest, application rollbacks redeploy the previous verified `@sha256:...` digest without destructive database downgrades whenever the prior digest's recorded schema revision matches the current database (`PRIOR_SCHEMA_REV == SCHEMA_REV_AFTER` and no schema migration was applied). If a migration already advanced `alembic_version` or the schema pin is missing/mismatched, `scripts/deploy_digest.sh` refuses automatic downgrade and fails loudly for roll-forward.
- **Known limitation (first administrator recovery):** `python scripts/manage.py reissue-first-admin` works only on installations initialised with v0.1.2 or later (which record verifiable bootstrap setup evidence). On older installations, the command refuses with: "No unique pending first administrator with verifiable setup evidence. Use the original setup link if it still works. Otherwise ask the installation owner for verified recovery before upgrading."
