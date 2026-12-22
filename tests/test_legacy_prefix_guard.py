"""Keep the retiring prefix from spreading while existing readers transition."""
import json
import os
from pathlib import Path
import re
import subprocess

import pytest

from scripts.system_command import LEGACY_PREFIX


# It reads every tracked file, so any pull request can break it.
pytestmark = pytest.mark.invariant

ROOT = Path(__file__).resolve().parents[1]
HISTORICAL_MIGRATION = "migrations/versions/0109_fair_share_dials.py"


def count_mismatches(root, baseline):
    result = subprocess.run(
        ["git", "grep", "-a", "-i", "-l", "-z", "-F", "-e", LEGACY_PREFIX,
         "--", "."],
        cwd=root, capture_output=True,
    )
    if result.returncode not in (0, 1):
        raise RuntimeError("Git could not scan tracked files for the legacy prefix")
    needle = LEGACY_PREFIX.lower().encode()
    actual = {}
    for raw in result.stdout.split(b"\0"):
        if raw:
            path = os.fsdecode(raw)
            actual[path] = (root / path).read_bytes().lower().count(needle)
    return {
        path: (baseline.get(path, 0), actual.get(path, 0))
        for path in baseline.keys() | actual.keys()
        if baseline.get(path, 0) != actual.get(path, 0)
    }


def test_tracked_files_stay_within_legacy_prefix_baseline():
    baseline = json.loads(Path(__file__).with_name("legacy_prefix_baseline.json").read_text(encoding="utf-8"))
    mismatches = count_mismatches(ROOT, baseline)
    details = [f"{path}: expected {expected}, found {actual}"
               for path, (expected, actual) in sorted(mismatches.items())]
    assert not mismatches, re.sub(re.escape(LEGACY_PREFIX), "[legacy prefix]", ", ".join(details), flags=re.IGNORECASE)


def test_legacy_prefix_guard_rejects_new_files_and_raised_counts(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
    existing = tmp_path / "existing.txt"
    existing.write_text(LEGACY_PREFIX, encoding="utf-8")
    subprocess.run(["git", "add", "existing.txt"], cwd=tmp_path, check=True, capture_output=True)
    planted = tmp_path / "planted.txt"
    planted.write_text(LEGACY_PREFIX, encoding="utf-8")
    baseline = {"existing.txt": 1}
    assert count_mismatches(tmp_path, baseline) == {}

    subprocess.run(["git", "add", "planted.txt"], cwd=tmp_path, check=True, capture_output=True)
    existing.write_text(f"{LEGACY_PREFIX} {LEGACY_PREFIX.upper()}", encoding="utf-8")
    assert count_mismatches(tmp_path, baseline) == {"existing.txt": (1, 2), "planted.txt": (0, 1)}


def test_landed_migration_counts_are_checked_in_both_directions(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
    migration = tmp_path / HISTORICAL_MIGRATION
    migration.parent.mkdir(parents=True)
    migration.write_text(f"{LEGACY_PREFIX} {LEGACY_PREFIX.upper()}", encoding="utf-8")
    subprocess.run(["git", "add", HISTORICAL_MIGRATION], cwd=tmp_path, check=True, capture_output=True)
    baseline = {HISTORICAL_MIGRATION: 2}
    assert count_mismatches(tmp_path, baseline) == {}

    migration.write_text(f"{LEGACY_PREFIX} {LEGACY_PREFIX} {LEGACY_PREFIX}", encoding="utf-8")
    assert count_mismatches(tmp_path, baseline) == {HISTORICAL_MIGRATION: (2, 3)}
    migration.write_text(LEGACY_PREFIX, encoding="utf-8")
    assert count_mismatches(tmp_path, baseline) == {HISTORICAL_MIGRATION: (2, 1)}
    migration.write_text("no matches", encoding="utf-8")
    assert count_mismatches(tmp_path, baseline) == {HISTORICAL_MIGRATION: (2, 0)}
