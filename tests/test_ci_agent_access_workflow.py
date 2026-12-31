"""The candidate runs only synthetic checks. Hosted credentials stay outside public workflows."""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_agent_check_has_no_public_credential_path():
    for filename in ("ci.yml", "release.yml"):
        source = (ROOT / ".github/workflows" / filename).read_text(encoding="utf-8")
        assert "AGENT_ACCESS_" not in source
        workflow = yaml.safe_load(source)
        assert "pull_request_target" not in workflow[True]
        assert all("environment" not in job for job in workflow["jobs"].values())


def test_staging_candidate_uses_the_invariant_check_before_dispatch():
    release = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    jobs = release["jobs"]
    job = jobs["agent_access"]
    assert job["needs"] == ["plan-release"]
    assert job["permissions"] == {"contents": "read"}
    assert "secrets" not in str(job) and "github.token" not in str(job)
    assert jobs["plan-release"]["outputs"]["checkout_sha"] == "${{ steps.plan.outputs.checkout_sha }}"
    checkout, verify = job["steps"][:2]
    assert checkout["uses"].startswith("actions/checkout@")
    # Use the event commit. Plan outputs may verify HEAD but must never select the code that runs.
    assert checkout["with"] == {"persist-credentials": False}
    assert verify["env"] == {"CANDIDATE_SHA": "${{ needs.plan-release.outputs.checkout_sha }}"}
    assert "if" not in verify and "continue-on-error" not in verify
    test = "tests/test_agent_access_check.py"
    assert (ROOT / test).is_file()
    assert f"python -m pytest -q {test}" in job["steps"][-1]["run"].splitlines()
    assert "agent_access" in jobs["dispatch-deploy"]["needs"]
