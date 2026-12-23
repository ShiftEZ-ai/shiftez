"""The self-contained load run: its target guard, its correctness ledger, its report, and one real smoke run."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from scripts import performance_load_self as load
from scripts.performance_load_200 import SafetyRefusal, _require_https_origin, percentile

ROOT = Path(__file__).resolve().parents[1]
OWN = "http://127.0.0.1:4321"
MACHINE = {"processor": "Synthetic CPU", "processors": 4, "alone_seconds": 0.26, "together_seconds": 0.5}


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
        run = load.Run(load.OwnedInstance(OWN, [running()]), load.NORMAL_DAY)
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


def finished_run(searching=False):
    run = load.Run(load.OwnedInstance(OWN, [running()]), load.NORMAL_DAY, searching)
    run.steady_from, run.steady_until = 100.0, 110.0
    run.calls = [load.Call(name, 200, 10.0, True, 101.0) for name in load.REQUIRED_WORK]
    run.calls += [load.Call("home: /api/home", 200, float(ms), True, 102.0) for ms in range(20, 101, 10)]
    run.calls.append(load.Call("home: /api/home", 200, 9000.0, True, 50.0))  # Before everybody had signed in
    run.calls.append(load.Call("save duty: shift.update", 409, 30.0, True, 103.0))
    run.jobs = [{"job": name, "status": "succeeded", "solver_status": None, "seconds": 2.0, "during_load": True}
                for name in ("auto-schedule", "final rota check")]
    return run


def report_of(run, commands=(), **searches):
    sampler = SimpleNamespace(error=None, waits=[], samples=[
        {"at": 80 + n, "api_memory_mb": 200.0 + 5 * n, "worker_memory_mb": 90.0, "database_connections": 9, "queued_jobs": 0,
         "queued_notices": 1} for n in range(40)])
    run.steady_from, run.steady_until = 80.0, 110.0
    return load.build_report("ramp", load.PROFILES["ramp" if searches else "soak"], {"normal_day": run, **searches}, sampler, list(commands), MACHINE)


def test_the_report_names_each_endpoint_and_server_peak():
    report = report_of(finished_run())
    assert report["passed"] and report["failures"] == {} and report["breaking_point"] is None and report["saturation"] is None
    assert report["endpoints"]["home: /api/home"] == {"requests": 10, "p50_ms": 55.0, "p95_ms": 95.5, "p99_ms": 99.1,
        "errors": 0, "error_rate": 0.0, "expected_refusals": 0, "requests_per_second": 0.33}
    edits = report["endpoints"]["save duty: shift.update"]
    assert (edits["expected_refusals"], edits["errors"]) == (1, 0)
    assert report["server"]["api_memory_mb"]["peak"] == 350.0  # Nothing after the normal day counts.
    assert report["server"]["api_memory_mb"]["steady"]["growing"] and not report["server"]["worker_memory_mb"]["steady"]["growing"]
    table = load.markdown(report)
    assert "| home: /api/home | 10 | 55 | 96 | 99 | 0.0% | 0 | 0.33 |" in table
    assert "| api memory mb | 350 | 222.5 to 327.5 (GROWING) |" in table
    assert "Machine: 4 x Synthetic CPU, usual machine (0.26 s)" in table and "Load test: ramp: passed" in table
    assert "200 staff open a page about every 60 s, and about every 30 s in one busy spell of 180 s" in table
    assert "Breaking point" not in table and "Saturation" not in table
    json.dumps(report)


LOG = [
    ("one", 101.0, "command_handler_started", {"command_kind": "shift.create", "threadpool_wait_ms": 100.0}),
    # A small write beside the command, which counts it for the rate limit
    ("one", 101.1, "write_attempt_started", {}), ("one", 101.1, "write_lock_acquired", {"lock_wait_ms": 9.0}),
    ("one", 101.1, "write_phase_completed", {"phase": "operation", "phase_wait_ms": 7.0}),
    ("one", 103.0, "write_attempt_started", {"command_kind": "shift.create"}), ("one", 103.0, "write_connection_acquired", {"command_kind": "shift.create", "pool_wait_ms": 50.0}),
    ("one", 104.0, "write_lock_acquired", {"command_kind": "shift.create", "lock_wait_ms": 1000.0}),
    ("one", 104.4, "write_phase_completed", {"command_kind": "shift.create", "phase": "operation", "phase_wait_ms": 400.0}),
    ("one", 104.5, "write_phase_completed", {"command_kind": "shift.create", "phase": "commit", "phase_wait_ms": 100.0}),
    ("one", 104.5, "write_phase_completed", {"command_kind": "shift.create", "phase": "cleanup", "phase_wait_ms": 1.0}),
    ("one", 104.6, "http_request", {"status": 200, "duration_ms": 3700.0}),
    ("two", 102.0, "command_handler_started", {"command_kind": "shift.update", "threadpool_wait_ms": 1.0}),
    ("two", 104.9, "database_wait_timeout", {"error_code": "55P03", "phase": "statement"}),
    ("two", 105.0, "http_request", {"status": 503, "duration_ms": 3001.0}),
    ("three", 105.0, "command_handler_started", {"command_kind": "swap.offer", "threadpool_wait_ms": 1.0}),
    ("three", 105.0, "write_attempt_started", {"command_kind": "swap.offer"}), ("three", 105.0, "write_lock_acquired", {"command_kind": "swap.offer", "lock_wait_ms": 0.0}),
    ("three", 107.0, "write_phase_completed", {"command_kind": "swap.offer", "phase": "operation", "phase_wait_ms": 2000.0}),
    ("three", 107.0, "http_request", {"status": 200, "duration_ms": 2001.0}),
]


def test_the_server_log_shows_where_the_time_of_a_save_goes(tmp_path):
    lines = [json.dumps({"ts": datetime.fromtimestamp(at, timezone.utc).isoformat(), "message": message, "correlation_id": key, **fields})
             for key, at, message, fields in LOG]
    (tmp_path / "server.log").write_text("\n".join(["not JSON", '{"correlation_id": 1', *lines]), encoding="utf-8")
    times = load.save_times(load.command_times(tmp_path / "server.log"), 100.0, 110.0)
    assert times == {"stored": 1, "timed_out": {"preparing": 1}, "write_lock_held": {"swap": 0.2, "shift": 0.05},
                     "average_ms": {"queue_ms": 150, "prepare_ms": 2000, "lock_wait_ms": 1000, "lock_held_ms": 500, "other_ms": 50}}
    assert load.save_times([], 100.0, 110.0)["average_ms"] == {}
    gave_up = {command["kind"]: command.get("gave_up") for command in load.command_times(tmp_path / "server.log")}
    assert gave_up == {"shift.create": None, "shift.update": pytest.approx(104.9), "swap.offer": None}


def test_a_failed_run_keeps_a_short_server_log_without_sign_in_secrets(tmp_path):
    row = lambda **fields: json.dumps({"level": "INFO", "message": "http_request", "duration_ms": 10.0, **fields}) + "\n"
    kept = [row(level="WARNING", message="write_lock_wait"), row(level="ERROR"), row(duration_ms=3000.0), "Traceback (most recent call last):\n"]
    source, short = tmp_path / "server.log", tmp_path / "failed/server.log"
    source.write_text("".join(["INFO:     Started server process [1]\n", row(), row(message="write_phase_started"), *kept]), encoding="utf-8")
    assert load.shorten_log(source, short, {"synthetic-session"}) and short.read_text(encoding="utf-8") == "".join(kept)
    # Even a line that would be dropped counts: the product must never log it.
    source.write_text("".join([*kept, row(path="/api/home?session=synthetic-session")]), encoding="utf-8")
    assert not load.shorten_log(source, short, {"synthetic-session"}) and not short.exists()


def breaking_run():
    run = finished_run(searching=True)
    save = lambda status, at, ms=1000.0: load.Call("save duty: shift.create", status, ms, status == 200, at)
    run.calls = [save(200, 101.0), save(200, 102.0), save(200, 106.0), save(503, 107.0, 5000.0), save(None, 108.0, 60000.0)]
    run.steps = [(1, 100.0, 105.0), (2, 105.0, 110.0)]
    return run


def test_saturation_reports_where_home_is_slow_and_the_server_too_busy():
    full = finished_run(searching=True)
    home = lambda status, at, ms: load.Call("home: /api/home", status, ms, status == 200, at)
    full.calls = [home(200, 101.0, 100.0), load.Call("save duty: shift.create", 200, 50.0, True, 101.5), home(200, 106.0, 3000.0),
                  home(200, 107.0, 3000.0), home(503, 112.0, 5000.0)]
    full.pages, full.steps = [101.0, 101.5, 106.0, 107.0, 108.0], [(3, 100.0, 105.0), (6, 105.0, 110.0), (12, 110.0, 115.0)]
    full.fail("home: /api/home: HTTP 503 DATABASE_READ_TIMEOUT", capacity=True)
    report = report_of(finished_run(), saturation=full)
    part = report["saturation"]
    assert report["passed"] and part["passed"] and report["breaking_point"] is None
    assert (part["slow_home_at"], part["too_busy_at"], part["most_pages_per_second"]) == (6, 12, 0.6)
    assert [step["pages_per_second"] for step in part["steps"]] == [0.4, 0.6, 0.0]
    assert "Home p95 passed 2 s at 6 pages asked a second. The first 503 or timeout came at 12 pages asked a second." in load.markdown(report)
    full.fail("home: a reply carries data of another organisation")
    assert not report_of(finished_run(), saturation=full)["passed"]


def test_a_new_pace_applies_at_once_without_everybody_clicking_at_once(monkeypatch):
    """After 20 of 60 seconds the pace doubles, so the rest of each wait halves. Nobody's wait ends at that moment."""
    run, clock = finished_run(), [0.0]
    monkeypatch.setattr(load, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def pause(seconds):
        clock[0] += seconds
        if clock[0] >= 20:
            run.page_seconds = 30

    run.pause, opened = pause, []
    for share in (0.25, 0.5, 1, 1.5):
        clock[0], run.page_seconds = 0.0, 60
        asyncio.run(run.next_page(share))
        opened.append(round(clock[0]))
    assert opened == [15, 25, 40, 55]
    run.stop.set()  # The end of the part ends every wait.
    asyncio.run(run.next_page(1))
    assert round(clock[0]) == 55


def test_the_breaking_point_reports_the_first_timeout_and_does_not_fail():
    breaking = breaking_run()
    breaking.fail("save duty: shift.create: HTTP 503 COMMAND_WRITE_TIMEOUT", capacity=True)
    report = report_of(finished_run(), breaking_point=breaking)
    part = report["breaking_point"]
    assert report["passed"] and part["failures"] == {} and len(part["reported_only"]) == 1
    assert [(step["writers"], step["sent_per_second"], step["stored_per_second"], step["timed_out"]) for step in part["steps"]] == [
        (1, 0.4, 0.4, 0), (2, 0.6, 0.2, 2)]
    assert part["first_timeout"] == {"writers": 2, "sent_per_second": 0.6, "stored_per_second": 0.2}
    assert "first saves timed out with 2 such planners: 0.6 saves sent and 0.2 stored a second" in load.markdown(report)
    assert "| 2 | 0.0 | 0.6 | - | - | 2 | 3 | 1 | 0.2 | 2 | 5000 | 54500 |" in load.markdown(report)
    breaking.fail("rota: 1 acknowledged duties are missing")
    failed = report_of(finished_run(), breaking_point=breaking)
    assert not failed["passed"] and list(failed["failures"]) == ["breaking point: rota: 1 acknowledged duties are missing"]


def test_a_slow_machine_is_a_remark_beside_a_failure_and_never_an_excuse(monkeypatch):
    monkeypatch.setitem(MACHINE, "alone_seconds", 0.32)
    assert report_of(finished_run())["passed"] and "ramp: passed\n" in load.markdown(report_of(finished_run()))
    run = finished_run()
    run.fail("save duty: shift.create: HTTP 503 COMMAND_WRITE_TIMEOUT", capacity=True)
    assert not report_of(run)["passed"] and "ramp: ShiftEZ FAILED on a slow machine\n" in load.markdown(report_of(run))


def test_the_report_says_what_a_timed_out_save_waited_for():
    wait = {"for": "the same rota", "holder_ms": 9000, "holder_writes": True, "pid": 1}
    waits = [{**wait, "at": 103.0, "waited_ms": 1900}, {**wait, "at": 103.9, "waited_ms": 2800},
             {**wait, "at": 104.0, "waited_ms": 3300, "for": "the write lock", "pid": 2},  # Another command: this one was still preparing
             {**wait, "at": 104.0, "waited_ms": 5000, "pid": 3},  # Longer than a lock may take
             {**wait, "at": 101.0, "waited_ms": 2900, "pid": 4}]  # Over long before this save gave up
    commands = [{"kind": "shift.create", "gave_up": 104.1}, {"kind": "shift.update", "gave_up": 108.0}, {"kind": "swap.offer"},
                {"kind": "shift.create", "gave_up": 200.0}]
    found = load.explain_timeouts(commands, waits, 100.0, 110.0)
    assert found == [{"command": "shift.create", "for": "the same rota", "waited_ms": 2800, "holder_ms": 9000, "holder_writes": True},
                     {"command": "shift.update", "for": "not seen"}]
    assert load.explain_timeouts(commands[:1], [*waits, {**wait, "at": 104.0, "waited_ms": 2800, "pid": 5}], 100.0, 110.0) == [
        {"command": "shift.create", "for": "not clear: several waited"}]
    writing = [{"kind": "shift.create", "gave_up": 104.1, "prepared": 101.0}]
    assert load.explain_timeouts(writing, [{**waits[2], "waited_ms": 2900}, waits[1]], 100.0, 110.0)[0]["for"] == "the write lock"
    assert load.explain_timeouts([{**writing[0], "locked": True}], waits[:2], 100.0, 110.0)[0]["for"] == "the same rota"
    table = "\n".join(load.timeout_table(found))
    assert "| shift.create | the same rota | 2.8 | writing, with the write lock | 9.0 |" in table and "| shift.update | not seen | - | - | - |" in table
    assert [load.waited_for(*seen) for seen in (("advisory", "SELECT pg_advisory_xact_lock($1)"), ("tuple", "UPDATE workspaces SET revision=$1"),
        ("transactionid", "SELECT 1 FROM people FOR UPDATE"))] == ["the write lock", "the same rota", "a row of people"]


@pytest.mark.postgres
def test_a_lock_wait_in_postgresql_is_seen_with_its_holder(pg):
    from sqlalchemy import create_engine, text
    engine = create_engine(pg.settings.database_url)
    update = text("UPDATE workspaces SET revision = revision WHERE id = :id")
    rota = pg.workspace()["id"]
    try:
        with engine.connect() as holder, engine.connect() as watcher:
            holder.execute(update, {"id": rota})

            def wait():
                with engine.begin() as waiting:
                    waiting.execute(update, {"id": rota})

            thread = threading.Thread(target=wait)
            thread.start()
            try:
                deadline, seen = time.monotonic() + 30, []
                while not seen and time.monotonic() < deadline:
                    seen = load.lock_waits(watcher)
                    watcher.rollback()
            finally:
                holder.rollback()
                thread.join()
    finally:
        engine.dispose()
    assert [(row["for"], row["holder_writes"]) for row in seen] == [("the same rota", False)]


def test_the_normal_day_fails_when_the_server_is_too_busy():
    run = finished_run()
    run.fail("save duty: shift.create: HTTP 503 COMMAND_WRITE_TIMEOUT", capacity=True)
    assert not report_of(run)["passed"]
    assert {name: profile.judge_slow_saves for name, profile in load.PROFILES.items()} == {"smoke": False, "ramp": True, "soak": True}


@pytest.mark.parametrize("status,body,normal,ordinary_ci,searching", [
    (503, {"error": {"code": "COMMAND_WRITE_TIMEOUT"}}, 1, 0, 0), (503, {"error": {"code": "DATABASE_READ_TIMEOUT"}}, 1, 1, 0),
    (503, {}, 1, 1, 0), (500, {"error": {"code": "COMMAND_WRITE_TIMEOUT"}}, 1, 1, 1), (429, {"error": {"code": "RATE_LIMITED"}}, 1, 1, 1),
    (200, {"name": "Second organisation clinic"}, 1, 1, 1), (200, {}, 0, 0, 0)])
def test_only_slow_saves_are_excused_in_ordinary_ci_and_only_a_busy_server_in_a_search(status, body, normal, ordinary_ci, searching):
    async def scenario(run):
        user = load.User(run, "load-staff-0", "unused", foreign=("Second organisation ",))
        user.client._transport = httpx.MockTransport(lambda request: httpx.Response(status, json=body))
        try:
            await user.call("home", "GET", "/api/home")
        finally:
            await user.client.aclose()
        return len(run.failures)

    smoke = finished_run()
    smoke.judge_slow_saves = load.PROFILES["smoke"].judge_slow_saves
    assert [asyncio.run(scenario(run)) for run in (finished_run(), smoke, finished_run(True))] == [normal, ordinary_ci, searching]


@pytest.mark.parametrize("saved", [True, False])
def test_a_write_whose_outcome_stayed_unknown_is_settled_from_its_receipt(saved):
    """A 503 cannot say whether the change was saved, so an unknown one must count neither as lost nor as extra."""
    async def scenario():
        run, late = finished_run(searching=True), []

        def answer(request):
            if request.url.path.startswith("/api/commands/") and late and saved:
                return httpx.Response(200, json={"result": {"shift_id": "one"}})
            if request.method == "GET":
                return httpx.Response(404, json={"error": {"code": "RECEIPT_NOT_FOUND"}})
            return httpx.Response(503, json={"error": {"code": "COMMAND_WRITE_TIMEOUT"}})

        user, recorded = load.User(run, "load-planner-0", "unused"), []
        user.client._transport = httpx.MockTransport(answer)
        try:
            reply, _ = await user.settled_command("save duty: shift.create", "shift.create", {}, recorded.append)
            assert reply is None and len(run.unsettled) == 1 and not recorded
            late.append(True)
            await load.check_results(run, user)
        finally:
            await user.client.aclose()
        return recorded, run.failures

    recorded, failures = asyncio.run(scenario())
    assert recorded == ([{"shift_id": "one"}] if saved else []) and not failures


def test_the_ramp_and_the_soak_share_one_normal_day():
    ramp, soak = load.PROFILES["ramp"], load.PROFILES["soak"]
    assert ramp.day is soak.day is load.NORMAL_DAY and ramp.day.staff == 200
    assert ramp.breaking.planners == (1, 2, 4, 6) and ramp.saturation.pages_per_second == (3, 6, 12, 25)
    assert soak.breaking is None and soak.saturation is None
    assert {name: load.planner_count(profile) for name, profile in load.PROFILES.items()} == {"smoke": 6, "ramp": 8, "soak": 6}


@pytest.mark.parametrize("name", load.PROFILES)
def test_every_part_of_a_profile_runs_and_is_reported(name, monkeypatch):
    """The parts one after the other, without a server: each profile has another set of them."""
    profile, worked = load.PROFILES[name], []

    async def work(run, plan, people, data):
        worked.append(plan)
        run.steady_from, run.steady_until, run.steps = 100.0, 110.0, [(3, 100.0, 105.0), (6, 105.0, 110.0)]
        assert all(user.run is run for user in people.everybody())

    for part in ("normal_day", "breaking_point", "saturation"):
        monkeypatch.setattr(load, part, work)
    data = {"password": "unused", "other_markers": (), "our_markers": (), "duties": [{}] * profile.day.staff}
    runs = asyncio.run(load.drive(load.OwnedInstance(OWN, [running()]), profile, data, set()))
    assert worked == [plan for plan in (profile, profile.breaking, profile.saturation) if plan]
    report = load.build_report(name, profile, runs, SimpleNamespace(error=None, samples=[], waits=[]), [], MACHINE)
    assert [part for part in ("breaking_point", "saturation") if report[part]] == [*runs][1:]
    assert f"Load test: {name}: ShiftEZ FAILED\n" in load.markdown(report)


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
    """Real API, worker and PostgreSQL. It serves apps/web/dist, and takes about three minutes on a hosted runner."""
    started = time.monotonic()
    done = subprocess.run([sys.executable, "-m", "scripts.performance_load_self", "--profile", "smoke", "--out", str(tmp_path)],
                          cwd=ROOT, env={**os.environ, "ROTA_ALLOW_TEST_ROLES": "yes"}, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout[-6000:] + done.stderr[-3000:]
    report = json.loads((tmp_path / "smoke.json").read_text(encoding="utf-8"))
    for part in (report, report["breaking_point"], report["saturation"]):
        assert part["passed"] and part["correctness"]["accepted_duty_writes"] > 0
    assert report["correctness"]["swaps_checked"] > 0 and len(report["spells"]) == 3
    assert report["machine"].keys() == MACHINE.keys() and isinstance(report["machine"]["alone_seconds"], float)
    assert isinstance(report["timeouts"], list)
    assert report["saves"]["stored"] > 0 and report["saves"]["average_ms"]["lock_held_ms"] > 0
    with capfd.disabled():  # Keep the numbers in the job log, also from an xdist worker.
        print(f"\n{(tmp_path / 'smoke.md').read_text(encoding='utf-8')}\n{time.monotonic() - started:.0f} s in all", file=sys.stderr)
