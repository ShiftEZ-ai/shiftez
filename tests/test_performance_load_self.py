"""The self-contained load run: its target guard, its correctness ledger, its report, and one real smoke run."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import httpx
import pytest

from scripts import performance_load_self as load
from scripts.performance_load_200 import SafetyRefusal, _require_https_origin, percentile

ROOT = Path(__file__).resolve().parents[1]
OWN = "http://127.0.0.1:4321"


def running(code=None):
    return SimpleNamespace(poll=lambda: code, pid=os.getpid())


@pytest.mark.parametrize("url", [
    "http://rota.example.test:4321/", "http://192.0.2.10:4321/", "http://10.0.0.5:4321/", "http://0.0.0.0:4321/",
    "http://127.0.0.1.example.test:4321/", "http://[::1]:4321/", "http://localhost:4321/", "http://127.0.0.1:4322/",
    "http://127.0.0.1/", "https://127.0.0.1:4321/", "https://rota.example.test/", "http://user:secret@127.0.0.1:4321/",
    "http://127.0.0.1:4321@rota.example.test/",
])
def test_only_the_loopback_port_this_run_opened_is_a_target(url):
    instance = load.OwnedInstance(OWN, [running(), running()])
    instance.require(OWN + "/api/home")
    with pytest.raises(SafetyRefusal):
        instance.require(url)


@pytest.mark.parametrize("origin,processes", [
    ("http://rota.example.test:8000", [running()]), ("https://rota.example.test", [running()]),
    ("http://127.0.0.1", [running()]), (OWN, []), (OWN, [running(), running(1)]),
])
def test_an_instance_needs_a_loopback_port_and_live_processes_of_this_run(origin, processes):
    with pytest.raises(SafetyRefusal):
        load.OwnedInstance(origin, processes)


def test_a_refused_target_never_reaches_the_network():
    async def scenario():
        run = load.Run(load.OwnedInstance(OWN, [running()]), load.PROFILES["smoke"])
        user = load.User(run, "load-staff-0", "unused")
        sent = []
        user.client._transport = httpx.MockTransport(lambda request: sent.append(request) or httpx.Response(200, json={}))
        try:
            assert (await user.call("home", "GET", "/api/home")).status_code == 200
            with pytest.raises(SafetyRefusal):
                await user.call("home", "GET", "http://rota.example.test/api/home")
        finally:
            await user.client.aclose()
        return [str(request.url) for request in sent]

    assert asyncio.run(scenario()) == [OWN + "/api/home"]


@pytest.mark.parametrize("url", [None, "", "postgresql+psycopg://user@db.example.test/rota", "postgresql+psycopg://user@192.0.2.10/rota"])
def test_the_database_must_be_on_this_machine(url, monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("TEST_POSTGRES_URL", raising=False)
    if url is not None:
        monkeypatch.setenv("TEST_POSTGRES_URL", url)
    assert load.main(["--out", str(tmp_path / "out")]) == 2
    assert capsys.readouterr().err.startswith("REFUSED: ")
    assert not (tmp_path / "out").exists()


def test_the_run_accepts_no_address_and_the_deployed_harness_still_refuses_plain_http():
    with pytest.raises(SystemExit):
        load.main(["--base-url", OWN])
    for url in (OWN, "http://localhost", "http://rota.example.test"):
        with pytest.raises(SafetyRefusal):
            _require_https_origin(url)


def test_percentiles_interpolate_between_ranks():
    values = [float(n) for n in range(100, 0, -1)]
    assert [percentile(values, q) for q in (0.5, 0.95, 0.99, 1.0)] == [50.5, 95.05, 99.01, 100.0]
    assert percentile([7.0], 0.99) == 7.0
    assert percentile([], 0.5) is None


def test_the_ledger_finds_lost_extra_changed_and_doubly_accepted_writes():
    first, second = ("a", "b", ()), ("a", "b", ("person",))
    ledger = load.Ledger()
    ledger.record("one", 1, 2, first)
    ledger.record("two", 2, 3, first)
    ledger.record("one", 4, 5, second)
    ledger.record("one", 3, 4, first)  # A slower reply about an older edit
    ledger.record("two", 5, 6, None)
    assert ledger.problems({"one": second}) == []
    assert ledger.problems({}) == ["1 acknowledged duties are missing"]
    assert ledger.problems({"one": first}) == ["1 duties do not hold their last acknowledged edit"]
    assert ledger.problems({"one": second, "two": first}) == ["1 stored duties were never acknowledged or were removed"]
    ledger.record("three", 5, 7, None)
    assert ledger.problems({"one": second}) == ["1 rota revisions were replaced by more than one accepted write"]


def test_growth_compares_the_start_and_end_of_a_steady_period():
    assert load.growth([100.0] * 14) is None
    assert load.growth([100.0] * 30) == {"first": 100.0, "last": 100.0, "growing": False}
    assert load.growth([100.0 + n * 5 for n in range(30)])["growing"]
    assert not load.growth([1] * 15 + [3] * 15)["growing"]  # A few connections more are not a leak.


def finished_run():
    run = load.Run(load.OwnedInstance(OWN, [running()]), load.PROFILES["soak"])
    run.calls = [load.Call(name, 200, 10.0, True) for name in load.REQUIRED_WORK]
    run.calls += [load.Call("home: /api/home", 200, float(ms), True) for ms in range(20, 101, 10)]
    run.calls.append(load.Call("save duty: shift.update", 409, 30.0, True))
    run.jobs = [{"job": name, "status": "succeeded", "solver_status": None, "seconds": 2.0, "during_load": True}
                for name in ("auto-schedule", "final rota check")]
    return run


def report_of(run):
    sampler = SimpleNamespace(error=None, steady_from=0, steady_until=100, samples=[
        {"at": n, "api_memory_mb": 200.0 + 5 * n, "worker_memory_mb": 90.0, "database_connections": 9, "queued_jobs": 0,
         "queued_notices": 1} for n in range(30)])
    return load.build_report("soak", run.profile, run, 10.0, len(run.calls), sampler)


def test_the_report_names_each_endpoint_and_server_peak():
    report = report_of(finished_run())
    assert report["passed"] and report["failures"] == {}
    assert report["endpoints"]["home: /api/home"] == {"requests": 10, "p50_ms": 55.0, "p95_ms": 95.5, "p99_ms": 99.1,
        "errors": 0, "error_rate": 0.0, "expected_refusals": 0, "requests_per_second": 1.0}
    edits = report["endpoints"]["save duty: shift.update"]
    assert (edits["expected_refusals"], edits["errors"]) == (1, 0)
    assert report["server"]["api_memory_mb"]["peak"] == 345.0
    assert report["server"]["api_memory_mb"]["steady"]["growing"] and not report["server"]["worker_memory_mb"]["steady"]["growing"]
    table = load.markdown(report)
    assert "| home: /api/home | 10 | 55 | 96 | 99 | 0.0% | 0 | 1.0 |" in table
    assert "| api memory mb | 345 | 222.5 to 322.5 (GROWING) |" in table
    json.dumps(report)


@pytest.mark.parametrize("status,body,failed", [
    (200, {}, False), (409, {"error": {"code": "STALE_REVISION"}}, False), (409, {"error": {"code": "OTHER"}}, True),
    (429, {"error": {"code": "RATE_LIMITED"}}, True), (500, {}, True), (503, {"error": {"code": "STALE_REVISION"}}, True),
    (200, {"name": "Second organisation clinic"}, True),
])
def test_server_faults_refusals_and_foreign_data_fail_the_run_but_slow_replies_do_not(status, body, failed):
    async def scenario():
        run = finished_run()
        user = load.User(run, "load-staff-0", "unused", foreign=("Second organisation ",))
        user.client._transport = httpx.MockTransport(lambda request: httpx.Response(status, json=body))
        try:
            await user.call("save duty: shift.update", "GET", "/api/home", allowed={"STALE_REVISION"})
        finally:
            await user.client.aclose()
        run.calls[-1].ms = 60_000.0
        return report_of(run)

    assert asyncio.run(scenario())["passed"] is not failed


def test_a_run_that_skipped_work_fails():
    run = finished_run()
    run.calls = [call for call in run.calls if call.name != "swap: accept"]
    run.jobs[0]["status"] = "failed"
    assert list(report_of(run)["failures"]) == ["the run did not exercise: swap: accept, auto-schedule"]


def test_memory_covers_the_children_of_each_process():
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        totals = load.process_memory({"parent": os.getpid(), "child": child.pid})
        assert totals["parent"] > totals["child"] > 0
    finally:
        child.communicate(b"\n")


@pytest.mark.postgres
def test_smoke_profile_finds_no_lost_writes_or_server_faults(tmp_path, capfd):
    """Real API, worker and PostgreSQL. It serves apps/web/dist, and takes about two minutes on a hosted runner."""
    started = time.monotonic()
    done = subprocess.run([sys.executable, "-m", "scripts.performance_load_self", "--profile", "smoke", "--out", str(tmp_path)],
                          cwd=ROOT, env={**os.environ, "ROTA_ALLOW_TEST_ROLES": "yes"}, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout[-6000:] + done.stderr[-3000:]
    report = json.loads((tmp_path / "smoke.json").read_text(encoding="utf-8"))
    assert report["passed"] and report["correctness"]["accepted_duty_writes"] > 0 and report["correctness"]["swaps_checked"] > 0
    with capfd.disabled():  # Keep the numbers in the job log, also from an xdist worker.
        print(f"\n{(tmp_path / 'smoke.md').read_text(encoding='utf-8')}\n{time.monotonic() - started:.0f} s in all", file=sys.stderr)


@pytest.mark.postgres
def test_temporary_department_size_seeding(tmp_path, capfd):
    code = ("from pathlib import Path; from scripts import performance_load_self as l;"
            "l.PROFILES['dept'] = l.Profile((4,), 30, 4.0, 2, 1, 'department', search_minutes=1, watch_growth=True);"
            f"r = l.run_profile('dept', Path({str(tmp_path)!r})); print(l.markdown(r)); raise SystemExit(0 if r['passed'] else 1)")
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env={**os.environ, "ROTA_ALLOW_TEST_ROLES": "yes"},
                          capture_output=True, text=True)
    with capfd.disabled():
        print("\nDEPT\n" + done.stdout[-6000:], file=sys.stderr)
    assert done.returncode == 0, done.stdout[-6000:] + done.stderr[-3000:]
