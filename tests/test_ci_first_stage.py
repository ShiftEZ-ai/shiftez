"""A full pull request run starts with the tests most likely to fail, and starts the full suite only when they pass."""
from datetime import UTC, datetime, timedelta
from email.message import Message
import http.client
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import zipfile

import pytest
import yaml

from scripts import ci_first_stage, ci_select_tests
from scripts.ci_select_tests import Repository
from scripts.ci_shard_tests import durations, run_shard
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
    for name in ("EVENT_NAME", "FULL_CI", "PR_DRAFT", "GITHUB_STEP_SUMMARY"):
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


class _FakeHTTPResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self, limit=-1):
        return self._body if limit is None or limit < 0 else self._body[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _http_error(url, code, headers=None, body=b""):
    msg = Message()
    for key, value in (headers or {}).items():
        msg[key] = str(value)
    return urllib.error.HTTPError(url, code, f"HTTP {code}", msg, io.BytesIO(body))


def _zip_bytes(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buf.getvalue()


def test_shared_ledger_catches_cross_pr_and_main_failures_on_fresh_branch(checkout, tmp_path):
    now = datetime(2027, 1, 2, 1, 0, 0, tzinfo=UTC)
    failed_dir = tmp_path / "failed-before"
    ledger = ci_first_stage.merge_ledger(
        (),
        [
            {"run_id": 1001, "event": "push", "branch": "main", "completed_at": "2027-01-02T00:50:00Z",
             "failed": [["tests/test_part_12.py", "test_3"], ["../../etc/passwd", "test_evil"]]},
            {"run_id": 1002, "event": "pull_request", "branch": "other-pr", "completed_at": "2027-01-02T00:45:00Z",
             "failed": [["tests/test_browser_page.py", "test_page_2"]]},
            {"run_id": 1003, "event": "pull_request", "branch": "older-pr", "completed_at": "2027-01-01T05:00:00Z",
             "failed": [["tests/test_part_25.py", "test_1"]]},
            {"run_id": 1004, "event": "pull_request", "branch": "broad-outage", "completed_at": "2027-01-02T00:55:00Z",
             "failed": [[f"tests/test_part_{i // 10}.py", f"test_{i % 10}"] for i in range(151)]},
        ],
        now=now,
    )
    ci_first_stage.write_ledger(failed_dir / ci_first_stage.LEDGER_FILENAME, ledger)
    assert len(ledger["runs"]) == 3
    found = ci_first_stage.read_failed(failed_dir, now=now)
    assert ("tests/test_part_12.py", "test_3") in found and ("tests/test_browser_page.py", "test_page_2") in found
    assert ("../../etc/passwd", "test_evil") not in found

    weights = ci_first_stage.read_failed_weights(failed_dir, now=now, branch="brand-new-pr")
    assert weights[("tests/test_part_12.py", "test_3")] > weights[("tests/test_browser_page.py", "test_page_2")]
    assert weights[("tests/test_browser_page.py", "test_page_2")] > weights[("tests/test_part_25.py", "test_1")]

    shards = ci_first_stage.plan(
        2, dict.fromkeys(checkout.tests, "full"), {CHANGED}, ci_select_tests.words("minimum_rest_hours"),
        failed_dir, checkout, history_of(checkout, seconds=8), ci_select_tests.words, 4, now=now, branch="brand-new-pr",
    )
    chosen_args = {arg for shard in shards for arg in shard["full"]}
    assert "tests/test_part_12.py::test_3" in chosen_args and "tests/test_browser_page.py::test_page_2" in chosen_args
    assert len(shards) <= 2


def test_shared_ledger_expires_entries_older_than_24_hours(checkout, tmp_path):
    now = datetime(2027, 1, 2, 1, 0, 0, tzinfo=UTC)
    stale_ts = (now - timedelta(hours=24, seconds=1)).isoformat().replace("+00:00", "Z")
    fresh_ts = (now - timedelta(hours=23, minutes=59, seconds=59)).isoformat().replace("+00:00", "Z")
    ci_first_stage.write_ledger(tmp_path / ci_first_stage.LEDGER_FILENAME, {
        "version": 1,
        "runs": [
            {"run_id": 2001, "event": "push", "branch": "main", "completed_at": stale_ts, "failed": [["tests/test_part_1.py", "test_1"]]},
            {"run_id": 2002, "event": "push", "branch": "main", "completed_at": fresh_ts, "failed": [["tests/test_part_2.py", "test_2"]]},
            {"run_id": 2003, "event": "push", "branch": "main", "completed_at": "bad-ts", "failed": [["tests/test_part_3.py", "test_3"]]},
        ],
    })
    assert [run["run_id"] for run in ci_first_stage.read_ledger(tmp_path, now=now)] == [2002]
    assert ci_first_stage.read_failed(tmp_path, now=now) == {("tests/test_part_2.py", "test_2")}
    chosen = ci_first_stage.choose_canary(
        dict.fromkeys(checkout.tests, "full"), {CHANGED}, ci_select_tests.words("unrelated_token"),
        tmp_path, checkout, history_of(checkout, seconds=5), ci_select_tests.words, now=now,
    )
    assert "test_2" in chosen.get("tests/test_part_2.py", {})
    assert "tests/test_part_1.py" not in chosen and "tests/test_part_3.py" not in chosen


def test_fetch_shared_ledger_retries_transient_503_and_strips_redirect_auth():
    now = datetime(2027, 1, 2, 1, 0, 0, tzinfo=UTC)
    calls, sleeps, transient_left = [], [], {"count": 3}
    zip_payload = _zip_bytes({"failed-nodeids-tests-1.txt": "tests/test_part_4.py::test_2[case-a]\n--deselect=bad\n"})

    class FakeOpener:
        def open(self, req, timeout=None):
            url = req.full_url
            calls.append((url, dict(req.header_items()), timeout))
            if "/workflows/ci.yml/runs" in url and "event=push" in url:
                if transient_left["count"] > 0:
                    transient_left["count"] -= 1
                    raise _http_error(url, 503)
                return _FakeHTTPResponse(json.dumps({"workflow_runs": [{
                    "id": 9001, "event": "push", "head_branch": "main", "conclusion": "failure", "updated_at": "2027-01-02T00:50:00Z",
                }]}).encode())
            if "/workflows/ci.yml/runs" in url and "event=pull_request" in url:
                return _FakeHTTPResponse(b'{"workflow_runs":[]}')
            if "/actions/runs/9001/artifacts" in url:
                return _FakeHTTPResponse(json.dumps({"artifacts": [{
                    "name": "failed-nodeids-1-tests-1", "expired": False,
                    "archive_download_url": "https://api.github.com/repos/o/r/actions/artifacts/55/zip",
                }]}).encode())
            if url == "https://api.github.com/repos/o/r/actions/artifacts/55/zip":
                raise _http_error(url, 302, headers={"Location": "https://pipelines.actions.githubusercontent.com/blob.zip"})
            if url == "https://pipelines.actions.githubusercontent.com/blob.zip":
                return _FakeHTTPResponse(zip_payload)
            raise AssertionError(f"Unexpected URL: {url}")

    ledger = ci_first_stage.fetch_shared_ledger(
        "o/r", token="secret-token", now=now, timeout_seconds=7.5, opener=FakeOpener(), sleep=sleeps.append, monotonic=lambda: 0.0,
    )
    assert ledger["meta"]["degraded_reason"] is None and len(sleeps) == 3 and all(t == 7.5 for _, _, t in calls)
    blob_headers = [
        h for url, h, _ in calls
        if urllib.parse.urlsplit(url).netloc == "pipelines.actions.githubusercontent.com"
    ]
    assert len(blob_headers) == 1 and not any(k.lower() == "authorization" for k in blob_headers[0])
    assert ledger["runs"] == [{"run_id": 9001, "event": "push", "branch": "main", "completed_at": "2027-01-02T00:50:00Z",
                               "changed": [], "failed": [["tests/test_part_4.py", "test_2"]]}]


@pytest.mark.parametrize("status,headers,expected_reason,max_expected_calls", [
    (503, {}, "http_503", 8),
    (429, {"X-RateLimit-Remaining": "0"}, "rate_limited", 1),
    (403, {"X-RateLimit-Remaining": "0"}, "rate_limited", 1),
    (429, {"Retry-After": "120"}, "rate_limited", 1),
])
def test_fetch_shared_ledger_degrades_gracefully_on_503_429_and_rate_limit(
    status, headers, expected_reason, max_expected_calls, tmp_path, monkeypatch,
):
    now = datetime(2027, 1, 2, 1, 0, 0, tzinfo=UTC)
    existing = {"version": 1, "runs": [{"run_id": 8001, "event": "push", "branch": "main",
                                        "completed_at": "2027-01-02T00:40:00Z", "failed": [["tests/test_part_6.py", "test_0"]]}]}

    class FailingOpener:
        def open(self, req, timeout=None):
            raise _http_error(req.full_url, status, headers=headers)

    ledger = ci_first_stage.fetch_shared_ledger(
        "o/r", token="tok", existing=existing, now=now, opener=FailingOpener(), sleep=lambda _: None, monotonic=lambda: 0.0,
    )
    assert ledger["meta"]["degraded_reason"] == expected_reason and ledger["meta"]["api_calls"] <= max_expected_calls
    assert [run["run_id"] for run in ledger["runs"]] == [8001]

    capped = ci_first_stage.fetch_shared_ledger(
        "o/r", token="tok", existing=existing, now=now, max_api_calls=2, opener=FailingOpener(), sleep=lambda _: None, monotonic=lambda: 0.0,
    )
    assert capped["meta"]["api_calls"] <= 2

    out = tmp_path / "ledger.json"
    out.write_text("{corrupt json", encoding="utf-8")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert ci_first_stage.main(["fetch-ledger", "--output", str(out), "--repo", "o/r"]) == 0
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["runs"] == [] and written["meta"]["degraded_reason"] == "missing_token"


def test_fork_pr_safety_skips_api_and_filters_fork_runs(tmp_path):
    now = datetime(2027, 1, 2, 1, 0, 0, tzinfo=UTC)
    existing = {"version": 1, "runs": [{"run_id": 7001, "event": "push", "branch": "main",
                                        "completed_at": "2027-01-02T00:30:00Z", "failed": [["tests/test_part_1.py", "test_0"]]}]}

    class ForbiddenOpener:
        def open(self, req, timeout=None):
            raise AssertionError("Fork PR must never make GitHub API calls")

    fork_event = tmp_path / "fork.json"
    fork_event.write_text(json.dumps({"pull_request": {"head": {"repo": {"id": 999, "fork": True}}, "base": {"repo": {"id": 100}}}}), encoding="utf-8")
    deleted_event = tmp_path / "deleted.json"
    deleted_event.write_text(json.dumps({"pull_request": {"head": {"repo": None}, "base": {"repo": {"id": 100}}}}), encoding="utf-8")
    corrupt_event = tmp_path / "corrupt.json"
    corrupt_event.write_text("{bad", encoding="utf-8")

    for kwargs in ({"is_fork": True}, {"head_repository_id": "999", "base_repository_id": "100"},
                   {"event_path": fork_event}, {"event_path": deleted_event}, {"event_path": corrupt_event}):
        ledger = ci_first_stage.fetch_shared_ledger("o/r", token="tok", existing=existing, now=now, opener=ForbiddenOpener(), **kwargs)
        assert ledger["meta"]["api_calls"] == 0 and ledger["meta"]["degraded_reason"] == "fork_pr"
        assert [run["run_id"] for run in ledger["runs"]] == [7001]

    requested_runs = []

    class FilterForkRunsOpener:
        def open(self, req, timeout=None):
            url = req.full_url
            if "event=push" in url:
                return _FakeHTTPResponse(b'{"workflow_runs":[]}')
            if "event=pull_request" in url:
                return _FakeHTTPResponse(json.dumps({"workflow_runs": [
                    {"id": 501, "event": "pull_request", "head_branch": "evil-fork", "conclusion": "failure",
                     "updated_at": "2027-01-02T00:55:00Z", "repository": {"id": 100, "full_name": "o/r"},
                     "head_repository": {"id": 999, "full_name": "attacker/r", "fork": True}},
                    {"id": 502, "event": "pull_request", "head_branch": "deleted-fork", "conclusion": "failure",
                     "updated_at": "2027-01-02T00:54:00Z", "repository": {"id": 100, "full_name": "o/r"}, "head_repository": None},
                    {"id": 503, "event": "pull_request", "head_branch": "same-repo-pr", "conclusion": "failure",
                     "updated_at": "2027-01-02T00:53:00Z", "repository": {"id": 100, "full_name": "o/r"},
                     "head_repository": {"id": 100, "full_name": "o/r", "fork": False}},
                ]}).encode())
            if "/actions/runs/" in url and "/artifacts" in url:
                requested_runs.append(url)
                return _FakeHTTPResponse(json.dumps({"artifacts": [{
                    "name": "failed-nodeids-1-tests-1", "expired": False,
                    "archive_download_url": "https://api.github.com/repos/o/r/actions/artifacts/503/zip",
                }]}).encode())
            if "/actions/artifacts/503/zip" in url:
                return _FakeHTTPResponse(_zip_bytes({"failed-nodeids-tests-1.txt": "tests/test_part_9.py::test_1\n"}))
            raise AssertionError(f"Unexpected URL: {url}")

    safe = ci_first_stage.fetch_shared_ledger(
        "o/r", token="tok", base_repository_id="100", now=now, opener=FilterForkRunsOpener(), sleep=lambda _: None, monotonic=lambda: 0.0,
    )
    assert [run["run_id"] for run in safe["runs"]] == [503]
    assert len(requested_runs) == 1 and "/runs/503/artifacts" in requested_runs[0]


def test_tier0_canary_budget_enforcement_and_deterministic_ordering(checkout):
    now = datetime(2027, 1, 2, 1, 0, 0, tzinfo=UTC)
    history = history_of(checkout, seconds=10)
    history["files"]["tests/test_part_0.py"]["items"]["test_0"] = 46.0
    history["files"]["tests/test_part_0.py"]["items"]["test_1"] = 61.0
    heavy_runs = [
        {"run_id": 3000 + i, "event": "pull_request", "branch": f"pr-{i}",
         "completed_at": (now - timedelta(minutes=5 + i)).isoformat().replace("+00:00", "Z"),
         "failed": [[f"tests/test_part_{i}.py", f"test_{k}"] for k in range(5)]}
        for i in range(1, 15)
    ] + [{"run_id": 3999, "event": "push", "branch": "main", "completed_at": "2027-01-02T00:58:00Z",
          "failed": [["tests/test_part_0.py", "test_0"], ["tests/test_part_0.py", "test_1"],
                     ["tests/test_browser_page.py", "test_page_0"]]}]
    changed, sel, edited = {CHANGED, "tests/test_part_39.py"}, dict.fromkeys(checkout.tests, "full"), ci_select_tests.words("minimum_rest_hours")

    shards_a = ci_first_stage.plan_canary(sel, changed, edited, {"version": 1, "runs": heavy_runs}, checkout, history, ci_select_tests.words, 4, max_seconds=45, max_shards=2, now=now)
    shards_b = ci_first_stage.plan_canary(sel, changed, edited, {"version": 1, "runs": list(reversed(heavy_runs))}, checkout, history, ci_select_tests.words, 4, max_seconds=45, max_shards=2, now=now)
    assert json.dumps(shards_a) == json.dumps(shards_b) and 1 <= len(shards_a) <= 2
    assert all(shard["full_seconds"] <= 45 * 4 for shard in shards_a)
    selected_45 = {arg for shard in shards_a for arg in shard["full"]}
    assert "tests/test_part_0.py::test_0" not in selected_45 and "tests/test_part_0.py::test_1" not in selected_45
    assert any(arg.startswith("tests/test_part_39.py::") for arg in selected_45)
    assert "tests/test_browser_page.py::test_page_0" in selected_45

    shards_60 = ci_first_stage.plan_canary(sel, changed, edited, {"version": 1, "runs": heavy_runs}, checkout, history, ci_select_tests.words, 4, max_seconds=120, max_shards=2, now=now)
    assert all(shard["full_seconds"] <= 60 * 4 for shard in shards_60)
    selected_60 = {arg for shard in shards_60 for arg in shard["full"]}
    assert "tests/test_part_0.py::test_0" in selected_60 and "tests/test_part_0.py::test_1" not in selected_60

    one_shard = ci_first_stage.plan_canary(sel, changed, edited, {"version": 1, "runs": heavy_runs}, checkout, history, ci_select_tests.words, 4, max_seconds=45, max_shards=1, now=now)
    assert len(one_shard) == 1

    py_only_ledger = {"version": 1, "runs": [{"run_id": 4001, "event": "push", "branch": "main",
                                              "completed_at": "2027-01-02T00:55:00Z", "failed": [["tests/test_part_5.py", "test_0"]]}]}
    py_only = ci_first_stage.plan_canary(sel, {CHANGED}, edited, py_only_ledger, checkout, history, ci_select_tests.words, 4, max_seconds=45, max_shards=2, now=now)
    assert {shard["bucket"] for shard in py_only} == {"tests"}


def test_base_zero_catch_vs_head_ten_of_ten_shared_ledger_canary(tmp_path):
    """Exact #6480 base-failure (0/10) vs shared-ledger Tier 0 Canary head-pass (10/10) proof."""
    gen_test = ("tests/test_generation_sequence.py", "test_active_step_checks_all_applied_links_in_batches")
    css_test = ("tests/test_css_has_selector_guard.py", "test_no_new_has_before_subject_selectors_introduced")
    wb_test = ("tests/test_browser_rules_workbench.py", "test_a_rule_on_the_week_opens_its_details_beside_it")
    files = {
        CHANGED: "def minimum_rest_hours():\n    return 11\n", "tests/conftest.py": "",
        gen_test[0]: f"def {gen_test[1]}():\n    pass\n", css_test[0]: f"def {css_test[1]}():\n    pass\n",
        wb_test[0]: f"def {wb_test[1]}():\n    pass\n",
        **{f"tests/test_unrelated_{i}.py": f"def test_ok_{i}():\n    assert minimum_rest_hours() == 11\n" for i in range(40)},
    }
    repo = write(tmp_path / "checkout", files)
    history = history_of(repo, seconds=12)
    history["files"][gen_test[0]] = {"seconds": 3.86, "items": {gen_test[1]: 3.86}}
    history["files"][css_test[0]] = {"seconds": 0.21, "items": {css_test[1]: 0.21}}
    history["files"][wb_test[0]] = {"seconds": 10.96, "items": {wb_test[1]: 10.96}}

    now, shared_dir = datetime(2027, 1, 2, 1, 0, 0, tzinfo=UTC), tmp_path / "failed-before"
    ci_first_stage.write_ledger(shared_dir / ci_first_stage.LEDGER_FILENAME, ci_first_stage.merge_ledger((), [
        {"run_id": 1, "event": "push", "branch": "main", "completed_at": "2027-01-02T00:50:00Z", "failed": [list(gen_test)]},
        {"run_id": 2, "event": "push", "branch": "main", "completed_at": "2027-01-02T00:40:00Z", "failed": [list(css_test)]},
        {"run_id": 3, "event": "push", "branch": "main", "completed_at": "2027-01-02T00:35:00Z", "failed": [list(wb_test)]},
    ], now=now))
    trial_failures = [[css_test], [css_test, wb_test], [gen_test], [gen_test], [gen_test],
                      [gen_test], [gen_test, wb_test], [wb_test], [gen_test], [gen_test, wb_test]]
    selection, edited = dict.fromkeys(repo.tests, "full"), ci_select_tests.words("minimum_rest_hours")

    base_catches, head_catches = 0, 0
    for idx, actual in enumerate(trial_failures):
        base_shards = ci_first_stage.plan(2, selection, {CHANGED}, edited, None, repo, history, ci_select_tests.words, 4, now=now, branch=f"pr-{idx}")
        base_args = {arg for shard in base_shards for arg in shard["full"]}
        base_catches += int(any(f"{path}::{name}" in base_args for path, name in actual))

        head_shards = ci_first_stage.plan(2, selection, {CHANGED}, edited, shared_dir, repo, history, ci_select_tests.words, 4, now=now, branch=f"pr-{idx}")
        assert 1 <= len(head_shards) <= 2 and all(shard["full_seconds"] <= 45 * 4 for shard in head_shards)
        head_args = {arg for shard in head_shards for arg in shard["full"]}
        head_catches += int(any(f"{path}::{name}" in head_args for path, name in actual))
    assert base_catches == 0 and head_catches == 10


def test_is_fork_pr_fails_closed_on_missing_or_incomplete_event_payload(tmp_path):
    assert ci_first_stage.is_fork_pr(event_path=tmp_path / "missing-event.json") is True
    assert ci_first_stage.is_fork_pr(event_path=tmp_path) is True

    incomplete_payloads = [
        {"pull_request": None},
        {"pull_request": "unexpected"},
        {"pull_request": {}},
        {"pull_request": {"head": {"repo": {"id": 100, "fork": False}}, "base": {"repo": None}}},
        {"pull_request": {"head": {"repo": {"fork": False}}, "base": {"repo": {"id": 100}}}},
        {"pull_request": {"head": {"repo": {"id": 100, "fork": False}}, "base": {"repo": {}}}},
        {"pull_request": {"head": {"repo": {"id": 100, "fork": True}}, "base": {"repo": {"id": 100}}}},
    ]
    for idx, payload in enumerate(incomplete_payloads):
        path = tmp_path / f"incomplete_{idx}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        assert ci_first_stage.is_fork_pr(event_path=path) is True, payload

    same_repo_event = tmp_path / "same_repo.json"
    same_repo_event.write_text(json.dumps({
        "pull_request": {"head": {"repo": {"id": 100, "fork": False}}, "base": {"repo": {"id": 100}}},
    }), encoding="utf-8")
    assert ci_first_stage.is_fork_pr(event_path=same_repo_event) is False

    push_event = tmp_path / "push.json"
    push_event.write_text(json.dumps({"ref": "refs/heads/main"}), encoding="utf-8")
    assert ci_first_stage.is_fork_pr(event_path=push_event) is False
    assert ci_first_stage.is_fork_pr(event_path=None) is False
    assert ci_first_stage.is_fork_pr(event_path="") is False


def test_fetch_shared_ledger_never_sends_auth_to_arbitrary_archive_host_and_filters_incomplete_runs():
    now = datetime(2027, 1, 2, 1, 0, 0, tzinfo=UTC)
    calls = []
    zip_payload = _zip_bytes({"failed-nodeids-tests-1.txt": "tests/test_part_4.py::test_2\n"})

    class MixedRunsOpener:
        def open(self, req, timeout=None):
            url = req.full_url
            calls.append((url, dict(req.header_items())))
            if "event=push" in url:
                return _FakeHTTPResponse(b'{"workflow_runs":[]}')
            if "event=pull_request" in url:
                return _FakeHTTPResponse(json.dumps({"workflow_runs": [
                    # Malformed run IDs should be skipped cleanly.
                    {"event": "pull_request", "conclusion": "failure", "updated_at": "2027-01-02T00:59:00Z",
                     "repository": {"id": 100}, "head_repository": {"id": 100, "full_name": "o/r", "fork": False}},
                    {"id": "not-an-int", "event": "pull_request", "conclusion": "failure", "updated_at": "2027-01-02T00:58:00Z",
                     "repository": {"id": 100}, "head_repository": {"id": 100, "full_name": "o/r", "fork": False}},
                    {"id": True, "event": "pull_request", "conclusion": "failure", "updated_at": "2027-01-02T00:57:00Z",
                     "repository": {"id": 100}, "head_repository": {"id": 100, "full_name": "o/r", "fork": False}},
                    # Missing or non-string full_name must fail closed.
                    {"id": 601, "event": "pull_request", "conclusion": "failure", "updated_at": "2027-01-02T00:56:00Z",
                     "repository": {"id": 100}, "head_repository": {"id": 100, "fork": False}},
                    {"id": 602, "event": "pull_request", "conclusion": "failure", "updated_at": "2027-01-02T00:55:00Z",
                     "repository": {"id": 100}, "head_repository": {"id": 100, "full_name": 123, "fork": False}},
                    # Missing head_repository.id when base repo ID is set must fail closed.
                    {"id": 603, "event": "pull_request", "conclusion": "failure", "updated_at": "2027-01-02T00:54:00Z",
                     "repository": {"id": 100}, "head_repository": {"full_name": "o/r", "fork": False}},
                    {"id": 604, "event": "pull_request", "conclusion": "failure", "updated_at": "2027-01-02T00:53:00Z",
                     "repository": {}, "head_repository": {"full_name": "o/r", "fork": False}},
                    # Valid same-repo PR run (case-insensitive full_name, matching ID).
                    {"id": 605, "event": "pull_request", "head_branch": "ok-pr", "conclusion": "failure",
                     "updated_at": "2027-01-02T00:52:00Z", "repository": {"id": 100},
                     "head_repository": {"id": 100, "full_name": "O/R", "fork": False}},
                ]}).encode())
            if "/actions/runs/605/artifacts" in url:
                return _FakeHTTPResponse(json.dumps({"artifacts": [{
                    "name": "failed-nodeids-1-tests-1", "expired": False,
                    "archive_download_url": "https://evil.example.com/repos/o/r/artifacts/605/zip",
                }]}).encode())
            if url == "https://evil.example.com/repos/o/r/artifacts/605/zip":
                return _FakeHTTPResponse(zip_payload)
            raise AssertionError(f"Unexpected URL: {url}")

    ledger = ci_first_stage.fetch_shared_ledger(
        "o/r", token="secret-token", base_repository_id="100", now=now,
        opener=MixedRunsOpener(), sleep=lambda _: None, monotonic=lambda: 0.0,
    )
    assert [run["run_id"] for run in ledger["runs"]] == [605]
    evil_calls = [h for url, h in calls if urllib.parse.urlsplit(url).netloc == "evil.example.com"]
    assert len(evil_calls) == 1 and not any(k.lower() == "authorization" for k in evil_calls[0])
    api_calls = [h for url, h in calls if urllib.parse.urlsplit(url).netloc == "api.github.com"]
    assert api_calls and all(any(k.lower() == "authorization" for k in h) for h in api_calls)


def test_corrupt_deflate_zip_http_exception_and_http_error_close_degrade_gracefully():
    # Craft a zip whose compressed deflate payload triggers zlib.error on read().
    good_zip = bytearray(_zip_bytes({"failed-nodeids-tests-1.txt": "tests/test_part_1.py::test_0\n" * 20}))
    with zipfile.ZipFile(io.BytesIO(good_zip)) as archive:
        info = archive.infolist()[0]
        data_offset = info.header_offset + 30 + len(info.filename.encode("utf-8")) + len(info.extra)
        good_zip[data_offset:data_offset + info.compress_size] = b"\xff" * info.compress_size
    assert ci_first_stage._extract_failed_from_zip(bytes(good_zip)) == set()

    # http.client.HTTPException (e.g. RemoteDisconnected) degrades cleanly to network_error.
    now = datetime(2027, 1, 2, 1, 0, 0, tzinfo=UTC)

    class DisconnectingOpener:
        def open(self, req, timeout=None):
            raise http.client.RemoteDisconnected("Remote end closed connection without response")

    degraded = ci_first_stage.fetch_shared_ledger(
        "o/r", token="tok", now=now, max_retries=1, opener=DisconnectingOpener(),
        sleep=lambda _: None, monotonic=lambda: 0.0,
    )
    assert degraded["meta"]["degraded_reason"] == "network_error" and degraded["runs"] == []

    # HTTPError handles must be closed after reading.
    errors = []

    class TrackingHTTPErrorOpener:
        def open(self, req, timeout=None):
            err = _http_error(req.full_url, 500, body=b"boom")
            errors.append(err)
            raise err

    ci_first_stage.fetch_shared_ledger(
        "o/r", token="tok", now=now, max_retries=0, opener=TrackingHTTPErrorOpener(),
        sleep=lambda _: None, monotonic=lambda: 0.0,
    )
    assert errors and all(err.fp.closed for err in errors)

    # Trailing newline in node path/name must be rejected (\Z, not $).
    assert ci_first_stage._valid_node_pair(("tests/test_part_1.py\n", "test_0")) is None
    assert ci_first_stage._valid_node_pair(("tests/test_part_1.py", "test_0\n")) is None
