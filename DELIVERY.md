# Delivery & Release Guide

## Branching & Merging

- **Trunk-based development:** `main` is the single long-lived branch and stays releasable.
- **Pull requests:** Open focused PRs from short-lived topic branches into `main` using standard GitHub pull requests. Include `Closes #N`, `Fixes #N`, `Resolves #N`, `Refs #N` or `No issue: <reason>` in the description and add a `kind:*` label. After correcting either, re-run `review-gate` to check the live description and labels.
- **Draft first, then Ready:** A draft runs only **Static checks**, so it uses no test, browser or web-build runners. For a critical change, in this order: mark it **Ready**, which starts Ready test selection (full Python tests, plus full or narrowed browser tests as below) → independent review → `VERDICT: GO (<sha>)` → `gh pr merge <N> --auto --squash --match-head-commit <sha>`. Never ask for a verdict on a draft's run.
- **Merge strategy:** Squash merge once `ci-gate` and `review-gate` are both green, by name, on the final head commit, and have the merge match that commit. The standard way for a Ready pull request is `gh pr merge <N> --auto --squash --match-head-commit <sha>`, which merges once both are green. The `main` ruleset requires both checks and nobody can bypass it. Keep commits clean and atomic so any change is easy to review or revert.
- **Ordinary changes** (client only, tests only, docs, routine API reads): The author merges their own pull request.
- **High-risk changes** (domain, solver, worker, stored jobs, migrations, auth, and anything that writes mandatory clinical safety rules): Coordinate these merges and land them one at a time. `ci-gate` escalates paths in `FULL_CI_PATHS` (`scripts/ci_select_tests.py`) by itself, from the pull request's first Ready run (every Python test, plus either every browser test or—for backend-only critical paths outside `FULL_CI_EXTRA_PATHS` with populated test history—browser invariants, changed browser tests, and affected browser tests). For a high-risk change outside them, add the `full-ci` label or start a manual run. The final head commit always needs an independent review, even where `review-gate` does not ask for one; add the `needs-review` label in that case.
- **Red `main`:** Whoever merged last investigates first and announces that they own it. Pause further merges in the affected area until the cause is clear.
- **Failing checks:** Never re-run a failing or flaky check until it turns green. Find the cause and fix it. With `--auto` on, a green re-run merges at once, so prove the cause before any re-run.

## Continuous Integration

Every pull request and every push to `main` or a `release/*` hotfix branch runs the GitHub Actions CI suite. Pushes are never cancelled part way:

- **Static checks:** TypeScript typecheck (`npm run typecheck`), contract sync (`python scripts/generate_contracts.py --check`), Python lint (`ruff`), and tenancy/migration safety checks.
- **Build web client:** The frontend build, which also fails on a new import cycle between the compiled modules. It runs beside **Static checks**, and `ci-gate` needs both.
- **Plan:** `scripts/ci_select_tests.py` chooses the tests and `scripts/ci_shard_tests.py` packs them into shards of equal duration, using the durations and file use recorded by recent `main` runs (a committed seed in `scripts/ci_test_durations.json` until then). A runner's speed varies, so a new measurement of an unchanged test is averaged with its history, and one run raises a duration by half at most (`MAX_UPWARD_FACTOR` in `scripts/ci_test_history.py`; tests under a second can rise faster). A failed test keeps its earlier duration. A long file is split into test functions, and a long parametrised function into slices of its cases; the pieces go to different shards, and each shard starts its longest files first.
- **Python test suite:** Unit and integration tests via `pytest` (including PostgreSQL and migration/safety tests). Pushes to `main` and `release/*`, merge group checks, nightly and manual runs run every file, and so does a pull request that is labelled `full-ci` or changes a path in `FULL_CI_PATHS`. Any other pull request runs the tests marked `invariant`, the test files it changes, every test file that directly or transitively imports a changed `tests/*.py` module (escalating a ready pull request to a full run when forced reverse importers exceed the ordinary pull-request time budget), and the tests closest to its changed code. Closeness counts what a test shares with the change (words of the changed lines, imports, recorded file use), weighs each by how few tests share it, and prefers short tests. The tests named after a changed file always run, and the closest tests keep a quarter of the time budget when the required tests have used it up. A change to `apps/web/src/` also always runs, beside that budget, each `tests/test_client_*.py` that names a changed module (`forms.js`, `forms.ts`) and each that names no client module at all. A module that is only imported by a named one does not count; `main` covers those tests.
- **Browser tests:** End-to-end UI journeys via Playwright against a running API and database. A pull request runs those it changes. A change to `apps/web/` also runs the Schedule smoke and gets more workers, and one to a file that much of the client depends on runs every browser test (`CI_PR_WEB_BLAST_THRESHOLD`). Otherwise, the time its required tests leave is split between the closest browser and Python tests in proportion to the related test time on each side, so a web-only change runs mostly browser tests. Python keeps a quarter of the budget if it has the related tests, and never gets more than it would without the web files. Any other product change runs only the closest few browser tests (`CI_PR_BROWSER_FLOOR`), and a docs or CI change none.
- **Other engines:** `python -m pytest tests/cross_browser_smoke.py --browser-engine webkit` (phone and tablet) and `--browser-engine firefox` (desktop) run the core journeys outside Chromium. The default run never collects them; install the engine first with `python -m playwright install --with-deps webkit` (or `firefox`).
- **`ci-gate`:** Single aggregate status check gating merges into `main`. A draft's run reports it as `ci-gate (draft)`, which never satisfies the required check, so auto-merge waits for the run that marking it ready starts.
- **Draft pull request:** Runs **Static checks** only. `plan`, `web-build`, `tests` and `browser` are skipped even when the draft has a `full-ci` label or changes a critical path. Marking it ready starts a new run by the ordinary rules.
- **Full run of a pull request:** A Ready pull request that changes a critical or high-risk path runs every Python test, sized like a `main` run, on its first Ready run and every later one. No label is needed. The paths are `FULL_CI_PATHS` in `scripts/ci_select_tests.py`: `CRITICAL_PATHS`, which `review-gate` uses too, and `FULL_CI_EXTRA_PATHS`. When a pull request touches strictly backend-only critical paths outside `FULL_CI_EXTRA_PATHS` (no frontend, contract, web-asset, workflow, script, infra, or test-infra changes) and cached test history proves the affected browser tests, it retains every Python test, every browser invariant, directly changed browser tests, and statically or history-proven affected browser tests; missing or incomplete history falls back safely to every browser test. Any change to `FULL_CI_EXTRA_PATHS`, contracts, web/client assets, workflows, scripts, infra, test-infra, or a PR labelled `full-ci` (as well as every `main` and `release/*` push) runs every browser test too. The plan and its step summary name the files that caused it. A change to only tests or docs stays an ordinary run, except for the shared test harnesses in `FULL_CI_EXTRA_PATHS` (`tests/conftest.py`, `tests/unit_seed.py`, `tests/test_browser.py`, and `tests/browser_seed.py`).
- **First stage of a full pull request run:** Off until the repository variable `CI_PR_FIRST_STAGE_MINUTES` is set. The **First stage** jobs run the tests most likely to fail for the change, in a few shards. The full suite starts only after all of them pass. It is planned as if there were no first stage, so it runs every test, these included. A first-stage shard in which pytest ran no test, such as for a name that it cannot find, only warns, because the full suite decides. When the first stage does not pass, no other shard starts, `ci-gate` fails, and its summary says that the full suite did not run. `scripts/ci_first_stage.py` ranks the tests: 30% of the time goes to those that failed in the last three failed runs of the pull request, the rest to the test files it changes and the tests that share the most with its changed lines. Setting the variable to 0 turns the stage off again for every pull request, and the `full-ci` label for one. Runs of `main`, `release/*`, a merge group, the nightly and manual runs never have a first stage.
- **`full-ci` label:** Gives any other Ready pull request the same full run, so that one run satisfies `ci-gate` without a second, manual run of the same commit. The label is read from the event that starts the run: apply it before you push, or close and reopen the pull request afterwards. Re-running an old run keeps the labels it started with. Adding or removing a label starts no run on purpose: every label would then cancel the checks in progress, and a run that skipped `ci-gate` for an unrelated label would count as passed. The run stays a pull request run, so it never saves test history, opens a revert, releases or starts the quality lane.
- **Re-run against a newer `main`:** Compare the first parent of `merge_commit_sha` (`gh api repos/ShiftEZ-ai/shiftez/pulls/<N>`) with current `main`; if it is older, close and reopen once, check again, and once it matches current `main` close and reopen a second time (the second run replaces the first), then verify `"Merge ... into ..."` in the first finished job.
- **`review-gate`:** Runs in its own workflow, `.github/workflows/review-gate.yml`, and passes a routine pull request in seconds. It compares the file list with the live head and changed-file count. An incomplete response fails the check, and changes at or above GitHub’s file limit require review. Only authors listed in `BOT_AUTHORS` in `scripts/ci_review_gate.py` are exempt from the description and label requirements. Any pull request that changes a critical path (`CRITICAL_PATHS` in `scripts/ci_review_gate.py`) or has the `needs-review` label waits for an independent review: an owner, member or collaborator posts `VERDICT: GO (<sha>)` on a line of its own, in a comment or a review, with at least 7 characters of the current head commit. A new push needs a new verdict. A new or edited comment with such a verdict re-runs only this check, in about 5 seconds, when its author may approve and the latest run for the head commit has finished without passing. A verdict in a review, or a label, starts no run: re-run the `review-gate` job yourself. The workflow token sees a private organisation member only as `CONTRIBUTOR`. Such a verdict also counts when the optional repository variable `CI_REVIEW_APPROVERS` (logins separated by commas or spaces) lists its author, or when GitHub confirms that the author can write to the repository. The job names every verdict that it ignores and why. It always runs `main`'s copy of `scripts/ci_review_gate.py`, so a change to the script applies once it is merged.
- **`release`:** `release-trigger.yml` starts `release.yml` after a successful `CI` workflow on `main` or `release/*`. It passes the verified run ID and head SHA, so the CI concurrency lock is released as soon as `ci-gate` finishes.

Pull request shards (including the first stage) can opt into the pinned python-build-standalone archive with the repository variable `CI_PR_STANDALONE_PYTHON=true`. It defaults to off. Only the first ordinary shard on `main` can populate the cache. A missing or invalid archive, a different Python patch version, or a failed startup probe as the runner or an unprivileged user leaves `setup-python` in use. Main, releases and guard jobs always keep their existing interpreter. The alternative build bundles different SQLite and OpenSSL versions. Clear the variable to disable it.

A browser shard restores Chromium and its system packages from the cache. When the packages install and the cached browser is complete, it skips `playwright install`; otherwise it downloads the browser again.

An invariant module with no unit cases declares `pytest.mark.integration` in its module-level `pytestmark`. When only its unit layer is requested, Plan lists the module in its log and leaves it out of the matrix. A changed module, a matching guard or a full selection still runs it in full.

Each shard checks the SHA-256 of the downloaded `ci-plan` against the Plan job's output and checks its bucket size against the matrix. A failed-job rerun can reuse the same plan. If the plan has expired or changed, re-run the whole workflow. A missing or empty shard fails. Pytest may collect no runnable tests only when it excluded benchmarks alone or when a second, unit-only pass finds no matches after a successful full pass.

Each shard's matrix entry says which services it needs. Only shards with `needs_web: true` install Node and fetch the web client. A file that runs Node or reads the web client (`WEB_REQUIRED` in `scripts/ci_select_tests.py`) always needs it, whatever its history says.

**Build web client** (the `web-build` job) builds the web client once per run. The `web-client` artifact holds `apps/web/dist` and the compiled modules in `.run/web-build/modules`, with a stamp (`client-source.sha256`) of the sources they were built from. The shards start when **Build web client** and **Plan** have passed, without waiting for **Static checks**, download it, and check it with `python scripts/compiled_client.py`. A shard whose artifact is missing or was built from other sources fails; it never builds its own. The check hands the modules to the tests in `ROTA_CLIENT_MODULES`. Outside CI that variable is not set, and the tests compile the modules themselves. The shared client artifact is kept for one day, so a single failed shard can be restarted only within a day; later, re-run the whole run.

A test that hangs fails by name after 600 seconds, or 400 in a browser shard (`TEST_TIMEOUT_SECONDS` in `scripts/ci_shard_tests.py`), printing the main thread traceback and every worker thread's stack via `pytest-timeout`. `@pytest.mark.timeout(...)` replaces the limit for one test, `PYTEST_TIMEOUT` for a whole run. A test stuck inside native code, such as a solver call, only ends with its shard: after 24 minutes (`SHARD_LIMIT_SECONDS`, less with `CI_SHARD_LIMIT_SECONDS`) a shard names the tests that still run, sends `SIGUSR1` to print their stacks via `faulthandler`, stops every process it started and fails, so that its log and records survive the 30-minute job limit. Periodic mid-test `faulthandler` stack dumps are intentionally disabled to avoid CPython 3.13 cross-thread frame-walking crashes during live tests.

Repository or organisation variables size the runs:

- `CI_MAIN_TARGET_SHARD_SECONDS` (600, up to 1,200) sizes a full run: the wall time of a shard's pytest step, start-up included. The plan makes as many shards as the recorded test time needs, at most 256, whatever number of jobs GitHub runs at once. So it needs no token and no setting for that limit. More shards end one run sooner but cost about 1.8 runner minutes each, which every waiting run pays for. A pull request that runs every test, by its label or its paths, counts as a full run.
- `CI_MAIN_MAX_WORKERS` and `CI_PR_FULL_MAX_WORKERS` (both 256): an optional ceiling on the shards of a full run, for `main` and for a pull request. Too low a ceiling makes shards reach their 24-minute limit.
- `CI_PR_MAX_WORKERS` (16): the most shards for an ordinary pull request.
- `CI_PR_WEB_MAX_WORKERS` (32, from 1 to 256): replaces `CI_PR_MAX_WORKERS` for a pull request that changes `apps/web/`.
- `CI_PR_WEB_BLAST_THRESHOLD` (0.25, above 0 and up to 1): a pull request that changes a web file with at least this reach runs every browser test. Its Python tests stay the same. The plan reads the reach from the checkout, not from a list of names. An HTML page, the stylesheets and scripts it links, and what its plain scripts import reach everything (1). Any other module in `apps/web/src/` reaches the share of modules that import it directly. Any other file in `apps/web/public/` reaches the share of recorded browser tests that load it. Everything else, such as `tsconfig.json` or a deleted file, reaches nothing. The plan and the step summary name the files that crossed the threshold.
- `CI_PR_FULL_WEB_WORKERS` (60, from 1 to 256): the most shards for such a pull request, instead of `CI_PR_WEB_MAX_WORKERS`.
- `CI_PR_FIRST_STAGE_MINUTES` (0, from 0 to 200): the runner minutes of the first stage of a full pull request run, start-up included. 0 means no first stage. 20 is the tested size, about seven shards; twice as much stops few more runs.
- `CI_PR_BROWSER_FLOOR` (0.0625, from 0 to 0.5): the share of the time budget that the closest browser tests always get when `apps/`, `packages/` or `migrations/` changes. An invalid value of any `CI_PR_WEB_*`, `CI_PR_FULL_WEB_WORKERS` or `CI_PR_BROWSER_FLOOR` variable gives a warning and the default.
- `CI_PR_TARGET_SHARD_SECONDS` (60): the same target for an ordinary pull request. It selects tests for its workers' whole target, without deducting start-up. `CI_TARGET_SHARD_SECONDS` sets both targets.

Mark a guard that every pull request must run with `pytest.mark.invariant`. With `guards=(...)`, its integration layer runs only when a path with one of those prefixes changes. A guard that reads every test file needs `guards=("tests/",)`. These guards count towards the time budget of an ordinary pull request. A short guard that must not take the place of another test belongs in `EXTRA_GUARDS` in `scripts/ci_select_tests.py` instead, without the marker: it runs on top of the budget when one of its paths changes.

### Speed & Skew Budgets

Step summaries compare each run with these targets. They are information only: a missed target never fails a run.

| Measure | Target | Reported by |
|---|---:|---|
| Pull request run | 2 minutes | `ci-gate` |
| `main` run, up to `ci-gate` | 6 minutes | `ci-gate` |
| Shard skew (longest over average) | 1.35x | `ci-gate` by job time, `Save test history` by test time |
| Release, from plan to LKGR | 8 minutes | `record-lkgr` |

Deploys and rollbacks run in the private deploy repository, which times them. Aim for 2 minutes per environment, any soak included, and 60 seconds for a rollback.

When a target is missed, `ci-gate` names the slowest job or straggler shard, and `Save test history` names that shard's slowest test. Re-runs report no total time, because it would include the wait between attempts.

### Quality Lane: Speed, Scale, Load, Browsers, Screens and Random Data

Tests marked `cpu_budget` or `wall_benchmark` measure time, so no pull request or `main` push runs them. They have their own lane in `ci.yml` (`scripts/ci_quality.py`): eight standard runners, one test at a time on each, never retried, balanced by recorded duration. The lane's other jobs start when these eight shards have finished, so it never uses more than eight runners.

- **Daily:** every such test except the 480-person department, and the daily jobs below, with the nightly CI run.
- **Weekly:** everything, in the first nightly run that starts on or after Sunday (UTC). GitHub can start a nightly run many hours late or drop it, so the script reads the week from the date and the recorded runs, never from the hour. A test is weekly when its name matches `WEEKLY_ONLY` in the script.
- **On request:** `gh workflow run ci.yml -f quality=daily` (or `weekly`). This also runs the full suite.

| Job | Lane | What it runs | What fails it |
|---|---|---|---|
| Core journeys | daily | `tests/cross_browser_smoke.py` in WebKit (phone, tablet) and Firefox (desktop) | A failed journey, a page or console error, a failed request |
| Every screen | daily | `scripts/route_screens.py against` the commit of the last run that passed, however old. The first run of all compares with `main` of 24 hours before | A fault that the earlier commit does not have, a screen that could not be captured. A changed picture never does |
| Screen walk | daily | `tests/ui_coverage_walk.py`, in two halves by role: every page of each role at desktop and phone width, with its tabs, toolbar forms, row actions and popups opened. The `ui-coverage-1` and `ui-coverage-2` artifacts (JSON, kept for 7 days) list the synthetic pages and controls found, without pictures or field values | A page that does not load, a control that should open something and does not, a page that reaches less than `tests/ui_coverage_floors.json` |
| Load test | weekly | `scripts/performance_load_self.py`: `ramp` (a normal day with 200 staff, then the breaking point of saves and the saturation of reads) and `soak` (the normal day for 45 minutes) | On the normal day: wrong or lost data, any 5xx, an unexpected refusal. The other two parts only report timeouts. Times and growth are only reported |
| Two API processes | weekly | The PostgreSQL command, write and GET role sweeps and the core Chromium journeys with `API_PROCESSES=2`. Both processes share each test’s database. These two jobs take the screen walk’s slots after both halves finish. | Any failure, including stale state across processes |
| Random rotas | weekly | The `tests/test_generated_*.py` files with `ROTA_HYPOTHESIS_PROFILE=thorough` and a fresh seed | Any failure. The report shows the case and the line that replays it |

All data is synthetic. The **Every screen** report never holds pictures, only words and numbers. Failed core journeys, including the two-process run, upload failure pictures and traces for 7 days. A failed load test uploads the server log for 7 days, shortened to warnings, errors and slow requests. The run checks that this log holds no password or session. A test in `tests/test_ci_quality.py` limits every artifact that can hold pictures to 7 days.

The **Speed and scale report** job summary lists failed, slower and missing tests and every recorded value. Breaches with an open issue (`KNOWN` in the script) are listed apart from new failures, with their issue, and still count as failed. Another breach in the same test is new.

Each shard and job first measures its machine with a fixed piece of work (`scripts/machine_speed.py`), and the history keeps the number. "Slow machine" is a remark beside a result and never changes it. Its limit is provisional until the history holds enough machines.

"Slower or higher" means over 1.5 times the median of up to ten recent runs of the same lane. It covers durations, the p95 of each endpoint under load, and the peaks of memory and database connections. It is a note, not a failure, because hosted runners differ. The history is the `quality-history` artifact, kept for 30 days, the most this repository allows; the next run on the same branch reads the newest one that a scheduled or requested `ci.yml` run left. Each run copies the earlier runs forward.

A failed test, a missing result or lost history opens one alert issue. Later runs update that issue, and the next green run closes it. A daily run never clears a failure of a weekly-only test or job.

The lane neither starts nor blocks a release. It runs only on `schedule` and `workflow_dispatch`, while `release` runs only on a push to `main` or `release/*` and `red-main-guard` only on one to `main`, and neither waits for it. Nightly and requested runs never share a concurrency group with a push, so they never hold up a `main` push run. Requested runs are grouped by branch and `quality`: a new one cancels the older one on a feature branch, but on `main` and `release/*` a started run always finishes and only the newest waiting one is kept. A failed lane job is marked red, but the CI run is not.

Add a job to the lane by giving it `needs: [quality-plan, quality]` and a line in `JOBS`, uploading its results as `quality-records-<name>` in the same JSON lines, and listing it in the needs of `quality-report`. A pytest run writes those lines with `-p scripts.ci_quality` and `QUALITY_JOB` set.

## Deviations

| Rule | Exception | Reason | Review date |
|---|---|---|---|
| At most 3 workflows in a repository | A fourth, `review-gate.yml` | A verdict comment re-runs `review-gate` alone in about 5 seconds, without running `ci.yml` again or risking that a skipped job counts as a passed check | 2027-06-23 |

## Releases & Continuous Deployment

### Immutable LKGR Pointer & Change-Aware Releases (`dev` -> `stg` -> `prod`, `dev >= stg >= prod`)

This repository builds, scans, attests, and publishes images. It never deploys them. `release.yml` hands each verified digest to a private deploy repository, which holds the hosts, credentials, approvals, and deploy logs. No job here connects to a host or uses a GitHub Environment.

Environments keep **`dev >= stg >= prod`** monotonicity. This repository decides which ones to request:

| Trigger | Requested environments |
|---|---|
| Green `main` commit with deployable changes | `dev` |
| Green `main` commit with only docs or tests | none; the existing image is reused |
| Green `release/*` commit | none; the image is built, scanned and attested |
| `v*-rc.*` tag | `stg` |
| `vX.Y.Z` tag | `stg`, then `prod` |
| `workflow_dispatch` | `stg`, plus `dev` when run from `main` and `prod` with `promote_production=true` |
| `workflow_dispatch` with `rollback_digest` | The chosen `rollback_target` |

The private repository decides when a request goes live. It must order the environments, refuse to replace a newer deploy with an older one, and wait for owner approval before `prod`. Regular promotion of the last known good image to `stg` is also scheduled there.

Every push to `main` or `release/*` is verified by the full `CI` workflow (`static`, `web-build`, `tests`, `full-suite`, `browser`, `ci-gate`). After `ci-gate` succeeds, `release-trigger.yml` calls the reusable `.github/workflows/release.yml` (`workflow_call`) with the completed run ID, head SHA, and branch. The release checks out that exact SHA and runs independently, so a newer main push is not held behind image scanning or deploy dispatch.

The Release workflow also supports a zero-rebuild SemVer snapshot. Set `attested_digest` to an already-attested GHCR digest and `release_tag` to `vX.Y.Z` to verify the attestation, create the OCI tag, and create the GitHub Release without rebuilding.


The steps are:

1. **`plan-release` (change-aware gate, `< 15s`):** Checks out full git history (`fetch-depth: 0`), reads and snapshots the prior Last Known Good Release (LKGR) JSON record from repository variable `vars.SHIFTEZ_LKGR_STATE` (`scripts/ci_lkgr_revert.py lkgr-check`), and runs `scripts/ci_change_scope.py` against `prior_lkgr_sha..GITHUB_SHA` (failing closed as `deployable_changed=true` whenever `SHIFTEZ_LKGR_STATE` is unset, invalid, or the diff cannot be computed). Outputs explicit environment flags (`run_dev`, `run_stg`, `run_prod`) and the captured `prior_lkgr_json`.
   - **Docs/tests-only green `main` commits (`deployable_changed=false` with valid prior LKGR):** Enters `mode=skip_build`, skips `build-and-publish` and `dispatch-deploy` in seconds, and advances the LKGR commit pointer while reusing the existing verified immutable `@sha256:...` digest.
   - **Deployable changes (`deployable_changed=true`):** Enters `mode=build` and runs the build, scan, attest, and dispatch pipeline (`run_dev=true`, `run_stg=false`, `run_prod=false`).
   - **Green `release/*` commits:** Always enters `mode=build` with every `run_*` flag `false`, so the image is built, scanned and attested, and `dispatch-deploy` and `record-lkgr` are skipped.
2. **`build-and-publish`:** Builds the production container image once from `infra/Dockerfile`, scans it with Trivy (`CRITICAL,HIGH`, ignoring unfixed), generates an SPDX SBOM, runs an import smoke check (`apps.api.main`), publishes to `ghcr.io/shiftez-ai/shiftez-public:sha-<short>` (+ `:vX.Y.Z` on version tags), extracts its exact registry `@sha256:...` digest, and attaches build provenance + SBOM attestations. The image label `ai.shiftez.database-roles-sha256` holds the SHA-256 of `infra/database-roles.sql`, so a deploy host can confirm its own copy matches before it runs migrations.
3. **`dispatch-deploy`:** Sends the exact `@sha256:...` digest to the private deploy repository as a `repository_dispatch` event, described below. It reports `dispatched=true` only after GitHub accepts the event (HTTP `204`); any other answer fails the job. Without the two secrets it reports `dispatched=false` and requests nothing.
4. **`record-lkgr`:** Runs only on verified green `main` after `build-and-publish` + `dispatch-deploy` succeed (or both cleanly skip on `skip_build`), verifies commit monotonicity (`git merge-base --is-ancestor "$PRIOR_SHA" "$GITHUB_SHA"`) using `plan-release`'s captured `prior_lkgr_json` so an older slower run can never move LKGR backwards, computes the immutable LKGR JSON record via `scripts/ci_lkgr_revert.py lkgr-advance`, records `dispatched` in the Step Summary and `lkgr-metadata.json`, uploads `lkgr-state.json` + `lkgr-metadata.json` in the `lkgr-state` workflow artifact, and optionally updates repository variable `SHIFTEZ_LKGR_STATE` when `secrets.SHIFTEZ_LKGR_VAR_TOKEN` is configured (re-checking live monotonicity under the `lkgr-state-main` concurrency lock, and logging a one-line note without failing the run if the token is unset or lacks repository variable write scope).
5. **`github-release`:** Runs only on a `v*` tag push, after `build-and-publish` succeeds. Creates the GitHub Release with generated notes (grouped by `kind:*` label in `.github/release.yml`) under the image digest and commit. A tag with a hyphen, such as `-rc.1`, becomes a pre-release. An existing release stays as it is. If GitHub does not clearly answer that the release is missing, the job fails and creates nothing. It is the only job here with `contents: write`, and it never runs when `ci.yml` calls this workflow for `main` or `release/*`. `ci.yml` still has to allow that permission, because GitHub checks it for skipped jobs too.

The LKGR record here means "built, scanned, attested, and published from verified `main`". It does not mean the image is live: this repository never learns the result of a deploy.

### Private Deploy Dispatch

| Setting | Kind | Value |
|---|---|---|
| `PRIVATE_DEPLOY_REPO` | Repository secret | The private repository, as `<owner>/<repository>` |
| `PRIVATE_DEPLOY_DISPATCH_TOKEN` | Repository secret | A token limited to that repository, with only the `contents: write` permission |
| `PRIVATE_DEPLOY_EVENT_TYPE` | Repository variable, optional | The event type the private workflow listens for (default `shiftez-release`) |

The repository name is a secret because this repository's logs are public. The job never prints it, GitHub's response, or curl's errors: a failure shows only the HTTP status. A `404` usually means that the name is wrong or the token cannot reach the repository.

The event holds only public facts about the image. Every value is a string:

```json
{
  "event_type": "shiftez-release",
  "client_payload": {
    "digest": "sha256:<64 hex>",
    "image_ref": "ghcr.io/shiftez-ai/shiftez-public@sha256:<64 hex>",
    "commit_sha": "<40 hex, or empty for a rollback to an image without a revision label>",
    "release_tag": "<vX.Y.Z, vX.Y.Z-rc.N, or empty>",
    "mode": "deploy | rollback",
    "run_dev": "true | false",
    "run_stg": "true | false",
    "run_prod": "true | false",
    "source_run_id": "<run ID of this workflow>"
  }
}
```

The receiver should treat the payload as a request, not as proof. Before it deploys, it should check the digest's provenance (`gh attestation verify --repo ShiftEZ-ai/shiftez`) and compare the commit with the image's own revision label.

A failed dispatch turns the run red and leaves LKGR where it was. Re-run the failed job to try again. The job does not retry by itself, because a repeated request could deploy twice.

### Red-`main` Fail-Closed Gate & Guarded Revert Engine

Red `main` CI runs fail closed: `release.yml` never builds, deploys, or advances the LKGR pointer (LKGR stays frozen on the last verified green `main` digest). When `ci-gate` fails on a push to `main`, the `red-main-guard` job in `ci.yml` runs `scripts/ci_lkgr_revert.py red-main-action`:

- **Single-retry flake filter:** Retries only the failing test nodeids once (at most 25, and only when nothing but tests failed; otherwise it opens the alert issue without a retry); the guard matches every planned shard against GitHub’s jobs and requires one nonempty list per failed shard from this attempt. A retry clears a failure only when pytest reports a pass for every listed test. Skips, missing tests and partial uploads cannot clear it.
- **Current `main` first:** Tests that fail the retry also run once on current `main` when it has moved on. If they pass there, or a newer `main` run is already green, nothing is opened and the step summary says why.
- **One proven culprit:** A revert needs exactly one commit since the last green `main` run, and that commit must not be limited to test files that the failed tests neither are in nor import. Otherwise, for example after cancelled `main` runs or when git history cannot be verified, the guard opens an alert that names the failed tests and lists every candidate commit.
- **Cleared alerts:** The next green `main` run closes older alerts that name no failed test (`red-main-cleanup`). An alert that names a test stays open until a person closes it.
- **Migration safety guard (Hard Product Invariant #3):** If the offending commit touches `migrations/versions/` or `migrations/safety_declarations.json` (or cannot be inspected cleanly / produces a revert conflict), automated revert is **blocked** in favor of an idempotent high-priority roll-forward alert issue.
- **Guarded Revert PR:** Confirmed non-migration failures open an idempotent Pull Request from `revert/auto-<short_sha>` targeting `main` — never pushing directly to `main`.
- **Reviewing a revert PR:** Check that the reverted commit is the cause: a test that comes and goes can still fail twice. GitHub may not start CI for a pull request opened with the workflow token; if `ci-gate` is missing, close and reopen it. The repository setting **Allow GitHub Actions to create and approve pull requests** must be on; while it is off, the job fails with a link to the pushed branch.

### Production Releases (Owner-Approved `prod` Promotion)

Production releases are cut from verified commits on `main` (or emergency `release/vX.Y` backport branches) using annotated semantic version tags, or manually triggered via `workflow_dispatch` with `promote_production=true`:

```bash
git tag -a vX.Y.Z -m "Release vX.Y.Z"
git push origin vX.Y.Z
```

1. `build-and-publish` verifies the tag matches `apps/api/version.py` (`vX.Y.Z` and patch tags `vX.Y.(Z+1)`), builds once, scans with Trivy, generates the SPDX SBOM, runs the import smoke check, publishes, and attests the immutable digest.
2. `dispatch-deploy` requests `stg` and `prod` for that exact `@sha256:...` digest. `v*` tag pushes (including Tier 2 backport tags `vX.Y.(Z+1)`) never request `dev` (`run_dev=false`), so `dev` is never downgraded below `main` (`dev >= stg >= prod`). A `workflow_dispatch` from `main` requests `dev` as well. Pre-release `-rc.*` tags stop at `stg`.
3. The private deploy repository verifies the digest, deploys it to `stg`, and waits for owner approval before it promotes the same digest to `prod`. No approval happens in this repository.
4. `github-release` publishes the GitHub Release for the tag.
5. Right after a `vX.Y.Z` tag, bump `apps/api/version.py` on `main` to the next version. A tag must match that file, so the next release cannot be tagged before.

Self-hosted deployments pull published images strictly by SHA-256 digest (`infra/compose.yml`). Deployment configuration, environment files, host addresses, and secrets live solely in the private deploy repository and on deployment hosts—never in this repository.

### Read-only agent access release check

Every ready pull request runs `tests/test_agent_access_check.py` as an invariant. CI also runs it in the full suite on `merge_group` (`checks_requested`) when a merge queue is used. Both use the real application with a disposable database, a synthetic employee and the configured test origin. The check verifies OAuth discovery, sign-in, consent and PKCE, then uses the pinned MCP client to list read-only tools and read a published duty.

For builds targeting staging, `release.yml` runs that same check on the candidate commit before `dispatch-deploy` can request deployment. A dispatch receipt only confirms that GitHub accepted the request. The private deploy workflow must verify the running candidate on staging before promoting its digest. Neither dispatch nor the main branch LKGR pointer certifies that staging passed.

Configure the hosted check separately for each private dev and staging deployment. Use a trusted checkout with the dependencies from `requirements/test.lock` and run `scripts/deploy_digest.sh` from its root. Set `DEPLOY_AGENT_ACCESS_REQUIRED=true` in the trusted private deploy job to fail before rollout if the check is unavailable or unconfigured. Set `AGENT_ACCESS_BASE_URL` to the environment's canonical HTTPS origin, matching `--smoke-base-url`, and pass the candidate's `--expected-commit`. Supply `AGENT_ACCESS_CLIENT_ID`, `AGENT_ACCESS_REDIRECT_URI`, `AGENT_ACCESS_SCHEDULE_START` and `AGENT_ACCESS_SCHEDULE_END` (ISO dates, end after start). Provide `AGENT_ACCESS_USERNAME` and `AGENT_ACCESS_PASSWORD` privately for a dedicated synthetic employee in an enabled test department. Use a dedicated registered client because consent replaces its previous grant.

The deployer validates configuration before rollout. It runs `python -m scripts.check_agent_access` after the smoke check verifies the deployed commit and before recording the active digest. The probe checks the running commit before sign-in and after reading the schedule. Failure uses the same rollback rules as smoke failure. Hosts with no agent check settings retain their existing smoke checks and supply no evidence of hosted agent access. Keep all hosted addresses and credentials out of public workflows.

### Deploy Tools for Self-Hosted Operators

`release.yml` runs neither of these scripts. They are supported tools for your own private deploy workflow or host:

- `scripts/deploy_digest.sh` deploys one digest on a host. It runs pre-migration checks (`check-migrations`), additive migrations (`migrate`), a zero-downtime `api-next` swap (`infra/compose.yml`), and `/health/ready` + worker heartbeat verification. If a check fails, it rolls back only when that is safe for the database (`PRIOR_SCHEMA_REV == SCHEMA_REV_AFTER` with no migration applied); otherwise it fails loudly for a roll-forward.
- `scripts/ci_tailscale_oidc.py` lets a GitHub Actions job join a tailnet without a stored credential.

Run them from a private repository. Actions logs in a public one show variables and command output, which can reveal hosts, paths, and settings. `scripts/deploy_digest.sh` keeps no log of its own, so save its output where you can read it later.

### Optional Post-Cutover Soak Check

After a deploy passes its readiness and smoke checks, `scripts/deploy_digest.sh` can keep watching it before recording it as good. Set these variables on the host, or pass `--soak-seconds` and `--soak-interval`:

| Variable | Value |
|---|---|
| `DEPLOY_SOAK_SECONDS` | How long to watch, from `0` to `1800`. For example, `30` on `dev` and `180` on `stg` and `prod`. Unset or `0` turns the soak off. |
| `DEPLOY_SOAK_INTERVAL` | Seconds between checks, from `1` to `999` (default `10`). |

Each check needs HTTP 200 from the `--health-url` address (when set) and healthy `api` and `worker` containers that have not restarted or been replaced. The first failure triggers the same schema-pinned rollback as a failed readiness check. Hosts can also pass `--service-health-url` to check the worker heartbeat through `/health/service`.

### Optional Tailscale Connectivity (GitHub OIDC)

When a deploy host is reachable only over Tailscale, a job in your private deploy workflow can join the tailnet while it runs. `scripts/ci_tailscale_oidc.py --output-file <path>` exchanges the job's GitHub OIDC token (`id-token: write`) for a short-lived API token, then mints a single-use, ephemeral, preauthorized auth key that expires after 5 minutes. Pass that file to `tailscale up --auth-key=file:<path>`, delete it, and log the node out when the job ends.

Set these on each GitHub Environment of the private repository, as secrets, and pass them to the script with `DEPLOY_ENV_NAME`:

| Secret | Value |
|---|---|
| `DEPLOY_TAILSCALE_CLIENT_ID` | Client ID of the Tailscale federated identity. |
| `DEPLOY_TAILSCALE_AUDIENCE` | Audience shown for that identity, normally `api.tailscale.com/<client ID>`. |
| `DEPLOY_TAILSCALE_TAG` | Tag for the temporary node, such as `tag:ci-deploy`. |

The script stops before any request if a value is missing or malformed.

In Tailscale, for each environment:

1. Create a federated identity for the GitHub Actions issuer with only the `auth_keys` write scope and that environment's tag.
2. Restrict its subject to the private deploy repository and environment, never a wildcard. Repositories with immutable subjects use `repo:<owner>@<owner ID>/<repo>@<repo ID>:environment:<environment>`; others use `repo:<owner>/<repo>:environment:<environment>`.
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
     - `prod`: requests a rollback of `prod` only (`run_dev=false, run_stg=false, run_prod=true`) — still gated on owner approval in the private deploy repository — without touching or downgrading `dev` or `stg`.
     - `all`: rolls back `dev` -> `stg` -> owner-approved `prod` (`run_dev=true, run_stg=true, run_prod=true`).
   - `plan-release` strictly validates `^sha256:[0-9a-f]{64}$` and `rollback_target`, verifies the digest exists in `ghcr.io/shiftez-ai/shiftez-public` via `docker buildx imagetools inspect`, verifies build provenance attestation via `gh attestation verify` against this repository (failing closed on unverified or foreign-repo images), skips `build-and-publish` completely (zero rebuild), and sends the exact verified digest to the private deploy repository with `mode=rollback`. Check there that the rollback finished.
   - `scripts/deploy_digest.sh` swaps cleanly via `api-next` when the database `alembic_version` matches the rollback digest's schema, or when the migration that moved it forward names that exact release as compatible ([Schema Compatibility Between Releases](#schema-compatibility-between-releases)). For any other revision the older image does not contain, `check-migrations` fails closed loudly before touching live containers — proceed to Tier 1 or Tier 2 to roll forward.

### Tier 1 — Default Hotfix (Roll Forward from `main`)

Use whenever `main` is releasable (the default path, and mandatory whenever an irreversible/forward schema migration already ran):

1. Open a minimal fix PR + regression test targeting `main` and merge once `ci-gate` is green.
2. Full `main` CI runs and calls `.github/workflows/release.yml` automatically, requesting the new verified digest on `dev` and advancing LKGR.
3. Cut and push the next annotated release tag `vX.Y.Z` (or run `Release` `workflow_dispatch` with `promote_production=true`) to request `stg` and owner-approved promotion of that exact verified digest to `prod`.

### Tier 2 — Emergency Backport (`release/vX.Y` When `main` Cannot Ship)

Use only when `main` contains unshippable work and production requires an urgent patch on top of the currently deployed release:

1. **Fix on `main` first:** Merge the fix + regression test into `main` so `main` never regresses.
2. **Cut maintenance branch:** An Org Admin cuts `release/vX.Y` from the deployed production tag `vX.Y.Z`.
3. **Backport PR:** Open a cherry-pick PR onto `release/vX.Y` that backports the fix from `main` and bumps `apps/api/version.py` to `X.Y.(Z+1)`.
4. **Verify:** Wait for `ci-gate` and full `release/*` verification checks to pass before merging into `release/vX.Y`. The push then builds, scans and attests the image without requesting a deploy or moving `main`'s LKGR, which proves that the branch can ship.
5. **Tag & promote:** Push the annotated patch tag `vX.Y.(Z+1)` from `release/vX.Y`:
   ```bash
   git tag -a vX.Y.(Z+1) -m "Hotfix release vX.Y.(Z+1)"
   git push origin vX.Y.(Z+1)
   ```
   `release.yml` verifies the tag matches `apps/api/version.py`, builds/scans/attests the immutable digest, never requests `dev` (preserving `dev >= stg >= prod` monotonicity because the fix already landed on `main`), and requests `stg` and owner-approved `prod` promotion (without overwriting `main`'s LKGR pointer).

## Environments

Every environment (`development`, `staging`, `production`) runs the same immutable container image with environment-specific limits and runtime inputs supplied on the host. `infra/compose.yml` requires explicit container CPU and memory limits (`WORKER_CPUS`, `WORKER_MEMORY`) on every worker service and loads host-only runtime configuration from `WORKER_ENV_FILE`.

### Optional emergency rota directory

Off by default. Use only when the organisation has approved a private Linux volume that
duty coordinators can read independently of ShiftEZ. These are full published rotas
with names and duty details. The organisation owns group membership, encryption,
access logs, revocation and disposal of working copies. Never use a public share,
web root, network mount or container scratch space.

1. Provision a dedicated directory per department, owned by the worker UID and a
   separate group containing only its authorised duty coordinators. Require mode
   `2750`, trusted ancestors without symlinks, no extended POSIX ACLs, and no other
   writers. Independently verify the department and coordinator before provisioning
   `.rota-scope` inside it, owned by the same UID and group, mode `0440`. Its single
   line is `<organisation_id> <department_id> <coordinator_id>` with one space between
   IDs and a final LF. The named sign-in must have active coordinator permission.
2. Mount only on the intended general worker, read-write at the configured path,
   without automatic directory creation. The filesystem must support directory
   locks, unnamed temporary files and linking via `/proc/self/fd`. The worker umask
   must permit `0440`. The worker never grants access or creates a destination.
3. Set `ROTA_EMERGENCY_DIRECTORIES` in that worker's environment only, then restart
   the worker. Supply a JSON array of up to 16 distinct rows. Synthetic example

   ```json
   [{"organisation_id":"10000000-0000-4000-8000-000000000001","department_id":"10000000-0000-4000-8000-000000000002","coordinator_id":"10000000-0000-4000-8000-000000000003","directory":"/mnt/rota-a","reader_gid":12345,"days":7,"refresh_minutes":60,"retain_hours":24}]
   ```

The last three settings show the defaults. Each general worker pass checks at
most one destination, at most once per minute per row, and generates at most one
workbook. Startup recovery runs first. Use a continuously running general worker
with spare capacity and measure delivery age during long solves. Push-only workers
do no delivery. Solves, a backlog, busy database writers and volume outages can
delay refresh and retirement. The refresh interval sets the earliest refresh time.

Each in-force publication overlapping the next 1–14 local days including today
gets its own complete workbook. A night duty stays with its original publication
until the last carryover ends, even after a replacement starts. Check both files
at handover. Archived rotas lose full export authority even if a running duty is
still visible in ShiftEZ. Arrange separate cover information before archiving.
Empty rotas and those exceeding the export or Excel limits produce a failure
event and no new file. Check the largest expected rota in the outage drill.
Workbooks show published assignments. They omit live absence and overlap flags,
pending changes and private reasons. Confirm attendance and cover independently.

Published amendments and shortened periods change the version. Unchanged copies
become due after 15–720 minutes. The worker retires superseded and archived
copies and removes intact originals on confirmed authority loss or at expiry
(1–168 hours, longer than the refresh interval). When disabling, changing scope
or stopping the worker, have the volume owner remove old copies and revoke
access independently. Expiry needs a running worker and available volume.

Alert on `emergency_delivery_failed`, persistent pending work, missing
`emergency_checked` or `emergency_delivered` events, or an overdue UTC issue time.
Monitor each organisation and department separately. A schedule export audit
records authorisation. Only the delivery event confirms the file was synced.
Repeated `emergency_delivery_deferred` events mean a busy writer is delaying
delivery. An `INVALID_COPY` alert blocks new files. Intact siblings still expire
and can be revoked. Restrict access and have the volume owner investigate and
remove the suspect file before relying on the directory again.

**Outage drill.** With synthetic data, use the coordinator's independent read-only
access while ShiftEZ is unavailable. Open the newest `rota_*.xlsx` covering the duty.
The filename gives the first day, exclusive end for duty starts, version,
publication ID and UTC issue time. Verify the expected assignments and freshness,
then save a working copy elsewhere under the same privacy controls.
Escalate missing, stale or ambiguous versions to the duty lead before use.
Repeat after publishing an amendment and confirm another department cannot
read the directory.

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

The recommended floors leave margin for allocator overhead, longer search budgets, and concurrent interactive or check lanes in a department of this size.

**A larger department needs more.** For about 830 sessions with one search worker, set `WORKER_MEMORY` to at least 3 GiB. A real worker with a synthetic department of 160 people and 829 sessions peaked at about 2.4 GiB (2,430 MiB) in two runs, one of them under a hard 3 GiB limit. Two runs are no guarantee; #4257 tracks the peak and this recommendation.

Applying `WORKER_CPUS`, `WORKER_MEMORY`, and `ROTA_SOLVER_WORKERS` on real staging or production hosts is a host-side operational step outside this repository; verify cgroup peak memory on the target host before raising `ROTA_SOLVER_WORKERS` above `1`.

## Load Testing

`python -m scripts.performance_load_self --profile smoke` starts its own API, worker and PostgreSQL database, seeds synthetic data, runs the load, checks the stored records against every acknowledged write, and removes the instance. It takes no address and refuses every target except the loopback port it opened. Build the web client first, and set `ROTA_ALLOW_TEST_ROLES=yes`, `ROTA_ALLOW_DISPOSABLE_TEST_DB=yes` and a loopback `TEST_POSTGRES_URL`.

| Profile | Load | Duration after seeding and sign-in |
|---|---|---|
| `smoke` | a small, fast version of the three parts below, run by ordinary CI. It proves correctness: it fails like the normal day, except that a save which runs out of time is only reported | about a minute, plus the end of the auto-schedule runs |
| `ramp` | the normal day, then the breaking point, then saturation | 10, 8 and 8 minutes |
| `soak` | the normal day; reports growth in memory, connections and queues | 45 minutes |

- **Normal day** decides pass or fail. 200 staff are signed in and open about 3 pages a second in all, and about 7 a second in one busy spell of 3 minutes. Four planners each save every 20 to 40 seconds. There are about 4 swap steps a minute, a rota check now and then, and an auto-schedule run.
- **Breaking point** only reports. The staff read at the ordinary pace, while 1, 2, 4 and then 6 planners save to one rota without pause. It gives the save rate at which the first save timed out.
- **Saturation** only reports. The planners save as on the normal day, while the staff open 3, 6, 12 and then 25 pages a second. It shows where the p95 of Home passes 2 seconds, where the first 503 comes, and the most that was served.

Lost, duplicated or foreign data fails the run in every part. The numbers are assumptions, not measurements. They are in `NormalDay`, `BreakingPoint` and `Saturation` at the top of the script, with a reason for each.

The report also shows where the time of a save goes, read from the server's own log, and what each command that gave up on a lock was waiting for.

The run writes `<profile>.json` and `<profile>.md` to `--out` (default `reports/load-self`). A failed run also leaves a shortened `failed/server.log` there. On the normal day, wrong or lost data, data of another organisation, any 5xx and any unexpected refusal fail it. Times and growth are reported only. The solver uses one worker unless `ROTA_SOLVER_WORKERS` is set. `scripts/performance_load_200.py` remains the only harness for a deployed target.

## Schema Compatibility Between Releases

During a rolling deploy the old and the new release use one database, and after a rollback the old release uses the new schema. A release runs on its own schema revision. On top of that, a migration can name **one exact** other revision, never a range:

| Constant in the migration | What it states | Who reads it |
|---|---|---|
| `COMPATIBLE_RELEASE = '<revision>'` | The release packaged with that earlier revision also runs on this schema (old code, new schema). | `manage.py migrate` records it in the database, in the migration's transaction, as the comment of `alembic_version`. The old release, which does not contain the migration, reads it there. |
| `COMPATIBLE_SCHEMA = '<revision>'` | The release that ends with this migration also runs on that earlier schema (new code, old schema). | The new release reads it from its own files. |

Name the revision of the release that production runs. The API's saves and `/health/ready`, the worker, the deploy gate and the rollback all use this one rule (`apps/api/schema.py`). An unknown revision, a newer revision that does not name the release, any other older revision and several recorded heads are refused with `MIGRATION_REQUIRED`. The record needs PostgreSQL, and only the owner of the table can write it.

`check-migrations` and `migrate` refuse a statement unless every migration after the named revision, up to and including this one, is proven `additive`. A `fill_only` or `destructive` migration cannot be covered, whatever it does in practice (a new table with row security is often classed as `destructive`): release it separately and roll forward if it fails. The proof is necessary, not sufficient. The author and the reviewer also confirm, for the named release:

- **Reads:** every column and table it reads keeps its name, type and meaning. The new release writes no value there that the named release cannot read (a new status, kind or JSON shape), queued jobs included.
- **Writes:** its inserts and updates, which leave out everything new, still succeed: new columns are nullable or have a server default, and no new constraint, unique index or trigger refuses them. The new release reads rows without the new values.
- **Row-level security:** the policies and grants on existing tables stay as they are, both releases still see and write only the rows of the bound organisation, and the named release needs no new grant. `publications` has column grants, so a new column there that the runtime must update needs its own grant.
- **`COMPATIBLE_SCHEMA` only:** the new release does not read or write anything the migration adds until it is there. Mapping a new column in `apps/api/models.py` already breaks this, so most migrations leave it out.

A release from before this rule accepts only its own revision. Updating from such a release therefore refuses saves on the old containers from the moment the migration is committed until the new ones serve, and has no automatic rollback; roll forward if it fails.

## Data Safety & Backups

- **Expand/contract migrations:** Never edit, rename, or delete landed migrations. Introduce schema changes additively, deploy code that supports both shapes, backfill safely, and only remove legacy columns or tables in a later release.
- **Pre-migration checks:** Run `python scripts/manage.py check-migrations` before applying upgrades in production (`python scripts/manage.py migrate`).
- **Stored rules that do not do what they say:** The app names them by itself, so an upgrade needs no check on the host: a rule with a date relative to the duty, a mandatory limit without a number, and a rule that is damaged where it is stored. Those in force stand on Home, on Rules under Needs attention, in the rota list and in the Submit, Approve and Publish dialogs; those waiting for approval on Rules. None changes a check. While a damaged rule that protects someone, or one of a kind, version, field or value this version does not know, is in force on a day of a rota, that rota cannot be submitted, approved or published; no acknowledgement waives it. The same holds for such a rule that only the rota still has from when it was made (This rota’s configuration, Use all defaults), and for a change the rota makes to a rule. After a rollback this can be a rule the newer version wrote: do not retire it, roll forward. Not shown: a line whose dates have passed, and a waiting rule that is for one rota only.
- **Rules with a date relative to the duty, on the host:** Such a date holds for every duty or for none, so the rule applies on every date or never. New ones are refused, stored ones are not changed. As an optional list, `python scripts/manage.py check-rule-dates` names each stored one, active or waiting, and what it does now. It only reads, says how many organisations and rules it checked, and fails if its database role cannot see them all: run it as the role that runs the migrations. Its output names real rules, so keep it on the host.
- **Host-side backups:** Deployment hosts must run automated, encrypted PostgreSQL backups stored off-host and verified with periodic restore drills (`scripts/backup.py`, `scripts/restore_drill.py`) before and between releases.
- **Physical copies and replicas:** Values stored with lz4 need a PostgreSQL build with lz4 for a physical copy or replica.
- **After a restore, remove former staff details again:** A backup holds the personal details of everyone whose details were removed after it was taken. Before the restored system is opened to users, repeat each of those removals on People: mark the person as left if the backup still has them active, then use Remove personal details. Keep the list of removals (person ID and date, no names) outside the database, because the restored audit log ends at the backup. Published rotas are kept unchanged as the record of what was issued, while pages and downloads show "Former staff member" instead of the name.
- **Schema-pinned rollback:** Because migrations are additive and images are immutable by digest, application rollbacks redeploy the previous verified `@sha256:...` digest without destructive database downgrades whenever the prior digest's recorded schema revision matches the current database (`PRIOR_SCHEMA_REV == SCHEMA_REV_AFTER` and no schema migration was applied). After a migration, `scripts/deploy_digest.sh` asks the prior image itself, before it replaces any container, whether it accepts the exact current revision. Without that answer, or without a recorded schema pin, it refuses automatic downgrade and fails loudly for roll-forward.
- **Known limitation (first administrator recovery):** `python scripts/manage.py reissue-first-admin` works only on installations initialised with v0.1.2 or later (which record verifiable bootstrap setup evidence). On older installations, the command refuses with: "No unique pending first administrator with verifiable setup evidence. Use the original setup link if it still works. Otherwise ask the installation owner for verified recovery before upgrading."

### Apply one approved PostgreSQL revision

Use an immutable release and an independent approval bound to that release, the exact source and target revision IDs, and the target row's `sha256` in `migrations/safety_declarations.json`. This is the SHA-256 of the target Python source read as UTF-8 text and re-encoded as UTF-8, as in `migrations.safety.declaration`. Never derive approval from the candidate or the live head. Keep the same database and schema throughout. Run the usual read-only preflight, verify the backup, then run as the migration owner with `DATABASE_URL` or `DATABASE_URL_FILE`.

```sh
python scripts/manage.py migrate-approved --source-revision "$SRC" --target-revision "$DST" --declaration-sha256 "$HEX"
```

Append `--confirm-destructive "$DST"` exactly once for a reviewed destructive advance only. The database must record just `SRC`, and the release must have just one head, `DST`. An advance must be one pending step directly from `SRC`. An approved equal pair requires zero pending steps and the same checksum checks. It runs no migration or grants. Fresh setup and legacy multi-step upgrades use the ordinary migration commands separately.

All online PostgreSQL Alembic commands in this release take the same database-wide session lock through commit and disconnect, including across legacy autocommit blocks. Use a dedicated direct psycopg connection. Transaction or statement pooling and shared backend sessions cannot guarantee this lifetime. The approved path also locks `alembic_version` with `ACCESS EXCLUSIVE NOWAIT` so an older writer cannot read a predecessor and start DDL before updating the version row. An existing reader can cause immediate refusal. New schema reads, including request checks, wait until transaction end. Drain traffic as needed. Stop incompatible clients and other writers before starting, including earlier clients already past their version read. Arbitrary SQL, separate connections and offline scripts are outside this protocol.

Approved migrations must use Alembic's bound SQLAlchemy connection and one transaction. During the step, the connection refuses direct driver access (including raw psycopg connections, named cursors and COPY), autocommit and explicit transaction endings. SQL and batches are checked before the cursor sends them. This protects the supported migration APIs and assumes reviewed Python code in the immutable release. Ordinary upgrades retain their usual driver access.

The command rechecks the exact final singleton inside that transaction. Exit zero with `MIGRATION_POST_HEAD_VERIFIED` confirms this step after commit. On failure stop, inspect the recorded head and resolve any uncertain commit before recovery. Never fall back to an unrestricted upgrade or assume a downgrade is safe.

Keep other migration writers stopped between commands. After any separately authorized grant step, require **both** checks to exit zero, even for an equal pair. Use the API configuration and login for the first command and the worker configuration and login for the second.

```sh
python scripts/preflight.py --connect --require-production --target-revision "$DST"
python scripts/preflight.py --connect --require-production --target-revision "$DST" --worker
```

Each checks the release and recorded head against the approval and runs the normal read-only runtime permission checks under a shared lock. The owner step alone cannot establish runtime access. Stop before cutover if either check fails.
