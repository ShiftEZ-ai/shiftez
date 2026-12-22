"""Load-test a throwaway ShiftEZ instance on this machine, then remove it.

    ROTA_ALLOW_TEST_ROLES=yes ROTA_ALLOW_DISPOSABLE_TEST_DB=yes TEST_POSTGRES_URL=postgresql+psycopg://... \\
        python -m scripts.performance_load_self --profile smoke

Build the web client first (npm run build). The run takes no address: it starts its own API, worker and database, seeds
synthetic data, and refuses every other target. TEST_POSTGRES_URL must name a loopback server, on which the run creates
and drops its own database. Deployed targets stay with scripts/performance_load_200.py and its operator gates.

Wrong or lost data, any 5xx and any unexpected refusal fail the run (exit 1). Times and growth are only reported.
"""
import argparse
import asyncio
from collections import Counter, defaultdict
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import date, datetime, time as clock, timedelta, timezone
import logging
import os
from pathlib import Path
import random
import statistics
import sys
import threading
import time
from urllib.parse import urlsplit
import uuid

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from scripts.performance_load_200 import RateGate, SafetyRefusal, percentile, write_receipt

LOOPBACK = "127.0.0.1"
OTHER_USERS = ("coordinator", "staff", "admin")  # Sign-ins of the second organisation
WRITER_RPS = 1.5  # Below the product's 120 commands a minute for each person
LIVE_DUTIES = 6  # Duties each writer keeps, so a long run does not grow the rota
SLOT_HOURS = (6, 10, 14, 18)
RUN_WAIT_SECONDS = 900
GROWTH_PERCENT = 20
REASON = "Synthetic load run"


@dataclass(frozen=True)
class Profile:
    stages: tuple  # Signed-in staff at each stage
    stage_seconds: int
    think_seconds: float  # Mean pause between pages for one person
    writers: int
    swap_pairs: int
    size: str  # Golden department that the auto-schedule run plans
    search_minutes: int = 5  # The product default
    watch_growth: bool = False


PROFILES = {
    "smoke": Profile((6, 12), 15, 2.0, 3, 2, "micro", search_minutes=1),
    "ramp": Profile((25, 50, 100, 150, 200), 90, 8.0, 6, 8, "department"),
    "soak": Profile((60,), 2700, 6.0, 4, 6, "department", watch_growth=True),
}


def require_loopback_database(url):
    host = urlsplit(url or "").hostname
    if host not in (LOOPBACK, "localhost", "::1"):
        raise SafetyRefusal("TEST_POSTGRES_URL must name a disposable PostgreSQL server on this machine")


class OwnedInstance:
    """The only target of this run: plain HTTP on the loopback port of processes that this run started."""

    def __init__(self, origin, processes):
        self.origin, self.processes = origin, list(processes)
        self.require(origin + "/")

    def require(self, url):
        target, own = urlsplit(str(url)), urlsplit(self.origin)
        if (target.scheme, target.hostname, target.port) != ("http", LOOPBACK, own.port) or own.port is None:
            raise SafetyRefusal("Load goes only to plain HTTP on the loopback port that this run opened")
        if target.username or target.password:
            raise SafetyRefusal("The target must not carry credentials")
        if not self.processes or any(process.poll() is not None for process in self.processes):
            raise SafetyRefusal("The instance is not running under this process")

    async def check_request(self, request):
        self.require(request.url)


@dataclass
class Call:
    name: str
    status: int | None
    ms: float
    ok: bool


@dataclass
class Ledger:
    """What the server acknowledged. The stored rota must match it exactly."""
    duties: dict = field(default_factory=dict)  # shift id -> (revision, expected state or None once removed)
    bases: Counter = field(default_factory=Counter)  # Rota revision that each accepted write replaced
    accepted: int = 0

    def record(self, shift_id, base, revision, state):
        self.accepted += 1
        self.bases[base] += 1
        if shift_id not in self.duties or self.duties[shift_id][0] < revision:
            self.duties[shift_id] = (revision, state)

    def problems(self, stored):
        expected = {key: state for key, (_, state) in self.duties.items() if state is not None}
        found = []
        if lost := expected.keys() - stored.keys():
            found.append(f"{len(lost)} acknowledged duties are missing")
        if extra := stored.keys() - expected.keys():
            found.append(f"{len(extra)} stored duties were never acknowledged or were removed")
        if wrong := [key for key in expected.keys() & stored.keys() if expected[key] != stored[key]]:
            found.append(f"{len(wrong)} duties do not hold their last acknowledged edit")
        if clashes := [base for base, count in self.bases.items() if count > 1]:
            found.append(f"{len(clashes)} rota revisions were replaced by more than one accepted write")
        return found


def duty_state(start, end, people):
    instant = lambda value: datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
    return instant(start), instant(end), tuple(sorted(people))


class Run:
    def __init__(self, instance, profile):
        self.instance, self.profile = instance, profile
        self.calls, self.failures = [], Counter()
        self.ledger = Ledger()
        self.swaps = {}
        self.jobs = []
        self.stop = asyncio.Event()

    def fail(self, message):
        self.failures[message] += 1

    def more(self, rounds):
        """Every journey finishes one round, so a slow machine still checks all of them."""
        return rounds == 0 or not self.stop.is_set()

    async def pause(self, seconds):
        """Think time that ends early when the run stops."""
        try:
            await asyncio.wait_for(self.stop.wait(), seconds)
        except TimeoutError:
            pass


class User:
    """One signed-in person with their own cookies. `foreign` holds text of the other organisation."""

    def __init__(self, run, username, password, foreign=()):
        self.run, self.username, self.password, self.foreign = run, username, password, foreign
        # Plain loopback HTTP needs no certificates, and proxies must not see it.
        self.client = httpx.AsyncClient(base_url=run.instance.origin, headers={"Origin": run.instance.origin}, timeout=60,
                                        trust_env=False, verify=False, follow_redirects=False,
                                        # The server closes a connection after 5 idle seconds; never reuse one that late.
                                        limits=httpx.Limits(keepalive_expiry=2),
                                        event_hooks={"request": [run.instance.check_request]})

    async def call(self, name, method, path, allowed=(), **options):
        """Send one request and count it. `allowed` names refusals that the mix expects, such as a stale revision."""
        started = time.perf_counter()
        try:
            reply = await self.client.request(method, path, **options)
        except httpx.HTTPError as error:
            self.run.calls.append(Call(name, None, (time.perf_counter() - started) * 1000, False))
            if not isinstance(error, httpx.TimeoutException):  # A timeout is a time; a dropped connection is a fault.
                self.run.fail(f"{name}: {type(error).__name__}")
            return None
        code = None
        if reply.status_code >= 400:
            try:
                code = reply.json()["error"]["code"]
            except (ValueError, KeyError, TypeError):
                pass
        ok = reply.status_code < 400 or (reply.status_code < 500 and code in allowed)
        self.run.calls.append(Call(name, reply.status_code, (time.perf_counter() - started) * 1000, ok))
        if not ok:
            self.run.fail(f"{name}: HTTP {reply.status_code} {code or ''}".strip())
        if any(marker in reply.text for marker in self.foreign):
            self.run.fail(f"{name}: a reply carries data of another organisation")
        return reply

    async def sign_in(self, gate):
        from scripts.verify import csrf_proof
        async with gate:
            reply = await self.call("sign in", "POST", "/auth/login",
                                    json={"username": self.username, "password": self.password})
        token = csrf_proof(self.client.cookies) if reply is not None and reply.is_success else None
        if token is None:
            self.run.fail("sign in: no session")
            return False
        self.client.headers["X-CSRF-Token"] = token
        return True

    async def command(self, name, kind, payload, target=None, revision=None, allowed=(), key=None):
        return await self.call(name, "POST", "/api/commands", allowed, headers={"Idempotency-Key": key or str(uuid.uuid4())},
                               json={"kind": kind, "payload": payload, "target_id": target, "expected_revision": revision})


async def browse(run, user, data, rng):
    """Read the pages that staff open each day, with the reads those pages send."""
    today, first = data["today"], data["published_from"]
    window = lambda start, days: f"start={start}&end={start + timedelta(days=days)}"
    pages = {
        "home": ["/api/me", "/api/home", f"/api/schedule/sessions?{window(today, 1)}"],
        "schedule": [f"/api/schedule/days?{window(first, 28)}&include_colleagues=true",
                     f"/api/schedule/sessions?{window(first, 7)}&include_colleagues=true", f"/api/availability?{window(first, 7)}"],
        "inbox": ["/api/notifications?limit=50"],
        "requests": ["/api/requests/all?limit=50"],
    }
    order = [*pages]
    rng.shuffle(order)
    rounds = 0
    while run.more(rounds):
        for page in order:
            for path in pages[page]:
                await user.call(f"{page}: {path.partition('?')[0]}", "GET", path)
            await run.pause(rng.uniform(0.5, 1.5) * run.profile.think_seconds)
            if not run.more(rounds):
                return
        rounds += 1


async def current_revision(user, workspace_id):
    reply = await user.call("planner: revision", "GET", f"/api/workspaces/{workspace_id}?view=compact")
    return reply.json()["workspace"]["revision"] if reply is not None and reply.is_success else None


async def save_duty(run, user, data, kind, payload, state, gate, rng, finish, replay=False):
    """Save against the newest revision, as the planner does after a conflict. Return the duty id once it is stored.

    `finish` saves even after the load stops."""
    name = "save duty: " + kind
    while finish or not run.stop.is_set():
        base = await current_revision(user, data["draft"])
        if base is None:
            await asyncio.sleep(1)
            continue
        key = str(uuid.uuid4())
        send = lambda: user.command(name, kind, payload, revision=base, key=key, allowed={"STALE_REVISION"})
        await gate.wait()
        reply = await send()
        for _ in range(5):
            if reply is not None and reply.status_code < 500:
                break
            # The outcome is unknown. The receipt settles it, and the same key cannot save twice.
            receipt = await user.call("save duty: receipt", "GET", "/api/commands/" + key, allowed={"RECEIPT_NOT_FOUND"})
            if receipt is not None and receipt.is_success:
                reply = receipt
                break
            await gate.wait()
            reply = await send()
        if reply is None or reply.status_code >= 500:
            run.fail("save duty: the outcome of a write stayed unknown")
            return None
        if not reply.is_success:
            if reply.status_code != 409:
                return None
            await run.pause(rng.uniform(0.05, 0.4))
            continue
        body = reply.json()
        body = body.get("result", body)
        shift_id = payload.get("shift_id") or (payload.get("shift_ids") or [body.get("shift_id")])[0]
        run.ledger.record(shift_id, base, body["workspace"]["revision"], state)
        if replay:
            await gate.wait()
            again = await user.command("save duty: replay", kind, payload, revision=base, key=key)
            if again is not None and again.is_success and again.json().get("shift_id") != body.get("shift_id"):
                run.fail("save duty: a replay returned another duty")
        return shift_id
    return None


async def write_duties(run, user, data, person, rng, keep):
    """Create, edit and remove duties on the rota that every writer shares, and keep the newest `keep`."""
    gate, kept, number = RateGate(WRITER_RPS), [], 0
    slots = [(day, hour) for day in range(28) for hour in SLOT_HOURS]
    while run.more(number):
        finish = number == 0
        day, hour = slots[number % len(slots)]
        start = datetime.combine(data["draft_from"] + timedelta(days=day), clock(hour), timezone.utc)

        def duty(minutes, people):
            begin, end = start + timedelta(minutes=minutes), start + timedelta(hours=3)
            span = {"start": begin.isoformat(), "end": end.isoformat()}
            return ({"workspace_id": data["draft"], "assignment_type_id": data["type"], "location_id": data["location"],
                     "service_ids": [data["service"]], "attributes": {}, **span,
                     "participants": [{"person_id": pid, **span} for pid in people]}, duty_state(begin, end, people))

        payload, state = duty(0, [])
        shift_id = await save_duty(run, user, data, "shift.create", payload, state, gate, rng, finish, replay=number % 4 == 0)
        if shift_id:
            kept.append(shift_id)
            payload, state = duty(rng.choice((15, 30, 45)), [person])
            await save_duty(run, user, data, "shift.update", {**payload, "shift_id": shift_id}, state, gate, rng, finish)
        if len(kept) > keep:
            gone = kept.pop(0)
            await save_duty(run, user, data, "shift.action", {"workspace_id": data["draft"], "shift_ids": [gone],
                            "action": "remove", "reason": REASON}, None, gate, rng, finish)
        number += 1


async def swap_duties(run, proposer, recipient, duty):
    """Offer a duty, let the colleague accept it, then withdraw, so that the same duty can be offered again."""
    rounds = 0
    while run.more(rounds):
        expires = datetime.now(timezone.utc) + timedelta(days=1)
        swap = None
        for user, action, payload in (
                (proposer, "offer", {"kind": "give", "publication_id": duty["publication"], "assignment_id": duty["assignment"],
                                     "recipient_person_id": duty["recipient"], "expires_at": expires.isoformat(), "reason": REASON}),
                (recipient, "accept", {"reason": REASON}), (proposer, "withdraw", {"reason": REASON})):
            reply = await user.command(f"swap: {action}", "swap." + action, payload,
                                       swap and swap["id"], swap and swap["revision"])
            if reply is None or not reply.is_success:
                if reply is None:
                    run.fail(f"swap: the outcome of {action} stayed unknown")
                return
            swap = reply.json()["swap"]
            run.swaps[swap["id"]] = (proposer, swap["revision"], swap["status"])
            await run.pause(run.profile.think_seconds / 2)
        rounds += 1


async def run_job(run, user, label, workspace_id, payload):
    """Queue one job and follow it to its end, even after the load stops."""
    reply = None
    while reply is None or not reply.is_success:
        revision = await current_revision(user, workspace_id)
        reply = await user.command(f"{label}: start", "job.create", {"workspace_id": workspace_id, **payload}, revision=revision,
                                   allowed={"STALE_REVISION", "STALE_INPUTS", "JOB_ALREADY_RUNNING", "CHECK_IN_PROGRESS"})
        if reply is not None and not reply.is_success and reply.status_code != 409:
            return None
        if reply is None or not reply.is_success:
            await asyncio.sleep(0.5)
    job, started = reply.json()["job"], time.monotonic()
    while job["status"] in {"queued", "running"}:
        if time.monotonic() - started > RUN_WAIT_SECONDS:
            run.fail(f"{label}: did not finish in {RUN_WAIT_SECONDS} seconds")
            return None
        await asyncio.sleep(1)
        reply = await user.call(f"{label}: status", "GET", f"/api/jobs/{job['id']}/status")
        if reply is not None and reply.is_success:
            job = reply.json()["job"]
    result, status = job.get("result") or {}, job["status"]
    if label == "rota check" and job.get("error_code") == "STALE_INPUTS":
        status = "overtaken"  # Somebody edited the rota during the check. The final check runs on a quiet rota.
    run.jobs.append({"job": label, "status": status, "solver_status": result.get("solver_status"),
                     "seconds": round(time.monotonic() - started, 1), "during_load": not run.stop.is_set()})
    if status not in {"succeeded", "overtaken"}:
        run.fail(f"{label}: ended as {status} {job.get('error_code') or ''}".strip())
    return job


async def repeat_job(run, user, label, workspace_id, payload):
    rounds = 0
    while run.more(rounds):
        await run_job(run, user, label, workspace_id, payload)
        rounds += 1
        await run.pause(run.profile.think_seconds)


async def probe_other_organisation(run, user, data):
    """A coordinator of the second organisation asks for the first one's records and must find nothing."""
    rounds = 0
    while run.more(rounds):
        for path in (f"/api/workspaces/{data['draft']}", f"/api/publications/{data['publication']}"):
            reply = await user.call("other organisation: read", "GET", path, allowed={"NOT_FOUND"})
            if reply is not None and reply.is_success:
                run.fail("other organisation: a record of the first organisation was readable")
        reply = await user.command("other organisation: write", "shift.action", {"workspace_id": data["draft"],
            "shift_ids": [str(uuid.uuid4())], "action": "remove", "reason": REASON}, revision=1, allowed={"NOT_FOUND"})
        if reply is not None and reply.is_success:
            run.fail("other organisation: a write to the first organisation was accepted")
        rounds += 1
        await run.pause(run.profile.think_seconds)


async def check_results(run, planner, data):
    """Compare the stored records with every acknowledged write, after the load has stopped."""
    await run_job(run, planner, "final rota check", data["draft"], {"kind": "validation"})
    reply = await planner.call("final: rota", "GET", f"/api/workspaces/{data['draft']}")
    if reply is None or not reply.is_success:
        run.fail("final: the rota could not be read")
        return
    stored = {row["id"]: duty_state(row["start"], row["end"], [p["person_id"] for p in row["participants"]])
              for row in reply.json()["shifts"]}
    for problem in run.ledger.problems(stored):
        run.fail("rota: " + problem)
    for swap_id, (owner, revision, status) in run.swaps.items():
        reply = await owner.call("final: swap", "GET", "/api/swaps/" + swap_id)
        saved = reply.json()["swap"] if reply is not None and reply.is_success else {}
        if (saved.get("revision"), saved.get("status")) != (revision, status):
            run.fail("swap: the stored state differs from the acknowledged one")


async def drive(run, data, sampler):
    profile, rng = run.profile, random.Random(20270301)
    gate = asyncio.Semaphore(2)  # The product verifies four passwords at a time and refuses more.
    ours = lambda name: User(run, name, data["password"], data["other_markers"])
    planners = [ours(f"load-planner-{n}") for n in range(profile.writers + 2)]
    staff = [ours(f"load-staff-{n}") for n in range(profile.stages[-1])]
    others = [User(run, "b_" + role, data["password"], data["our_markers"]) for role in OTHER_USERS]
    users, tasks = [*planners, *staff, *others], []
    begin = lambda work: tasks.append(asyncio.create_task(work))

    async def join(user, work):
        if await user.sign_in(gate):
            await work()

    started = time.perf_counter()
    try:
        for number, planner in enumerate(planners[:profile.writers]):
            person, seed = data["people"][number], random.Random(number)
            keep = LIVE_DUTIES if number else 0  # The first planner removes each duty again.
            begin(join(planner, lambda u=planner, p=person, r=seed, k=keep: write_duties(run, u, data, p, r, k)))
        checker, scheduler = planners[-2:]
        begin(join(checker, lambda: repeat_job(run, checker, "rota check", data["draft"], {"kind": "validation"})))
        begin(join(scheduler, lambda: repeat_job(run, scheduler, "auto-schedule", data["golden"],
                   {"kind": "generation", "generation_options": {**data["generation_options"], "search_minutes": profile.search_minutes}})))
        begin(join(others[0], lambda: probe_other_organisation(run, others[0], data)))
        for user in others[1:]:
            begin(join(user, lambda u=user: browse(run, u, data, random.Random(u.username))))
        # A proposer and their colleague both sign in as browsers first; the swap work starts beside their browsing.
        joined = 0
        for target in profile.stages:
            for number in range(joined, target):
                user = staff[number]
                begin(join(user, lambda u=user, n=number: browse(run, u, data, random.Random(1000 + n))))
            if joined == 0:
                for pair in range(min(profile.swap_pairs, target // 2)):
                    duty = data["duties"][pair * 2]
                    # Separate sessions keep the first requests of a pair independent of the browsing sign-in.
                    proposer, recipient = ours(f"load-staff-{pair * 2}"), ours(f"load-staff-{pair * 2 + 1}")
                    users += [proposer, recipient]

                    async def swapping(a=proposer, b=recipient, d=duty):
                        if await a.sign_in(gate) and await b.sign_in(gate):
                            await swap_duties(run, a, b, d)
                    begin(swapping())
            joined = target
            stage_end = time.monotonic() + profile.stage_seconds
            sampler.steady_from = stage_end - 0.8 * profile.stage_seconds  # Growth is read once everybody has joined.
            while time.monotonic() < stage_end:
                for task in tasks:
                    if task.done():
                        task.result()  # A defect in the harness stops the run at once.
                run.instance.require(run.instance.origin)
                await asyncio.sleep(0.25)
        seconds = time.perf_counter() - started
        load_calls = len(run.calls)
        sampler.steady_until = time.monotonic()
        run.stop.set()
        _, unfinished = await asyncio.wait(tasks, timeout=RUN_WAIT_SECONDS)
        for task in set(tasks) - unfinished:
            task.result()
        if unfinished:
            run.fail(f"{len(unfinished)} people did not finish in {RUN_WAIT_SECONDS} seconds")
        await check_results(run, planners[0], data)
    finally:
        run.stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*(user.client.aclose() for user in users))
    return seconds, load_calls


def process_memory(roots):
    """Resident MiB of each named process and its children, from /proc."""
    parents, resident = {}, {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_text().rpartition(")")[2].split()
            parents[int(entry.name)] = int(fields[1])
            resident[int(entry.name)] = int(fields[21]) * os.sysconf("SC_PAGE_SIZE") / 2**20
        except (OSError, IndexError, ValueError):
            continue  # The process ended while it was read.
    totals = {}
    for name, root in roots.items():
        family, frontier = {root}, {root}
        while frontier:
            frontier = {pid for pid, parent in parents.items() if parent in frontier} - family
            family |= frontier
        totals[name] = round(sum(resident.get(pid, 0) for pid in family), 1)
    return totals


class Sampler(threading.Thread):
    """Read memory, database connections and queue depth once a second, outside the load's event loop."""

    def __init__(self, instance, database_url):
        super().__init__(daemon=True)
        self.roots = dict(zip(("api_memory_mb", "worker_memory_mb"), (process.pid for process in instance.processes), strict=True))
        self.database_url, self.finished = database_url, threading.Event()
        self.samples, self.error = [], None
        self.steady_from = self.steady_until = float("inf")

    def run(self):
        from sqlalchemy import create_engine, text
        engine = create_engine(self.database_url, isolation_level="AUTOCOMMIT", hide_parameters=True)
        try:
            with engine.connect() as db:
                while not self.finished.wait(1):
                    row = db.execute(text(
                        "SELECT (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                        " AND pid <> pg_backend_pid()) AS database_connections,"
                        " (SELECT count(*) FROM jobs WHERE status = 'queued') AS queued_jobs,"
                        " (SELECT count(*) FROM outbox WHERE state = 'queued') AS queued_notices")).mappings().one()
                    self.samples.append({"at": time.monotonic(), **process_memory(self.roots), **row})
        except Exception as error:
            self.error = type(error).__name__
        finally:
            engine.dispose()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.finished.set()
        self.join()


def growth(values):
    """Compare the middle value of the first and last third of a steady period."""
    third = len(values) // 3
    if third < 5:
        return None
    first, last = statistics.median(values[:third]), statistics.median(values[-third:])
    return {"first": first, "last": last, "growing": last > first * (1 + GROWTH_PERCENT / 100) and last - first >= 5}


def build_report(name, profile, run, seconds, load_calls, sampler):
    grouped = defaultdict(list)
    for call in run.calls[:load_calls]:
        grouped[call.name].append(call)
    endpoints = {}
    for key, calls in sorted(grouped.items()):
        times = [call.ms for call in calls]
        errors = sum(not call.ok for call in calls)
        endpoints[key] = {"requests": len(calls), "p50_ms": percentile(times, 0.5), "p95_ms": percentile(times, 0.95),
                          "p99_ms": percentile(times, 0.99), "errors": errors, "error_rate": round(errors / len(calls), 4),
                          "expected_refusals": sum(call.ok and (call.status or 0) >= 400 for call in calls),
                          "requests_per_second": round(len(calls) / seconds, 2)}
    failures = dict(run.failures)
    if missing := missing_work(run):
        failures["the run did not exercise: " + ", ".join(missing)] = 1
    if sampler.error or not sampler.samples:
        failures[f"server measurements stopped: {sampler.error or 'no samples'}"] = 1
    measures = [key for key in (sampler.samples or [{}])[0] if key != "at"]
    steady = [row for row in sampler.samples if sampler.steady_from <= row["at"] <= sampler.steady_until]
    server = {key: {"peak": max(row[key] for row in sampler.samples),
                    **({"steady": growth([row[key] for row in steady])} if profile.watch_growth else {})} for key in measures}
    return {
        "schema": "shiftez.performance.self.v1", "profile": name, "passed": not failures, "failures": failures,
        "users": {"staff_stages": list(profile.stages), "planners": profile.writers + 2, "other_organisation": len(OTHER_USERS)},
        "load_seconds": round(seconds, 1), "requests": load_calls, "requests_per_second": round(load_calls / seconds, 2),
        "endpoints": endpoints, "server": server, "jobs": run.jobs,
        "correctness": {"accepted_duty_writes": run.ledger.accepted, "duties_checked": len(run.ledger.duties),
                        "swaps_checked": len(run.swaps)},
        "revision": os.environ.get("GITHUB_SHA"), "processors": os.cpu_count(), "load_average": [round(n, 1) for n in os.getloadavg()],
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


REQUIRED_WORK = ("home: /api/home", "schedule: /api/schedule/sessions", "inbox: /api/notifications", "requests: /api/requests/all",
                 "save duty: shift.create", "save duty: shift.update", "save duty: shift.action", "save duty: replay", "swap: offer", "swap: accept",
                 "swap: withdraw", "rota check: start", "other organisation: read", "other organisation: write")


def missing_work(run):
    """A run that never reached a journey proves nothing about it."""
    done = {call.name for call in run.calls if call.ok}
    finished = {job["job"] for job in run.jobs if job["status"] == "succeeded"}
    return [name for name in REQUIRED_WORK if name not in done] + [
        name for name in ("auto-schedule", "final rota check") if name not in finished]


def markdown(report):
    lines = [f"### Load test: {report['profile']} ({'passed' if report['passed'] else 'FAILED'})", "",
             f"{report['users']['staff_stages'][-1]} staff and {report['users']['planners']} planners sent {report['requests']} "
             f"requests in {report['load_seconds']} s ({report['requests_per_second']}/s). Times are reported, not judged.", ""]
    if report["failures"]:
        lines += ["**Failures**", "", *(f"- {name} (x{count})" for name, count in report["failures"].items()), ""]
    lines += ["| Endpoint | Requests | p50 ms | p95 ms | p99 ms | Errors | Expected refusals | Req/s |", "|---|--:|--:|--:|--:|--:|--:|--:|"]
    lines += [f"| {name} | {row['requests']} | {row['p50_ms']:.0f} | {row['p95_ms']:.0f} | {row['p99_ms']:.0f} | "
              f"{row['error_rate']:.1%} | {row['expected_refusals']} | {row['requests_per_second']} |" for name, row in report["endpoints"].items()]
    lines += ["", "| Server | Peak | Growth in steady load |", "|---|--:|---|"]
    for name, row in report["server"].items():
        steady = row.get("steady")
        trend = "not measured" if not steady else f"{steady['first']:g} to {steady['last']:g}{' (GROWING)' if steady['growing'] else ''}"
        lines.append(f"| {name.replace('_', ' ')} | {row['peak']:g} | {trend} |")
    lines += ["", "| Job | Result | Solver | Seconds |", "|---|---|---|--:|"]
    lines += [f"| {job['job']} | {job['status']} | {job['solver_status'] or '-'} | {job['seconds']} |" for job in report["jobs"][:20]]
    checked = report["correctness"]
    lines += ["", f"Checked against the stored rota: {checked['accepted_duty_writes']} accepted duty writes on "
                  f"{checked['duties_checked']} duties, and {checked['swaps_checked']} swaps."]
    return "\n".join(lines) + "\n"


def seed_accounts(profile, h, seeded):
    """Add the synthetic people, their sign-ins and a second organisation before the API starts."""
    from sqlalchemy import insert, select
    from apps.api import models as m
    from apps.api.auth import PASSWORDS
    from apps.api.db import transaction
    from tests.conftest import TEST_PASSWORD
    from tests.test_organisation_isolation import second_organisation

    since = date(2020, 1, 1)
    with transaction(h.app.state.engine, write=True) as db:
        password = PASSWORDS.hash(TEST_PASSWORD)  # The product's own cost, so sign-in times are real.
        people = [m.Person(organisation_id=h.seed["organisation_id"], display_name=f"Load staff {n:03} (test)")
                  for n in range(profile.stages[-1])]
        db.add_all(people)
        db.flush()
        accounts = [(m.Identity(issuer="local-development", subject=f"load-staff-{n}", display_name=person.display_name,
                                password_hash=password, person_id=person.id), "staff") for n, person in enumerate(people)]
        accounts += [(m.Identity(issuer="local-development", subject=f"load-planner-{n}", display_name=f"Load planner {n} (test)",
                                 password_hash=password), "coordinator") for n in range(profile.writers + 2)]
        db.add_all(identity for identity, _ in accounts)
        db.flush()
        db.add_all(m.RoleBinding(identity_id=identity.id, department_id=h.seed["department_id"], role=role, starts_on=since)
                   for identity, role in accounts)
        for model in (m.Membership, m.Eligibility, m.CapabilityGrant):
            granted = list(db.execute(select(model.__table__).where(model.person_id == h.seed["people"][0])).mappings())
            db.execute(insert(model), [{**row, "id": m.uid(), "person_id": person.id} for person in people for row in granted])
        seeded["people"] = [person.id for person in people]
    with transaction(h.app.state.engine, write=True) as db:
        seeded["other"] = second_organisation(db, password)


def seed_rotas(profile, h, seeded):
    """Create the golden department, a published rota with one duty for each person, and an empty shared draft."""
    from scripts import golden_department as golden
    from tests.conftest import TEST_PASSWORD

    def command(role, kind, payload=None, **options):
        body = {"kind": kind, "payload": payload or {}, "target_id": options.get("target"), "expected_revision": options.get("revision")}
        headers = {"Idempotency-Key": options.get("key") or str(uuid.uuid4())}
        while True:
            reply = h.client(role).post("/api/commands", headers=headers, json=body, timeout=180)
            if reply.status_code != 429:
                break
            time.sleep(min(60, int(reply.headers.get("Retry-After", "1"))))
        if not reply.is_success:
            raise RuntimeError(f"Seeding {kind} failed with HTTP {reply.status_code}: {reply.text[:300]}")
        return reply.json()

    zone = h.get("coordinator", "/api/me")["organisation"]["timezone"]
    receipt = golden.seed_department(golden.load_department(profile.size, zone), command, h.get, h.committed)

    # The golden rules apply only to their own fixed dates, so the load rotas start after them and always in the future.
    today = datetime.now(timezone.utc).date()
    first = max(today + timedelta(days=14), golden.START + timedelta(days=golden.SIZES[profile.size][1] + 7))
    first += timedelta(days=-first.weekday() % 7)
    draft_from = first + timedelta(days=35)
    location = command("admin", "catalogue.create", {"catalogue": "locations", "reason": REASON, "value": {
        "name": "Load room (test)", "location_type_id": h.seed["location_type"], "capacity": 1000, "starts_on": "2020-01-01"}})["record"]["id"]
    base = {"type": h.seed["type"], "location": location, "service": h.seed["services"][0]}

    def rota(name, start):
        return command("coordinator", "workspace.create", {"name": name, "starts_on": start.isoformat(),
                       "ends_on": (start + timedelta(days=28)).isoformat()})["workspace"]

    published, people = rota("Load published rota (test)", first), seeded["people"]
    items = []
    for number, person in enumerate(people):
        start = datetime.combine(first + timedelta(days=number % 28), clock(8), timezone.utc)
        span = {"start": start.isoformat(), "end": (start + timedelta(hours=4)).isoformat()}
        items.append({"workspace_id": published["id"], "assignment_type_id": base["type"], "location_id": location,
                      "service_ids": [base["service"]], "attributes": {}, **span, "participants": [{"person_id": person, **span}]})
    for index in range(0, len(items), 50):  # The most that one direct bulk save takes
        command("coordinator", "bulk.apply", {"reason": REASON, "items": [
            {"item_kind": "shift.create", "target_id": published["id"], "expected_revision": published["revision"], "payload": item}
            for item in items[index:index + 50]]})
        published = h.get("coordinator", f"/api/workspaces/{published['id']}?view=compact")["workspace"]
    for action, role in (("submit", "coordinator"), ("approve", "approver"), ("publish", "coordinator")):
        published = command(role, "workspace." + action, {"reason": REASON}, target=published["id"],
                            revision=published["revision"])["workspace"]
    draft = rota("Load shared draft (test)", draft_from)
    detail = h.get("coordinator", "/api/workspaces/" + published["id"])
    publication = detail["workspace"]["publication_id"]
    held = {p["person_id"]: p["id"] for shift in detail["shifts"] for p in shift["participants"]}
    duties = [{"publication": publication, "assignment": held[person], "recipient": people[(n + 1) % len(people)]}
              for n, person in enumerate(people)]
    other = seeded["other"]
    return {**base, "draft": draft["id"], "draft_from": draft_from, "published_from": first, "today": today,
            "publication": publication, "golden": receipt["workspace"]["id"], "generation_options": receipt["generation_options"],
            "people": people, "duties": duties, "password": TEST_PASSWORD,
            "our_markers": (h.seed["organisation_id"], h.seed["department_id"], published["id"], "Load staff ", "Load room "),
            "other_markers": (other["organisation_id"], other["department_id"], *other["people"], "Second organisation ",
                              "Fictional member B")}


def run_profile(name, out):
    require_loopback_database(os.environ.get("TEST_POSTGRES_URL"))
    # Imported late: these load the test fixtures, which pin the clock that a standalone run must not keep.
    from packages.domain.time import pin_clock
    from scripts.verify import disposable_target
    pin_clock(datetime.now(timezone.utc))
    os.environ.setdefault("ROTA_SOLVER_WORKERS", "1")  # The production default (DELIVERY.md), so the solver leaves the API a core.
    logging.disable(logging.INFO)  # The seeding helpers log every write; the server keeps its own log file.
    profile, seeded = PROFILES[name], {}
    out.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        log = stack.enter_context((out / "server.log").open("wb"))
        begun = time.monotonic()
        step = lambda text: print(f"[{time.monotonic() - begun:5.1f} s] {text}", flush=True)
        step("Starting a disposable instance")
        origin, harness, _ = stack.enter_context(disposable_target(lambda h: seed_accounts(profile, h, seeded), log))
        instance = OwnedInstance(origin, harness.processes)
        step("Seeding synthetic data")
        data = seed_rotas(profile, harness, seeded)
        step(f"Running the {name} profile")
        run = Run(instance, profile)
        with Sampler(instance, harness.database_url) as sampler:
            seconds, load_calls = asyncio.run(drive(run, data, sampler))
        step("Removing the instance")
    return build_report(name, profile, run, seconds, load_calls, sampler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--profile", choices=PROFILES, default="smoke")
    parser.add_argument("--out", type=Path, default=Path("reports/load-self"))
    args = parser.parse_args(argv)
    try:
        report = run_profile(args.profile, args.out)
    except SafetyRefusal as error:
        print(f"REFUSED: {error}", file=sys.stderr)
        return 2
    write_receipt(report, args.out, args.profile)
    table = markdown(report)
    (args.out / f"{args.profile}.md").write_text(table, encoding="utf-8")
    print(table)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
