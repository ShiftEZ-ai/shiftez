import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml


REPO = Path(__file__).resolve().parents[1]
COMMIT = "a" * 40
OLDER_COMMIT = "b" * 40
RETIRED_COMMIT = "c" * 40
NEWER_COMMIT = "d" * 40
TRUSTED_VERDICT = "Trusted source/node/canary/allowance verdict"
REUSED_REPORTS = "Verify reused merge-group reports"


def analysis(category=None, *, commit=COMMIT, error="", tool="CodeQL", created_at=None, analysis_id=None):
    result = {"tool": {"name": tool}, "commit_sha": commit, "error": error,
              "created_at": created_at, "id": analysis_id}
    if category is not None:
        result["category"] = category
    return result


@pytest.fixture
def default_branch_analyses():
    return [analysis(f"/language:{lang}", commit=OLDER_COMMIT) for lang in ("actions", "javascript-typescript", "python")] + [
        analysis("retired", commit=RETIRED_COMMIT),
    ]


@pytest.fixture
def promote(tmp_path):
    workflow = yaml.load((REPO / ".github/workflows/image.yml").read_text(), Loader=yaml.BaseLoader)
    script = workflow["jobs"]["staging-handoff"]["steps"][-1]["run"]
    sys.path.insert(0, str(REPO / ".github/scripts"))
    import image_promotion
    repository, tag = "owner/repo", "v1.2.3-rc.4"
    ref = f"refs/tags/{tag}"
    env = {
        "GITHUB_REPOSITORY": repository, "GITHUB_SHA": COMMIT,
        "GITHUB_REF_NAME": tag, "GITHUB_REF": ref,
        "GITHUB_WORKFLOW_REF": f"{repository}/.github/workflows/image.yml@{ref}",
        "GITHUB_RUN_ID": "21", "GITHUB_RUN_ATTEMPT": "2", "GITHUB_SERVER_URL": "https://github.com",
        "DEFAULT_BRANCH": "main", "RUNNER_TEMP": str(tmp_path),
    }

    def run(*, event="push", branch="main", ci_commit=COMMIT, verdict="success", reused="skipped",
            analyses=None, alerts=None, default_branch_analyses=None, steps=None, hotfix=False, attempt=3):
        from urllib.parse import quote

        release_tag = image_promotion.HOTFIX_CANDIDATE if hotfix else tag
        release_ref = f"refs/tags/{release_tag}"
        encoded_ref = quote(f"refs/heads/{branch}", safe="")
        workflow_ref = f"{repository}/.github/workflows/image.yml@{release_ref}"
        run_env = {**env, "GITHUB_REF_NAME": release_tag, "GITHUB_REF": release_ref,
                   "GITHUB_WORKFLOW_REF": workflow_ref, "GITHUB_WORKFLOW_SHA": COMMIT,
                   "GITHUB_REF_PROTECTED": "true", "GITHUB_EVENT_NAME": "push"}
        ci = {"id": 51, "event": event, "run_attempt": attempt, "head_sha": ci_commit, "head_branch": branch,
              "path": ".github/workflows/ci.yml",
              "head_repository": {"full_name": repository}, "created_at": "2026-01-01T00:00:00Z",
              "status": "completed", "conclusion": "success"}
        if steps is None:
            steps = [
                {"name": TRUSTED_VERDICT, "conclusion": verdict},
                {"name": REUSED_REPORTS, "conclusion": reused},
            ]
        gate = {"id": 61, "name": "ci-gate", "run_id": 51, "run_attempt": attempt, "head_sha": COMMIT,
                "status": "completed", "conclusion": "success", "steps": steps}
        query = f"actions/workflows/ci.yml/runs?head_sha={COMMIT}"
        if hotfix:
            query += "&event=push"
        responses = {
            f"git/ref/tags/{release_tag}": {"object": {"type": "tag", "sha": OLDER_COMMIT}},
            f"git/tags/{OLDER_COMMIT}": {"tag": release_tag, "message": "", "object": {"type": "commit", "sha": COMMIT}},
            f"{query}&per_page=100": [{"workflow_runs": [ci]}],
            f"actions/runs/51/attempts/{attempt}/jobs?per_page=100": [{"jobs": [gate]}],
            f"code-scanning/alerts?state=open&ref={encoded_ref}&per_page=100": [[]] if alerts is None else alerts,
        }
        analysis_pages = [[analysis()]] if analyses is None else analyses
        for page, rows in enumerate(analysis_pages, 1):
            responses[f"code-scanning/analyses?tool_name=CodeQL&ref={encoded_ref}&per_page=100&page={page}"] = rows
        if default_branch_analyses is not None:
            responses["code-scanning/analyses?tool_name=CodeQL&ref=refs%2Fheads%2Fmain&per_page=100&page=1"] = (
                default_branch_analyses
            )
        asset = tmp_path / "handoff.json"
        release_calls = []
        uploaded = None
        upload = f"https://uploads.github.com/repos/{repository}/releases/71/assets"

        def command(args, **kwargs):
            nonlocal uploaded
            _, tool, endpoint, *options = args
            if tool == "release":
                release_calls.append(args)
                return '{"databaseId": 71}' if endpoint == "view" else ""
            if endpoint == "--method":
                assert options[:2] == ["POST", f"{upload}?name=handoff.json"]
                uploaded = {"id": 81, "name": "handoff.json", "state": "uploaded",
                            "digest": image_promotion.handoff_digest(asset.read_bytes())}
                return json.dumps(uploaded)
            prefix = f"repos/{repository}/"
            assert tool == "api" and endpoint.startswith(prefix)
            path = endpoint.removeprefix(prefix)
            if path == "actions/runs/21/attempts/2/jobs?per_page=100":
                return json.dumps([{"jobs": [{"id": 82, "name": "Publish staging handoff", "head_sha": COMMIT,
                                              "run_id": 21, "run_attempt": 2, "status": "in_progress"}]}])
            if path == "releases/71":
                return json.dumps({"id": 71, "tag_name": release_tag, "draft": not options, "prerelease": True,
                                   "upload_url": upload + "{?name,label}"})
            if path == f"releases/tags/{release_tag}":
                return json.dumps({"id": 71, "tag_name": release_tag, "draft": False, "prerelease": True, "assets": [uploaded]})
            if path == "releases/assets/81":
                return asset.read_bytes()
            if path.startswith("code-scanning/analyses?"):
                assert options == []
            if path.startswith("code-scanning/alerts?"):
                assert options == ["--paginate", "--slurp"]
            response = responses[path]
            if isinstance(response, subprocess.CalledProcessError):
                raise response
            return json.dumps(response)

        def view(args, **kwargs):
            release_calls.append(args)
            return SimpleNamespace(returncode=1, stderr="release not found\n")

        source_ref = image_promotion.HOTFIX_REF if hotfix else "refs/heads/main"
        with (patch.object(image_promotion, "require_release_merge", return_value=OLDER_COMMIT),
              patch.object(image_promotion, "require_release_privacy"),
              patch.object(image_promotion, "require_release_version"),
              patch.object(image_promotion, "require_strict_qualification") as strict,
              patch.object(image_promotion, "readback") as readback,
              patch.object(image_promotion, "manifest_digest", return_value="sha256:" + "c" * 64) as locator,
              patch.object(image_promotion, "verify_source_build", return_value={
                  "workflow_ref": f"{repository}/.github/workflows/image.yml@{source_ref}",
                  "run_id": 31, "run_attempt": 1,
              }),
              patch.object(image_promotion, "promote"), patch.dict(os.environ, run_env, clear=True),
              patch.object(subprocess, "check_output", command), patch.object(subprocess, "run", view)):
            try:
                exec(script, {})
            except (SystemExit, subprocess.CalledProcessError):
                assert not release_calls
                assert not asset.exists()
                raise
        if hotfix:
            strict.assert_called_once_with(repository, COMMIT, OLDER_COMMIT, 51, attempt, gate)
            readback.assert_called_once_with(f"ghcr.io/{repository}", f"ghcr.io/{repository}-public",
                                             f"hotfix-{COMMIT}", "sha256:" + "c" * 64)
            locator.assert_called_once_with(f"ghcr.io/{repository}-public:hotfix-{COMMIT}")
        return json.loads(asset.read_text(encoding="utf-8"))

    return run


def test_scheduled_full_suite_at_exact_commit_qualifies(promote):
    record = promote(event="schedule")
    assert record["commit"] == COMMIT
    assert record["gate"] == {
        "job_id": 61, "run_id": 51, "run_attempt": 3,
        "code_scanning": {"ref": "refs/heads/main", "analyses": 1, "open_high_or_critical": 0},
    }


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch"])
def test_scheduled_full_suite_without_retired_reuse_step_qualifies(promote, event):
    record = promote(event=event, steps=[{"name": TRUSTED_VERDICT, "conclusion": "success"}])
    assert record["commit"] == COMMIT


@pytest.mark.parametrize("steps", [[], [{"name": TRUSTED_VERDICT, "conclusion": "failure"}]],
                         ids=["missing-verdict", "failed-verdict"])
def test_scheduled_full_suite_without_retired_reuse_step_requires_trusted_verdict(promote, steps):
    with pytest.raises(SystemExit, match="needs a full-suite CI run at the exact tag commit"):
        promote(event="schedule", steps=steps)


def test_scheduled_full_suite_on_another_commit_cannot_qualify(promote):
    with pytest.raises(SystemExit, match="No protected branch CI run for the peeled tag commit"):
        promote(event="schedule", ci_commit=OLDER_COMMIT)


@pytest.mark.parametrize(("verdict", "reused"), [("failure", "skipped"), ("success", "success")])
def test_scheduled_run_requires_both_full_suite_verdicts(promote, verdict, reused):
    with pytest.raises(SystemExit, match="needs a full-suite CI run at the exact tag commit"):
        promote(event="schedule", verdict=verdict, reused=reused)


@pytest.mark.parametrize("analyses", [[[]], [[analysis(commit=OLDER_COMMIT)]], [[analysis(tool="Other scanner")]]],
                         ids=["empty", "stale", "different-tool"])
def test_candidate_requires_codeql_at_exact_commit(promote, analyses):
    with pytest.raises(SystemExit, match="No CodeQL analysis at the candidate commit"):
        promote(analyses=analyses)


def test_candidate_rejects_any_codeql_error_at_exact_commit(promote):
    clean = analysis("python", created_at="2026-01-01T00:00:00Z", analysis_id=52)
    failed = analysis("python", created_at="2026-01-01T00:01:00Z", analysis_id=53, error="Analysis failed")
    with pytest.raises(SystemExit, match="CodeQL analysis reported an error at the candidate commit"):
        promote(analyses=[[failed, clean]])


def test_candidate_requires_all_branch_codeql_categories_at_exact_commit(promote):
    with pytest.raises(SystemExit, match="CodeQL analysis is missing categories at the candidate commit"):
        promote(analyses=[[analysis("python"), analysis("javascript-typescript", commit=OLDER_COMMIT)]])


def test_candidate_uses_latest_codeql_retry_per_category(promote):
    timestamp = "2026-01-01T00:00:00Z"
    failed = analysis("python", error="Analysis failed", created_at=timestamp, analysis_id=51)
    clean = analysis("python", created_at=timestamp, analysis_id=52)
    record = promote(analyses=[[clean, failed]])
    assert record["gate"]["code_scanning"]["analyses"] == 2


def test_candidate_rejects_any_uncategorized_codeql_error(promote):
    with pytest.raises(SystemExit, match="CodeQL analysis reported an error at the candidate commit"):
        promote(analyses=[[analysis(), analysis(error="Analysis failed"), analysis("python")]])


def test_candidate_stops_paging_after_the_preceding_commit(promote):
    current = analysis("python")
    previous = analysis("python", commit=OLDER_COMMIT)
    archived = analysis("retired", commit=RETIRED_COMMIT)
    record = promote(analyses=[
        [current] * 99 + [previous],
        [previous] + [archived] * 99,
    ])
    assert record["gate"]["code_scanning"]["analyses"] == 99


def test_candidate_ignores_retired_categories_and_stops_after_one_full_page(promote):
    current = analysis("python")
    previous = analysis("python", commit=OLDER_COMMIT)
    archived = analysis("retired", commit=RETIRED_COMMIT)
    record = promote(analyses=[[current, previous] + [archived] * 98])
    assert record["gate"]["code_scanning"]["analyses"] == 1


def test_candidate_checks_preceding_commit_categories_across_pages(promote):
    current = analysis("python")
    previous = analysis("python", commit=OLDER_COMMIT)
    with pytest.raises(SystemExit, match="CodeQL analysis is missing categories at the candidate commit"):
        promote(analyses=[
            [current] * 99 + [previous],
            [analysis("javascript-typescript", commit=OLDER_COMMIT)],
        ])


def test_candidate_requires_categories_from_latest_analyzed_branch_commit(promote):
    with pytest.raises(SystemExit, match="CodeQL analysis is missing categories at the candidate commit"):
        promote(analyses=[[
            analysis("javascript-typescript", commit=NEWER_COMMIT),
            analysis("python"),
            analysis("python", commit=OLDER_COMMIT),
        ]])


def test_candidate_rejects_incomplete_history_at_analysis_page_limit(promote):
    with pytest.raises(SystemExit, match="CodeQL analysis history exceeds the promotion lookup limit"):
        promote(analyses=[[analysis("python")] * 100] * 10)


def test_new_release_branch_rejects_partial_codeql_matrix(promote, default_branch_analyses):
    with pytest.raises(SystemExit, match="CodeQL analysis is missing categories at the candidate commit"):
        promote(branch="release/v1.2.3", analyses=[[analysis("/language:actions")]],
                default_branch_analyses=default_branch_analyses)


def test_new_release_branch_accepts_complete_codeql_matrix(promote, default_branch_analyses):
    record = promote(branch="release/v1.2.3", analyses=[[
        analysis("/language:actions"), analysis("/language:javascript-typescript"), analysis("/language:python"),
    ]], default_branch_analyses=default_branch_analyses)
    assert record["gate"]["code_scanning"]["analyses"] == 3


def test_new_release_branch_requires_default_branch_codeql_analysis(promote):
    with pytest.raises(SystemExit, match="No CodeQL analysis on the default branch"):
        promote(branch="release/v1.2.3", analyses=[[analysis("/language:actions")]], default_branch_analyses=[])


@pytest.mark.parametrize("rule", [
    {"security_severity_level": "High", "severity": "warning"},
    {"security_severity_level": "critical"},
    {"severity": "Error"},
    {"security_severity_level": "", "severity": "error"},
], ids=["high", "critical", "missing-security-severity", "empty-security-severity"])
def test_candidate_rejects_blocking_open_alerts_on_later_pages(promote, rule):
    with pytest.raises(SystemExit, match="Open high or critical code-scanning alert"):
        promote(alerts=[[{"rule": {"security_severity_level": "low"}}], [{"rule": rule}]])


def test_release_branch_ref_is_encoded_and_non_blocking_alerts_allow_handoff(promote):
    record = promote(branch="release/v1.2.3", analyses=[[
        analysis("python"), analysis("javascript-typescript"),
        analysis("python", commit=OLDER_COMMIT, error="Previous failure"),
        analysis("other", tool="Other scanner", error="Other failure"),
    ]], alerts=[
        [{"rule": {"security_severity_level": "medium", "severity": "error"}}],
        [{"rule": {"security_severity_level": "low"}}],
    ])
    assert record["gate"]["code_scanning"] == {
        "ref": "refs/heads/release/v1.2.3", "analyses": 2, "open_high_or_critical": 0,
    }


@pytest.mark.parametrize("endpoint", ["analyses", "alerts"])
def test_candidate_rejects_unreadable_code_scanning_endpoints(promote, endpoint):
    failure = subprocess.CalledProcessError(1, ["gh", "api"])
    response = [failure] if endpoint == "analyses" else failure
    with pytest.raises(subprocess.CalledProcessError) as caught:
        promote(**{endpoint: response})
    assert caught.value is failure


@pytest.mark.parametrize("alerts", [{}, [], [{}], [[None]]], ids=["object", "no-pages", "non-array-page", "non-object-alert"])
def test_candidate_rejects_malformed_alert_pages(promote, alerts):
    with pytest.raises(SystemExit, match="Invalid paginated code-scanning response"):
        promote(alerts=alerts)


def test_hotfix_promotion_binds_full_suite_tree_and_release_source(promote, default_branch_analyses):
    record = promote(hotfix=True, branch="release/v0.1.2", attempt=1, analyses=[[
        analysis("/language:actions"), analysis("/language:javascript-typescript"), analysis("/language:python"),
    ]], default_branch_analyses=default_branch_analyses)
    assert record["gate"]["release_tree"] == OLDER_COMMIT
    assert record["source_build"]["workflow_ref"].endswith("@refs/heads/release/v0.1.2")
    assert record["gate"]["code_scanning"]["ref"] == "refs/heads/release/v0.1.2"


@pytest.mark.parametrize(("branch", "event"), [("main", "push"), ("release/v0.1.2", "workflow_dispatch")])
def test_hotfix_promotion_refuses_other_ci_sources(promote, branch, event):
    with pytest.raises(SystemExit, match="No protected branch CI run"):
        promote(hotfix=True, branch=branch, event=event)


def test_hotfix_codeql_requires_default_category_coverage_even_with_branch_history(promote, default_branch_analyses):
    with pytest.raises(SystemExit, match="missing categories"):
        promote(hotfix=True, branch="release/v0.1.2", attempt=1, analyses=[[
            analysis("/language:actions"), analysis("/language:actions", commit=OLDER_COMMIT),
        ]], default_branch_analyses=default_branch_analyses)
