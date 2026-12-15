"""Fast (<1 s) fail-open contract tests for scripts/affected_tests.py (engineering-standard r59)."""
import json
from pathlib import Path
import subprocess

import pytest

from scripts import affected_tests as selector


def _mini_repo(tmp_path):
    """Create a small self-contained repository so graph/selection assertions run in milliseconds."""
    files = {
        "packages/__init__.py": "",
        "packages/core.py": "def value():\n    return 1\n",
        "packages/other.py": "def other():\n    return 2\n",
        "apps/__init__.py": "",
        "apps/service.py": "from packages.core import value\n\ndef compute():\n    return value()\n",
        "tests/__init__.py": "",
        "tests/test_service.py": "from apps.service import compute\n\ndef test_compute():\n    assert compute() == 1\n",
        "tests/test_other.py": "from packages.other import other\n\ndef test_other():\n    assert other() == 2\n",
        "changelog.d/inert.md": "Inert release note.\n",
        "unknown_root/unowned.txt": "unmapped\n",
    }
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return tmp_path


def _git_repo(tmp_path, branch="main"):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *args: subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    git("init", "-q", "-b", branch)
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (repo / "README.md").write_text("", encoding="utf-8")
    git("add", "README.md")
    git("commit", "-qm", "base")
    return repo, git


def test_inert_docs_change_selects_zero_tests_and_skips_shards(tmp_path, monkeypatch):
    repo = _mini_repo(tmp_path)
    monkeypatch.setattr(selector, "ROOT", repo)
    monkeypatch.setattr(selector, "TESTS", repo / "tests")

    picked, reason = selector.select_with_reason(["changelog.d/inert.md"])
    assert picked == {"unit": set(), "browser": set()}
    assert reason == ""

    plan = dict(line.split("=", 1) for line in selector.ci(["changelog.d/inert.md"], False, {"unit": 4, "browser": 2}, pr=True))
    assert json.loads(plan["unit_shards"]) == []
    assert json.loads(plan["browser_shards"]) == []
    assert plan["unit_tests"] == ""
    assert plan["browser_tests"] == ""


def test_affected_module_selects_transitive_dependents_only(tmp_path, monkeypatch):
    repo = _mini_repo(tmp_path)
    monkeypatch.setattr(selector, "ROOT", repo)
    monkeypatch.setattr(selector, "TESTS", repo / "tests")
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
def test_global_config_lockfiles_and_unknown_paths_fail_open_to_full(tmp_path, monkeypatch, path, expected_prefix, pr):
    repo = _mini_repo(tmp_path)
    monkeypatch.setattr(selector, "ROOT", repo)
    monkeypatch.setattr(selector, "TESTS", repo / "tests")

    picked, reason = selector.select_with_reason([path], pr=pr)
    assert picked == {"unit": "all", "browser": "all"}
    assert reason.startswith(expected_prefix), reason
    if pr:
        pr_picked, pr_reason = selector.pr_select([path])
        assert pr_picked == {"unit": "all", "browser": "all"}
        assert pr_reason.startswith(expected_prefix), pr_reason


def test_empty_ci_change_list_fails_open_to_full(tmp_path, monkeypatch):
    repo = _mini_repo(tmp_path)
    monkeypatch.setattr(selector, "ROOT", repo)
    monkeypatch.setattr(selector, "TESTS", repo / "tests")
    monkeypatch.setattr(selector, "SMOKE", {"unit": [], "browser": []})

    plan = dict(line.split("=", 1) for line in selector.ci([], True, {"unit": 2, "browser": 1}, pr=True))
    assert json.loads(plan["unit_shards"]) == [1, 2]
    assert json.loads(plan["browser_shards"]) == [1]
    assert plan["unit_tests"] == ""
    assert plan["browser_tests"] == ""
    assert plan["full_fallback_reason"] == "explicit-full"


def test_zero_orphan_tests_and_full_shard_coverage():
    all_tests = selector.test_files()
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


def test_base_cli_flag_defaults_to_origin_main_and_supports_explicit_ref(tmp_path, monkeypatch):
    repo, git = _git_repo(tmp_path, branch="main")
    (repo / "tests").mkdir()
    git("checkout", "-qb", "feature")
    (repo / "changelog.d").mkdir()
    (repo / "changelog.d/note.md").write_text("note\n", encoding="utf-8")
    git("add", "changelog.d/note.md")
    git("commit", "-qm", "add note")
    monkeypatch.setattr(selector, "ROOT", repo)
    monkeypatch.setattr(selector, "TESTS", repo / "tests")

    seen_bases = []
    real_changed_files = selector.changed_files

    def spy_changed_files(base):
        seen_bases.append(base)
        return real_changed_files(base)

    monkeypatch.setattr(selector, "changed_files", spy_changed_files)
    assert selector.resolve_base("origin/main") == "main"
    assert selector.main([]) == 0
    assert selector.main(["--base", "main"]) == 0
    assert seen_bases == ["origin/main", "main"]
