"""The speed and scale lane runs each of its tests exactly once and shows failures, slowdowns and lost history."""
from collections import Counter
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml

from scripts import ci_quality
from scripts.ci_quality import JOBS, MARKER, SHARDS, assign, choose_lane, compare, extend, is_green, render

ROOT = Path(__file__).resolve().parents[1]
TESTS = [f"tests/test_{name}.py::test_{number}" for name in "abcdefghijkl" for number in range(3)]
STRESS = "tests/test_big.py::test_scale[stress]"
FINISHED = dict.fromkeys([*range(1, SHARDS + 1), *JOBS], 0)
MACHINE = {"processor": "Synthetic CPU", "processors": 4, "alone_seconds": 0.26, "together_seconds": 0.5}
measure_this_machine = ci_quality.machine_speed.measure


@pytest.fixture(autouse=True)
def synthetic_machine(monkeypatch):
    monkeypatch.setattr(ci_quality.machine_speed, "measure", lambda: MACHINE)


def row(seconds=1.0, outcome="passed", **properties):
    return {"outcome": outcome, "seconds": seconds, "properties": properties, "message": ""}


def past(number, lane, **tests):
    return {"run": str(number), "lane": lane, "at": f"2026-01-{number:02}", "tests": tests}


def found(results, runs=(), lane="daily", planned=None, statuses=FINISHED, problem=None):
    return compare(set(results if planned is None else planned), results, statuses,
                   {"lane": lane, "runs": list(runs), "problem": problem})


@pytest.mark.parametrize("runs", [[], [past(1, "daily", **{test: row(number + 1) for number, test in enumerate(TESTS)})]])
def test_every_test_is_in_exactly_one_shard_beside_the_rest_of_its_file(runs):
    shards = assign(TESTS, runs)
    assert shards.keys() == set(TESTS) and set(shards.values()) == set(range(1, SHARDS + 1))
    assert all(len({shards[test] for test in TESTS if test.startswith(path)}) == 1
               for path in {test.partition("::")[0] for test in TESTS})
    assert assign(list(reversed(TESTS)), runs) == shards


def test_recorded_durations_balance_the_shards():
    long, *rest = TESTS[::3]
    shards = assign([long, *rest], [past(1, "weekly", **{long: row(100)}, **dict.fromkeys(rest, row(1)))])
    assert Counter(shards.values())[shards[long]] == 1


@pytest.mark.parametrize("starts,weekly", [
    ([f"{day:02}T03:23" for day in range(20, 28)], ["20", "27"]),
    ([f"{day:02}T21:50" for day in range(20, 28)], ["20", "27"]),
    # Sunday's run starts after midnight, on Monday, and so does Monday's own.
    (["19T03:23", "21T00:40", "21T09:00", "22T03:23", "27T23:59", "28T03:23"], ["21", "27"]),
    # Saturday's run starts on Sunday, just before Sunday's own.
    (["20T00:10", "20T09:49", "21T03:23", "26T23:59", "27T00:01"], ["20", "27"]),
    # GitHub drops Sunday's run.
    (["19T03:23", "22T03:23", "23T03:23", "29T03:23"], ["22", "29"]),
])
def test_each_week_has_one_weekly_run_however_late_runs_start(starts, weekly):
    runs = [{"lane": "weekly", "at": "2026-12-13T09:00:00+00:00"}]
    for start in starts:
        now = datetime.fromisoformat(f"2026-12-{start}:00+00:00")
        runs.append({"lane": choose_lane("", now, runs), "at": now.isoformat()})
    assert [run["at"][8:10] for run in runs[1:] if run["lane"] == "weekly"] == weekly


def test_a_request_and_an_unreadable_history_choose_the_lane():
    sunday, monday = datetime(2026, 12, 20, tzinfo=UTC), datetime(2026, 12, 21, tzinfo=UTC)
    assert choose_lane("daily", sunday, []) == "daily" and choose_lane("weekly", monday, [
        {"lane": "weekly", "at": sunday.isoformat()}]) == "weekly"
    assert [choose_lane("", day, [], readable=False) for day in (sunday, monday)] == ["weekly", "daily"]


@pytest.mark.parametrize("name,weekly", [
    ("test_scale_department[stress]", True), ("test_scale_department[xl-7]", True), ("test_scale[pg-stress]", True),
    ("test_largest_size_seeds_within_the_default_rate_limit", True), ("test_scale_department[department]", False),
    ("test_scale_department[medium]", False), ("test_xlsx_export", False), ("test_medium_shape[multi-site-7]", False)])
def test_weekly_tests_are_known_by_name(name, weekly):
    assert bool(ci_quality.WEEKLY_ONLY.search(f"tests/test_any.py::{name}")) == weekly


def outer_environment():
    """This process's environment without its own xdist worker and CI run, which the pytest runs started here do not belong to."""
    return {key: value for key, value in os.environ.items() if not key.startswith(("PYTEST_XDIST", "GITHUB_RUN_ID"))}


SAMPLE = '''
import time
import pytest

def test_left_to_other_jobs(): raise AssertionError

@pytest.mark.browser
@pytest.mark.cpu_budget
def test_page(): pass

@pytest.mark.cpu_budget
@pytest.mark.parametrize("size", ["department", "stress"])
def test_scale(size, record_property):
    record_property("solve_seconds", 2.5)

@pytest.mark.wall_benchmark
def test_slow(): assert 3 < 2, "3 s is over the 2 s limit" + " and more" * 100

@pytest.fixture
def broken(): raise RuntimeError("no database")

@pytest.mark.wall_benchmark
def test_setup(broken): pass

@pytest.mark.wall_benchmark
def test_skipped(): pytest.skip("no tool")
'''


@pytest.mark.parametrize("lane", ["daily", "weekly"])
def test_the_plugin_records_every_result_of_the_lane_once(tmp_path, lane):
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers =\n  browser\n  cpu_budget\n  wall_benchmark\n", encoding="utf-8")
    (tmp_path / "test_one.py").write_text(SAMPLE, encoding="utf-8")
    (tmp_path / "test_two.py").write_text(SAMPLE, encoding="utf-8")
    (tmp_path / "test_unreadable.py").write_text("import no_such_module\n", encoding="utf-8")
    (tmp_path / "plan.json").write_text(json.dumps({"lane": lane, "runs": [], "problem": None}), encoding="utf-8")
    running = [subprocess.Popen(
        [sys.executable, "-m", "pytest", str(tmp_path), "-p", "scripts.ci_quality", "-p", "no:cacheprovider",
         "--continue-on-collection-errors"], cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        env={**outer_environment(), "PYTHONPATH": str(ROOT), "SHARD": str(shard), "QUALITY_PLAN": str(tmp_path / "plan.json"),
             "QUALITY_RECORDS": str(tmp_path / "records")}) for shard in (1, 2)]
    for process in running:
        output, _ = process.communicate(timeout=120)
        assert process.returncode == 1, output
    lines = [json.loads(line) for path in sorted((tmp_path / "records").iterdir())
             for line in path.read_text(encoding="utf-8").splitlines()]
    cases = ["test_scale[department]", *(["test_scale[stress]"] if lane == "weekly" else []),
             "test_slow", "test_setup", "test_skipped", "test_page"]
    ran = [line["test"] for line in lines if "test" in line and "::" in line["test"]]
    assert sorted(ran) == sorted(f"{name}::{case}" for name in ("test_one.py", "test_two.py") for case in cases)
    assert ran[len(cases) - 1].endswith("test_page")  # Browser tests run last.
    planned, results, statuses = ci_quality.read_records(tmp_path / "records")
    assert planned == set(ran) and statuses == {1: 1, 2: 1}
    outcomes = {case: results[f"test_one.py::{case}"]["outcome"] for case in cases}
    assert outcomes == {**dict.fromkeys(cases, "passed"), "test_slow": "failed", "test_setup": "error",
                        "test_skipped": "skipped"}
    assert results["test_one.py::test_scale[department]"]["properties"] == {"solve_seconds": 2.5}
    message = results["test_one.py::test_slow"]["message"]
    assert "3 s is over the 2 s limit" in message and message.endswith("assert 3 < 2") and len(message) < 420
    assert results["test_unreadable.py"]["outcome"] == "error"


def test_medians_come_from_recent_passes_of_the_same_lane():
    runs = [past(1, "daily", a=row(2)), past(2, "daily", a=row(4)), past(3, "daily", a=row(90, "failed")),
            past(4, "daily", a=row(3)), past(5, "weekly", a=row(50))]
    assert ci_quality.lane_medians(runs, "daily") == {"a": {"duration": (3, 3)}}
    assert ci_quality.lane_medians(runs, "weekly") == {"a": {"duration": (50, 1)}}
    many = [past(1, "daily", a=row(100))] * 20 + [past(2, "daily", a=row(1))] * ci_quality.RECENT_RUNS
    assert ci_quality.lane_medians(many, "daily")["a"]["duration"] == (1, ci_quality.RECENT_RUNS)


def test_slower_tests_and_recorded_times_are_shown_without_failing_the_lane():
    runs = [past(1, "daily", a=row(2, cpu_seconds=1, rows=5, load_ms=1000), b=row(2), c=row(0.1)),
            past(2, "weekly", b=row(1))]
    result = found({"a": row(2.2, cpu_seconds=1.8, rows=500, load_ms=2000), "b": row(3.5), "c": row(0.4)}, runs)
    assert {(test, name) for test, name, *_ in result["slower"]} == {("a", "cpu_seconds"), ("a", "load_ms"), ("b", "duration")}
    assert ("a", "load_ms", 2, 1, 1) in result["slower"]
    assert is_green(result)


@pytest.mark.parametrize("change", [
    {"results": {"a": row(outcome="failed")}}, {"results": {"a": row(outcome="error")}}, {"planned": ["a", "b"]},
    {"planned": []}, {"statuses": {1: 0}}, {"statuses": {**FINISHED, 3: 2}},
    {"statuses": {key: 0 for key in FINISHED if key != "webkit"}}, {"statuses": {**FINISHED, "screens": 2}}, {"problem": "unreadable"}])
def test_a_failure_a_missing_result_or_a_fault_needs_attention(change):
    assert is_green(found({"a": row()}))
    assert not is_green(found(**{"results": {"a": row()}, **change}))


def test_a_green_daily_run_does_not_clear_a_weekly_failure():
    runs = [past(1, "weekly", a=row(outcome="failed"), **{STRESS: row(outcome="failed")}), past(2, "daily", a=row())]
    assert found({"a": row()}, runs)["carried"].keys() == {STRESS}
    assert is_green(found({"a": row(), STRESS: row()}, runs, lane="weekly"))
    assert is_green(found({"a": row()}, [*runs, past(3, "weekly", **{STRESS: row()})]))


def test_a_weekly_job_is_expected_and_carried_only_from_the_weekly_lane():
    daily = {key: 0 for key in FINISHED if JOBS.get(key) != "weekly"}
    assert is_green(found({"a": row()}, statuses=daily))
    assert "Job load-soak did not finish." in found({"a": row()}, statuses=daily, lane="weekly")["problems"]
    failed = {"random-data: tests/test_x.py::test_y": row(outcome="failed"), "load-ramp": row(outcome="failed"),
              "webkit: tests/z.py::test_z": row(outcome="failed")}
    assert found({"a": row()}, [past(1, "weekly", **failed)])["carried"].keys() == {
        "random-data: tests/test_x.py::test_y", "load-ramp"}


def test_load_numbers_that_rise_between_weeks_are_shown():
    name = "home: /api/home p95_ms"
    runs = [past(1, "weekly", **{"load-ramp": row(600, **{name: 200, "api_memory_mb_peak": 300, "database_connections_peak": 4})})]
    result = found({"load-ramp": row(600, **{name: 350, "api_memory_mb_peak": 500, "database_connections_peak": 9})}, runs, "weekly")
    assert {measure for _, measure, *_ in result["slower"]} == {name, "api_memory_mb_peak"} and is_green(result)
    # A server fault makes a load run red but leaves its numbers whole, so they still show a slowdown.
    red = lambda milliseconds: {"load-ramp": row(600, "failed", **{name: milliseconds})}
    assert [measure for _, measure, *_ in found(red(350), [past(1, "weekly", **red(200))], "weekly")["slower"]] == [name]
    assert not found({"load-ramp": row(5, "failed")}, [past(1, "weekly", **{"load-ramp": row(1, "failed")})], "weekly")["slower"]


def test_the_summary_lists_failed_slower_and_missing_tests_as_inert_text():
    results = {"a": {**row(9, "failed"), "message": "9 > 5 | @someone `now`"}, "b": row(8, people=150)}
    result = found(results, [past(1, "daily", a=row(4), b=row(2), old=row())], planned=["a", "b", "lost"])
    brief, full = render("daily", "https://example.test/run", results, result)
    assert "| `a` | failed | 9.0 | 4.0 | `9 > 5 \\| @someone 'now'` |" in brief
    assert "| `b` | `duration` | 8.00 | 2.00 | 1 |" in brief
    assert "planned but without a result" in brief and "| `lost` |" in brief and "| `old` |" in brief
    assert "needs attention" in brief and '{"people": 150}' in full and '{"people": 150}' not in brief


def test_known_breaches_are_listed_apart_and_still_fail():
    scale = "tests/test_backend_scale.py::test_department_interactive_paths_time"
    failing = lambda *over, outcome="failed", message="": {**row(9, outcome, over_limit=list(over)), "message": message, "on": 3}
    results = {f"{scale}[h]": failing("preview", "add"), f"{scale}[pg]": failing("preview", "copy", message="copy is new"),
               "tests/test_new.py::test_slow": failing("read"), "load-ramp": failing("save time"),
               "tests/test_replace_ranking.py::test_a_50_issue_replace_ranking_time": {**row(9, "failed"), "message": "wrong order"}}
    result = found(results, lane="weekly")
    machines = {"3": {**MACHINE, "alone_seconds": 0.32}}
    brief, _ = render("weekly", RUN["url"], results, result, machines)
    new, known = brief.split("### New failures")[1].split("### Known failures")
    # Another breach in a known test, and any fault that is not a breach, are new.
    assert not is_green(result) and "**New: 3. Known, with an open issue: 2.**" in brief
    assert all(name in new for name in ("copy is new", "test_new.py", "wrong order")) and f"{scale}[h]" not in new
    assert f"{scale}[h]" in known and "slow machine (0.32 s) | #4189 |" in known and "`load-ramp`" in known and "#110" in known
    assert not is_green(found({f"{scale}[h]": failing("preview")}))
    # A known weekly breach stays known in the daily report, and counts there too.
    carried = found({"a": row()}, [past(1, "weekly", **{"load-ramp": failing("save time")})])
    brief, _ = render("daily", RUN["url"], {"a": row()}, carried)
    assert not is_green(carried) and "**New: 0. Known, with an open issue: 1.**" in brief and "Still failing since" not in brief


def test_a_known_breach_that_gets_slower_is_still_shown():
    failed = lambda seconds: {"a": row(9, "failed", over_limit=["read"], read_seconds=seconds)}
    assert [name for _, name, *_ in found(failed(4), [past(1, "daily", **failed(2))])["slower"]] == ["read_seconds"]


def test_known_breaches_name_tests_and_limits_that_exist():
    for test, limits in ci_quality.KNOWN.items():
        assert all(isinstance(issue, int) for issue in limits.values())
        if test not in JOBS:
            path, name = test.split("::")
            source = (ROOT / path).read_text(encoding="utf-8")
            assert f"def {name}(" in source and all(re.search(rf"\b{limit}\b", source) for limit in limits), test


def test_the_speed_of_each_machine_is_recorded_and_kept(tmp_path, monkeypatch):
    for name, value in {"QUALITY_RECORDS": str(tmp_path / "records"), "SHARD": "3", "GITHUB_RUN_ID": "1"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("QUALITY_JOB", raising=False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    ci_quality.pytest_configure()
    ci_quality.write(test="a", on=3, outcome="passed", seconds=1, properties={}, message="")
    assert ci_quality.read_machines(tmp_path / "records") == {"3": MACHINE}
    assert ci_quality.read_records(tmp_path / "records")[1].keys() == {"a"}
    (tmp_path / "plan.json").write_text(json.dumps({"lane": "daily", "at": "2026-12-22T04:00:00+00:00", "runs": [], "problem": None}), encoding="utf-8")
    ci_quality.report(tmp_path / "plan.json", tmp_path / "records", tmp_path / "saved", RUN)
    assert json.loads((tmp_path / "saved/history.json").read_text(encoding="utf-8"))["runs"][0]["machines"] == {"3": MACHINE}
    summary = (tmp_path / "saved/summary.md").read_text(encoding="utf-8")
    assert "| `3` | `Synthetic CPU` | 0.26 | 0.5 |" in summary and "provisional" in summary


def test_the_machine_is_measured_in_a_process_of_its_own():
    measured = measure_this_machine()
    assert {name: type(value) for name, value in measured.items()} == {
        "processor": str, "processors": int, "alone_seconds": float, "together_seconds": float}
    assert measured["processors"] == os.cpu_count()


def test_history_keeps_each_lane_and_replaces_an_earlier_attempt():
    runs = [past(number, "daily") for number in range(1, ci_quality.KEPT_RUNS + 1)] + [past(50, "weekly")]
    longer = extend(runs, past(99, "daily", a=row()))
    assert [run["run"] for run in longer if run["lane"] == "weekly"] == ["50"]
    assert len(longer) == ci_quality.KEPT_RUNS + 1 and "1" not in {run["run"] for run in longer}
    again = extend(longer, past(99, "daily", b=row()))
    assert [run["tests"].keys() for run in again if run["run"] == "99"] == [{"b"}] and len(again) == len(longer)


def artifact(run, branch="main", repository=1, expired=False):
    return {"expired": expired, "created_at": f"2026-01-{run:02}", "workflow_run": {
        "id": run, "head_branch": branch, "head_repository_id": repository, "repository_id": 1}}


def test_history_comes_from_the_newest_run_of_this_branch_and_repository():
    downloaded, kept, asked = [], [past(20, "weekly", a=row())], []
    runs = {"8": ("push", ".github/workflows/ci.yml"), "9": ("schedule", ".github/workflows/other.yml"),
            "3": ("schedule", ".github/workflows/ci.yml"), "2": ("workflow_dispatch", ".github/workflows/ci.yml")}
    kept[0]["at"] = "2026-12-20T09:00:00+00:00"

    def call(*arguments):
        if arguments[0] == "api" and "/actions/runs/" in arguments[1]:
            asked.append(arguments[1].rpartition("/")[2])
            event, path = runs[asked[-1]]
            return json.dumps({"event": event, "path": path})
        if arguments[0] == "api":
            return json.dumps({"artifacts": [artifact(2), artifact(3), artifact(8), artifact(9), artifact(4, expired=True), artifact(5, "topic"),
                                             artifact(6, repository=2)]})
        downloaded.append(arguments[2])
        Path(arguments[-1], "history.json").write_text(json.dumps({"runs": kept}), encoding="utf-8")

    today = datetime(2026, 12, 22, tzinfo=UTC)
    planned = ci_quality.plan("", "example/synthetic", "main", today, call)
    assert planned == {"lane": "daily", "at": today.isoformat(), "runs": kept, "problem": None} and downloaded == ["3"]
    assert asked == ["9", "8", "3"]  # Newest first, and only this workflow's scheduled or requested runs count.
    empty = ci_quality.plan("", "example/synthetic", "new", today, call)
    assert empty == {"lane": "weekly", "at": today.isoformat(), "runs": [], "problem": None}


RUN = {"run": "7", "url": "https://example.test/run", "sha": "0" * 40}


def test_unreadable_history_is_shown_and_never_overwritten(tmp_path, capsys):
    def call(*arguments):
        raise OSError("no route")

    planned = ci_quality.plan("", "example/synthetic", "main", datetime(2026, 12, 22, tzinfo=UTC), call)
    assert "::error::The history could not be read" in capsys.readouterr().out
    records, output = tmp_path / "records", tmp_path / "output"
    records.mkdir()
    rows = [{"planned": ["a"]}, {"test": "a", **row(log="x" * 5000)}, *({"shard": n, "status": 0} for n in FINISHED)]
    (records / "tests-1.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    (tmp_path / "plan.json").write_text(json.dumps(planned), encoding="utf-8")
    assert not ci_quality.report(tmp_path / "plan.json", records, output, RUN)
    assert "The history could not be read" in (output / "summary.md").read_text(encoding="utf-8")
    assert not (output / "history.json").exists()
    assert not ci_quality.report(tmp_path / "missing.json", records, output, RUN)
    (tmp_path / "plan.json").write_text(json.dumps({**planned, "problem": None}), encoding="utf-8")
    assert ci_quality.report(tmp_path / "plan.json", records, output, RUN)
    saved, = json.loads((output / "history.json").read_text(encoding="utf-8"))["runs"]
    assert saved["lane"] == "daily" and saved["at"] == planned["at"] and saved["sha"] == RUN["sha"]
    assert saved["tests"]["a"]["properties"] == {"log": "(too long to keep)"}


class Issues:
    """The part of GitHub's issue API that the alert uses."""

    def __init__(self, *issues):
        self.issues, self.writes = list(issues), []

    def __call__(self, *arguments, body=None):
        if "--jq" in arguments:
            assert "creator=github-actions%5Bbot%5D" in arguments[-1]
            return "\n".join(map(json.dumps, self.issues))
        method, path = arguments[2:4]
        self.writes.append(method)
        if method == "POST":
            self.issues.append({"number": 90, "state": "open", "pull_request": None, **body})
        else:
            next(issue for issue in self.issues if path.endswith(f"/{issue['number']}")).update(body)


def test_one_issue_is_opened_updated_closed_and_reopened(tmp_path):
    other = {"number": 95, "state": "open", "body": "Another alert", "pull_request": None}
    issues = Issues(dict(other))

    def run(green, body="report", saved=True):
        (tmp_path / "alert.json").write_text(json.dumps({"green": green, "body": body}), encoding="utf-8")
        return ci_quality.alert("example/synthetic", tmp_path, RUN["url"], saved, issues)

    assert run(True) == "nothing to close" and not issues.writes
    assert run(False, "first") == "opened"
    assert run(False, "second") == "updated #90" and issues.issues[-1]["body"] == f"{MARKER}\nsecond"
    assert run(True) == "closed #90" and issues.issues[-1]["state"] == "closed"
    assert run(True) == "nothing to close"
    assert run(True, saved=False) == "updated #90"
    assert issues.issues[-1]["state"] == "open" and "history was not saved" in issues.issues[-1]["body"]
    (tmp_path / "alert.json").unlink()
    assert ci_quality.alert("example/synthetic", tmp_path, RUN["url"], True, issues) == "updated #90"
    assert "could not build its report" in issues.issues[-1]["body"]
    assert issues.issues[0] == other and issues.writes == ["POST", *["PATCH"] * 4]


GENERATED = '''
from hypothesis import given, settings, strategies as st

@settings(database=None, print_blob=True)
@given(st.integers())
def test_small(number): assert number < 1000

def test_fine(): pass

def test_in_the_other_half(): pass
'''


@pytest.mark.parametrize("workers", [(), ("-n", "2")])
def test_a_job_records_all_its_tests_once_and_a_generated_failure_can_be_replayed(tmp_path, workers):
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "test_generated.py").write_text(GENERATED, encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path), "-p", "scripts.ci_quality", "-p", "no:cacheprovider", *workers,
         "-k", "not other_half"],  # Two jobs can share a file, so what a job leaves out is not missing from its records.
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
        env={**outer_environment(), "PYTHONPATH": str(ROOT), "QUALITY_JOB": "random-data", "SHARD": "",
             "QUALITY_RECORDS": str(tmp_path / "records")})
    assert done.returncode == 1, done.stdout + done.stderr
    planned, results, statuses = ci_quality.read_records(tmp_path / "records")
    failed, passed = (f"random-data: test_generated.py::{name}" for name in ("test_small", "test_fine"))
    assert planned == results.keys() == {failed, passed} and statuses == {"random-data": 1}
    assert results[passed]["outcome"] == "passed" and "replay" not in results[passed]
    assert results[failed]["replay"].startswith("Failing test case: test_small(\n    number=1000,") and "@reproduce_failure(" in results[failed]["replay"]
    brief, _ = render("weekly", RUN["url"], results, found(results, lane="weekly"))
    assert "### Replay" in brief and "@reproduce_failure(" in brief


def test_a_tool_leaves_a_record_whether_it_passes_fails_or_breaks(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "step.md"))
    step = {"pages_per_second": 3.1, "stored_per_second": 0.4, "too_busy": 3, "home_p95_ms": None, "p95_ms": 9000.04}
    report = {"requests": 10, "requests_per_second": 2.5, "failures": {}, "server": {"api_memory_mb": {"peak": 300.5}},
              "endpoints": {"home: /api/home": {"p95_ms": 41.26, "error_rate": 0.0}},
              "spells": [{**step, "spell": "busy"}], "breaking_point": {"steps": [{**step, "writers": 2}]}, "saturation": None}
    for name, status, failures in (("passes", 0, {}), ("fails", 1, {"rota: 1 acknowledged duties are missing": 2}), ("breaks", 0, None)):
        output = tmp_path / name
        output.mkdir()
        if failures is not None:
            (output / "ramp.json").write_text(json.dumps({**report, "failures": failures}), encoding="utf-8")
            (output / "ramp.md").write_text("### Load test\n", encoding="utf-8")
        monkeypatch.setenv("QUALITY_JOB", "load-ramp")
        monkeypatch.setenv("QUALITY_RECORDS", str(output / "records"))
        ran = []
        monkeypatch.setattr(ci_quality.subprocess, "run", lambda command: ran.append(command) or type("Done", (), {"returncode": status}))
        assert bool(ci_quality.run_tool(output, datetime(2026, 12, 22, tzinfo=UTC))) == (name != "passes")
        assert ran[0][1:] == ["-m", "scripts.performance_load_self", "--profile", "ramp", "--out", str(output)]
        planned, results, statuses = ci_quality.read_records(output / "records")
        assert planned == {"load-ramp"} and statuses == {"load-ramp": int(name != "passes")}
        assert results["load-ramp"]["outcome"] == ("passed" if name == "passes" else "failed")
        if name == "passes":
            assert results["load-ramp"]["properties"] == {"requests": 10, "requests_per_second": 2.5,
                "home: /api/home p95_ms": 41.3, "home: /api/home error_rate": 0.0, "api_memory_mb_peak": 300.5,
                **{f"{part}: {name}": value for part in ("normal day, busy", "breaking point, 2 planners") for name, value in (
                    ("pages_per_second", 3.1), ("stored_per_second", 0.4), ("too_busy", 3), ("save p95_ms", 9000.0))}}
        if name == "fails":
            assert results["load-ramp"]["message"] == "rota: 1 acknowledged duties are missing (x2)"
    assert (tmp_path / "step.md").read_text(encoding="utf-8") == "### Load test\n" * 2


def test_screens_compare_with_the_last_run_that_passed_so_a_new_fault_stays_red(monkeypatch):
    asked, present = [], {"good", "old", "fixed"}

    def git(command, **_):
        asked.extend(command)
        known = command[-1].removesuffix("^{commit}") in present
        return type("Done", (), {"stdout": "main\n", "returncode": 0 if known else 1})

    monkeypatch.setattr(ci_quality.subprocess, "run", git)
    now = datetime(2026, 12, 22, 4, tzinfo=UTC)
    at = lambda day, outcome, sha: {"at": f"2026-12-{day}T04:00:00+00:00", "sha": sha, "tests": {"screens": row(outcome=outcome)}}
    assert ci_quality.screens_base([at(19, "passed", "good"), at(20, "failed", "bad"), at(21, "failed", "worse")], now) == "good"
    # Neither age nor a history that dropped the good run turns the fault green: each red run hands its base on.
    old = {**at(10, "passed", "old"), "at": "2026-03-01T04:00:00+00:00"}
    assert ci_quality.screens_base([old, at(21, "failed", "bad")], now) == "old"
    red = at(21, "failed", "worse")
    red["tests"]["screens"]["base"] = "good"
    crashed = {**at(22, "failed", "crashed"), "tests": {}}
    assert ci_quality.screens_base([at(20, "failed", "bad"), red, crashed], now) == "good"
    assert ci_quality.screens_base([red, crashed, at(23, "passed", "fixed")], now) == "fixed"
    # Only the first run of all, or a commit that is gone, falls back to main.
    present.clear()
    for runs in ([], [red]):
        asked.clear()
        assert ci_quality.screens_base(runs, now) == "main"
        assert "--before=2026-12-21T04:00:00+00:00" in asked and asked[-1] == "origin/main"


def test_the_screens_job_uploads_no_pictures_and_records_its_base(tmp_path, monkeypatch):
    output, ran = tmp_path / "out", []
    output.mkdir()
    (output / "summary.json").write_text(json.dumps({"pictures": 2, "changed": 0, "new_faults": 1, "missing": [], "faults": [
        {"kind": "overflow", "where": "main", "detail": "", "screens": 1, "seen_on": "people"}]}), encoding="utf-8")
    (tmp_path / "plan.json").write_text('{"runs": []}', encoding="utf-8")
    for name, value in {"QUALITY_JOB": "screens", "QUALITY_RECORDS": output / "records", "QUALITY_PLAN": tmp_path / "plan.json",
                        "GITHUB_STEP_SUMMARY": tmp_path / "step.md"}.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.setattr(ci_quality, "screens_base", lambda runs, now: "good")
    monkeypatch.setattr(ci_quality.subprocess, "run", lambda command: ran.append(command) or type("Done", (), {"returncode": 1}))
    assert ci_quality.run_tool(output, datetime(2026, 12, 22, tzinfo=UTC)) == 1
    assert ran[0][1:4] == ["scripts/route_screens.py", "against", "good"] and "--no-images" in ran[0]
    planned, results, statuses = ci_quality.read_records(output / "records")
    assert results["screens"]["base"] == "good"
    (tmp_path / "plan.json").write_text(json.dumps({"lane": "daily", "at": "2026-12-22T04:00:00+00:00", "runs": [], "problem": None}), encoding="utf-8")
    ci_quality.report(tmp_path / "plan.json", output / "records", tmp_path / "saved", RUN)
    saved = json.loads((tmp_path / "saved/history.json").read_text(encoding="utf-8"))["runs"]
    assert saved[0]["tests"]["screens"]["base"] == "good"  # The next run finds it here.


def test_an_artifact_that_can_hold_pictures_or_traces_is_kept_for_a_week_at_most():
    """#2079. Judged by what is uploaded: only paths that name plain text files may stay longer. A folder can hold
    anything, and an HTML page can hold pictures inside."""
    plain, uploads = (".json", ".jsonl", ".md", ".txt"), []
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        for name, job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items():
            uploads += [(f"{name}: {step['with']['name']}", step["with"]) for step in job.get("steps", [])
                        if "upload-artifact" in step.get("uses", "")]
    can_show = {name: options for name, options in uploads
                if not all(line.strip().endswith(plain) for line in options["path"].strip().splitlines())}
    assert {"quality-engines: engine-failures-${{ matrix.engine }}", "quality-screens: screens-report"} <= can_show.keys()
    # Without retention-days, GitHub keeps an artifact for as long as the repository allows.
    assert {name: options.get("retention-days") for name, options in can_show.items() if options.get("retention-days", 90) > 7} == {}


def test_the_lane_is_additive_and_cannot_fail_the_run():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    extra = {"quality-load", "quality-engines", "quality-screens", "quality-walk", "quality-random", "quality-two-api"}
    lane = {"quality-plan", "quality", "quality-report", *extra}
    assert jobs["quality-plan"]["if"] == ("github.event_name == 'schedule' || "
                                          "(github.event_name == 'workflow_dispatch' && inputs.quality != 'none')")
    # PyYAML reads the "on" key as True.
    assert workflow[True]["workflow_dispatch"]["inputs"]["quality"]["default"] == "none"
    assert len(workflow[True]["schedule"]) == 1
    # Neither the lane's own events nor its jobs can reach a release or the red main guard.
    assert "github.event_name == 'push' && github.ref == 'refs/heads/main'" in jobs["red-main-guard"]["if"]
    assert "release" not in jobs
    assert all(jobs[name]["continue-on-error"] is True for name in lane)
    assert not [name for name, job in jobs.items() if name not in lane and lane & set(job.get("needs", []))]
    assert jobs["quality"]["needs"] == "quality-plan"
    assert set(jobs["quality-report"]["needs"]) == lane - {"quality-report"}
    # quality-plan is skipped for every other event, so neither condition can hold for a pull request or a push.
    asked = "${{ !cancelled() && github.event_name != 'pull_request' && needs.quality-plan.result != 'skipped' }}"
    weekly = "${{ !cancelled() && needs.quality-plan.outputs.lane == 'weekly' }}"
    assert jobs["quality-report"]["if"] == asked
    assert {name: jobs[name]["if"] for name in extra} == {
        "quality-load": weekly, "quality-random": weekly, "quality-engines": asked, "quality-screens": asked,
        "quality-walk": asked, "quality-two-api": weekly}
    assert jobs["quality-plan"]["outputs"] == {"lane": "${{ steps.plan.outputs.lane }}"}
    alerts, = [step for step in jobs["quality-report"]["steps"] if "ci_quality alert" in step.get("run", "")]
    assert alerts["if"] == "${{ !cancelled() && github.ref == 'refs/heads/main' }}"
    # The other jobs wait for the shards. The two-process runs then take the screen walk's two slots.
    assert all("permissions" not in jobs[name] for name in extra)
    first = extra - {"quality-two-api"}
    assert all(jobs[name]["needs"] == ["quality-plan", "quality"] for name in first)
    assert jobs["quality-two-api"]["needs"] == ["quality-plan", "quality", "quality-walk"]
    for wave in (first, extra - {"quality-walk"}):
        assert sum(len(next(iter(jobs[name].get("strategy", {"matrix": {"": [1]}})["matrix"].values()))) for name in wave) <= 8
    # Every job in JOBS is run by one workflow job of the same lane, under the name its records carry.
    named = {}
    for name in extra:
        step, = [step for step in jobs[name]["steps"] if "QUALITY_JOB" in step.get("env", {})]
        (key, values), = jobs[name].get("strategy", {"matrix": {"": [""]}})["matrix"].items()
        for value in values:
            named[step["env"]["QUALITY_JOB"].replace("${{ matrix.%s }}" % key, str(value))] = (
                "weekly" if jobs[name]["if"] == weekly else "daily")
    assert named == JOBS
    kept = [step["with"] for name in lane for step in jobs[name]["steps"] if "upload-artifact" in step.get("uses", "")]
    assert max(options["retention-days"] for options in kept) == 30
    screens, = [options for options in kept if options["name"] == "screens-report"]
    assert screens["path"].splitlines() == ["${{ runner.temp }}/screens/report.html", "${{ runner.temp }}/screens/summary.json"]
    assert jobs["quality"]["strategy"]["matrix"] == {"shard": list(range(1, SHARDS + 1))} and SHARDS <= 8
    assert jobs["quality-plan"]["permissions"] == {"contents": "read", "actions": "read"}
    assert jobs["quality-report"]["permissions"] == {"contents": "read", "issues": "write"}
    assert [step["name"] for name in lane for step in jobs[name]["steps"] if "|| true" in step.get("run", "")
            ] == ["Install Chromium"] * 4  # Shared with the browser job: only its package cache may fail.


def test_the_screen_walk_runs_daily_and_keeps_its_records_and_coverage():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
    job = jobs["quality-walk"]
    assert job["name"] == "Screen walk (${{ matrix.half }}/2)" and job["strategy"] == {
        "fail-fast": False, "matrix": {"half": [1, 2]}}
    assert JOBS["screen-walk-1"] == JOBS["screen-walk-2"] == "daily"
    assert job["needs"] == ["quality-plan", "quality"] and job["if"] == jobs["quality-screens"]["if"]
    assert job["continue-on-error"] is True and job["timeout-minutes"] == 45
    assert "services" not in job  # SQLite only.
    assert "quality-walk" in jobs["quality-report"]["needs"]
    run, = [step for step in job["steps"] if "QUALITY_JOB" in step.get("env", {})]
    # The step stops before the job does, so a stuck walk still leaves its records.
    assert run["timeout-minutes"] == 30
    # The second half is all that the first leaves out, so no case can be in neither.
    assert run["env"].pop("CASES") == (
        "${{ matrix.half == 2 && 'not ' || '' }}([admin- or admin_configuration or [approver- or [staff-)")
    assert run["env"] == {"QUALITY_JOB": "screen-walk-${{ matrix.half }}", "QUALITY_RECORDS": "${{ runner.temp }}/quality-records",
                          "UI_COVERAGE_DIR": "${{ runner.temp }}/ui-coverage"}
    assert run["run"] == 'python -m pytest tests/ui_coverage_walk.py -k "$CASES" -p scripts.ci_quality -n auto --timeout 300'
    assert (ROOT / "tests/ui_coverage_walk.py").is_file()  # No default run collects it, so a rename would go unseen.
    uploads = [step for step in job["steps"] if "upload-artifact" in step.get("uses", "")]
    assert {step["if"] for step in uploads} == {"${{ !cancelled() }}"}
    assert [step["with"] for step in uploads] == [
        {"name": "quality-records-screen-walk-${{ matrix.half }}", "path": "${{ runner.temp }}/quality-records/*.jsonl",
         "if-no-files-found": "error", "retention-days": 30, "overwrite": True},
        {"name": "ui-coverage-${{ matrix.half }}", "path": "${{ runner.temp }}/ui-coverage/*.json",
         "if-no-files-found": "ignore", "retention-days": 7, "overwrite": True}]


def test_two_api_processes_run_the_postgres_role_sweeps_and_chromium_journeys_weekly():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
    job = jobs["quality-two-api"]
    assert job["strategy"] == {"fail-fast": False, "matrix": {"part": ["sweeps", "journeys"]}}
    assert job["services"] == jobs["quality"]["services"] and job["env"] == jobs["quality"]["env"]
    run, = [step for step in job["steps"] if "QUALITY_JOB" in step.get("env", {})]
    assert run["env"]["API_PROCESSES"] == "2" and run["env"]["PART"] == "${{ matrix.part }}"
    assert run["timeout-minutes"] < job["timeout-minutes"]
    selected = dict(re.findall(r"(\w+)\) tests=\(([^)]+)\)", run["run"]))
    assert selected == {
        "sweeps": "tests/test_api_command_sweep_*.py tests/test_api_valid_write_route_sweep.py tests/test_api_get_role_privacy_sweep.py",
        "journeys": "tests/test_browser_verify_journeys.py",
    }
    assert all(any(ROOT.glob(pattern)) for tests in selected.values() for pattern in tests.split())
    assert 'python -m pytest "${tests[@]}" -m postgres -p scripts.ci_quality' in run["run"]
    records, failures = [step for step in job["steps"] if "upload-artifact" in step.get("uses", "")]
    assert records["if"] == "${{ !cancelled() }}" and records["with"]["if-no-files-found"] == "error"
    assert records["with"]["name"] == "quality-records-" + run["env"]["QUALITY_JOB"]
    assert failures["if"] == "failure()" and failures["with"]["retention-days"] == 7
