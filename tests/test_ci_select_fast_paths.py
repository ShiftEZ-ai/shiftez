"""Regression and mutation tests for web_blast parity, AST symbol-aware test_importers, signature/needs, and fast paths."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import ci_select_tests, ci_shard_tests, ci_test_history
from scripts.ci_select_tests import (
    Repository,
    apply_fast_path,
    changed_test_symbols,
    diff_changed_symbols,
    pr_planning_history,
)

ROOT = Path(__file__).resolve().parents[1]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.test", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _files_of(shards: list[dict]) -> set[tuple[str, str]]:
    return {
        (arg.partition("::")[0], depth)
        for shard in shards
        for depth in ("full", "unit")
        for arg in shard[depth]
    }


def _write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


@pytest.fixture(scope="module")
def repository() -> Repository:
    return Repository()


@pytest.fixture(scope="module")
def seed() -> dict:
    return ci_test_history.load(ci_test_history.SEED)


# ---------------------------------------------------------------------------
# 1. web_blast shard target parity (CI_MAIN_TARGET_SHARD_SECONDS=600s)
# ---------------------------------------------------------------------------


def test_web_blast_uses_full_target_parity_instead_of_pr_target_explosion(
    repository: Repository, seed: dict, tmp_path: Path,
) -> None:
    """web_blast must pack full browser tests at CI_MAIN_TARGET_SHARD_SECONDS (600s), matching full_ci."""
    plan_blast = tmp_path / "blast.json"
    with pytest.MonkeyPatch.context() as patch:
        for key in (
            "CI_MAX_WORKERS", "CI_TARGET_SHARD_SECONDS", "CI_MAIN_MAX_WORKERS",
            "CI_MAIN_TARGET_SHARD_SECONDS", "CI_PR_WEB_MAX_WORKERS", "CI_PR_FULL_WEB_WORKERS",
            "CI_PR_WEB_BLAST_THRESHOLD", "CI_PR_BROWSER_FLOOR", "CI_PR_FIRST_STAGE_MINUTES",
            "EVENT_NAME", "FULL_CI", "PR_DRAFT", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY",
        ):
            patch.delenv(key, raising=False)
        for key, value in {
            "EVENT_NAME": "pull_request",
            "CI_MAX_WORKERS": "16",
            "CI_TARGET_SHARD_SECONDS": "60",
            "CI_MAIN_TARGET_SHARD_SECONDS": "600",
            "CI_PR_FIRST_STAGE_MINUTES": "0",
        }.items():
            patch.setenv(key, value)
        patch.setattr(os, "sched_getaffinity", lambda _pid: range(4), raising=False)
        patch.setattr(ci_select_tests, "Repository", lambda removed=(): repository)
        patch.setattr(sys, "argv", [
            "ci_select_tests", "--history", str(tmp_path / "none.json"),
            "--plan", str(plan_blast), "--changed", "apps/web/src/app.ts",
        ])
        ci_select_tests.main()
    blast = json.loads(plan_blast.read_text(encoding="utf-8"))

    all_browser_paths = [p for p in repository.tests if ci_shard_tests.is_browser(p)]
    full_browser_plan = ci_shard_tests.plan_shards(
        dict.fromkeys(all_browser_paths, "full"),
        seed,
        repository.needs(seed),
        max_workers=ci_select_tests.FULL_WORKERS,
        target=ci_select_tests.FULL_TARGET_SECONDS - ci_shard_tests.STARTUP_SECONDS,
        cores=4,
        read=repository.text.__getitem__,
    )

    assert _files_of(blast["browser"]) == {(p, "full") for p in all_browser_paths}
    assert blast["web_blast_radius"]["triggered"] is True
    # Must match full-CI browser sharding (within +/- 3 shards for bucket rounding), NOT saturate 57/60 shards.
    assert abs(len(blast["browser"]) - len(full_browser_plan["browser"])) <= 3
    assert len(blast["browser"]) < 50


# ---------------------------------------------------------------------------
# 2. AST symbol-aware test_importers() + mutation & fail-closed recall tests
# ---------------------------------------------------------------------------


def test_ast_symbol_aware_test_importers_breaks_unrelated_hub_edges_and_tracks_closure(tmp_path: Path) -> None:
    files = {
        "tests/conftest.py": "",
        "tests/test_hub.py": (
            "SHARED_CONST = 1\n"
            "def exported_helper():\n"
            "    return SHARED_CONST\n"
            "def other_helper():\n"
            "    return 99\n"
            "def test_local_only():\n"
            "    assert exported_helper() == 1\n"
        ),
        "tests/test_uses_exported.py": (
            "from tests.test_hub import exported_helper\n"
            "def mid_helper():\n"
            "    return exported_helper() + 1\n"
            "def unrelated_mid():\n"
            "    return 42\n"
            "def test_e():\n"
            "    assert mid_helper() == 2\n"
        ),
        "tests/test_uses_other.py": (
            "from tests.test_hub import other_helper\n"
            "def test_o():\n"
            "    assert other_helper() == 99\n"
        ),
        "tests/test_transitive_exported.py": (
            "from tests.test_uses_exported import mid_helper\n"
            "def test_te():\n"
            "    assert mid_helper() == 2\n"
        ),
        "tests/test_transitive_unrelated.py": (
            "from tests.test_uses_exported import unrelated_mid\n"
            "def test_tu():\n"
            "    assert unrelated_mid() == 42\n"
        ),
        "tests/test_star_importer.py": (
            "from tests.test_hub import *\n"
            "def test_star():\n"
            "    assert other_helper() == 99\n"
        ),
        "tests/test_module_importer.py": (
            "import tests.test_hub\n"
            "def test_mod():\n"
            "    assert tests.test_hub.other_helper() == 99\n"
        ),
        "tests/test_from_module_importer.py": (
            "from tests import test_hub\n"
            "def test_fmod():\n"
            "    assert test_hub.other_helper() == 99\n"
        ),
    }
    _write_tree(tmp_path, files)
    repo = Repository(tmp_path)
    base_hub = files["tests/test_hub.py"]

    # Mutation 1: Edit only test_local_only() -> only star/module importers fail closed; specific symbol importers skipped.
    mut_local = base_hub.replace("assert exported_helper() == 1", "assert exported_helper() > 0")
    syms_local = diff_changed_symbols(base_hub, mut_local)
    assert syms_local == frozenset({"test_local_only"})
    imp_local = repo.test_importers(["tests/test_hub.py"], changed_symbols={"tests/test_hub.py": syms_local})
    assert imp_local == {
        "tests/test_star_importer.py",
        "tests/test_module_importer.py",
        "tests/test_from_module_importer.py",
    }
    assert "tests/test_uses_exported.py" not in imp_local
    assert "tests/test_uses_other.py" not in imp_local

    # Mutation 2: Edit SHARED_CONST -> intra-module closure marks exported_helper AND test_local_only affected,
    # catching direct + transitive exported importers while skipping unrelated_mid and other_helper!
    mut_const = base_hub.replace("SHARED_CONST = 1", "SHARED_CONST = 2")
    syms_const = diff_changed_symbols(base_hub, mut_const)
    assert {"SHARED_CONST", "exported_helper", "test_local_only"} <= syms_const
    assert "other_helper" not in syms_const
    imp_const = repo.test_importers(["tests/test_hub.py"], changed_symbols={"tests/test_hub.py": syms_const})
    assert {
        "tests/test_uses_exported.py",
        "tests/test_transitive_exported.py",
        "tests/test_star_importer.py",
        "tests/test_module_importer.py",
        "tests/test_from_module_importer.py",
    } == imp_const
    assert "tests/test_uses_other.py" not in imp_const
    assert "tests/test_transitive_unrelated.py" not in imp_const

    # Mutation 3: Module-level non-def mutation -> diff_changed_symbols returns None (fail closed) -> ALL importers run!
    mut_mod_level = base_hub + "\nprint('side effect')\n"
    assert diff_changed_symbols(base_hub, mut_mod_level) is None
    imp_mod_level = repo.test_importers(["tests/test_hub.py"], changed_symbols={"tests/test_hub.py": None})
    assert {
        "tests/test_uses_exported.py",
        "tests/test_uses_other.py",
        "tests/test_transitive_exported.py",
        "tests/test_star_importer.py",
        "tests/test_module_importer.py",
        "tests/test_from_module_importer.py",
    } <= imp_mod_level

    # Mutation 4: New file / deleted file / SyntaxError -> fail closed (None).
    assert diff_changed_symbols(None, base_hub) is None
    assert diff_changed_symbols(base_hub, None) is None
    assert diff_changed_symbols(base_hub, "def broken(:\n") is None

    # Mutation 5: globals() usage inside a helper marks that helper affected on any top-level symbol edit.
    with_globals = "A = 1\ndef dynamic():\n    return globals()['A']\n"
    assert "dynamic" in diff_changed_symbols(with_globals, with_globals.replace("A = 1", "A = 2"))

    # Mutation 5b: side-effect pytest fixture parameter (ast.arg only, unused in body) is tracked via intra-module closure.
    with_fixture_param = "def base_fx():\n    return 1\ndef derived_fx(base_fx):\n    return 2\n"
    assert "derived_fx" in diff_changed_symbols(
        with_fixture_param, with_fixture_param.replace("return 1", "return 9"),
    )

    # Mutation 6: conftest.py edits fail closed to every test under that conftest directory.
    assert repo.test_importers(["tests/conftest.py"]) == set(repo.tests)


def test_diff_changed_symbols_fails_closed_when_affected_symbol_referenced_in_module_statement(
    tmp_path: Path,
) -> None:
    # 1. Subscript-assign mutation (REGISTRY['item'] = BASE) -> editing BASE (or its dependency) fails closed.
    subscript_src = (
        "SEED = 1\n"
        "BASE = SEED\n"
        "REGISTRY = {}\n"
        "REGISTRY['item'] = BASE\n"
        "def unrelated():\n"
        "    return 0\n"
    )
    assert diff_changed_symbols(subscript_src, subscript_src.replace("BASE = SEED", "BASE = 2")) is None
    assert diff_changed_symbols(subscript_src, subscript_src.replace("SEED = 1", "SEED = 2")) is None
    assert diff_changed_symbols(subscript_src, subscript_src.replace("return 0", "return 1")) == frozenset({"unrelated"})

    # 2. Conditional definition (if FLAG: def exported) -> editing FLAG fails closed.
    conditional_src = (
        "FLAG = True\n"
        "if FLAG:\n"
        "    def exported():\n"
        "        return 1\n"
        "def unrelated():\n"
        "    return 0\n"
    )
    assert diff_changed_symbols(conditional_src, conditional_src.replace("FLAG = True", "FLAG = False")) is None
    assert diff_changed_symbols(conditional_src, conditional_src.replace("return 0", "return 1")) == frozenset({"unrelated"})

    # 3. Top-level assert -> editing asserted symbol fails closed.
    assert_src = (
        "EXPECTED = 1\n"
        "assert EXPECTED == 1\n"
        "def unrelated():\n"
        "    return 0\n"
    )
    assert diff_changed_symbols(assert_src, assert_src.replace("EXPECTED = 1", "EXPECTED = 2")) is None
    assert diff_changed_symbols(assert_src, assert_src.replace("return 0", "return 1")) == frozenset({"unrelated"})

    # End-to-end importer recall: editing BASE catches a test that imports REGISTRY.
    _write_tree(
        tmp_path,
        {
            "tests/conftest.py": "",
            "tests/test_reg.py": subscript_src.replace("BASE = SEED", "BASE = 2"),
            "tests/test_uses_reg.py": "from tests.test_reg import REGISTRY\ndef test_r():\n    assert REGISTRY['item']\n",
        },
    )
    repo = Repository(tmp_path)
    syms = diff_changed_symbols(subscript_src, repo.text["tests/test_reg.py"])
    assert syms is None
    assert repo.test_importers(["tests/test_reg.py"], changed_symbols={"tests/test_reg.py": syms}) == {
        "tests/test_uses_reg.py",
    }


def test_nested_conftest_edit_fails_closed_to_subtree(tmp_path: Path) -> None:
    _write_tree(
        tmp_path,
        {
            "tests/conftest.py": "",
            "tests/test_root.py": "def test_r(): pass\n",
            "tests/test_shared_helper.py": (
                "def used_by_sub():\n"
                "    return 1\n"
                "def unused_by_sub():\n"
                "    return 2\n"
            ),
            "tests/v2/conftest.py": (
                "from tests.test_shared_helper import used_by_sub\n"
                "def v2_fixture_helper():\n"
                "    return used_by_sub()\n"
            ),
            "tests/v2/test_a.py": "def test_a(): pass\n",
            "tests/v2/sub/test_b.py": "def test_b(): pass\n",
            "tests/other/test_outside_imports_v2_conftest.py": (
                "from tests.v2.conftest import v2_fixture_helper\n"
                "def test_out():\n"
                "    assert v2_fixture_helper() == 1\n"
            ),
        },
    )
    repo = Repository(tmp_path)
    expected = {
        "tests/v2/test_a.py",
        "tests/v2/sub/test_b.py",
        "tests/other/test_outside_imports_v2_conftest.py",
    }
    # Nested conftest.py as seed: expands subtree AND traverses explicit external importers.
    assert repo.test_importers(["tests/v2/conftest.py"]) == expected
    assert repo.test_importers(
        ["tests/v2/conftest.py"],
        changed_symbols={"tests/v2/conftest.py": None},
    ) == expected
    # Nested conftest.py reached as importer (unfiltered and symbol-aware): expands subtree AND traverses onward.
    assert repo.test_importers(["tests/test_shared_helper.py"]) == expected
    assert repo.test_importers(
        ["tests/test_shared_helper.py"],
        changed_symbols={"tests/test_shared_helper.py": frozenset({"used_by_sub"})},
    ) == expected
    # Unrelated symbol change in shared helper does NOT trigger nested conftest subtree.
    assert repo.test_importers(
        ["tests/test_shared_helper.py"],
        changed_symbols={"tests/test_shared_helper.py": frozenset({"unused_by_sub"})},
    ) == set()


def test_symbol_aware_recall_on_5436_and_6559_patterns(repository: Repository) -> None:
    """Prove 100% recall on #5436 (Reader/access_scenario) and zero blowup on #6559 (leaf test fn edit)."""
    # #5436 pattern: editing Reader or access_scenario in test_browser_access_pages.py MUST catch
    # test_browser_access_beside_updates.py.
    access_pages = "tests/test_browser_access_pages.py"
    beside = "tests/test_browser_access_beside_updates.py"
    assert access_pages in repository.text and beside in repository.text
    importers_5436 = repository.test_importers(
        [access_pages],
        changed_symbols={access_pages: frozenset({"Reader", "access_scenario"})},
    )
    assert beside in importers_5436

    # #6559 pattern: editing only a test function inside test_planning_incremental.py (which has >1,000
    # unfiltered transitive importers) must NOT pull in the 1,500-file reverse-importer web.
    target = "tests/test_planning_incremental.py"
    unfiltered = repository.test_importers([target])
    assert len(unfiltered) > 500
    narrowed = repository.test_importers(
        [target],
        changed_symbols={target: frozenset({"test_draft_overlap_flags_project_previous_reservations_once"})},
    )
    assert len(narrowed) == 0


def test_changed_test_symbols_from_real_git_commits(tmp_path: Path) -> None:
    _write_tree(
        tmp_path,
        {
            "tests/conftest.py": "",
            "tests/test_a.py": "def helper():\n    return 1\ndef test_one():\n    assert helper() == 1\n",
            "tests/test_b.py": "from tests.test_a import helper\ndef test_two():\n    assert helper() == 1\n",
        },
    )
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")

    # Edit only test_one -> test_b is NOT selected.
    (tmp_path / "tests/test_a.py").write_text(
        "def helper():\n    return 1\ndef test_one():\n    assert helper() >= 1\n",
        encoding="utf-8",
    )
    repo = Repository(tmp_path)
    syms = changed_test_symbols(base, ["tests/test_a.py"], repo, root=tmp_path)
    assert syms == {"tests/test_a.py": frozenset({"test_one"})}
    assert repo.test_importers(["tests/test_a.py"], changed_symbols=syms) == set()

    # Edit helper -> test_b IS selected!
    (tmp_path / "tests/test_a.py").write_text(
        "def helper():\n    return 2\ndef test_one():\n    assert helper() == 2\n",
        encoding="utf-8",
    )
    repo2 = Repository(tmp_path)
    syms2 = changed_test_symbols(base, ["tests/test_a.py"], repo2, root=tmp_path)
    assert syms2["tests/test_a.py"] is not None and "helper" in syms2["tests/test_a.py"]
    assert repo2.test_importers(["tests/test_a.py"], changed_symbols=syms2) == {"tests/test_b.py"}

    # New test file -> fails closed (None).
    (tmp_path / "tests/test_new.py").write_text("def test_n(): pass\n", encoding="utf-8")
    repo3 = Repository(tmp_path)
    assert changed_test_symbols(base, ["tests/test_new.py"], repo3, root=tmp_path) == {"tests/test_new.py": None}


# ---------------------------------------------------------------------------
# 3. signature() cache isolation & static test pg/web fallback bug
# ---------------------------------------------------------------------------


def test_conftest_edit_does_not_invalidate_unrelated_test_signatures(tmp_path: Path) -> None:
    _write_tree(
        tmp_path,
        {
            "tests/conftest.py": "X = 1\n",
            "tests/test_plain.py": "def test_ok():\n    assert True\n",
        },
    )
    sig_before = Repository(tmp_path).signature("tests/test_plain.py")
    (tmp_path / "tests/conftest.py").write_text("X = 2\n", encoding="utf-8")
    sig_after = Repository(tmp_path).signature("tests/test_plain.py")
    assert sig_before == sig_after


def test_static_postgres_markers_test_never_gets_false_pg_or_web_flags(repository: Repository) -> None:
    """Even with stale signature or empty history, test_postgres_markers.py must be (False, False)."""
    path = "tests/test_postgres_markers.py"
    stale = {"files": {path: {"seconds": 234.3, "signature": "stale-from-conftest-churn", "postgres": False, "web": False}}}
    assert repository.needs(stale)(path) == (False, False)
    assert repository.needs({"files": {}})(path) == (False, False)
    # Meanwhile real PostgreSQL tests still self-heal to postgres=True even with empty history!
    assert repository.needs({"files": {}})("tests/test_mandatory_safety_rules.py")[0] is True


def test_web_possible_regex_and_ast_names_are_aligned() -> None:
    assert {"live_server", "cp_server", "getfixturevalue", "sqlite_harness"} <= ci_select_tests.WEB_POSSIBLE_AST_NAMES
    for name in sorted(ci_select_tests.WEB_POSSIBLE_AST_NAMES):
        arg_src = f"def test_uses_{name}({name}):\n    assert {name} is not None\n"
        assert ci_select_tests.WEB_POSSIBLE.search(arg_src), f"WEB_POSSIBLE regex missed {name}"
        assert ci_select_tests.source_might_need_web(arg_src) is True, f"AST check missed {name}"
    assert ci_select_tests.source_might_need_web("def test_dyn(request):\n    request.getfixturevalue('x')\n") is True
    assert ci_select_tests.source_might_need_web("NOTE = 'live_server cp_server getfixturevalue sqlite_harness'\n") is False


def test_pr_planning_history_scopes_marker_audit_duration_without_mutating_caller() -> None:
    raw = {
        "files": {
            "tests/test_postgres_markers.py": {
                "seconds": 234.3,
                "items": {"test_a": 200.0, "test_b": 34.3},
                "cases": {"test_a": 2},
                "postgres": False,
                "web": False,
            },
        },
        "sources": {},
    }
    scoped = pr_planning_history(raw, ["tests/test_client_draft_window.py"])
    assert scoped["files"]["tests/test_postgres_markers.py"]["seconds"] == ci_select_tests.MARKER_AUDIT_PR_SECONDS
    assert scoped["files"]["tests/test_postgres_markers.py"]["items"] == {}
    # Original dict is never mutated (immutability invariant).
    assert raw["files"]["tests/test_postgres_markers.py"]["seconds"] == 234.3
    assert raw["files"]["tests/test_postgres_markers.py"]["items"] == {"test_a": 200.0, "test_b": 34.3}
    # Audit-escalating changes keep the full 234.3s duration.
    for trigger in (
        ["tests/test_postgres_markers.py"],
        ["tests/conftest.py"],
        ["pyproject.toml"],
        ["requirements/test.lock"],
    ):
        assert pr_planning_history(raw, trigger) is raw


# ---------------------------------------------------------------------------
# 4. Docs-only & tests-only fast paths + mandatory safety/tenancy/migration invariance
# ---------------------------------------------------------------------------


def _run_plan(
    repository: Repository,
    tmp_path: Path,
    changed: list[str],
    env: dict[str, str] | None = None,
    history_data: dict | None = None,
) -> dict:
    plan_path = tmp_path / "plan.json"
    history_path = tmp_path / "history.json"
    if history_data is not None:
        history_path.write_text(json.dumps(history_data), encoding="utf-8")
    merged_env = {
        "EVENT_NAME": "pull_request",
        "FULL_CI": "false",
        "CI_MAX_WORKERS": "16",
        "CI_TARGET_SHARD_SECONDS": "60",
        "CI_MAIN_MAX_WORKERS": "256",
        "CI_MAIN_TARGET_SHARD_SECONDS": "600",
        "CI_PR_FIRST_STAGE_MINUTES": "0",
        **(env or {}),
    }
    with pytest.MonkeyPatch.context() as patch:
        for key in (
            "CI_PR_WEB_MAX_WORKERS", "CI_PR_BROWSER_FLOOR", "CI_PR_WEB_BLAST_THRESHOLD",
            "CI_PR_FULL_WEB_WORKERS", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "PR_DRAFT",
        ):
            patch.delenv(key, raising=False)
        for key, value in merged_env.items():
            patch.setenv(key, value)
        patch.setattr(os, "sched_getaffinity", lambda _pid: range(4), raising=False)
        patch.setattr(ci_select_tests, "Repository", lambda removed=(): repository)
        patch.setattr(sys, "argv", [
            "ci_select_tests", "--history", str(history_path), "--plan", str(plan_path),
            "--changed", *changed,
        ])
        ci_select_tests.main()
    return json.loads(plan_path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "doc_path,expected_tests",
    [
        ("README.md", {"tests/test_legacy_prefix_guard.py"}),
        ("DELIVERY.md", {"tests/test_legacy_prefix_guard.py", "tests/test_ci_lkgr_revert.py",
                         "tests/test_ci_tailscale_oidc.py", "tests/test_deploy_digest.py"}),
        ("DESIGN.md", {"tests/test_legacy_prefix_guard.py", "tests/test_web_design.py",
                       "tests/test_touch_target_caret.py"}),
    ],
)
def test_docs_only_pr_runs_zero_postgres_and_zero_browser_shards(
    repository: Repository, tmp_path: Path, doc_path: str, expected_tests: set[str],
) -> None:
    plan = _run_plan(repository, tmp_path, [doc_path])
    assert plan["browser"] == []
    assert len(plan["tests"]) >= 1
    assert sum(shard["postgres"] for shard in plan["tests"]) == 0
    planned_files = {path for path, _ in _files_of(plan["tests"])}
    assert expected_tests <= planned_files
    if doc_path == "README.md":
        assert len(plan["tests"]) == 1
        assert plan["tests"][0]["postgres"] is False
        assert plan["tests"][0]["web"] is False


def test_single_node_test_pr_6665_pattern_avoids_explosion_and_false_marker_pg(
    repository: Repository, seed: dict, tmp_path: Path,
) -> None:
    target = "tests/test_client_draft_window.py"
    # Simulate #6665's exact warm history after conftest.py churn: stale signatures on all files,
    # 234.3s main duration on test_postgres_markers.py, and recorded ~2s on test_ci_guard_lists.py.
    warm_files = {
        **seed["files"],
        "tests/test_postgres_markers.py": {
            "seconds": 234.3, "signature": "stale-conftest", "postgres": False, "web": False,
        },
        "tests/test_ci_guard_lists.py": {
            "seconds": 2.0, "signature": "stale-conftest", "postgres": False, "web": False,
        },
        "tests/test_client_schedule_perf_wave3.py": {
            "seconds": 3.0, "signature": "stale-conftest", "postgres": False, "web": True,
        },
    }
    plan = _run_plan(repository, tmp_path, [target], history_data={"files": warm_files, "sources": {}})
    assert plan["browser"] == []
    assert 1 <= len(plan["tests"]) <= 3
    assert sum(shard["postgres"] for shard in plan["tests"]) <= 1
    planned_files = {path for path, _ in _files_of(plan["tests"])}
    assert {target, "tests/test_postgres_markers.py", "tests/test_ci_guard_lists.py"} <= planned_files
    assert "tests/test_mandatory_safety_rules.py" not in planned_files
    # The shard running test_postgres_markers.py must NOT be marked postgres=True.
    marker_shards = [
        shard for shard in plan["tests"]
        if any(arg.partition("::")[0] == "tests/test_postgres_markers.py" for arg in shard["full"])
    ]
    assert marker_shards and all(not shard["postgres"] for shard in marker_shards)


@pytest.mark.parametrize(
    "changed,required_guards,expect_escalation",
    [
        (
            ["apps/api/services/home.py"],
            {"tests/test_mandatory_safety_rules.py", "tests/test_mandatory_duty_runs.py",
             "tests/test_tenancy_ownership.py"},
            False,
        ),
        (
            ["apps/api/services/policies.py"],
            {"tests/test_mandatory_safety_rules.py", "tests/test_mandatory_duty_runs.py",
             "tests/test_tenancy_ownership.py", "tests/test_organisation_isolation.py"},
            True,
        ),
        (
            ["packages/domain/cp_sat.py"],
            {"tests/test_mandatory_safety_rules.py", "tests/test_mandatory_duty_runs.py",
             "tests/test_cp_sat_generation.py", "tests/test_golden_scenarios.py"},
            True,
        ),
        (
            ["migrations/versions/0186_payment_provider.py"],
            {"tests/test_postgres_migration_rehearsal.py", "tests/test_data_safety.py",
             "tests/test_organisation_isolation.py", "tests/test_mandatory_safety_rules.py"},
            True,
        ),
        (
            ["packages/contracts/tenancy.py"],
            {"tests/test_tenancy_ownership.py", "tests/test_organisation_isolation.py",
             "tests/test_data_safety.py", "tests/test_mandatory_safety_rules.py"},
            True,
        ),
        # Mixing README.md or a test file with a runtime file must NEVER drop mandatory guards!
        (
            ["README.md", "tests/test_client_draft_window.py", "apps/api/services/home.py"],
            {"tests/test_mandatory_safety_rules.py", "tests/test_mandatory_duty_runs.py",
             "tests/test_tenancy_ownership.py"},
            False,
        ),
    ],
)
def test_runtime_policy_and_migration_changes_never_drop_mandatory_guards(
    repository: Repository, seed: dict, tmp_path: Path,
    changed: list[str], required_guards: set[str], expect_escalation: bool,
) -> None:
    # apply_fast_path must be a strict no-op on any non-docs/non-tests-only change.
    dummy = {"tests/test_sentinel.py": "full"}
    assert apply_fast_path(dummy, changed, repository) is dummy

    if expect_escalation:
        # Critical policy/domain/migration/tenancy paths escalate to the full Python suite, which runs every
        # mandatory safety, tenancy, and migration guard in full.
        assert ci_select_tests.full_ci_escalation(changed)
        assert required_guards <= set(repository.tests)
    else:
        plan = _run_plan(repository, tmp_path, changed)
        planned_full = {path for path, depth in _files_of(plan["tests"]) if depth == "full"}
        assert required_guards <= planned_full


def test_apply_fast_path_normalizes_dot_slash_and_rejects_path_bypasses(tmp_path: Path) -> None:
    _write_tree(
        tmp_path,
        {
            "tests/conftest.py": "",
            "tests/test_about.py": "def helper():\n    return 1\ndef test_about():\n    assert helper() == 1\n",
            "tests/test_about_importer.py": (
                "from tests.test_about import helper\n"
                "def test_imp():\n"
                "    assert helper() == 1\n"
            ),
            "tests/test_browser.py": "def test_b(): pass\n",
            "tests/test_sentinel.py": "def test_s(): pass\n",
        },
    )
    repo = Repository(tmp_path)
    sentinel_selection = {"tests/test_sentinel.py": "full", "tests/test_about.py": "full"}

    # ./tests/test_about.py must normalize consistently so the changed test AND its importer run.
    narrowed = apply_fast_path(sentinel_selection, ["./tests/test_about.py"], repo)
    assert "tests/test_about.py" in narrowed
    assert "tests/test_about_importer.py" in narrowed
    assert repo.test_importers(["./tests/test_about.py"]) == {"tests/test_about_importer.py"}
    assert repo.test_importers(
        ["./tests/test_about.py"],
        changed_symbols={"./tests/test_about.py": frozenset({"helper"})},
    ) == {"tests/test_about_importer.py"}

    # All path-normalization bypasses must fail closed and leave selection untouched.
    for bypass in (
        "tests/./test_browser.py",
        "tests//test_browser.py",
        "/etc/foo.md",
        "/tests/test_about.py",
        r"apps\api\README.md",
    ):
        assert apply_fast_path(sentinel_selection, [bypass], repo) is sentinel_selection


def test_source_scanning_extra_guards_selected_for_api_service_and_web_edits(
    repository: Repository, seed: dict,
) -> None:
    api_chosen = ci_select_tests.select(["apps/api/services/home.py"], repository, seed, budget=0)
    assert api_chosen.get("tests/test_unavailable_outcome_contract.py") == "full"
    assert api_chosen.get("tests/test_snapshot_input_writers.py") == "full"

    web_chosen = ci_select_tests.select(["apps/web/src/home.ts"], repository, seed, budget=0)
    assert web_chosen.get("tests/test_web_copy.py") == "full"
