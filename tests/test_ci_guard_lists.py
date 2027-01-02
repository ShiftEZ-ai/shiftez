"""The lists that name the guards, the full-run paths and the counter tests match this checkout.

Every ready pull request runs these, as one of EXTRA_GUARDS: marking a guard, moving its path or renaming a listed file breaks a list whose change
names no file of the selector. The plans themselves are checked in tests/test_ci_select_tests.py, which takes minutes."""
import ast
from pathlib import Path
import re

import pytest

from scripts import ci_select_tests, ci_shard_tests, ci_test_history
from scripts.ci_review_gate import CRITICAL_PATHS, names_on
from scripts.ci_select_tests import Repository, invariant_guards, select
from scripts.ci_shard_tests import matrix, plan_shards

ROOT = Path(__file__).resolve().parents[1]
ALWAYS = {f"tests/test_{name}.py" for name in (
    "mandatory_safety_rules", "postgres_markers", "mandatory_duty_runs", "golden_coverage", "tenancy_ownership",
    "web_design", "version", "no_control_characters", "route_screens",
    "legacy_prefix_guard", "agent_access_check")}
SOLVER = {"tests/test_cp_sat_generation.py", "tests/test_golden_scenarios.py", "tests/test_cross_rota_scoped_rest_safety.py"}
ISOLATION, DATA_SAFETY = "tests/test_organisation_isolation.py", "tests/test_data_safety.py"
ISOLATION_BACKGROUND = "tests/test_organisation_isolation_background.py"
FEATURE_FLAGS = "tests/test_organisation_feature_flags.py"
ROTA_SAFETY = "tests/test_generated_rota_safety.py"
GENERATED = {ROTA_SAFETY, "tests/test_generated_undo.py", "tests/test_generated_condition_parity.py"}
FIXED_BREACH = "tests/test_fixed_breach_feasibility.py"
GOLDEN_JOURNEY = "tests/test_golden_department_journey_e2e.py"
HEAVY = SOLVER | GENERATED | {ISOLATION, ISOLATION_BACKGROUND, DATA_SAFETY, FEATURE_FLAGS, FIXED_BREACH, GOLDEN_JOURNEY}
# New routes, commands and Undo entries that no sweep covers yet.
API_DECLARATIONS = {"tests/test_api_declaration_guards.py", "tests/test_bulk_command_permissions.py"}
UNDO_DECLARATIONS = "tests/test_undo_registry_cases.py"
MIGRATION_REHEARSAL = "tests/test_postgres_migration_rehearsal.py"
# These check every test file, so a pull request that changes only tests can break them.
TEST_TREE = {f"tests/test_{name}.py" for name in (
    "timing_guard", "cpu_budget", "clock_guard", "route_handlers", "route_json", "wait_triggers")}
WEB_TREE = {"tests/test_web_ssot_guards.py", "tests/test_web_preloads.py"}  # The client and the browser tests.
# These read the stylesheets as text: a comment in app.css broke main (#4677), its own run had left the guard out.
STYLES = {f"tests/test_{name}.py" for name in (
    "css_cascade_layers_guard", "css_size_tokens_guard", "theme_colour_tokens_guard", "web_css_tokens")}
SMOKE = "tests/test_browser_schedule_smoke.py"


@pytest.fixture(scope="module")
def repository():
    return Repository()


@pytest.fixture(scope="module")
def seed():
    return ci_test_history.load(ci_test_history.SEED)


def test_invariant_guards_are_found_by_marker(repository):
    guards = {path: found for path in repository.tests if (found := invariant_guards(repository.text[path])) is not None}
    assert {path for path, found in guards.items() if not found} == ALWAYS
    assert {path for path, found in guards.items() if found} == (
        HEAVY | TEST_TREE | WEB_TREE | STYLES | API_DECLARATIONS | {SMOKE, UNDO_DECLARATIONS, MIGRATION_REHEARSAL})
    for found in filter(None, guards.values()):
        for prefix in found:
            assert any(ROOT.glob(prefix.rstrip("/") + "*")), f"{prefix} guards nothing"


@pytest.mark.parametrize("changed,escalated", [
    ("README.md", set()),
    ("apps/api/commands.py", {GOLDEN_JOURNEY}),
    ("migrations/env.py", {ISOLATION, DATA_SAFETY, FEATURE_FLAGS}),
    ("apps/api/auth.py", {ISOLATION, DATA_SAFETY, FEATURE_FLAGS}),
    ("apps/api/services/test_classification.py", {ISOLATION, DATA_SAFETY}),
    ("apps/api/services/access.py", {ISOLATION, FEATURE_FLAGS}),
    ("packages/domain/cp_sat.py", SOLVER | {ROTA_SAFETY, FIXED_BREACH, GOLDEN_JOURNEY}),
    ("packages/contracts/schemas.py", SOLVER | GENERATED | {FEATURE_FLAGS, FIXED_BREACH, GOLDEN_JOURNEY}),
    ("packages/contracts/tenancy.py", HEAVY),
    ("tests/conftest.py", HEAVY),
    ("requirements/test.lock", HEAVY),
])
@pytest.mark.parametrize("warm", [False, True])
def test_heavy_guards_escalate_for_the_code_they_protect(repository, seed, changed, escalated, warm):
    known = {**seed, "sources": {"apps/api/main.py": ["tests/test_about.py"]}} if warm else seed
    # No budget: the escalation must not depend on how much room is left.
    chosen = select([changed], repository, known, budget=0)
    assert {path for path in HEAVY if chosen[path] == "full"} == escalated
    assert all(chosen[path] == "full" for path in ALWAYS)
    assert HEAVY <= chosen.keys()


@pytest.mark.parametrize("changed,escalated", [
    ("tests/test_about.py", TEST_TREE),
    ("tests/test_browser_segmented.py", TEST_TREE | WEB_TREE),
    ("tests/clock_support.py", TEST_TREE | {SMOKE}),
    ("tests/undo_cases.py", TEST_TREE),
    ("apps/web/src/app.ts", WEB_TREE | {SMOKE, "tests/test_clock_guard.py"}),
    ("apps/web/public/assets/app.css", WEB_TREE | {SMOKE, "tests/test_clock_guard.py"}),
    ("packages/domain/quotas.py", {"tests/test_clock_guard.py"}),
    ("README.md", set()),
])
def test_tree_wide_guards_and_the_browser_smoke_run_for_what_they_check(repository, seed, changed, escalated):
    chosen = select([changed], repository, seed, budget=0)
    assert {path for path in TEST_TREE | WEB_TREE | {SMOKE} if chosen.get(path) == "full"} == escalated
    # A browser file has no unit layer: planning it as one would start a browser for no test.
    assert chosen.get(SMOKE) in ("full", None)


@pytest.mark.parametrize("changed,escalated", [
    ("apps/api/routes.py", API_DECLARATIONS),
    ("packages/contracts/schemas.py", API_DECLARATIONS),
    ("apps/web/src/api.ts", {UNDO_DECLARATIONS}),
    ("tests/undo_cases.py", {UNDO_DECLARATIONS}),
    ("README.md", set()),
])
def test_declaration_guards_run_for_what_they_list_and_their_sweeps_never_as_guards(repository, seed, changed, escalated):
    chosen = select([changed], repository, seed, budget=0)
    assert {path for path in API_DECLARATIONS | {UNDO_DECLARATIONS} if chosen[path] == "full"} == escalated
    # Minutes long, so they are chosen by closeness and never required.
    for sweep in ("api_get_role_privacy_sweep", "api_command_sweep_settings", "undo_registry"):
        assert invariant_guards(repository.text[f"tests/test_{sweep}.py"]) is None


@pytest.mark.parametrize("changed,expected", [
    ("migrations/versions/0186_payment_provider.py", "full"),
    ("migrations/safety.py", "full"),
    ("alembic.ini", "full"),
    ("scripts/manage.py", "full"),
    (MIGRATION_REHEARSAL, "full"),
    ("README.md", "unit"),
])
def test_migration_rehearsal_guard_selects_postgres_shard_for_migration_and_manage_changes(
        repository, seed, changed, expected):
    chosen = select([changed], repository, seed, budget=0)
    assert chosen[MIGRATION_REHEARSAL] == expected
    needs = repository.needs(seed)
    assert needs(MIGRATION_REHEARSAL) == (True, False)
    planned = plan_shards({MIGRATION_REHEARSAL: expected}, seed, needs, max_workers=1, target=60, cores=4)
    assert matrix(planned["tests"]) == [{"shard": 1, "postgres": expected == "full", "needs_web": False}]


@pytest.mark.parametrize("budget", [0, 16 * 60 * 4])
@pytest.mark.parametrize("sheet", ["app.css", "schedule_teams.css"])
def test_a_changed_stylesheet_always_runs_the_style_guards(repository, seed, sheet, budget):
    chosen = select([f"apps/web/public/assets/{sheet}", "tests/test_browser_form_steps.py"], repository, seed, budget=budget)
    assert {path for path in STYLES if chosen.get(path) == "full"} == STYLES


def test_every_guard_that_scans_the_test_tree_is_an_invariant(repository):
    scan = re.compile(r"""(?:Path\(__file__\)\.parent|\(ROOT / ['"]tests['"]\)|Path\(['"]tests['"]\)|\btests)\.r?glob\(""")
    scanners = {path for path in repository.tests if scan.search(repository.text[path])}
    assert TEST_TREE - {"tests/test_clock_guard.py"} <= scanners
    # Slow on purpose: they start pytest or plan the whole suite. conftest.py already marks every browser file.
    left_to_main = {"tests/test_collection_markers.py", "tests/test_ci_shard_tests.py"}
    missing = {path for path in scanners - left_to_main if invariant_guards(repository.text[path]) is None}
    assert not missing, f"Mark these with pytest.mark.invariant(guards=('tests/',)): {missing}"


def test_every_extra_full_run_path_exists_and_none_repeats_a_critical_path():
    extra = ci_select_tests.FULL_CI_EXTRA_PATHS
    assert ci_select_tests.FULL_CI_PATHS == CRITICAL_PATHS + extra
    assert len(set(extra)) == len(extra) and not names_on(CRITICAL_PATHS, extra)
    for path in extra:
        assert (ROOT / path).is_dir() if path.endswith("/") else (ROOT / path).is_file(), path


def test_backend_web_asset_paths_exist():
    for path in ci_select_tests.BACKEND_WEB_ASSET_PATHS:
        assert (ROOT / path).is_file(), path


def test_perf_counter_guards_exist_are_non_browser_and_have_non_timing_tests(repository):
    guards = ci_select_tests.PERF_COUNTER_GUARDS
    assert guards
    for path, prefixes in guards.items():
        assert path in repository.tests, f"Missing promoted perf-counter test: {path}"
        assert not ci_shard_tests.is_browser(path), f"Browser test must not be in PERF_COUNTER_GUARDS: {path}"
        assert invariant_guards(repository.text[path]) is None, f"Already marked invariant: {path}"
        assert isinstance(prefixes, tuple) and prefixes, f"Empty guard prefixes for {path}"
        for prefix in prefixes:
            assert prefix and not prefix.startswith("/"), f"Invalid prefix {prefix!r} for {path}"
            assert any(ROOT.glob(prefix.rstrip("/") + "*")), f"{prefix} guards nothing ({path})"
        tree = ast.parse(repository.text[path])
        # Reject files whose pytestmark marks the entire module as cpu_budget or wall_benchmark.
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "pytestmark" for target in node.targets
            ):
                mark_src = ast.unparse(node.value)
                assert "cpu_budget" not in mark_src and "wall_benchmark" not in mark_src, path
        core_tests = [
            node.name for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_")
            and not any(
                "cpu_budget" in ast.unparse(dec) or "wall_benchmark" in ast.unparse(dec)
                for dec in node.decorator_list
            )
        ]
        assert core_tests, f"{path} has no non-timing core tests"


def test_extra_guards_exist_and_no_other_list_runs_them_within_the_budget(repository):
    for path, prefixes in ci_select_tests.EXTRA_GUARDS.items():
        assert path in repository.tests and not ci_shard_tests.is_browser(path), path
        assert invariant_guards(repository.text[path]) is None and path not in ci_select_tests.PERF_COUNTER_GUARDS, path
        assert isinstance(prefixes, tuple) and prefixes, path
        for prefix in prefixes:
            assert any(ROOT.glob(prefix.rstrip("/") + "*")), f"{prefix} guards nothing ({path})"


LISTS, HAS = "tests/test_ci_guard_lists.py", {"tests/test_css_has_selector_guard.py", "tests/test_web_has_selectors.py"}
V2_CONTRACTS = "tests/v2/test_gate_0c_prep.py"  # Static checks compares only the contracts of apps/web.
UNAVAILABLE = "tests/test_unavailable_outcome_contract.py"
INPUT_WRITERS = "tests/test_snapshot_input_writers.py"
WEB_COPY = "tests/test_web_copy.py"


@pytest.mark.parametrize("changed,expected", [
    ("apps/web/public/assets/app.css", HAS),
    ("apps/web/public/assets/schedule_teams.css", HAS),
    ("apps/api/main.py", {V2_CONTRACTS, UNAVAILABLE, INPUT_WRITERS}),
    ("apps/api/services/home.py", {V2_CONTRACTS, UNAVAILABLE, INPUT_WRITERS}),
    ("apps/worker/main.py", {INPUT_WRITERS}),
    ("packages/contracts/rule_catalogue.py", {V2_CONTRACTS, UNAVAILABLE, INPUT_WRITERS}),
    ("packages/domain/quotas.py", {INPUT_WRITERS}),
    ("apps/web-v2/src/contracts/types.ts", {V2_CONTRACTS}),
    ("apps/web/src/home.ts", {WEB_COPY}),
    ("README.md", set()),
])
def test_extra_guards_run_for_what_they_check_even_without_a_budget(repository, seed, changed, expected):
    chosen = select([changed], repository, seed, budget=0)
    assert {path for path in ci_select_tests.EXTRA_GUARDS if chosen.get(path) == "full"} == expected | {LISTS}


WEB_PERF_COUNTERS = {
    "tests/test_client_cold_render_perf.py",
    "tests/test_client_schedule_patch.py",
    "tests/test_client_drawings_let_go.py",
    "tests/test_client_observe_size.py",
    "tests/test_client_event_stream_unwatch.py",
    "tests/test_client_planner_bounds_and_coverage_index.py",
    "tests/test_client_rules_workbench_perf.py",
}


@pytest.mark.parametrize("changed,expected_present,expected_absent", [
    (
        "apps/api/services/home.py",
        {"tests/test_read_latency_guards.py", "tests/test_be_wave4_hotpaths.py", "tests/test_memory_lifetime.py"},
        WEB_PERF_COUNTERS | {"tests/test_worker_idle_polls.py"},
    ),
    (
        "apps/api/services/workspace_detail.py",
        {"tests/test_draft_open_reads_304_bounds.py", "tests/test_read_latency_guards.py",
         "tests/test_be_wave4_hotpaths.py", "tests/test_memory_lifetime.py"},
        WEB_PERF_COUNTERS,
    ),
    (
        "apps/api/services/fairness.py",
        {"tests/test_perf_audit_fairness_catalogue_leave_sql.py", "tests/test_be_wave4_hotpaths.py"},
        WEB_PERF_COUNTERS | {"tests/test_exports_inbox_notifications_sql_speed.py"},
    ),
    (
        "apps/api/services/notifications.py",
        {"tests/test_exports_inbox_notifications_sql_speed.py", "tests/test_perf_worker_write_audit.py"},
        WEB_PERF_COUNTERS,
    ),
    (
        "apps/api/services/audit_log.py",
        {"tests/test_audit_bounded_readers.py", "tests/test_perf_audit_fairness_catalogue_leave_sql.py"},
        WEB_PERF_COUNTERS,
    ),
    (
        "apps/api/services/read_projections.py",
        {"tests/test_read_projection_cache.py", "tests/test_read_latency_guards.py"},
        WEB_PERF_COUNTERS,
    ),
    (
        "apps/api/services/planning.py",
        {"tests/test_planning_revalidation_queries.py", "tests/test_read_latency_guards.py"},
        WEB_PERF_COUNTERS,
    ),
    (
        "packages/domain/rule_lines.py",
        {"tests/test_rule_reads_bounded.py", "tests/test_read_latency_guards.py", "tests/test_memory_lifetime.py"},
        WEB_PERF_COUNTERS | {"tests/test_be_wave4_hotpaths.py"},
    ),
    (
        "apps/worker/main.py",
        {"tests/test_worker_idle_polls.py", "tests/test_be_wave4_worker_performance.py",
         "tests/test_perf_worker_write_audit.py", "tests/test_memory_lifetime.py"},
        WEB_PERF_COUNTERS,
    ),
    (
        "apps/web/src/home.ts",
        WEB_TREE | WEB_PERF_COUNTERS,
        {"tests/test_read_latency_guards.py", "tests/test_be_wave4_hotpaths.py", "tests/test_memory_lifetime.py"},
    ),
    (
        "apps/web/public/assets/app.css",
        WEB_TREE | WEB_PERF_COUNTERS,
        {"tests/test_read_latency_guards.py", "tests/test_be_wave4_hotpaths.py", "tests/test_memory_lifetime.py"},
    ),
    (
        "README.md",
        set(),
        set(ci_select_tests.PERF_COUNTER_GUARDS),
    ),
])
def test_perf_counter_guards_are_selected_for_relevant_diffs_and_skip_unrelated_changes(
        repository, seed, changed, expected_present, expected_absent):
    # budget=0 proves promoted deterministic perf-counter guards are guaranteed regardless of remaining budget.
    chosen = select([changed], repository, seed, budget=0)
    for path in expected_present:
        assert chosen.get(path) == "full", f"Expected {path} in full for {changed}, got {chosen.get(path)!r}"
    for path in expected_absent:
        assert path not in chosen, f"Did not expect {path} to be selected for {changed}"
