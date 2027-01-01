"""A full pull request run starts with the tests most likely to fail, and starts the rest only when they pass."""
from collections import Counter
import json
from pathlib import Path
import re
import subprocess

import pytest
import yaml

from scripts import ci_first_stage, ci_select_tests, ci_test_history
from scripts.ci_select_tests import Repository, check_complete
from scripts.ci_shard_tests import matrix, plan_shards, planned_tests, run_shard
from tests.test_ci_select_tests import evaluate, gate_passes

ROOT = Path(__file__).resolve().parents[1]
JOBS = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
SHARDS = '[{"shard":1}]'
CHANGED = "packages/domain/rest.py"


@pytest.fixture
def checkout(tmp_path):
    """40 files of ten tests, one page, one guard and one file whose tests only pytest can list."""
    files = {CHANGED: "def minimum_rest_hours():\n    return 11\n", "tests/conftest.py": "",
             "tests/test_guard.py": "import pytest\npytestmark = pytest.mark.invariant\ndef test_list():\n    pass\n",
             "tests/test_dynamic.py": "for name in 'ab':\n    def test_made():\n        pass\n",
             "tests/test_browser_page.py": "".join(f"def test_page_{n}():\n    pass\n" for n in range(10))}
    for number in range(40):
        files[f"tests/test_part_{number}.py"] = "".join(f"def test_{n}():\n    value = 'part-{number}-{n}'\n" for n in range(10))
    files["tests/test_part_7.py"] += "def test_rest():\n    assert minimum_rest_hours() == 11\n"
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    return Repository(tmp_path)


def history_of(checkout, seconds=10):
    names = {path: re.findall(r"^def (test_\w+)", checkout.text[path], re.M) for path in checkout.tests}
    return {"files": {path: {"seconds": seconds * len(found), "items": dict.fromkeys(found, seconds)}
                      for path, found in names.items()}, "sources": {}}


def plan_for(checkout, changed=(CHANGED,), failed=frozenset(), shards=1, edited="minimum_rest_hours", history=None, seconds=100):
    history = history or history_of(checkout)
    selection = dict.fromkeys(checkout.tests, "full")
    first = ci_first_stage.choose(selection, set(changed), ci_select_tests.words(edited), set(failed), checkout, history,
                                  ci_select_tests.words, seconds)
    plan = plan_shards(selection, history, lambda path: (False, False), max_workers=20, target=60, cores=4,
                       read=checkout.text.__getitem__, first=first, first_workers=shards)
    check_complete(plan, selection, checkout)
    return first, plan, selection


def test_the_likeliest_failures_come_first_and_every_test_still_runs_once(checkout):
    first, plan, selection = plan_for(checkout, failed={("tests/test_part_3.py", "test_4")})
    assert first["tests/test_part_3.py"] == {"test_4"} and "test_rest" in first["tests/test_part_7.py"]
    # A Python and a browser test never share a shard.
    assert {shard["bucket"] for shard in plan["first"]} == {"tests", "browser"} and len(plan["first"]) == 2
    assert plan["tests"] and plan["browser"]
    assert set(planned_tests(plan).values()) == {1}
    ran = {argument.partition("::")[0] for argument, _ in planned_tests(plan)}
    assert ran == set(selection)
    # Only the chosen test left its file. The others stay in the full suite.
    rest = [argument for shard in plan["tests"] for argument in shard["full"] if argument.startswith("tests/test_part_3.py")]
    assert len(rest) == 9 and "tests/test_part_3.py::test_4" not in rest


def test_earlier_failures_get_their_share_and_leave_the_rest_to_the_change(checkout):
    failed = {(f"tests/test_part_{number}.py", f"test_{n}") for number in range(20, 30) for n in range(10)}
    first, _, _ = plan_for(checkout, failed=failed, seconds=200)
    early = [path for path in first if re.search(r"part_2\d\.py", path)]
    # 30% of 200 seconds holds five tests of ten seconds and the three seconds for opening their one or two files.
    assert sum(len(first[path]) for path in early) == 5
    assert "test_rest" in first["tests/test_part_7.py"]


def test_the_first_tests_of_a_file_stay_together(checkout):
    """Every shard that opens a file pays for it, and the stage opens hundreds."""
    changed = [f"tests/test_part_{number}.py" for number in range(6)]
    _, plan, _ = plan_for(checkout, changed=changed, shards=3, seconds=700)
    places = [{argument.partition("::")[0] for argument in shard["full"]} for shard in plan["first"]]
    assert len(places) > 1 and sum(map(len, places)) == len(set().union(*places))


def test_without_a_first_stage_the_plan_is_the_plan_of_today(checkout):
    history, selection = history_of(checkout), dict.fromkeys(checkout.tests, "full")
    arguments = dict(max_workers=20, target=60, cores=4, read=checkout.text.__getitem__)
    plan = plan_shards(selection, history, lambda path: (False, False), **arguments)
    assert plan.pop("first") == []
    again = plan_shards(selection, history, lambda path: (False, False), **arguments, first={}, first_workers=0)
    assert again == {**plan, "first": []}
    assert all("bucket" not in shard for bucket in plan.values() for shard in bucket)


def test_a_change_to_hundreds_of_test_files_keeps_the_first_stage_small(checkout):
    changed = [path for path in checkout.tests if "part" in path]
    _, plan, _ = plan_for(checkout, changed=changed, shards=3, seconds=3 * 120 * 4, history=history_of(checkout, seconds=30))
    assert 1 <= len(plan["first"]) <= 3
    # A long file fills parts of two shards, and each of them opens it.
    assert sum(shard["full_seconds"] for shard in plan["first"]) <= 3 * 120 * 4 * 1.02


def test_a_test_longer_than_a_first_shard_stays_in_the_full_suite(checkout):
    history = history_of(checkout)
    history["files"]["tests/test_part_7.py"]["items"]["test_rest"] = 121
    first, _, _ = plan_for(checkout, history=history)
    assert "test_rest" not in (first.get("tests/test_part_7.py") or ())


def test_a_lost_or_repeated_test_stops_the_plan(checkout):
    _, plan, selection = plan_for(checkout)
    moved = plan["first"][0]["full"][0]
    lost = json.loads(json.dumps(plan))
    lost["first"][0]["full"].remove(moved)
    twice = json.loads(json.dumps(plan))
    twice["tests"][0]["full"].append(moved)
    extra = json.loads(json.dumps(plan))
    extra["tests"][0]["full"].append("tests/test_unknown.py")
    for broken in (lost, twice, extra):
        with pytest.raises(SystemExit, match="::error::"):
            check_complete(broken, selection, checkout)


def test_lists_of_failed_tests_are_only_a_hint(tmp_path, checkout):
    broad = tmp_path / "lists/122/failed-nodeids-tests-1"
    broad.mkdir(parents=True)
    (broad / "failed-nodeids-tests-1.txt").write_text(
        "".join(f"tests/test_part_1.py::test_{n}\n" for n in range(151)), encoding="utf-8")
    folder = tmp_path / "lists/123/failed-nodeids-tests-4"
    folder.mkdir(parents=True)
    (folder / "failed-nodeids-tests-4.txt").write_text(
        "tests/test_part_3.py::test_4[case-1]\n--deselect=x\n../../etc/passwd::test_a\ntests/test_gone.py::test_b\n", encoding="utf-8")
    (folder / "failed-nodeids-tests-5.txt").write_bytes(b"\xff\xfe\x00")
    failed = ci_first_stage.read_failed(tmp_path / "lists")
    assert failed == {("tests/test_part_3.py", "test_4"), ("tests/test_gone.py", "test_b")}
    _, plan, _ = plan_for(checkout, failed=failed)
    assert not any("gone" in argument or "passwd" in argument for argument, _ in planned_tests(plan))
    assert ci_first_stage.read_failed(tmp_path / "missing") == ci_first_stage.read_failed(None) == set()


@pytest.mark.parametrize("minutes,shards", [(0, 0), (1, 0), (20, 7), (40, 13), (60, 20)])
def test_the_budget_is_in_runner_minutes_and_zero_turns_the_stage_off(minutes, shards):
    assert ci_first_stage.budget(minutes)[0] == shards


def test_a_first_shard_runs_with_the_markers_of_its_own_kind(monkeypatch):
    monkeypatch.delenv("CI_FAILED_NODEIDS", raising=False)
    shard = {"full": ["tests/test_browser_page.py"], "unit": [], "full_seconds": 1, "unit_seconds": 0, "postgres": False,
             "web": True, "bucket": "browser"}
    calls = []
    assert run_shard({"first": [shard]}, "first", 1, call=lambda arguments, env, cwd: calls.append((arguments, env)) or 0) == 0
    (arguments, env), = calls
    assert "browser and not (cpu_budget or wall_benchmark)" in arguments and env["PYTEST_TIMEOUT"] == "400"
    assert matrix([shard]) == [{"shard": 1, "postgres": False, "needs_web": True, "browser": True}]
    assert run_shard({"first": []}, "first", 1) == 2  # An empty first stage never passes.


@pytest.mark.parametrize("first", ["failure", "cancelled", "skipped", ""])
def test_a_first_stage_that_did_not_pass_fails_the_gate_and_says_that_the_suite_did_not_run(first, tmp_path):
    summary = tmp_path / "summary.md"
    for tests, browser in (("skipped", "skipped"), ("success", "success")):
        assert not gate_passes("pull_request", "success", "success", tests, browser, SHARDS, first=first, first_shards=SHARDS,
                               summary=summary)
    assert "The full suite did not run" in summary.read_text(encoding="utf-8")


def test_the_gate_needs_the_full_suite_after_a_first_stage():
    passed = {"first": "success", "first_shards": SHARDS}
    assert gate_passes("pull_request", "success", "success", "success", "success", SHARDS, **passed)
    for tests, browser in (("skipped", "skipped"), ("failure", "success"), ("success", "cancelled"), ("success", "skipped")):
        assert not gate_passes("pull_request", "success", "success", tests, browser, SHARDS, **passed)
    # Nothing but a pull request has a first stage, and a stage that ran without a plan is a fault.
    for event in ("push", "merge_group", "schedule", "workflow_dispatch"):
        assert not gate_passes(event, "success", "success", "success", "success", SHARDS, **passed)
    assert not gate_passes("pull_request", "success", "success", "success", "success", SHARDS, first="success", first_shards="[]")
    assert not gate_passes("pull_request", "success", "skipped", "skipped", "skipped", "", web_build="skipped", draft=True,
                           first="success", first_shards="")


@pytest.mark.parametrize("bucket", ["tests", "browser"])
def test_the_other_shards_start_only_after_a_first_stage_that_passed_or_had_nothing_to_do(bucket):
    def starts(first, shards, plan="success", build="success", planned=SHARDS, cancelled=False):
        condition = JOBS[bucket]["if"]
        for name, value in {"needs.plan.result": plan, "needs.web-build.result": build, "needs.first.result": first,
                            "needs.plan.outputs.first": shards, f"needs.plan.outputs.{bucket}": planned}.items():
            condition = condition.replace(name, repr(value))
        return bool(evaluate(condition.replace("cancelled()", str(cancelled)), "pull_request", "42/merge"))

    assert starts("success", SHARDS) and starts("skipped", "[]")
    for first in ("failure", "cancelled", "skipped", ""):
        assert not starts(first, SHARDS)
    assert not starts("skipped", "")  # A plan that failed has no outputs.
    for other in ("failure", "cancelled", "skipped"):
        assert not starts("skipped", "[]", plan=other) and not starts("success", SHARDS, build=other)
    assert not starts("success", SHARDS, cancelled=True) and not starts("success", SHARDS, planned="[]")


def test_the_stage_is_off_until_the_repository_variable_turns_it_on():
    assert ci_select_tests.FIRST_STAGE_MINUTES == 0
    step, = [step for step in JOBS["plan"]["steps"] if step.get("id") == "plan"]
    assert step["env"]["CI_PR_FIRST_STAGE_MINUTES"] == "${{ vars.CI_PR_FIRST_STAGE_MINUTES }}"
    assert JOBS["first"]["name"] == "First stage (${{ matrix.shard }}/${{ strategy.job-total }})"


def test_the_first_stage_shares_the_steps_of_the_shards_and_its_hints_never_reach_a_token():
    assert JOBS["first"]["steps"] == JOBS["tests"]["steps"] and JOBS["first"]["strategy"]["fail-fast"] is False
    steps = JOBS["plan"]["steps"]
    hint, = [step for step in steps if step.get("name") == "Find tests that failed earlier in this pull request"]
    plan, = [step for step in steps if step.get("id") == "plan"]
    assert hint["if"] == "github.event_name == 'pull_request' && vars.CI_PR_FIRST_STAGE_MINUTES" and hint["continue-on-error"] is True
    assert hint["timeout-minutes"] == 1 and steps.index(hint) < steps.index(plan)
    assert "python" not in hint["run"] and JOBS["plan"]["permissions"] == {"contents": "read", "actions": "read"}
    assert subprocess.run(["bash", "-n", "-c", hint["run"]], check=False).returncode == 0


@pytest.fixture(scope="module")
def real():
    return Repository(), ci_test_history.load(ci_test_history.SEED)


def test_a_real_plan_runs_every_test_of_this_checkout_once(real, tmp_path, monkeypatch):
    repository, _ = real
    plan, output = tmp_path / "plan.json", tmp_path / "output"
    for name in ("GH_TOKEN", "CI_ORG_CONCURRENCY", "EVENT_NAME", "FULL_CI", "PR_DRAFT", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CI_PR_FIRST_STAGE_MINUTES", "20")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(ci_select_tests, "Repository", lambda removed=(): repository)
    monkeypatch.setattr("os.sched_getaffinity", lambda pid: range(4), raising=False)
    monkeypatch.setattr("sys.argv", ["ci_select_tests", "--plan", str(plan), "--history", str(tmp_path / "none"),
                                     "--changed", "packages/domain/quotas.py"])
    ci_select_tests.main()
    written = json.loads(plan.read_text(encoding="utf-8"))
    outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert outputs["full_ci"] == "true" and 1 <= len(json.loads(outputs["first"])) == len(written["first"]) <= 8
    assert Counter(planned_tests(written).values()).keys() == {1}
    assert {argument.partition("::")[0] for argument, _ in planned_tests(written)} == set(repository.tests)


@pytest.mark.parametrize("gh,lists", [
    ("exit 1", 0),  # GitHub answers with an error, or the token may not read.
    ("[[ $1 == api ]] && echo 7 && exit; exit 1", 0),  # The run has no lists, or they expired.
    ("[[ $1 == api ]] && printf '%s\\n' 7 8 9 10 && exit; mkdir -p \"$9\"; echo 'tests/test_a.py::test_b' > \"$9/failed-nodeids-tests-1.txt\"", 3),
])
def test_looking_for_earlier_failures_never_fails_the_plan(tmp_path, gh, lists):
    step, = [step for step in JOBS["plan"]["steps"] if step.get("name") == "Find tests that failed earlier in this pull request"]
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "gh").write_text(f"#!/bin/bash\n{gh}\n", encoding="utf-8")
    (tools / "gh").chmod(0o755)
    done = subprocess.run(["bash", "-e", "-c", step["run"]], capture_output=True, text=True, timeout=30, env={
        "PATH": f"{tools}:/usr/bin:/bin", "RUNNER_TEMP": str(tmp_path), "GITHUB_REPOSITORY": "o/r",
        "HEAD_REF": "a'b;$(touch hacked)", "HEAD_REPOSITORY": "1"})
    assert done.returncode == 0, done.stderr
    assert len(list(tmp_path.rglob("failed-nodeids-*.txt"))) == lists and not list(tmp_path.rglob("hacked"))
    assert ci_first_stage.read_failed(tmp_path / "failed-before") == ({("tests/test_a.py", "test_b")} if lists else set())
