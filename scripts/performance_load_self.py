"""Load-test a throwaway ShiftEZ instance on this machine, then remove it.

    ROTA_ALLOW_TEST_ROLES=yes ROTA_ALLOW_DISPOSABLE_TEST_DB=yes TEST_POSTGRES_URL=postgresql+psycopg://... \\
        python -m scripts.performance_load_self --profile smoke

Build the web client first (npm run build). The run takes no address: it starts its own API, worker and database, seeds
synthetic data, and refuses every other target. TEST_POSTGRES_URL must name a loopback server, on which the run creates
and drops its own database. Deployed targets stay with scripts/performance_load_200.py and its operator gates.

A run has up to three parts, one after the other on the same instance:

- NORMAL DAY decides pass or fail. Wrong or lost data, any 5xx and any unexpected refusal fail it. Times and growth are
  only reported.
- BREAKING POINT only reports. The staff read at the ordinary pace, while more and more planners save to one rota without
  pause until saves time out.
- SATURATION only reports, and comes last because it leaves no room. The planners save as on the normal day, while the
  staff open more and more pages.

A 503 or a timeout is a result of the last two, not a failure. Lost, duplicated or foreign data and any other fault still
fail the run. Every assumption is in NormalDay, BreakingPoint or Saturation.
"""
import argparse
import asyncio
from collections import Counter, defaultdict
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time as clock, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import random
import re
import statistics
import sys
from tempfile import TemporaryDirectory
import threading
import time
from urllib.parse import urlsplit
import uuid

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from scripts import machine_speed
from scripts.performance_load_200 import RateGate, SafetyRefusal, percentile, write_receipt

LOOPBACK = "127.0.0.1"
OTHER_USERS = ("coordinator", "staff", "admin")  # Sign-ins of the second organisation
WRITER_RPS = 1.5  # Below the product's 120 commands a minute for each person
LIVE_DUTIES = 6  # Duties each writer keeps, so a long run does not grow the rota
SLOT_HOURS = (6, 10, 14, 18)
SIGN_IN_SECONDS = 900  # The most that everybody together may take to sign in
RUN_WAIT_SECONDS = 900
LOCK_LIMIT_MS = 3000  # The product's command_lock_timeout_ms
GROWTH_PERCENT = 20
SLOW_REQUEST_MS = 3000  # A slower request stays in the log that a failed run leaves.
REASON = "Synthetic load run"


@dataclass(frozen=True)
class NormalDay:
    """What a normal day is assumed to be. These are assumptions, not measurements: the owner may change them here."""
    staff: int = 200  # The size of department that the product is meant for, all signed in at once.
    page_seconds: float = 60  # In ordinary time each person looks something up about once a minute: 3 pages a second in all.
    busy_page_seconds: float = 30  # Just after a rota is published, people open pages twice as often: 7 a second in all.
    busy_seconds: float = 180  # The interest in a new rota is over in about three minutes. It comes once, half way.
    swaps_per_minute: float = 4  # Swapping is rare beside reading. Each offer, acceptance or withdrawal counts as one.
    swap_pairs: int = 2  # Two pairs are enough to keep that rate and still overlap now and then.
    shared_planners: int = 2  # Two planners on one rota meet each other's changes, which is the risky case.
    own_planners: int = 2  # Two more planners show whether work on other rotas is held up.
    save_seconds: tuple = (20, 40)  # A planner needs about this long to decide on the next change.
    check_seconds: tuple = (240, 360)  # Somebody checks the shared rota now and then.
    auto_schedule_seconds: float = 1200  # Another rota is auto-scheduled at the start, and again this long after each end.
    probe_seconds: float = 15  # Not a person's work: the second organisation tries to reach the first one this often.


@dataclass(frozen=True)
class BreakingPoint:
    planners: tuple = (1, 2, 4, 6)  # From one planner, who meets nobody, to more than would ever edit one rota at once.
    step_seconds: float = 120  # Long enough for some dozens of saves in each step.


@dataclass(frozen=True)
class Saturation:
    pages_per_second: tuple = (3, 6, 12, 25)  # From the ordinary pace, doubling, to 200 people who never stop clicking.
    step_seconds: float = 120  # Long enough for about 90 openings of Home in the slowest step.
    home_limit_ms: float = 2000  # People notice a wait of two seconds.


@dataclass(frozen=True)
class Profile:
    day: NormalDay
    day_seconds: int  # Measured from when everybody has signed in
    size: str  # Golden department that the auto-schedule run plans
    breaking: BreakingPoint | None = None
    saturation: Saturation | None = None
    search_minutes: int = 5  # The product default
    watch_growth: bool = False
    judge_slow_saves: bool = True  # Whether a save that ran out of time on the normal day fails the run


NORMAL_DAY = NormalDay()
PROFILES = {
    # The ordinary CI case, which proves correctness: no lost, doubled, overwritten or foreign data and no 5xx. It shares its
    # runner with other tests, so a save that runs out of time there is only reported. Ramp and soak, alone on theirs, judge it.
    "smoke": Profile(NormalDay(staff=12, page_seconds=6, busy_page_seconds=3, busy_seconds=10, swaps_per_minute=30, save_seconds=(2, 4),
                               check_seconds=(4, 8), probe_seconds=2), 30, "micro",
                     BreakingPoint((1, 3), 10), Saturation((3, 6), 10), search_minutes=1, judge_slow_saves=False),
    "ramp": Profile(NORMAL_DAY, 600, "department", BreakingPoint(), Saturation()),
    "soak": Profile(NORMAL_DAY, 2700, "department", watch_growth=True),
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
    at: float = field(default_factory=time.time)  # When it ended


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
    """One part of the load. `searching` marks a part that looks for a limit, so its timeouts are its result."""

    def __init__(self, instance, day, searching=False, judge_slow_saves=True):
        self.instance, self.day, self.searching, self.judge_slow_saves = instance, day, searching, judge_slow_saves
        self.page_seconds = day.page_seconds  # The pace of each reader now
        self.pages = []  # When each page was open, with all its data
        self.calls, self.failures, self.limits = [], Counter(), Counter()
        self.ledgers = defaultdict(Ledger)  # One for each rota
        self.swaps = {}
        self.unsettled = []  # Commands whose outcome stayed unknown: (user, key, what to record if they were saved)
        self.jobs = []
        self.steps = []  # (planners or pages a second, from, until)
        self.steady_from, self.steady_until = 0.0, float("inf")
        self.stop = asyncio.Event()

    def fail(self, message, capacity=False, slow_save=False):
        """`capacity`: the server was too busy, which a search for a limit looks for and a normal day must not meet.
        `slow_save`: no more than a write or a check that ran out of time, which the ordinary CI case also excuses."""
        excused = (capacity and self.searching) or (slow_save and not self.judge_slow_saves)
        (self.limits if excused else self.failures)[message] += 1

    def more(self, rounds):
        """On the normal day every journey finishes one round, so a slow machine still checks all of them."""
        return (rounds == 0 and not self.searching) or not self.stop.is_set()

    async def step(self, crew, size, seconds):
        """Let the crew work, and note the time for the report."""
        begun = time.time()
        await crew.watch(seconds)
        self.steps.append((size, begun, time.time()))

    async def pause(self, seconds):
        """Think time that ends early when the run stops."""
        try:
            await asyncio.wait_for(self.stop.wait(), seconds)
        except TimeoutError:
            pass

    async def next_page(self, share):
        """Wait for `share` of the time between two pages. A new pace applies at once, but does not make everybody click at once."""
        while share > 0 and not self.stop.is_set():
            pace, begun = self.page_seconds, time.monotonic()
            await self.pause(min(1, share * pace))
            share -= max(time.monotonic() - begun, 0.001) / pace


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
            self.run.fail(f"{name}: HTTP {reply.status_code} {code or ''}".strip(), capacity=reply.status_code == 503,
                          slow_save=reply.status_code == 503 and code == "COMMAND_WRITE_TIMEOUT")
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

    async def settled_command(self, name, kind, payload, record, target=None, revision=None, allowed=(), gate=None):
        """Send a command until its outcome is known, and `record` a saved result. Returns (reply or None, key)."""
        key = str(uuid.uuid4())
        for attempt in range(6):
            if gate:
                await gate.wait()
            reply = await self.command(name, kind, payload, target, revision, allowed, key)
            if reply is None or reply.status_code >= 500:
                # The receipt settles it, and the same key cannot save twice.
                receipt = await self.call(name.partition(":")[0] + ": receipt", "GET", "/api/commands/" + key,
                                          allowed={"RECEIPT_NOT_FOUND"})
                if receipt is None or not receipt.is_success:
                    continue
                reply = receipt
            if reply.is_success:
                record(result_of(reply))
            return reply, key
        self.run.fail(f"{name.partition(':')[0]}: the outcome of a write stayed unknown", capacity=True, slow_save=True)
        self.run.unsettled.append((self, key, record))
        return None, key


def result_of(reply):
    """The result of a command, from its own reply or from its receipt."""
    body = reply.json()
    return body.get("result", body)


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
    await run.next_page(rng.uniform(0, 1))  # Nobody starts at the same moment.
    rounds = 0
    while run.more(rounds):
        for page in order:
            begun, replies = time.monotonic(), []
            for path in pages[page]:
                replies.append(await user.call(f"{page}: {path.partition('?')[0]}", "GET", path))
            if all(reply is not None and reply.is_success for reply in replies):
                run.pages.append(time.time())
            # The pace runs from one opening to the next. Whoever waited longer than that for a page opens the next at once.
            await run.next_page(rng.uniform(0.5, 1.5) - (time.monotonic() - begun) / run.page_seconds)
            if not run.more(rounds):
                return
        rounds += 1


async def current_revision(user, workspace_id):
    reply = await user.call("planner: revision", "GET", f"/api/workspaces/{workspace_id}?view=compact")
    return reply.json()["workspace"]["revision"] if reply is not None and reply.is_success else None


async def save_duty(run, user, rota, kind, payload, state, gate, rng, finish, replay=False):
    """Save against the newest revision, as the planner does after a conflict. Return the duty id once it is stored.

    `finish` saves even after the load stops."""
    name = "save duty: " + kind
    while finish or not run.stop.is_set():
        base = await current_revision(user, rota)
        if base is None:
            await asyncio.sleep(1)
            continue
        duty = lambda body: payload.get("shift_id") or (payload.get("shift_ids") or [body.get("shift_id")])[0]
        record = lambda body: run.ledgers[rota].record(duty(body), base, body["workspace"]["revision"], state)
        reply, key = await user.settled_command(name, kind, payload, record, revision=base, allowed={"STALE_REVISION"}, gate=gate)
        if reply is None:
            return None
        if not reply.is_success:
            if reply.status_code != 409:
                return None
            await run.pause(rng.uniform(0.05, 0.4))
            continue
        body = result_of(reply)
        if replay:
            await gate.wait()
            again = await user.command("save duty: replay", kind, payload, revision=base, key=key)
            if again is not None and again.is_success and again.json().get("shift_id") != body.get("shift_id"):
                run.fail("save duty: a replay returned another duty")
        return duty(body)
    return None


async def write_duties(run, user, data, rota, person, rng, keep, pause=(0, 0)):
    """Create, edit and remove duties on a rota, `pause` seconds apart, and keep the newest `keep`."""
    gate, kept, number = RateGate(WRITER_RPS), [], 0
    slots = [(day, hour) for day in range(28) for hour in SLOT_HOURS]
    while run.more(number):
        finish = number == 0
        day, hour = slots[number % len(slots)]
        start = datetime.combine(data["rotas"][rota] + timedelta(days=day), clock(hour), timezone.utc)

        def duty(minutes, people):
            begin, end = start + timedelta(minutes=minutes), start + timedelta(hours=3)
            span = {"start": begin.isoformat(), "end": end.isoformat()}
            return ({"workspace_id": rota, "assignment_type_id": data["type"], "location_id": data["location"],
                     "service_ids": [data["service"]], "attributes": {}, **span,
                     "participants": [{"person_id": pid, **span} for pid in people]}, duty_state(begin, end, people))

        async def save(kind, payload, state, replay=False):
            await run.pause(rng.uniform(*pause))
            return await save_duty(run, user, rota, kind, payload, state, gate, rng, finish, replay)

        shift_id = await save("shift.create", *duty(0, []), replay=number % 4 == 0)
        if shift_id:
            kept.append(shift_id)
            payload, state = duty(rng.choice((15, 30, 45)), [person])
            await save("shift.update", {**payload, "shift_id": shift_id}, state)
        if len(kept) > keep:
            await save("shift.action", {"workspace_id": rota, "shift_ids": [kept.pop(0)], "action": "remove", "reason": REASON}, None)
        number += 1


async def swap_duties(run, proposer, recipient, duty):
    """Offer a duty, let the colleague accept it, then withdraw, so that the same duty can be offered again."""
    rounds, pause = 0, 60 * run.day.swap_pairs / run.day.swaps_per_minute
    await run.pause(random.uniform(0, pause))
    while run.more(rounds):
        expires = datetime.now(timezone.utc) + timedelta(days=1)
        swap = {}

        def record(body):
            swap.update(body["swap"])
            run.swaps[swap["id"]] = (proposer, swap["revision"], swap["status"])

        for user, action, payload in (
                (proposer, "offer", {"kind": "give", "publication_id": duty["publication"], "assignment_id": duty["assignment"],
                                     "recipient_person_id": duty["recipient"], "expires_at": expires.isoformat(), "reason": REASON}),
                (recipient, "accept", {"reason": REASON}), (proposer, "withdraw", {"reason": REASON})):
            reply, _ = await user.settled_command(f"swap: {action}", "swap." + action, payload, record,
                                                  swap.get("id"), swap.get("revision"))
            if reply is None or not reply.is_success:
                return
            await run.pause(random.uniform(0.5, 1.5) * pause)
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
            run.fail(f"{label}: did not finish in {RUN_WAIT_SECONDS} seconds", capacity=True)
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
        # After the load has stopped, a check that never started is a fault in every part.
        late = job.get("error_code") == "CHECK_NOT_STARTED" and not label.startswith("final")
        run.fail(f"{label}: ended as {status} {job.get('error_code') or ''}".strip(), capacity=late, slow_save=late)
    return job


async def repeat_job(run, user, label, workspace_id, payload, pause, rng=random):
    rounds = 0
    while run.more(rounds):
        await run_job(run, user, label, workspace_id, payload)
        rounds += 1
        await run.pause(rng.uniform(*pause))


async def probe_other_organisation(run, user, data):
    """A coordinator of the second organisation asks for the first one's records and must find nothing."""
    rounds = 0
    while run.more(rounds):
        for path in (f"/api/workspaces/{data['shared']}", f"/api/publications/{data['publication']}"):
            reply = await user.call("other organisation: read", "GET", path, allowed={"NOT_FOUND"})
            if reply is not None and reply.is_success:
                run.fail("other organisation: a record of the first organisation was readable")
        reply = await user.command("other organisation: write", "shift.action", {"workspace_id": data["shared"],
            "shift_ids": [str(uuid.uuid4())], "action": "remove", "reason": REASON}, revision=1, allowed={"NOT_FOUND"})
        if reply is not None and reply.is_success:
            run.fail("other organisation: a write to the first organisation was accepted")
        rounds += 1
        await run.pause(run.day.probe_seconds)


async def check_results(run, planner):
    """Compare the stored records with every acknowledged write, after the load has stopped."""
    for user, key, record in run.unsettled:
        receipt = await user.call("final: receipt", "GET", "/api/commands/" + key, allowed={"RECEIPT_NOT_FOUND"})
        if receipt is None:
            run.fail("final: a receipt could not be read")
        elif receipt.is_success:
            record(result_of(receipt))
    for number, (rota, ledger) in enumerate(run.ledgers.items()):
        if number == 0:
            await run_job(run, planner, "final rota check", rota, {"kind": "validation"})
        reply = await planner.call("final: rota", "GET", f"/api/workspaces/{rota}")
        if reply is None or not reply.is_success:
            run.fail("final: a rota could not be read")
            continue
        stored = {row["id"]: duty_state(row["start"], row["end"], [p["person_id"] for p in row["participants"]])
                  for row in reply.json()["shifts"]}
        for problem in ledger.problems(stored):
            run.fail("rota: " + problem)
    for swap_id, (owner, revision, status) in run.swaps.items():
        reply = await owner.call("final: swap", "GET", "/api/swaps/" + swap_id)
        saved = reply.json()["swap"] if reply is not None and reply.is_success else {}
        if (saved.get("revision"), saved.get("status")) != (revision, status):
            run.fail("swap: the stored state differs from the acknowledged one")


class Crew:
    """The people working in one part. Leaving it stops the load and lets everybody finish what they began."""

    def __init__(self, run):
        self.run, self.tasks = run, []

    def begin(self, work):
        self.tasks.append(asyncio.create_task(work))

    async def watch(self, seconds, until=lambda: False):
        """Let them work. A defect in the harness, or the end of the instance, stops the run at once."""
        end = time.monotonic() + seconds
        while time.monotonic() < end and not until():
            for task in self.tasks:
                if task.done():
                    task.result()
            self.run.instance.require(self.run.instance.origin)
            await asyncio.sleep(0.25)

    async def __aenter__(self):
        return self

    async def __aexit__(self, failed, *_):
        self.run.stop.set()
        try:
            if not failed:
                _, unfinished = await asyncio.wait(self.tasks, timeout=RUN_WAIT_SECONDS)
                for task in set(self.tasks) - unfinished:
                    task.result()
                if unfinished:
                    self.run.fail(f"{len(unfinished)} people did not finish in {RUN_WAIT_SECONDS} seconds")
        finally:
            for task in self.tasks:
                task.cancel()
            await asyncio.gather(*self.tasks, return_exceptions=True)


class People:
    """Everybody with a session, which all parts use."""

    def __init__(self, run, profile, data):
        ours = lambda name: User(run, name, data["password"], data["other_markers"])
        day = profile.day
        self.planners = [ours(f"load-planner-{n}") for n in range(planner_count(profile) - 2)]
        self.checker, self.scheduler = (ours(f"load-planner-{n}") for n in range(planner_count(profile) - 2, planner_count(profile)))
        self.staff = [ours(f"load-staff-{n}") for n in range(day.staff)]
        # Separate sessions keep the first requests of a pair independent of their browsing.
        self.pairs = [(ours(f"load-staff-{n * 2}"), ours(f"load-staff-{n * 2 + 1}"), data["duties"][n * 2])
                      for n in range(min(day.swap_pairs, day.staff // 2))]
        self.others = [User(run, "b_" + role, data["password"], data["our_markers"]) for role in OTHER_USERS]

    def readers(self):
        return [*self.staff, *self.others[1:]]

    def join(self, run):
        """Everybody goes on in another part of the load."""
        for user in self.everybody():
            user.run = run

    def everybody(self):
        return [*self.planners, self.checker, self.scheduler, *(user for a, b, _ in self.pairs for user in (a, b)),
                *self.others, *self.staff]


def planner_count(profile):
    """The accounts that save duties, then one that checks rotas and one that runs auto-schedule."""
    return max([profile.day.shared_planners + profile.day.own_planners, *(profile.breaking.planners if profile.breaking else ())]) + 2


def save_as_usual(run, crew, people, data, rotas, seed):
    """The planners at their normal pace, each on their rota in `rotas`."""
    for number, rota in enumerate(rotas):
        keep = LIVE_DUTIES if number % 2 else 0  # Every second planner removes each duty again.
        crew.begin(write_duties(run, people.planners[number], data, rota, data["people"][number], random.Random(seed + number), keep,
                                run.day.save_seconds))


def read_pages(run, crew, people, data, seed):
    for number, user in enumerate(people.readers()):
        crew.begin(browse(run, user, data, random.Random(seed + number)))


async def normal_day(run, profile, people, data):
    day, gate, signed_in = run.day, asyncio.Semaphore(2), []  # The product verifies four passwords at a time and refuses more.
    readers = {id(user): number for number, user in enumerate(people.readers())}

    async def join(user):
        signed_in.append(await user.sign_in(gate))
        if signed_in[-1] and id(user) in readers:
            await browse(run, user, data, random.Random(1000 + readers[id(user)]))

    async with Crew(run) as crew:
        everybody = people.everybody()
        for user in everybody:
            crew.begin(join(user))
        await crew.watch(SIGN_IN_SECONDS, until=lambda: len(signed_in) == len(everybody))
        if len(signed_in) < len(everybody):
            run.fail(f"sign in: {len(everybody) - len(signed_in)} people waited over {SIGN_IN_SECONDS} seconds")
        run.steady_from = time.time()
        save_as_usual(run, crew, people, data, data["normal"], 0)
        crew.begin(repeat_job(run, people.checker, "rota check", data["shared"], {"kind": "validation"}, day.check_seconds, random.Random(1)))
        crew.begin(repeat_job(run, people.scheduler, "auto-schedule", data["golden"], {"kind": "generation", "generation_options": {
            **data["generation_options"], "search_minutes": profile.search_minutes}}, (day.auto_schedule_seconds,) * 2))
        crew.begin(probe_other_organisation(run, people.others[0], data))
        for proposer, recipient, duty in people.pairs:
            crew.begin(swap_duties(run, proposer, recipient, duty))
        ordinary = (profile.day_seconds - day.busy_seconds) / 2
        for pace, seconds in ((day.page_seconds, ordinary), (day.busy_page_seconds, day.busy_seconds), (day.page_seconds, ordinary)):
            run.page_seconds = pace
            await run.step(crew, round(len(readers) / pace, 1), seconds)
        run.steady_until = time.time()
    await check_results(run, people.planners[0])


async def breaking_point(run, plan, people, data):
    """Ordinary reading, and planners who save to one rota as fast as they can, more of them at each step."""
    async with Crew(run) as crew:
        read_pages(run, crew, people, data, 2000)
        writers = 0
        for target in plan.planners:
            for number in range(writers, target):
                crew.begin(write_duties(run, people.planners[number], data, data["heavy"], data["people"][number],
                                        random.Random(100 + number), LIVE_DUTIES if number else 0))
            writers = target
            await run.step(crew, writers, plan.step_seconds)
    await check_results(run, people.planners[0])


async def saturation(run, plan, people, data):
    """The planners save as on the normal day, on rotas of this part. The staff open more pages at each step."""
    readers = len(people.readers())
    run.page_seconds = readers / plan.pages_per_second[0]
    async with Crew(run) as crew:
        read_pages(run, crew, people, data, 3000)
        save_as_usual(run, crew, people, data, data["saturation"], 200)
        for pages in plan.pages_per_second:
            run.page_seconds = readers / pages
            await run.step(crew, pages, plan.step_seconds)
    await check_results(run, people.planners[0])


async def drive(instance, profile, data, secrets):
    """Run the parts of a profile and return the run of each. `secrets` receives what the users sign in with."""
    runs = {"normal_day": Run(instance, profile.day, judge_slow_saves=profile.judge_slow_saves)}
    people = People(runs["normal_day"], profile, data)
    clients = people.everybody()
    try:
        await normal_day(runs["normal_day"], profile, people, data)
        for name, work, plan in (("breaking_point", breaking_point, profile.breaking), ("saturation", saturation, profile.saturation)):
            if plan:
                runs[name] = Run(instance, profile.day, searching=True)
                people.join(runs[name])
                await work(runs[name], plan, people, data)
    finally:
        for user in clients:
            secrets.update(value for value in (user.password, *user.client.cookies.values()) if value)
        await asyncio.gather(*(user.client.aclose() for user in clients))
    return runs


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


LOCK_WAITS = """
SELECT waiting.pid, held.locktype, waiting.query,
       extract(epoch FROM clock_timestamp() - held.waitstart) * 1000 AS waited_ms,
       extract(epoch FROM clock_timestamp() - holder.xact_start) * 1000 AS holder_ms,
       EXISTS (SELECT 1 FROM pg_locks own WHERE own.pid = holder.pid AND own.locktype = 'advisory' AND own.granted) AS holder_writes
FROM pg_stat_activity waiting
JOIN pg_locks held ON held.pid = waiting.pid AND NOT held.granted AND held.waitstart IS NOT NULL
CROSS JOIN LATERAL unnest(pg_blocking_pids(waiting.pid)) AS blocking(pid)
JOIN pg_stat_activity holder ON holder.pid = blocking.pid
WHERE waiting.datname = current_database()"""


def waited_for(locktype, query):
    """The lock in plain words. Everything that changes a rota first updates its row in `workspaces`."""
    if locktype == "advisory":
        return "the write lock"
    table = re.search(r"\b(?:UPDATE|INTO|FROM)\s+(\w+)", query, re.IGNORECASE)
    return "the same rota" if table and table[1].lower() == "workspaces" else f"a row of {table[1] if table else 'another table'}"


def lock_waits(db):
    """Who waits for whom in the database at this moment."""
    from sqlalchemy import text
    return [{"at": time.time(), "pid": row["pid"], "for": waited_for(row["locktype"], row["query"]), "waited_ms": round(row["waited_ms"]),
             "holder_ms": round(row["holder_ms"] or 0), "holder_writes": row["holder_writes"]} for row in db.execute(text(LOCK_WAITS)).mappings()]


def explain_timeouts(commands, waits, since, until):
    """What each command that gave up on a lock was waiting for. The log gives the moment and how far the command had come,
    the samples show who waited then. A sample does not name its command, so only a wait that fits is taken: not the write
    lock while the command was still preparing, and no wait that had already lasted longer than a lock may take. Without
    exactly one that fits, the report says so."""
    found = []
    for command in commands:
        if "gave_up" not in command or not since <= command["gave_up"] <= until:
            continue
        asked = "prepared" in command and not command.get("locked")  # It had asked for the write lock and not got it.
        last = {}
        for wait in waits:
            left = (command["gave_up"] - wait["at"]) * 1000
            if -100 <= left <= 1500 and (wait["for"] == "the write lock") == asked and 1000 <= wait["waited_ms"] + left <= LOCK_LIMIT_MS + 300:
                last[wait["pid"]] = wait
        wait = next(iter(last.values())) if len(last) == 1 else None
        found.append({"command": command["kind"], **({"for": "not seen" if not last else "not clear: several waited"} if wait is None else {
            key: wait[key] for key in ("for", "waited_ms", "holder_ms", "holder_writes")})})
    return found


class Sampler(threading.Thread):
    """Read memory, database connections and queue depth once a second, outside the load's event loop."""

    def __init__(self, instance, database_url):
        super().__init__(daemon=True)
        self.roots = dict(zip(("api_memory_mb", "worker_memory_mb"), (process.pid for process in instance.processes), strict=True))
        self.database_url, self.finished = database_url, threading.Event()
        self.samples, self.waits, self.error = [], [], None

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
                    self.samples.append({"at": time.time(), **process_memory(self.roots), **row})
                    self.waits += lock_waits(db)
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


def worth_keeping(line):
    """Whether a line of the server log is a warning, an error or a slow request."""
    try:
        row = json.loads(line)
        return row["level"] != "INFO" or (row["message"] == "http_request" and row["duration_ms"] >= SLOW_REQUEST_MS)
    except (ValueError, KeyError, TypeError):
        return not line.startswith("INFO:")  # A traceback, or a line of the web server itself


def shorten_log(source, kept, secrets):
    """Write the lines worth keeping. A log that holds a password or a session is not kept, and the answer is False."""
    kept.parent.mkdir(parents=True, exist_ok=True)
    with source.open(encoding="utf-8", errors="replace") as lines, kept.open("w", encoding="utf-8") as file:
        for line in lines:
            if any(secret in line for secret in secrets):
                break
            if worth_keeping(line):
                file.write(line)
        else:
            return True
    kept.unlink()
    return False


SAVE_STAGES = {"queue_ms": "Queue for a thread or connection", "prepare_ms": "Prepare: sign-in, checks, and waits for rows",
               "lock_wait_ms": "Wait for the write lock", "lock_held_ms": "Work while holding it", "other_ms": "Other"}


def command_times(path):
    """Where each command spent its time, from the server's own log.

    The write lock is one for the whole server, not one for each rota. Before it asks for that lock, a save prepares its
    checks in a pass that waits for locked rows. The log gives that pass one time, so its waits and its work stay together."""
    commands = defaultdict(lambda: {"timed_out_in": None, **dict.fromkeys(SAVE_STAGES, 0.0)})
    instant = lambda row: datetime.fromisoformat(row["ts"]).timestamp()
    with Path(path).open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            if '"correlation_id"' not in line:
                continue
            try:
                row = json.loads(line)
                key, message = row["correlation_id"], row["message"]
            except (ValueError, KeyError, TypeError):
                continue
            if message == "command_handler_started":
                commands[key].update(kind=row["command_kind"], handled=instant(row), queue_ms=row["threadpool_wait_ms"])
            if key not in commands:
                continue
            command = commands[key]
            if message.startswith("write_") and "command_kind" not in row:
                continue  # A small write beside the command, such as counting it for the rate limit
            if message == "write_attempt_started":
                command.setdefault("prepared", instant(row))
            elif message == "write_connection_acquired":
                command["queue_ms"] += row["pool_wait_ms"]
            elif message == "write_lock_acquired":
                command["lock_wait_ms"] += row["lock_wait_ms"]
                command["locked"] = True
            elif message in ("write_phase_completed", "write_phase_failed") and row["phase"] in ("operation", "flush", "commit"):
                if command.get("locked"):  # Small writes beside the command take no write lock.
                    command["lock_held_ms"] += row["phase_wait_ms"]
            elif message == "database_wait_timeout":
                command["gave_up"] = instant(row)
            elif message == "http_request":
                command.update(status=row["status"], total_ms=row["duration_ms"], at=instant(row))
                command["prepare_ms"] = max(0.0, (command.get("prepared", instant(row)) - command["handled"]) * 1000)
                command["other_ms"] = max(0.0, row["duration_ms"] - sum(command[stage] for stage in SAVE_STAGES if stage != "other_ms"))
                if row["status"] == 503:
                    command["timed_out_in"] = "writing" if "prepared" in command else "preparing"
    return [command for command in commands.values() if "status" in command]


def save_times(commands, since, until):
    """The average time of a stored save, by stage, where saves timed out, and which commands held the write lock."""
    rows = [row for row in commands if since <= row["at"] <= until]
    saves = [row for row in rows if row["kind"].startswith("shift.")]
    stored = [row for row in saves if row["status"] < 400]
    held = Counter()
    for row in rows:
        held[row["kind"].partition(".")[0]] += row["lock_held_ms"]
    return {"stored": len(stored), "timed_out": dict(Counter(row["timed_out_in"] for row in saves if row["timed_out_in"])),
            "average_ms": {stage: round(statistics.fmean(row[stage] for row in stored)) for stage in SAVE_STAGES} if stored else {},
            "write_lock_held": {kind: round(value / 1000 / (until - since), 3) for kind, value in held.most_common() if value}}


def is_save(call):
    return call.name.startswith("save duty: shift.")


def step_report(run, commands, since, until):
    """The reading and the saving between two moments."""
    calls = [call for call in run.calls if since <= call.at <= until]
    saves, home = ([call for call in calls if chosen(call)] for chosen in (is_save, lambda call: call.name == "home: /api/home"))
    stored = [call for call in saves if call.ok and call.status < 400]
    rate = lambda count: round(count / (until - since), 3)
    too_busy = lambda found: sum(call.status in (None, 503) for call in found)
    return {"pages_per_second": rate(sum(since <= at <= until for at in run.pages)), "requests_per_second": rate(len(calls)),
            "home_p50_ms": percentile([call.ms for call in home], 0.5), "home_p95_ms": percentile([call.ms for call in home], 0.95),
            "too_busy": too_busy(calls), "sent": len(saves), "stored": len(stored), "sent_per_second": rate(len(saves)),
            "stored_per_second": rate(len(stored)), "timed_out": too_busy(saves), "p50_ms": percentile([call.ms for call in saves], 0.5),
            "p95_ms": percentile([call.ms for call in saves], 0.95), "saves": save_times(commands, since, until)}


def search_report(run, commands, unit):
    """A part that looks for a limit. `unit` names what grows from step to step."""
    failures = dict(run.failures)
    if not any(is_save(call) and call.ok for call in run.calls):
        failures["the run did not exercise: saves"] = 1
    return {"passed": not failures, "failures": failures, "reported_only": dict(run.limits), "correctness": correctness(run),
            "steps": [{unit: size, **step_report(run, commands, since, until)} for size, since, until in run.steps]}


def breaking_report(run, commands):
    """With the first step at which a save timed out."""
    part = search_report(run, commands, "writers")
    first = next((step for step in part["steps"] if step["timed_out"]), None)
    return {**part, "first_timeout": first and {key: first[key] for key in ("writers", "sent_per_second", "stored_per_second")}}


def saturation_report(run, commands, plan):
    """With the first steps at which Home was slow and the server too busy, and the most that it served."""
    part = search_report(run, commands, "asked")
    first = lambda found: next((step["asked"] for step in part["steps"] if found(step)), None)
    return {**part, "home_limit_ms": plan.home_limit_ms, "slow_home_at": first(lambda step: (step["home_p95_ms"] or 0) > plan.home_limit_ms),
            "too_busy_at": first(lambda step: step["too_busy"]),
            "most_pages_per_second": max(step["pages_per_second"] for step in part["steps"]),
            "most_requests_per_second": max(step["requests_per_second"] for step in part["steps"])}


def correctness(run):
    return {"accepted_duty_writes": sum(ledger.accepted for ledger in run.ledgers.values()),
            "duties_checked": sum(len(ledger.duties) for ledger in run.ledgers.values()), "swaps_checked": len(run.swaps)}


def build_report(name, profile, runs, sampler, commands, machine):
    """The normal day at the top level, and each search for a limit under its own name."""
    run = runs["normal_day"]
    grouped, seconds = defaultdict(list), run.steady_until - run.steady_from
    for call in run.calls:
        # Times count from when everybody has signed in; faults count from the start.
        if call.name == "sign in" or run.steady_from <= call.at <= run.steady_until:
            grouped[call.name].append(call)
    endpoints = {}
    for key, calls in sorted(grouped.items()):
        times = [call.ms for call in calls]
        errors = sum(not call.ok for call in calls)
        endpoints[key] = {"requests": len(calls), "p50_ms": percentile(times, 0.5), "p95_ms": percentile(times, 0.95),
                          "p99_ms": percentile(times, 0.99), "errors": errors, "error_rate": round(errors / len(calls), 4),
                          "expected_refusals": sum(call.ok and (call.status or 0) >= 400 for call in calls),
                          "requests_per_second": round(len(calls) / seconds, 2)}
    requests = sum(row["requests"] for key, row in endpoints.items() if key != "sign in")
    failures = dict(run.failures)
    if missing := missing_work(run):
        failures["the run did not exercise: " + ", ".join(missing)] = 1
    if sampler.error or not sampler.samples:
        failures[f"server measurements stopped: {sampler.error or 'no samples'}"] = 1
    parts = {"breaking_point": None, "saturation": None}
    if "breaking_point" in runs:
        parts["breaking_point"] = breaking_report(runs["breaking_point"], commands)
    if "saturation" in runs:
        parts["saturation"] = saturation_report(runs["saturation"], commands, profile.saturation)
    for title, part in parts.items():
        failures.update({f"{title.replace('_', ' ')}: {message}": count for message, count in (part or {"failures": {}})["failures"].items()})
    samples = [row for row in sampler.samples if row["at"] <= run.steady_until]
    measures = [key for key in (samples or [{}])[0] if key != "at"]
    steady = [row for row in samples if row["at"] >= run.steady_from]
    server = {key: {"peak": max(row[key] for row in samples),
                    **({"steady": growth([row[key] for row in steady])} if profile.watch_growth else {})} for key in measures}
    return {
        "schema": "shiftez.performance.self.v4", "profile": name, "passed": not failures, "failures": failures,
        "reported_only": dict(run.limits), "normal_day": asdict(profile.day), "load_seconds": round(seconds, 1), "requests": requests,
        "requests_per_second": round(requests / seconds, 2), "endpoints": endpoints, "server": server,
        "saves": save_times(commands, run.steady_from, run.steady_until), "jobs": run.jobs, "correctness": correctness(run),
        "spells": [{"spell": spell, "asked": size, **step_report(run, commands, since, until)}
                   for spell, (size, since, until) in zip(SPELLS, run.steps)], **parts,
        "revision": os.environ.get("GITHUB_SHA"), "machine": machine, "timeouts": explain_timeouts(commands, sampler.waits, run.steady_from, run.steady_until), "load_average": [round(n, 1) for n in os.getloadavg()],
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


def listed(title, messages):
    return [f"**{title}**", "", *(f"- {name} (x{count})" for name, count in messages.items()), ""] if messages else []


def shares(held):
    return ", ".join(f"{kind} {share:.0%}" for kind, share in held.items()) or "no command"


def number(value):
    return "-" if value is None else f"{value:.0f}"


SPELLS = ("ordinary", "busy", "ordinary again")


def step_table(title, steps):
    """What was asked in each step, what the server gave, and how long Home and saves took."""
    lines = [f"| {title} | Pages opened/s | Requests/s | Home p50 ms | Home p95 ms | 503 or timeout | Saves sent | Stored | Stored/s | "
             "Saves timed out | Save p50 ms | Save p95 ms | Write lock held by |", "|--:|" + "--:|" * 11 + "---|"]
    for step in steps:
        lines.append(f"| {step.get('writers', step.get('asked'))}{' (busy)' if step.get('spell') == 'busy' else ''} | {step['pages_per_second']:.1f} | {step['requests_per_second']:.1f} | "
                     f"{number(step['home_p50_ms'])} | {number(step['home_p95_ms'])} | {step['too_busy']} | {step['sent']} | {step['stored']} | "
                     f"{step['stored_per_second']} | {step['timed_out']} | {number(step['p50_ms'])} | {number(step['p95_ms'])} | "
                     f"{shares(step['saves']['write_lock_held'])} |")
    return [*lines, ""]


def checked(part):
    found = part["correctness"]
    return (f"Checked against the stored rotas: {found['accepted_duty_writes']} accepted duty writes on {found['duties_checked']} duties, "
            f"and {found['swaps_checked']} swaps.")


def verdict(report):
    """The machine is a remark. It never turns a failure into a pass."""
    if report["passed"]:
        return "passed"
    return "ShiftEZ FAILED" + (" on a slow machine" if machine_speed.is_slow(report["machine"]) else "")


def timeout_table(timeouts):
    if not timeouts:
        return []
    ms = lambda value: "-" if value is None else f"{value / 1000:.1f}"
    does = {True: "writing, with the write lock", False: "preparing, without the write lock", None: "-"}
    return ["**What the commands that gave up on a lock waited for** (PostgreSQL, asked once a second)", "",
            "| Command | Waited for | Seconds waited | The holder was | Its transaction, seconds |", "|---|---|--:|---|--:|",
            *(f"| {row['command']} | {row['for']} | {ms(row.get('waited_ms'))} | {does[row.get('holder_writes')]} | {ms(row.get('holder_ms'))} |"
              for row in timeouts), ""]


def markdown(report):
    day, breaking, full = report["normal_day"], report["breaking_point"], report["saturation"]
    pause = lambda pair: f"{pair[0]:g} to {pair[1]:g} s"
    lines = [f"### Load test: {report['profile']}: {verdict(report)}", "",
             "#### Normal day (decides pass or fail)", "",
             f"{day['staff']} staff open a page about every {day['page_seconds']:g} s, and about every {day['busy_page_seconds']:g} s in one busy "
             f"spell of {day['busy_seconds']:g} s. About {day['swaps_per_minute']:g} swap steps a minute. {day['shared_planners']} planners share a "
             f"rota and {day['own_planners']} have their own; each saves every {pause(day['save_seconds'])}. A rota check runs every "
             f"{pause(day['check_seconds'])}, beside an auto-schedule run. {report['requests']} requests in {report['load_seconds']} s "
             f"({report['requests_per_second']}/s) after everybody had signed in. Times are reported, not judged. "
             f"Machine: {report['machine']['processors']} x {report['machine']['processor']}, "
             f"{machine_speed.note(report['machine'])} for the fixed work of `scripts/machine_speed.py`.", "",
             *listed("Failures", report["failures"]), *listed("Out of time (does not fail this profile)", report["reported_only"]), *step_table("Pages asked/s", report["spells"]),
             *timeout_table(report["timeouts"])]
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
    lines += ["", checked(report), ""]
    if breaking:
        first = breaking["first_timeout"]
        lines += ["#### Breaking point of saves (reported only)", "",
                  "The staff read at the ordinary pace. Planners save to one rota without pause. Nothing else runs.", "",
                  f"**The first saves timed out with {first['writers']} such planner{'s' * (first['writers'] > 1)}: {first['sent_per_second']} "
                  f"saves sent and {first['stored_per_second']} stored a second.**" if first else "**No save timed out.**", "",
                  *step_table("Planners", breaking["steps"]), *listed("Too busy (does not fail the run)", breaking["reported_only"]),
                  checked(breaking), ""]
    if full:
        reached = lambda pages: "at no step" if pages is None else f"at {pages} pages asked a second"
        lines += ["#### Saturation (reported only)", "",
                  "The planners save as on the normal day, and the staff open more pages at each step. Nothing else runs.", "",
                  f"**Home p95 passed {full['home_limit_ms'] / 1000:g} s {reached(full['slow_home_at'])}. The first 503 or timeout came "
                  f"{reached(full['too_busy_at'])}. The most served was {full['most_pages_per_second']:.1f} pages and "
                  f"{full['most_requests_per_second']:.1f} requests a second.**", "",
                  *step_table("Pages asked/s", full["steps"]), *listed("Too busy (does not fail the run)", full["reported_only"]), checked(full), ""]
    lines += ["#### Where the time of a stored save goes", "",
              "Average ms, from the server log. The write lock is one for the whole server.", "",
              f"| Part | Stored | {' | '.join(SAVE_STAGES.values())} | Timed out preparing | Timed out writing |",
              "|---|" + "--:|" * (len(SAVE_STAGES) + 3)]
    rows = [("Normal day", report["saves"]), *((f"{step['writers']} without pause", step["saves"]) for step in (breaking or {"steps": []})["steps"]),
            *((f"{step['asked']} pages/s", step["saves"]) for step in (full or {"steps": []})["steps"])]
    for title, row in rows:
        stages = " | ".join(str(row["average_ms"].get(stage, "-")) for stage in SAVE_STAGES)
        lines.append(f"| {title} | {row['stored']} | {stages} | {row['timed_out'].get('preparing', 0)} | {row['timed_out'].get('writing', 0)} |")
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
                  for n in range(profile.day.staff)]
        db.add_all(people)
        db.flush()
        accounts = [(m.Identity(issuer="local-development", subject=f"load-staff-{n}", display_name=person.display_name,
                                password_hash=password, person_id=person.id), "staff") for n, person in enumerate(people)]
        accounts += [(m.Identity(issuer="local-development", subject=f"load-planner-{n}", display_name=f"Load planner {n} (test)",
                                 password_hash=password), "coordinator") for n in range(planner_count(profile))]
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
    """Create the golden department, a published rota with one duty for each person, and the empty rotas that planners edit."""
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
    def planner_rotas(part):
        """The rota of each planner in one part: one that some share, then one for each of the others."""
        shared = f"Load {part} shared rota (test)"
        return [shared] * profile.day.shared_planners + [f"Load {part} own rota {n} (test)" for n in range(profile.day.own_planners)]

    # Each part has rotas of its own, so it checks exactly what it saved.
    names = {"normal": planner_rotas("normal"), "saturation": planner_rotas("saturation"), "heavy": ["Load heavy rota (test)"]}
    starts, drafts = {}, {}
    for number, name in enumerate(dict.fromkeys(name for part in names.values() for name in part)):
        start = draft_from + timedelta(days=35 * number)
        drafts[name] = rota(name, start)["id"]
        starts[drafts[name]] = start
    parts = {part: [drafts[name] for name in found] for part, found in names.items()}
    detail = h.get("coordinator", "/api/workspaces/" + published["id"])
    publication = detail["workspace"]["publication_id"]
    held = {p["person_id"]: p["id"] for shift in detail["shifts"] for p in shift["participants"]}
    duties = [{"publication": publication, "assignment": held[person], "recipient": people[(n + 1) % len(people)]}
              for n, person in enumerate(people)]
    other = seeded["other"]
    return {**base, **parts, "shared": parts["normal"][0], "heavy": parts["heavy"][0], "rotas": starts,
            "published_from": first, "today": today,
            "publication": publication, "golden": receipt["workspace"]["id"], "generation_options": receipt["generation_options"],
            "people": people, "duties": duties, "password": TEST_PASSWORD,
            "our_markers": (h.seed["organisation_id"], h.seed["department_id"], published["id"], "Load staff ", "Load room "),
            "other_markers": (other["organisation_id"], other["department_id"], *other["people"], "Second organisation ",
                              "Fictional member B")}


def run_profile(name, out):
    require_loopback_database(os.environ.get("TEST_POSTGRES_URL"))
    # Imported late: these load the test fixtures, which pin the clock that a standalone run must not keep.
    from packages.domain.time import pin_clock
    pin_clock(datetime.now(timezone.utc))
    os.environ.setdefault("ROTA_SOLVER_WORKERS", "1")  # The production default (DELIVERY.md), so the solver leaves the API a core.
    logging.disable(logging.INFO)  # The seeding helpers log every write; the server keeps its own log file.
    profile, seeded, machine = PROFILES[name], {}, machine_speed.measure()
    out.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as hidden:  # The full log is large, and `out` becomes a public artifact.
        source, kept, secrets, report = Path(hidden) / "server.log", out / "failed" / "server.log", set(), None
        try:
            report = measure(name, profile, seeded, source, secrets, machine)
        finally:
            clean = not source.exists() or shorten_log(source, kept, secrets)
            if report and report["passed"]:
                kept.unlink(missing_ok=True)
    if not clean:
        report["passed"] = False
        report["failures"]["the server log was not kept; follow SECURITY.md"] = 1
    return report


def measure(name, profile, seeded, source, secrets, machine):
    """Start an instance, run the profile against it, remove it, and build the report. The server's log goes to `source`."""
    from scripts.verify import disposable_target
    with ExitStack() as stack:
        log = stack.enter_context(source.open("wb"))
        begun = time.monotonic()
        step = lambda text: print(f"[{time.monotonic() - begun:5.1f} s] {text}", flush=True)
        step("Starting a disposable instance")
        origin, harness, _ = stack.enter_context(disposable_target(lambda h: seed_accounts(profile, h, seeded), log))
        instance = OwnedInstance(origin, harness.processes)
        step("Seeding synthetic data")
        data = seed_rotas(profile, harness, seeded)
        step(f"Running the {name} profile")
        with Sampler(instance, harness.database_url) as sampler:
            runs = asyncio.run(drive(instance, profile, data, secrets))
        step("Removing the instance")
    return build_report(name, profile, runs, sampler, command_times(source), machine)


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
