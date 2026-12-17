"""Offline fail-closed regression tests for identical-tree release/* post-merge CI reuse."""
from datetime import date
from email.message import Message
import hashlib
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
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / ".github/scripts"), str(ROOT / "ci")]
import ci_artifacts
import quarantine_registry as registry
import release_reuse as reuse

BASE, PUSH_SHA, PR_MERGE_SHA, PR_HEAD_SHA, TREE, OTHER = (ch * 40 for ch in "abcdef")
TRUSTED_SHA, WORKFLOW_SHA = ("1" * 40, "2" * 40)
REPO = "ShiftEZ-ai/shiftez-clinical"
BRANCH = "release/v1.2.3"
REF = "refs/heads/" + BRANCH
CHECKS_DATE = "2026-01-01"
FILES = [
    "tests/test_alpha.py",
    "tests/test_beta.py",
    "tests/test_browser_alpha.py",
    "tests/test_browser_beta.py",
]


def make_plan(*, sha, tree=TREE, base=BASE, replicas=(1, 2), width=1):
    return {
        "schema": 1,
        "sha": sha,
        "tree": tree,
        "base_sha": base,
        "replicas": list(replicas),
        "smoke": False,
        "allowance_date": CHECKS_DATE,
        "inventory_sha256": reuse.hosted.digest(FILES),
        "duration_sha256": "a" * 64,
        "suites": {
            suite: {"shards": [{"files": names[i::width]} for i in range(width)]}
            for suite, names in (("unit", FILES[:2]), ("browser", FILES[2:]))
        },
    }


def make_archive(files):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name, value in files.items():
            archive.writestr(name, json.dumps(value))
    return buffer.getvalue()


def fake_ls_tree(tag):
    return f"100644 blob {TREE}\t{tag}\0".encode()


def digest_for(tag):
    return hashlib.sha256(fake_ls_tree(tag)).hexdigest()


@pytest.fixture
def packet(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "utc_calendar_date", lambda: date.fromisoformat(CHECKS_DATE))
    repo = {"id": reuse.policy.REPOSITORY, "full_name": REPO, "default_branch": "main"}
    event = {
        "repository": repo,
        "ref": REF,
        "before": BASE,
        "after": PUSH_SHA,
        "created": False,
        "deleted": False,
        "forced": False,
    }
    event_file = tmp_path / "event.json"
    event_file.write_text(json.dumps(event), encoding="utf-8")
    for key, value in {
        "EVENT_NAME": "push",
        "EVENT_PATH": str(event_file),
        "SHA": PUSH_SHA,
        "WORKFLOW_SHA": WORKFLOW_SHA,
        "REF": REF,
        "OUTPUT": str(tmp_path / "output"),
        "STEP_SUMMARY": str(tmp_path / "summary"),
        "SERVER_URL": "https://github.com",
        "REPOSITORY": REPO,
        "RUN_ID": "90",
        "RUN_ATTEMPT": "1",
    }.items():
        monkeypatch.setenv("GITHUB_" + key, value)
    monkeypatch.setenv("CANDIDATE_SHA", PUSH_SHA)
    monkeypatch.setenv("WORKFLOW_SHA", WORKFLOW_SHA)

    push_plan_path = tmp_path / "push-plan.json"
    push_plan = make_plan(sha=PUSH_SHA, replicas=[1, 2], width=1)
    push_plan_path.write_text(json.dumps(push_plan), encoding="utf-8")

    pr_plan = make_plan(sha=PR_MERGE_SHA, replicas=[1], width=2)
    run = {
        "event": "pull_request",
        "conclusion": "success",
        "status": "completed",
        "path": reuse.evidence.WORKFLOW,
        "head_sha": PR_HEAD_SHA,
        "head_branch": "hotfix/fix",
        "repository": repo,
        "head_repository": repo,
        "pull_requests": [{"number": 77, "base": {"ref": BRANCH}, "head": {"sha": PR_HEAD_SHA}}],
        "id": 51,
        "run_attempt": 1,
        "workflow_id": 31,
    }
    proof = {
        "schema": 1,
        "repository": REPO,
        "target_branch": BRANCH,
        "sha": PR_MERGE_SHA,
        "head_sha": PR_HEAD_SHA,
        "tree": TREE,
        "base_sha": BASE,
        "run_id": 51,
        "run_attempt": 1,
        "plan_attempt": 1,
        "trusted_sha": TRUSTED_SHA,
        "workflow_sha": WORKFLOW_SHA,
        "trusted_controls_sha256": digest_for("trusted"),
        "workflow_controls_sha256": digest_for("workflow"),
        "release_controls_sha256": digest_for("release"),
    }
    gate = {
        "name": "ci-gate",
        "status": "completed",
        "conclusion": "success",
        "id": 61,
        "run_id": 51,
        "run_attempt": 1,
        "head_sha": PR_HEAD_SHA,
        "started_at": CHECKS_DATE + "T01:00:00Z",
        "steps": [
            {"name": reuse.VERDICT_STEP, "conclusion": "success"},
            {"name": reuse.REVIEW_STEP, "conclusion": "success"},
        ],
    }
    verdict = {"passed": True}
    source = {
        "id": 51,
        "head_sha": PR_HEAD_SHA,
        "head_branch": run["head_branch"],
        "repository_id": repo["id"],
        "head_repository_id": repo["id"],
    }
    artifacts = [
        {"id": 71, "name": "known-failures-candidate-1", "expired": False, "workflow_run": source},
        {"id": 72, "name": "ci-plan-1", "expired": False, "workflow_run": source},
    ]
    data = {
        "event": event,
        "event_file": event_file,
        "push_plan": push_plan,
        "path": push_plan_path,
        "run": run,
        "pr_plan": pr_plan,
        "proof": proof,
        "gate": gate,
        "verdict": verdict,
        "log": b"2026-01-01T01:05:00.000Z Release qualification artifact id 71\n",
        "artifacts": artifacts,
        "queries": [],
        "controls": {
            TRUSTED_SHA: "trusted",
            WORKFLOW_SHA: "workflow",
            BASE: "release",
            PUSH_SHA: "release",
            PR_MERGE_SHA: "release",
        },
        "trees": {PUSH_SHA: TREE, PR_MERGE_SHA: TREE},
    }

    def api(repository, resource):
        assert repository == REPO
        data["queries"].append(resource)
        listed = [] if data.get("missing_run") else [run]
        responses = {
            "workflows/ci.yml/runs?event=pull_request&status=completed&per_page=100": {
                "total_count": len(listed),
                "workflow_runs": listed,
            },
            "runs/51/attempts/1/jobs?per_page=100": {"total_count": 1, "jobs": [gate]},
            "runs/51/artifacts?per_page=100&page=1": {"artifacts": artifacts},
            "runs/51": run | data.get("readback", {}),
        }
        if resource == "jobs/61/logs":
            return data["log"]
        if resource == "artifacts/71/zip":
            reports = {"verdict.json": verdict, "node-census.json": {"summary": "collect=+0/-0"}}
            if not data.get("missing_proof"):
                reports[reuse.PROOF] = {"plan_sha256": reuse.hosted.digest(pr_plan)} | proof
            return make_archive(reports)
        if resource == "artifacts/72/zip":
            return make_archive({"shard-plan.json": pr_plan})
        return json.dumps(responses[resource]).encode()

    def check_output(argv, *, stderr):
        assert stderr == subprocess.PIPE
        assert argv[:3] == ["git", "-C", str(reuse.TRUSTED)]
        command, *args = argv[3:]
        if command == "cat-file":
            return b""
        if command == "rev-parse":
            ref = args[0]
            if ref == "HEAD":
                return TRUSTED_SHA.encode()
            if ref.endswith("^{tree}"):
                return data["trees"][ref.removesuffix("^{tree}")].encode()
            raise AssertionError(f"unexpected rev-parse {args}")
        if command == "ls-tree":
            assert args[0] == "-r" and args[1] == "-z"
            rev = args[2]
            paths = tuple(args[4:])
            if paths == ("tests",):
                return b"".join(("100644 blob " + TREE + "\t" + name).encode() + b"\0" for name in FILES)
            assert paths == reuse.CONTROLS
            return fake_ls_tree(data["controls"][rev])
        raise AssertionError(f"unexpected git {argv}")

    def open_request(req, *, timeout):
        assert req.get_method() == "GET" and timeout == reuse.evidence.REQUEST_SECONDS
        prefix = f"https://api.github.com/repos/{REPO}/actions/"
        assert req.full_url.startswith(prefix)
        resource = req.full_url.removeprefix(prefix)
        if data.get("api_timeout"):
            raise TimeoutError
        headers = Message()
        if "api_error" in data:
            raise HTTPError(req.full_url, 403, "denied", headers, BytesIO(data["api_error"]))
        return addinfourl(BytesIO(api(REPO, resource)), headers, req.full_url, 200)

    monkeypatch.setattr(reuse.subprocess, "check_output", check_output)
    monkeypatch.setattr(ci_artifacts.request, "build_opener", lambda handler: SimpleNamespace(open=open_request))
    monkeypatch.setattr(ci_artifacts, "sleep", lambda _: None)
    monkeypatch.delenv("GITHUB_API_URL", raising=False)
    monkeypatch.setenv("GH_TOKEN", "synthetic-token")
    return data


def invoke(monkeypatch, packet, *args):
    monkeypatch.setattr(sys, "argv", ["release_reuse.py", str(packet["path"]), *args])
    reuse.main()


def test_identical_tree_release_push_reuses_first_attempt_pr_and_emits_receipt(monkeypatch, tmp_path, packet, capsys):
    invoke(monkeypatch, packet)
    assert (tmp_path / "output").read_text(encoding="utf-8").strip() == "run=51:1"
    assert "runs/51" in packet["queries"]
    packet["queries"].clear()

    reports = tmp_path / "reports"
    invoke(monkeypatch, packet, "--require-run", "51:1", "--reports", str(reports))
    stdout = capsys.readouterr().out.strip()
    assert stdout.startswith(reuse.RECEIPT_PREFIX)
    receipt = json.loads(stdout.removeprefix(reuse.RECEIPT_PREFIX))
    assert receipt["mode"] == "release-pr-identical-tree-reuse"
    assert receipt["branch"] == BRANCH
    assert receipt["push_sha"] == PUSH_SHA
    assert receipt["push_tree"] == TREE
    assert receipt["reused_pr_run_id"] == 51
    assert receipt["reused_pr_run_attempt"] == 1
    assert receipt["reused_pr_gate_job_id"] == 61
    assert json.loads((reports / reuse.RECEIPT).read_bytes()) == receipt
    assert json.loads((reports / "verdict.json").read_bytes())["passed"] is True
    assert "/actions/runs/51" in (tmp_path / "summary").read_text(encoding="utf-8")


@pytest.mark.parametrize(("member", "key", "value", "reason"), [
    ("run", "run_attempt", 2, "No passing first-attempt PR CI run"),
    ("run", "conclusion", "failure", "No passing first-attempt PR CI run"),
    ("run", "conclusion", "cancelled", "No passing first-attempt PR CI run"),
    ("run", "status", "in_progress", "No passing first-attempt PR CI run"),
    ("run", "event", "push", "No passing first-attempt PR CI run"),
    ("run", "event", "schedule", "No passing first-attempt PR CI run"),
    ("run", "event", "workflow_dispatch", "No passing first-attempt PR CI run"),
    ("run", "path", ".github/workflows/other.yml", "No passing first-attempt PR CI run"),
    ("run", "head_repository", {"id": 999, "full_name": "fork/repo"}, "No passing first-attempt PR CI run"),
    ("run", "pull_requests", [{"number": 77, "base": {"ref": "main"}, "head": {"sha": PR_HEAD_SHA}}],
     "No passing first-attempt PR CI run"),
    ("gate", "name", "Main browser sweep / ci-gate", "PR ci-gate did not complete successfully"),
    ("gate", "name", "ci-gate-branch", "PR ci-gate did not complete successfully"),
    ("gate", "name", "Release CI / ci-gate-branch", "PR ci-gate did not complete successfully"),
    ("gate", "conclusion", "failure", "PR ci-gate did not complete successfully"),
    ("gate", "run_attempt", 2, "PR ci-gate did not complete successfully"),
    ("gate", "started_at", "2020-01-01T00:00:00Z", "PR verdict predates today's allowance evaluation"),
    ("gate", "steps", [{"name": reuse.VERDICT_STEP, "conclusion": "success"}],
     "did not pass both trusted verdict and independent review"),
    ("verdict", "passed", False, "PR verdict evidence differs"),
    ("proof", "tree", OTHER, "PR verdict evidence differs"),
    ("proof", "target_branch", "main", "PR verdict evidence differs"),
    ("proof", "target_branch", "release/v9.9.9", "PR verdict evidence differs"),
    ("proof", "plan_sha256", "b" * 64, "PR plan seal"),
    ("proof", "trusted_controls_sha256", "b" * 64, "Trusted or release controls changed"),
    ("proof", "workflow_controls_sha256", "b" * 64, "Trusted or release controls changed"),
    ("proof", "release_controls_sha256", "b" * 64, "Trusted or release controls changed"),
    ("pr_plan", "tree", OTHER, "Expected a full-suite plan"),
    ("pr_plan", "base_sha", OTHER, "Expected a full-suite plan"),
    ("pr_plan", "selection", {"reason": "affected"}, "Expected a full-suite plan"),
    ("pr_plan", "selection", {"reason": "pr-unit-only"}, "Expected a full-suite plan"),
    ("pr_plan", "inventory_sha256", "b" * 64, "PR plan seal"),
    ("pr_plan", "duration_sha256", "b" * 64, "PR plan seal"),
    ("pr_plan", "allowance_date", "2025-12-31", "PR plan seal"),
    ("pr_plan", "suites", {"unit": {"shards": [{"files": FILES[:2]}]}, "browser": {"shards": []}},
     "must include both unit and browser shards"),
    ("pr_plan", "suites", {"unit": {"shards": [{"files": [FILES[0]]}]}, "browser": {"shards": [{"files": FILES[2:]}]}},
     "Candidate plan omits"),
], ids=[
    "non-first-attempt-run",
    "failed-pr-run",
    "cancelled-pr-run",
    "in-progress-pr-run",
    "wrong-event",
    "scheduled-run",
    "manual-run",
    "wrong-workflow",
    "foreign-repo",
    "wrong-target-branch-in-pr-list",
    "scheduled-gate",
    "branch-gate",
    "release-push-gate",
    "failed-gate",
    "non-first-attempt-gate",
    "stale-gate-date",
    "missing-review-step",
    "failed-verdict",
    "mismatched-proof-tree",
    "proof-targeted-main",
    "proof-targeted-other-release",
    "mismatched-plan-digest",
    "changed-trusted-controls",
    "changed-workflow-controls",
    "changed-release-controls",
    "mismatched-plan-tree",
    "mismatched-plan-base",
    "partial-affected-selection",
    "partial-unit-only-selection",
    "mismatched-inventory-digest",
    "mismatched-duration-digest",
    "mismatched-allowance-date",
    "empty-browser-suite",
    "omitted-unit-file",
])
def test_fail_closed_forces_full_suite_on_any_mismatch(monkeypatch, tmp_path, packet, capsys, member, key, value, reason):
    packet[member][key] = value
    invoke(monkeypatch, packet)
    assert not (tmp_path / "output").exists()
    out = capsys.readouterr().out
    assert reason in out and "running the full suites" in out


def test_changed_controls_on_push_commit_forces_full_suite(monkeypatch, tmp_path, packet, capsys):
    assert ".github/workflows/main-browser-sweep.yml" in reuse.CONTROLS
    packet["controls"][PUSH_SHA] = "modified-release-controls"
    invoke(monkeypatch, packet)
    assert not (tmp_path / "output").exists()
    assert "Release push changed control files" in capsys.readouterr().out


def test_changed_trusted_main_controls_forces_full_suite(monkeypatch, tmp_path, packet, capsys):
    packet["controls"][TRUSTED_SHA] = "updated-main-controls"
    invoke(monkeypatch, packet)
    assert not (tmp_path / "output").exists()
    assert "Trusted or release controls changed" in capsys.readouterr().out


@pytest.mark.parametrize(("defect", "reason"), [
    ("missing_run", "No passing first-attempt PR CI run"),
    ("missing_proof", "PR qualification archive lacks proof or verdict"),
    ("api_timeout", "timed out after 60s"),
    ("replaced_artifact", "PR qualification artifact differs from the trusted gate upload"),
    ("readback_attempt", "PR run is not a passing first-attempt CI run"),
])
def test_missing_or_unreadable_metadata_fails_closed(monkeypatch, tmp_path, packet, capsys, defect, reason):
    if defect == "missing_run":
        packet["missing_run"] = True
    elif defect == "missing_proof":
        packet["missing_proof"] = True
    elif defect == "api_timeout":
        packet["api_timeout"] = True
    elif defect == "replaced_artifact":
        packet["log"] = b"2026-01-01T01:05:00.000Z Release qualification artifact id 999\n"
    elif defect == "readback_attempt":
        packet["readback"] = {"run_attempt": 2}
    invoke(monkeypatch, packet)
    assert not (tmp_path / "output").exists()
    assert reason in capsys.readouterr().out


def test_api_error_redacts_tokens_and_fails_closed(monkeypatch, tmp_path, packet, capsys):
    secret = "ghs_" + "z" * 36
    monkeypatch.setenv("GH_TOKEN", secret)
    packet["api_error"] = f"{secret} https://example.test/signed?sig=1".encode()
    invoke(monkeypatch, packet)
    assert not (tmp_path / "output").exists()
    out = capsys.readouterr().out
    assert "running the full suites" in out
    assert secret not in out and "https://example.test" not in out


@pytest.mark.parametrize(("event_name", "ref"), [
    ("push", "refs/heads/main"),
    ("push", "refs/tags/v1.2.3"),
    ("schedule", "refs/heads/main"),
    ("workflow_dispatch", "refs/heads/release/v1.2.3"),
    ("pull_request", "refs/pull/1/merge"),
    ("merge_group", "refs/heads/gh-readonly-queue/main/pr-1"),
])
def test_non_release_push_events_never_skip_or_query_api(monkeypatch, tmp_path, packet, event_name, ref):
    monkeypatch.setenv("GITHUB_EVENT_NAME", event_name)
    monkeypatch.setenv("GITHUB_REF", ref)
    invoke(monkeypatch, packet)
    assert not packet["queries"]
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("flag", ["forced", "created"])
def test_forced_or_new_release_branch_push_fails_closed(monkeypatch, tmp_path, packet, capsys, flag):
    packet["event"][flag] = True
    packet["event_file"].write_text(json.dumps(packet["event"]), encoding="utf-8")
    invoke(monkeypatch, packet)
    assert not (tmp_path / "output").exists()
    assert "Expected a non-forced push onto an existing release branch" in capsys.readouterr().out


def test_require_run_rejects_non_first_attempt_and_writes_no_reports(monkeypatch, tmp_path, packet):
    reports = tmp_path / "reports"
    with pytest.raises(SystemExit, match="first-attempt PR run"):
        invoke(monkeypatch, packet, "--require-run", "51:2", "--reports", str(reports))
    assert not reports.exists()


def test_record_writes_proof_only_for_passing_first_attempt_release_pr(monkeypatch, tmp_path, packet, capsys):
    pr_event = {
        "repository": packet["event"]["repository"],
        "pull_request": {"base": {"ref": BRANCH, "sha": BASE}, "head": {"sha": PR_HEAD_SHA}},
    }
    packet["event_file"].write_text(json.dumps(pr_event), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_RUN_ID", "51")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("CANDIDATE_SHA", PR_MERGE_SHA)
    monkeypatch.setattr(reuse.policy, "pr_test_base", lambda ev, cand: BASE)

    pr_plan_path = tmp_path / "pr-plan.json"
    pr_plan_path.write_text(json.dumps(packet["pr_plan"]), encoding="utf-8")
    packet["path"] = pr_plan_path

    verdict = tmp_path / "verdict.json"
    verdict.write_text('{"passed": false}', encoding="utf-8")
    invoke(monkeypatch, packet, "--record-attempt", "1", "--reports", str(tmp_path))
    assert not (tmp_path / reuse.PROOF).exists()
    assert "Release PR verdict did not pass" in capsys.readouterr().out

    verdict.write_text('{"passed": true}', encoding="utf-8")
    invoke(monkeypatch, packet, "--record-attempt", "1", "--reports", str(tmp_path))
    proof = json.loads((tmp_path / reuse.PROOF).read_bytes())
    assert proof["target_branch"] == BRANCH
    assert proof["tree"] == TREE
    assert proof["run_attempt"] == 1
    assert proof["plan_sha256"] == reuse.hosted.digest(packet["pr_plan"])


def test_ci_gate_producers_step_allows_release_reuse_only_on_release_push(tmp_path):
    workflow = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    step = next(s for s in workflow["jobs"]["ci-gate"]["steps"] if s.get("id") == "producers")
    command, *body, end = step["run"].splitlines()
    assert command == "/usr/bin/python3 -I - <<'PY'" and end == "PY"
    base_needs = {
        "checks": {"result": "success", "outputs": {"release_reuse_run": "51:1"}},
        "fast-static": {"result": "success"},
        "static": {"result": "success"},
        "unit": {"result": "skipped"},
        "pr-unit": {"result": "skipped"},
        "browser": {"result": "skipped"},
    }
    cases = [
        ("push", "refs/heads/release/v1.2.3", base_needs, True),
        ("push", "refs/heads/main", base_needs, False),
        ("pull_request", "refs/heads/release/v1.2.3", base_needs, False),
        ("schedule", "refs/heads/release/v1.2.3", base_needs, False),
        ("workflow_dispatch", "refs/heads/release/v1.2.3", base_needs, False),
        ("push", "refs/heads/release/v1.2.3", base_needs | {"fast-static": {"result": "failure"}}, False),
        ("push", "refs/heads/release/v1.2.3", base_needs | {"static": {"result": "failure"}}, False),
        ("push", "refs/heads/release/v1.2.3", base_needs | {"unit": {"result": "success"}}, False),
    ]
    for index, (event_name, ref, needs, ok) in enumerate(cases):
        env_file = tmp_path / f"env-{index}"
        out_file = tmp_path / f"out-{index}"
        result = subprocess.run(
            [sys.executable, "-I", "-c", "\n".join(body)],
            env={
                **os.environ,
                "GITHUB_EVENT_NAME": event_name,
                "GITHUB_REF": ref,
                "PR_BASE": "",
                "PR_TARGET": "",
                "DEFAULT_BRANCH": "main",
                "NEEDS_JSON": json.dumps(needs),
                "GITHUB_ENV": str(env_file),
                "GITHUB_OUTPUT": str(out_file),
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert (result.returncode == 0) is ok, (event_name, ref, result.stderr)
        if ok:
            assert out_file.read_text(encoding="utf-8").splitlines() == ["run_release_reuse=true"]
