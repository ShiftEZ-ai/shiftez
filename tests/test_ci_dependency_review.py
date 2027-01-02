"""Contract and path-filter tests for .github/workflows/dependency-review.yml."""

from __future__ import annotations

import os
from pathlib import Path
import re

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github/workflows/dependency-review.yml"

# Directories ignored when scanning the working tree for manifests/lockfiles.
_SKIP_DIRS = frozenset({
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".run",
    ".venv",
    "__pycache__",
    "dist",
    "node_modules",
})

# Dependency manifest/lockfile names recognised by GitHub's Dependency Graph
# (and thus scanned by actions/dependency-review-action).
_MANIFEST_NAMES = frozenset({
    "Cargo.lock",
    "Cargo.toml",
    "Gemfile",
    "Gemfile.lock",
    "Pipfile",
    "Pipfile.lock",
    "build.gradle",
    "build.gradle.kts",
    "composer.json",
    "composer.lock",
    "go.mod",
    "go.sum",
    "gradle.lockfile",
    "npm-shrinkwrap.json",
    "package-lock.json",
    "package.json",
    "pnpm-lock.yaml",
    "poetry.lock",
    "pom.xml",
    "pyproject.toml",
    "requirements.txt",
    "setup.cfg",
    "setup.py",
    "uv.lock",
    "yarn.lock",
})


def _load_workflow() -> dict:
    raw = WORKFLOW_PATH.read_bytes()
    assert b"\r" not in raw, "dependency-review.yml must use LF line endings"
    return yaml.safe_load(raw.decode("utf-8"))


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a GitHub Actions path filter glob to an anchored regex."""
    parts: list[str] = ["^"]
    i, length = 0, len(pattern)
    while i < length:
        if pattern.startswith("**/", i):
            # In GitHub Actions filter patterns, `**/` matches zero or more directories.
            parts.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            parts.append(".*")
            i += 2
        elif pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def _matches_paths(rel_path: str, patterns: list[str]) -> bool:
    """Evaluate GitHub Actions `paths:` filter patterns in order."""
    matched = False
    for pattern in patterns:
        if pattern.startswith("!"):
            if matched and _glob_to_regex(pattern[1:]).match(rel_path):
                matched = False
        elif _glob_to_regex(pattern).match(rel_path):
            matched = True
    return matched


def _discover_repo_manifests() -> set[str]:
    """Return all repo-relative dependency manifests, lockfiles, and workflow files."""
    found: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(ROOT):
        rel_dir = Path(dirpath).relative_to(ROOT)
        dirnames[:] = [
            name
            for name in sorted(dirnames)
            if name not in _SKIP_DIRS
            and (rel_dir / name).as_posix() != "tests/fixtures"
        ]
        for filename in sorted(filenames):
            rel = (rel_dir / filename).as_posix() if rel_dir != Path(".") else filename
            if (
                filename in _MANIFEST_NAMES
                or rel.startswith("requirements/")
                or (
                    rel.startswith((".github/workflows/", ".github/actions/"))
                    and filename.endswith((".yml", ".yaml"))
                )
            ):
                found.add(rel)
    return found


def test_dependency_review_workflow_contract_timeout_and_concurrency():
    workflow = _load_workflow()
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers) == {"pull_request"}
    pr_trigger = triggers["pull_request"]
    assert isinstance(pr_trigger, dict)
    paths = pr_trigger.get("paths")
    assert isinstance(paths, list) and paths
    assert "paths-ignore" not in pr_trigger

    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"] == {
        "group": "dependency-review-${{ github.ref }}",
        "cancel-in-progress": True,
    }

    job = workflow["jobs"]["dependency-review"]
    assert job["runs-on"] == "ubuntu-24.04"
    assert isinstance(job["timeout-minutes"], int) and 1 <= job["timeout-minutes"] <= 15
    steps = job["steps"]
    assert steps[0]["uses"].startswith("actions/checkout@")
    assert steps[0]["with"]["persist-credentials"] is False
    assert steps[1]["uses"].startswith("actions/dependency-review-action@")
    for step in steps:
        uses = step["uses"]
        assert re.fullmatch(r"actions/[\w./-]+@[0-9a-f]{40}", uses), uses


def test_dependency_review_paths_cover_every_manifest_lockfile_and_workflow_in_repo():
    workflow = _load_workflow()
    triggers = workflow.get("on", workflow.get(True))
    patterns: list[str] = triggers["pull_request"]["paths"]

    manifests = _discover_repo_manifests()
    expected_present = {
        "pyproject.toml",
        "package.json",
        "package-lock.json",
        "apps/web-v2/package.json",
        "apps/web-v2/package-lock.json",
        "requirements/runtime.lock",
        "requirements/build.lock",
        "requirements/test.lock",
        ".github/workflows/dependency-review.yml",
        ".github/workflows/ci.yml",
    }
    missing = expected_present - manifests
    assert not missing, f"Expected canonical manifests missing: {missing}"

    uncovered = sorted(path for path in manifests if not _matches_paths(path, patterns))
    assert not uncovered, (
        "Every dependency manifest, lockfile, and workflow file must trigger "
        f"dependency-review.yml; uncovered: {uncovered}"
    )


@pytest.mark.parametrize(
    "path",
    [
        "requirements/runtime.lock",
        "requirements/new-ecosystem.lock",
        "pyproject.toml",
        "packages/new-pkg/pyproject.toml",
        "package.json",
        "package-lock.json",
        "apps/web-v2/package.json",
        "apps/web-v2/package-lock.json",
        "apps/future-client/package-lock.json",
        ".github/workflows/dependency-review.yml",
        ".github/workflows/ci.yml",
        ".github/actions/local/action.yml",
    ],
)
def test_dependency_review_paths_trigger_on_manifest_and_workflow_edits(path: str):
    workflow = _load_workflow()
    triggers = workflow.get("on", workflow.get(True))
    patterns: list[str] = triggers["pull_request"]["paths"]
    assert _matches_paths(path, patterns), f"{path!r} should trigger dependency-review"


@pytest.mark.parametrize(
    "path",
    [
        "apps/api/main.py",
        "apps/web/src/app.ts",
        "apps/web-v2/src/main.tsx",
        "packages/domain/cp_sat.py",
        "migrations/versions/0001_initial.py",
        "tests/test_ci_dependency_review.py",
        "README.md",
        "DELIVERY.md",
        # GitHub's Dependency Graph / dependency-review-action does not parse
        # Dockerfiles (only npm, PyPI, and GitHub Actions appear in the repo SBOM).
        "infra/Dockerfile",
        "infra/ci-toolchain.Dockerfile",
    ],
)
def test_dependency_review_paths_skip_non_dependency_changes(path: str):
    workflow = _load_workflow()
    triggers = workflow.get("on", workflow.get(True))
    patterns: list[str] = triggers["pull_request"]["paths"]
    assert not _matches_paths(path, patterns), f"{path!r} should skip dependency-review"


def test_dependency_review_concurrency_isolates_prs_and_cancels_superseded_runs():
    workflow = _load_workflow()
    concurrency = workflow["concurrency"]
    assert concurrency["cancel-in-progress"] is True
    group_template = concurrency["group"]
    pr_10_first = group_template.replace("${{ github.ref }}", "refs/pull/10/merge")
    pr_10_second = group_template.replace("${{ github.ref }}", "refs/pull/10/merge")
    pr_11 = group_template.replace("${{ github.ref }}", "refs/pull/11/merge")
    assert pr_10_first == pr_10_second == "dependency-review-refs/pull/10/merge"
    assert pr_10_first != pr_11
