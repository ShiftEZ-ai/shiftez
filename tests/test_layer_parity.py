"""Regression checks for the standalone layer inventory and verifier."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys

import pytest

from ci.layer_parity import (
    BROWSER, HEAVY, INTEGRATION, LAYERS, UNIT, build_shadow_plan,
    classify_test_file_ast, verify_layer_parity,
)


ROOT = Path(__file__).resolve().parents[1]
FILE = "tests/test_example.py"
A = FILE + "::test_value[one]"
B = FILE + "::test_value[two]"
C = FILE + "::TestCases::test_golden_scenarios"
D = "tests/test_browser_example.py::test_page"
E = "tests/test_cost.py::test_budget"
IDS = [A, B, C, D, E]
PLAN = {FILE: INTEGRATION, A: UNIT, C: UNIT, D: BROWSER, E: HEAVY}
OBSERVED = {UNIT: [C, A], INTEGRATION: [B], BROWSER: [D], HEAVY: [E]}


def test_mixed_file_uses_exact_overrides_and_keeps_each_occurrence_without_mutation():
    observed = {**OBSERVED, INTEGRATION: [B, B]}
    inputs = (IDS + [B], PLAN, observed)
    original = deepcopy(inputs)
    result = verify_layer_parity(inputs[0], PLAN, observed=observed)
    assert result == {**observed, UNIT: sorted([A, C])}
    assert inputs == original
    assert verify_layer_parity(list(reversed(inputs[0])), PLAN) == result


@pytest.mark.parametrize("change,reason", [
    ({D: None}, "unassigned"),
    ({"tests/test_lost.py": UNIT}, "orphan"),
    ({FILE + "::test_lost": UNIT}, "orphan"),
    ({B: UNIT}, "zero"),
    ({A: "typo"}, "invalid"),
    ({A: [UNIT, INTEGRATION]}, "invalid"),
    ({C: None}, "protected"),
])
def test_rejects_invalid_assignments(change, reason):
    plan = {node: value for node, value in (PLAN | change).items() if value is not None}
    with pytest.raises(ValueError, match=reason):
        verify_layer_parity(IDS, plan)


@pytest.mark.parametrize("change", [
    {UNIT: [A, A]},  # equal totals, different identities
    {UNIT: [C, B], INTEGRATION: [A]},  # exact global multiset, wrong legs
    {UNIT: [A]}, {UNIT: []}, {INTEGRATION: [A, B]},
    {BROWSER: [D, D]}, {HEAVY: [E, FILE + "::test_phantom"]},
    {"other": []}, {HEAVY: E}, {UNIT: {A: 1, C: 1}},
])
def test_rejects_missing_extra_duplicate_cross_layer_or_filtered_observations(change):
    with pytest.raises(ValueError):
        verify_layer_parity(IDS, PLAN, observed=OBSERVED | change)


def test_missing_leg_and_collapsed_collection_are_not_evidence():
    with pytest.raises(ValueError, match="observed layers"):
        verify_layer_parity(IDS, PLAN, observed={UNIT: IDS})
    with pytest.raises(ValueError, match="mismatch"):
        verify_layer_parity(IDS + [B], PLAN, observed=OBSERVED)
    with pytest.raises(ValueError, match="mismatch"):
        verify_layer_parity([A, A, B], {FILE: UNIT}, observed={UNIT: [A, B, B]}, enabled_layers=[UNIT])


@pytest.mark.parametrize("nodes", [[], [None], ["tests/../test_x.py::test_y"], [FILE], [A[:-1]], set(IDS)])
def test_collection_requires_valid_ids_and_multiplicity(nodes):
    with pytest.raises(ValueError):
        verify_layer_parity(nodes, PLAN)


def test_enabled_layers_are_explicit_and_cannot_hide_empty_or_unknown_buckets():
    assert verify_layer_parity([A], {A: UNIT}, enabled_layers=[UNIT]) == {UNIT: [A]}
    for layers in ([], ["typo"], [UNIT, UNIT], [INTEGRATION], [UNIT, HEAVY]):
        with pytest.raises(ValueError):
            verify_layer_parity([A], {A: UNIT}, enabled_layers=layers)


@pytest.mark.parametrize("suite", [
    "mandatory_safety_rules", "mandatory_duty_runs", "golden_scenarios", "cp_sat_generation",
    "organisation_isolation", "tenant_boundary", "data_safety", "migration_ids", "alembic",
    "privacy_check", "public_denylist", "pii", "auth", "permissions", "self_approval",
    "review_verdict", "working_policy", "merge_gates", "quarantine_validity", "node_census",
    "layer_parity", "security", "cross_org", "concurrent_writes", "known_failures",
    "policy_importer_v32", "postgres_markers", "stop_loss", "timing_guard",
])
def test_protection_beats_every_file_default_and_exact_downgrade(suite):
    file = f"tests/test_{suite}.py"
    node = file + "::test_example[one]"
    for layer in LAYERS[1:]:
        for plan in ({file: layer}, {file: UNIT, node: layer}):
            with pytest.raises(ValueError, match="protected"):
                verify_layer_parity([node], plan, enabled_layers=[UNIT, layer])


def test_protection_checks_directory_class_and_function_before_parameters():
    for node in ("tests/privacy/test_example.py::test_x", FILE + "::TestPermissions::test_x",
                 FILE + "::test_migration[normal]"):
        with pytest.raises(ValueError, match="protected"):
            verify_layer_parity([node], {node: INTEGRATION}, enabled_layers=[INTEGRATION])


def test_collected_markers_split_parameters_and_pin_even_browser_and_heavy_cases():
    markers = {A: ["unit"], B: ["integration", "postgresql"], C: ["browser"],
               D: ["browser", "postgres"], E: ["integration"]}
    report = build_shadow_plan(IDS, markers=markers)
    assert report["assignments"] == {A: UNIT, B: HEAVY, C: UNIT, D: BROWSER, E: INTEGRATION}
    assert report["summary"]["pinned_from"] == {BROWSER: 1}
    marks = markers | {C: ["integration", "cpu_budget"]}
    assert build_shadow_plan(IDS, markers=marks)["summary"]["pinned_from"] == {HEAVY: 1}
    assert json.loads(json.dumps(report)) == build_shadow_plan(IDS[::-1], markers=markers)


@pytest.mark.parametrize("markers", [{}, {A: ["unit"], B: ["unit"]}, {A: ["browser", "unit"]},
                                      {A: ["typo"]}, {A: "unit"}])
def test_rejects_partial_or_conflicting_marker_evidence(markers):
    with pytest.raises(ValueError):
        build_shadow_plan([A], markers=markers, enabled_layers=[UNIT])


def test_ast_follows_local_helpers_fixtures_and_inherited_marks_without_executing(tmp_path):
    path = tmp_path / "test_example.py"
    path.write_text("""
raise AssertionError("must never execute")
def via_client():
    return TestClient(FastAPI())
def test_client():
    via_client()
def test_sql(db):
    pass
def test_uses_pg(pg):
    pass
@pytest.mark.usefixtures("h")
def test_indirect():
    pass
def test_attr(model):
    return model.page
async def test_engine():
    sqlite3.connect()
def test_label():
    return "sqlite3 TestClient"
@pytest.mark.wall_benchmark
def test_wall():
    pass
class Cases:
    pytestmark = [pytest.mark.postgres]
    def test_backend(self):
        pass
@pytest.mark.browser
class TestViews:
    def test_ui(self, h):
        pass
""", encoding="utf-8")
    assert classify_test_file_ast(path) == {
        "test_client": INTEGRATION, "test_sql": INTEGRATION, "test_engine": INTEGRATION,
        "test_uses_pg": HEAVY, "test_indirect": INTEGRATION, "test_attr": UNIT,
        "test_label": UNIT, "test_wall": HEAVY, "Cases::test_backend": HEAVY,
        "TestViews::test_ui": BROWSER,
    }


def test_ast_refuses_unresolved_declarations_and_invalid_source(tmp_path):
    path = tmp_path / FILE
    path.parent.mkdir()
    path.write_text("def test_other(): pass", encoding="utf-8")
    with pytest.raises(ValueError, match="missing test declaration"):
        build_shadow_plan([A], root=tmp_path, enabled_layers=[UNIT])
    path.write_text("def broken(", encoding="utf-8")
    with pytest.raises(SyntaxError):
        classify_test_file_ast(path)


def test_repo_shadow_plan_covers_unit_integration_mixed_browser_heavy_and_protected():
    cases = {
        "autoschedule_stop_conditions": {"test_clock_stop_uses_department_timezone_and_supports_midnight": UNIT},
        "about": {"test_about_without_a_build_and_signed_out": INTEGRATION},
        "affected_failures": {"test_selection_without_failure_reports_is_unchanged": UNIT,
                              "test_failed_node_from_a_report_joins_the_selection": INTEGRATION},
        "browser_about": {"test_about_shows_one_release_with_its_facts_and_copies_them": BROWSER},
        "solver_supervision_scale": {"test_department_supervised_candidate_trials_cpu_budget": HEAVY},
        "mandatory_duty_runs": {"test_rest_rule_loads_published_context_beyond_the_default_snapshot_window": INTEGRATION},
    }
    expected = {}
    for suite, tests in cases.items():
        path = f"tests/test_{suite}.py"
        assert tests.items() <= classify_test_file_ast(ROOT / path).items()
        for name, layer in tests.items():
            expected[f"{path}::{name}"] = UNIT if suite == "mandatory_duty_runs" else layer
    nodes = list(expected)
    report = build_shadow_plan(nodes, root=ROOT)
    assert report["assignments"] == expected
    assert report["summary"] == {
        "parity": "PASS", "collected": 7, "files": 6, "unit_only": 1, "integration_only": 2,
        "mixed": 1, "browser": 1, "budget_only": 1, "protected_pinned": 1,
        "pinned_from": {INTEGRATION: 1}, "layers": {UNIT: 3, INTEGRATION: 2, BROWSER: 1, HEAVY: 1},
    }
    buckets = verify_layer_parity(nodes, expected)
    assert sorted(node for ids in buckets.values() for node in ids) == sorted(nodes)


def test_isolated_cli_rejects_duplicate_keys_missing_and_filtered_observations(tmp_path):
    def write(name, data):
        path = tmp_path / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def run(*args):
        return subprocess.run([sys.executable, "-I", ROOT / "ci/layer_parity.py", collection, *args],
                              cwd=tmp_path, capture_output=True, text=True, timeout=10)

    collection = write("nodes", IDS)
    plan = write("plan", PLAN)
    result = run("verify", plan, write("observed", OBSERVED))
    assert result.returncode == 0 and json.loads(result.stdout)["parity"] == "PASS"
    for observed in (None, OBSERVED | {HEAVY: []}):
        result = run("verify", plan, write("observed", observed))
        assert result.returncode == 1 and json.loads(result.stdout)["parity"] == "FAIL"
    plan.write_text('{"a":"x","a":"y"}', encoding="utf-8")
    result = run("verify", plan, write("observed", OBSERVED))
    assert result.returncode == 1 and "duplicate JSON key" in result.stdout
    markers = {A: ["unit"], B: ["integration"], C: ["unit"], D: ["browser"], E: ["unit", "cpu_budget"]}
    result = run("shadow", "--markers", write("markers", markers))
    assert result.returncode == 0 and json.loads(result.stdout)["summary"]["parity"] == "PASS"
