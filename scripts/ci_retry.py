"""Evidence for the red-main guard's single targeted retry."""

import json
import os
from pathlib import Path


def complete_lists(pages, directory, attempt, plans):
    """Match the latest completed matrix jobs to the lists from this attempt."""
    jobs = [job for page in pages for job in page["jobs"]]
    if not pages or any(page["total_count"] != len(jobs) for page in pages):
        return False
    named = {job["name"]: job for job in jobs}
    if len(named) != len(jobs) or any(named[name]["conclusion"] != "success"
                                      for name in ("Plan", "Static checks", "Build web client")):
        return False
    expected = set()
    for bucket, label in (("tests", "Full suite"), ("browser", "Browser tests")):
        plan = plans[bucket]
        names = {f"{label} ({i}/{len(plan)})": i for i in range(1, len(plan) + 1)}
        if not plan or [row["shard"] for row in plan] != list(names.values()):
            return False
        if {name for name in named if name.startswith(label)} != names.keys():
            return False
        for name, index in names.items():
            job = named[name]
            if job["conclusion"] == "success":
                continue
            if job["conclusion"] != "failure" or job["run_attempt"] != attempt:
                return False
            errors = [step["name"] for step in job["steps"] if step["conclusion"] not in ("success", "skipped")]
            if errors != ["Run shard"]:
                return False
            expected.add(directory / f"failed-nodeids-{bucket}-{index}.txt")
    return bool(expected) and expected == set(directory.iterdir()) and all(
        path.read_text(encoding="utf-8").strip() for path in expected)


def pytest_sessionfinish(session, exitstatus):
    # Only the controller sees every xdist worker's reports. Exit zero alone includes skips and deselections.
    if exitstatus or hasattr(session.config, "workerinput"):
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    passed = [report.nodeid for report in reporter.stats.get("passed", ()) if report.when == "call"]
    expected = Path(os.environ["RUNNER_TEMP"], "failed_nodeids.txt").read_text(encoding="utf-8").splitlines()
    if expected and not reporter.stats.get("skipped") and sorted(passed) == sorted(expected):
        Path(os.environ["CI_RETRY_PROOF"]).touch()


if __name__ == "__main__":
    root = Path(os.environ["RUNNER_TEMP"])
    plans = {key: json.loads(os.environ[f"{key.upper()}_SHARDS"]) for key in ("tests", "browser")}
    pages = json.loads((root / "jobs.json").read_text(encoding="utf-8"))
    raise SystemExit(0 if complete_lists(pages, root / "failed-nodeids", int(os.environ["GITHUB_RUN_ATTEMPT"]), plans) else 1)
