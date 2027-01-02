"""Unit and synthetic-repo tests for change-aware scope detection, LKGR pointer, and guarded red-main revert engine."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys

import pytest
import yaml

from scripts import ci_change_scope, ci_lkgr_revert, ci_test_history

ROOT = Path(__file__).resolve().parents[1]

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
DIGEST_1 = "sha256:" + "1" * 64
DIGEST_2 = "sha256:" + "2" * 64
IMAGE_1 = f"ghcr.io/shiftez-ai/shiftez-public@{DIGEST_1}"
IMAGE_2 = f"ghcr.io/shiftez-ai/shiftez-public@{DIGEST_2}"
TS_1 = "2026-12-20T10:00:00Z"
TS_2 = "2026-12-21T12:30:00Z"


def _only_candidate(sha: str) -> ci_lkgr_revert.MainHistory:
    """The one history that allows a revert: the commit before the failed one was green."""
    return ci_lkgr_revert.MainHistory(
        last_green_sha=SHA_A, candidates=(ci_lkgr_revert.CandidateCommit(sha, "offending commit", "failure"),))


def _runs(**conclusions: str | None) -> str:
    return json.dumps([
        {"head_sha": sha, "status": "completed" if conclusion else "in_progress", "conclusion": conclusion,
         "html_url": f"https://example.test/runs/{sha[:9]}"} for sha, conclusion in conclusions.items()])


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
        "infra/database-roles.sql",
        "requirements/build.lock",
        "scripts/manage.py",
        "scripts/ci_tailscale_oidc.py",
        "package.json",
        "package-lock.json",
        "alembic.ini",
        "pyproject.toml",
        ".dockerignore",
        ".gitmodules",
        ".github/workflows/release.yml",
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


def test_change_scope_git_diff_rename_special_chars_and_submodules(tmp_path: Path):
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

    # Deployable commit with special-char filenames (quotes, tab, backslash) -> NUL -z detects all verbatim
    special_names = [
        'apps/a"b.py',
        "apps/a\tb.py",
        "apps/a\\b.py",
    ]
    for rel in special_names:
        (repo / rel).write_text("X = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "special char deployable files")
    special_sha = _git(repo, "rev-parse", "HEAD")

    special_result = ci_change_scope.detect_deployable_changes(docs_sha, special_sha, cwd=repo)
    assert special_result.deployable_changed is True
    assert special_result.changed_count == 3
    assert set(special_result.deployable_files) == set(special_names)

    # Moving a deployable file into docs/ must still be detected as deployable (--no-renames)
    (repo / "docs").mkdir()
    _git(repo, "mv", "apps/sample.py", "docs/sample.md")
    _git(repo, "commit", "-m", "move app file into docs")
    moved_sha = _git(repo, "rev-parse", "HEAD")

    moved_result = ci_change_scope.detect_deployable_changes(special_sha, moved_sha, cwd=repo)
    assert moved_result.deployable_changed is True
    assert "apps/sample.py" in moved_result.deployable_files

    # Submodule addition + bump outside apps/ must trigger deployable_changed=True (--ignore-submodules=none)
    sub = tmp_path / "sub"
    sub.mkdir()
    _git(sub, "init", "-b", "main")
    (sub / "lib.txt").write_text("v1\n", encoding="utf-8")
    _git(sub, "add", ".")
    _git(sub, "commit", "-m", "sub v1")

    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(sub), "vendor/sub")
    _git(repo, "commit", "-m", "add submodule")
    sub_added_sha = _git(repo, "rev-parse", "HEAD")

    add_res = ci_change_scope.detect_deployable_changes(moved_sha, sub_added_sha, cwd=repo)
    assert add_res.deployable_changed is True
    assert ".gitmodules" in add_res.deployable_files
    assert "vendor/sub" in add_res.deployable_files

    # Pure submodule pointer bump (without modifying .gitmodules)
    (sub / "lib.txt").write_text("v2\n", encoding="utf-8")
    _git(sub, "add", ".")
    _git(sub, "commit", "-m", "sub v2")
    _git(repo / "vendor" / "sub", "fetch", "origin")
    _git(repo / "vendor" / "sub", "checkout", "origin/main")
    _git(repo, "add", "vendor/sub")
    _git(repo, "commit", "-m", "bump submodule")
    sub_bumped_sha = _git(repo, "rev-parse", "HEAD")

    bump_res = ci_change_scope.detect_deployable_changes(sub_added_sha, sub_bumped_sha, cwd=repo)
    assert bump_res.deployable_changed is True
    assert bump_res.deployable_files == ("vendor/sub",)


def test_change_scope_no_relative_handles_diff_relative_config_and_subdir_cwd(tmp_path: Path):
    """P2 regression (#3926): git diff --no-relative always emits full repo-relative paths even with diff.relative=true."""
    repo, base_sha = _init_synthetic_repo(tmp_path)
    _git(repo, "config", "diff.relative", "true")

    # Change inside apps/ inspected from repo/apps subdirectory must still resolve as 'apps/sample.py'.
    (repo / "apps" / "sample.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "apps/sample.py")
    _git(repo, "commit", "-m", "update app file")
    app_sha = _git(repo, "rev-parse", "HEAD")

    subdir_result = ci_change_scope.detect_deployable_changes(base_sha, app_sha, cwd=repo / "apps")
    assert subdir_result.deployable_changed is True
    assert subdir_result.deployable_files == ("apps/sample.py",)

    # Change outside apps/ (e.g. packages/) inspected from repo/apps must ALSO be detected, not filtered out!
    (repo / "packages").mkdir()
    (repo / "packages" / "core.py").write_text("CORE = 1\n", encoding="utf-8")
    _git(repo, "add", "packages/core.py")
    _git(repo, "commit", "-m", "add package file outside apps")
    pkg_sha = _git(repo, "rev-parse", "HEAD")

    outside_result = ci_change_scope.detect_deployable_changes(app_sha, pkg_sha, cwd=repo / "apps")
    assert outside_result.deployable_changed is True
    assert outside_result.deployable_files == ("packages/core.py",)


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
    bad_digest["image_ref"] = "ghcr.io/shiftez-ai/shiftez-public@sha256:not-64-hex"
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
        image_ref="ghcr.io/shiftez-ai/shiftez-public:latest",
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
        allow_offline_changed_files=True,
    )
    assert decision.action == "flake_recovered"
    assert decision.branch is None
    assert decision.title is None
    assert decision.warning_summary is not None
    assert "tests/test_api.py::test_flaky_case" in decision.warning_summary
    assert SHA_A[:12] in decision.warning_summary


@pytest.mark.parametrize(
    ("failed_nodeids", "retry_exit_code"),
    [
        (["tests/test_api.py::test_a"], None),  # missing retry code
        (["tests/test_api.py::test_a"], 2),     # pytest interrupted
        (["tests/test_api.py::test_a"], 3),     # pytest internal error
        (["tests/test_api.py::test_a"], 4),     # pytest CLI usage error
        (["tests/test_api.py::test_a"], 5),     # pytest no tests collected
        ([], 0),                                # empty failed list cannot recover flake
        ([], 1),                                # empty failed list cannot confirm test retry failure
    ],
)
def test_red_main_unconfirmed_retry_fails_closed_without_claiming_confirmed_retry(
    failed_nodeids: list[str],
    retry_exit_code: int | None,
):
    decision = ci_lkgr_revert.decide_red_main_action(
        commit_sha=SHA_B,
        failed_nodeids=failed_nodeids,
        retry_exit_code=retry_exit_code,
        changed_files=["apps/api/main.py"],
        allow_offline_changed_files=True,
    )
    assert decision.action == "open_rollforward_issue"
    assert decision.branch is None
    assert decision.labels == ("kind:bug",)
    assert decision.reason.startswith("unconfirmed_retry_fail_closed:")
    assert decision.body is not None
    assert "confirmed failure on `main` after a targeted single retry" not in decision.body


def test_red_main_confirmed_without_migrations_opens_guarded_revert_pr_and_respects_idempotency():
    decision = ci_lkgr_revert.decide_red_main_action(
        commit_sha=SHA_B,
        failed_nodeids=["tests/test_api.py::test_regression"],
        retry_exit_code=1,
        changed_files=["apps/api/main.py", "tests/test_api.py"],
        workflow_run_id="5555",
        workflow_run_url="https://github.com/ShiftEZ-ai/shiftez/actions/runs/5555",
        allow_offline_changed_files=True,
        history=_only_candidate(SHA_B),
    )
    assert decision.action == "open_revert_pr"
    assert decision.branch == f"revert/auto-{SHA_B[:12]}"
    assert decision.base_branch == "main"
    assert decision.migration_files == ()
    assert decision.labels == ("kind:bug",)
    assert decision.body is not None
    assert SHA_B in decision.body
    assert "tests/test_api.py::test_regression" in decision.body
    assert "never pushed directly to `main`" in decision.body
    # ci.yml's static job fails a pull request without such a line.
    assert decision.body.startswith("No issue: automated revert ")

    # Publish commands MUST push only to revert/auto-<short_sha> and create a PR targeting main with verified labels only
    cmds = ci_lkgr_revert.publish_revert_pr_commands(decision)
    assert cmds[0] == [
        "git",
        "push",
        "origin",
        f"refs/heads/revert/auto-{SHA_B[:12]}:refs/heads/revert/auto-{SHA_B[:12]}",
    ]
    assert cmds[1][:7] == ["gh", "pr", "create", "--base", "main", "--head", f"revert/auto-{SHA_B[:12]}"]
    assert cmds[1][-2:] == ["--label", "kind:bug"]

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
        allow_offline_changed_files=True,
    )
    assert dup.action == "noop_duplicate_pr"
    assert dup.duplicate is True
    assert dup.existing_url == "https://github.com/ShiftEZ-ai/shiftez/pull/4001"


@pytest.mark.parametrize(
    "bad_payload",
    [
        "",
        "   ",
        "{invalid-json",
        '{"message": "API rate limit exceeded"}',
        "[123]",
        None,
    ],
)
def test_red_main_blank_or_invalid_idempotency_json_fails_closed(bad_payload: object):
    pr_res = ci_lkgr_revert.decide_red_main_action(
        commit_sha=SHA_B,
        failed_nodeids=["tests/test_api.py::test_regression"],
        retry_exit_code=1,
        changed_files=["apps/api/main.py"],
        existing_open_prs=bad_payload,  # type: ignore[arg-type]
        allow_offline_changed_files=True,
    )
    assert pr_res.action == "blocked_idempotency_check_failed"
    assert pr_res.branch is None

    issue_res = ci_lkgr_revert.decide_red_main_action(
        commit_sha=SHA_C,
        failed_nodeids=["tests/test_data_safety.py::test_migration_guard"],
        retry_exit_code=1,
        changed_files=["migrations/versions/0174_foo.py"],
        existing_open_issues=bad_payload,  # type: ignore[arg-type]
        allow_offline_changed_files=True,
    )
    assert issue_res.action == "blocked_idempotency_check_failed"
    assert issue_res.branch is None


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
        allow_offline_changed_files=True,
    )
    assert decision.action == "open_rollforward_issue"
    assert decision.branch is None
    assert decision.migration_files == (migration_path,)
    assert decision.labels == ("kind:bug",)
    assert decision.title is not None and "Roll-Forward Alert" in decision.title
    assert decision.body is not None
    assert SHA_C in decision.body
    assert migration_path in decision.body
    assert "tests/test_data_safety.py::test_migration_guard" in decision.body
    assert "append-only" in decision.body.lower()

    # Roll-forward command builds gh issue create with verified repo label only
    issue_cmd = ci_lkgr_revert.publish_rollforward_issue_command(decision)
    assert issue_cmd[:3] == ["gh", "issue", "create"]
    assert issue_cmd[-2:] == ["--label", "kind:bug"]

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
        allow_offline_changed_files=True,
    )
    assert dup_issue.action == "noop_duplicate_issue"
    assert dup_issue.duplicate is True
    assert dup_issue.existing_url == "https://github.com/ShiftEZ-ai/shiftez/issues/4002"


def test_red_main_empty_changed_files_fails_closed_even_offline():
    decision = ci_lkgr_revert.decide_red_main_action(
        commit_sha=SHA_B,
        failed_nodeids=["tests/test_api.py::test_regression"],
        retry_exit_code=1,
        changed_files=[],
        allow_offline_changed_files=True,
    )
    assert decision.action == "open_rollforward_issue"
    assert decision.reason == "empty_changed_files_fail_closed_rollforward"


@pytest.mark.parametrize(
    "filename",
    [
        '0002_a"b.py',
        "0002_a\tb.py",
        "0002_a\\b.py",
    ],
)
def test_red_main_special_char_migration_filenames_blocked_by_both_layers(tmp_path: Path, filename: str):
    """P0-1 regression: quotes, tabs, and backslashes in migration filenames must never defeat git -z guards."""
    repo, base_sha = _init_synthetic_repo(tmp_path)
    versions_dir = repo / "migrations" / "versions"
    versions_dir.mkdir(parents=True)
    expected_rel = f"migrations/versions/{filename}"
    (versions_dir / filename).write_text("revision = '0002_special'\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", f"add special migration {filename!r}")
    mig_sha = _git(repo, "rev-parse", "HEAD")

    # Scope detector sees it verbatim as deployable
    scope = ci_change_scope.detect_deployable_changes(base_sha, mig_sha, cwd=repo)
    assert scope.deployable_changed is True
    assert expected_rel in scope.deployable_files

    # Decision engine inspects git -z and blocks revert
    decision = ci_lkgr_revert.decide_red_main_action(
        commit_sha=mig_sha,
        failed_nodeids=["tests/test_data_safety.py::test_head"],
        retry_exit_code=1,
        cwd=repo,
    )
    assert decision.action == "open_rollforward_issue"
    assert decision.migration_files == (expected_rel,)

    # Defense-in-depth execution layer also blocks revert
    with pytest.raises(ci_lkgr_revert.MigrationRevertBlockedError):
        ci_lkgr_revert.create_revert_branch(repo, mig_sha)


def test_red_main_empty_changed_files_file_cannot_bypass_migration_guard(tmp_path: Path):
    """P0-2 regression: passing an empty --changed-files-file on a migration commit must still inspect git."""
    repo, _ = _init_synthetic_repo(tmp_path)
    (repo / "migrations" / "versions").mkdir(parents=True)
    (repo / "migrations" / "versions" / "0174_guard.py").write_text("revision = '0174_guard'\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add migration")
    mig_sha = _git(repo, "rev-parse", "HEAD")

    empty_file = tmp_path / "empty_changed.txt"
    empty_file.write_text("", encoding="utf-8")
    gh_out = tmp_path / "gh_out.txt"

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/ci_lkgr_revert.py"),
            "red-main-action",
            "--commit-sha", mig_sha,
            "--retry-exit-code", "1",
            "--failed-nodeid", "tests/test_data_safety.py::test_head",
            "--changed-files-file", str(empty_file),
            "--cwd", str(repo),
            "--github-output", str(gh_out),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["action"] == "open_rollforward_issue"
    assert payload["migration_files"] == ["migrations/versions/0174_guard.py"]
    assert "action=open_rollforward_issue" in gh_out.read_text(encoding="utf-8")

    # Even with an empty git commit (--allow-empty), fail closed as open_rollforward_issue
    _git(repo, "commit", "--allow-empty", "-m", "empty commit")
    empty_sha = _git(repo, "rev-parse", "HEAD")
    empty_decision = ci_lkgr_revert.decide_red_main_action(
        commit_sha=empty_sha,
        failed_nodeids=["tests/test_sample.py::test_empty"],
        retry_exit_code=1,
        cwd=repo,
    )
    assert empty_decision.action == "open_rollforward_issue"
    assert empty_decision.reason == "empty_changed_files_fail_closed_rollforward"


def test_red_main_git_revert_on_synthetic_repo_and_migration_defense_in_depth(tmp_path: Path):
    repo, base_sha = _init_synthetic_repo(tmp_path)

    # Offending non-migration commit on main
    (repo / "apps" / "sample.py").write_text("VALUE = 999  # buggy\n", encoding="utf-8")
    _git(repo, "add", "apps/sample.py")
    _git(repo, "commit", "-m", "introduce synthetic regression")
    bad_sha = _git(repo, "rev-parse", "HEAD")

    # Inspect via git diff-tree -z directly (changed_files omitted)
    decision = ci_lkgr_revert.decide_red_main_action(
        commit_sha=bad_sha,
        failed_nodeids=["tests/test_sample.py::test_value"],
        retry_exit_code=1,
        cwd=repo,
        history=_only_candidate(bad_sha),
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


def test_red_main_revert_conflict_restores_ref_deletes_branch_and_emits_rollforward(tmp_path: Path):
    """P1-1 regression: conflict aborts cleanly, restores original ref, deletes revert branch, emits open_rollforward_issue."""
    repo, base_sha = _init_synthetic_repo(tmp_path)

    (repo / "apps" / "sample.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "apps/sample.py")
    _git(repo, "commit", "-m", "change value to 2")
    earlier_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "apps" / "sample.py").write_text("VALUE = 3\n", encoding="utf-8")
    _git(repo, "add", "apps/sample.py")
    _git(repo, "commit", "-m", "change value to 3")

    gh_out = tmp_path / "conflict_gh_out.txt"
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/ci_lkgr_revert.py"),
            "red-main-action",
            "--commit-sha", earlier_sha,
            "--retry-exit-code", "1",
            "--failed-nodeid", "tests/test_sample.py::test_conflict",
            "--main-runs-json", _runs(**{base_sha: "success"}),
            "--main-ref", "main",
            "--cwd", str(repo),
            "--execute-revert",
            "--github-output", str(gh_out),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["action"] == "open_rollforward_issue"
    assert payload["branch"] is None
    assert payload["labels"] == ["kind:bug"]
    assert payload["reason"] == "revert_conflict_fallback_rollforward"
    assert payload["revert_execution"]["ok"] is False
    assert payload["revert_execution"]["conflicted"] is True

    gh_kv = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert gh_kv["action"] == "open_rollforward_issue"
    assert gh_kv["branch"] == ""

    # Original ref restored, partial revert/auto-* branch deleted, working tree clean
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git(repo, "branch", "--list", "revert/auto-*") == ""
    assert _git(repo, "status", "--porcelain") == ""


def test_red_main_fails_closed_to_rollforward_when_git_inspection_fails(tmp_path: Path):
    repo, _ = _init_synthetic_repo(tmp_path)
    unknown_sha = "d" * 40
    # Even when caller passes changed_files, git inspection failure MUST fail closed.
    decision = ci_lkgr_revert.decide_red_main_action(
        commit_sha=unknown_sha,
        failed_nodeids=["tests/test_api.py::test_fail"],
        retry_exit_code=1,
        changed_files=["apps/api/main.py"],
        cwd=repo,
    )
    assert decision.action == "open_rollforward_issue"
    assert "fail_closed" in decision.reason


def test_red_main_cli_flake_execute_revert_and_bad_idempotency_json(tmp_path: Path):
    repo, base_sha = _init_synthetic_repo(tmp_path)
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

    # Blank --existing-prs-json must fail closed (non-zero exit, blocked_idempotency_check_failed)
    bad_idem_out = tmp_path / "bad_idem_out.txt"
    bad_idem_proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/ci_lkgr_revert.py"),
            "red-main-action",
            "--commit-sha", bad_sha,
            "--retry-exit-code", "1",
            "--failed-nodeid", "tests/test_sample.py::test_real_bug",
            "--existing-prs-json", "",
            "--cwd", str(repo),
            "--github-output", str(bad_idem_out),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_idem_proc.returncode == 1
    assert json.loads(bad_idem_proc.stdout)["action"] == "blocked_idempotency_check_failed"
    assert "action=blocked_idempotency_check_failed" in bad_idem_out.read_text(encoding="utf-8")

    # Confirmed red + --execute-revert via CLI with valid explicit empty JSON arrays
    revert_proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/ci_lkgr_revert.py"),
            "red-main-action",
            "--commit-sha", bad_sha,
            "--retry-exit-code", "1",
            "--failed-nodeid", "tests/test_sample.py::test_real_bug",
            "--existing-prs-json", "[]",
            "--existing-issues-json", "[]",
            "--main-runs-json", _runs(**{base_sha: "success"}),
            "--main-ref", "main",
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


# ---------------------------------------------------------------------------
# The red-main-guard job in ci.yml, run as the shell scripts GitHub would run
# ---------------------------------------------------------------------------


FAKE_GH = """#!/usr/bin/env bash
echo "$*" >> "$RUNNER_TEMP/gh.log"
fail_times() {
  local key="$1" limit="${2:-0}"
  [[ "$limit" =~ ^[0-9]+$ ]] && (( limit > 0 )) || return 1
  local counter="$RUNNER_TEMP/fail.$key"
  local seen=$(cat "$counter" 2>/dev/null || echo 0)
  seen=$((seen + 1))
  echo "$seen" > "$counter"
  (( seen <= limit ))
}
emit_jsonl() {
  local payload="$1"
  if [[ -z "$payload" ]]; then
    return 1
  fi
  jq -c '.[]' <<< "$payload"
}
case "$1 $2" in
  "pr list") echo "$OPEN_PRS" ;;
  "issue list") echo "$OPEN_ISSUES" ;;
  "pr create") [[ -z "$PR_CREATE_FAILS" ]] && echo https://example.test/pull/1 ;;
  "issue create") echo https://example.test/issues/1 ;;
  "issue close") [[ "$3" != "$CLOSE_FAILS" ]] ;;
  "api "*)
    endpoint="${!#}"
    case "$endpoint" in
      *"/jobs?"*)
        fail_times jobs "${JOBS_FAIL_COUNT:-0}" && exit 1
        [[ -z "$JOBS_FAIL" ]] && echo "$JOBS_JSON" ;;
      *"/pulls?"*)
        fail_times pulls "${PRS_FAIL_COUNT:-0}" && { echo '{"partial":true'; exit 1; }
        [[ -z "$PRS_FAIL" ]] && emit_jsonl "$OPEN_PRS" ;;
      *"/issues?"*creator=*)
        [[ -z "$API_FAILS" ]] && echo "$API_ANSWER" ;;
      *"/issues?"*)
        fail_times issues "${ISSUES_FAIL_COUNT:-0}" && { echo '{"partial":true'; exit 1; }
        [[ -z "$ISSUES_FAIL" ]] && emit_jsonl "$OPEN_ISSUES" ;;
      *)
        fail_times runs "${RUNS_FAIL_COUNT:-0}" && exit 1
        [[ -z "$API_FAILS" ]] && echo "$API_ANSWER" ;;
    esac ;;
esac
"""


class GuardRun:
    """One red main: a synthetic origin, its checkout at the failed commit, and the guard's own step scripts."""

    def __init__(self, tmp_path: Path, changed: str, earlier: tuple[tuple[str, str | None], ...] = (),
                 files: dict[str, str] | None = None):
        """``earlier`` holds the subject and the run's conclusion of the commits before the failed one, oldest first.

        ``files`` are on main before all of them.
        """
        self.repo, base = _init_synthetic_repo(tmp_path)
        for path, text in (files or {}).items():
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text(text, encoding="utf-8")
        if files:
            _git(self.repo, "add", ".")
            _git(self.repo, "commit", "-m", "test files")
            base = _git(self.repo, "rev-parse", "HEAD")
        self.conclusions: dict[str, str | None] = {base: "success"}
        for subject, conclusion in earlier:
            _git(self.repo, "commit", "--allow-empty", "-m", subject)
            self.conclusions[_git(self.repo, "rev-parse", "HEAD")] = conclusion
        target = self.repo / changed
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("VALUE = 2\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "offending commit")
        self.sha = _git(self.repo, "rev-parse", "HEAD")
        self.conclusions[self.sha] = None  # Its own run has not ended yet
        self.origin = tmp_path / "origin.git"
        _git(tmp_path, "clone", "--quiet", "--bare", str(self.repo), str(self.origin))
        _git(self.repo, "remote", "add", "origin", str(self.origin))
        (self.repo / "scripts").mkdir()
        (self.repo / "scripts/ci_lkgr_revert.py").write_bytes((ROOT / "scripts/ci_lkgr_revert.py").read_bytes())
        shutil.copyfile(ROOT / "scripts/ci_retry.py", self.repo / "scripts/ci_retry.py")
        self.temp, tools = tmp_path / "temp", tmp_path / "bin"
        self.lists = self.temp / "failed-nodeids"
        self.lists.mkdir(parents=True)
        tools.mkdir()
        for name, text in (("gh", FAKE_GH), ("python3", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')):
            (tools / name).write_text(text, encoding="utf-8")
            (tools / name).chmod(0o755)
        steps = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]["red-main-guard"]["steps"]
        self.scripts = {step["name"]: step["run"] for step in steps if "run" in step}
        self.env = {
            **os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "RUNNER_TEMP": str(self.temp),
            "GITHUB_SHA": self.sha, "GITHUB_SERVER_URL": "https://example.test", "GITHUB_REPOSITORY": "synthetic/repo",
            "GITHUB_RUN_ID": "7", "GITHUB_STEP_SUMMARY": str(self.temp / "summary.md"),
            "OPEN_PRS": "[]", "OPEN_ISSUES": "[]", "PR_CREATE_FAILS": "",
            "API_FAILS": "", "CLOSE_FAILS": "", "GH_RETRY_BASE_SECONDS": "0",
            "DOWNLOAD_OUTCOME": "success", "PLAN_RESULT": "success", "STATIC_RESULT": "success",
            "TESTS_RESULT": "failure", "BROWSER_RESULT": "success", "GITHUB_RUN_ATTEMPT": "1",
        }

    def shard(self, name: str, *nodeids: str) -> None:
        # As merge-multiple leaves them: side by side, however many artifacts there are.
        (self.lists / f"failed-nodeids-{name}.txt").write_text("".join(f"{item}\n" for item in nodeids), encoding="utf-8")

    def main_moves_on(self, conclusion: str | None) -> str:
        """A later merge reaches main while the guard's checkout stays on the failed commit."""
        _git(self.repo, "checkout", "--quiet", "-b", "later")
        _git(self.repo, "commit", "--allow-empty", "-m", "a later merge")
        sha = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "push", "--quiet", "origin", "later:main")
        _git(self.repo, "checkout", "--quiet", "main")
        self.conclusions[sha] = conclusion
        return sha

    def step(self, name: str, **env: str) -> tuple[int, dict[str, str]]:
        output = self.temp / "output"
        output.write_text("", encoding="utf-8")
        if name == "Collect failed tests":
            jobs = [{"name": key, "conclusion": "success"} for key in ("Plan", "Static checks", "Build web client")]
            for bucket, label in (("tests", "Full suite"), ("browser", "Browser tests")):
                failed = {int(file.stem.split("-")[-1]) for file in self.lists.glob(f"failed-nodeids-{bucket}-*.txt")}
                size = max(failed | {1})
                env.setdefault(bucket.upper() + "_SHARDS", json.dumps([{"shard": i + 1} for i in range(size)]))
                for i in range(1, size + 1):
                    result = "failure" if i in failed else "success"
                    jobs.append({"name": f"{label} ({i}/{size})", "conclusion": result, "run_attempt": 1,
                                 "steps": [{"name": "Run shard", "conclusion": result}]})
            env.setdefault("JOBS_JSON", json.dumps([{"total_count": len(jobs), "jobs": jobs}]))
        # GitHub runs a step's script with bash -e.
        result = subprocess.run(["bash", "-e", "-c", self.scripts[name]], cwd=self.repo, capture_output=True, text=True,
                                env={**self.env, "API_ANSWER": _runs(**dict(reversed(self.conclusions.items()))),
                                     "GITHUB_OUTPUT": str(output), **env}, check=False)
        self.log = result.stdout + result.stderr
        return result.returncode, dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())

    def finish(self, retry_exit_code: str, on_main: str = "", **env: str) -> tuple[int, str]:
        """Every step after the retry. Like the job, later steps run even when an earlier one failed.

        ``on_main`` is the exit code of the failed tests on current main, used only if the job would run them there.
        """
        _, failed = self.step("Collect failed tests", **env)
        _, current = self.step("Fetch current main", RETRY_EXIT_CODE=retry_exit_code, **env)
        self.checked_on = current.get("sha", "")
        self.step("List open pull requests and issues", **env)
        _, decided = self.step("Decide between a recovered flake, a revert and an alert",
                               RETRY_EXIT_CODE=retry_exit_code, MAIN_CHECK_SHA=self.checked_on,
                               MAIN_CHECK_EXIT_CODE=on_main if self.checked_on else "", **env)
        action = decided.get("action", "")
        code, _ = self.step("Open the revert pull request or the alert", ACTION=action, FAILED_COUNT=failed["count"],
                            REVERT_BRANCH=decided.get("branch", ""), EXISTING_URL=decided.get("existing_url", ""), **env)
        return code, action

    @property
    def created(self) -> list[str]:
        log = (self.temp / "gh.log").read_text(encoding="utf-8").splitlines()
        return [line for line in log if " create " in line]

    @property
    def branches(self) -> dict[str, str]:
        refs = _git(self.origin, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads")
        return dict(line.split() for line in refs.splitlines())

    @property
    def body(self) -> str:
        return (self.temp / "body.md").read_text(encoding="utf-8")

    @property
    def summary(self) -> str:
        return (self.temp / "summary.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "shards,env,retry,needs_browser",
    [
        ({"tests-1": ["tests/test_a.py::test_x", "tests/test_a.py::test_x"], "tests-2": ["tests/test_b.py::test_y[a b]"]}, {}, "true", "false"),
        ({"browser-1": ["tests/test_browser_a.py::test_x"]}, {"TESTS_RESULT": "success", "BROWSER_RESULT": "failure"}, "true", "true"),
        ({"tests-1": [f"tests/test_a.py::test_{n}" for n in range(25)]}, {}, "true", "false"),
        ({"tests-1": [f"tests/test_a.py::test_{n}" for n in range(26)]}, {}, "false", "false"),
        ({}, {}, "false", "false"),
        # A shard that failed outside a test, or a failed job without tests, cannot be cleared by a retry.
        ({"tests-1": ["tests/test_a.py::test_x"], "tests-2": []}, {}, "false", "false"),
        ({"tests-1": ["tests/test_a.py::test_x"]}, {"STATIC_RESULT": "failure"}, "false", "false"),
        ({"tests-1": ["tests/test_a.py::test_x"]}, {"DOWNLOAD_OUTCOME": "failure"}, "false", "false"),
        # Both jobs failed and both listed their tests.
        ({"tests-1": ["tests/test_a.py::test_x"], "browser-1": ["tests/test_browser_a.py::test_x"]},
         {"BROWSER_RESULT": "failure"}, "true", "true"),
        # One job was lost without a list, so a flake in the other must not clear the run.
        ({"tests-1": ["tests/test_a.py::test_x"]}, {"BROWSER_RESULT": "failure"}, "false", "false"),
        ({"tests-1": ["tests/test_a.py::test_x"]}, {"BROWSER_RESULT": "skipped"}, "false", "false"),
        ({"browser-1": ["tests/test_browser_a.py::test_x"]}, {"BROWSER_RESULT": "failure"}, "false", "false"),
    ],
)
def test_guard_retries_only_a_short_and_complete_list_of_failed_tests(tmp_path: Path, shards, env, retry, needs_browser):
    guard = GuardRun(tmp_path, "apps/sample.py")
    for name, nodeids in shards.items():
        guard.shard(name, *nodeids)
    code, outputs = guard.step("Collect failed tests", **env)
    unique = sorted({nodeid for nodeids in shards.values() for nodeid in nodeids})
    assert (code, outputs) == (0, {"count": str(len(unique)), "retry": retry, "browser": needs_browser})
    assert sorted((guard.temp / "failed_nodeids.txt").read_text(encoding="utf-8").splitlines()) == unique


def test_guard_needs_every_failed_shard_even_in_one_matrix(tmp_path: Path):
    guard = GuardRun(tmp_path, "apps/sample.py")
    guard.shard("tests-1", "tests/test_a.py::test_a")
    jobs = [{"name": key, "conclusion": "success"} for key in ("Plan", "Static checks", "Build web client")]
    jobs += [{"name": f"Full suite ({n}/2)", "conclusion": "failure", "run_attempt": 1,
              "steps": [{"name": "Run shard", "conclusion": "failure"}]} for n in (1, 2)]
    jobs.append({"name": "Browser tests (1/1)", "conclusion": "success"})

    def retry(**env):
        code, outputs = guard.step("Collect failed tests", TESTS_SHARDS='[{"shard":1},{"shard":2}]',
                                   JOBS_JSON=json.dumps([{"total_count": 6, "jobs": jobs[:4]},
                                                         {"total_count": 6, "jobs": jobs[4:]}]), **env)
        assert code == 0, guard.log
        return outputs["retry"]

    assert retry() == "false"
    assert guard.finish("") == (0, "open_rollforward_issue")
    guard.shard("tests-2", "tests/test_a.py::test_b")
    assert retry() == "true"
    assert retry(JOBS_FAIL="yes") == "false"
    jobs[2]["conclusion"] = "failure"  # Web build
    assert retry() == "false"
    jobs[2]["conclusion"] = "success"
    jobs[4]["run_attempt"] = 2
    assert retry() == "false"
    jobs[4]["run_attempt"] = 1
    jobs[4]["steps"].append({"name": "Upload", "conclusion": "failure"})
    assert retry() == "false"
    jobs.pop()
    assert retry() == "false"


def test_guard_requires_the_retry_to_pass_each_named_test(tmp_path: Path):
    guard = GuardRun(tmp_path, "apps/sample.py")
    guard.shard("tests-1", "test_sample.py::test_a", "test_sample.py::test_b")
    guard.step("Collect failed tests")
    sample = guard.repo / "test_sample.py"
    for body, expected in [("pass", "0"), ("import pytest; pytest.skip()", "")]:
        sample.write_text(f"def test_a(): pass\ndef test_b(): {body}\n", encoding="utf-8")
        code, outputs = guard.step("Retry the failed tests once", PATH=f"{Path(sys.executable).parent}:{guard.env['PATH']}",
                                   PYTEST_ADDOPTS="", PYTEST_PLUGINS="", PYTHONDONTWRITEBYTECODE="1")
        assert code == 0 and "passed" in guard.log, guard.log
        assert outputs == {"exit_code": expected}, guard.log
    assert guard.finish(outputs["exit_code"]) == (0, "open_rollforward_issue")


@pytest.mark.parametrize("step", ["Retry the failed tests once", "Run the failed tests on current main"])
def test_guard_retry_passes_failed_tests_only_as_arguments(tmp_path: Path, step: str):
    guard = GuardRun(tmp_path, "apps/sample.py")
    python = tmp_path / "bin/python"
    python.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$RUNNER_TEMP/arguments"\nexit 1\n', encoding="utf-8")
    python.chmod(0o755)
    nodeids = ["--synthetic-option", "tests/test_b.py::test_y[a b]"]
    (guard.temp / "failed_nodeids.txt").write_text("\n".join(nodeids) + "\n", encoding="utf-8")
    assert guard.step(step) == (0, {"exit_code": "1"})
    assert (guard.temp / "arguments").read_text(encoding="utf-8").splitlines()[-3:] == ["--", *nodeids]


def test_guard_opens_a_revert_pull_request_without_touching_main(tmp_path: Path):
    guard = GuardRun(tmp_path, "apps/sample.py")
    guard.shard("tests-1", "tests/test_a.py::test_x")
    # Creating the pull request fails at first, so a second attempt finds the branch already pushed.
    code, action = guard.finish("1", PR_CREATE_FAILS="yes")
    assert (code, action) == (1, "open_revert_pr") and "compare/main...revert/auto-" in guard.summary
    branch = f"revert/auto-{guard.sha[:12]}"
    pushed = guard.branches
    assert set(pushed) == {"main", branch} and pushed["main"] == guard.sha
    assert _git(guard.origin, "show", f"{branch}:apps/sample.py") == "VALUE = 1"

    _git(guard.repo, "checkout", "--quiet", "main")
    _git(guard.repo, "branch", "-D", branch)
    assert guard.finish("1") == (0, "open_revert_pr"), guard.log
    assert guard.branches == pushed
    assert guard.created[-1].startswith(f"pr create --base main --head {branch} ")
    assert guard.created[-1].endswith("--label kind:bug") and "https://example.test/pull/1" in guard.summary


@pytest.mark.parametrize("branch", ["main", "", "revert/auto-main", "revert/auto-aaaaaaaaaaaa:main"])
def test_guard_refuses_to_push_any_other_branch(tmp_path: Path, branch: str):
    guard = GuardRun(tmp_path, "apps/sample.py")
    before = guard.branches
    code, _ = guard.step("Open the revert pull request or the alert", ACTION="open_revert_pr", REVERT_BRANCH=branch)
    assert code == 1 and "Refusing to push" in guard.log and guard.branches == before


@pytest.mark.parametrize("changed", ["migrations/versions/0001_synthetic.py", "migrations/safety_declarations.json"])
def test_guard_only_ever_opens_an_issue_for_a_migration(tmp_path: Path, changed: str):
    guard = GuardRun(tmp_path, changed)
    guard.shard("tests-1", "tests/test_a.py::test_x")
    assert guard.finish("1") == (0, "open_rollforward_issue"), guard.log
    assert [line.split(" --")[0] for line in guard.created] == ["issue create"]
    assert guard.created[0].endswith("--label kind:bug") and set(guard.branches) == {"main"}
    assert changed in (guard.temp / "body.md").read_text(encoding="utf-8")


def test_guard_alerts_without_a_retry_and_shortens_a_long_list(tmp_path: Path):
    guard = GuardRun(tmp_path, "apps/sample.py")
    guard.shard("tests-1", *(f"tests/test_a.py::test_{number}" for number in range(150)))
    assert guard.finish("") == (0, "open_rollforward_issue"), guard.log
    body = (guard.temp / "body.md").read_text(encoding="utf-8")
    assert body.count("- `tests/test_a.py::") == 100 and "first 100 of 150 failed tests" in body
    assert set(guard.branches) == {"main"}


def test_guard_opens_nothing_for_a_flake_or_an_existing_report(tmp_path: Path):
    guard = GuardRun(tmp_path, "apps/sample.py")
    guard.shard("tests-1", "tests/test_a.py::test_x")
    assert guard.finish("0") == (0, "flake_recovered") and "tests/test_a.py::test_x" in guard.summary
    prs = [{"number": 1, "title": "x", "headRefName": f"revert/auto-{guard.sha[:12]}", "url": "https://example.test/pull/9"}]
    assert guard.finish("1", OPEN_PRS=json.dumps(prs)) == (0, "noop_duplicate_pr")
    issues = [{"number": 2, "title": f"[Roll-Forward Alert] Red main on {guard.sha[:12]}", "url": "https://example.test/issues/8"}]
    assert guard.finish("", OPEN_ISSUES=json.dumps(issues)) == (0, "noop_duplicate_issue")
    assert "pull/9" in guard.summary and "issues/8" in guard.summary
    assert guard.created == [] and set(guard.branches) == {"main"}


def test_guard_fails_loudly_when_it_cannot_check_for_duplicates(tmp_path: Path):
    guard = GuardRun(tmp_path, "apps/sample.py")
    guard.shard("tests-1", "tests/test_a.py::test_x")
    assert guard.finish("1", OPEN_PRS="") == (1, "blocked_idempotency_check_failed")
    assert guard.created == [] and set(guard.branches) == {"main"}


def test_guard_paginates_more_than_100_open_prs_and_issues_without_truncation(tmp_path: Path):
    guard = GuardRun(tmp_path, "apps/sample.py")
    guard.shard("tests-1", "tests/test_a.py::test_x")
    step_script = guard.scripts["List open pull requests and issues"]
    assert "--limit 100" not in step_script
    assert "pulls?state=open&per_page=100" in step_script and "--paginate" in step_script
    assert "issues?state=open&per_page=100" in step_script
    prs = [
        {"number": i, "title": f"PR {i}", "headRefName": f"feat/other-{i}", "body": "", "url": f"https://example.test/pull/{i}"}
        for i in range(1, 150)
    ] + [{
        "number": 150,
        "title": f"Revert {guard.sha[:12]}",
        "headRefName": f"revert/auto-{guard.sha[:12]}",
        "body": "",
        "url": "https://example.test/pull/150",
    }]
    assert guard.finish("1", OPEN_PRS=json.dumps(prs)) == (0, "noop_duplicate_pr"), guard.log
    assert "pull/150" in guard.summary

    issues = [
        {"number": i, "title": f"Issue {i}", "body": "unrelated", "url": f"https://example.test/issues/{i}"}
        for i in range(1, 150)
    ] + [{
        "number": 150,
        "title": f"[Roll-Forward Alert] Red main on {guard.sha[:12]}",
        "body": ci_lkgr_revert.rollforward_issue_marker(guard.sha),
        "url": "https://example.test/issues/150",
    }]
    assert guard.finish("", OPEN_ISSUES=json.dumps(issues)) == (0, "noop_duplicate_issue"), guard.log
    assert "issues/150" in guard.summary


def test_guard_retries_transient_gh_api_failures_and_recovers_without_partial_json(tmp_path: Path):
    guard = GuardRun(tmp_path, "apps/sample.py")
    guard.shard("tests-1", "tests/test_a.py::test_x")
    prs = [{"number": 9, "title": "dup", "headRefName": f"revert/auto-{guard.sha[:12]}", "body": "",
            "url": "https://example.test/pull/9"}]
    # Two transient 503s (with partial stdout corruption on pulls/issues) recover cleanly on the third try.
    code, outputs = guard.step("Collect failed tests", JOBS_FAIL_COUNT="2")
    assert (code, outputs["retry"]) == (0, "true"), guard.log
    code, _ = guard.step("List open pull requests and issues", OPEN_PRS=json.dumps(prs),
                         PRS_FAIL_COUNT="2", ISSUES_FAIL_COUNT="2", RUNS_FAIL_COUNT="2")
    assert code == 0, guard.log
    assert json.loads((guard.temp / "existing_prs.json").read_text(encoding="utf-8")) == prs
    assert json.loads((guard.temp / "existing_issues.json").read_text(encoding="utf-8")) == []
    # Three consecutive failures on pulls fail closed and leave no existing_prs.json behind.
    code, _ = guard.step("List open pull requests and issues", PRS_FAIL="yes")
    assert code == 1 and not (guard.temp / "existing_prs.json").exists()


def test_guard_restores_npm_and_chromium_caches_before_retrying():
    steps = _workflow("ci.yml")["jobs"]["red-main-guard"]["steps"]
    npm_restore = next(step for step in steps if step.get("with", {}).get("path") == "~/.npm")
    build = next(step for step in steps if step.get("name") == "Build web assets for tests")
    assert npm_restore["if"] == "steps.failed.outputs.retry == 'true'"
    assert steps.index(npm_restore) < steps.index(build)

    pw_ver = next(step for step in steps if step.get("id") == "playwright")
    cr_restore = next(step for step in steps if step.get("id") == "chromium_cache")
    cr_install = next(step for step in steps if step.get("name") == "Install Chromium")
    assert pw_ver["if"] == cr_restore["if"] == cr_install["if"] == "steps.failed.outputs.browser == 'true'"
    assert steps.index(pw_ver) < steps.index(cr_restore) < steps.index(cr_install)
    assert cr_install["env"]["CHROMIUM_CACHE_MATCHED_KEY"] == "${{ steps.chromium_cache.outputs.cache-matched-key }}"


def _shards(name: str, total: int, failed: int = 0) -> dict[str, str]:
    return {f"{name} ({shard}/{total})": "failure" if shard == failed else "success" for shard in range(1, total + 1)}


def _real_jobs(full: int, browser: int, failed_browser: int) -> dict[str, str]:
    """Every job of a failed main run and its conclusion, as GitHub returned them."""
    return {
        "Static checks": "success", "Plan": "success", **_shards("Full suite", full),
        **_shards("Browser tests", browser, failed_browser), "Save test history": "success", "ci-gate": "failure",
        "Red main guard": "success",
        **dict.fromkeys([
            "Core journeys (${{ matrix.engine }})", "Every screen", "Load test (${{ matrix.profile }})", "Random rotas",
            "Release (verified push)", "Screen walk", "Speed and scale plan", "Speed and scale report",
            "Speed and scale tests (${{ matrix.shard }}/${{ strategy.job-total }})"], "skipped"),
    }


# Three failed main runs of 24 December 2026. Each blamed the last merge, which had changed one unrelated test file.
# "earlier" is main since the last green run, oldest first.
REAL_RED_RUNS = {
    "51624463477": {
        "jobs": _real_jobs(87, 71, 8), "changed": "tests/test_browser_person_profile.py",
        "failed": "tests/test_browser_held_press.py::test_a_refresh_that_fails_during_a_press_moves_nothing_and_the_next_"
                  "one_draws_once[the open panel-keyboard]",
        "earlier": (("1141f28f7", "success"), ("d0835f06d", "cancelled"), ("06bd99869", "cancelled"),
                    ("7986abf74", "cancelled"), ("9bd6ee779", "cancelled")),
    },
    "51630669389": {
        "jobs": _real_jobs(33, 30, 3), "changed": "tests/test_browser_access_beside_updates.py",
        "failed": "tests/test_browser_rule_scope_settings.py::test_workload_proration_basis_and_weekdays_edit_validate_"
                  "save_clear_and_explain[1440-light]",
        "earlier": (("b994fe1da", "success"),),
    },
    "51633847853": {
        "jobs": _real_jobs(77, 67, 5), "changed": "tests/test_browser_planner.py",
        "failed": "tests/test_browser_typed_session.py::test_a_colleagues_save_elsewhere_keeps_the_form_and_both_changes_"
                  "are_saved",
        "earlier": (("b994fe1da", "success"), ("a91c95ac1", "failure"), ("d79981d5a", "cancelled"),
                    ("db782eae3", "cancelled"), ("da138c669", "cancelled")),
    },
}


# The guard got no retry result in these runs. Now it retries, so a test that fails twice must not lead to a revert.
@pytest.mark.parametrize("retry_exit_code", ["", "1"])
@pytest.mark.parametrize("run_id", REAL_RED_RUNS)
def test_real_red_runs_open_an_alert_with_every_candidate_and_never_a_revert(tmp_path: Path, run_id, retry_exit_code):
    run = REAL_RED_RUNS[run_id]
    # Every changed file is borrowed from by some test file, but not by the failed one.
    guard = GuardRun(tmp_path, run["changed"], run["earlier"], {
        run["failed"].partition("::")[0]: "from .test_browser import sign_in\n", "tests/test_browser.py": "",
        "tests/test_browser_other.py": f"from .{Path(run['changed']).stem} import helper\n"})
    shard, = [int(re.search(r"\((\d+)/", name)[1]) for name, result in run["jobs"].items()
              if name.startswith("Browser tests") and result == "failure"]
    guard.shard(f"browser-{shard}", run["failed"])
    results = {key: "failure" if any(name.startswith(prefix) and result != "success" for name, result in run["jobs"].items())
               else "success" for key, prefix in (("PLAN_RESULT", "Plan"), ("STATIC_RESULT", "Static checks"),
                                                  ("TESTS_RESULT", "Full suite"), ("BROWSER_RESULT", "Browser tests"))}
    # One failed shard leaves one artifact, which used to look like a failure outside a test and skip the retry.
    assert guard.step("Collect failed tests", **results)[1] == {"count": "1", "retry": "true", "browser": "true"}
    assert guard.finish(retry_exit_code, **results) == (0, "open_rollforward_issue"), guard.log
    reason = json.loads((guard.temp / "decision.json").read_text(encoding="utf-8"))["reason"]
    assert reason == ("unconfirmed_retry_fail_closed:missing_retry_exit_code" if not retry_exit_code
                      else "culprit_not_isolated:several_candidate_commits" if len(run["earlier"]) > 1
                      else "culprit_not_isolated:commit_changes_only_other_tests")

    assert [line.split(" --")[0] for line in guard.created] == ["issue create"] and set(guard.branches) == {"main"}
    assert ci_lkgr_revert.named_failed_tests(guard.body) == (run["failed"],)
    green, *candidates = run["earlier"]
    listed = re.findall(r"^- [0-9a-f]{40} `(.+)`: (.+)$", guard.body, re.MULTILINE)
    assert listed == [("offending commit", "`main` run failed"),
                      *((subject, "`main` run failed" if result == "failure" else f"`main` run {result}")
                        for subject, result in reversed(candidates))]
    green_sha = next(sha for sha in guard.conclusions if _git(guard.repo, "show", "-s", "--format=%s", sha) == green[0])
    assert f"Last green `main` run: {green_sha}" in guard.body


@pytest.mark.parametrize(
    "earlier,env,reason",
    [
        ((("one", None),), {}, "several_candidate_commits"),  # Its run is still going
        ((("one", "cancelled"),), {}, "several_candidate_commits"),
        ((("one", "failure"),), {}, "several_candidate_commits"),
        ((), {"API_ANSWER": "[]"}, "no_green_main_run_found"),
        ((), {"API_FAILS": "yes"}, "main_history_unavailable"),
        ((), {"API_ANSWER": '{"message": "rate limit"}'}, "main_history_unavailable"),
    ],
)
def test_guard_reverts_nothing_unless_one_commit_can_be_the_cause(tmp_path: Path, earlier, env, reason):
    guard = GuardRun(tmp_path, "apps/sample.py", earlier)
    guard.shard("tests-1", "tests/test_a.py::test_x")
    assert guard.finish("1", **env) == (0, "open_rollforward_issue"), guard.log
    decision = json.loads((guard.temp / "decision.json").read_text(encoding="utf-8"))
    assert decision["reason"] == f"culprit_not_isolated:{reason}"
    assert guard.sha in guard.body.partition("### Candidate commits")[2] and set(guard.branches) == {"main"}


def test_guard_reverts_nothing_when_current_main_cannot_be_fetched(tmp_path: Path):
    guard = GuardRun(tmp_path, "apps/sample.py")
    guard.shard("tests-1", "tests/test_a.py::test_x")
    _git(guard.repo, "update-ref", "refs/remotes/origin/main", guard.sha)  # As the checkout leaves it
    _git(guard.repo, "remote", "set-url", "origin", str(tmp_path / "missing"))
    assert guard.finish("1") == (0, "open_rollforward_issue"), guard.log
    assert "could not be verified" in guard.body and f"- {guard.sha} `offending commit`" in guard.body
    assert [line.split(" --")[0] for line in guard.created] == ["issue create"] and set(guard.branches) == {"main"}


@pytest.mark.parametrize("fails", ["rev-list", "merge-base", "main moved off the commit"])
def test_a_single_candidate_is_not_reverted_when_git_history_cannot_be_verified(tmp_path: Path, monkeypatch, fails):
    repo, green = _init_synthetic_repo(tmp_path)
    (repo / "apps/sample.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "commit", "-am", "the failed one")
    sha, runs = _git(repo, "rev-parse", "HEAD"), _runs(**{green: "success"})
    ref = green if fails.startswith("main") else "main"

    def decide(main_ref: str) -> ci_lkgr_revert.RedMainDecision:
        return ci_lkgr_revert.decide_red_main_action(
            commit_sha=sha, failed_nodeids=["tests/test_a.py::test_x"], retry_exit_code=1, cwd=repo,
            history=ci_lkgr_revert.read_main_history(sha, runs, cwd=repo, main_ref=main_ref))

    assert decide("main").action == "open_revert_pr"  # Checked, and no newer commits
    real = subprocess.run

    def run(command, **options):
        if command[1] == fails:
            command = ["git", fails, "--synthetic-bad-option"]
        return real(command, **options)

    monkeypatch.setattr(ci_lkgr_revert.subprocess, "run", run)
    decision = decide(ref)
    assert (decision.action, decision.reason) == (
        "open_rollforward_issue", "culprit_not_isolated:main_history_unavailable")
    assert decision.branch is None and "git history or the runs of `main` could not be verified" in str(decision.body)
    assert f"- {sha} `the failed one`" in str(decision.body) and f"Last green `main` run: {green}" in str(decision.body)


@pytest.mark.parametrize(
    "files,action",
    [
        ({"tests/test_browser_some_feature.py": "from .test_browser import sign_in\n"}, "open_revert_pr"),
        ({"tests/test_browser_some_feature.py": "def test_x():\n    from tests import test_browser\n"}, "open_revert_pr"),
        # Through another module, and through conftest.py, which every test loads.
        ({"tests/test_browser_some_feature.py": "import tests.helpers\n",
          "tests/helpers.py": "from tests.test_browser import (\n    sign_in,\n)\n"}, "open_revert_pr"),
        ({"tests/test_browser_some_feature.py": "", "tests/conftest.py": "import tests.test_browser\n"}, "open_revert_pr"),
        ({"tests/test_browser_some_feature.py": "import json\n"}, "open_rollforward_issue"),
        # The imports cannot be read, so nothing is known.
        ({"tests/test_browser_some_feature.py": "from .test_browser import (\n"}, "open_rollforward_issue"),
        ({}, "open_rollforward_issue"),
    ],
)
def test_a_shared_test_module_can_be_the_cause_of_the_tests_that_import_it(tmp_path: Path, files, action):
    guard = GuardRun(tmp_path, "tests/test_browser.py", files=files)
    guard.shard("browser-1", "tests/test_browser_some_feature.py::test_x")
    assert guard.finish("1", TESTS_RESULT="success", BROWSER_RESULT="failure") == (0, action), guard.log


@pytest.mark.parametrize(
    "limits,archive,message",
    [
        ({}, None, None),  # The same commit is reverted when its imports can be read
        ({}, "printf 'not a tar archive'", "could not be read"),
        ({}, "git archive --format=tar HEAD -- tests | head -c 700", "could not be read"),  # Cut off inside a file
        ({}, "exit 3", "exit 3"),
        ({"TEST_ARCHIVE_SECONDS": 0.2}, "exec sleep 30", "took too long"),
        ({"MAX_TEST_ARCHIVE_BYTES": 1000}, None, "larger than 1000 bytes"),
        ({"MAX_TEST_ARCHIVE_BYTES": 1000}, "exec cat /dev/zero", "larger than 1000 bytes"),
        ({"MAX_TEST_FILE_BYTES": 10}, None, "larger than 10 bytes"),
        ({"MAX_TEST_FILES_READ": 2}, None, "more than 2 test files"),
    ],
)
def test_unreadable_or_oversized_test_files_end_in_an_alert(tmp_path: Path, monkeypatch, limits, archive, message):
    repo, _ = _init_synthetic_repo(tmp_path)
    (repo / "tests").mkdir()
    for name, text in (("test_a", "import tests.helpers\n"), ("helpers", "import tests.test_shared\n"), ("test_shared", "")):
        (repo / f"tests/{name}.py").write_text(text, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "test files")
    green = _git(repo, "rev-parse", "HEAD")
    (repo / "tests/test_shared.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "commit", "-am", "the failed one")
    sha = _git(repo, "rev-parse", "HEAD")
    for name, value in limits.items():
        monkeypatch.setattr(ci_lkgr_revert, name, value)
    real = subprocess.Popen

    def popen(command, **options):
        return real(["bash", "-c", archive] if archive and command[1] == "archive" else command, **options)

    monkeypatch.setattr(ci_lkgr_revert.subprocess, "Popen", popen)
    decision = ci_lkgr_revert.decide_red_main_action(
        commit_sha=sha, failed_nodeids=["tests/test_a.py::test_x"], retry_exit_code=1, cwd=repo,
        history=ci_lkgr_revert.read_main_history(sha, _runs(**{green: "success"}), cwd=repo, main_ref="main"))
    if message is None:
        assert decision.action == "open_revert_pr"
        return
    assert (decision.action, decision.reason) == (
        "open_rollforward_issue", "culprit_not_isolated:test_imports_unavailable")
    assert decision.branch is None and message in str(decision.body)


@pytest.mark.parametrize("error", [EOFError, SyntaxError])
@pytest.mark.parametrize("fails", ["open", "extractfile"])
def test_any_error_while_unpacking_test_files_ends_in_an_alert(tmp_path: Path, monkeypatch, error, fails):
    repo, _ = _init_synthetic_repo(tmp_path)
    (repo / "tests").mkdir()
    (repo / "tests/test_a.py").write_text("import tests.test_shared\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "test files")
    green = _git(repo, "rev-parse", "HEAD")
    (repo / "tests/test_shared.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "the failed one")
    sha = _git(repo, "rev-parse", "HEAD")

    def broken(*_args, **_options):
        raise error("synthetic")

    monkeypatch.setattr(*((ci_lkgr_revert.tarfile, fails) if fails == "open" else (ci_lkgr_revert.tarfile.TarFile, fails)), broken)
    decision = ci_lkgr_revert.decide_red_main_action(
        commit_sha=sha, failed_nodeids=["tests/test_a.py::test_x"], retry_exit_code=1, cwd=repo,
        history=ci_lkgr_revert.read_main_history(sha, _runs(**{green: "success"}), cwd=repo, main_ref="main"))
    assert (decision.action, decision.reason, decision.branch) == (
        "open_rollforward_issue", "culprit_not_isolated:test_imports_unavailable", None)
    assert f"{error.__name__}: synthetic" in str(decision.body)


def test_a_commit_that_changes_the_failed_test_can_be_reverted(tmp_path: Path):
    guard = GuardRun(tmp_path, "tests/test_a.py")
    guard.shard("tests-1", "tests/test_a.py::test_x")
    assert guard.finish("1") == (0, "open_revert_pr"), guard.log


def test_candidate_list_is_bounded_names_missing_runs_and_quotes_subjects_safely(tmp_path: Path):
    repo, green = _init_synthetic_repo(tmp_path)
    for number in range(60):
        _git(repo, "commit", "--allow-empty", "-m", f"merge {number}")
    _git(repo, "commit", "--allow-empty", "-m", f"`@synthetic` {ci_lkgr_revert.rollforward_issue_marker(SHA_B)}")
    _git(repo, "commit", "--allow-empty", "-m", "the failed one")
    sha = _git(repo, "rev-parse", "HEAD")
    history = ci_lkgr_revert.read_main_history(sha, _runs(**{green: "success"}), cwd=repo)
    assert (history.last_green_sha, len(history.candidates)) == (green, 62)
    decision = ci_lkgr_revert.decide_red_main_action(
        commit_sha=sha, failed_nodeids=[], retry_exit_code=None, cwd=repo, history=history)
    assert decision.body is not None and decision.action == "open_rollforward_issue"
    assert decision.body.count("no `main` run") == 49 and "- and 12 older commits" in decision.body
    assert "`'@synthetic' <!- - shiftez-rollforward" in decision.body
    assert ci_lkgr_revert.ROLLFORWARD_MARKER_RE.findall(decision.body) == [sha]


def test_guard_opens_nothing_when_the_failed_tests_pass_on_current_main(tmp_path: Path):
    guard = GuardRun(tmp_path, "apps/sample.py")
    guard.shard("tests-1", "tests/test_a.py::test_x")
    current = guard.main_moves_on(None)
    assert guard.finish("1", on_main="0") == (0, "noop_passes_on_main"), guard.log
    assert guard.checked_on == current and _git(guard.temp / "current-main", "rev-parse", "HEAD") == current
    assert guard.created == [] and set(guard.branches) == {"main"}
    assert "nothing opened" in guard.summary and "- `tests/test_a.py::test_x`" in guard.summary
    assert f"The failed tests pass on current `main` (`{current}`)." in guard.summary


@pytest.mark.parametrize("on_main", ["1", "124", "4", "5", ""])  # Failed, timed out, gone from main, or not run at all
@pytest.mark.parametrize("earlier,action", [((), "open_revert_pr"), ((("one", "cancelled"),), "open_rollforward_issue")])
def test_guard_decides_as_usual_unless_the_failed_tests_pass_on_current_main(tmp_path: Path, on_main, earlier, action):
    guard = GuardRun(tmp_path, "apps/sample.py", earlier)
    guard.shard("tests-1", "tests/test_a.py::test_x")
    guard.main_moves_on("cancelled")
    assert guard.finish("1", on_main=on_main) == (0, action), guard.log
    assert guard.checked_on and len(guard.created) == 1


@pytest.mark.parametrize("nodeids", [("tests/test_a.py::test_x",), ()])
def test_guard_opens_nothing_when_a_newer_main_run_is_green(tmp_path: Path, nodeids):
    guard = GuardRun(tmp_path, "apps/sample.py")
    guard.shard("tests-1", *nodeids)
    current = guard.main_moves_on("success")
    assert guard.finish("") == (0, "noop_passes_on_main"), guard.log
    assert guard.created == [] and f"green, on `{current}`: https://example.test/runs/{current[:9]}" in guard.summary


def test_guard_checks_current_main_only_when_it_moved_and_the_retry_failed(tmp_path: Path):
    guard = GuardRun(tmp_path, "apps/sample.py")
    assert guard.step("Fetch current main", RETRY_EXIT_CODE="1") == (0, {})  # The retry already ran on current main
    current = guard.main_moves_on(None)
    for code in ("", "0"):
        assert guard.step("Fetch current main", RETRY_EXIT_CODE=code) == (0, {})
    assert guard.step("Fetch current main", RETRY_EXIT_CODE="1") == (0, {"sha": current})
    _git(guard.repo, "remote", "set-url", "origin", str(tmp_path / "missing"))
    assert guard.step("Fetch current main", RETRY_EXIT_CODE="1") == (0, {}) and "::warning::" in guard.log
    assert _git(guard.repo, "for-each-ref", "refs/remotes/origin/main") == ""


def test_guard_checks_current_main_within_the_jobs_time_and_without_the_write_token():
    job = _workflow("ci.yml")["jobs"]["red-main-guard"]
    steps = {step["name"]: step for step in job["steps"] if "name" in step}
    checks = [step for step in job["steps"] if step.get("if") == "steps.current.outputs.sha != ''"]
    assert [step["name"] for step in checks] == [
        "Install current main's Python dependencies", "Build current main's web assets", "Run the failed tests on current main"]
    assert all(step["working-directory"] == "${{ runner.temp }}/current-main" for step in checks)
    assert not [step for step in checks if "GH_TOKEN" in step.get("env", {})]
    limits = [int(re.search(r"timeout (?:--kill-after=15 )?(\d+) python", steps[name]["run"])[1])
              for name in ("Retry the failed tests once", "Run the failed tests on current main")]
    installs = steps["Install Chromium"]["timeout-minutes"] + sum(step.get("timeout-minutes", 0) for step in checks)
    assert sum(limits) / 60 + installs <= job["timeout-minutes"] - 5  # Leaves time for the setup and the alert


def _alert(number: int, sha: str, *nodeids: str, **changes: object) -> dict[str, object]:
    decision = ci_lkgr_revert.decide_red_main_action(
        commit_sha=sha, failed_nodeids=nodeids, retry_exit_code=None, changed_files=["apps/sample.py"],
        allow_offline_changed_files=True)
    return {"number": number, "title": decision.title, "body": decision.body,
            "url": f"https://example.test/issues/{number}", **changes}


def test_a_rerun_that_fails_in_other_tests_adds_them_to_the_open_alert(tmp_path: Path):
    guard = GuardRun(tmp_path, "apps/sample.py")
    guard.shard("tests-1", "tests/test_a.py::test_x")
    # The alert named no test, so the next green run would have closed it.
    assert guard.finish("", OPEN_ISSUES=json.dumps([_alert(8, guard.sha)])) == (0, "update_rollforward_issue"), guard.log
    assert ci_lkgr_revert.named_failed_tests(guard.body) == ("tests/test_a.py::test_x",)
    log = (guard.temp / "gh.log").read_text(encoding="utf-8")
    assert "issue edit https://example.test/issues/8 " in log and guard.created == []
    for known in (("tests/test_a.py::test_x", "tests/test_b.py::test_y"), ("tests/test_a.py::test_x",)):
        assert guard.finish("", OPEN_ISSUES=json.dumps([_alert(8, guard.sha, *known)])) == (0, "noop_duplicate_issue")
    assert guard.finish("", OPEN_ISSUES=json.dumps([_alert(8, guard.sha, "tests/test_b.py::test_y")]))[1] == (
        "update_rollforward_issue")
    assert ci_lkgr_revert.named_failed_tests(guard.body) == ("tests/test_b.py::test_y", "tests/test_a.py::test_x")


def _clean_up(guard: GuardRun, issues: list[dict[str, object]], **env: str) -> subprocess.CompletedProcess[str]:
    """Run the cleanup job's script for a green run on the guard's commit."""
    job = _workflow("ci.yml")["jobs"]["red-main-cleanup"]
    return _run_step(job, "Close alerts that name no failed test", guard.repo, **{
        **guard.env, "API_ANSWER": "\n".join(json.dumps(issue) for issue in issues), **env})


def _closed(guard: GuardRun) -> list[str]:
    log = (guard.temp / "gh.log").read_text(encoding="utf-8").splitlines()
    return [line.split()[2] for line in log if line.startswith("issue close ")]


def test_a_green_main_closes_only_its_older_alerts_without_a_failed_test(tmp_path: Path):
    guard = GuardRun(tmp_path, "apps/sample.py", (("lost runner", "failure"),))
    older = _git(guard.repo, "rev-parse", "HEAD~1")
    later = guard.main_moves_on("failure")
    unnamed = _alert(1, older)
    result = _clean_up(guard, [
        unnamed,
        _alert(2, guard.sha),  # A re-run of the same commit went green
        _alert(3, older, "tests/test_a.py::test_x"),
        _alert(4, later),
        _alert(5, SHA_C),  # Not on this branch
        {"number": 4298, "title": "Scheduled quality tests are failing", "body": "<!-- ci-quality-alert -->"},
        {"number": 6, "title": "A question about an alert", "body": unnamed["body"]},
        {"number": 7, "title": unnamed["title"], "body": "No marker"},
        {"number": 8, "title": unnamed["title"], "body": None},
        _alert(9, older, body=str(unnamed["body"]).replace("- _(no individual", "- Seen: test_x. _(no individual")),
        _alert(10, older, body=str(unnamed["body"]).replace("\n", "\r\n")),  # As GitHub returns an edited text
    ])
    assert result.returncode == 0, result.stderr
    assert _closed(guard) == ["1", "2", "3", "10"]
    log = (guard.temp / "gh.log").read_text(encoding="utf-8")
    assert f"--comment `main` is green at {guard.sha}: https://example.test/synthetic/repo/actions/runs/7" in log
    assert "creator=github-actions%5Bbot%5D" in log and "#10" in guard.summary


def test_green_full_suite_closes_named_rollforward_alert_but_keeps_migration_alert(tmp_path: Path):
    guard = GuardRun(tmp_path, "apps/sample.py", (("migration", "failure"),))
    older = _git(guard.repo, "rev-parse", "HEAD~1")
    named = _alert(11, older, "tests/test_a.py::test_x", "tests/test_b.py::test_y")
    migration = _alert(12, older, body="<!-- shiftez-rollforward:%s -->\n### Protected migration files touched\n- `migrations/versions/0001.py`\n\n### Confirmed failed tests\n- _(no individual test names were recorded)_" % older)
    blocked = _alert(13, older, "tests/test_a.py::test_x", body="<!-- shiftez-rollforward:%s -->\n### Why automated revert is blocked\n- Failing closed under Hard Product Invariant #3.\n\n### Confirmed failed tests\n- `tests/test_a.py::test_x`" % older)
    result = _clean_up(guard, [named, migration, blocked])
    assert result.returncode == 0
    assert _closed(guard) == ["11"]


def test_the_cleanup_never_fails_a_green_main(tmp_path: Path):
    guard = GuardRun(tmp_path, "apps/sample.py")
    result = _clean_up(guard, [], API_FAILS="yes")
    assert result.returncode == 0 and "::warning::" in result.stdout and _closed(guard) == []
    assert _clean_up(guard, []).returncode == 0 and _closed(guard) == []
    result = _clean_up(guard, [_alert(1, guard.sha), _alert(2, guard.sha)], CLOSE_FAILS="1")
    assert result.returncode == 0 and "alert #1" in result.stdout and _closed(guard) == ["1", "2"]

    jobs = _workflow("ci.yml")["jobs"]
    job = jobs["red-main-cleanup"]
    assert job["continue-on-error"] is True and job["needs"] == ["ci-gate"]
    assert job["if"] == ("github.event_name == 'push' && github.ref == 'refs/heads/main' "
                         "&& needs.ci-gate.result == 'success'")
    assert job["permissions"] == {"contents": "read", "issues": "write"}
    assert not [name for name, other in jobs.items() if "red-main-cleanup" in other.get("needs", [])]


# ---------------------------------------------------------------------------
# The release call, the browser cache and the speed budgets in ci.yml and release.yml
# ---------------------------------------------------------------------------


def _workflow(name: str) -> dict:
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))


def _real_seconds() -> int:
    return int(datetime.now(timezone.utc).timestamp())  # real clock: the workflow scripts compare with the machine's


def _run_step(job: dict, name: str, cwd: Path, **env: str) -> subprocess.CompletedProcess[str]:
    script = next(step["run"] for step in job["steps"] if step.get("name") == name)
    return subprocess.run(["bash", "-e", "-c", script], cwd=cwd, env={**os.environ, **env},
                          capture_output=True, text=True, check=False)


def test_ci_releases_after_the_ci_lock_is_released():
    ci, trigger, release = _workflow("ci.yml"), _workflow("release-trigger.yml"), _workflow("release.yml")
    assert not [name for name in ci["jobs"] if name == "release"]
    job = trigger["jobs"]["release"]
    assert job["uses"] == "./.github/workflows/release.yml"
    assert job["with"] == {"ci_run_id": "${{ github.event.workflow_run.id }}",
                            "ci_head_sha": "${{ github.event.workflow_run.head_sha }}",
                            "ci_branch": "${{ github.event.workflow_run.head_branch }}"}
    assert job["secrets"] == "inherit"
    assert "workflow_run.conclusion == 'success'" in job["if"]
    assert ci["permissions"] == release["permissions"] == trigger["permissions"] == {"contents": "read"}
    writers = {name for name, other in ci["jobs"].items() if "write" in other.get("permissions", {}).values()}
    assert writers == {"red-main-guard", "red-main-cleanup", "quality-report"}



def test_a_hotfix_push_is_built_and_attested_but_only_main_moves_the_lkgr():
    jobs = _workflow("release.yml")["jobs"]
    either = "(inputs.ci_branch == 'main' || startsWith(inputs.ci_branch, 'release/'))"
    for name in ("plan-release", "build-and-publish"):
        assert either in jobs[name]["if"] and "inputs.ci_head_sha" in jobs[name]["if"], name
    assert "inputs.ci_branch == 'main' &&" in jobs["record-lkgr"]["if"]
    assert "release/" not in jobs["record-lkgr"]["if"]
    # The scan and both attestations run for every build, whatever its branch.
    build = {step.get("name"): step for step in jobs["build-and-publish"]["steps"]}
    for name in ("Scan image with Trivy", "Generate SPDX SBOM with Trivy", "Attest build provenance", "Attest SBOM"):
        assert "if" not in build[name] and "continue-on-error" not in build[name], name


def test_private_deploy_target_and_token_are_read_only_from_secrets():
    text = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    jobs = _workflow("release.yml")["jobs"]
    private = {"PRIVATE_DEPLOY_REPO", "PRIVATE_DEPLOY_DISPATCH_TOKEN"}
    for name in private:
        assert not re.search(rf"vars\s*(\.\s*{name}\b|\[\s*'{name}')", text), name
        assert text.count(f"secrets.{name}") == 1, name
    read = {name: value for step in jobs["dispatch-deploy"]["steps"] for name, value in step["env"].items() if name in private}
    assert read == {name: f"${{{{ secrets.{name} }}}}" for name in private}
    # GitHub rejects the workflow when an `if:` reads secrets.
    assert not [item for job in jobs.values() for item in (job, *job["steps"]) if "secrets." in item.get("if", "")]


def test_release_jobs_use_free_runners_pinned_actions_and_no_inline_expressions():
    assert sorted(path.name for path in (ROOT / ".github/workflows").iterdir()) == [
        "ci.yml", "dependency-review.yml", "release-trigger.yml", "release.yml", "review-gate.yml"]
    for name in ("ci.yml", "dependency-review.yml", "release-trigger.yml", "release.yml", "review-gate.yml"):
        workflow = _workflow(name)
        assert workflow["permissions"] == {"contents": "read"}, name
        for job_name, job in workflow["jobs"].items():
            if job.get("uses") == "./.github/workflows/release.yml":
                continue
            assert job["runs-on"] == "ubuntu-24.04", job_name
            for step in job["steps"]:
                assert "${{" not in step.get("run", ""), (job_name, step.get("name"))
                if "uses" in step:
                    assert re.fullmatch(r"(actions|docker)/[\w./-]+@[0-9a-f]{40}", step["uses"]), step["uses"]


@pytest.mark.parametrize(
    "missing,matched,has_debs,downloads,runs_dpkg,save_cache",
    [
        # Clean v3 cache hit: skips dpkg and playwright install, does not re-save.
        (None, "synthetic-key", False, False, False, False),
        # Stale v1/v2 cache hit with unneeded .deb bloat: skips dpkg, drops .debs, re-saves clean v3 once.
        (None, "synthetic-key", True, False, False, True),
        # Cache miss with cached .debs: runs dpkg then downloads Chromium.
        (None, "", True, True, True, True),
        ("chromium-1255/chrome-linux64/chrome", "synthetic-key", True, True, True, True),
        ("chromium-1255/INSTALLATION_COMPLETE", "synthetic-key", True, True, True, True),
        ("chromium_headless_shell-1255/chrome-headless-shell-linux64/chrome-headless-shell", "synthetic-key", True, True, True, True),
        ("ffmpeg-1013/ffmpeg-linux", "synthetic-key", True, True, True, True),
    ],
)
def test_a_complete_cached_browser_is_not_downloaded_again(
    tmp_path: Path, missing, matched, has_debs, downloads, runs_dpkg, save_cache
):
    job = _workflow("ci.yml")["jobs"]["browser"]
    cache = next(step for step in job["steps"] if step.get("id") == "chromium_cache")
    assert "~/.cache/ms-playwright" in cache["with"]["path"]
    install = next(step for step in job["steps"] if step.get("name") == "Install Chromium")
    assert install["env"] == {"CHROMIUM_CACHE_MATCHED_KEY": "${{ steps.chromium_cache.outputs.cache-matched-key }}"}
    browsers, tools, log = tmp_path / ".cache/ms-playwright", tmp_path / "bin", tmp_path / "log"
    output = tmp_path / "output"
    for name in ("chromium-1255/chrome-linux64/chrome", "chromium-1255/INSTALLATION_COMPLETE",
                 "chromium_headless_shell-1255/chrome-headless-shell-linux64/chrome-headless-shell",
                 "chromium_headless_shell-1255/INSTALLATION_COMPLETE",
                 "ffmpeg-1013/ffmpeg-linux", "ffmpeg-1013/INSTALLATION_COMPLETE"):
        if name != missing:
            (browsers / name).parent.mkdir(parents=True, exist_ok=True)
            (browsers / name).touch(mode=0o755)
    debs = tmp_path / ".cache/playwright-debs"
    if has_debs:
        debs.mkdir()
        (debs / "synthetic.deb").touch()
    tools.mkdir()
    for name in ("sudo", "python", "ldd"):
        body = 'echo "linux-vdso.so.1 =>  (0x00007fff00000000)"\n' if name == "ldd" else f'echo "{name} $*" >> "{log}"\n'
        (tools / name).write_text(f'#!/bin/bash\n{body}', encoding="utf-8")
        (tools / name).chmod(0o755)
    result = _run_step(job, "Install Chromium", tmp_path, HOME=str(tmp_path), CHROMIUM_CACHE_MATCHED_KEY=matched,
                       GITHUB_OUTPUT=str(output), PATH=f"{tools}{os.pathsep}{os.environ['PATH']}")
    assert result.returncode == 0, result.stderr
    ran = log.read_text(encoding="utf-8").splitlines()
    assert ran[0] == "sudo tee /etc/apt/apt.conf.d/99ci-timeouts"
    if runs_dpkg:
        assert ran[1].startswith("sudo dpkg -i --auto-deconfigure --refuse-downgrade --skip-same-version ")
        assert ran[2:] == (["python -m playwright install chromium"] if downloads else [])
    else:
        assert ran[1:] == []
        assert not list(debs.glob("*.deb"))
    assert ("Chromium is already in the cache, so nothing is downloaded" in result.stdout) == (not downloads)
    assert output.read_text(encoding="utf-8") == f"save_cache={str(save_cache).lower()}\n"


def test_chromium_installs_cached_debs_when_ldd_reports_missing_library(tmp_path: Path):
    job = _workflow("ci.yml")["jobs"]["browser"]
    browsers, tools, log = tmp_path / ".cache/ms-playwright", tmp_path / "bin", tmp_path / "log"
    output, installed = tmp_path / "output", tmp_path / "dpkg-installed"
    for name in ("chromium-1255/chrome-linux64/chrome", "chromium-1255/INSTALLATION_COMPLETE",
                 "chromium_headless_shell-1255/chrome-headless-shell-linux64/chrome-headless-shell",
                 "chromium_headless_shell-1255/INSTALLATION_COMPLETE",
                 "ffmpeg-1013/ffmpeg-linux", "ffmpeg-1013/INSTALLATION_COMPLETE"):
        (browsers / name).parent.mkdir(parents=True, exist_ok=True)
        (browsers / name).touch(mode=0o755)
    debs = tmp_path / ".cache/playwright-debs"
    debs.mkdir()
    (debs / "libmissing_1_amd64.deb").touch()
    tools.mkdir()
    (tools / "sudo").write_text(
        f'#!/bin/bash\necho "sudo $*" >> "{log}"\n[[ "$1 $2" == "dpkg -i" ]] && touch "{installed}"\nexit 0\n',
        encoding="utf-8",
    )
    (tools / "ldd").write_text(
        f'#!/bin/bash\nif [[ -f "{installed}" ]]; then echo "ok"; else echo "libmissing.so => not found"; fi\n',
        encoding="utf-8",
    )
    (tools / "python").write_text(f'#!/bin/bash\necho "python $*" >> "{log}"\n', encoding="utf-8")
    for tool in (tools / "sudo", tools / "ldd", tools / "python"):
        tool.chmod(0o755)
    result = _run_step(job, "Install Chromium", tmp_path, HOME=str(tmp_path), CHROMIUM_CACHE_MATCHED_KEY="synthetic-key",
                       GITHUB_OUTPUT=str(output), PATH=f"{tools}{os.pathsep}{os.environ['PATH']}")
    assert result.returncode == 0, result.stderr
    ran = log.read_text(encoding="utf-8").splitlines()
    assert ran[1].startswith("sudo dpkg -i --auto-deconfigure --refuse-downgrade --skip-same-version ")
    assert ran[2:] == []
    assert output.read_text(encoding="utf-8") == "save_cache=false\n"


@pytest.mark.parametrize("job_name,cached,downloads", [("red-main-guard", False, 1), ("browser", True, 3)])
def test_stalled_chromium_downloads_give_up_before_github_stops_them(tmp_path: Path, job_name, cached, downloads):
    """The longest path: each download stalls until its last try. The times are added up, not waited for."""
    job = _workflow("ci.yml")["jobs"][job_name]
    step = next(step for step in job["steps"] if step.get("name") == "Install Chromium")
    limits = {name: value for name, value in step.get("env", {}).items() if "${{" not in value}
    assert all(name in step["run"] for name in limits)
    tools, spent = tmp_path / "bin", tmp_path / "spent"
    tools.mkdir()
    if cached:
        (tmp_path / ".cache/playwright-debs").mkdir(parents=True)
        (tmp_path / ".cache/playwright-debs/one_1_all.deb").touch()
    # A command succeeds on its last try only when a longer path follows it.
    stalls = """grace=${1#*=}; limit=$2; shift 2; echo "$((grace + limit))" >> "$SPENT"
key=$(echo "$*" | tr -c 'a-z\\n' _); tries=$(cat "$SPENT.$key" 2> /dev/null || echo 0); echo $((tries + 1)) > "$SPENT.$key"
[[ -n "$CACHED" && "$*" != *--reinstall* && $tries == 2 ]] || exit 124"""
    for name, body in {"sudo": '[[ "$1 $2" != "dpkg -i" ]]', "timeout": stalls, "sleep": 'echo "$1" >> "$SPENT"',
                       "python": "", "cp": ""}.items():
        (tools / name).write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        (tools / name).chmod(0o755)
    result = _run_step(job, "Install Chromium", tmp_path, HOME=str(tmp_path), SPENT=str(spent), CACHED="yes" if cached else "",
                       GITHUB_OUTPUT=str(tmp_path / "output"), PATH=f"{tools}{os.pathsep}{os.environ['PATH']}", **limits)
    assert result.returncode == (0 if cached else 1), result.stderr
    assert len(list(tmp_path.glob("spent.*"))) == downloads
    # A minute or more is left for package repairs, and on a shard five for the steps before this one.
    room = 300 if cached else 60
    assert sum(map(int, spent.read_text().split())) + room <= 60 * step.get("timeout-minutes", job["timeout-minutes"])


def test_only_the_stalled_try_is_stopped_never_another_apt_get(tmp_path: Path):
    """Real processes: an apt-get that outlives its try is killed, and one started by anything else keeps running."""
    job = _workflow("ci.yml")["jobs"]["browser"]
    tools, survivor = tmp_path / "bin", tmp_path / "survivor"
    tools.mkdir()
    shutil.copy(shutil.which("sleep"), tools / "apt-get")
    for name, body in {
        "sudo": 'case "$1" in pkill) exec "$@";; esac',
        "sleep": "",
        # Like sudo's child, it is not ended by the time limit, only its parent is.
        "python": f"trap '' TERM\n'{tools}/apt-get' 60 > /dev/null 2>&1 &\necho $! > '{survivor}'\ntrap - TERM\nwait",
    }.items():
        (tools / name).write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        (tools / name).chmod(0o755)
    unrelated = subprocess.Popen([str(tools / "apt-get"), "60"])
    try:
        result = _run_step(job, "Install Chromium", tmp_path, HOME=str(tmp_path), GITHUB_OUTPUT=str(tmp_path / "output"),
                           CHROMIUM_ATTEMPT_SECONDS="1", CHROMIUM_MAX_ATTEMPTS="1",
                           PATH=f"{tools}{os.pathsep}{os.environ['PATH']}")
        assert result.returncode == 1 and "Try 1 of 1 failed" in result.stdout, result.stderr
        # pkill only sends the signal. The descriptor becomes readable when the process has ended, waited for or not.
        try:
            stopped = os.pidfd_open(int(survivor.read_text()))
        except ProcessLookupError:
            pass  # It has ended already.
        else:
            try:
                assert select.select([stopped], [], [], 20)[0], "The stalled apt-get still runs"  # It would run for 60 s.
            finally:
                os.close(stopped)
        assert unrelated.poll() is None
    finally:
        unrelated.kill()
        unrelated.wait()


def _gate_report(tmp_path: Path, jobs: list[dict] | None, event: str, attempt: str = "1") -> str:
    """Run the gate's report against the job times GitHub would return."""
    tools, summary = tmp_path / "bin", tmp_path / "summary.md"
    tools.mkdir()
    (tmp_path / "answer").write_text("\n".join(map(json.dumps, jobs or [])), encoding="utf-8")
    (tools / "gh").write_text(f'#!/bin/sh\n{"exit 1" if jobs is None else f"cat {tmp_path}/answer"}\n', encoding="utf-8")
    (tools / "gh").chmod(0o755)
    result = _run_step(_workflow("ci.yml")["jobs"]["ci-gate"], "Report speed and skew budgets", tmp_path,
                       PATH=f"{tools}{os.pathsep}{os.environ['PATH']}", RUNNER_TEMP=str(tmp_path), EVENT_NAME=event,
                       GITHUB_STEP_SUMMARY=str(summary), GITHUB_REPOSITORY="synthetic/repo", GITHUB_RUN_ID="7",
                       GITHUB_RUN_ATTEMPT=attempt)
    assert result.returncode == 0, result.stderr
    return summary.read_text(encoding="utf-8")


def _job_times(started_ago: int, **seconds: int) -> list[dict]:
    begin = _real_seconds() - started_ago
    stamp = lambda offset: datetime.fromtimestamp(begin + offset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    done = [{"name": name.replace("_", " "), "created_at": stamp(0), "started_at": stamp(0), "completed_at": stamp(length),
             "conclusion": "success"} for name, length in seconds.items()]
    waiting = {"name": "ci-gate", "created_at": stamp(1), "started_at": stamp(1), "completed_at": None, "conclusion": None}
    return [*done, waiting]


def test_the_gate_names_the_straggler_when_a_budget_is_missed(tmp_path: Path):
    shards = {"Browser tests (1/3)": 60, "Browser tests (2/3)": 60, "Browser tests (3/3)": 180,
              "Full suite (1/2)": 100, "Full suite (2/2)": 110}
    summary = _gate_report(tmp_path, _job_times(1000, Plan=10, **shards), "push")
    lines = {line.split(" | ")[0].strip("| "): line for line in summary.splitlines() if line.startswith("| ")}
    assert "<= 360s | **over target**: slowest job Browser tests (3/3), 180s" in lines["Full run"]
    assert "| 1.8x | <= 1.35x | **over target**: straggler Browser tests (3/3), 180s against an average of 100s |" in (
        lines["Browser tests shard skew (max/avg)"])
    assert lines["Full suite shard skew (max/avg)"].endswith("| 1.05x | <= 1.35x | within target |")


def test_the_gate_reports_a_pull_request_against_its_own_target(tmp_path: Path):
    summary = _gate_report(tmp_path, _job_times(60, **{"Core & changed tests (1/1)": 40}), "pull_request")
    assert "| Pull request run |" in summary and "<= 120s | within target |" in summary
    assert "skew (max/avg)" not in summary  # One shard has nothing to compare with


def test_the_gate_passes_without_job_times(tmp_path: Path):
    assert "did not return the job times" in _gate_report(tmp_path, None, "push")
    step = _workflow("ci.yml")["jobs"]["ci-gate"]["steps"][1]
    assert step["continue-on-error"] is True and step["timeout-minutes"] == 1


def test_the_gate_reports_nothing_for_an_empty_job_list(tmp_path: Path):
    assert _gate_report(tmp_path, [], "push") == ""


def test_a_rerun_reports_no_total_time(tmp_path: Path):
    summary = _gate_report(tmp_path, _job_times(9000, Plan=10), "push", attempt="2")
    assert "Full run" not in summary


def test_the_history_job_names_the_slowest_test_of_a_straggler(tmp_path: Path):
    records = tmp_path / "records"
    records.mkdir()
    rows = {
        "tests-1-10": [("time", "tests/test_a.py", "test_x", 10.0, "", False, True)],
        "tests-2-10": [("time", "tests/test_b.py", "test_y", 5.0, "", False, True),
                       ("time", "tests/test_b.py", "test_y", 20.0, "", False, False),
                       ("time", "tests/test_b.py", "test_z", 5.0, "", False, True)],
        "tests-2-11": [("use", "tests/test_b.py", "apps/app.py")],
        "browser-1-10": [("time", "tests/test_browser_a.py", "test_x", 9.0, "", False, True)],
    }
    for name, lines in rows.items():
        (records / f"{name}.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines) + '["ti', encoding="utf-8")
    summary = ci_test_history.skew_summary(records)
    assert ("| tests | 2 | 1.50x | <= 1.35x | **over target**: straggler tests-2, 30s; "
            "its slowest test is `tests/test_b.py::test_y`, 25s |") in summary
    assert "| browser | 1 | 1.00x | <= 1.35x | within target |" in summary


@pytest.mark.parametrize(
    "ago,attempt,expected",
    [
        (100, "1", "s | <= 480s | within target |"),
        (900, "1", "s | <= 480s | **over target** |"),
        (900, "2", "| n/a | <= 480s | not measured |"),
        (None, "1", "| n/a | <= 480s | not measured |"),
    ],
)
def test_the_release_reports_its_speed_budget(tmp_path: Path, ago, attempt, expected):
    job, summary = _workflow("release.yml")["jobs"]["record-lkgr"], tmp_path / "summary.md"
    step = next(step for step in job["steps"] if step.get("name") == "Report release speed budget")
    assert step["continue-on-error"] is True
    result = _run_step(job, step["name"], tmp_path, STARTED_AT="" if ago is None else str(_real_seconds() - ago),
                       GITHUB_RUN_ATTEMPT=attempt, GITHUB_STEP_SUMMARY=str(summary))
    assert result.returncode == 0, result.stderr
    assert expected in summary.read_text(encoding="utf-8")


@pytest.mark.parametrize("dispatched", ["true", "false"])
@pytest.mark.parametrize(
    "run_id,code",
    [("9001", 0), ("", 1), ("9001x", 1), ("1" * 21, 1), ("9001\n1", 1)],
)
def test_record_lkgr_needs_a_run_id_and_records_whether_a_deploy_was_requested(tmp_path: Path, run_id, code, dispatched):
    repo, sha = _init_synthetic_repo(tmp_path)
    (repo / "scripts").mkdir()
    (repo / "scripts/ci_lkgr_revert.py").write_bytes((ROOT / "scripts/ci_lkgr_revert.py").read_bytes())
    output, digest = tmp_path / "output", f"sha256:{'3' * 64}"
    job = _workflow("release.yml")["jobs"]["record-lkgr"]
    result = _run_step(
        job, "Compute verified LKGR record", repo, GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=str(tmp_path / "summary"),
        CI_CONCLUSION="success", HEAD_BRANCH="main", COMMIT_SHA=sha, GITHUB_SHA=sha, WORKFLOW_RUN_ID=run_id, MODE="build",
        DEPLOYABLE_CHANGED="true", LKGR_PRIOR_VALID="false", PRIOR_SHA="", PRIOR_LKGR_JSON="",
        BUILT_IMAGE_REF=f"ghcr.io/shiftez-ai/shiftez-public@{digest}", BUILT_DIGEST=digest, REUSED_IMAGE_REF="",
        REUSED_DIGEST="", DISPATCHED=dispatched)
    assert result.returncode == code, result.stderr
    if code:
        assert "Invalid WORKFLOW_RUN_ID" in result.stderr
        assert not output.exists()
        return
    outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert outputs["reason"] == "green_main_new_image"
    assert outputs["advanced"] == "true"
    assert outputs["dispatched"] == dispatched
    metadata = json.loads((repo / "lkgr-metadata.json").read_text(encoding="utf-8"))
    assert metadata["dispatched"] is (dispatched == "true")
    # The public record has no claim about a live environment.
    assert not [key for key in metadata if key.endswith("_deployed")]


def test_delivery_guide_covers_the_release_call_and_budgets():
    delivery = (ROOT / "DELIVERY.md").read_text(encoding="utf-8")
    for required in ("workflow_call", "repository_dispatch", "`1800`", "Speed & Skew Budgets", "1.35x", "playwright install"):
        assert required in delivery, required
    assert "workflow_run.head_sha" not in delivery
