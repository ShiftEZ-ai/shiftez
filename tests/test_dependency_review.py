"""Dependency review runs independently on every pull request with read-only access."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import job_pool
import workflow_privacy


WORKFLOW = job_pool.WORKFLOWS / "dependency-review.yml"


def test_dependency_review_cancels_only_superseded_runs_of_the_same_pr():
    workflow = job_pool.load(WORKFLOW)
    assert workflow["on"] == {"pull_request": {}}
    assert workflow["name"] == "Dependency review"
    assert workflow["concurrency"] == {
        "group": "${{ github.workflow }}-${{ github.event_name == 'pull_request' && github.ref || github.run_id }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }


def test_dependency_review_is_read_only_hosted_and_pinned():
    workflow = workflow_privacy.check(WORKFLOW.read_text(encoding="utf-8"))
    assert workflow["permissions"] == {"contents": "read"}
    job, = workflow["jobs"].values()
    assert not {"permissions", "if", "continue-on-error"} & job.keys()
    assert job["runs-on"] == "ubuntu-24.04"
    guard, checkout, review = job["steps"]
    assert guard == workflow_privacy.HOSTED_STEP
    ci = job_pool.load(job_pool.WORKFLOWS / "ci.yml")
    assert {checkout["uses"]} == {
        step["uses"] for job in ci["jobs"].values() for step in job.get("steps", [])
        if step.get("uses", "").startswith("actions/checkout@")
    }
    assert checkout["with"]["persist-credentials"] == "false"
    assert review == {"uses": "actions/dependency-review-action@bbc44d14a204704ccc493733616cd1e93a0321ec"}


def test_dependency_review_fits_the_job_pool_and_timeout_budget():
    assert job_pool.worst_case(WORKFLOW) == 1 <= job_pool.pool()
    job, = job_pool.load(WORKFLOW)["jobs"].values()
    # Keep the default cap until hosted timings cover this job.
    assert job["timeout-minutes"] == "10"
