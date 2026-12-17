"""The dev PR verdict only reports stale entries backed by bound dev evidence."""
from email.message import Message
from functools import partial
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.response import addinfourl
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / ".github/scripts"), str(ROOT / "ci")]
import ci_artifacts
import make_known_failures as maker
import stale_evidence
import trusted_verdict as verdict
import working_policy as policy

BASE, DEV, PR, OTHER, OLDER = (letter * 40 for letter in "abcde")
NODE = "tests/test_product.py::test_sample"
REFUSAL = "Stale passing failure entries: delete their lines from ci/known-failures.json: " + NODE
REPOSITORY = "ShiftEZ-ai/shiftez-clinical"


@pytest.fixture(autouse=True)
def explicit_event(monkeypatch):
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    packet = {
        "run": {"id": 123, "run_attempt": 1, "event": "merge_group", "head_branch": "gh-readonly-queue/dev/pr-1",
                "head_sha": DEV, "status": "completed", "conclusion": "success", "path": stale_evidence.WORKFLOW,
                "repository": {"id": policy.REPOSITORY}, "head_repository": {"id": policy.REPOSITORY},
                "created_at": "2026-01-01T01:00:00Z"},
        "report": {"run_id": "123", "sha": DEV, "nodes": [NODE]},
        "diff": b"packages/domain/score.py\0",
        "downloads": [],
        "run_queries": [],
        "other_runs": [],
        "links": {},
        "pages": {},
    }

    def api(req, *, timeout):
        assert req.get_method() == "GET" and timeout == stale_evidence.REQUEST_SECONDS
        assert req.get_header("Authorization") == "Bearer unused"
        prefix = f"https://api.github.com/repos/{REPOSITORY}/actions/"
        assert req.full_url.startswith(prefix)
        resource = req.full_url.removeprefix(prefix)
        headers = Message()
        if resource in packet["links"]:
            headers["Link"] = f'<{prefix}{packet["links"][resource]}>; rel="next"'
        return addinfourl(BytesIO(api_body(resource)), headers, req.full_url, 200)

    def api_body(resource):
        api_error = packet.get("api_error")
        if isinstance(api_error, Exception):
            raise api_error
        if api_error is not None:
            return api_error
        runs = [packet["run"], *packet["other_runs"]]
        listing = resource.startswith(("workflows/ci.yml/runs?event=", "workflows/main-browser-sweep.yml/runs?event="))
        if listing:
            packet["run_queries"].append(resource)
        if resource in packet["pages"]:
            return json.dumps(packet["pages"][resource]).encode()
        if listing:
            rows = [run for run in runs if f"event={run['event']}&" in resource]
            return json.dumps({"workflow_runs": rows}).encode()
        for run in runs:
            artifact_id = run["id"] + 333
            if resource == f"runs/{run['id']}/artifacts?per_page=100&page=1":
                source = {"id": run["id"], "head_branch": run["head_branch"], "head_sha": run["head_sha"],
                          "repository_id": policy.REPOSITORY, "head_repository_id": policy.REPOSITORY}
                source.update(packet.get("source_overrides", {}))
                artifact = {"id": artifact_id, "name": "known-failures-candidate-1", "expired": False,
                            "workflow_run": source}
                artifact.update(packet.get("artifact_overrides", {}))
                artifacts = [artifact]
                if packet.get("duplicate_artifact"):
                    artifacts.append(artifact | {"id": artifact_id + 1})
                return json.dumps({"artifacts": artifacts}).encode()
            if resource == f"artifacts/{artifact_id}/zip":
                packet["downloads"].append(resource)
                report = (packet["report"] if run is packet["run"] else
                          {"run_id": str(run["id"]), "sha": run["head_sha"], "nodes": [NODE]})
                buffer = BytesIO()
                with ZipFile(buffer, "w") as archive:
                    if report is not None:
                        archive.writestr("stale-report.json", json.dumps(report))
                return buffer.getvalue()
        pytest.fail(f"Unexpected GitHub request: {resource}")

    def git(*args):
        if args[0] == "diff":
            assert args[-3:] == (BASE, PR, "--")
            if packet["diff"] is None:
                raise subprocess.CalledProcessError(1, args)
            return packet["diff"]
        assert args[:2] == ("merge-base", "--is-ancestor")
        older, newer = args[2:]
        if older == newer or (older, newer) in {(BASE, DEV), (OLDER, BASE), (OLDER, DEV)}:
            return b""
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(ci_artifacts.request, "build_opener", lambda handler: SimpleNamespace(open=api))
    monkeypatch.setattr(ci_artifacts, "sleep", lambda _: None)
    monkeypatch.setattr(verdict, "git", git)
    monkeypatch.setattr(policy, "fetch", lambda ref: DEV if ref == "refs/heads/dev" else pytest.fail(ref))
    monkeypatch.setenv("GH_TOKEN", "unused")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_API_URL", raising=False)
    monkeypatch.setenv("GITHUB_RUN_ID", "789")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    return packet


def run_pr_verdict(tmp_path, monkeypatch, current, runs, options):
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps({"sha": PR, "tree": PR, "base_sha": BASE, "smoke": False, "replicas": [1]}))
    monkeypatch.setattr(sys, "argv", ["make_known_failures.py", "--plan", str(plan_path),
                                     "--reports", str(tmp_path), "--output", str(tmp_path), "--base-sha", BASE])
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    git_results = {("rev-parse", "HEAD"): PR, ("rev-parse", "HEAD^{tree}"): PR,
                   ("diff", "--name-status", "--no-renames", BASE, "HEAD"): ""}
    monkeypatch.setattr(maker, "git", lambda *args: git_results[args])
    monkeypatch.setattr(maker, "context", lambda base: {
        "current": current, "base": current, "base_sha": base, "replicas": [1], "bootstrap": False,
    })
    monkeypatch.setattr(maker, "preflight", lambda *args, **kwargs: None)
    monkeypatch.setattr(maker, "collect_reports", lambda *args, **kwargs: runs)
    monkeypatch.setattr(maker, "load_frozen_baseline", lambda path: (set(), "fixture"))
    monkeypatch.setattr(maker, "load_env_exceptions", lambda path: (set(), "fixture"))
    monkeypatch.setattr(maker, "load_root_evidence", lambda path, baseline_sha: (
        {"runs": current["root_runs"], "counts": {"cleanup": 0}}, current["root_evidence_sha256"],
    ))
    monkeypatch.setattr(maker, "report_outside", lambda *args, **kwargs: None)
    maker.main(**options)
    return json.loads((tmp_path / "verdict.json").read_bytes())


def evaluate(tmp_path, monkeypatch, outcome="passed", event="pull_request", branch="dev", scope=None, other_stale=None,
             default="dev"):
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    if default != "dev":
        monkeypatch.setattr(policy, "fetch", lambda ref: DEV if ref == "refs/heads/" + default else pytest.fail(ref))
    data = {"repository": {"full_name": REPOSITORY, "default_branch": default}}
    options = verdict.stale_options(event, branch, data, BASE, PR, scope)
    outcomes = {NODE: outcome}
    if other_stale is not None:
        outcomes[other_stale] = "passed"
    current = {"schema": 3, "tree": BASE, "root_evidence_sha256": "a" * 64, "root_runs": [],
               "fails": [{"class": "baseline", "node": node} for node in outcomes], "unstable": [], "cleanup_cap": 0}
    if "stale_lookup" in options:
        result = run_pr_verdict(tmp_path, monkeypatch, current, [outcomes], options)
        if not result["passed"]:
            raise ValueError(result["reason"])
        return True
    observe = partial(maker.write_stale_report, tmp_path, PR) if options.get("nightly") else None
    return maker.evaluate(current, current, [outcomes], expected_replicas=1, observe_stale=observe,
                          stale_output=maker.stale_report_dir(tmp_path), stale_sha=PR)


def refused(tmp_path, monkeypatch, **kwargs):
    with pytest.raises(ValueError) as error:
        evaluate(tmp_path, monkeypatch, **kwargs)
    assert str(error.value) == REFUSAL
    if kwargs.get("event", "pull_request") == "pull_request":
        assert not (tmp_path / "stale-report.json").exists()
        assert not (tmp_path / "summary.md").exists()


def test_reports_fresh_stale_base_evidence(tmp_path, monkeypatch, evidence):
    assert evaluate(tmp_path, monkeypatch)
    assert (tmp_path / "summary.md").read_text() == f"- {NODE}: stale on dev (run 123); removal candidate\n"
    assert json.loads((tmp_path / "stale-report.json").read_bytes()) == {
        "run_id": "789", "sha": PR, "nodes": [NODE], "reported": {NODE: "123"},
    }


def test_unreported_stale_node_still_refuses_when_another_node_is_reported(tmp_path, monkeypatch, evidence):
    unreported = "tests/test_product.py::test_unreported"
    with pytest.raises(ValueError) as error:
        evaluate(tmp_path, monkeypatch, other_stale=unreported)
    assert str(error.value) == REFUSAL.replace(NODE, unreported)
    assert json.loads((tmp_path / "stale-report.json").read_bytes()) == {
        "run_id": "789", "sha": PR, "nodes": [NODE, unreported], "reported": {NODE: "123"},
    }


def test_reports_bound_nightly_evidence(tmp_path, monkeypatch, evidence):
    group = evidence["run"] | {"id": 124, "conclusion": "failure"}
    evidence["other_runs"].append(group)
    evidence["run"].update(event="schedule", path=SWEEP, display_title="Nightly full CI",
                           head_branch="dev", conclusion="failure")
    assert evaluate(tmp_path, monkeypatch, scope=set())
    assert evidence["downloads"] == ["artifacts/456/zip"]


def test_default_main_reads_main_nightly_evidence(tmp_path, monkeypatch, evidence):
    group = evidence["run"] | {"id": 124, "conclusion": "failure"}
    evidence["other_runs"].append(group)
    evidence["run"].update(event="schedule", path=SWEEP, display_title="Nightly full CI",
                           head_branch="main", conclusion="failure")
    evidence["other_runs"].append(evidence["run"] | {"id": 125, "display_title": "Hourly browser sweep",
                                                     "created_at": "2026-01-01T02:00:00Z"})
    assert evaluate(tmp_path, monkeypatch, scope=set(), branch="main", default="main")
    assert evidence["downloads"] == ["artifacts/456/zip"]
    assert [query for query in evidence["run_queries"] if "event=schedule" in query] == [
        "workflows/main-browser-sweep.yml/runs?event=schedule&status=completed&branch=main&per_page=100&page=1"]


@pytest.mark.parametrize("nightly_time", ["2026-01-01T00:00:00Z", "2026-01-01T02:00:00Z"],
                         ids=["older-nightly", "newer-nightly"])
def test_reports_newest_successful_group_before_nightly(tmp_path, monkeypatch, evidence, nightly_time):
    run = evidence["run"]
    evidence["other_runs"] = [
        run | {"id": 124, "event": "schedule", "head_branch": "dev", "conclusion": "failure", "created_at": nightly_time},
        run | {"id": 125, "created_at": "2025-12-31T23:00:00Z"},
        run | {"id": 126, "conclusion": "failure", "created_at": "2026-01-01T03:00:00Z"},
    ]
    assert evaluate(tmp_path, monkeypatch)
    assert evidence["downloads"] == ["artifacts/456/zip"]
    assert json.loads((tmp_path / "stale-report.json").read_bytes())["reported"] == {NODE: "123"}


def test_missing_evidence_is_refused(tmp_path, monkeypatch, evidence):
    evidence["report"] = None
    refused(tmp_path, monkeypatch)


def test_old_unbound_report_is_refused(tmp_path, monkeypatch, evidence):
    evidence["report"] = [NODE]
    refused(tmp_path, monkeypatch)


def test_evidence_older_than_pr_base_is_refused(tmp_path, monkeypatch, evidence):
    evidence["run"]["head_sha"] = evidence["report"]["sha"] = OLDER
    refused(tmp_path, monkeypatch)
    assert not evidence["downloads"]


def test_foreign_run_id_is_refused(tmp_path, monkeypatch, evidence):
    evidence["report"]["run_id"] = "124"
    refused(tmp_path, monkeypatch)


def test_foreign_sha_is_refused(tmp_path, monkeypatch, evidence):
    evidence["report"]["sha"] = OTHER
    refused(tmp_path, monkeypatch)


def test_discarded_merge_group_is_refused(tmp_path, monkeypatch, evidence):
    evidence["run"]["head_sha"] = evidence["report"]["sha"] = OTHER
    refused(tmp_path, monkeypatch)
    assert not evidence["downloads"]


def test_push_cannot_supply_base_evidence(tmp_path, monkeypatch, evidence):
    evidence["run"].update(event="push", head_branch="dev")
    refused(tmp_path, monkeypatch)
    assert not evidence["downloads"]


def test_expired_artifact_is_refused(tmp_path, monkeypatch, evidence):
    evidence["artifact_overrides"] = {"expired": True}
    refused(tmp_path, monkeypatch)
    assert not evidence["downloads"]


@pytest.mark.parametrize(("key", "value"), [
    ("id", 124), ("head_sha", OTHER), ("head_branch", "gh-readonly-queue/dev/pr-2"),
    ("repository_id", policy.REPOSITORY + 1), ("head_repository_id", policy.REPOSITORY + 1),
])
def test_foreign_artifact_is_refused(tmp_path, monkeypatch, evidence, key, value):
    evidence["source_overrides"] = {key: value}
    refused(tmp_path, monkeypatch)
    assert not evidence["downloads"]


def test_duplicate_artifacts_are_refused(tmp_path, monkeypatch, evidence):
    evidence["duplicate_artifact"] = True
    refused(tmp_path, monkeypatch)
    assert not evidence["downloads"]


def test_artifact_for_another_attempt_is_refused(tmp_path, monkeypatch, evidence):
    evidence["run"]["run_attempt"] = 2
    refused(tmp_path, monkeypatch)
    assert not evidence["downloads"]


@pytest.mark.parametrize(("event", "branch"), [
    ("merge_group", "gh-readonly-queue/main/pr-1"), ("schedule", "main"),
])
def test_non_dev_run_is_refused(tmp_path, monkeypatch, evidence, event, branch):
    evidence["run"].update(event=event, head_branch=branch)
    if event == "schedule":
        evidence["run"].update(path=SWEEP, display_title="Nightly full CI")
    refused(tmp_path, monkeypatch)
    assert not evidence["downloads"]


def test_default_main_reads_main_queue_evidence(tmp_path, monkeypatch, evidence):
    evidence["run"]["head_branch"] = "gh-readonly-queue/main/pr-1"
    assert evaluate(tmp_path, monkeypatch, branch="main", default="main")


@pytest.mark.parametrize(("event", "branch"), [
    ("merge_group", "gh-readonly-queue/dev/pr-1"), ("schedule", "dev"),
])
def test_default_main_refuses_runs_of_the_old_default(tmp_path, monkeypatch, evidence, event, branch):
    evidence["run"].update(event=event, head_branch=branch)
    if event == "schedule":
        evidence["run"].update(path=SWEEP, display_title="Nightly full CI")
    refused(tmp_path, monkeypatch, branch="main", default="main")
    assert not evidence["downloads"]


def test_stale_lookup_needs_the_default_branch():
    with pytest.raises(ValueError, match="Unexpected repository or default branch"):
        verdict.stale_options("pull_request", "dev", {"repository": {"full_name": REPOSITORY}}, BASE, PR, None)


def test_missing_gh_token_is_refused(tmp_path, monkeypatch, evidence):
    monkeypatch.delenv("GH_TOKEN")
    monkeypatch.setattr(policy, "fetch", lambda ref: pytest.fail(f"Unexpected fetch: {ref}"))
    refused(tmp_path, monkeypatch)
    assert not evidence["downloads"]


@pytest.mark.parametrize("api_error", [
    HTTPError("https://example.test", 403, "denied", None, None), TimeoutError(), b"{",
], ids=["failed-command", "timeout", "invalid-json"])
def test_api_error_is_refused(tmp_path, monkeypatch, evidence, api_error):
    evidence["api_error"] = api_error
    refused(tmp_path, monkeypatch)
    assert not evidence["downloads"]


def test_stale_lookup_follows_run_and_artifact_next_links(tmp_path, monkeypatch, evidence):
    first_run = "workflows/ci.yml/runs?event=merge_group&status=completed&per_page=100&page=1"
    next_run = "workflows/ci.yml/runs?event=merge_group&status=completed&per_page=100&page=2"
    first_artifact = "runs/123/artifacts?per_page=100&page=1"
    next_artifact = "runs/123/artifacts?per_page=100&page=3"
    evidence["links"].update({first_run: next_run, first_artifact: next_artifact})
    run = evidence["run"]
    source = {"id": run["id"], "head_branch": run["head_branch"], "head_sha": run["head_sha"],
              "repository_id": policy.REPOSITORY, "head_repository_id": policy.REPOSITORY}
    evidence["pages"].update({
        first_run: {"workflow_runs": []},
        first_artifact: {"artifacts": []},
        next_artifact: {"artifacts": [{"id": 456, "name": "known-failures-candidate-1",
                                      "expired": False, "workflow_run": source}]},
    })
    assert evaluate(tmp_path, monkeypatch)
    assert evidence["run_queries"] == [first_run, next_run]
    assert evidence["downloads"] == ["artifacts/456/zip"]


def test_touched_test_file_is_refused(tmp_path, monkeypatch, evidence):
    evidence["diff"] = b"tests/test_product.py\0"
    refused(tmp_path, monkeypatch)
    assert not evidence["downloads"]


def test_touched_known_failures_is_refused(tmp_path, monkeypatch, evidence):
    evidence["diff"] = b"ci/known-failures.json\0"
    refused(tmp_path, monkeypatch)
    assert not evidence["downloads"]


def test_unavailable_changed_files_are_refused(tmp_path, monkeypatch, evidence):
    evidence["diff"] = None
    refused(tmp_path, monkeypatch)
    assert not evidence["downloads"]


def test_listed_pr_failure_keeps_previous_verdict(tmp_path, monkeypatch, evidence):
    assert evaluate(tmp_path, monkeypatch, outcome="failed")
    assert not (tmp_path / "stale-report.json").exists()
    assert not evidence["downloads"]


def test_pr_error_keeps_previous_refusal(tmp_path, monkeypatch, evidence):
    with pytest.raises(ValueError) as error:
        evaluate(tmp_path, monkeypatch, outcome="error")
    assert str(error.value) == "New errors outside the baseline-error class: " + NODE
    assert not evidence["downloads"]


def test_main_pr_keeps_previous_refusal(tmp_path, monkeypatch, evidence):
    refused(tmp_path, monkeypatch, branch="main")
    assert not (tmp_path / "stale-report.json").exists()
    assert not evidence["downloads"]


def test_release_keeps_previous_refusal(tmp_path, monkeypatch, evidence):
    refused(tmp_path, monkeypatch, event="workflow_dispatch", branch="main")
    assert not (tmp_path / "stale-report.json").exists()
    assert not evidence["downloads"]


def test_nightly_writes_evidence_and_keeps_previous_refusal(tmp_path, monkeypatch, evidence):
    monkeypatch.setenv("GITHUB_SHA", PR)
    refused(tmp_path, monkeypatch, event="schedule")
    assert json.loads((tmp_path / "stale-report.json").read_bytes()) == {
        "run_id": "789", "sha": PR, "nodes": [NODE],
    }
    assert not (tmp_path / "summary.md").exists()
    assert not evidence["downloads"]


@pytest.mark.parametrize("event", ["merge_group", "push"])
def test_producer_keeps_previous_verdict_and_summary(tmp_path, monkeypatch, evidence, event, capsys):
    assert evaluate(tmp_path, monkeypatch, event=event)
    old_summary = f"Stale passing failure entries: 1\n- {NODE}\n"
    assert capsys.readouterr().out == old_summary
    assert (tmp_path / "summary.md").read_bytes() == old_summary.replace("\n", os.linesep).encode()
    assert json.loads((tmp_path / "stale-report.json").read_bytes()) == {
        "run_id": "789", "sha": PR, "nodes": [NODE],
    }
    assert not evidence["downloads"]


IMAGE = ".github/workflows/image.yml"
PROMOTION = ".github/scripts/image_promotion.py"
DEPENDENCIES = ".github/workflows/dependency-review.yml"
REVIEW = "ci/review_required_paths.txt"
REGISTRY = "ci/quarantine_registry.py"
SWEEP = ".github/workflows/main-browser-sweep.yml"


@pytest.fixture
def control_ranges(monkeypatch):
    changes = {PR: set(), DEV: set()}
    monkeypatch.setattr(verdict, "pr_changed_files", lambda base, revision, git: changes[revision])
    monkeypatch.setattr(policy, "fetch", lambda ref: DEV)
    monkeypatch.setattr(policy, "require_ancestor", lambda *args: None)
    monkeypatch.setattr(policy, "control_inventory", lambda base: {"helpers": set(), "product_imports": set()})
    monkeypatch.setattr(policy, "read_file", lambda revision, path: b"VALUE = 1\n")
    return changes


@pytest.mark.parametrize(("changed", "landed"), [
    ({IMAGE}, {DEPENDENCIES}),
    ({REVIEW}, {"ci/quarantine_report.py"}),
    ({SWEEP}, {REVIEW}),
    ({".github/review-verdict-reviewers.json"}, {DEPENDENCIES}),
    ({"scripts/deploy_smoke.py"}, {REVIEW}),
    ({IMAGE, "ci/quarantine_report.py", "ordinary.txt"}, {DEPENDENCIES, REVIEW, "scripts/deploy_smoke.py"}),
])
def test_disjoint_pipeline_controls_remain_current(control_ranges, changed, landed):
    control_ranges.update({PR: changed, DEV: landed})
    verdict.require_current_base(BASE, PR, "main")


@pytest.mark.parametrize(("changed", "landed"), [
    ({IMAGE}, {IMAGE}),
    ({IMAGE}, {PROMOTION}),
    ({SWEEP}, {PROMOTION}),
    ({IMAGE, "ci/quarantine_report.py", "ordinary.txt"}, {DEPENDENCIES, REVIEW, SWEEP}),
    ({REVIEW}, {".github/scripts/review_verdict.py"}),
    ({REVIEW}, {".github/review-verdict-reviewers.json"}),
    ({REVIEW}, {REGISTRY}),
    ({"tests/quarantine.py"}, {IMAGE}),
    ({IMAGE, REGISTRY, "ordinary.txt"}, {DEPENDENCIES, REVIEW, SWEEP}),
    ({REGISTRY}, {"tests/quarantine.py"}),
    ({"ci/quarantine_report.py"}, {REGISTRY}),
    ({"scripts/deploy_smoke.py"}, {"scripts/check_release_version.py"}),
    ({IMAGE}, {".github/workflows/ci.yml"}),
    ({IMAGE}, {".github/scripts/release_reuse.py"}),
    ({".github/scripts/working_policy.py"}, {SWEEP}),
    ({"ci/new_control.py"}, {DEPENDENCIES}),
    ({REVIEW}, {".github/workflows/unclassified.yml"}),
    ({IMAGE, REVIEW}, {DEPENDENCIES, ".github/scripts/review_verdict.py"}),
    ({DEPENDENCIES, REGISTRY}, {IMAGE, "tests/quarantine.py"}),
    ({IMAGE, "tests/conftest.py"}, {REGISTRY}),
    ({SWEEP}, {DEPENDENCIES, "ci/unknown.py"}),
])
def test_coupled_pipeline_controls_require_retest(control_ranges, changed, landed):
    control_ranges.update({PR: changed, DEV: landed})
    with pytest.raises(ValueError, match="merge main and push"):
        verdict.require_current_base(BASE, PR, "main")


@pytest.mark.parametrize("revision", [PR, DEV])
@pytest.mark.parametrize("failure", ["diff", "policy"])
def test_unreadable_control_ranges_fail_closed(control_ranges, monkeypatch, revision, failure):
    control_ranges.update({PR: {IMAGE}, DEV: {DEPENDENCIES}})
    if failure == "diff":
        def changed_files(base, target, git):
            if target == revision:
                raise subprocess.CalledProcessError(1, "git")
            return control_ranges[target]
        monkeypatch.setattr(verdict, "pr_changed_files", changed_files)
    else:
        def read_file(target, path):
            if target == revision:
                raise ValueError("unreadable control")
            return b""
        monkeypatch.setattr(policy, "read_file", read_file)
    with pytest.raises(ValueError, match="could not be read"):
        verdict.require_current_base(BASE, PR, "main")


@pytest.mark.parametrize(("changed", "landed"), [
    pytest.param({"scripts/build_web.py"}, {"scripts/manage.py"}, id="web-build-vs-db-manage"),
    pytest.param({"scripts/generate_contracts.py"}, {"scripts/manage.py"}, id="contracts-vs-db-manage"),
    pytest.param({"scripts/build_web.py"}, {"ci/agent-context-budget.json"}, id="web-build-vs-agent-context-budget"),
    pytest.param({"ci/agent-context-budget.json"}, {"scripts/manage.py"}, id="agent-context-budget-vs-db-manage"),
    pytest.param({"scripts/check_agent_context_budget.py"}, {"scripts/preflight.py"}, id="agent-context-script-vs-preflight"),
    pytest.param({"scripts/check_tenancy.py"}, {"scripts/build_web.py"}, id="tenancy-check-vs-web-build"),
    pytest.param({"scripts/check_web_permission_literals.py"}, {"scripts/build_web.py"}, id="web-permission-guard-vs-web-build"),
    pytest.param({"scripts/backup.py"}, {"scripts/manage.py"}, id="backup-restore-vs-db-manage"),
    pytest.param({".github/workflows/push-privacy.yml"}, {"scripts/build_web.py"}, id="push-privacy-vs-web-build"),
    pytest.param({".github/workflows/conflict-cancel.yml"}, {"scripts/manage.py"}, id="conflict-cancel-vs-db-manage"),
    pytest.param({".github/workflows/dependency-graph.yml"}, {DEPENDENCIES}, id="dependency-graph-vs-dependency-review"),
    pytest.param({".github/workflows/weighted-scheduler-benchmark.yml"}, {"scripts/build_web.py"}, id="scheduler-benchmark-vs-web-build"),
    pytest.param({"scripts/ui_coverage_map.py"}, {"scripts/manage.py"}, id="ui-coverage-vs-db-manage"),
    pytest.param({"scripts/scan_public_image.py"}, {"scripts/build_web.py"}, id="image-scan-vs-web-build"),
    pytest.param({".github/scripts/red_sweep_bug.py"}, {"scripts/check_tenancy.py"}, id="red-sweep-bug-vs-tenancy-check"),
    pytest.param(
        {"scripts/build_web.py", "ci/agent-context-budget.json", "ordinary.txt"},
        {"scripts/manage.py", "scripts/backup.py", ".github/workflows/push-privacy.yml"},
        id="multi-domain-disjoint-batch",
    ),
])
def test_expanded_disjoint_control_domains_remain_current(control_ranges, changed, landed):
    control_ranges.update({PR: changed, DEV: landed})
    verdict.require_current_base(BASE, PR, "main")


@pytest.mark.parametrize(("changed", "landed"), [
    pytest.param({".github/workflows/ci.yml"}, {"scripts/build_web.py"}, id="ci-yml-vs-build-web"),
    pytest.param({"scripts/build_web.py"}, {".github/workflows/ci.yml"}, id="build-web-vs-ci-yml"),
    pytest.param({".github/workflows/ci.yml"}, {"scripts/manage.py"}, id="ci-yml-vs-manage"),
    pytest.param({"scripts/manage.py"}, {".github/workflows/ci.yml"}, id="manage-vs-ci-yml"),
    pytest.param({"tests/conftest.py"}, {"scripts/manage.py"}, id="conftest-vs-manage"),
    pytest.param({"tests/conftest.py"}, {"scripts/compiled_client.py"}, id="conftest-vs-compiled-client"),
    pytest.param({"scripts/build_web.py"}, {"scripts/generate_contracts.py"}, id="build-web-vs-generate-contracts"),
    pytest.param({"scripts/build_web.py"}, {"scripts/compiled_client.py"}, id="build-web-vs-compiled-client"),
    pytest.param({"scripts/build_web.py"}, {"scripts/preload_web.py"}, id="build-web-vs-preload-web"),
    pytest.param({"scripts/manage.py"}, {"scripts/initial_seed.py"}, id="manage-vs-initial-seed"),
    pytest.param({"scripts/manage.py"}, {"scripts/preflight.py"}, id="manage-vs-preflight"),
    pytest.param({"scripts/manage.py"}, {"scripts/system_command.py"}, id="manage-vs-global-system-command"),
    pytest.param({"scripts/backup.py"}, {"scripts/restore_drill.py"}, id="backup-vs-restore-drill"),
    pytest.param({"scripts/backup.py"}, {"scripts/backup_job.py"}, id="backup-vs-backup-job"),
    pytest.param({"ci/agent-context-budget.json"}, {"scripts/check_agent_context_budget.py"}, id="agent-context-budget-vs-script"),
    pytest.param({".github/workflows/ci-toolchain.yml"}, {"scripts/manage.py"}, id="global-ci-toolchain-yml-vs-db-manage"),
    pytest.param({".github/scripts/ci_toolchain.sh"}, {"scripts/build_web.py"}, id="global-ci-toolchain-script-vs-web-build"),
    pytest.param({".github/scripts/ci_toolchain_inputs.py"}, {"scripts/build_web.py"}, id="global-ci-toolchain-inputs-vs-web-build"),
    pytest.param({".github/ci-toolchain-trivy-ignore.yaml"}, {"scripts/manage.py"}, id="global-ci-toolchain-ignore-vs-db-manage"),
    pytest.param({".github/workflows/ci-toolchain.yml"}, {".github/scripts/ci_toolchain.sh"}, id="ci-toolchain-yml-vs-script"),
    pytest.param({".github/scripts/ci_toolchain.sh"}, {".github/scripts/ci_toolchain_inputs.py"}, id="ci-toolchain-script-vs-inputs"),
    pytest.param({".github/workflows/ci-tests.yml"}, {".github/scripts/ci_toolchain.sh"}, id="ci-tests-vs-ci-toolchain"),
    pytest.param({".github/scripts/hosted_ci.py"}, {".github/workflows/ci-toolchain.yml"}, id="hosted-ci-vs-ci-toolchain"),
    pytest.param({".github/privacy-identities.json"}, {"scripts/build_web.py"}, id="global-privacy-identities-vs-web-build"),
    pytest.param({".github/privacy-pr-openers.json"}, {"scripts/manage.py"}, id="global-privacy-pr-openers-vs-db-manage"),
    pytest.param({".github/workflows/push-privacy.yml"}, {".github/privacy-identities.json"}, id="push-privacy-vs-identities"),
    pytest.param({".github/workflows/push-privacy.yml"}, {"scripts/privacy_check.py"}, id="push-privacy-vs-global-privacy-check"),
    pytest.param({"scripts/scan_public_image.py"}, {"scripts/privacy_check.py"}, id="image-scan-vs-global-privacy-check"),
    pytest.param({"scripts/scan_public_image.py"}, {IMAGE}, id="image-scan-vs-image-yml"),
    pytest.param({".github/scripts/red_sweep_bug.py"}, {SWEEP}, id="red-sweep-bug-vs-sweep-yml"),
    pytest.param({".github/scripts/workflow_privacy.py"}, {"scripts/build_web.py"}, id="global-workflow-privacy-vs-web-build"),
    pytest.param({".github/scripts/quarantine_evidence.py"}, {"scripts/build_web.py"}, id="global-quarantine-evidence-vs-web-build"),
    pytest.param({".github/scripts/shard_features.py"}, {"scripts/build_web.py"}, id="global-shard-features-vs-web-build"),
    pytest.param({".github/workflows/conflict-cancel.yml"}, {".github/scripts/conflict_cancel.py"}, id="conflict-cancel-yml-vs-script"),
    pytest.param({".github/workflows/dependency-graph.yml"}, {".github/scripts/dependency_snapshot.py"}, id="dependency-graph-yml-vs-script"),
    pytest.param({".github/workflows/weighted-scheduler-benchmark.yml"}, {"scripts/benchmark_scheduler_build.py"}, id="benchmark-yml-vs-script"),
    pytest.param({".github/scripts/trusted_verdict.py"}, {"scripts/manage.py"}, id="global-trusted-verdict-vs-manage"),
    pytest.param({".github/scripts/unknown_new_control.py"}, {"scripts/build_web.py"}, id="unknown-control-fails-closed-global"),
])
def test_expanded_coupled_control_domains_require_retest(control_ranges, monkeypatch, changed, landed):
    monkeypatch.setattr(policy, "control_inventory", lambda base: {
        "helpers": {"scripts/privacy_check.py", "scripts/system_command.py"},
        "product_imports": set(),
    })
    control_ranges.update({PR: changed, DEV: landed})
    with pytest.raises(ValueError, match="merge main and push"):
        verdict.require_current_base(BASE, PR, "main")


def test_control_domains_guard_core_global_modules_and_tracked_paths():
    import ast

    core_global = (
        ".github/workflows/ci.yml",
        ".github/workflows/ci-tests.yml",
        ".github/workflows/working-policy.yml",
        ".github/workflows/main-guard.yml",
        ".github/workflows/ci-toolchain.yml",
        ".github/workflows/ci-toolchain-proof.yml",
        ".github/scripts/ci_toolchain.sh",
        ".github/scripts/ci_toolchain_inputs.py",
        ".github/ci-toolchain-trivy-ignore.yaml",
        ".github/privacy-identities.json",
        ".github/privacy-pr-openers.json",
        ".github/scripts/trusted_verdict.py",
        ".github/scripts/trusted_ci.py",
        ".github/scripts/hosted_ci.py",
        ".github/scripts/working_policy.py",
        ".github/scripts/node_census.py",
        ".github/scripts/canary_evidence.py",
        ".github/scripts/ci_artifacts.py",
        ".github/scripts/latest_reports.py",
        ".github/scripts/hardening.py",
        ".github/scripts/shard_features.py",
        ".github/scripts/quarantine_evidence.py",
        ".github/scripts/workflow_privacy.py",
        ".github/scripts/release_reuse.py",
        ".github/scripts/stale_evidence.py",
        ".github/scripts/ci_toolchain_checks.py",
        ".github/scripts/pytest_ci.py",
        "scripts/affected_tests.py",
        "scripts/privacy_check.py",
        "scripts/system_command.py",
        "tests/conftest.py",
        "tests/quarantine.py",
        "tests/test_readme_empty.py",
        "ci/make_known_failures.py",
        "ci/quarantine_registry.py",
        "ci/known-skips.json",
        "ci/removed-tests.json",
        "ci/hosted-durations.json",
        "ci/bootstrap-settings.json",
        ".github/ci-timings.json",
        ".github/ci-settings.json",
    )
    for path in core_global:
        assert verdict.CONTROL_DOMAINS.get(path, "global") == "global", f"{path} must stay global"

    for path, domain in verdict.CONTROL_DOMAINS.items():
        target = ROOT / path
        assert target.is_file() and not target.is_symlink(), f"CONTROL_DOMAINS entry missing or symlink: {path}"
        assert isinstance(domain, str) and domain and domain != "global", f"Invalid domain for {path}: {domain!r}"

    # Prove zero executable/import/path cross-references between distinct non-global domains.
    # ci/review_required_paths.txt is a declarative path-glob review list read from main, not an executor.
    for src, src_domain in verdict.CONTROL_DOMAINS.items():
        if src == "ci/review_required_paths.txt":
            continue
        text = (ROOT / src).read_text(encoding="utf-8")
        tree = ast.parse(text) if src.endswith(".py") else None
        for dst, dst_domain in verdict.CONTROL_DOMAINS.items():
            if src_domain == dst_domain:
                continue
            assert dst not in text, f"{src} ({src_domain}) references {dst} ({dst_domain})"
            assert Path(dst).name not in text, f"{src} ({src_domain}) names {Path(dst).name} ({dst_domain})"
            if tree is not None and dst.endswith(".py"):
                stem = Path(dst).stem
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        assert not any(a.name == stem or a.name.endswith("." + stem) for a in node.names), (
                            f"{src} ({src_domain}) imports {dst} ({dst_domain})"
                        )
                    elif isinstance(node, ast.ImportFrom):
                        mod = node.module or ""
                        assert not (mod == stem or mod.endswith("." + stem)
                                    or any(a.name == stem for a in node.names)), (
                            f"{src} ({src_domain}) imports {dst} ({dst_domain})"
                        )
