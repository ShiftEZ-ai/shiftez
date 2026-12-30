"""Static guards for credentialed agent_access workflow jobs."""

import re
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
CI_WORKFLOW = ROOT / ".github/workflows/ci.yml"
RELEASE_WORKFLOW = ROOT / ".github/workflows/release.yml"
PROBE_SCRIPT = re.compile(r"\bpython(?:3(?:\.\d+)?)?\s+(scripts/[A-Za-z0-9_.-]+\.py)\b")


def workflow(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def checkout_step(job):
    return next(step for step in job["steps"] if "actions/checkout@" in step.get("uses", ""))


def test_ci_agent_access_is_never_scheduled_for_untrusted_events():
    job = workflow(CI_WORKFLOW)["jobs"]["agent_access"]
    condition = job["if"]
    assert "pull_request" not in condition
    assert "merge_group" not in condition
    assert all(event in condition for event in ("push", "schedule"))
    assert "workflow_dispatch" not in condition

    checkout = checkout_step(job)
    ref = checkout["with"]["ref"]
    assert "github.sha" in ref and "github.event.repository.default_branch" in ref
    assert "github.event.pull_request" not in ref


def test_workflow_dispatch_cannot_start_credentialed_agent_access():
    ci_job = workflow(CI_WORKFLOW)["jobs"]["agent_access"]
    release_job = workflow(RELEASE_WORKFLOW)["jobs"]["agent_access"]
    assert "workflow_dispatch" not in ci_job["if"]
    assert "github.event_name == 'push'" in release_job["if"]
    assert "workflow_dispatch" not in release_job["if"]


def test_every_credentialed_agent_access_checkout_is_trusted():
    for path in (CI_WORKFLOW, RELEASE_WORKFLOW):
        job = workflow(path)["jobs"]["agent_access"]
        env = job["env"]
        assert job["permissions"] == {"contents": "read"}
        assert "AGENT_ACCESS_USERNAME" in env and "AGENT_ACCESS_PASSWORD" in env
        assert not any(name.startswith(("PRIVATE_DEPLOY_", "DEPLOY_TAILSCALE_")) for name in env)
        ref = checkout_step(job)["with"]["ref"]
        assert "github.sha" in ref and "github.event.repository.default_branch" in ref
        assert "github.event.pull_request" not in ref


def test_every_enabled_agent_access_probe_script_exists():
    for path in (CI_WORKFLOW, RELEASE_WORKFLOW):
        job = workflow(path)["jobs"]["agent_access"]
        scripts = {
            script
            for step in job["steps"]
            for script in PROBE_SCRIPT.findall(step.get("run", ""))
        }
        assert scripts, f"{path} must invoke an agent access probe"
        missing = [script for script in scripts if not (ROOT / script).is_file()]
        assert not missing, f"{path} invokes missing probe scripts: {missing}"


def test_ci_gate_accepts_agent_access_skip_only_for_untrusted_events():
    gate = workflow(CI_WORKFLOW)["jobs"]["ci-gate"]
    assert "agent_access" in gate["needs"]
    script = next(step["run"] for step in gate["steps"] if step.get("name") == "Verify required checks succeeded")
    assert '"$EVENT_NAME" == pull_request || "$EVENT_NAME" == merge_group || "$EVENT_NAME" == workflow_dispatch' in script
    assert '[[ "$AGENT_ACCESS_RESULT" == skipped ]]' in script
    assert '[[ "$AGENT_ACCESS_RESULT" == success ]]' in script
