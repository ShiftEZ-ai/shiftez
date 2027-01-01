"""A full pull request run starts with the tests most likely to fail, and starts the full suite only when they pass."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml

from scripts import ci_first_stage, ci_select_tests
from scripts.ci_select_tests import Repository
from scripts.ci_shard_tests import NO_TESTS_COLLECTED, durations, run_shard
from tests.test_ci_select_tests import evaluate, gate_passes, planned_work

ROOT = Path(__file__).resolve().parents[1]
JOBS = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
SHARDS = '[{"shard":1}]'
CHANGED = "packages/domain/rest.py"
TWENTY = 20 * 60 / 178 * 120 * 4  # The test seconds of 20 runner minutes on four cores.


@pytest.fixture
def checkout(tmp_path):
    """40 files of ten tests, one page and one file whose tests only pytest can list."""
    files = {CHANGED: "def minimum_rest_hours():\n    return 11\n", "tests/conftest.py": "",
             "tests/test_dynamic.py": "for name in 'ab':\n    def test_made():\n        pass\n",
             "tests/test_browser_page.py": "".join(f"def test_page_{n}():\n    pass\n" for n in range(10))}
    for number in range(40):
        files[f"tests/test_part_{number}.py"] = "".join(f"def test_{n}():\n    value = 'part-{number}-{n}'\n" for n in range(10))
    files["tests/test_part_7.py"] += "def test_rest():\n    assert minimum_rest_hours() == 11\n"
    return write(tmp_path / "checkout", files)


def write(root, files):
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    repository = Repository(root)
    repository.root = root
    return repository


def history_of(checkout, seconds=10):
    names = {path: re.findall(r"^ *def (test_\w+)", checkout.text[path], re.M) for path in checkout.tests}
    return {"files": {path: {"seconds": seconds * len(found), "items": dict.fromkeys(found, seconds)}
                      for path, found in names.items()}, "sources": {}}


def choose(checkout, changed=(CHANGED,), failed=(), seconds=100, history=None):
    words = ci_select_tests.words
    return ci_first_stage.choose(dict.fromkeys(checkout.tests, "full"), set(changed), words("minimum_rest_hours"), set(failed),
                                 checkout, history or history_of(checkout), words, seconds)


def planned(checkout, monkeypatch, tmp_path, minutes, changed=(CHANGED,), seconds=10, known=None):
    """What main() writes for a full run of this checkout: the plan and its outputs."""
    plan, output = tmp_path / "plan.json", tmp_path / "output"
    output.write_text("", encoding="utf-8")
    (tmp_path / "history.json").write_text(json.dumps(known or history_of(checkout, seconds)), encoding="utf-8")
    for name in ("GH_TOKEN", "CI_ORG_CONCURRENCY", "EVENT_NAME", "FULL_CI", "PR_DRAFT", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("CI_PR_FIRST_STAGE_MINUTES", str(minutes))
    monkeypatch.setattr(ci_select_tests, "ROOT", checkout.root)
    monkeypatch.setattr(ci_select_tests, "Repository", lambda removed=(): checkout)
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: range(4), raising=False)
    monkeypatch.setattr(sys, "argv", ["ci_select_tests", "--plan", str(plan), "--history", str(tmp_path / "history.json"),
                                      "--changed", *changed])
    ci_select_tests.main()
    return (json.loads(plan.read_text(encoding="utf-8")),
            dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()))


@pytest.mark.parametrize("changed", [(CHANGED,), (CHANGED, "tests/test_part_3.py", "tests/test_browser_page.py")])
@pytest.mark.parametrize("seconds", [1, 60])
def test_the_full_suite_is_the_same_with_and_without_a_first_stage(checkout, monkeypatch, tmp_path, changed, seconds):
    (without, off), (with_stage, on) = (planned(checkout, monkeypatch, tmp_path, minutes, changed, seconds) for minutes in (0, 20))
    for bucket in ("tests", "browser"):
        assert json.dumps(with_stage[bucket]) == json.dumps(without[bucket]) and on[bucket] == off[bucket]
    assert without["first"] == [] and off["first"] == "[]" and on["full_ci"] == off["full_ci"] == "true"
    assert with_stage["first"] and len(json.loads(on["first"])) == len(with_stage["first"])


HIDDEN = {
    "a class that only its __test__ marks": "class Contract:\n    __test__ = True\n\n    def test_regression(self):\n        assert False\n",
    "a test below an if": "if True:\n    def test_regression():\n        assert False\n",
}


@pytest.mark.parametrize("source", HIDDEN.values(), ids=HIDDEN)
def test_a_test_that_no_name_list_knows_still_fails_the_run(monkeypatch, tmp_path, capfd, source):
    """Real pytest runs the real plan. The first stage once took test_ok out of its file, and the other test never ran."""
    small = write(tmp_path / "checkout", {CHANGED: "", "tests/conftest.py": "", "tests/test_other.py": "def test_other():\n    pass\n",
                                          "tests/test_a.py": f"def test_ok():\n    pass\n\n\n{source}"})
    plan, outputs = planned(small, monkeypatch, tmp_path, 20, (CHANGED, "tests/test_a.py"), seconds=1)
    assert outputs["first"] != "[]" and max(real_pytest(small.root, monkeypatch, plan, "tests")) == 1
    printed = capfd.readouterr().out
    assert "test_regression" in printed and "1 failed, 2 passed" in printed
    assert not gate_passes("pull_request", "success", "success", "failure", "skipped", "[]", first="success", first_shards=outputs["first"])


def real_pytest(root, monkeypatch, plan, bucket):
    """The exit code of each shard of this bucket, run by real pytest."""
    for name in [name for name in os.environ if name.startswith(("PYTEST_", "CI_"))]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    return [run_shard(plan, bucket, number, call=lambda arguments, env, cwd: subprocess.run(
        [*arguments, "-p", "no:cacheprovider"], env=env, cwd=root).returncode) for number in range(1, len(plan[bucket]) + 1)]


FIXTURE = "import pytest\n@pytest.fixture{}\ndef test_data():\n    return 42\n"
AMOUNT = "def test_amount(test_data):\n    assert test_data == 42\n"


@pytest.mark.parametrize("recorded", [False, True])
@pytest.mark.parametrize("scope", ["", "(scope='module')"])
def test_a_fixture_named_like_a_test_is_no_candidate(monkeypatch, tmp_path, recorded, scope):
    fixture = FIXTURE.format(scope)
    small = write(tmp_path / "checkout", {CHANGED: "", "tests/conftest.py": "", "tests/test_new.py": fixture + AMOUNT,
                                          "tests/test_only_fixtures.py": fixture})
    known = {"files": {"tests/test_new.py": {"seconds": 1, "items": {"test_amount": 1}}} if recorded else {}, "sources": {}}
    plan, _ = planned(small, monkeypatch, tmp_path, 20, (CHANGED, *small.tests), known=known)
    assert [argument for shard in plan["first"] for argument in shard["full"]] == ["tests/test_new.py::test_amount"]
    assert real_pytest(small.root, monkeypatch, plan, "first") == [0]


@pytest.mark.parametrize("seconds", [1, 20], ids=["serial", "xdist"])
@pytest.mark.parametrize("names,suite", [
    (["test_data"], 0), (["test_amount", "test_data"], 0), (["test_amount", "test_gone"], 0), (["test_bad", "test_data"], 1)])
def test_a_first_shard_in_which_no_test_ran_leaves_the_decision_to_the_full_suite(
        monkeypatch, tmp_path, capfd, seconds, names, suite):
    source = FIXTURE.format("") + AMOUNT + ("def test_bad():\n    assert False\n" if suite else "")
    write(tmp_path / "checkout", {"tests/conftest.py": "", "tests/test_new.py": source})
    shard = {"unit": [], "full_seconds": seconds, "unit_seconds": 0, "postgres": False, "web": False}
    plan = {"first": [{**shard, "full": [f"tests/test_new.py::{name}" for name in names], "bucket": "tests"}],
            "tests": [{**shard, "full": ["tests/test_new.py"]}]}
    assert real_pytest(tmp_path / "checkout", monkeypatch, plan, "first") == [0]
    printed = capfd.readouterr().out
    assert "::warning::First stage shard 1 ran no test" in printed and ("-n" in printed.split("\n")[0].split()) is (seconds == 20)
    # The full suite follows, and the gate goes by its result.
    assert real_pytest(tmp_path / "checkout", monkeypatch, plan, "tests") == [suite]
    result = "failure" if suite else "success"
    assert gate_passes("pull_request", "success", "success", result, "skipped", "[]", first="success", first_shards=SHARDS) is not bool(suite)


@pytest.mark.parametrize("code", [1, 2, 3, 124, -9, 137])
def test_every_other_end_of_a_first_shard_still_fails_it_and_real_shards_stay_strict(monkeypatch, code):
    monkeypatch.delenv("CI_FAILED_NODEIDS", raising=False)
    shard = {"full": ["tests/test_a.py::test_b"], "unit": [], "full_seconds": 1, "unit_seconds": 0, "postgres": False, "web": False}
    plan = {"first": [{**shard, "bucket": "tests"}], "tests": [shard]}
    assert run_shard(plan, "first", 1, call=lambda *args, **options: code) == code
    for unknown in (4, 5):
        assert run_shard(plan, "first", 1, call=lambda *args, result=unknown, **options: result) == 0
        assert run_shard(plan, "tests", 1, call=lambda *args, result=unknown, **options: result) == unknown


def test_the_likeliest_failures_come_first(checkout):
    first = choose(checkout, failed={("tests/test_part_3.py", "test_4")})
    assert first["tests/test_part_3.py"] == {"test_4": 10} and "test_rest" in first["tests/test_part_7.py"]


def test_earlier_failures_get_their_share_and_leave_the_rest_to_the_change(checkout):
    failed = {(f"tests/test_part_{number}.py", f"test_{n}") for number in range(20, 30) for n in range(10)}
    first = choose(checkout, failed=failed, seconds=200)
    # 30% of 200 seconds holds five tests of ten seconds and the three seconds for opening their one or two files.
    assert sum(len(names) for path, names in first.items() if re.search(r"part_2\d\.py", path)) == 5
    assert "test_rest" in first["tests/test_part_7.py"]


def test_the_stage_opens_each_file_once_and_keeps_its_size_for_a_huge_change(checkout, monkeypatch, tmp_path):
    changed = [CHANGED, *(path for path in checkout.tests if "part" in path)]
    plan, _ = planned(checkout, monkeypatch, tmp_path, 20, changed)
    opened = [{argument.partition("::")[0] for argument in shard["full"]} for shard in plan["first"]]
    assert 1 < len(opened) <= 8 and sum(map(len, opened)) == len(set().union(*opened))
    assert planned_work(plan["first"]) <= TWENTY


def test_a_long_or_uncounted_test_runs_only_in_the_full_suite(checkout):
    history = history_of(checkout)
    history["files"]["tests/test_part_7.py"]["items"]["test_rest"] = 121
    assert "test_rest" not in choose(checkout, history=history).get("tests/test_part_7.py", {})


@pytest.mark.parametrize("first,second,chosen", [
    (str(list(range(100))), str(list(range(32))), False),  # 3,200 cases
    ("range(100)", str(list(range(32))), False), ("CASES", "[1]", False), ("[*CASES]", "[1]", False),
    ("[1, 2]", "[1]", True),
])
def test_a_new_file_gets_the_estimate_of_the_planner(checkout, first, second, chosen):
    path = "tests/test_browser_new.py"
    checkout.tests.append(path)
    checkout.text[path] = (f"import pytest\nCASES = list(range(3200))\n@pytest.mark.parametrize('a', {first})\n"
                           f"@pytest.mark.parametrize('b', {second})\ndef test_new(a, b):\n    pass\n")
    checkout.imports[path] = set()
    history = history_of(checkout)
    del history["files"][path]
    picked = choose(checkout, changed=(CHANGED, path), seconds=TWENTY, history=history)
    assert (path in picked) is chosen
    if chosen:
        assert picked[path] == {"test_new": 2 * durations(history).case_seconds(path)}


def test_lists_of_failed_tests_are_only_a_hint(tmp_path, checkout):
    broad, folder = (tmp_path / "lists" / run / "failed-nodeids-tests-4" for run in ("122", "123"))
    for path in (broad, folder):
        path.mkdir(parents=True)
    (broad / "failed-nodeids-tests-4.txt").write_text(
        "".join(f"tests/test_part_1.py::test_{n}\n" for n in range(151)), encoding="utf-8")
    (folder / "failed-nodeids-tests-4.txt").write_text(
        "tests/test_part_3.py::test_4[case-1]\n--deselect=x\n../../etc/passwd::test_a\ntests/test_gone.py::test_b\n", encoding="utf-8")
    (folder / "failed-nodeids-tests-5.txt").write_bytes(b"\xff\xfe\x00")
    failed = ci_first_stage.read_failed(tmp_path / "lists")
    assert failed == {("tests/test_part_3.py", "test_4"), ("tests/test_gone.py", "test_b")}
    assert choose(checkout, failed=failed).keys() <= set(checkout.tests)
    assert ci_first_stage.read_failed(tmp_path / "missing") == ci_first_stage.read_failed(None) == set()


def test_both_stages_request_v2_but_only_the_hint_can_collect_no_browser_tests(monkeypatch, tmp_path):
    # A missing browser marker leaves the planned test out of both pytest runs.
    path = "tests/v2/test_browser_page.py"
    small = write(tmp_path / "checkout", {CHANGED: "", "tests/conftest.py": "", path: "def test_page(): pass\n"})
    plan, outputs = planned(small, monkeypatch, tmp_path, 20, (CHANGED, path), seconds=1)
    first, = json.loads(outputs["first"])
    browser, = json.loads(outputs["browser"])
    assert first["browser"] and first["needs_web_v2"] and browser["needs_web_v2"]
    assert real_pytest(small.root, monkeypatch, plan, "first") == [0]
    assert real_pytest(small.root, monkeypatch, plan, "browser") == [NO_TESTS_COLLECTED]


def test_a_first_shard_runs_with_the_markers_of_its_own_kind(checkout, monkeypatch, tmp_path):
    plan, outputs = planned(checkout, monkeypatch, tmp_path, 20, (CHANGED, "tests/test_browser_page.py"))
    monkeypatch.delenv("CI_FAILED_NODEIDS", raising=False)
    monkeypatch.delenv("PYTEST_TIMEOUT", raising=False)
    rows, kinds = json.loads(outputs["first"]), {}
    for row in rows:
        calls = []
        assert run_shard(plan, "first", row["shard"], call=lambda arguments, env, cwd, calls=calls: calls.append((arguments, env)) or 0) == 0
        (arguments, env), = calls
        kinds[row["browser"]] = (arguments[arguments.index("-m", 3) + 1], env["PYTEST_TIMEOUT"])
    assert kinds == {True: ("browser and not (cpu_budget or wall_benchmark)", "400"),
                     False: ("not (browser or cpu_budget or wall_benchmark)", "600")}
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
