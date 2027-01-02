"""Unit tests for .github/workflows/codeql.yml contracts, concurrency, and overlay cache pruning."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github/workflows/codeql.yml"


def _load_workflow() -> dict:
    raw = WORKFLOW_PATH.read_bytes()
    assert b"\r" not in raw, "codeql.yml must use LF line endings"
    return yaml.safe_load(raw.decode("utf-8"))


def test_codeql_workflow_triggers_permissions_concurrency_and_pinning():
    workflow = _load_workflow()
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers) == {"push", "pull_request", "schedule", "workflow_dispatch"}
    assert triggers["push"] == {"branches": ["main", "release/*"]}
    assert triggers["pull_request"] == {"branches": ["main", "release/*"]}
    assert len(triggers["schedule"]) == 1 and "cron" in triggers["schedule"][0]

    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"] == {
        "group": "codeql-${{ github.event_name }}-${{ github.ref }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }

    jobs = workflow["jobs"]
    assert set(jobs) == {"analyze", "prune-overlay-caches"}

    analyze = jobs["analyze"]
    assert analyze["if"] == "vars.CODEQL_ADVANCED_SETUP == 'true'"
    assert analyze["runs-on"] == "ubuntu-24.04"
    assert isinstance(analyze["timeout-minutes"], int) and 30 <= analyze["timeout-minutes"] <= 60
    assert analyze["permissions"] == {
        "security-events": "write",
        "actions": "read",
        "contents": "read",
    }
    assert analyze["strategy"]["fail-fast"] is False
    assert analyze["strategy"]["matrix"]["include"] == [
        {"language": "actions", "build-mode": "none"},
        {"language": "javascript-typescript", "build-mode": "none"},
        {"language": "python", "build-mode": "none"},
    ]

    steps = analyze["steps"]
    assert len(steps) == 3
    for step in steps:
        assert re.fullmatch(
            r"(actions/checkout|github/codeql-action/(init|analyze))@[0-9a-f]{40}",
            step["uses"],
        ), step["uses"]
    assert steps[0]["with"] == {"persist-credentials": False}
    assert steps[1]["with"] == {
        "languages": "${{ matrix.language }}",
        "build-mode": "${{ matrix.build-mode }}",
    }
    assert steps[2]["with"] == {"category": "/language:${{ matrix.language }}"}

    prune = jobs["prune-overlay-caches"]
    assert prune["needs"] == "analyze"
    assert prune["runs-on"] == "ubuntu-24.04"
    assert isinstance(prune["timeout-minutes"], int) and 1 <= prune["timeout-minutes"] <= 10
    assert prune["permissions"] == {"actions": "write"}
    assert "pull_request" not in prune["if"]
    assert "refs/heads/main" in prune["if"]
    assert "vars.CODEQL_ADVANCED_SETUP == 'true'" in prune["if"]
    assert prune["steps"][0]["continue-on-error"] is True
    assert "${{" not in prune["steps"][0]["run"]


@pytest.mark.parametrize(
    ("event_name", "ref", "expected_group", "expected_cancel"),
    [
        ("push", "refs/heads/main", "codeql-push-refs/heads/main", False),
        ("push", "refs/heads/release/v0.1.9", "codeql-push-refs/heads/release/v0.1.9", False),
        ("pull_request", "refs/pull/42/merge", "codeql-pull_request-refs/pull/42/merge", True),
        ("schedule", "refs/heads/main", "codeql-schedule-refs/heads/main", False),
        ("workflow_dispatch", "refs/heads/main", "codeql-workflow_dispatch-refs/heads/main", False),
    ],
)
def test_codeql_concurrency_expression_semantics(event_name, ref, expected_group, expected_cancel):
    concurrency = _load_workflow()["concurrency"]
    group = concurrency["group"].replace("${{ github.event_name }}", event_name).replace("${{ github.ref }}", ref)
    assert group == expected_group
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert (event_name == "pull_request") is expected_cancel


def test_codeql_prune_overlay_caches_keeps_newest_per_language_only(tmp_path):
    """Run the real inline prune step against a synthetic gh CLI to verify exact retention & safety."""
    prune_step = _load_workflow()["jobs"]["prune-overlay-caches"]["steps"][0]

    caches = [
        # Python on main: 4 entries -> keep newest 2 (ids 104, 103), delete 102, 101
        {
            "id": 101,
            "key": "codeql-overlay-base-database-2-d953d79b74456ce0-python-2.27.7-aaa-1-1",
            "ref": "refs/heads/main",
            "created_at": "2027-01-02T07:00:00Z",
            "size_in_bytes": 630_000_000,
        },
        {
            "id": 102,
            "key": "codeql-overlay-base-database-2-d953d79b74456ce0-python-2.27.7-bbb-2-1",
            "ref": "refs/heads/main",
            "created_at": "2027-01-02T07:10:00Z",
            "size_in_bytes": 635_000_000,
        },
        {
            "id": 103,
            "key": "codeql-overlay-base-database-2-1111111111111111-python-2.27.7-ccc-3-1",
            "ref": "refs/heads/main",
            "created_at": "2027-01-02T07:20:00Z",
            "size_in_bytes": 632_000_000,
        },
        {
            "id": 104,
            "key": "codeql-overlay-base-database-2-1111111111111111-python-2.27.7-ddd-4-1",
            "ref": "refs/heads/main",
            "created_at": "2027-01-02T07:30:00Z",
            "size_in_bytes": 634_000_000,
        },
        # JavaScript on main: 3 entries -> keep newest 2 (ids 203, 202), delete 201
        {
            "id": 201,
            "key": "codeql-overlay-base-database-2-c801913f1ee29663-javascript-2.27.7-aaa-1-1",
            "ref": "refs/heads/main",
            "created_at": "2027-01-02T07:05:00Z",
            "size_in_bytes": 335_000_000,
        },
        {
            "id": 202,
            "key": "codeql-overlay-base-database-2-c801913f1ee29663-javascript-2.27.7-bbb-2-1",
            "ref": "refs/heads/main",
            "created_at": "2027-01-02T07:15:00Z",
            "size_in_bytes": 336_000_000,
        },
        {
            "id": 203,
            "key": "codeql-overlay-base-database-2-2222222222222222-javascript-2.27.7-ccc-3-1",
            "ref": "refs/heads/main",
            "created_at": "2027-01-02T07:25:00Z",
            "size_in_bytes": 337_000_000,
        },
        # Non-main ref must never be deleted
        {
            "id": 301,
            "key": "codeql-overlay-base-database-2-d953d79b74456ce0-python-2.27.7-rel-1-1",
            "ref": "refs/heads/release/v0.1.9",
            "created_at": "2027-01-01T00:00:00Z",
            "size_in_bytes": 630_000_000,
        },
        # Non-CodeQL CI caches must never be deleted
        {
            "id": 401,
            "key": "playwright-chromium-Linux-X64-1.64.1",
            "ref": "refs/heads/main",
            "created_at": "2026-12-22T07:40:00Z",
            "size_in_bytes": 315_000_000,
        },
    ]

    fixture = tmp_path / "caches.jsonl"
    fixture.write_text("\n".join(json.dumps(item) for item in caches) + "\n", encoding="utf-8")
    deletes_log = tmp_path / "deletes.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_gh = fake_bin / "gh"
    fake_gh.write_text(
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        'if [[ "$*" == *"--method DELETE"* ]]; then\n'
        '  echo "$*" >> "$DELETES_LOG"\n'
        "  exit 0\n"
        "fi\n"
        'cat "$CACHES_FIXTURE"\n',
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "GH_TOKEN": "synthetic",
        "GITHUB_REPOSITORY": "ShiftEZ-ai/shiftez",
        "KEEP_PER_LANGUAGE": "2",
        "TARGET_REF": "refs/heads/main",
        "CACHES_FIXTURE": str(fixture),
        "DELETES_LOG": str(deletes_log),
    }
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", prune_step["run"]],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    deleted_calls = deletes_log.read_text(encoding="utf-8").splitlines()
    assert deleted_calls == [
        "api --method DELETE repos/ShiftEZ-ai/shiftez/actions/caches/201",
        "api --method DELETE repos/ShiftEZ-ai/shiftez/actions/caches/102",
        "api --method DELETE repos/ShiftEZ-ai/shiftez/actions/caches/101",
    ]
    assert "Pruned 3 stale CodeQL overlay caches (1600.0 MB reclaimed); kept up to 2/language." in result.stdout
