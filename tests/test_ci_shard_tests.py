"""CI shards run every planned test exactly once, in balanced time."""
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
import yaml

from scripts import ci_shard_tests, ci_test_history
from scripts.ci_shard_tests import (
    MATRIX_LIMIT, NO_TESTS_COLLECTED, STARTUP_SECONDS, TEST_TIMEOUT_SECONDS, allocate,
    browser_needs_postgres, commands, durations, estimate_unrecorded, is_browser, item_names, matrix, pack,
    plan_shards, pytest_collection_modifyitems, run_order, run_shard, shard_bucket, split_file,
)

ROOT = Path(__file__).resolve().parents[1]
FILES = sorted(path.relative_to(ROOT).as_posix() for path in (ROOT / "tests").rglob("test_*.py"))
# Files that cannot be split over shards. Only ever remove one; make a new file splittable instead.
UNSPLITTABLE = set()


def loads(shards):
    return [shard["full_seconds"] + shard["unit_seconds"] for shard in shards]


def plan(selection, files, *, needs=lambda path: (False, False), sources=None, **limits):
    limits = {"max_workers": 8, "target": 10, "cores": 1, **limits}
    return plan_shards(selection, {"files": files, "sources": {}}, needs, read=lambda path: (sources or {}).get(path, ""), **limits)


@pytest.mark.parametrize("max_workers,target", [(5, 90), (120, 90), (500, 90), (256, 600)])  # the last one is a full run
def test_every_repository_test_runs_in_exactly_one_shard(max_workers, target):
    history = ci_test_history.load(ci_test_history.SEED)
    shards = plan_shards(dict.fromkeys(FILES, "full"), history, lambda path: (True, True),
                         max_workers=max_workers, target=target - STARTUP_SECONDS, cores=4)
    assert len(shards["tests"]) + len(shards["browser"]) <= max(max_workers, 2)
    for bucket, browser in (("tests", False), ("browser", True)):
        arguments = Counter(argument for shard in shards[bucket] for argument in shard["full"])
        assert set(arguments.values()) == {1}
        planned = defaultdict(lambda: defaultdict(set))
        for argument in arguments:
            path, _, name = argument.partition("::")
            name, _, part = name.partition("@")
            planned[path][name].add(part)
        assert sorted(planned) == [path for path in FILES if is_browser(path) == browser]
        for path, names in planned.items():
            if set(names) != {""}:
                assert sorted(names) == sorted(item_names((ROOT / path).read_text(encoding="utf-8")))
            for parts in names.values():
                count = int(next(iter(parts)).partition("/")[2] or 1)
                assert parts == ({f"{number}/{count}" for number in range(1, count + 1)} if count > 1 else {""})
        if max_workers in (120, 256):
            assert max(loads(shards[bucket])) < 1.25 * sum(loads(shards[bucket])) / len(shards[bucket])


def test_browser_and_python_shards_finish_together():
    history = ci_test_history.load(ci_test_history.SEED)
    shards = plan_shards(dict.fromkeys(FILES, "full"), history, lambda path: (True, True),
                         max_workers=120, target=120, cores=4)
    means = [sum(loads(shards[bucket])) / len(shards[bucket]) for bucket in shards]
    assert max(means) < 1.1 * min(means)


def test_a_new_file_gets_a_cautious_weight_and_a_shard():
    files = {f"tests/test_{number}.py": {"seconds": number} for number in range(1, 5)}
    result = plan(dict.fromkeys([*files, "tests/test_new.py"], "full"), files, max_workers=2)
    assert sorted(argument for shard in result["tests"] for argument in shard["full"]) == sorted([*files, "tests/test_new.py"])
    assert sum(loads(result["tests"])) == 1 + 2 + 3 + 4 + 3


def test_small_unrecorded_file_gets_a_function_estimate_without_splitting():
    source = "def test_one(): pass\ndef test_two(): pass\n"
    result = plan({"tests/test_new.py": "full"}, {}, sources={"tests/test_new.py": source}, target=20, cores=1)
    assert result["tests"][0]["full"] == ["tests/test_new.py"]
    assert loads(result["tests"]) == [10]


def test_large_unrecorded_file_counts_stacked_params_and_module_constants():
    source = """import pytest
CASES = [(1, 'a'), (2, 'b'), (3, 'c')]
@pytest.mark.parametrize('x', CASES)
@pytest.mark.parametrize('y', ['a', 'b'])
def test_many(x, y): pass
class TestGroup:
    @pytest.mark.parametrize('x', [1, 2])
    def test_method(self, x): pass
def test_plain(): pass
"""
    result = plan({"tests/test_new.py": "full"}, {}, sources={"tests/test_new.py": source}, target=10, cores=1)
    arguments = [argument for shard in result["tests"] for argument in shard["full"]]
    assert len(result["tests"]) > 1
    assert any("test_many@" in argument for argument in arguments)
    assert any("tests/test_new.py::TestGroup@" in argument for argument in arguments)
    assert sum(loads(result["tests"])) == 45


def test_collection_slices_module_and_class_cases_exactly_once(monkeypatch):
    source = """import pytest
@pytest.mark.parametrize('x', [1, 2, 3])
def test_module(x): pass
class TestGroup:
    @pytest.mark.parametrize('x', [1, 2])
    def test_method(self, x): pass
"""
    path = "tests/test_new.py"
    shards = plan({path: "full"}, {}, sources={path: source}, target=5, cores=1)
    assert len(shards["tests"]) > 1
    collected = [
        SimpleNamespace(nodeid=f"{path}::test_module[{number}]") for number in range(1, 4)
    ] + [
        SimpleNamespace(nodeid=f"{path}::TestGroup::test_method[{number}]") for number in range(1, 3)
    ]
    config = SimpleNamespace(hook=SimpleNamespace(pytest_deselected=lambda items: None))
    per_shard = []
    for shard in shards["tests"]:
        shard_kept = []
        for arguments, slices, _ in commands(shard, "tests"):
            targets = [arg for arg in arguments if arg.startswith(path)]
            kept = [item for item in collected
                    if any(item.nodeid == target or item.nodeid.startswith((f"{target}[", f"{target}::")) for target in targets)]
            monkeypatch.setenv("CI_TEST_SLICES", json.dumps(slices))
            pytest_collection_modifyitems(config, kept)
            shard_kept.extend(item.nodeid for item in kept)
        per_shard.append(set(shard_kept))
    for index, left in enumerate(per_shard):
        for right in per_shard[index + 1:]:
            assert left.isdisjoint(right)
    assert set().union(*per_shard) == {item.nodeid for item in collected}


def test_empty_parametrize_does_not_divide_by_zero_when_splitting():
    source = """import pytest
CASES = []
@pytest.mark.parametrize('x', [])
def test_empty_literal(x): pass
@pytest.mark.parametrize('x', CASES)
def test_empty_constant(x): pass
@pytest.mark.parametrize('x', [1, 2, 3, 4])
def test_normal(x): pass
"""
    path = "tests/test_empty_params.py"
    result = plan({path: "full"}, {}, sources={path: source}, target=10, cores=1)
    arguments = [argument for shard in result["tests"] for argument in shard["full"]]
    assert len(result["tests"]) > 1
    assert f"{path}::test_empty_literal" in arguments
    assert f"{path}::test_empty_constant" in arguments
    assert any(argument.startswith(f"{path}::test_normal") for argument in arguments)


def test_per_case_duration_counts_non_parametrized_items_in_mixed_files():
    items = {f"test_single_{index}": 2.0 for index in range(10)}
    items["test_param"] = 4.0
    history = {"files": {"tests/test_mixed.py": {"seconds": 24.0, "items": items, "cases": {"test_param": 2}}}}
    # 10 single-instance tests + 2 parametrized cases = 12 total cases -> 24.0 / 12 = 2.0s/case (not 24.0 / 2 = 12.0s/case).
    assert durations(history).case_seconds("tests/test_mixed.py") == pytest.approx(2.0)


def test_unrecorded_unsafe_file_stays_whole_even_when_estimate_is_large():
    source = "from tests.test_other import test_shared\n" + "\n".join(f"def test_{n}(): pass" for n in range(100))
    path = "tests/test_new.py"
    result = plan({path: "full"}, {}, sources={path: source}, target=10, cores=1)
    assert [shard["full"] for shard in result["tests"]] == [[path]]

@pytest.mark.parametrize("source", ["@pytest.mark.parametrize('x', CASES)\ndef test_a(): pass\n", "def test_a(:\n"])
def test_unreadable_parametrize_or_syntax_falls_back_cleanly(source):
    estimate = estimate_unrecorded(source, 7)
    if "CASES" in source:
        assert estimate == {"seconds": 14.0, "items": {"test_a": 14.0}, "cases": {"test_a": 1}}
    else:
        assert estimate is None
    result = plan({"tests/test_new.py": "full"}, {}, sources={"tests/test_new.py": source}, target=10, cores=1)
    assert result["tests"] and result["tests"][0]["full"] == ["tests/test_new.py"]


def test_estimate_unrecorded_handles_range_dynamic_parametrize_and_heavy_fixtures():
    range_source = """import pytest
N = 50
@pytest.mark.parametrize('x', list(range(N)))
def test_range_const(x): pass
@pytest.mark.parametrize('x', range(0, 100, 2))
def test_range_step(x): pass
"""
    range_est = estimate_unrecorded(range_source, 44.0, 5.5)
    assert range_est["cases"] == {"test_range_const": 50, "test_range_step": 50}
    assert range_est["seconds"] == pytest.approx(550.0)

    dynamic_source = """import pytest
@pytest.mark.parametrize('x', build_200_cases())
def test_dyn(x): pass
"""
    dynamic_est = estimate_unrecorded(dynamic_source, 44.0, 5.5)
    assert dynamic_est["cases"] == {"test_dyn": 1}
    assert dynamic_est["seconds"] == dynamic_est["items"]["test_dyn"]
    assert dynamic_est["items"]["test_dyn"] >= max(44.0 * 2.0, 20 * 5.5)

    loop_source = "def test_big():\n    for i in range(500):\n        assert i >= 0\n"
    assert estimate_unrecorded(loop_source, 44.0, 5.5)["seconds"] == pytest.approx(44.0)
    assert estimate_unrecorded("def test_pg(pg): pass\n", 112.0, 5.5, postgres=True)["seconds"] == pytest.approx(112.0)
    assert estimate_unrecorded("def test_ui(page): pass\n", 119.0, 12.0, browser=True)["seconds"] == pytest.approx(119.0)
    # A simple single-function pure unit test stays light instead of inflating to the full-file p75.
    assert estimate_unrecorded("def test_add():\n    assert 1 + 1 == 2\n", 44.0, 5.5)["seconds"] == pytest.approx(5.5)


def test_estimate_unrecorded_handles_huge_range_dynamic_composites_and_nonpositive_repeats():
    huge_range_source = """import pytest
@pytest.mark.parametrize('x', range(10_000_000_000_000_000_000))
def test_huge_literal_range(x): pass
@pytest.mark.parametrize('x', range(10_000_000_000_000_000_000, 0, -1))
def test_huge_negative_step(x): pass
@pytest.mark.parametrize('x', range(10_000_000_000_000_000_000, 10_000_000_000_000_000_005))
def test_huge_shifted_range(x): pass
@pytest.mark.parametrize('x', range(10**19))
def test_huge_pow_range(x): pass
"""
    huge_est = estimate_unrecorded(huge_range_source, 44.0, 5.5)
    assert huge_est["cases"] == {
        "test_huge_literal_range": ci_shard_tests._MAX_STATIC_CASES,
        "test_huge_negative_step": ci_shard_tests._MAX_STATIC_CASES,
        "test_huge_shifted_range": 5,
        "test_huge_pow_range": 1,
    }
    assert huge_est["items"]["test_huge_pow_range"] >= max(44.0 * 2.0, 20 * 5.5)

    dynamic_source = """import pytest
@pytest.mark.parametrize('x', a + b)
def test_dyn_add(x): pass
@pytest.mark.parametrize('x', [*a, *b])
def test_dyn_star_pair(x): pass
@pytest.mark.parametrize('x', [1, *a])
def test_dyn_star_mixed(x): pass
@pytest.mark.parametrize('x', {**a, **b})
def test_dyn_dict_unpack(x): pass
@pytest.mark.parametrize('x', a * 3)
def test_dyn_mul(x): pass
@pytest.mark.parametrize('x', [1, 2, 3])
@pytest.mark.parametrize('y', build_cases())
def test_dyn_stacked(x, y): pass
"""
    dyn_est = estimate_unrecorded(dynamic_source, 44.0, 5.5)
    assert dyn_est["cases"] == {
        "test_dyn_add": 1,
        "test_dyn_star_pair": 1,
        "test_dyn_star_mixed": 1,
        "test_dyn_dict_unpack": 1,
        "test_dyn_mul": 1,
        "test_dyn_stacked": 1,
    }
    for name, cost in dyn_est["items"].items():
        assert cost >= max(44.0 * 2.0, 20 * 5.5), name
    # Planning must never create bogus @1/2 slices for dynamic expressions.
    dyn_plan = plan(
        {"tests/test_dyn_composites.py": "full"},
        {},
        sources={"tests/test_dyn_composites.py": dynamic_source},
        max_workers=8,
        target=10,
        cores=1,
    )
    dyn_args = [arg for shard in dyn_plan["tests"] for arg in shard["full"]]
    assert not any("@" in arg for arg in dyn_args), dyn_args

    repeat_source = """import pytest
@pytest.mark.parametrize('x', [1, 2, 3] * 0)
def test_mul_zero(x): pass
@pytest.mark.parametrize('x', [1, 2, 3] * -1)
def test_mul_neg_one(x): pass
@pytest.mark.parametrize('x', -5 * [1, 2, 3])
def test_neg_five_mul(x): pass
@pytest.mark.parametrize('x', ([1, 2, 3] * 0) + [4, 5])
def test_mul_zero_plus_two(x): pass
@pytest.mark.parametrize('x', [] + [])
def test_empty_plus_empty(x): pass
"""
    repeat_est = estimate_unrecorded(repeat_source, 44.0, 5.5)
    assert repeat_est["cases"] == {
        "test_mul_zero": 1,
        "test_mul_neg_one": 1,
        "test_neg_five_mul": 1,
        "test_mul_zero_plus_two": 2,
        "test_empty_plus_empty": 1,
    }
    assert repeat_est["items"]["test_mul_zero"] == pytest.approx(5.5)
    assert repeat_est["items"]["test_mul_neg_one"] == pytest.approx(5.5)
    assert repeat_est["items"]["test_neg_five_mul"] == pytest.approx(5.5)
    assert repeat_est["items"]["test_mul_zero_plus_two"] == pytest.approx(11.0)
    assert repeat_est["items"]["test_empty_plus_empty"] == pytest.approx(5.5)


def test_new_huge_unrecorded_test_is_not_packed_onto_full_shard():
    history = {
        f"tests/test_existing_{index}.py": {"seconds": 95.0, "items": {f"test_{index}": 95.0}, "cases": {f"test_{index}": 10}}
        for index in range(4)
    }
    dyn_path = "tests/test_new_dynamic.py"
    range_path = "tests/test_new_range.py"
    sources = {
        dyn_path: "import pytest\n@pytest.mark.parametrize('x', build_200_cases())\ndef test_dyn(x): pass\n",
        range_path: "import pytest\n@pytest.mark.parametrize('x', list(range(50)))\ndef test_rng(x): pass\n",
    }
    result = plan(
        dict.fromkeys([*history, dyn_path, range_path], "full"),
        history,
        sources=sources,
        max_workers=12,
        target=100,
        cores=1,
    )
    shards = result["tests"]
    dyn_shards = [shard for shard in shards if any(arg.startswith(dyn_path) for arg in shard["full"])]
    assert len(dyn_shards) == 1
    # Dynamic parametrize is never squeezed onto an already-full 95s shard as a ~6s file.
    assert dyn_shards[0]["full"] == [dyn_path]
    assert dyn_shards[0]["unit_seconds"] == 0
    assert loads(dyn_shards)[0] >= 190.0
    # Static list(range(50)) splits cleanly across shards using its proven 50 cases.
    range_args = [arg for shard in shards for arg in shard["full"] if arg.startswith(range_path)]
    assert len(range_args) > 1 and all("@" in arg for arg in range_args)
    # Selection-side durations(history, read=...) agrees with plan_shards() on unrecorded files.
    cost = durations({"files": history, "sources": {}}, read=sources.__getitem__)
    assert cost(dyn_path, "full") == pytest.approx(dyn_shards[0]["full_seconds"], abs=0.1)
    assert cost(range_path, "full") == pytest.approx(
        sum(shard["full_seconds"] for shard in shards if any(arg.startswith(range_path) for arg in shard["full"]))
        - sum(95.0 for shard in shards
              for arg in shard["full"]
              if arg.startswith("tests/test_existing_") and any(a.startswith(range_path) for a in shard["full"])),
        abs=0.5,
    )


def test_pg_browser_shards_backfill_with_compatible_non_pg_units():
    def unit(name, seconds, postgres, web=True):
        return {"args": [name], "seconds": seconds, "longest": seconds, "depth": "full",
                "postgres": postgres, "web": web}

    # 2 PG browser files (650s each = 1300s) + 30 non-PG browser files (100s each = 3000s) across 5 shards (cap=950s).
    # allocate([1300, 3000], 5) gives 2 PG shards (650s each) and 3 non-PG shards (1000s each > 950s cap).
    # Without backfill, the 2 PG shards sit underfilled at 650s and non-PG takes the spare 6th shard (or peaks at 1000s).
    # With backfill, non-PG units fill the 2 already-allocated PG shards' idle headroom -> 5 balanced shards peaking at 900s
    # with zero extra PG shards and zero spare shards consumed.
    units = [unit(f"tests/test_browser_pg_{i}.py", 650, True) for i in range(2)] + [
        unit(f"tests/test_browser_plain_{i}.py", 100, False) for i in range(30)
    ]
    shards = shard_bucket(units, 5, spare=1, capacity=950)
    assert len(shards) == 5
    assert sum(shard["postgres"] for shard in shards) == 2
    assert max(loads(shards)) == 900
    assert min(loads(shards)) >= 800
    for shard in shards:
        if not shard["postgres"]:
            assert not any("test_browser_pg_" in arg for arg in shard["full"])


def test_seed_durations_covers_active_suite_without_cache_miss_explosion():
    from scripts import ci_select_tests

    raw = json.loads(ci_test_history.SEED.read_text(encoding="utf-8"))
    files = raw["files"]
    assert list(files) == sorted(files)
    history = ci_test_history.load(ci_test_history.SEED)
    # Refreshed seed replaces the 2,146-file Dec 26 snapshot (694 missing files) and its +47% inflated browser totals.
    assert len(history["files"]) >= 2_500
    browser_work = sum(rec["seconds"] for path, rec in history["files"].items() if is_browser(path))
    assert 35_000 < browser_work < 70_000
    assert ci_select_tests.FULL_TARGET_SECONDS == 360.0
    shards = plan_shards(
        dict.fromkeys(FILES, "full"),
        history,
        lambda path: (bool(history["files"].get(path, {}).get("postgres")), bool(history["files"].get(path, {}).get("web"))),
        max_workers=ci_select_tests.FULL_WORKERS,
        target=ci_select_tests.FULL_TARGET_SECONDS - STARTUP_SECONDS,
        cores=4,
    )
    total_shards = len(shards["tests"]) + len(shards["browser"])
    assert 110 <= total_shards < ci_select_tests.FULL_WORKERS


def test_unreadable_file_uses_the_existing_default():
    result = plan_shards({"tests/test_missing.py": "full"}, {"files": {}, "sources": {}}, lambda _: (False, False),
                         max_workers=1, target=10, cores=1, read=lambda _: (_ for _ in ()).throw(OSError("missing")))
    assert result["tests"][0]["full"] == ["tests/test_missing.py"]
    assert loads(result["tests"]) == [5]


def test_recorded_file_does_not_use_ast_estimate():
    source = "def test_one(): pass\ndef test_two(): pass\n"
    result = plan({"tests/test_known.py": "full"}, {"tests/test_known.py": {"seconds": 7}},
                  sources={"tests/test_known.py": source}, target=10, cores=1)
    assert loads(result["tests"]) == [7]


def test_longest_first_packing_is_balanced_and_repeatable():
    units = [{"args": [str(number)], "seconds": seconds} for number, seconds in enumerate([7, 6, 5, 4, 3, 2, 1, 2])]
    shards = pack(units, 3)
    # Longest first is within 4/3 of the best packing (10 each here) and never leaves a shard idle.
    assert [sum(unit["seconds"] for unit in shard) for shard in shards] == [11, 10, 9]
    assert pack(list(reversed(units)), 3) == shards


def test_long_file_splits_into_whole_functions_and_long_function_into_cases():
    source = "def test_a(): pass\ndef helper(): pass\nasync def test_b(): pass\nclass TestC: pass\n"
    record = {"seconds": 40, "items": {"test_a": 20, "test_b": 10, "TestC": 10}, "cases": {"test_a": 9}}
    shards = plan({"tests/test_x.py": "full"}, {"tests/test_x.py": record}, sources={"tests/test_x.py": source})["tests"]
    assert sorted(argument for shard in shards for argument in shard["full"]) == [
        "tests/test_x.py::TestC", *(f"tests/test_x.py::test_a@{number}/4" for number in range(1, 5)), "tests/test_x.py::test_b"]
    assert max(loads(shards)) == 10


@pytest.mark.parametrize("source", [
    "from tests.test_other import test_shared\ndef test_a(): pass\n",
    "from tests.test_other import *\ndef test_a(): pass\n",
    "test_made = make()\ndef test_a(): pass\n",
    "if True:\n    def test_hidden(): pass\ndef test_a(): pass\n",
    "class Legacy(unittest.TestCase): pass\ndef test_a(): pass\n",
    "def test_a(): pass\ndef test_a(): pass\n",
])
def test_a_file_only_pytest_can_read_is_never_split(source):
    assert item_names(source) is None
    shards = plan({"tests/test_x.py": "full"}, {"tests/test_x.py": {"seconds": 900}}, sources={"tests/test_x.py": source})
    assert [shard["full"] for shard in shards["tests"]] == [["tests/test_x.py"]]


def test_every_test_file_can_be_split_over_shards():
    # A file that cannot be split runs on one runner however long it grows, and holds up the whole run.
    found = {path for path in FILES if item_names((ROOT / path).read_text(encoding="utf-8")) is None}
    assert not found - UNSPLITTABLE, (
        f"{sorted(found - UNSPLITTABLE)} cannot be split over CI shards. Define each test once, with def or class at module "
        "level: no unittest.TestCase, no import *, and no test*/Test* name that is imported, assigned or defined "
        "conditionally (import a helper under another name).")
    assert not UNSPLITTABLE - found, f"Remove from UNSPLITTABLE: {sorted(UNSPLITTABLE - found)}"


@pytest.mark.parametrize("module", ["fastapi.testclient", "starlette.testclient"])
def test_a_file_that_imports_the_test_client_is_still_split(module):
    source = f"from {module} import TestClient\ndef test_a(): pass\ndef test_b(): pass\n"
    assert item_names(source) == ["test_a", "test_b"]
    for other in ("tests.other", f".{module}", f"..{module}"):
        assert item_names(source.replace(module, other)) is None
    assert getattr(pytest.importorskip(module), "TestClient").__test__ is False


def test_pieces_of_one_file_go_to_different_shards():
    # Equal totals: by time alone, the last piece of the long file would join its first one.
    units = [{"args": [f"tests/test_long.py::test_{number}"], "seconds": seconds} for number, seconds in enumerate([5, 4, 3])]
    units += [{"args": ["tests/test_other.py"], "seconds": 6}, {"args": ["tests/test_more.py"], "seconds": 1}]
    for shard in pack(units, 3):
        assert sum(unit["args"][0].startswith("tests/test_long.py") for unit in shard) == 1
    # With more pieces than shards, every piece still lands in exactly one.
    packed = [unit["args"][0] for shard in pack(units, 2) for unit in shard]
    assert sorted(packed) == sorted(unit["args"][0] for unit in units)


def test_a_heavy_parametrised_test_is_spread_over_shards():
    path = "tests/test_heavy.py"
    record = {"seconds": 680, "items": {"test_cases": 520, "test_one": 150, "test_quick": 10}, "cases": {"test_cases": 4}}
    source = "def test_cases(): pass\ndef test_one(): pass\ndef test_quick(): pass\n"
    others = {f"tests/test_{number}.py": {"seconds": 100} for number in range(20)}
    shards = plan(dict.fromkeys([path, *others], "full"), {path: record, **others}, sources={path: source},
                  max_workers=10, target=65, cores=4)["tests"]
    held = [[argument for argument in shard["full"] if argument.startswith(path)] for shard in shards]
    assert max(map(len, held)) == 1 and sum(map(len, held)) == 6
    assert sorted(argument for arguments in held for argument in arguments) == [
        *(f"{path}::test_cases@{number}/4" for number in range(1, 5)), f"{path}::test_one", f"{path}::test_quick"]


def test_long_tests_start_first_and_a_file_stays_together():
    source = "def test_a(): pass\ndef test_b(): pass\ndef test_c(): pass\n"
    pieces = split_file("tests/test_x.py", {"items": {"test_a": 1, "test_b": 9, "test_c": 8}, "cases": {"test_c": 4}}, 18, 9, source)
    whole = {"args": ["tests/test_y.py"], "seconds": 30, "longest": 5}
    assert run_order([whole, *pieces]) == [f"tests/test_x.py::{name}" for name in ("test_b", "test_c", "test_a")] + ["tests/test_y.py"]


def test_a_group_over_the_target_takes_unused_workers():
    needs = {f"tests/test_{number}.py": (False, number < 4) for number in range(6)}
    files = {path: {"seconds": 10} for path in needs}
    result = plan(dict.fromkeys(files, "full"), files, needs=needs.get, target=15, max_workers=8)["tests"]
    # Four shards hold 60s in total, but no division of them holds 40s and 20s. A fifth does.
    assert Counter(shard["web"] for shard in result) == {True: 3, False: 2}
    limited = plan(dict.fromkeys(files, "full"), files, needs=needs.get, target=15, max_workers=3)["tests"]
    assert len(limited) == 3


def test_a_group_that_cannot_be_divided_leaves_unused_workers_to_others():
    needs = {"tests/test_one.py": (False, True), **{f"tests/test_{number}.py": (False, False) for number in range(4)}}
    files = {path: {"seconds": 100 if path == "tests/test_one.py" else 10} for path in needs}
    units = [{"args": [path], "seconds": record["seconds"], "longest": 1, "depth": "full", "postgres": False,
              "web": needs[path][1]} for path, record in files.items()]
    shards = shard_bucket(units, 2, spare=3, capacity=12)
    assert sorted(shard["full"] for shard in shards) == sorted([path] for path in needs)


def test_service_group_merge_only_uses_a_measured_same_postgres_peak_win():
    def unit(name, seconds, postgres, web):
        return {"args": [name], "seconds": seconds, "longest": seconds, "depth": "full",
                "postgres": postgres, "web": web}

    units = [
        unit("clean-a", 12, False, False), unit("clean-b", 12, False, False),
        unit("web-a", 10, False, True), unit("web-b", 10, False, True),
        unit("pg-a", 9, True, False), unit("pg-b", 9, True, False),
        unit("pg-web-a", 8, True, True), unit("pg-web-b", 8, True, True),
    ]
    shards = shard_bucket(units, 4)
    assert max(loads(shards)) == 22
    assert all(not ("clean-a" in shard["full"] or "clean-b" in shard["full"]) or shard["web"] for shard in shards)
    assert all(not ("pg-a" in shard["full"] or "pg-b" in shard["full"]) or shard["postgres"] for shard in shards)
    assert sorted(argument for shard in shards for argument in shard["full"]) == sorted(unit["args"][0] for unit in units)


def test_workers_are_shared_by_total_time_within_the_matrix_limit():
    assert allocate([300, 100], 8) == [6, 2]
    assert allocate([1000, 1], 4) == [3, 1]
    assert allocate([10, 0], 4) == [4, 0]
    files = {f"tests/test_{name}{number}.py": {"seconds": 10} for name in ("a", "browser_") for number in range(400)}
    result = plan(dict.fromkeys(files, "full"), files, max_workers=600)
    assert [len(result["tests"]), len(result["browser"])] == [MATRIX_LIMIT, MATRIX_LIMIT]


def test_no_selected_browser_tests_means_no_browser_shards():
    result = plan({"tests/test_a.py": "full"}, {"tests/test_a.py": {"seconds": 1}})
    assert result["browser"] == [] and matrix(result["browser"]) == []


def test_pure_sqlite_browser_source_does_not_need_postgres():
    source = "import pytest\npytestmark = pytest.mark.browser\ndef test_sqlite(live_server, h): pass\n"
    assert not browser_needs_postgres(source)
    result = plan({"tests/test_browser_sqlite.py": "full"},
                  {"tests/test_browser_sqlite.py": {"seconds": 10, "postgres": False}},
                  needs=lambda path: (True, False), sources={"tests/test_browser_sqlite.py": source})
    assert result["browser"][0]["postgres"] is False


def test_browser_direct_postgres_fixture_or_marker_needs_postgres():
    source = "import pytest\npytestmark = pytest.mark.postgres\ndef test_postgres(pg): pass\n"
    assert browser_needs_postgres(source)
    result = plan({"tests/test_browser_postgres.py": "full"},
                  {"tests/test_browser_postgres.py": {"seconds": 10, "postgres": False}},
                  sources={"tests/test_browser_postgres.py": source})
    assert result["browser"][0]["postgres"] is True


def test_browser_dynamic_or_imported_postgres_fixture_needs_postgres():
    sources = {
        "tests/test_browser_dynamic.py": "def test_dynamic(request): request.getfixturevalue(request.param)\n",
        "tests/test_browser_imported.py": "from .browser_pg_helper import make_pg\ndef test_imported(): make_pg()\n",
        "tests/test_browser_absolute.py": "from tests.browser_pg_helper import make_pg\ndef test_absolute(): make_pg()\n",
        "tests/test_browser_nested.py": "def test_nested(request):\n    from .browser_pg_helper import make_pg\n    make_pg(request)\n",
        "tests/test_browser_chain.py": "from .helper_a import run_it\ndef test_chain(request): run_it(request)\n",
        "tests/test_browser_chain_import.py": "from .helper_a_import import run_it\ndef test_chain_import(request): run_it(request)\n",
        "tests/test_browser_missing_import.py": "import tests.missing_pg_helper\ndef test_missing(): pass\n",
        "tests/test_browser_missing_from.py": "from tests.missing_pg_helper import run_it\ndef test_missing(): run_it()\n",
        "tests/helper_a.py": "from .helper_b import make_pg\ndef run_it(request): return make_pg(request)\n",
        "tests/helper_a_import.py": "import tests.helper_b as hb\ndef run_it(request): return hb.make_pg(request)\n",
        "tests/helper_b.py": "def make_pg(request): return request.getfixturevalue('postgres_harness')\n",
        "tests/browser_pg_helper.py": "def make_pg(request): return request.getfixturevalue('postgres_harness')\n",
    }
    assert browser_needs_postgres(sources["tests/test_browser_dynamic.py"])
    for name in (
        "tests/test_browser_imported.py",
        "tests/test_browser_absolute.py",
        "tests/test_browser_nested.py",
        "tests/test_browser_chain.py",
        "tests/test_browser_chain_import.py",
        "tests/test_browser_missing_import.py",
        "tests/test_browser_missing_from.py",
    ):
        assert browser_needs_postgres(sources[name], path=name, read=sources.__getitem__), name
    files = {path: {"seconds": 10, "postgres": False} for path in sources if path.startswith("tests/test_browser")}
    result = plan_shards(dict.fromkeys(files, "full"), {"files": files, "sources": {}}, lambda _: (False, False),
                         max_workers=8, target=10, cores=1, read=sources.__getitem__)
    assert {argument.partition("::")[0]: shard["postgres"]
            for shard in result["browser"] for argument in shard["full"]} == {
        path: True for path in files
    }


def test_browser_helper_chain_ignores_unrelated_postgres_symbols_and_caches_reads():
    sources = {
        "tests/test_browser_sqlite_one.py": "from .shared_helper import sqlite_only\ndef test_one(): sqlite_only()\n",
        "tests/test_browser_sqlite_two.py": "from .shared_helper import sqlite_only\ndef test_two(): sqlite_only()\n",
        "tests/shared_helper.py": (
            "from .pg_only_helper import make_pg\n"
            "def sqlite_only(): return 1\n"
            "def pg_path(request): return make_pg(request)\n"
        ),
        "tests/pg_only_helper.py": "def make_pg(request): return request.getfixturevalue('postgres_harness')\n",
    }
    reads = Counter()

    def counted_read(path):
        reads[path] += 1
        return sources[path]

    files = {
        "tests/test_browser_sqlite_one.py": {"seconds": 10, "postgres": False},
        "tests/test_browser_sqlite_two.py": {"seconds": 10, "postgres": False},
    }
    result = plan_shards(dict.fromkeys(files, "full"), {"files": files, "sources": {}}, lambda _: (True, False),
                         max_workers=8, target=10, cores=1, read=counted_read)
    assert all(shard["postgres"] is False for shard in result["browser"])
    assert reads["tests/shared_helper.py"] == 1
    assert reads["tests/pg_only_helper.py"] == 0


def test_plan_shards_self_heals_poisoned_postgres_false_for_non_browser_tests(monkeypatch):
    from scripts.ci_select_tests import Repository

    targets = [
        "tests/test_bulk_person_alias_witness.py",
        "tests/test_resolve_issues.py",
    ]
    repo = Repository()
    poisoned = {
        "files": {
            path: {"seconds": 10.0, "signature": repo.signature(path), "postgres": False, "web": False}
            for path in targets
        },
        "sources": {},
    }
    for path in targets:
        for needs in (repo.needs(poisoned), lambda _path: (False, False)):
            planned = plan_shards({path: "full"}, poisoned, needs, max_workers=2, target=10, cores=1,
                                  read=repo.text.__getitem__)
            assert planned["tests"]
            assert {arg.partition("::")[0] for shard in planned["tests"] for arg in shard["full"]} == {path}
            assert all(shard["postgres"] is True for shard in planned["tests"])
            monkeypatch.setenv("TEST_POSTGRES_URL", "postgresql+psycopg://synthetic")
            monkeypatch.delenv("CI_HISTORY_DIR", raising=False)
            for index in range(1, len(planned["tests"]) + 1):
                seen_urls = []
                assert run_shard(planned, "tests", index,
                                 call=lambda args, env, cwd: seen_urls.append("TEST_POSTGRES_URL" in env) or 0) == 0
                assert seen_urls == [True]


@pytest.mark.parametrize("error", [OSError("unreadable"), UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"), KeyError("missing")])
def test_plan_shards_fails_closed_to_postgres_when_non_browser_source_unreadable(error):
    path = "tests/test_unreadable_pg.py"
    history = {
        "files": {path: {"seconds": 10.0, "postgres": False, "web": False}},
        "sources": {},
    }

    def bad_read(_path):
        raise error

    planned = plan_shards(
        {path: "full"}, history, lambda _path: (False, False),
        max_workers=2, target=60, cores=4, read=bad_read,
    )
    assert planned["tests"]
    assert all(shard["postgres"] is True for shard in planned["tests"])


def test_plan_shards_reuses_repository_needs_reader_and_cache_when_read_omitted(tmp_path):
    from scripts.ci_select_tests import Repository

    files = {
        "tests/conftest.py": "",
        "tests/test_synthetic_clean.py": "def test_plain():\n    assert 1 == 1\n",
        "tests/test_synthetic_pg.py": "import pytest\npytestmark = pytest.mark.postgres\ndef test_pg(pg_database_url): pass\n",
    }
    for rel, content in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    repo = Repository(tmp_path)
    clean, pg, missing = "tests/test_synthetic_clean.py", "tests/test_synthetic_pg.py", "tests/test_not_in_repo.py"
    history = {
        "files": {
            clean: {"seconds": 1.0, "signature": repo.signature(clean), "postgres": False, "web": False},
            pg: {"seconds": 1.0, "signature": repo.signature(pg), "postgres": False, "web": False},
        },
        "sources": {},
    }

    clean_plan = plan_shards({clean: "full"}, history, repo.needs(history), max_workers=1, target=60, cores=4)
    assert matrix(clean_plan["tests"]) == [{"shard": 1, "postgres": False, "needs_web": False}]

    pg_plan = plan_shards({pg: "full"}, history, repo.needs(history), max_workers=1, target=60, cores=4)
    assert matrix(pg_plan["tests"]) == [{"shard": 1, "postgres": True, "needs_web": False}]

    # Missing key in _pg_read (both postgres=False fail-closed and unrecorded source fallback) never raises KeyError.
    for needs_pg in (False, True):
        missing_needs = lambda _path, pg=needs_pg: (pg, False)
        missing_needs._pg_read = repo.text.__getitem__
        missing_needs._pg_cache = repo.needs(history)._pg_cache
        missing_plan = plan_shards({missing: "full"}, {"files": {}, "sources": {}}, missing_needs, max_workers=1, target=60, cores=4)
        assert matrix(missing_plan["tests"]) == [{"shard": 1, "postgres": True, "needs_web": False}]


def test_non_browser_source_audit_ignores_comments_strings_and_non_backend_params():
    sources = {
        "tests/test_plain_comments.py": (
            "# Mentioning postgres, pg and score_check_enabled in a comment or docstring.\n"
            '"""Never uses postgres or pg fixtures."""\n'
            "import pytest\n"
            "from .pg_marked_helper import pure_helper\n"
            "@pytest.fixture(params=[False, True])\n"
            "def flag(request): return request.param\n"
            "@pytest.mark.parametrize('host', ['localhost', 'postgres'])\n"
            "def test_host(h, host, flag): return pure_helper(h)\n"
            "@pytest.mark.parametrize('fake', ['pg_restore', 'pg_dump'])\n"
            "def test_fake(fake): pass\n"
        ),
        "tests/pg_marked_helper.py": (
            "import pytest\n"
            "pytestmark = pytest.mark.postgres\n"
            "@pytest.fixture\n"
            "def h(request): return request.getfixturevalue('pg')\n"
            "def pure_helper(h): return h\n"
        ),
    }
    files = {"tests/test_plain_comments.py": {"seconds": 10.0, "postgres": False}}
    planned = plan_shards(
        {"tests/test_plain_comments.py": "full"},
        {"files": files, "sources": {}},
        lambda _path: (False, False),
        max_workers=2,
        target=60,
        cores=4,
        read=sources.__getitem__,
    )
    assert planned["tests"][0]["postgres"] is False


def test_only_shards_that_need_postgres_or_the_web_build_ask_for_them():
    needs = {"tests/test_pg.py": (True, False), "tests/test_web.py": (False, True), "tests/test_plain.py": (False, False)}
    files = {path: {"seconds": 10, "unit": 10} for path in needs}
    result = plan(dict.fromkeys(files, "full"), files, needs=needs.get)["tests"]
    assert {(shard["full"][0], shard["postgres"], shard["web"]) for shard in result} == {
        (path, *flags) for path, flags in needs.items()}
    together = plan(dict.fromkeys(files, "full"), files, needs=needs.get, max_workers=1)["tests"]
    assert matrix(together) == [{"shard": 1, "postgres": True, "needs_web": True}]
    assert not plan({"tests/test_pg.py": "unit"}, files, needs=needs.get)["tests"][0]["postgres"]


def test_short_runs_stay_in_one_process_and_unit_runs_never_see_postgres(monkeypatch):
    monkeypatch.setenv("TEST_POSTGRES_URL", "postgresql+psycopg://synthetic")
    monkeypatch.delenv("CI_FAILED_NODEIDS", raising=False)
    monkeypatch.delenv("CI_HISTORY_DIR", raising=False)
    shard = {"full": ["tests/test_a.py"], "unit": ["tests/test_b.py"], "full_seconds": 60, "unit_seconds": 3,
             "postgres": True, "web": False}
    calls = []
    run = lambda arguments, env, cwd: calls.append((arguments, "TEST_POSTGRES_URL" in env)) or NO_TESTS_COLLECTED
    assert run_shard({"tests": [shard]}, "tests", 1, call=run) == NO_TESTS_COLLECTED
    (full, full_postgres), (unit, unit_postgres) = calls
    assert full[full.index("-n"):full.index("-n") + 4] == ["-n", "auto", "--dist", "worksteal"] and full_postgres
    assert "-n" not in unit and not unit_postgres
    assert unit[-2].startswith("unit and not (browser")


@pytest.mark.parametrize("bucket", ["tests", "browser"])
def test_every_shard_has_a_test_timeout_that_a_caller_can_replace(monkeypatch, bucket):
    shard = {"full": ["tests/test_a.py"], "unit": ["tests/test_b.py"], "full_seconds": 60, "unit_seconds": 3, "postgres": False}
    seen = []
    run = lambda: run_shard({bucket: [shard]}, bucket, 1, call=lambda arguments, env, cwd: seen.append(env["PYTEST_TIMEOUT"]) or 0)
    for value in (None, "", "7"):
        monkeypatch.delenv("PYTEST_TIMEOUT", raising=False)
        if value is not None:
            monkeypatch.setenv("PYTEST_TIMEOUT", value)
        assert run() == 0
    assert seen == [str(TEST_TIMEOUT_SECONDS[bucket])] * 4 + ["7"] * 2


@pytest.mark.parametrize("parallel", [[], ["-n", "2"]])
def test_a_hung_test_fails_alone_and_a_marker_extends_its_own_limit(tmp_path, monkeypatch, parallel):
    (tmp_path / "test_hang.py").write_text(
        "import threading\nimport pytest\ndef test_hangs(): threading.Event().wait()\n"
        "@pytest.mark.timeout(120)\ndef test_long(): threading.Event().wait(1.5)\ndef test_after(): pass\n", encoding="utf-8")
    monkeypatch.setitem(TEST_TIMEOUT_SECONDS, "tests", 1)
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    for name in ("CI_HISTORY_DIR", "CI_FAILED_NODEIDS", "PYTEST_TIMEOUT", "PYTEST_ADDOPTS", "PYTEST_XDIST_WORKER"):
        monkeypatch.delenv(name, raising=False)
    shard = {"full": ["test_hang.py"], "unit": [], "full_seconds": 1, "unit_seconds": 0, "postgres": False}
    output = []

    def call(arguments, env, cwd):
        result = subprocess.run([*arguments, *parallel, "-rA", "--rootdir", str(tmp_path), "-p", "no:cacheprovider"],
                                env=env, cwd=tmp_path, capture_output=True, text=True, timeout=100)
        output.extend(line.partition(" - ")[0] for line in result.stdout.splitlines() if line.startswith(("PASSED", "FAILED")))
        return result.returncode

    assert run_shard({"tests": [shard]}, "tests", 1, call=call) == 1
    assert sorted(output) == ["FAILED test_hang.py::test_hangs", "PASSED test_hang.py::test_after", "PASSED test_hang.py::test_long"]


def test_hung_worker_thread_reports_its_stack_on_pytest_timeout(tmp_path, monkeypatch):
    (tmp_path / "test_worker_hang.py").write_text(
        "import threading\n"
        "def test_worker_hang():\n"
        "    done = threading.Event()\n"
        "    def worker_fn():\n"
        "        done.wait(10)\n"
        "    thread = threading.Thread(target=worker_fn, name='app-worker', daemon=True)\n"
        "    thread.start()\n"
        "    try:\n"
        "        thread.join()\n"
        "    finally:\n"
        "        done.set()\n",
        encoding="utf-8",
    )
    monkeypatch.setitem(TEST_TIMEOUT_SECONDS, "tests", 1)
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    for name in ("CI_HISTORY_DIR", "CI_FAILED_NODEIDS", "PYTEST_TIMEOUT", "PYTEST_ADDOPTS", "PYTEST_XDIST_WORKER"):
        monkeypatch.delenv(name, raising=False)
    shard = {"full": ["test_worker_hang.py"], "unit": [], "full_seconds": 1, "unit_seconds": 0, "postgres": False}
    captured = []

    def call(arguments, env, cwd):
        result = subprocess.run([*arguments, "--rootdir", str(tmp_path), "-p", "no:cacheprovider"],
                                env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60)
        captured.append(result.stdout + result.stderr)
        return result.returncode

    assert run_shard({"tests": [shard]}, "tests", 1, call=call) == 1
    combined = "\n".join(captured)
    assert "Timeout (>1.0s) from pytest-timeout." in combined
    assert "Stack of app-worker" in combined and "in worker_fn" in combined


@pytest.mark.parametrize("bucket", ["tests", "browser"])
def test_every_shard_run_omits_mid_test_faulthandler_and_keeps_24m_limit(bucket):
    shard = {"full": ["tests/test_a.py"], "unit": ["tests/test_b.py"], "full_seconds": 60, "unit_seconds": 3, "postgres": False}
    for arguments, _, _ in commands(shard, bucket):
        assert not any("faulthandler_timeout" in argument for argument in arguments)
        assert not any("stack_dump_seconds" in argument for argument in arguments)
    assert ci_shard_tests.SHARD_LIMIT_SECONDS == 24 * 60


def living(*pids):
    """Those of these processes that still run. A zombie has ended."""
    def runs(pid):
        try:
            return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
        except (FileNotFoundError, ProcessLookupError):  # Gone, before the file was opened or while it was read.
            return False
    return [pid for pid in pids if runs(pid)]


# Prints its process id and ignores SIGTERM.
STUBBORN = ("import os, signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(os.getpid(), flush=True)\n"
            "while True: signal.pause()")


def test_a_shard_at_its_limit_names_the_stuck_test_and_leaves_nothing_running(tmp_path, monkeypatch, capfd):
    pids, failures, history = tmp_path / "pids", tmp_path / "failed.txt", tmp_path / "history"
    (tmp_path / "test_stuck.py").write_text(
        "import os, re, subprocess, sys\nimport pytest\n"
        "@pytest.mark.parametrize('case', range(4))\ndef test_quick(case): pass\n"
        "@pytest.mark.parametrize('case', ['native'])\ndef test_stuck(case):\n"
        f"    file = open({str(pids)!r}, 'a')\n    print(os.getpid(), file=file, flush=True)\n"
        f"    subprocess.Popen([sys.executable, '-c', {STUBBORN!r}], stdout=file, start_new_session=True)\n"
        "    re.match('(a+)+$', 'a' * 99 + 'b')\n", encoding="utf-8")  # Holds the interpreter lock for ages.
    for name in ("PYTEST_TIMEOUT", "PYTEST_ADDOPTS", "PYTEST_XDIST_WORKER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    monkeypatch.setenv("CI_FAILED_NODEIDS", str(failures))
    monkeypatch.setenv("CI_HISTORY_DIR", str(history))
    monkeypatch.setenv("CI_SHARD_LIMIT_SECONDS", "15")
    monkeypatch.setattr(ci_shard_tests, "STOP_SECONDS", 1)
    path = str(tmp_path / "test_stuck.py")
    shard = {"full": [path], "unit": [path], "full_seconds": 60, "unit_seconds": 1, "postgres": False}
    assert run_shard({"tests": [shard]}, "tests", 1) == ci_shard_tests.TIMED_OUT
    output, _ = capfd.readouterr()
    # The directory before the file name depends on where pytest finds its root.
    assert re.search(r"Still running: (\S+/)?test_stuck\.py::test_stuck\[native\]\n$", output), output
    assert output.count("in test_stuck") == 1  # At the limit.
    assert output.count("tests shard 1/1") == 1  # Nothing starts after the limit.
    worker, detached = map(int, pids.read_text(encoding="utf-8").split())
    assert living(worker, detached) == []
    rows = [json.loads(line) for file in history.glob("*.jsonl") for line in file.read_text(encoding="utf-8").splitlines()]
    assert sum(row[0] == "time" and row[2] == "test_quick" and row[-1] for row in rows) == 4
    assert failures.read_text(encoding="utf-8") == ""  # The list is incomplete.


def test_stopping_a_run_kills_what_ignores_sigterm_in_any_session():
    code = ("import signal, subprocess, sys\nfor detached in (False, True):\n"
            f"    subprocess.Popen([sys.executable, '-c', {STUBBORN!r}], start_new_session=detached)\nsignal.pause()")
    with subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, start_new_session=True) as process:
        children = [int(process.stdout.readline()) for _ in range(2)]
        ci_shard_tests.stop(process, 0.5)
    assert process.returncode == -signal.SIGTERM and living(process.pid, *children) == []


@pytest.fixture
def stubborn():
    """A process that only SIGKILL ends."""
    with subprocess.Popen([sys.executable, "-c", STUBBORN], stdout=subprocess.PIPE, text=True, start_new_session=True) as process:
        assert int(process.stdout.readline()) == process.pid
        yield process
        process.kill()


def test_a_process_that_took_over_an_id_is_never_signalled(stubborn):
    now = ci_shard_tests.process_table()[stubborn.pid]
    earlier = now._replace(start=now.start - 1)
    assert stubborn.pid in ci_shard_tests.family(-1, {stubborn.pid: now})
    assert ci_shard_tests.family(-1, {stubborn.pid: earlier}) == {}
    ci_shard_tests.send(stubborn.pid, earlier.start, signal.SIGKILL)
    assert living(stubborn.pid) == [stubborn.pid] and stubborn.poll() is None
    ci_shard_tests.send(stubborn.pid, now.start, signal.SIGKILL)
    assert stubborn.wait(60) == -signal.SIGKILL


def test_stopping_never_reaches_this_process_its_parents_or_its_group(stubborn):
    table = ci_shard_tests.process_table()
    own = {pid: table[pid] for pid in (1, os.getppid(), os.getpid()) if pid in table}
    found = ci_shard_tests.family(os.getsid(0), {**own, stubborn.pid: table[stubborn.pid]})
    assert stubborn.pid in found and not own.keys() & found.keys()
    assert os.getpgrp() not in {process.group for process in found.values()}


@pytest.mark.parametrize("error", [PermissionError, ProcessLookupError, OSError])
def test_a_shard_that_cannot_stop_its_tests_still_ends_as_timed_out(tmp_path, monkeypatch, capsys, error):
    def refuse(*_):
        raise error

    started, popen = [], subprocess.Popen
    with monkeypatch.context() as patch:
        patch.setattr(ci_shard_tests.subprocess, "Popen", lambda *args, **options: started.append(popen(*args, **options)) or started[0])
        patch.setattr(ci_shard_tests.os, "killpg", refuse)
        patch.setattr(ci_shard_tests.signal, "pidfd_send_signal", refuse)
        patch.setattr(ci_shard_tests, "STOP_SECONDS", 0.1)
        patch.setattr(ci_shard_tests, "KILL_SECONDS", 0.1)
        patch.setenv("CI_SHARD_LIMIT_SECONDS", "1")
        patch.setattr(ci_shard_tests, "commands", lambda *_: [(["-c", "import signal; signal.pause()"], {}, False)])
        status = run_shard({"tests": [{}]}, "tests", 1)
    process, = started
    process.kill()
    process.wait()
    assert status == ci_shard_tests.TIMED_OUT
    assert f"could not be stopped: [{process.pid}]" in capsys.readouterr().out


def test_a_failed_report_never_hides_the_time_limit(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ci_shard_tests, "report_running", lambda *_: 1 / 0)
    code = "import signal; signal.pause()"
    status = ci_shard_tests.run_limited([sys.executable, "-c", code], {}, tmp_path, time.monotonic() + 1)
    assert status == ci_shard_tests.TIMED_OUT
    assert "Its tests are unknown: ZeroDivisionError" in capsys.readouterr().out


def test_a_run_that_ends_well_after_its_limit_is_still_not_green(tmp_path, capsys):
    # Whether or not it already handles SIGTERM when the limit comes, its own exit code never counts.
    code = "import signal, sys; signal.signal(signal.SIGTERM, lambda *_: sys.exit(0)); signal.pause()"
    for limit, message in ((1, "Still running: no test"), (0, "before all its tests had started")):
        status = ci_shard_tests.run_limited([sys.executable, "-c", code], {}, tmp_path, time.monotonic() + limit)
        assert status == ci_shard_tests.TIMED_OUT
        assert message in capsys.readouterr().out


def test_both_runs_of_a_shard_share_one_limit(monkeypatch):
    shard = {"full": ["tests/test_a.py"], "unit": ["tests/test_b.py"], "full_seconds": 1, "unit_seconds": 1, "postgres": False}
    monkeypatch.delenv("CI_FAILED_NODEIDS", raising=False)
    for codes in ([0, 0], [1, ci_shard_tests.TIMED_OUT], [ci_shard_tests.TIMED_OUT]):
        left, deadlines = list(codes), []
        monkeypatch.setattr(ci_shard_tests, "run_limited",
                            lambda arguments, env, cwd, deadline: deadlines.append(deadline) or left.pop(0))
        assert run_shard({"tests": [shard]}, "tests", 1) == codes[-1]
        assert left == [] and len(set(deadlines)) == 1


@pytest.mark.parametrize("text, expected", [(None, 1440), ("", 1440), ("200", 200), ("1", 1), ("1440", 1440), *(
    (bad, None) for bad in ("soon", "nan", "inf", "-inf", "-5", "0", "1e-320", "0.99", "1441", "1e999"))])
def test_a_shard_limit_that_makes_no_sense_falls_back_to_24_minutes(monkeypatch, capsys, text, expected):
    monkeypatch.delenv("CI_SHARD_LIMIT_SECONDS", raising=False)
    if text is not None:
        monkeypatch.setenv("CI_SHARD_LIMIT_SECONDS", text)
    assert ci_shard_tests.shard_limit() == (expected or 1440)
    assert ("::warning::" in capsys.readouterr().out) is (expected is None)


def test_the_shard_limit_leaves_the_job_time_to_end_by_itself():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
    for bucket in ("tests", "browser", "first"):
        # Five minutes to set up and to upload the records.
        assert ci_shard_tests.SHARD_LIMIT_SECONDS + ci_shard_tests.STOP_SECONDS <= (jobs[bucket]["timeout-minutes"] - 5) * 60


def test_a_failing_run_fails_the_shard():
    shard = {"full": ["tests/test_a.py"], "unit": ["tests/test_b.py"], "full_seconds": 1, "unit_seconds": 1,
             "postgres": False, "web": False}
    codes = iter([1, 0])
    assert run_shard({"tests": [shard]}, "tests", 1, call=lambda *args, **options: next(codes)) == 1


@pytest.mark.parametrize("bucket", ["tests", "browser"])
@pytest.mark.parametrize("number", [-1, 0, 1, 2])
def test_a_requested_shard_must_have_work(bucket, number, capsys):
    empty = {"full": [], "unit": []}
    valid = {"full": ["tests/test_a.py"], "unit": [], "full_seconds": 1, "postgres": False}
    for shards in ([], [empty] if number == 1 else [valid]):
        assert run_shard({bucket: shards}, bucket, number, call=lambda *args, **kwargs: pytest.fail("wrong shard")) != 0
        assert f"::error::{bucket} shard {number}" in capsys.readouterr().out


@pytest.mark.parametrize("codes,expected", [
    ([0, NO_TESTS_COLLECTED], 0), ([NO_TESTS_COLLECTED, 0], NO_TESTS_COLLECTED),
    ([1, NO_TESTS_COLLECTED], 1), ([0, 1], 1), ([ci_shard_tests.BENCHMARKS_ONLY, NO_TESTS_COLLECTED], NO_TESTS_COLLECTED),
])
def test_an_empty_unit_pass_cannot_pass_the_shard_by_itself(monkeypatch, codes, expected):
    monkeypatch.delenv("CI_FAILED_NODEIDS", raising=False)
    shard = {"full": ["test_a.py"], "unit": ["test_b.py"], "full_seconds": 1, "unit_seconds": 1, "postgres": False}
    assert run_shard({"tests": [shard]}, "tests", 1, call=lambda *args, **kwargs: codes.pop(0)) == expected
    assert not codes


@pytest.mark.parametrize("marker,parallel,expected", [
    ("cpu_budget", False, 0), ("wall_benchmark", True, 0), ("browser", False, NO_TESTS_COLLECTED),
])
def test_only_proven_benchmarks_may_leave_the_whole_shard_empty(tmp_path, monkeypatch, marker, parallel, expected):
    path = tmp_path / "test_filtered.py"
    path.write_text(f"import pytest\n@pytest.mark.{marker}\ndef test_example(): assert False\n", encoding="utf-8")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    for name in ("PYTEST_ADDOPTS", "PYTEST_XDIST_WORKER", "CI_HISTORY_DIR", "CI_FAILED_NODEIDS"):
        monkeypatch.delenv(name, raising=False)
    shard = {"full": [str(path)], "unit": [], "full_seconds": 60 if parallel else 1, "postgres": False}
    assert run_shard({"tests": [shard]}, "tests", 1) == expected


def test_run_shard_scopes_marker_audit_only_on_pr_shards_with_marker_test(monkeypatch):
    monkeypatch.setenv("ROTA_POSTGRES_MARKER_CHANGED_FILES", "stale.py")
    monkeypatch.delenv("CI_HISTORY_DIR", raising=False)
    marker_whole = {"full": ["tests/test_postgres_markers.py"], "unit": [], "full_seconds": 5, "unit_seconds": 0,
                    "postgres": False, "web": False}
    marker_split = {"full": ["tests/test_postgres_markers.py::test_postgres_fixture_dependencies_have_selectable_marker"],
                    "unit": [], "full_seconds": 5, "unit_seconds": 0, "postgres": False, "web": False}
    other_shard = {"full": ["tests/test_version.py"], "unit": [], "full_seconds": 1, "unit_seconds": 0,
                   "postgres": False, "web": False}

    seen = []
    capture = lambda arguments, env, cwd: seen.append(env.get("ROTA_POSTGRES_MARKER_CHANGED_FILES")) or 0

    # PR shard containing the marker test (whole or split) gets the changed file list.
    assert run_shard({"tests": [marker_whole, marker_split, other_shard],
                      "changed": ["apps/api/version.py", "tests/test_browser_foo.py"]},
                     "tests", 1, call=capture) == 0
    assert run_shard({"tests": [marker_whole, marker_split, other_shard],
                      "changed": ["apps/api/version.py"]},
                     "tests", 2, call=capture) == 0
    # PR shard without the marker test leaves it unset.
    assert run_shard({"tests": [marker_whole, marker_split, other_shard],
                      "changed": ["apps/api/version.py"]},
                     "tests", 3, call=capture) == 0
    # Full / main plan (no "changed") and empty PR diff leave it unset (fail closed to full audit).
    assert run_shard({"tests": [marker_whole]}, "tests", 1, call=capture) == 0
    assert run_shard({"tests": [marker_whole], "changed": []}, "tests", 1, call=capture) == 0

    assert seen == ["apps/api/version.py\ntests/test_browser_foo.py", "apps/api/version.py", None, None, None]


@pytest.mark.parametrize("parallel", [[], ["-n", "2"]])
def test_only_failed_tests_are_listed_once_for_the_red_main_guard(tmp_path, monkeypatch, parallel):
    (tmp_path / "test_mixed.py").write_text(
        "import pytest\n@pytest.mark.parametrize('value', ['a b', 'c::d'])\ndef test_fails(value): assert value == 'a b'\n"
        "def test_passes(): pass\n@pytest.mark.xfail\ndef test_expected(): assert False\n"
        "@pytest.fixture\ndef broken(): raise OSError\ndef test_setup(broken): pass\n", encoding="utf-8")
    failures = tmp_path / "failed-nodeids.txt"
    monkeypatch.setenv("CI_FAILED_NODEIDS", str(failures))
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.delenv("CI_HISTORY_DIR", raising=False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)

    def run(names):
        shard = {"full": names, "unit": [], "full_seconds": 1, "unit_seconds": 0, "postgres": False}
        options = ["--rootdir", str(tmp_path), "-p", "no:cacheprovider", *parallel]
        return run_shard({"tests": [shard]}, "tests", 1, call=lambda arguments, env, cwd: subprocess.call(
            [*arguments, *options], env=env, cwd=tmp_path, stdout=subprocess.DEVNULL))

    assert run(["test_mixed.py::test_passes", "test_mixed.py::test_expected"]) == 0
    assert not failures.exists()
    assert run(["test_mixed.py"]) == 1
    assert sorted(failures.read_text(encoding="utf-8").splitlines()) == [
        "test_mixed.py::test_fails[c::d]", "test_mixed.py::test_setup"]


@pytest.mark.parametrize("code,kept", [(1, "tests/test_a.py::test_x\n"), (2, ""), (3, "")])
def test_a_run_that_stopped_early_lists_no_failures(tmp_path, monkeypatch, code, kept):
    failures = tmp_path / "failed-nodeids.txt"
    monkeypatch.setenv("CI_FAILED_NODEIDS", str(failures))
    shard = {"full": ["tests/test_a.py"], "unit": [], "full_seconds": 1, "unit_seconds": 0, "postgres": False}

    def call(arguments, env, cwd):
        failures.write_text("tests/test_a.py::test_x\n", encoding="utf-8")
        return code

    assert run_shard({"tests": [shard]}, "tests", 1, call=call) == code
    assert failures.read_text(encoding="utf-8") == kept


def test_the_failure_list_is_off_unless_asked_for(tmp_path, monkeypatch):
    # Pull requests leave CI_FAILED_NODEIDS empty.
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.setenv("CI_FAILED_NODEIDS", "")
    monkeypatch.delenv("CI_HISTORY_DIR", raising=False)
    shard = {"full": ["tests/test_a.py"], "unit": [], "full_seconds": 1, "unit_seconds": 0, "postgres": False}
    assert run_shard({"tests": [shard]}, "tests", 1, call=lambda *args, **options: 2) == 2
    ci_shard_tests.pytest_runtest_logreport(SimpleNamespace(failed=True, nodeid="tests/test_a.py::test_x"))
    assert list(tmp_path.iterdir()) == []


def test_file_shards_collect_only_requested_modules_and_keep_parent_fixtures(tmp_path):
    package = tmp_path / "suite"
    package.mkdir()
    (package / "__init__.py").write_text(
        "def setup_module():\n    global ready\n    ready = True\n", encoding="utf-8")
    (package / "conftest.py").write_text(
        "import pytest\n"
        "@pytest.fixture(scope='package')\n"
        "def parent():\n    import suite\n    assert suite.ready\n    return 7\n"
        "def pytest_collect_file(file_path):\n"
        "    if file_path.name == 'test_sibling.py':\n"
        "        (file_path.parent / 'visited').touch()\n", encoding="utf-8")
    (package / "test_sibling.py").write_text("def test_sibling(parent): assert parent == 7\n", encoding="utf-8")
    (package / "test_many.py").write_text(
        "import pytest\n@pytest.mark.parametrize('n', range(4))\n"
        "def test_n(parent, n): assert parent == 7\n"
        "def test_other(parent): assert parent == 7\n", encoding="utf-8")
    (package / "test_second.py").write_text("def test_second(parent): assert parent == 7\n", encoding="utf-8")

    def run(*names):
        shard = {"full": list(names), "unit": [], "full_seconds": 1, "unit_seconds": 0, "postgres": False}
        (arguments, slices, _), = commands(shard, "tests")
        result = subprocess.run([sys.executable, *arguments, "-v", "-p", "no:cacheprovider"], cwd=tmp_path,
                                capture_output=True, text=True,
                                env={"PYTHONPATH": str(ROOT), "CI_TEST_SLICES": json.dumps(slices)})
        assert result.returncode == 0, result.stdout + result.stderr
        return Counter(line.split()[0] for line in result.stdout.splitlines() if " PASSED" in line)

    many, second = "suite/test_many.py", "suite/test_second.py"
    expected = Counter([*(f"{many}::test_n[{n}]" for n in range(4)), f"{many}::test_other", f"{second}::test_second"])
    assert run(many, second) == expected
    assert run(f"{many}::test_n@1/2", second) + run(f"{many}::test_n@2/2", f"{many}::test_other") == expected
    assert not (package / "visited").exists()
    assert run("suite") == expected + Counter(["suite/test_sibling.py::test_sibling"])
    assert (package / "visited").exists()


@pytest.mark.parametrize("problem", ["missing", "import", "assertion"])
def test_bad_shard_input_fails_even_beside_a_passing_file(tmp_path, problem):
    (tmp_path / "test_ok.py").write_text("def test_ok(): pass\n", encoding="utf-8")
    if problem != "missing":
        source = "raise ImportError('broken import')" if problem == "import" else "def test_broken(): assert False"
        (tmp_path / "test_bad.py").write_text(source, encoding="utf-8")
    result = subprocess.run([sys.executable, "-m", "pytest", "-p", "scripts.ci_shard_tests", "-p", "no:cacheprovider",
                             "test_ok.py", "test_bad.py"], cwd=tmp_path, capture_output=True, text=True,
                            env={"PYTHONPATH": str(ROOT)})
    assert result.returncode == {"missing": 4, "import": 2, "assertion": 1}[problem], result.stdout + result.stderr
    assert "test_bad.py" in result.stdout + result.stderr


def test_case_slices_run_every_case_once(tmp_path):
    (tmp_path / "test_many.py").write_text(
        "import pytest\n@pytest.mark.parametrize('n', range(7))\ndef test_n(n): pass\ndef test_other(): pass\n"
        "class TestGroup:\n    @pytest.mark.parametrize('n', range(3))\n    def test_a(self, n): pass\n"
        "    def test_b(self): pass\n", encoding="utf-8")
    # The history times a class under its own name, so a class is sliced across all its methods and cases.
    names = [f"test_many.py::{name}@{number}/3" for name in ("test_n", "TestGroup") for number in (1, 2, 3)]
    seen = Counter()
    for chosen in (names[:1] + names[3:4], [*names[1:3], *names[4:], "test_many.py::test_other"]):
        shard = {"full": chosen, "unit": [], "full_seconds": 1, "unit_seconds": 0, "postgres": False}
        (arguments, slices, _), = commands(shard, "tests")
        result = subprocess.run([sys.executable, *arguments, "-v", "--rootdir", str(tmp_path), "-p", "no:cacheprovider"],
                                cwd=tmp_path, capture_output=True, text=True,
                                env={"PYTHONPATH": str(ROOT), "CI_TEST_SLICES": json.dumps(slices)})
        assert result.returncode == 0, result.stdout + result.stderr
        seen.update(line.split()[0] for line in result.stdout.splitlines() if " PASSED" in line)
    assert seen == Counter([*(f"test_many.py::test_n[{n}]" for n in range(7)), "test_many.py::test_other",
                            *(f"test_many.py::TestGroup::test_a[{n}]" for n in range(3)),
                            "test_many.py::TestGroup::test_b"])


def test_recorded_run_updates_durations_and_file_use(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "records").mkdir()
    rows = [["time", "tests/test_a.py", "test_x", 1.5, "unit", False, True], ["time", "tests/test_a.py", "test_x", 2, "unit", False, True],
            ["time", "tests/test_a.py", "test_pg", 4, "postgres", False, True], ["use", "tests/test_a.py", "apps/api/new.py"]]
    (tmp_path / "records/1.jsonl").write_text("\n".join(map(json.dumps, rows)) + '\n["use", "tests/te', encoding="utf-8")
    old = {"files": {"tests/test_a.py": {"seconds": 99, "items": {"test_removed": 99}, "signature": "old"},
                     "tests/test_b.py": {"seconds": 3}, "tests/test_gone.py": {"seconds": 3}},
           "sources": {"apps/api/old.py": ["tests/test_a.py", "tests/test_b.py", "tests/test_gone.py"]}}
    merged = ci_test_history.merge(old, tmp_path / "records", lambda path: "new", lambda path: "gone" not in path)
    assert merged["files"] == {
        "tests/test_a.py": {"seconds": 7.5, "unit": 3.5, "items": {"test_x": 3.5, "test_pg": 4}, "cases": {"test_x": 2},
                            "signature": "new", "postgres": True, "web": False},
        "tests/test_b.py": {"seconds": 3}}
    assert merged["sources"] == {"apps/api/new.py": ["tests/test_a.py"], "apps/api/old.py": ["tests/test_b.py"]}


CACHE_FILES = ["apps/__pycache__/process_memory.cpython-313.pyc.139738167244720", "apps/api/__pycache__/db.cpython-313.pyc",
               "scripts/tool.pyc", "tests/.ruff_cache/0.1/entry"]


def test_bytecode_and_cache_files_are_never_recorded(tmp_path):
    recorder = ci_test_history.Recorder(tmp_path)
    recorder.enter("tests/test_a.py")
    for name in [*CACHE_FILES, "apps/api/cache.py", "tests/fixtures/data.json"]:
        recorder.audited("open", (str(ROOT / name), "rb", 0))
        recorder.use(str(ROOT / name))
    assert recorder.active
    rows = [json.loads(line) for path in tmp_path.glob("*.jsonl") for line in path.read_text(encoding="utf-8").splitlines()]
    assert rows == [["use", "tests/test_a.py", "apps/api/cache.py"], ["use", "tests/test_a.py", "tests/fixtures/data.json"]]


def test_merging_drops_cache_files_from_the_history_and_from_old_records(tmp_path):
    rows = [["time", "tests/test_a.py", "test_x", 1, "", False, True],
            *(["use", "tests/test_a.py", name] for name in [*CACHE_FILES, "apps/api/new.py"])]
    (tmp_path / "1.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    old = {"files": {"tests/test_b.py": {"seconds": 3}},
           "sources": dict.fromkeys([*CACHE_FILES, "apps/api/old.py"], ["tests/test_b.py"])}
    merged = ci_test_history.merge(old, tmp_path, lambda path: "new", lambda path: True)
    assert merged["sources"] == {"apps/api/new.py": ["tests/test_a.py"], "apps/api/old.py": ["tests/test_b.py"]}


def test_a_bundled_web_file_counts_as_its_source():
    bundle = "apps/web/dist/assets/" + "a" * 64 + "/"
    sources = {"app.js.br": "apps/web/src/app.ts", "dom.js": "apps/web/src/dom.ts",
               "autoschedule_live-0A1B2C3D.js.gz": "apps/web/src/autoschedule_live.ts",
               "app.css.br": "apps/web/public/assets/app.css", "chunk-0A1B2C3D.js": None}
    assert {name: ci_test_history.web_source(bundle + name) for name in sources} == sources


def test_one_slow_run_moves_an_unchanged_test_only_half_way(tmp_path):
    row = ["time", "tests/test_a.py", "test_x", 18, "", False, True]
    (tmp_path / "1.jsonl").write_text(json.dumps(row), encoding="utf-8")
    old = {"files": {"tests/test_a.py": {"seconds": 15, "items": {"test_x": 10, "test_y": 5}, "signature": "same"}}, "sources": {}}
    merged = lambda signature: ci_test_history.merge(old, tmp_path, lambda path: signature, lambda path: True)["files"]["tests/test_a.py"]
    assert merged("same")["items"] == {"test_x": 14, "test_y": 5} and merged("same")["seconds"] == 19
    # An edited test is a different test.
    assert merged("edited")["items"] == {"test_x": 18}


def merge_rows(tmp_path, rows, record=None, signature="same"):
    """The merged record of tests/test_a.py after one run with these (test, seconds, layer, failed) rows."""
    (tmp_path / "1.jsonl").write_text("\n".join(json.dumps(["time", "tests/test_a.py", *row, True]) for row in rows),
                                      encoding="utf-8")
    old = {"files": {"tests/test_a.py": record} if record else {}, "sources": {}}
    merged = ci_test_history.merge(old, tmp_path, lambda path: signature, lambda path: True)
    cache = tmp_path / "history.json"
    cache.write_text(json.dumps(merged), encoding="utf-8")
    assert ci_test_history.load(cache) == merged  # Planning reads the record back whole.
    return merged["files"]["tests/test_a.py"]


@pytest.mark.parametrize("signature", ["same", "edited"])
def test_a_failed_test_keeps_its_earlier_duration(tmp_path, signature):
    old = {"seconds": 15, "unit": 10, "items": {"test_x": 10, "test_y": 5}, "signature": "same", "web": False}
    # One failed case of a parametrised test is enough: the time of the others is not the test's time either.
    rows = [["test_x", 600, "unit", True], ["test_x", 1, "unit", False], ["test_y", 5, "", False]]
    merged = merge_rows(tmp_path, rows, old, signature)
    assert merged["items"] == {"test_x": 10, "test_y": 5} and (merged["seconds"], merged["unit"]) == (15, 10)
    assert merged["web"] is True  # The web build may have been missing.


def test_an_immediate_failure_keeps_prior_source_links(tmp_path):
    row = ["time", "tests/test_a.py", "test_x", 0, "unit", True, True]
    (tmp_path / "1.jsonl").write_text(json.dumps(row), encoding="utf-8")
    old = {"files": {"tests/test_a.py": {"seconds": 15, "items": {"test_x": 10}}},
           "sources": {"packages/domain/cp_sat.py": ["tests/test_a.py"]}}
    merged = ci_test_history.merge(old, tmp_path, lambda path: "new", lambda path: True)
    assert merged["sources"] == {"packages/domain/cp_sat.py": ["tests/test_a.py"]}


def test_a_failure_without_an_earlier_duration_never_makes_a_file_look_free(tmp_path):
    rows = [["test_x", 600, "unit", True]]
    new = merge_rows(tmp_path, rows)
    assert new["items"] == {} and new["seconds"] == 5 and "unit" not in new and new["web"] is True  # A typical file.
    known = merge_rows(tmp_path, rows, {"seconds": 30, "unit": 12})  # The seed lists no tests of a short file.
    assert known["items"] == {} and (known["seconds"], known["unit"]) == (30, 12)
    # The next run that passes measures the test in full.
    assert merge_rows(tmp_path, [["test_x", 9, "unit", False]], known)["seconds"] == 9
    planned = plan({"tests/test_a.py": "full"}, {"tests/test_a.py": new}, sources={"tests/test_a.py": "def test_x(): pass"})
    assert [shard["full"] for shard in planned["tests"]] == [["tests/test_a.py"]]


@pytest.mark.parametrize("measured, expected", [(100, 15), (20, 15), (12, 11), (4, 7)])
def test_one_run_raises_a_duration_by_half_at_most(tmp_path, measured, expected):
    old = {"seconds": 10, "items": {"test_x": 10}, "signature": "same"}
    assert merge_rows(tmp_path, [["test_x", measured, "", False]], old)["items"] == {"test_x": expected}


@pytest.mark.parametrize("before, after, runs", [(10, 20, 4), (10, 30, 5), (0.01, 5, 6)])
def test_a_test_that_became_slower_gets_its_new_duration_within_a_few_runs(tmp_path, before, after, runs):
    record = {"seconds": before, "items": {"test_x": before}, "signature": "same"}
    for _ in range(runs):
        record = merge_rows(tmp_path, [["test_x", after, "", False]], record)
    assert record["items"] == {"test_x": pytest.approx(after, rel=0.1)}


def test_a_new_test_records_its_full_duration(tmp_path):
    old = {"seconds": 1, "items": {"test_x": 1}, "signature": "same"}
    assert merge_rows(tmp_path, [["test_new", 300, "", False]], old)["items"] == {"test_x": 1, "test_new": 300}
    assert merge_rows(tmp_path, [["test_new", 300, "", False]])["seconds"] == 300


DAMAGED = ["bad", None, True, False, float("nan"), float("inf"), float("-inf"), -100, 10**400, [], {}]


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("damaged", DAMAGED, ids=lambda value: str(value)[:9])
def test_a_damaged_duration_is_ignored_and_the_earlier_one_kept(tmp_path, damaged, failed):
    old = {"seconds": 15, "unit": 10, "items": {"test_x": 10, "test_y": 5}, "signature": "same", "web": False}
    # The other rows of the same test are only part of its time, so they do not count either.
    rows = [["test_x", damaged, "unit", failed], ["test_x", 1, "unit", False], ["test_y", 7, "", False]]
    merged = merge_rows(tmp_path, rows, old)
    assert merged["items"] == {"test_x": 10, "test_y": 6} and (merged["seconds"], merged["unit"]) == (16, 10)
    assert merged["web"] is failed
    new = merge_rows(tmp_path, rows)
    assert new["items"] == {"test_y": 7} and new["seconds"] == 7 and "unit" not in new
    (tmp_path / "1.jsonl").rename(tmp_path / "tests-1-9.jsonl")
    assert "| tests | 1 | 1.00x |" in ci_test_history.skew_summary(tmp_path)


@pytest.mark.parametrize("damaged", DAMAGED, ids=lambda value: str(value)[:9])
def test_a_damaged_earlier_duration_never_spreads(tmp_path, damaged):
    rows = [["test_x", 4, "unit", False], ["test_y", 600, "", True]]
    old = {"seconds": 9, "unit": damaged, "items": {"test_x": damaged, "test_y": 5}, "signature": "same"}
    assert merge_rows(tmp_path, rows, old)["items"] == {"test_x": 4, "test_y": 5}
    # A file whose own time is damaged has no history, and neither has one that did not run.
    assert merge_rows(tmp_path, rows, {**old, "seconds": damaged})["items"] == {"test_x": 4}
    others = {"files": {"tests/test_b.py": {"seconds": damaged}, "tests/test_c.py": {"seconds": 3}}, "sources": {}}
    merged = ci_test_history.merge(others, tmp_path, lambda path: "same", lambda path: True)
    assert sorted(merged["files"]) == ["tests/test_a.py", "tests/test_c.py"]


def test_a_very_short_test_never_becomes_free(tmp_path):
    record = {"seconds": 0.001, "unit": 0.001, "items": {"test_x": 0.001}, "signature": "same"}
    for _ in range(5):
        record = merge_rows(tmp_path, [["test_x", 0.002, "unit", False]], record)
        assert record["items"] == {"test_x": 0.01} and (record["seconds"], record["unit"]) == (0.01, 0.01)
    assert merge_rows(tmp_path, [["test_x", 0, "", False]])["items"] == {"test_x": 0}


def test_the_summary_still_names_a_test_stopped_by_its_time_limit(tmp_path):
    limit = TEST_TIMEOUT_SECONDS["tests"]
    for shard, name, seconds, failed in ((1, "test_hangs", limit, True), (2, "test_x", 60, False), (3, "test_y", 60, False)):
        row = ["time", "tests/test_a.py", name, seconds, "", failed, True]
        (tmp_path / f"tests-{shard}-9.jsonl").write_text(json.dumps(row), encoding="utf-8")
    merged = ci_test_history.merge({"files": {}, "sources": {}}, tmp_path, lambda path: "new", lambda path: True)
    assert "test_hangs" not in merged["files"]["tests/test_a.py"]["items"]
    summary = ci_test_history.skew_summary(tmp_path)
    assert f"straggler tests-1, {limit}s" in summary and f"`tests/test_a.py::test_hangs`, {limit}s" in summary


def test_the_committed_seed_has_no_damaged_records(capsys):
    seed = json.loads(ci_test_history.SEED.read_text(encoding="utf-8"))
    assert ci_test_history.load(ci_test_history.SEED)["files"] == seed["files"]
    assert capsys.readouterr().err == ""


def test_a_damaged_history_cache_falls_back_to_the_seed(tmp_path):
    damaged = tmp_path / "history.json"
    damaged.write_text("{", encoding="utf-8")
    assert ci_test_history.load(ci_test_history.SEED, damaged) == ci_test_history.load(ci_test_history.SEED)


def test_damaged_entries_are_dropped_and_the_seed_record_kept(tmp_path):
    seed = ci_test_history.load(ci_test_history.SEED)
    path = "tests/test_about.py"
    cache = tmp_path / "history.json"
    cache.write_text(json.dumps({"files": {
        path: {"seconds": "slow"}, "tests/test_list.py": [], "tests/test_nan.py": {"seconds": float("inf")},
        "tests/test_flag.py": {"seconds": True},
        "tests/test_good.py": {"seconds": 2, "unit": -1, "web": "yes", "signature": 3, "items": {"a": 1, "b": "x"},
                               "cases": {"a": 2, "b": 1.5}}},
        "sources": {"apps/api/main.py": ["tests/test_good.py", 7], "apps/api/bad.py": "tests/test_good.py"}}),
        encoding="utf-8")
    history = ci_test_history.load(ci_test_history.SEED, cache)
    assert history["files"][path] == seed["files"][path]
    assert not {"tests/test_list.py", "tests/test_nan.py", "tests/test_flag.py"} & history["files"].keys()
    assert history["files"]["tests/test_good.py"] == {"seconds": 2, "items": {"a": 1}, "cases": {"a": 2}}
    assert history["sources"] == {"apps/api/main.py": ["tests/test_good.py"]}


def warnings(capsys):
    return capsys.readouterr().err.count("Test history recording is off")


def test_recording_turns_itself_off_when_it_cannot_write(tmp_path, capsys):
    blocked = tmp_path / "file"
    blocked.write_text("", encoding="utf-8")
    recorder = ci_test_history.Recorder(blocked / "records")
    recorder.write("time", "tests/test_a.py", "test_x", 1, "", False, True)
    recorder.enter("tests/test_a.py")
    assert not recorder.active and warnings(capsys) == 1

    def full_disk(*args):
        raise OSError(28, "No space left on device")

    recorder = ci_test_history.Recorder(tmp_path / "records")
    recorder.write_bytes = full_disk
    for _ in range(3):
        recorder.write("time", "tests/test_a.py", "test_x", 1, "", False, True)
    assert not recorder.active and warnings(capsys) == 1


def test_recording_turns_itself_off_when_a_path_cannot_be_resolved(tmp_path, capsys):
    recorder = ci_test_history.Recorder(tmp_path)

    def removed_directory(path):
        raise FileNotFoundError(2, "The working directory was removed")

    recorder.absolute = removed_directory
    recorder.test = "tests/test_a.py"
    recorder.audited("open", ("relative.txt", "r", 0))
    recorder.called(SimpleNamespace(co_flags=None, co_filename="x"), 0)
    assert not recorder.active and recorder.test is None and warnings(capsys) == 1


def test_recording_turns_itself_off_when_monitoring_is_busy(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys.monitoring, "get_tool", lambda tool: "another tool")
    recorder = ci_test_history.Recorder(tmp_path)
    recorder.start()
    recorder.enter("tests/test_a.py")
    assert not recorder.active and recorder.tool is None and warnings(capsys) == 1
