"""Bind a release/* push to an already-verified first-attempt release/* PR verdict for the identical Git tree."""
import argparse
from contextlib import contextmanager
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from zipfile import BadZipFile, ZipFile
from zlib import error as ZipDataError

TRUSTED = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(Path(__file__).resolve().parent), str(TRUSTED / "ci")]
import hosted_ci as hosted
from quarantine_registry import validate_allowance_date
import stale_evidence as evidence
from trusted_ci import output
from trusted_verdict import assert_inventory
import working_policy as policy

CONTROLS = (
    evidence.WORKFLOW,
    evidence.BRANCH_WORKFLOW,
    ".github/workflows/ci-tests.yml",
    ".github/actions",
    ".github/scripts",
    "ci",
    "requirements/policy.lock",
    "scripts/privacy_check.py",
    "scripts/check_agent_context_budget.py",
    "tests/test_readme_empty.py",
)
PROOF = "release-reuse-proof.json"
RECEIPT = "release-reuse-receipt.json"
RECEIPT_PREFIX = "RELEASE_REUSE_RECEIPT_V1 "
ARTIFACT_LOG_MARKER = rb"^\S+Z Release qualification artifact id ([1-9][0-9]*)\r?$"
VERDICT_STEP = "Trusted source/node/canary/allowance verdict"
REVIEW_STEP = "Verify independent critical review verdict"
MERGE_REUSE_STEP = "Verify reused merge-group reports"
RELEASE_REUSE_STEP = "Verify reused release pull-request evidence"
MAX_CANDIDATE_RUNS = 5
READ_ERRORS = (
    BadZipFile,
    ZipDataError,
    KeyError,
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
    AttributeError,
    subprocess.SubprocessError,
)


def log_text(text):
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "ACTIONS_RUNTIME_TOKEN"):
        if token := os.getenv(key):
            text = text.replace(token, "[redacted]")
    text = re.sub(r"(?i)https?://\S+|\b(?:gh[pousr]_|github_pat_)[a-z0-9_]+", "[redacted]", text)
    text = re.sub(r"(?i)\b((?:bearer|basic)\s+|[a-z_]*token\s*[:=]\s*)\S+", r"\1[redacted]", text)
    return " ".join("".join(char if char.isprintable() else " " for char in text).split())


def refusal(error):
    if isinstance(error, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        command = error.cmd
        if isinstance(command, (list, tuple)):
            if tuple(command[:2]) == ("git", "-C"):
                command = ["git", "-C", "<trusted checkout>", *command[3:]]
            command = shlex.join(command)
        status = f"exit {error.returncode}" if isinstance(error, subprocess.CalledProcessError) else f"timed out after {error.timeout}s"
        stderr = error.stderr or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        detail = log_text(stderr)[:240] or "empty"
        return f"{log_text(command)} ({status}, stderr: {detail})"
    if type(error) is ValueError:
        return log_text(str(error))
    return f"{type(error).__name__}: {log_text(str(error))[:240]}"


def git(*args):
    return subprocess.check_output(["git", "-C", str(TRUSTED), *args], stderr=subprocess.PIPE)


@contextmanager
def trusted_policy_git():
    previous = policy.git
    policy.git = git
    try:
        yield
    finally:
        policy.git = previous


def revision(ref):
    return policy.commit(git("rev-parse", ref).decode().strip())


def ensure_object(sha):
    sha = policy.commit(sha)
    try:
        git("cat-file", "-e", sha + "^{commit}")
    except subprocess.CalledProcessError:
        policy.fetch(sha, sha)
    return sha


def controls_digest(rev):
    raw = git("ls-tree", "-r", "-z", rev, "--", *CONTROLS)
    if not raw:
        raise ValueError("Missing trusted control tree for " + rev[:12])
    return hashlib.sha256(raw).hexdigest()


def bind_full_plan(plan, *, sha=None, tree, base, expected_replicas):
    if (plan.get("schema") != 1
            or (sha is not None and plan.get("sha") != sha)
            or plan.get("tree") != tree
            or plan.get("base_sha") != base
            or plan.get("replicas") != expected_replicas
            or plan.get("smoke") is not False
            or "selection" in plan):
        raise ValueError("Expected a full-suite plan bound to the candidate tree and base")
    if "allowance_date" not in plan:
        raise ValueError("Plan lacks a pinned allowance date")
    validate_allowance_date(plan["allowance_date"])
    suites = plan.get("suites")
    if (not isinstance(suites, dict) or set(suites) != {"unit", "browser"}
            or any(not suites[name].get("shards") for name in ("unit", "browser"))):
        raise ValueError("Full-suite plan must include both unit and browser shards")


def record(plan, reports, plan_attempt):
    if os.environ.get("GITHUB_EVENT_NAME") != "pull_request":
        return
    if os.environ.get("GITHUB_RUN_ATTEMPT") != "1":
        raise ValueError("Release reuse proof requires first-attempt PR execution")
    event = policy.event()
    pull = event["pull_request"]
    branch = pull["base"]["ref"]
    if not policy.release_branch(branch):
        return
    if int(plan_attempt) != 1:
        raise ValueError("Release reuse proof requires first-attempt plan")
    with trusted_policy_git():
        candidate = ensure_object(os.environ.get("CANDIDATE_SHA") or os.environ["GITHUB_SHA"])
        head_sha = policy.commit(pull["head"]["sha"])
        base = ensure_object(policy.pr_test_base(event, candidate))
        tree = revision(candidate + "^{tree}")
        bind_full_plan(plan, sha=candidate, tree=tree, base=base, expected_replicas=[1])
        if policy.decode((reports / "verdict.json").read_bytes()).get("passed") is not True:
            raise ValueError("Release PR verdict did not pass")
        trusted_sha = revision("HEAD")
        workflow_sha = ensure_object(os.environ.get("WORKFLOW_SHA") or os.environ["GITHUB_WORKFLOW_SHA"])
        base_controls = controls_digest(base)
        candidate_controls = controls_digest(candidate)
        if base_controls != candidate_controls:
            raise ValueError("Release PR changed control files; full post-merge qualification required")
        proof = {
            "schema": 1,
            "repository": event["repository"]["full_name"],
            "target_branch": branch,
            "sha": candidate,
            "head_sha": head_sha,
            "tree": tree,
            "base_sha": base,
            "run_id": int(os.environ["GITHUB_RUN_ID"]),
            "run_attempt": 1,
            "plan_attempt": 1,
            "plan_sha256": hosted.digest(plan),
            "trusted_sha": trusted_sha,
            "workflow_sha": workflow_sha,
            "trusted_controls_sha256": controls_digest(trusted_sha),
            "workflow_controls_sha256": controls_digest(workflow_sha),
            "release_controls_sha256": base_controls,
        }
    (reports / PROOF).write_text(json.dumps(proof, sort_keys=True) + "\n", encoding="utf-8")


def qualified_pr_run(run, repository, branch):
    if (not isinstance(run, dict)
            or run.get("event") != "pull_request"
            or run.get("path") != evidence.WORKFLOW
            or run.get("status") != "completed"
            or run.get("conclusion") != "success"
            or type(run.get("id")) is not int or run["id"] < 1
            or type(run.get("run_attempt")) is not int or run["run_attempt"] != 1):
        raise ValueError("PR run is not a passing first-attempt CI run")
    repo = run.get("repository") or {}
    head_repo = run.get("head_repository") or {}
    if (repo.get("full_name") != repository or head_repo.get("full_name") != repository
            or repo.get("id") != policy.REPOSITORY or head_repo.get("id") != policy.REPOSITORY):
        raise ValueError("PR run does not belong to this repository")
    head_sha = policy.commit(run["head_sha"])
    pulls = run.get("pull_requests")
    if isinstance(pulls, list) and pulls:
        if not any(isinstance(pr, dict)
                   and (pr.get("base") or {}).get("ref") == branch
                   and (pr.get("head") or {}).get("sha") == head_sha
                   for pr in pulls):
            raise ValueError(f"PR run did not target {branch}")
    return run["id"], head_sha


def verify_candidate_run(run, *, repository, branch, push_sha, push_tree, push_base, push_plan,
                         allowance_date, current_policy_controls, current_workflow_controls,
                         current_release_controls, inventory):
    run_id, pr_head_sha = qualified_pr_run(run, repository, branch)
    jobs = policy.decode(evidence.github_get(repository, f"runs/{run_id}/attempts/1/jobs?per_page=100"))
    gates = [job for job in jobs["jobs"] if job["name"] == "ci-gate"]
    if (jobs["total_count"] != len(jobs["jobs"]) or len(gates) != 1
            or gates[0]["status"] != "completed" or gates[0]["conclusion"] != "success"
            or (gates[0]["run_id"], gates[0]["run_attempt"], gates[0]["head_sha"]) != (run_id, 1, pr_head_sha)):
        raise ValueError("The required PR ci-gate did not complete successfully on attempt 1")
    gate = gates[0]
    if not str(gate.get("started_at") or "").startswith(allowance_date + "T"):
        raise ValueError("PR verdict predates today's allowance evaluation")
    steps = {step["name"]: step["conclusion"] for step in gate.get("steps", [])}
    if (steps.get(VERDICT_STEP) != "success"
            or steps.get(REVIEW_STEP) != "success"
            or steps.get(MERGE_REUSE_STEP) not in (None, "skipped")
            or steps.get(RELEASE_REUSE_STEP) not in (None, "skipped")):
        raise ValueError("PR ci-gate did not pass both trusted verdict and independent review")

    gate_id = gate["id"]
    if type(gate_id) is not int or gate_id < 1:
        raise ValueError("Invalid PR gate job id")
    log = evidence.github_get(repository, f"jobs/{gate_id}/logs", raw=True)
    recorded_ids = policy.re.findall(ARTIFACT_LOG_MARKER, log, policy.re.M)
    artifacts = list(evidence.run_artifacts(repository, run))
    qualification = [a for a in artifacts if a["name"] == "known-failures-candidate-1"]
    if (len(recorded_ids) != 1 or len(qualification) != 1
            or qualification[0]["id"] != int(recorded_ids[0])):
        raise ValueError("PR qualification artifact differs from the trusted gate upload")

    with evidence.qualification_archive(repository, run, qualification) as archive:
        names = archive.namelist()
        if (len(names) != len(set(names))
                or any(not policy.re.fullmatch(r"[a-z][a-z0-9.-]*\.json", name) for name in names)
                or sum(member.file_size for member in archive.infolist()) > 8_000_000):
            raise ValueError("Invalid PR qualification archive")
        reports = {name: archive.read(name) for name in names}
    if PROOF not in reports or "verdict.json" not in reports:
        raise ValueError("PR qualification archive lacks proof or verdict")
    proof = policy.decode(reports[PROOF])
    verdict = policy.decode(reports["verdict.json"])
    if (proof.get("schema") != 1
            or proof.get("repository") != repository
            or proof.get("target_branch") != branch
            or (proof.get("run_id"), proof.get("run_attempt"), proof.get("plan_attempt")) != (run_id, 1, 1)
            or proof.get("head_sha") != pr_head_sha
            or proof.get("tree") != push_tree
            or proof.get("base_sha") != push_base
            or verdict.get("passed") is not True):
        raise ValueError("PR verdict evidence differs from the landed release tree, base or branch")

    if (proof.get("trusted_controls_sha256") != current_policy_controls
            or proof.get("workflow_controls_sha256") != current_workflow_controls
            or proof.get("release_controls_sha256") != current_release_controls):
        raise ValueError("Trusted or release controls changed since the PR run")

    plans = [row for row in artifacts if row["name"] == "ci-plan-1"]
    if len(plans) != 1:
        raise ValueError("Expected one original PR plan artifact")
    with ZipFile(BytesIO(evidence.artifact_bytes(repository, run, plans[0]))) as archive:
        if archive.namelist() != ["shard-plan.json"] or archive.infolist()[0].file_size > 2_000_000:
            raise ValueError("Invalid PR plan archive")
        pr_plan = policy.decode(archive.read("shard-plan.json"))
    pr_sha = policy.commit(proof["sha"])
    bind_full_plan(pr_plan, sha=pr_sha, tree=push_tree, base=push_base, expected_replicas=[1])
    if (proof.get("plan_sha256") != hosted.digest(pr_plan)
            or pr_plan.get("inventory_sha256") != push_plan.get("inventory_sha256")
            or pr_plan.get("duration_sha256") != push_plan.get("duration_sha256")
            or pr_plan.get("allowance_date") != allowance_date):
        raise ValueError("PR plan seal, allowance date or planner inputs differ")

    for plan in (pr_plan, push_plan):
        assert_inventory(plan, inventory, {suite: len(row["shards"]) for suite, row in plan["suites"].items()})

    # Re-read the run to prevent TOCTOU drift between initial check and artifact verification.
    current = policy.decode(evidence.github_get(repository, f"runs/{run_id}"))
    qualified_pr_run(current, repository, branch)
    if (current["id"], current["run_attempt"], current["head_sha"], current["workflow_id"]) != (
            run_id, 1, pr_head_sha, run["workflow_id"]):
        raise ValueError("PR run changed while reading evidence")

    receipt = {
        "schema": 1,
        "mode": "release-pr-identical-tree-reuse",
        "repository": repository,
        "branch": branch,
        "push_sha": push_sha,
        "push_tree": push_tree,
        "base_sha": push_base,
        "push_run_id": int(os.environ["GITHUB_RUN_ID"]),
        "push_run_attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
        "reused_pr_run_id": run_id,
        "reused_pr_run_attempt": 1,
        "reused_pr_gate_job_id": gate_id,
        "reused_pr_head_sha": pr_head_sha,
        "reused_pr_sha": pr_sha,
        "reused_pr_plan_sha256": proof["plan_sha256"],
        "trusted_controls_sha256": current_policy_controls,
        "workflow_controls_sha256": current_workflow_controls,
        "release_controls_sha256": current_release_controls,
    }
    return f"{run_id}:1", reports, receipt


def verified_reports(push_plan, required_run=None):
    if os.getenv("GITHUB_EVENT_NAME") != "push":
        return None
    ref = os.getenv("GITHUB_REF", "")
    if not ref.startswith("refs/heads/"):
        return None
    branch = ref.removeprefix("refs/heads/")
    if not policy.release_branch(branch):
        return None
    event = policy.event()
    with trusted_policy_git():
        sha = ensure_object(os.environ.get("CANDIDATE_SHA") or os.environ["GITHUB_SHA"])
        base = ensure_object(policy.push_base(event, branch, sha))
        if (event.get("ref") != ref or event.get("after") != sha
                or any(event.get(key) is not False for key in ("created", "deleted", "forced"))):
            raise ValueError("Expected a non-forced push onto an existing release branch")
        tree = revision(sha + "^{tree}")
        bind_full_plan(push_plan, sha=sha, tree=tree, base=base, expected_replicas=push_plan.get("replicas"))
        if push_plan["replicas"] not in ([1], [1, 2]):
            raise ValueError("Unexpected replica configuration for release push plan")
        allowance_date = push_plan["allowance_date"]

        current_policy_controls = controls_digest(revision("HEAD"))
        workflow_sha = ensure_object(os.environ.get("WORKFLOW_SHA") or os.environ["GITHUB_WORKFLOW_SHA"])
        current_workflow_controls = controls_digest(workflow_sha)
        base_controls = controls_digest(base)
        push_controls = controls_digest(sha)
        if base_controls != push_controls:
            raise ValueError("Release push changed control files; full post-merge qualification required")

        repository = event["repository"]["full_name"]
        inventory = git("ls-tree", "-r", "-z", sha, "--", "tests")
    common = dict(
        repository=repository,
        branch=branch,
        push_sha=sha,
        push_tree=tree,
        push_base=base,
        push_plan=push_plan,
        allowance_date=allowance_date,
        current_policy_controls=current_policy_controls,
        current_workflow_controls=current_workflow_controls,
        current_release_controls=base_controls,
        inventory=inventory,
    )

    if required_run is not None:
        match = re.fullmatch(r"([1-9][0-9]*):1", required_run)
        if not match:
            raise ValueError("Required release reuse run must be a first-attempt PR run (<id>:1)")
        run_id = int(match[1])
        run = policy.decode(evidence.github_get(repository, f"runs/{run_id}"))
        return verify_candidate_run(run, **common)

    response = policy.decode(evidence.github_get(
        repository, "workflows/ci.yml/runs?event=pull_request&status=completed&per_page=100"
    ))
    runs = response.get("workflow_runs")
    if not isinstance(runs, list):
        raise ValueError("Invalid workflow runs response")

    candidates = []
    for run in runs:
        try:
            qualified_pr_run(run, repository, branch)
        except (ValueError, KeyError, TypeError):
            continue
        candidates.append(run)
    if not candidates:
        raise ValueError(f"No passing first-attempt PR CI run targeting {branch}")

    last_reason = f"No matching identical-tree PR CI run for {branch}"
    for run in candidates[:MAX_CANDIDATE_RUNS]:
        try:
            return verify_candidate_run(run, **common)
        except READ_ERRORS as error:
            last_reason = refusal(error)
    raise ValueError(last_reason)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--reports", type=Path)
    parser.add_argument("--record-attempt")
    parser.add_argument("--require-run")
    args = parser.parse_args()
    try:
        plan = policy.decode(args.plan.read_bytes())
        if args.record_attempt:
            record(plan, args.reports, args.record_attempt)
            return
        found = verified_reports(plan, args.require_run)
    except READ_ERRORS as error:
        reason = refusal(error)
        if args.record_attempt:
            message = f"Release reuse proof could not be recorded ({reason})"
        elif args.require_run is not None:
            raise SystemExit("Release reuse verification failed: " + reason) from None
        else:
            message = f"Release PR proof unavailable ({reason}); running the full suites"
        print("::notice::" + message.replace("%", "%25"))
        return
    if args.require_run is not None:
        if found is None:
            raise SystemExit("Release reuse is only valid for a release/* branch push")
        identity, reports, receipt = found
        args.reports.mkdir(parents=True, exist_ok=True)
        for name, raw in reports.items():
            (args.reports / name).write_bytes(raw)
        (args.reports / RECEIPT).write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(RECEIPT_PREFIX + json.dumps(receipt, sort_keys=True, separators=(",", ":")), flush=True)
        url = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{identity.split(':')[0]}"
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
            print(
                f"Reused verified identical-tree [release PR CI]({url}) "
                f"(run and attempt {identity}, tree `{receipt['push_tree'][:12]}`).",
                file=summary,
            )
    elif found is not None:
        output({"run": found[0]})


if __name__ == "__main__":
    main()
