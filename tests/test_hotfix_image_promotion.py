from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import image_promotion as promotion


def test_release_source_is_only_selected_for_the_prospective_hotfix():
    assert promotion.release_source_ref("v0.1.2-rc.3", "main") == "refs/heads/release/v0.1.2"
    assert promotion.release_source_ref("v0.1.2", "main") == "refs/heads/release/v0.1.2"
    assert promotion.release_source_ref("v1.2.3-rc.2", "main") == "refs/heads/main"
    with pytest.raises(SystemExit, match="prospective"):
        promotion.release_source_ref("v0.1.2-rc.1", "main")


REPOSITORY = "owner/repo"
COMMIT = "a" * 40
TREE = "b" * 40
HEAD = "c" * 40
PR_MERGE = "f" * 40
BASE_TREE = "d" * 40
BRANCH = "release/v0.1.2"
SOURCE = promotion.SHIPPED_COMMIT


def actions_job(name, commit, run_id, steps):
    return {
        "id": 40, "name": name, "head_sha": commit, "run_id": run_id, "run_attempt": 1,
        "status": "completed", "conclusion": "success",
        "steps": [{"name": name, "conclusion": "success"} for name in steps],
    }


@pytest.mark.parametrize(("fault", "refusal"), [
    (None, None),
    ("no-rules", "lacks required PR"),
    ("wrong-parent", "single squash"),
    ("no-pr", "Expected one merged pull request"),
    ("wrong-target", "Expected one merged pull request"),
    ("wrong-tree", "differs from the reviewed"),
    ("changed-controls", "requires the shipped CI"),
    ("missing-pr-check", "No CI run for this hotfix pull request"),
    ("with-association", None),
    ("missing-reference", "No CI run for this hotfix pull request"),
    ("head-only-association", "reusable workflow reference"),
    ("wrong-pr-number", "No CI run for this hotfix pull request"),
    ("wrong-repository", "reusable workflow reference"),
    ("wrong-reusable-path", "reusable workflow reference"),
    ("wrong-reference-sha", "reusable workflow reference"),
    ("duplicate-reference", "reusable workflow reference"),
    ("wrong-pr-base", "contradicts the hotfix pull request"),
    ("wrong-pr-merge-sha", "event merge commit"),
    ("wrong-pr-merge-base", "event merge commit"),
    ("wrong-pr-merge-head", "event merge commit"),
    ("reversed-pr-merge-parents", "event merge commit"),
    ("wrong-pr-merge-tree", "event merge commit"),
    ("newer-contradiction", "reusable workflow reference"),
    ("skipped-seal", "lacks its required successful steps"),
    ("skipped-review", "lacks its required successful steps"),
])
def test_protected_merge_is_bound_to_the_shipped_commit_and_reviewed_tree(fault, refusal):
    pull = {
        "number": 10, "merge_commit_sha": COMMIT, "merged_at": "2026-01-01T00:00:00Z",
        "base": {"ref": "main" if fault == "wrong-target" else BRANCH, "repo": {"full_name": REPOSITORY}},
        "head": {"sha": HEAD, "ref": "fix", "repo": {"full_name": REPOSITORY}},
    }
    job = actions_job("ci-gate", HEAD, 30, {promotion.PLAN_SEAL_STEP, promotion.TRUSTED_VERDICT,
                                          promotion.REVIEW_VERDICT})
    skipped = {"skipped-review": promotion.REVIEW_VERDICT, "skipped-seal": promotion.PLAN_SEAL_STEP}
    if fault in skipped:
        next(row for row in job["steps"] if row["name"] == skipped[fault])["conclusion"] = "skipped"
    rules = [{"type": "pull_request"}, {"type": "non_fast_forward"}, {"type": "required_status_checks",
              "parameters": {"required_status_checks": [{"context": "ci-gate"}]}}]
    workflow = {
        "ref": "refs/pull/11/merge" if fault == "wrong-pr-number" else "refs/pull/10/merge",
        "path": f"{REPOSITORY}/.github/workflows/ci-tests.yml@{PR_MERGE}",
        "sha": PR_MERGE,
    }
    if fault == "wrong-repository":
        workflow["path"] = workflow["path"].replace(REPOSITORY, "another/repo")
    if fault == "wrong-reusable-path":
        workflow["path"] = workflow["path"].replace("ci-tests.yml", "other.yml")
    if fault == "wrong-reference-sha":
        workflow["sha"] = HEAD
    relation = {"number": 10, "head": {"sha": HEAD},
                "base": {"ref": BRANCH, "sha": COMMIT if fault == "wrong-pr-base" else SOURCE}}
    check = {"id": 30, "path": ".github/workflows/ci.yml", "head_sha": HEAD, "head_branch": "fix",
             "head_repository": {"full_name": REPOSITORY}, "event": "pull_request",
             "created_at": "2026-01-01T00:00:00Z", "run_attempt": 1, "status": "completed", "conclusion": "success",
             "pull_requests": [relation] if fault in {"with-association", "wrong-pr-base", "head-only-association"} else [],
             "referenced_workflows": [workflow]}
    runs = [check]
    if fault == "missing-pr-check":
        runs = []
    if fault in {"missing-reference", "head-only-association"}:
        check["referenced_workflows"] = []
    if fault == "duplicate-reference":
        check["referenced_workflows"].append(workflow)
    if fault == "newer-contradiction":
        runs.append({**check, "id": 31, "referenced_workflows": [{**workflow, "sha": HEAD}]})

    parents = [SOURCE, HEAD]
    if fault == "wrong-pr-merge-base":
        parents[0] = COMMIT
    if fault == "wrong-pr-merge-head":
        parents[1] = COMMIT
    if fault == "reversed-pr-merge-parents":
        parents.reverse()
    control = {"path": ".github/workflows/ci.yml", "type": "blob", "sha": "e" * 40, "mode": "100644"}
    responses = {
        "rules/branches/release%2Fv0.1.2": [] if fault == "no-rules" else rules,
        f"git/commits/{COMMIT}": {
            "sha": COMMIT, "tree": {"sha": TREE}, "parents": [{"sha": HEAD if fault == "wrong-parent" else SOURCE}],
        },
        f"git/commits/{HEAD}": {"sha": HEAD, "tree": {"sha": BASE_TREE if fault == "wrong-tree" else TREE}},
        f"git/commits/{PR_MERGE}": {
            "sha": COMMIT if fault == "wrong-pr-merge-sha" else PR_MERGE,
            "parents": [{"sha": parent} for parent in parents],
            "tree": {"sha": BASE_TREE if fault == "wrong-pr-merge-tree" else TREE},
        },
        f"git/commits/{SOURCE}": {"tree": {"sha": BASE_TREE}},
        f"git/trees/{BASE_TREE}?recursive=1": {"sha": BASE_TREE, "truncated": False, "tree": [control]},
        f"git/trees/{TREE}?recursive=1": {"sha": TREE, "truncated": False, "tree": [
            {**control, "sha": HEAD} if fault == "changed-controls" else control,
        ]},
        f"commits/{COMMIT}/pulls?per_page=100": [[] if fault == "no-pr" else [pull]],
        f"actions/workflows/ci.yml/runs?head_sha={HEAD}&event=pull_request&per_page=100": [
            {"workflow_runs": runs},
        ],
        "actions/runs/30/attempts/1/jobs?per_page=100": [{"jobs": [job]}],
    }

    def api(path, *_):
        return responses[path]

    if refusal is None:
        assert promotion.require_release_merge(api, REPOSITORY, COMMIT) == TREE
    else:
        with pytest.raises(SystemExit, match=refusal):
            promotion.require_release_merge(api, REPOSITORY, COMMIT)


@pytest.mark.parametrize(("fault", "refusal"), [
    (None, None),
    ("wrong-seal", "not a sealed full suite"),
    ("partial", "not a sealed full suite"),
    ("later-attempt", "original full CI attempt"),
    ("missing-shard", "Missing or unexpected shard artifacts"),
    ("wrong-shard-run", "incorrectly bound shard"),
    ("fail", "contains failures, errors, skips or recovered tests"),
    ("error", "contains failures, errors, skips or recovered tests"),
    ("skip", "contains failures, errors, skips or recovered tests"),
    ("recovered", "Unexpected retry evidence"),
])
def test_hotfix_qualification_reads_original_sealed_junit_evidence(monkeypatch, fault, refusal):
    import hashlib
    import json
    import subprocess

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci"))
    import ci_artifacts
    from make_known_failures import digest

    plan = {
        "sha": COMMIT, "tree": TREE, "base_sha": SOURCE, "replicas": [1, 2], "smoke": False,
        "suites": {suite: {"shards": [{"files": [f"tests/test_{suite}.py"]}]} for suite in ("browser", "unit")},
    }
    if fault == "partial":
        plan["selection"] = "affected"
    seal = "0" * 64 if fault == "wrong-seal" else digest(plan)
    job = actions_job("ci-gate", COMMIT, 50, {promotion.PLAN_SEAL_STEP, promotion.TRUSTED_VERDICT})
    monkeypatch.setattr(subprocess, "check_output", lambda *_args, **_kwargs: (
        f"2026-01-01T00:00:00.000Z Plan {seal} tree={TREE}\n".encode()
    ))

    def download(repo, run, destinations, reports, attempt, scratch, unpack):
        assert (repo, run, attempt) == (REPOSITORY, "50", "1")
        plan_dir = destinations["ci-plan-1"]
        plan_dir.mkdir()
        (plan_dir / "shard-plan.json").write_text(json.dumps(plan))
        for suite in plan["suites"]:
            for replica in plan["replicas"]:
                if suite == "browser" and replica == 2 and fault == "missing-shard":
                    continue
                folder = reports / f"ci-test-1-{suite}-1-{replica}"
                folder.mkdir(parents=True)
                node = f"tests/test_{suite}.py::test_synthetic"
                outcome = {"fail": "<failure/>", "error": "<error/>", "skip": "<skipped/>"}.get(fault, "")
                artifacts = {
                    "junit.xml": f'<testsuite><testcase classname="tests.test_{suite}" name="test_synthetic">'
                                 f'{outcome}</testcase></testsuite>',
                    "junit.selection.json": json.dumps([node]),
                    "junit.deselected.json": "[]",
                }
                for name, content in artifacts.items():
                    (folder / name).write_text(content)
                report = {"file": "junit.xml", "exit_code": int(fault in {"fail", "error"}),
                          "sha256": {name: hashlib.sha256(content.encode()).hexdigest()
                                     for name, content in artifacts.items()}}
                if fault == "recovered":
                    report["retry"] = {"file": "junit-retry.xml", "exit_code": 0, "sha256": {}}
                receipt = dict(schema=1, suite=suite, shard=1, replica=replica, sha=COMMIT, tree=TREE,
                               run_id="51" if fault == "wrong-shard-run" else run, run_attempt=attempt,
                               plan_sha256=digest(plan), reports=[report])
                (folder / "shard-receipt.json").write_text(json.dumps(receipt))

    monkeypatch.setattr(ci_artifacts, "download", download)
    attempt = 2 if fault == "later-attempt" else 1
    if refusal is None:
        promotion.require_strict_qualification(REPOSITORY, COMMIT, TREE, 50, attempt, job)
    else:
        with pytest.raises((SystemExit, ValueError), match=refusal):
            promotion.require_strict_qualification(REPOSITORY, COMMIT, TREE, 50, attempt, job)


@pytest.mark.parametrize("fault", [None, "different-sha", "skipped-check", "pending", "failure"])
def test_hotfix_push_privacy_requires_the_exact_successful_scan(fault):
    run = {"id": 31, "run_attempt": 1, "event": "push", "head_branch": BRANCH,
           "head_repository": {"full_name": REPOSITORY}, "head_sha": HEAD if fault == "different-sha" else COMMIT,
           "path": ".github/workflows/push-privacy.yml", "created_at": "2026-01-01T00:00:00Z",
           "status": "in_progress" if fault == "pending" else "completed",
           "conclusion": "failure" if fault == "failure" else "success"}
    job = actions_job("Pushed commit privacy", COMMIT, 31, {"Check every new commit"})
    if fault == "skipped-check":
        job["steps"][0]["conclusion"] = "skipped"
    responses = {
        f"actions/workflows/push-privacy.yml/runs?head_sha={COMMIT}&event=push&per_page=100": [
            {"workflow_runs": [run]},
        ],
        "actions/runs/31/attempts/1/jobs?per_page=100": [{"jobs": [job]}],
    }

    def api(path, *_):
        return responses[path]

    if fault is None:
        promotion.require_release_privacy(api, REPOSITORY, COMMIT)
    else:
        with pytest.raises(SystemExit, match="push privacy|Pushed commit privacy"):
            promotion.require_release_privacy(api, REPOSITORY, COMMIT)
