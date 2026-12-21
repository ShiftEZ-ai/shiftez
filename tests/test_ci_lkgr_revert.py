"""Unit and synthetic-repo tests for change-aware scope detection, LKGR pointer, and guarded red-main revert engine."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import ci_change_scope, ci_lkgr_revert

ROOT = Path(__file__).resolve().parents[1]

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
DIGEST_1 = "sha256:" + "1" * 64
DIGEST_2 = "sha256:" + "2" * 64
IMAGE_1 = f"ghcr.io/shiftez-ai/shiftez@{DIGEST_1}"
IMAGE_2 = f"ghcr.io/shiftez-ai/shiftez@{DIGEST_2}"
TS_1 = "2026-12-20T10:00:00Z"
TS_2 = "2026-12-21T12:30:00Z"


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Synthetic Tester",
        "GIT_AUTHOR_EMAIL": "tester@shiftez.invalid",
        "GIT_COMMITTER_NAME": "Synthetic Tester",
        "GIT_COMMITTER_EMAIL": "tester@shiftez.invalid",
    }
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_synthetic_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "README.md").write_text("# Synthetic Repo\n", encoding="utf-8")
    (repo / "apps").mkdir()
    (repo / "apps" / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial synthetic commit")
    return repo, _git(repo, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# 1. Change-Aware Deployable Input Detector (scripts/ci_change_scope.py)
# ---------------------------------------------------------------------------


def test_change_scope_docs_and_tests_only_are_non_deployable():
    result = ci_change_scope.classify_changed_paths([
        "README.md",
        "AGENTS.md",
        "docs/architecture.md",
        "apps/web/README.md",
        "tests/test_ci_lkgr_revert.py",
        ".github/workflows/ci.yml",
        "LICENSE",
    ])
    assert result.deployable_changed is False
    assert result.changed_count == 0
    assert result.total_changed_count == 7
    assert result.deployable_files == ()
    assert result.fail_closed is False
    assert "non_deployable_only" in result.reason


@pytest.mark.parametrize(
    "path",
    [
        "apps/api/main.py",
        "apps/api/services/test_classification.py",
        "packages/domain/solver.py",
        "migrations/versions/0174_example.py",
        "migrations/safety_declarations.json",
        "infra/Dockerfile",
        "requirements/build.lock",
        "scripts/manage.py",
        "package.json",
        "package-lock.json",
        "alembic.ini",
        "pyproject.toml",
        "./apps/worker/main.py",
    ],
)
def test_change_scope_deployable_paths_trigger_rebuild(path: str):
    result = ci_change_scope.classify_changed_paths(["README.md", path, "tests/test_example.py"])
    assert result.deployable_changed is True
    assert result.changed_count == 1
    assert result.total_changed_count == 3
    assert result.deployable_files == (ci_change_scope.normalize_repo_path(path),)
    assert result.fail_closed is False


def test_change_scope_empty_paths_returns_not_changed():
    result = ci_change_scope.classify_changed_paths([])
    assert result.deployable_changed is False
    assert result.changed_count == 0
    assert result.reason == "no_files_changed"


def test_change_scope_git_diff_and_rename_detection(tmp_path: Path):
    repo, base_sha = _init_synthetic_repo(tmp_path)

    # Docs-only commit -> deployable_changed=False
    (repo / "README.md").write_text("# Updated Docs\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_dummy.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "docs and tests only")
    docs_sha = _git(repo, "rev-parse", "HEAD")

    docs_result = ci_change_scope.detect_deployable_changes(base_sha, docs_sha, cwd=repo)
    assert docs_result.deployable_changed is False
    assert docs_result.changed_count == 0
    assert docs_result.total_changed_count == 2

    # Deployable commit -> deployable_changed=True
    (repo / "apps" / "sample.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "update runtime app")
    app_sha = _git(repo, "rev-parse", "HEAD")

    app_result = ci_change_scope.detect_deployable_changes(docs_sha, app_sha, cwd=repo)
    assert app_result.deployable_changed is True
    assert app_result.changed_count == 1
    assert app_result.deployable_files == ("apps/sample.py",)

    # Moving a deployable file into docs/ must still be detected as deployable (--no-renames)
    (repo / "docs").mkdir()
    _git(repo, "mv", "apps/sample.py", "docs/sample.md")
    _git(repo, "commit", "-m", "move app file into docs")
    moved_sha = _git(repo, "rev-parse", "HEAD")

    moved_result = ci_change_scope.detect_deployable_changes(app_sha, moved_sha, cwd=repo)
    assert moved_result.deployable_changed is True
    assert "apps/sample.py" in moved_result.deployable_files


@pytest.mark.parametrize(
    "bad_base",
    [
        "",
        "   ",
        "0" * 40,
        "f" * 40,  # unknown commit (simulates shallow clone / first LKGR)
        "--all",   # option-like string must fail closed
    ],
)
def test_change_scope_fails_closed_on_missing_or_invalid_base_sha(tmp_path: Path, bad_base: str):
    repo, head_sha = _init_synthetic_repo(tmp_path)
    result = ci_change_scope.detect_deployable_changes(bad_base, head_sha, cwd=repo)
    assert result.deployable_changed is True
    assert result.fail_closed is True
    assert result.reason.startswith("fail_closed:")


def test_change_scope_cli_writes_github_output_and_json(tmp_path: Path):
    gh_out = tmp_path / "github_output.txt"
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/ci_change_scope.py"),
            "--paths",
            "docs/notes.md",
            "tests/test_foo.py",
            "--github-output",
            str(gh_out),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["deployable_changed"] is False
    assert payload["changed_count"] == 0

    output_lines = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert output_lines["deployable_changed"] == "false"
    assert output_lines["changed_count"] == "0"
    assert "non_deployable_only" in output_lines["reason"]


# ---------------------------------------------------------------------------
# 2. Immutable LKGR Pointer Helper (scripts/ci_lkgr_revert.py: lkgr-*)
# ---------------------------------------------------------------------------


def _sample_lkgr(
    *,
    commit_sha: str = SHA_A,
    image_ref: str = IMAGE_1,
    digest: str = DIGEST_1,
    workflow_run_id: str = "1001",
    updated_at: str = TS_1,
    previous_image_ref: str | None = None,
    previous_digest: str | None = None,
) -> ci_lkgr_revert.LkgrRecord:
    return ci_lkgr_revert.LkgrRecord(
        commit_sha=commit_sha,
        image_ref=image_ref,
        digest=digest,
        workflow_run_id=workflow_run_id,
        updated_at=updated_at,
        previous_image_ref=previous_image_ref,
        previous_digest=previous_digest,
    )


def test_lkgr_check_accepts_valid_record_and_rejects_invalid_ones():
    valid = ci_lkgr_revert.check_lkgr_record(_sample_lkgr().to_json())
    assert valid.valid is True
    assert valid.status == "ok"
    assert valid.record is not None
    assert valid.record.digest == DIGEST_1

    missing = ci_lkgr_revert.check_lkgr_record("")
    assert missing.valid is False
    assert missing.status == "missing"

    bad_digest = _sample_lkgr().to_dict()
    bad_digest["digest"] = "sha256:not-64-hex"
    bad_digest["image_ref"] = "ghcr.io/shiftez-ai/shiftez@sha256:not-64-hex"
    res_bad_digest = ci_lkgr_revert.check_lkgr_record(bad_digest)
    assert res_bad_digest.valid is False
    assert res_bad_digest.status == "invalid"
    assert any("digest" in err for err in res_bad_digest.errors)

    mismatched_ref = _sample_lkgr().to_dict()
    mismatched_ref["image_ref"] = IMAGE_2  # digest is still DIGEST_1
    res_mismatch = ci_lkgr_revert.check_lkgr_record(mismatched_ref)
    assert res_mismatch.valid is False

    extra_field = _sample_lkgr().to_dict()
    extra_field["secret_token"] = "should-not-be-allowed"
    res_extra = ci_lkgr_revert.check_lkgr_record(extra_field)
    assert res_extra.valid is False
    assert any("Unexpected LKGR fields" in err for err in res_extra.errors)


def test_lkgr_advance_green_main_with_and_without_deployable_changes():
    # Bootstrap first LKGR on green main with deployable changes
    first = ci_lkgr_revert.advance_lkgr(
        ci_conclusion="success",
        branch="main",
        commit_sha=SHA_A,
        workflow_run_id="1001",
        deployable_changed=True,
        current_record=None,
        image_ref=IMAGE_1,
        digest=DIGEST_1,
        updated_at=TS_1,
    )
    assert first.status == "advanced"
    assert first.advanced is True
    assert first.reused_image is False
    assert first.record is not None
    assert first.record.commit_sha == SHA_A
    assert first.record.digest == DIGEST_1
    assert first.record.previous_digest is None

    # Docs/tests-only green main commit -> advances commit_sha while preserving verified image_ref & digest
    reused = ci_lkgr_revert.advance_lkgr(
        ci_conclusion="success",
        branch="main",
        commit_sha=SHA_B,
        workflow_run_id="1002",
        deployable_changed=False,
        current_record=first.record,
        updated_at=TS_2,
    )
    assert reused.status == "advanced"
    assert reused.advanced is True
    assert reused.reused_image is True
    assert reused.record is not None
    assert reused.record.commit_sha == SHA_B
    assert reused.record.image_ref == IMAGE_1
    assert reused.record.digest == DIGEST_1
    assert reused.record.workflow_run_id == "1002"
    assert reused.record.previous_digest is None

    # Next deployable green main commit -> advances image & records previous_image_ref/previous_digest
    second = ci_lkgr_revert.advance_lkgr(
        ci_conclusion="success",
        branch="main",
        commit_sha=SHA_C,
        workflow_run_id="1003",
        deployable_changed=True,
        current_record=reused.record,
        image_ref=IMAGE_2,
        digest=DIGEST_2,
        updated_at=TS_2,
    )
    assert second.status == "advanced"
    assert second.advanced is True
    assert second.reused_image is False
    assert second.record is not None
    assert second.record.commit_sha == SHA_C
    assert second.record.image_ref == IMAGE_2
    assert second.record.digest == DIGEST_2
    assert second.record.previous_image_ref == IMAGE_1
    assert second.record.previous_digest == DIGEST_1


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", "skipped", ""])
def test_lkgr_advance_freezes_fail_closed_on_red_main(conclusion: str):
    existing = _sample_lkgr()
    res = ci_lkgr_revert.advance_lkgr(
        ci_conclusion=conclusion,
        branch="main",
        commit_sha=SHA_B,
        workflow_run_id="2001",
        deployable_changed=True,
        current_record=existing,
        image_ref=IMAGE_2,
        digest=DIGEST_2,
        updated_at=TS_2,
    )
    assert res.status == "frozen"
    assert res.advanced is False
    assert res.record == existing


def test_lkgr_advance_freezes_on_non_main_branch_or_invalid_digest():
    existing = _sample_lkgr()

    non_main = ci_lkgr_revert.advance_lkgr(
        ci_conclusion="success",
        branch="feat/some-branch",
        commit_sha=SHA_B,
        workflow_run_id="2002",
        deployable_changed=True,
        current_record=existing,
        image_ref=IMAGE_2,
        digest=DIGEST_2,
        updated_at=TS_2,
    )
    assert non_main.status == "frozen"
    assert non_main.advanced is False
    assert non_main.record == existing

    bad_digest = ci_lkgr_revert.advance_lkgr(
        ci_conclusion="success",
        branch="main",
        commit_sha=SHA_B,
        workflow_run_id="2003",
        deployable_changed=True,
        current_record=existing,
        image_ref="ghcr.io/shiftez-ai/shiftez:latest",
        digest="sha256:INVALID",
        updated_at=TS_2,
    )
    assert bad_digest.status == "frozen"
    assert bad_digest.advanced is False
    assert bad_digest.reason == "invalid_digest"
    assert bad_digest.record == existing

    no_prior_for_reuse = ci_lkgr_revert.advance_lkgr(
        ci_conclusion="success",
        branch="main",
        commit_sha=SHA_B,
        workflow_run_id="2004",
        deployable_changed=False,
        current_record=None,
        updated_at=TS_2,
    )
    assert no_prior_for_reuse.status == "frozen"
    assert no_prior_for_reuse.advanced is False
    assert no_prior_for_reuse.record is None


def test_lkgr_cli_advance_preserves_existing_file_on_freeze_and_updates_on_green(tmp_path: Path):
    lkgr_file = tmp_path / "lkgr.json"
    gh_out = tmp_path / "gh_out.txt"
    initial = _sample_lkgr()
    ci_lkgr_revert.write_lkgr_record_atomic(initial, lkgr_file)

    # Red main -> frozen, file untouched
    proc_red = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/ci_lkgr_revert.py"),
            "lkgr-advance",
            "--ci-conclusion", "failure",
            "--branch", "main",
            "--commit-sha", SHA_B,
            "--workflow-run-id", "3001",
            "--deployable-changed", "true",
            "--current-file", str(lkgr_file),
            "--image-ref", IMAGE_2,
            "--digest", DIGEST_2,
            "--output-file", str(lkgr_file),
            "--github-output", str(gh_out),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(proc_red.stdout)["status"] == "frozen"
    assert json.loads(lkgr_file.read_text(encoding="utf-8")) == initial.to_dict()
    assert "status=frozen" in gh_out.read_text(encoding="utf-8")

    # Green main docs-only -> advances commit_sha, keeps IMAGE_1/DIGEST_1
    proc_green = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/ci_lkgr_revert.py"),
            "lkgr-advance",
            "--ci-conclusion", "success",
            "--branch", "main",
            "--commit-sha", SHA_B,
            "--workflow-run-id", "3002",
            "--deployable-changed", "false",
            "--current-file", str(lkgr_file),
            "--updated-at", TS_2,
            "--output-file", str(lkgr_file),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    adv_payload = json.loads(proc_green.stdout)
    assert adv_payload["status"] == "advanced"
    assert adv_payload["reused_image"] is True
    on_disk = json.loads(lkgr_file.read_text(encoding="utf-8"))
    assert on_disk["commit_sha"] == SHA_B
    assert on_disk["digest"] == DIGEST_1

    # lkgr-check confirms valid file on disk
    proc_check = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/ci_lkgr_revert.py"),
            "lkgr-check",
            "--record-file", str(lkgr_file),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(proc_check.stdout)["valid"] is True


# ---------------------------------------------------------------------------
# 3. Guarded Red-Main Decision Engine & Revert Execution
# ---------------------------------------------------------------------------


def test_retry_command_targets_only_failed_nodeids_and_rejects_flags():
    cmd = ci_lkgr_revert.build_retry_pytest_command(
        ["tests/test_a.py::test_one", "tests/test_a.py::test_one", "tests/test_b.py::test_two"],
        python_executable="/usr/bin/python3",
    )
    assert cmd == [
        "/usr/bin/python3",
        "-m",
        "pytest",
        "tests/test_a.py::test_one",
        "tests/test_b.py::test_two",
    ]
    with pytest.raises(ValueError):
        ci_lkgr_revert.build_retry_pytest_command([])
    with pytest.raises(ValueError):
        ci_lkgr_revert.build_retry_pytest_command(["--maxfail=1"])


def test_red_main_transient_flake_recovers_without_pr_or_issue():
    decision = ci_lkgr_revert.decide_red_main_action(
        commit_sha=SHA_A,
        failed_nodeids=["tests/test_api.py::test_flaky_case"],
        retry_exit_code=0,
        changed_files=["apps/api/main.py"],
    )
    assert decision.action == "flake_recovered"
    assert decision.branch is None
    assert decision.title is None
    assert decision.warning_summary is not None
    assert "tests/test_api.py::test_flaky_case" in decision.warning_summary
    assert SHA_A[:12] in decision.warning_summary


def test_red_main_confirmed_without_migrations_opens_guarded_revert_pr_and_respects_idempotency():
    decision = ci_lkgr_revert.decide_red_main_action(
        commit_sha=SHA_B,
        failed_nodeids=["tests/test_api.py::test_regression"],
        retry_exit_code=1,
        changed_files=["apps/api/main.py", "tests/test_api.py"],
        workflow_run_id="5555",
        workflow_run_url="https://github.com/ShiftEZ-ai/shiftez/actions/runs/5555",
    )
    assert decision.action == "open_revert_pr"
    assert decision.branch == f"revert/auto-{SHA_B[:12]}"
    assert decision.base_branch == "main"
    assert decision.migration_files == ()
    assert "kind:bug" in decision.labels
    assert decision.body is not None
    assert SHA_B in decision.body
    assert "tests/test_api.py::test_regression" in decision.body
    assert "never pushed directly to `main`" in decision.body

    # Publish commands MUST push only to revert/auto-<short_sha> and create a PR targeting main
    cmds = ci_lkgr_revert.publish_revert_pr_commands(decision)
    assert cmds[0] == [
        "git",
        "push",
        "origin",
        f"refs/heads/revert/auto-{SHA_B[:12]}:refs/heads/revert/auto-{SHA_B[:12]}",
    ]
    assert cmds[1][:7] == ["gh", "pr", "create", "--base", "main", "--head", f"revert/auto-{SHA_B[:12]}"]

    # Idempotency: existing open revert PR suppresses duplicate PR creation
    dup = ci_lkgr_revert.decide_red_main_action(
        commit_sha=SHA_B,
        failed_nodeids=["tests/test_api.py::test_regression"],
        retry_exit_code=1,
        changed_files=["apps/api/main.py"],
        existing_open_prs=[{
            "number": 4001,
            "headRefName": f"revert/auto-{SHA_B[:12]}",
            "url": "https://github.com/ShiftEZ-ai/shiftez/pull/4001",
            "body": "",
        }],
    )
    assert dup.action == "noop_duplicate_pr"
    assert dup.duplicate is True
    assert dup.existing_url == "https://github.com/ShiftEZ-ai/shiftez/pull/4001"


@pytest.mark.parametrize(
    "migration_path",
    [
        "migrations/versions/0174_foo.py",
        "migrations/safety_declarations.json",
    ],
)
def test_red_main_with_migration_file_blocks_revert_and_opens_rollforward_issue(migration_path: str):
    decision = ci_lkgr_revert.decide_red_main_action(
        commit_sha=SHA_C,
        failed_nodeids=["tests/test_data_safety.py::test_migration_guard"],
        retry_exit_code=1,
        changed_files=["apps/api/models.py", migration_path],
        workflow_run_id="7777",
    )
    assert decision.action == "open_rollforward_issue"
    assert decision.branch is None
    assert decision.migration_files == (migration_path,)
    assert "kind:bug" in decision.labels
    assert decision.title is not None and "Roll-Forward Alert" in decision.title
    assert decision.body is not None
    assert SHA_C in decision.body
    assert migration_path in decision.body
    assert "tests/test_data_safety.py::test_migration_guard" in decision.body
    assert "append-only" in decision.body.lower()

    # Roll-forward command builds gh issue create with kind:bug
    issue_cmd = ci_lkgr_revert.publish_rollforward_issue_command(decision)
    assert issue_cmd[:3] == ["gh", "issue", "create"]
    assert "kind:bug" in issue_cmd

    # Idempotency: existing open roll-forward issue suppresses duplicate issue creation
    dup_issue = ci_lkgr_revert.decide_red_main_action(
        commit_sha=SHA_C,
        failed_nodeids=["tests/test_data_safety.py::test_migration_guard"],
        retry_exit_code=1,
        changed_files=[migration_path],
        existing_open_issues=[{
            "number": 4002,
            "title": "Existing alert",
            "body": ci_lkgr_revert.rollforward_issue_marker(SHA_C),
            "url": "https://github.com/ShiftEZ-ai/shiftez/issues/4002",
        }],
    )
    assert dup_issue.action == "noop_duplicate_issue"
    assert dup_issue.duplicate is True
    assert dup_issue.existing_url == "https://github.com/ShiftEZ-ai/shiftez/issues/4002"


def test_red_main_git_revert_on_synthetic_repo_and_migration_defense_in_depth(tmp_path: Path):
    repo, base_sha = _init_synthetic_repo(tmp_path)

    # Offending non-migration commit on main
    (repo / "apps" / "sample.py").write_text("VALUE = 999  # buggy\n", encoding="utf-8")
    _git(repo, "add", "apps/sample.py")
    _git(repo, "commit", "-m", "introduce synthetic regression")
    bad_sha = _git(repo, "rev-parse", "HEAD")

    # Inspect via git diff-tree directly (changed_files omitted)
    decision = ci_lkgr_revert.decide_red_main_action(
        commit_sha=bad_sha,
        failed_nodeids=["tests/test_sample.py::test_value"],
        retry_exit_code=1,
        cwd=repo,
    )
    assert decision.action == "open_revert_pr"
    assert decision.changed_files == ("apps/sample.py",)
    assert decision.branch == f"revert/auto-{bad_sha[:12]}"

    # Execute guarded git revert --no-edit on dedicated branch
    revert_res = ci_lkgr_revert.create_revert_branch(repo, bad_sha, branch_name=decision.branch)
    assert revert_res.ok is True
    assert revert_res.conflicted is False
    assert revert_res.revert_sha is not None
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == f"revert/auto-{bad_sha[:12]}"
    # File content is cleanly restored to base value
    assert (repo / "apps" / "sample.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    # main branch itself was NEVER moved or committed to
    assert _git(repo, "rev-parse", "main") == bad_sha
    assert base_sha != bad_sha

    # Refuses unsafe protected branch names
    with pytest.raises(ValueError):
        ci_lkgr_revert.create_revert_branch(repo, bad_sha, branch_name="main")

    # Now switch back to main and commit a migration file -> both decision & execution block revert!
    _git(repo, "checkout", "main")
    (repo / "migrations" / "versions").mkdir(parents=True)
    (repo / "migrations" / "versions" / "0174_foo.py").write_text("revision = '0174_foo'\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add synthetic migration")
    mig_sha = _git(repo, "rev-parse", "HEAD")

    mig_decision = ci_lkgr_revert.decide_red_main_action(
        commit_sha=mig_sha,
        failed_nodeids=["tests/test_data_safety.py::test_head"],
        retry_exit_code=1,
        cwd=repo,
    )
    assert mig_decision.action == "open_rollforward_issue"
    assert mig_decision.migration_files == ("migrations/versions/0174_foo.py",)

    with pytest.raises(ci_lkgr_revert.MigrationRevertBlockedError):
        ci_lkgr_revert.create_revert_branch(repo, mig_sha)

    # Also check safety_declarations.json commit
    (repo / "migrations" / "safety_declarations.json").write_text("{}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "update safety declarations")
    decl_sha = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(ci_lkgr_revert.MigrationRevertBlockedError):
        ci_lkgr_revert.create_revert_branch(repo, decl_sha)


def test_red_main_revert_conflict_aborts_cleanly_and_recommends_rollforward(tmp_path: Path):
    repo, _ = _init_synthetic_repo(tmp_path)

    (repo / "apps" / "sample.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "apps/sample.py")
    _git(repo, "commit", "-m", "change value to 2")
    earlier_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "apps" / "sample.py").write_text("VALUE = 3\n", encoding="utf-8")
    _git(repo, "add", "apps/sample.py")
    _git(repo, "commit", "-m", "change value to 3")

    res = ci_lkgr_revert.create_revert_branch(repo, earlier_sha)
    assert res.ok is False
    assert res.conflicted is True
    assert res.revert_sha is None
    assert res.fallback_action == "open_rollforward_issue"
    # Working tree is clean after git revert --abort
    assert _git(repo, "status", "--porcelain") == ""


def test_red_main_fails_closed_to_rollforward_when_git_inspection_fails(tmp_path: Path):
    repo, _ = _init_synthetic_repo(tmp_path)
    unknown_sha = "d" * 40
    decision = ci_lkgr_revert.decide_red_main_action(
        commit_sha=unknown_sha,
        failed_nodeids=["tests/test_api.py::test_fail"],
        retry_exit_code=1,
        cwd=repo,
    )
    assert decision.action == "open_rollforward_issue"
    assert "fail_closed" in decision.reason


def test_red_main_cli_flake_and_execute_revert(tmp_path: Path):
    repo, _ = _init_synthetic_repo(tmp_path)
    (repo / "apps" / "sample.py").write_text("VALUE = 42\n", encoding="utf-8")
    _git(repo, "add", "apps/sample.py")
    _git(repo, "commit", "-m", "bad commit for cli")
    bad_sha = _git(repo, "rev-parse", "HEAD")

    summary_file = tmp_path / "summary.md"
    gh_out = tmp_path / "gh_out.txt"

    # Flake recovery via CLI
    flake_proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/ci_lkgr_revert.py"),
            "red-main-action",
            "--commit-sha", bad_sha,
            "--retry-exit-code", "0",
            "--failed-nodeid", "tests/test_sample.py::test_flaky",
            "--cwd", str(repo),
            "--step-summary", str(summary_file),
            "--github-output", str(gh_out),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(flake_proc.stdout)["action"] == "flake_recovered"
    assert "Transient CI flake" in summary_file.read_text(encoding="utf-8")
    assert "action=flake_recovered" in gh_out.read_text(encoding="utf-8")

    # Confirmed red + --execute-revert via CLI
    revert_proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/ci_lkgr_revert.py"),
            "red-main-action",
            "--commit-sha", bad_sha,
            "--retry-exit-code", "1",
            "--failed-nodeid", "tests/test_sample.py::test_real_bug",
            "--cwd", str(repo),
            "--execute-revert",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(revert_proc.stdout)
    assert payload["action"] == "open_revert_pr"
    assert payload["revert_execution"]["ok"] is True
    assert (repo / "apps" / "sample.py").read_text(encoding="utf-8") == "VALUE = 1\n"
