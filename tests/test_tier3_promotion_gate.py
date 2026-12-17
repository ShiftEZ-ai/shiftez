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

    def run(*, event=None, branch="main", ci_commit=COMMIT, verdict="success", reused="skipped",
            analyses=None, alerts=None, default_branch_analyses=None, steps=None, hotfix=False, prior=False,
            gate_name=None):
        event = event or ("push" if branch.startswith("release/") else "workflow_dispatch")
        workflow_name = "main-browser-sweep.yml" if event in {"push", "schedule"} else "ci.yml"
        gate_name = gate_name or {"push": "Release CI / ci-gate-branch", "schedule": "Main browser sweep / ci-gate",
                                  "workflow_dispatch": "ci-gate-branch"}[event]
        encoded_ref = {"main": "refs%2Fheads%2Fmain", "release/v1.2.3": "refs%2Fheads%2Frelease%2Fv1.2.3"}[branch]
        ci = {"id": 51, "event": event, "run_attempt": 3, "head_sha": ci_commit, "head_branch": branch,
              "path": f".github/workflows/{workflow_name}",
              "display_title": "Nightly full CI" if event == "schedule" else "CI",
              "head_repository": {"full_name": repository}, "created_at": "2026-01-01T00:00:00Z",
              "status": "completed", "conclusion": "success"}
        if steps is None:
            steps = [
                {"name": TRUSTED_VERDICT, "conclusion": verdict},
                {"name": REUSED_REPORTS, "conclusion": reused},
            ]
        gate = {"id": 61, "name": gate_name, "run_id": 51, "run_attempt": 3, "head_sha": COMMIT,
                "status": "completed", "conclusion": "success", "steps": steps}
        responses = {
            f"compare/main...{COMMIT}?per_page=1": {"status": "diverged" if hotfix else "identical"},
            f"git/ref/tags/{tag}": {"object": {"type": "tag", "sha": OLDER_COMMIT}},
            f"git/tags/{OLDER_COMMIT}": {"tag": tag, "message": "", "object": {"type": "commit", "sha": COMMIT}},
            f"actions/runs?head_sha={COMMIT}&per_page=100": [{"workflow_runs": [ci]}],
            "actions/runs/51/attempts/3/jobs?per_page=100": [{"jobs": [gate]}],
            f"code-scanning/alerts?state=open&ref={encoded_ref}&per_page=100": [[]] if alerts is None else alerts,
        }
        digest = "sha256:" + "c" * 64
        original = "v1.2.3-rc.1" if prior else tag
        source = f"refs/tags/{original}" if hotfix else "refs/heads/main"
        build = {"workflow_ref": f"{repository}/.github/workflows/image.yml@{source}",
                 "run_id": (19 if prior else 21) if hotfix else 31, "run_attempt": 1}
        if hotfix:
            responses["branches/release%2Fv1.2.3"] = {"name": branch, "protected": True, "commit": {"sha": COMMIT}}
            runs = [{"id": 21, "event": "push", "head_sha": COMMIT, "head_repository": {"full_name": repository},
                     "head_branch": tag, "path": image_promotion.IMAGE_WORKFLOW}]
            if prior:
                runs.append({**runs[0], "id": 19, "head_branch": original})
            responses[f"actions/workflows/image.yml/runs?event=push&head_sha={COMMIT}&per_page=100"] = [
                {"workflow_runs": runs, "total_count": len(runs)}]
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
            if args[0] == "git":
                assert args == ("git", "ls-remote", "--tags", "origin", "refs/tags/v*-rc.*")
                return "\n".join(f"{COMMIT}\trefs/tags/{run['head_branch']}^{{}}" for run in runs)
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
            attempt = 1 if hotfix else 2
            if path == f"actions/runs/21/attempts/{attempt}/jobs?per_page=100":
                return json.dumps([{"jobs": [{"id": 82, "name": "Publish staging handoff", "head_sha": COMMIT,
                                              "run_id": 21, "run_attempt": attempt, "status": "in_progress"}]}])
            if path == "releases/71":
                return json.dumps({"id": 71, "tag_name": tag, "draft": not options, "prerelease": True,
                                   "upload_url": upload + "{?name,label}"})
            if path == f"releases/tags/{tag}":
                return json.dumps({"id": 71, "tag_name": tag, "draft": False, "prerelease": True, "assets": [uploaded]})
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

        current = {**env, "GITHUB_RUN_ATTEMPT": "1" if hotfix else "2"}
        with (patch.object(image_promotion, "manifest_digest", return_value=digest) as lookup,
              patch.object(image_promotion, "verified_build", return_value=build) as verify,
              patch.object(image_promotion, "verified_candidate", return_value=(digest, build)) as reuse,
              patch.object(image_promotion, "promote") as retag, patch.dict(os.environ, current, clear=True),
              patch.object(subprocess, "check_output", command), patch.object(subprocess, "run", view)):
            try:
                outputs = tmp_path / "qualification"
                outputs.write_text("")
                os.environ["GITHUB_OUTPUT"] = str(outputs)
                exec(workflow["jobs"]["candidate-source"]["steps"][-1]["run"], {})
                values = dict(line.split("=", 1) for line in outputs.read_text().splitlines())
                assert values["build"] == str(hotfix and not prior).lower()
                os.environ["QUALIFICATION"] = values["qualification"]
                exec(script, {})
            except (SystemExit, subprocess.CalledProcessError):
                retag.assert_not_called()
                assert not release_calls
                assert not asset.exists()
                raise
            primary = f"ghcr.io/{repository}"
            public = primary + "-public"
            retag.assert_called_once_with(primary, public, tag, digest)
            if prior:
                verify.assert_not_called()
                lookup.assert_not_called()
                assert reuse.call_args.args[-2:] == (original, COMMIT)
            else:
                reuse.assert_not_called()
                locator = f"hotfix-{COMMIT}" if hotfix else f"dev-{COMMIT[:12]}"
                assert [call.args[0] for call in lookup.call_args_list] == [f"{public}:{locator}", f"{primary}:{locator}"]
                assert verify.call_args.args[3:8] == (public, digest, env["GITHUB_WORKFLOW_REF"].split("@")[0],
                                                       source, COMMIT)
                if hotfix:
                    assert verify.call_args.args[8:] == (build,)
                    assert verify.call_args.kwargs == {"publishing": True}
        return json.loads(asset.read_text(encoding="utf-8"))

    return run


@pytest.mark.parametrize("prior", [False, True])
def test_qualified_hotfix_uses_one_build_across_candidates(promote, prior):
    record = promote(branch="release/v1.2.3", hotfix=True, prior=prior,
                     analyses=[[analysis("actions"), analysis("actions", commit=OLDER_COMMIT)]])
    origin = "v1.2.3-rc.1" if prior else record["tag"]
    assert record["attestation"]["signer_ref"] == f"refs/tags/{origin}"
    assert record["source_build"] == {"workflow_ref": f"owner/repo/.github/workflows/image.yml@refs/tags/{origin}",
                                      "run_id": 19 if prior else 21, "run_attempt": 1}
    assert record["digest"] == "sha256:" + "c" * 64


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch"])
def test_branch_qualification_refuses_pr_gate_at_same_commit(promote, event):
    expected = "Main browser sweep / ci-gate" if event == "schedule" else "ci-gate-branch"
    with pytest.raises(SystemExit, match=expected + " did not complete successfully"):
        promote(event=event, branch="release/v1.2.3" if event == "push" else "main", gate_name="ci-gate")


@pytest.mark.parametrize("event,wrong_gate", [
    ("push", "ci-gate-branch"),
    ("push", "Main browser sweep / ci-gate-branch"),
    ("workflow_dispatch", "Release CI / ci-gate-branch"),
    ("workflow_dispatch", "Main browser sweep / ci-gate"),
    ("push", "Main browser sweep / ci-gate"),
], ids=["unprefixed-push", "sweep-prefix", "release-prefix-on-dispatch", "nightly-on-dispatch", "nightly-on-push"])
def test_release_qualification_binds_the_caller_to_the_gate(promote, event, wrong_gate):
    with pytest.raises(SystemExit, match="ci-gate-branch did not complete successfully"):
        promote(event=event, branch="release/v1.2.3", gate_name=wrong_gate)


@pytest.mark.parametrize("wrong_gate", [
    "ci-gate-branch", "Release CI / ci-gate-branch", "Main browser sweep / ci-gate-branch",
], ids=["unprefixed", "release", "wrong-suffix"])
def test_schedule_refuses_branch_gate_labels(promote, wrong_gate):
    with pytest.raises(SystemExit, match="Main browser sweep / ci-gate did not complete successfully"):
        promote(event="schedule", gate_name=wrong_gate)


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


def test_verify_ci_gate_accepts_verified_identical_tree_release_reuse():
    sys.path.insert(0, str(REPO / ".github/scripts"))
    import image_promotion

    repository, branch = "owner/repo", "release/v1.2.3"
    tree_sha, base_sha, pr_head_sha, pr_sha = ("e" * 40, "f" * 40, "1" * 40, "2" * 40)
    ci = {"id": 51, "event": "push", "run_attempt": 1, "head_sha": COMMIT, "head_branch": branch,
          "path": ".github/workflows/main-browser-sweep.yml",
          "head_repository": {"full_name": repository}, "status": "completed", "conclusion": "success"}
    gate = {"id": 61, "name": "Release CI / ci-gate-branch", "run_id": 51, "run_attempt": 1, "head_sha": COMMIT,
            "status": "completed", "conclusion": "success", "steps": [
                {"name": image_promotion.TRUSTED_VERDICT_STEP, "conclusion": "skipped"},
                {"name": image_promotion.RELEASE_REUSE_STEP, "conclusion": "success"},
            ]}
    receipt = {
        "schema": 1, "mode": "release-pr-identical-tree-reuse", "repository": repository, "branch": branch,
        "push_sha": COMMIT, "push_tree": tree_sha, "base_sha": base_sha,
        "push_run_id": 51, "push_run_attempt": 1,
        "reused_pr_run_id": 41, "reused_pr_run_attempt": 1, "reused_pr_gate_job_id": 42,
        "reused_pr_head_sha": pr_head_sha, "reused_pr_sha": pr_sha,
        "reused_pr_plan_sha256": "a" * 64, "trusted_controls_sha256": "b" * 64,
        "workflow_controls_sha256": "c" * 64, "release_controls_sha256": "d" * 64,
    }
    pr_run = {"id": 41, "run_attempt": 1, "event": "pull_request", "status": "completed", "conclusion": "success",
              "head_sha": pr_head_sha, "repository": {"full_name": repository},
              "head_repository": {"full_name": repository}, "path": image_promotion.CI_WORKFLOW}
    pr_gate = {"id": 42, "name": "ci-gate", "run_id": 41, "run_attempt": 1, "head_sha": pr_head_sha,
               "status": "completed", "conclusion": "success", "steps": [
                   {"name": image_promotion.TRUSTED_VERDICT_STEP, "conclusion": "success"},
                   {"name": image_promotion.REVIEW_VERDICT_STEP, "conclusion": "success"},
               ]}

    def make_api(*, tree=tree_sha, current_pr_run=pr_run, current_pr_gate=pr_gate):
        responses = {
            f"git/commits/{COMMIT}": {"tree": {"sha": tree}},
            "actions/runs/41/attempts/1": current_pr_run,
            "actions/runs/41/attempts/1/jobs?per_page=100": [{"jobs": [current_pr_gate]}],
        }
        return lambda path, *args: responses[path]

    log_bytes = (
        "2026-01-01T00:00:00Z " + image_promotion.RELEASE_REUSE_PREFIX
        + json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()

    with patch.object(subprocess, "check_output", return_value=log_bytes):
        image_promotion.verify_ci_gate(make_api(), repository, COMMIT, ci, gate)

    # Negative fail-closed checks:
    full = {**gate, "steps": [{"name": image_promotion.TRUSTED_VERDICT_STEP, "conclusion": "success"}]}
    for run, job in ((pr_run, full), (ci, {**full, "name": "ci-gate"})):
        with pytest.raises(SystemExit, match="full-suite CI run"):
            image_promotion.verify_ci_gate(make_api(), repository, COMMIT, run, job)

    for bad_ci in ({**ci, "head_branch": "main"}, {**ci, "event": "schedule"}, {**ci, "event": "workflow_dispatch"}):
        with patch.object(subprocess, "check_output", return_value=log_bytes), \
                pytest.raises(SystemExit, match="full-suite CI run"):
            image_promotion.verify_ci_gate(make_api(), repository, COMMIT, bad_ci, gate)

    with patch.object(subprocess, "check_output", return_value=b"no receipt\n"), \
            pytest.raises(SystemExit, match="full-suite CI run"):
        image_promotion.verify_ci_gate(make_api(), repository, COMMIT, ci, gate)

    with patch.object(subprocess, "check_output", return_value=log_bytes), \
            pytest.raises(SystemExit, match="full-suite CI run"):
        image_promotion.verify_ci_gate(make_api(tree="9" * 40), repository, COMMIT, ci, gate)

    for bad_pr_run in ({**pr_run, "run_attempt": 2}, {**pr_run, "conclusion": "failure"},
                       {**pr_run, "event": "schedule"}, {**pr_run, "event": "workflow_dispatch"},
                       {**pr_run, "event": "push"}, {**pr_run, "head_repository": {"full_name": "fork/repo"}}):
        with patch.object(subprocess, "check_output", return_value=log_bytes), \
                pytest.raises(SystemExit, match="full-suite CI run"):
            image_promotion.verify_ci_gate(make_api(current_pr_run=bad_pr_run), repository, COMMIT, ci, gate)

    for bad_pr_gate in ({**pr_gate, "name": "ci-gate-branch"},
                        {**pr_gate, "name": "Release CI / ci-gate-branch"},
                        {**pr_gate, "name": "Main browser sweep / ci-gate"},
                        {**pr_gate, "steps": [{"name": image_promotion.TRUSTED_VERDICT_STEP, "conclusion": "success"}]}):
        with patch.object(subprocess, "check_output", return_value=log_bytes), \
                pytest.raises(SystemExit, match="full-suite CI run"):
            image_promotion.verify_ci_gate(make_api(current_pr_gate=bad_pr_gate), repository, COMMIT, ci, gate)
