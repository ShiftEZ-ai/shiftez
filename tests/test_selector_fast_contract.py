"""Fast (<1 s) fail-open contract tests for scripts/affected_tests.py."""
from functools import cache
import json
from pathlib import PurePosixPath
from types import SimpleNamespace

import pytest

from scripts import affected_tests as selector


# Discover the real inventory once at collection. Sharding uses only these names.
REPOSITORY_TESTS = tuple(selector.test_files())


class RepoPath(PurePosixPath):
    """Read-only source tree for the selector's real graph and file readers."""

    files = {
        "packages/__init__.py": "",
        "packages/core.py": "def value():\n    return 1\n",
        "packages/other.py": "def other():\n    return 2\n",
        "apps/__init__.py": "",
        "apps/service.py": "from packages.core import value\n\ndef compute():\n    return value()\n",
        "packages/domain/leaf.py": "value = 1",
        "apps/api/shared.py": "from packages.domain.leaf import value",
        "apps/api/consumer.py": "from apps.api.shared import value",
        "tests/test_first.py": "from apps.api.shared import value",
        "tests/test_second.py": "from apps.api.consumer import value",
        "tests/__init__.py": "",
        "tests/test_service.py": "from apps.service import compute\n\ndef test_compute():\n    assert compute() == 1\n",
        "tests/test_other.py": "from packages.other import other\n\ndef test_other():\n    assert other() == 2\n",
        "changelog.d/inert.md": "Inert release note.\n",
        "unknown_root/unowned.txt": "unmapped\n",
    }

    @cache
    def rglob(self, pattern):
        return tuple(path for path in map(RepoPath, self.files) if self in path.parents and path.match(pattern))

    def is_file(self):
        return str(self) in self.files

    def stat(self):
        return SimpleNamespace(st_mtime_ns=1, st_size=len(self.files[str(self)]))

    def read_text(self, **kwargs):
        return self.files[str(self)]

    def read_bytes(self):
        # CI includes a source digest in the plan.
        assert str(self) == selector.__file__
        return b"selector"


@pytest.fixture
def mini_repo(monkeypatch):
    monkeypatch.setattr(selector, "ROOT", RepoPath())
    monkeypatch.setattr(selector, "TESTS", RepoPath("tests"))
    monkeypatch.setattr(selector, "Path", RepoPath)
    monkeypatch.setattr(selector, "durations", dict)


def test_inert_docs_change_selects_zero_tests_and_skips_shards(mini_repo):
    picked, reason = selector.select_with_reason(["changelog.d/inert.md"])
    assert picked == {"unit": set(), "browser": set()}
    assert reason == ""

    plan = dict(line.split("=", 1) for line in selector.ci(["changelog.d/inert.md"], False, {"unit": 4, "browser": 2}, pr=True))
    assert json.loads(plan["unit_shards"]) == []
    assert json.loads(plan["browser_shards"]) == []
    assert plan["unit_tests"] == ""
    assert plan["browser_tests"] == ""


def test_affected_module_selects_transitive_dependents_only(mini_repo, monkeypatch):
    monkeypatch.setattr(selector, "SMOKE", {"unit": [], "browser": []})

    picked, reason = selector.select_with_reason(["packages/core.py"])
    assert reason == ""
    assert picked["unit"] == {"tests/test_service.py"}
    assert "tests/test_other.py" not in picked["unit"]


@pytest.mark.parametrize("path,expected_prefix,pr", [
    ("pyproject.toml", "shared-foundation:", False),
    ("requirements/test.lock", "shared-foundation:", False),
    ("package-lock.json", "shared-foundation:", False),
    (".github/workflows/ci.yml", "shared-foundation:", False),
    ("tests/conftest.py", "shared-foundation:", False),
    ("unknown_root/unowned.txt", "unknown-owner:", False),
    ("unknown_root/missing.py", "missing-changed-path:", False),
    ("unknown_root/unowned.txt", "unknown-owner:", True),
    ("unknown_root/missing.py", "missing-changed-path:", True),
])
def test_global_config_lockfiles_and_unknown_paths_fail_open_to_full(mini_repo, path, expected_prefix, pr):
    picked, reason = selector.select_with_reason([path], pr=pr)
    assert picked == {"unit": "all", "browser": "all"}
    assert reason.startswith(expected_prefix), reason
    if pr:
        pr_picked, pr_reason = selector.pr_select([path])
        assert pr_picked == {"unit": "all", "browser": "all"}
        assert pr_reason.startswith(expected_prefix), pr_reason


def test_empty_ci_change_list_fails_open_to_full(mini_repo, monkeypatch):
    monkeypatch.setattr(selector, "SMOKE", {"unit": [], "browser": []})

    plan = dict(line.split("=", 1) for line in selector.ci([], True, {"unit": 2, "browser": 1}, pr=True))
    assert json.loads(plan["unit_shards"]) == [1, 2]
    assert json.loads(plan["browser_shards"]) == [1]
    assert plan["unit_tests"] == ""
    assert plan["browser_tests"] == ""
    assert plan["full_fallback_reason"] == "explicit-full"


def test_zero_orphan_tests_and_full_shard_coverage():
    all_tests = REPOSITORY_TESTS
    assert all_tests, "Repository must contain committed tests"
    by_suite = {"unit": [], "browser": []}
    for path in all_tests:
        kind = selector.suite(path)
        assert kind in by_suite, f"Orphan test outside unit/browser suites: {path}"
        by_suite[kind].append(path)

    assert len(by_suite["unit"]) + len(by_suite["browser"]) == len(all_tests)
    known = {path: 1.0 for path in all_tests}
    for kind, count in (("unit", 6), ("browser", 4)):
        expected = set(by_suite[kind])
        only = " ".join(by_suite[kind])
        seen = []
        for index in range(1, count + 1):
            seen.extend(selector.shard(kind, index, count, only=only, known=known))
        assert len(seen) == len(set(seen)), f"Duplicate test across {kind} shards"
        assert set(seen) == expected, f"Orphan or missing {kind} tests across shards"


def test_base_cli_flag_defaults_to_origin_main_and_supports_explicit_ref(mini_repo, monkeypatch):
    # Local main exists, origin/main does not, and the feature branch adds one note.
    def git(command, **kwargs):
        assert kwargs["cwd"] == selector.ROOT
        outputs = {
            ("git", "rev-parse", "--verify", "--quiet", "origin/main^{commit}"): (1, ""),
            ("git", "rev-parse", "--verify", "--quiet", "main^{commit}"): (0, ""),
            ("git", "diff", "--no-renames", "--name-only", "main...HEAD"): (0, "changelog.d/inert.md\n"),
            ("git", "diff", "--no-renames", "--name-only", "HEAD"): (0, ""),
            ("git", "ls-files", "--others", "--exclude-standard"): (0, ""),
        }
        status, output = outputs[tuple(command)]
        return SimpleNamespace(returncode=status, stdout=output)

    monkeypatch.setattr(selector, "subprocess", SimpleNamespace(run=git))
    seen_bases = []
    real_changed_files = selector.changed_files

    def spy_changed_files(base):
        seen_bases.append(base)
        changed = real_changed_files(base)
        assert changed == ["changelog.d/inert.md"]
        return changed

    monkeypatch.setattr(selector, "changed_files", spy_changed_files)
    assert selector.resolve_base("origin/main") == "main"
    assert selector.main([]) == 0
    assert selector.main(["--base", "main"]) == 0
    assert seen_bases == ["origin/main", "main"]


@pytest.mark.parametrize("path", ["packages/domain/leaf.py", "apps/api/shared.py"])
def test_pr_direct_only_keeps_shared_and_transitive_owners(mini_repo, path):
    owners = selector.direct_test_owners([path], selector.test_files(), direct_only=True)
    assert owners == {"tests/test_first.py", "tests/test_second.py"}


@pytest.mark.parametrize("path", [
    "unknown_root/unowned.txt",
    "unknown_root/missing.py",
    "pyproject.toml",
    "requirements/test.lock",
    ".github/workflows/ci.yml",
    "tests/conftest.py",
    "apps/api/main.py",
])
def test_pr_direct_only_fails_open_even_with_a_known_owner(mini_repo, path):
    changed = ["apps/api/shared.py", path]
    assert selector.direct_test_owners(changed, selector.test_files(), direct_only=True) is None
