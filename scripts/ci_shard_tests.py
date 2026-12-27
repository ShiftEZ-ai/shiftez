"""Pack tests into duration-balanced CI shards, and run one shard. Planning uses the standard library only.

Seconds are test durations added together. A runner works on one test per core, so a shard's capacity is the target
wall time multiplied by the runner's cores.

A plan names whole files, or single test functions as file::test. A parametrised function too long for one shard is
named file::test@2/3: this module, loaded as a pytest plugin, keeps every third of its cases in node id order.

With CI_FAILED_NODEIDS set, the plugin also lists each failed test in that file, for the red main guard to retry.

A shard that reaches its time limit names the tests that still run, prints their stacks and stops everything it started,
so that the job ends by itself: GitHub discards the log of a job that it has to kill.
"""
import argparse
import ast
from collections import defaultdict, namedtuple
from contextlib import suppress
import faulthandler
from functools import partial
import heapq
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
MATRIX_LIMIT = 256  # GitHub rejects a matrix with more jobs.
STARTUP_SECONDS = 25  # Wall time a parallel shard spends collecting tests and starting xdist workers.
SERIAL_SECONDS = 15  # Below this, starting xdist workers costs more than it saves.
MARKS = {"tests": "not (browser or cpu_budget or wall_benchmark)",
         "browser": "browser and not (cpu_budget or wall_benchmark)"}
NO_TESTS_COLLECTED = 5
# One hung test fails by name instead of using up the 30-minute job. A test, its fixtures included, took at most 331s,
# and a browser test 195s, in nine main runs (December 2026); the same test can take twice its usual time on a slow
# runner. pytest-timeout lets a test's own @pytest.mark.timeout replace this.
TEST_TIMEOUT_SECONDS = {"tests": 600, "browser": 400}
# A test that runs this long prints every thread's stack once and goes on: pytest never stops, fails or repeats it for
# this. It names a test stuck in native code, which no test timeout can end.
STACK_DUMP_SECONDS = 180
# Wall time for all pytest runs of a shard together, or less with CI_SHARD_LIMIT_SECONDS. The 30-minute job also needs time
# to set up, stop the tests and upload its records.
SHARD_LIMIT_SECONDS = 24 * 60
STOP_SECONDS = 15  # What tests get to end after SIGTERM, before SIGKILL.
KILL_SECONDS = 5  # What the system gets to end them after that.
TIMED_OUT = 124  # As timeout(1) reports it. Pytest never uses this code.
# Starlette marks its TestClient __test__ = False, so importing it adds nothing to what a file collects.
NOT_COLLECTED = {(module, "TestClient") for module in ("fastapi.testclient", "starlette.testclient")}
MARKER_AUDIT_TEST = "tests/test_postgres_markers.py"


def _includes_marker_audit(arguments):
    return any(arg == MARKER_AUDIT_TEST or arg.startswith(f"{MARKER_AUDIT_TEST}::") for arg in arguments)


def is_browser(path):
    return Path(path).name.startswith("test_browser")


def percentile_75(values, default=5.0):
    values = sorted(values)
    return values[math.ceil(0.75 * len(values)) - 1] if values else default


def durations(history):
    """Return whole-file and per-case estimates for each test bucket."""
    records = history["files"]
    defaults = {browser: percentile_75([record["seconds"] for path, record in records.items()
                                        if is_browser(path) == browser]) for browser in (False, True)}
    per_case = {}
    for browser in (False, True):
        rates = []
        for path, record in records.items():
            if is_browser(path) != browser:
                continue
            cases = record.get("cases", {})
            items = record.get("items", {})
            count = sum(cases.get(name, 1) for name in (set(items) | set(cases)))
            if count:
                rates.append(record.get("seconds", defaults[browser]) / count)
        per_case[browser] = percentile_75(rates, defaults[browser])

    def seconds(path, depth="full"):
        record = records.get(path, {})
        full = record.get("seconds", defaults[is_browser(path)])
        return record.get("unit", full) if depth == "unit" else full

    def case_seconds(path):
        return per_case[is_browser(path)]

    seconds.case_seconds = case_seconds
    return seconds


def item_names(source):
    """Module-level test names in order, or None when only pytest can tell what the file collects."""
    names = []
    try:
        body = ast.parse(source).body
    except (SyntaxError, ValueError):
        return None
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test"):
                names.append(node.name)
        elif isinstance(node, ast.ClassDef):
            if any(ast.unparse(base).endswith("TestCase") for base in node.bases):
                return None
            if node.name.startswith("Test"):
                names.append(node.name)
        else:
            for child in ast.walk(node):
                bound = ([alias.asname or alias.name for alias in child.names
                          if getattr(child, "level", 0) or (getattr(child, "module", None), alias.name) not in NOT_COLLECTED]
                         if isinstance(child, (ast.Import, ast.ImportFrom)) else
                         [child.id] if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store) else
                         [child.name] if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else [])
                if any(name == "*" or name.startswith(("test", "Test")) for name in bound):
                    return None
    return names if len(names) == len(set(names)) else None


def _parametrize_cases(node, constants):
    """Return a safe case count for a parametrize values expression."""
    if isinstance(node, ast.Name):
        node = constants.get(node.id)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
        values = node.elts if not isinstance(node, ast.Dict) else node.keys
        return max(1, len(values)) if all(value is not None for value in values) else 1
    return 1


def _estimated_items(source):
    """Return safe module test or class names with static case counts."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    constants = {node.targets[0].id: node.value for node in tree.body
                 if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                 and isinstance(node.value, (ast.List, ast.Tuple, ast.Set, ast.Dict))}

    def multiplier(decorators):
        count = 1
        for decorator in decorators:
            if (isinstance(decorator, ast.Call) and len(decorator.args) > 1 and
                    isinstance(decorator.func, ast.Attribute) and decorator.func.attr == "parametrize" and
                    isinstance(decorator.func.value, ast.Attribute) and decorator.func.value.attr == "mark"):
                count *= _parametrize_cases(decorator.args[1], constants)
        return count

    found = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            found.append((node.name, multiplier(node.decorator_list)))
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            methods = [(child, multiplier(child.decorator_list)) for child in node.body
                       if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith("test")]
            if methods:
                found.append((node.name, multiplier(node.decorator_list) * sum(count for _, count in methods)))
    return found or None


def estimate_unrecorded(source, typical, per_case=None):
    """Estimate a new file from test functions without importing or executing it."""
    items = _estimated_items(source)
    if not items:
        return None
    per_case = typical if per_case is None else per_case
    return {"seconds": sum(per_case * cases for _, cases in items),
            "items": {name: per_case * cases for name, cases in items},
            "cases": {name: cases for name, cases in items}}


def pack(units, count):
    """Longest processing time first: each unit joins the lightest shard. Every unit lands in exactly one shard.

    Pieces of one file go to different shards while there are any, because they tend to be underestimated together."""
    shards, files = [[] for _ in range(count)], [set() for _ in range(count)]
    heap = [(0.0, index) for index in range(count)]
    for unit in sorted(units, key=lambda unit: (-unit["seconds"], unit["args"])):
        path, passed = file_of(unit), []
        while heap and path in files[heap[0][1]]:
            passed.append(heapq.heappop(heap))
        load, index = heapq.heappop(heap) if heap else passed.pop(0)
        shards[index].append(unit)
        files[index].add(path)
        for entry in (*passed, (load + unit["seconds"], index)):
            heapq.heappush(heap, entry)
    return shards


def file_of(unit):
    return unit["args"][0].partition("::")[0]


def run_order(units):
    """The arguments of a shard's units, longest test first, so that no worker starts a long test as the others finish.
    A file's tests stay together, because they share module fixtures."""
    longest = defaultdict(float)
    for unit in units:
        longest[file_of(unit)] = max(longest[file_of(unit)], unit["longest"])
    ordered = sorted(units, key=lambda unit: (-longest[file_of(unit)], file_of(unit), -unit["longest"], unit["args"]))
    return [argument for unit in ordered for argument in unit["args"]]


def split_file(path, record, seconds, limit, source):
    """The file as one unit, or as units of whole test functions no longer than limit where that is possible."""
    cases = record.get("cases", {})
    longest = max((value / cases.get(name, 1) for name, value in record.get("items", {}).items()), default=seconds)
    whole = [{"args": [path], "seconds": seconds, "longest": longest}]
    if seconds <= limit:
        return whole
    names = item_names(source)
    if not names:
        return whole
    known = {name: value for name, value in record.get("items", {}).items() if name in names}
    unknown = len(names) - len(known)
    rest = seconds - sum(known.values())
    default = percentile_75(known.values(), 0) if known and rest < seconds / 20 else max(rest, 0) / max(unknown, 1)
    items = []
    for name in names:
        cost = known.get(name, default)
        slices = max(1, min(cases.get(name, 1), math.ceil(cost / limit)))
        items += [{"args": [f"{path}::{name}" + (f"@{number}/{slices}" if slices > 1 else "")], "seconds": cost / slices,
                   "longest": cost / cases.get(name, 1)} for number in range(1, slices + 1)]
    return [{"args": run_order(chunk), "seconds": sum(item["seconds"] for item in chunk),
             "longest": max(item["longest"] for item in chunk)}
            for chunk in pack(items, min(len(items), math.ceil(seconds / limit))) if chunk]


def allocate(totals, count):
    """Share count workers in proportion to the totals, with at least one for each non-empty total."""
    active = [index for index, total in enumerate(totals) if total > 0]
    shares = [0] * len(totals)
    if not active:
        return shares
    count = max(count, len(active))
    whole = sum(totals)
    for index in active:
        shares[index] = max(1, math.floor(count * totals[index] / whole))
    while sum(shares) != count:
        if sum(shares) < count:
            index = max(active, key=lambda i: (totals[i] / shares[i], -i))
            shares[index] += 1
        else:
            index = min((i for i in active if shares[i] > 1), key=lambda i: (totals[i] / shares[i], i))
            shares[index] -= 1
    return shares


def worker_count(seconds, limit, target, cores):
    return max(1, min(limit, math.ceil(seconds / (target * cores)))) if seconds else 0


def shard_bucket(units, count, spare=0, capacity=math.inf):
    """Separate tests by the services they need, so shards that need none start none. Whole shards rarely fit each
    group's time, so a group still over capacity takes up to spare more."""
    if not units:
        return []
    count = min(count, MATRIX_LIMIT, len(units))
    groups = defaultdict(list)
    for unit in units:
        groups[unit["postgres"], unit["web"]].append(unit)
    load = lambda key: sum(unit["seconds"] for unit in groups[key])
    share = sum(unit["seconds"] for unit in units) / count
    while len(groups) > 1:
        smallest = min(groups, key=lambda key: (load(key), key))
        if len(groups) <= count and load(smallest) >= share / 2:
            break
        moved = groups.pop(smallest)
        host = min(groups, key=lambda key: (sum(a != b for a, b in zip(key, smallest)), load(key), key))
        merged = tuple(a or b for a, b in zip(host, smallest))
        joined = groups.pop(host) + moved
        groups[merged] += joined
    keys = sorted(groups)
    shares = allocate([max(load(key), 0.001) for key in keys], count)
    for _ in range(min(spare, MATRIX_LIMIT - sum(shares))):
        # A group with a shard for each of its units cannot use another.
        over = [i for i, key in enumerate(keys) if shares[i] < len(groups[key]) and load(key) / shares[i] > capacity]
        if not over:
            break
        index = max(over, key=lambda i: (load(keys[i]) / shares[i], -i))
        shares[index] += 1
    shards = []
    for key, share in zip(keys, shares):
        for units_in_shard in pack(groups[key], share):
            if units_in_shard:
                shards.append({
                    "full": run_order([unit for unit in units_in_shard if unit["depth"] == "full"]),
                    "unit": run_order([unit for unit in units_in_shard if unit["depth"] == "unit"]),
                    "full_seconds": round(sum(u["seconds"] for u in units_in_shard if u["depth"] == "full"), 1),
                    "unit_seconds": round(sum(u["seconds"] for u in units_in_shard if u["depth"] == "unit"), 1),
                    "postgres": any(unit["postgres"] for unit in units_in_shard),
                    "web": any(unit["web"] for unit in units_in_shard),
                })
    return shards


def plan_shards(selection, history, needs, *, max_workers, target, cores, read=None):
    """Plan both buckets. selection maps each test file to "full" or "unit"; needs(path) gives (postgres, web)."""
    read = read or (lambda path: (ROOT / path).read_text(encoding="utf-8"))
    records, expected = history["files"], durations(history)
    limit = target * cores / 2
    units = {"tests": [], "browser": []}
    for path, depth in sorted(selection.items()):
        record = records.get(path, {})
        browser = is_browser(path)
        postgres, web = needs(path)
        flags = {"depth": depth, "postgres": postgres and depth == "full", "web": web or browser}
        seconds = expected(path, depth)
        if depth == "unit":
            pieces = [{"args": [path], "seconds": seconds, "longest": seconds}]
        else:
            try:
                source = read(path) if seconds > limit or not record else ""
            except (OSError, UnicodeError):
                source = ""
            if not record and source:
                estimated = estimate_unrecorded(source, seconds, expected.case_seconds(path))
                if estimated:
                    record, seconds = estimated, estimated["seconds"]
            pieces = split_file(path, record, seconds, limit, source)
        units["browser" if browser else "tests"] += [{**piece, **flags} for piece in pieces]
    totals = [sum(max(unit["seconds"], 0.01) for unit in units[bucket]) for bucket in units]
    counts = allocate(totals, worker_count(sum(totals), max_workers, target, cores))
    spare, plan = max_workers - sum(counts), {}
    for bucket, count in zip(units, counts):
        plan[bucket] = shard_bucket(units[bucket], count, spare, target * cores)
        spare -= max(0, len(plan[bucket]) - count)
    return plan


def matrix(shards):
    return [{"shard": number, "postgres": shard["postgres"], "needs_web": shard["web"]}
            for number, shard in enumerate(shards, 1)]


def parse_slices(arguments):
    """Split planned names into pytest arguments and the slices to keep: {test: [slice count, slice numbers]}."""
    names, slices = [], {}
    for argument in arguments:
        name, _, part = argument.partition("@")
        if part:
            number, count = map(int, part.split("/"))
            slices.setdefault(name, [count, []])[1].append(number)
        names.append(name)
    return list(dict.fromkeys(names)), slices


running = None  # The file that names the test this process runs.


def pytest_configure(config):
    """Say which test runs here, and write every thread's stack to a file on SIGUSR1, even from native code."""
    global running
    if not os.environ.get("CI_RUNNING_TESTS"):
        return
    file = Path(os.environ["CI_RUNNING_TESTS"]) / str(os.getpid())
    # A file each, because processes that write to the log together mix up their lines. It stays open for the handler.
    faulthandler.register(signal.SIGUSR1, file=os.open(f"{file}.stacks", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644))
    file.write_text("", encoding="utf-8")
    if hasattr(config, "workerinput") or not getattr(config.option, "numprocesses", None):
        running = file  # The xdist controller only hears of its workers' tests.


def pytest_runtest_logstart(nodeid):
    if running:
        with suppress(OSError):
            running.write_text(nodeid, encoding="utf-8")


def pytest_runtest_logfinish():
    if running:
        with suppress(OSError):
            running.write_text("", encoding="utf-8")


def pytest_collection_modifyitems(config, items):
    slices = json.loads(os.environ.get("CI_TEST_SLICES") or "{}")
    if not slices:
        return
    cases = defaultdict(list)
    for item in items:
        # The planned name is the module-level test or class: the history times cases under the same name.
        path, _, name = item.nodeid.partition("[")[0].partition("::")
        cases[f"{path}::{name.partition('::')[0]}"].append(item.nodeid)
    dropped = set()
    for name, (count, numbers) in slices.items():
        dropped.update(nodeid for index, nodeid in enumerate(sorted(cases[name])) if index % count + 1 not in numbers)
    config.hook.pytest_deselected(items=[item for item in items if item.nodeid in dropped])
    items[:] = [item for item in items if item.nodeid not in dropped]


def pytest_runtest_logreport(report):
    # An xdist worker forwards its reports to the controller, which would otherwise list them twice.
    if report.failed and os.environ.get("CI_FAILED_NODEIDS") and "PYTEST_XDIST_WORKER" not in os.environ:
        with open(os.environ["CI_FAILED_NODEIDS"], "a", encoding="utf-8") as file:
            file.write(f"{report.nodeid}\n")


def commands(shard, bucket, record=False):
    """The pytest runs for one shard, as (arguments, slices, uses PostgreSQL)."""
    runs = []
    for depth, marks in (("full", MARKS[bucket]), ("unit", f"unit and {MARKS[bucket]}")):
        if shard[depth]:
            parallel = ["-n", "auto", "--dist", "worksteal"] if shard[f"{depth}_seconds"] >= SERIAL_SECONDS else []
            names, slices = parse_slices(shard[depth])
            plugins = ["-p", "scripts.ci_shard_tests", *(["-p", "scripts.ci_test_history"] if record else [])]
            runs.append((["-m", "pytest", "-o", f"faulthandler_timeout={STACK_DUMP_SECONDS}", *parallel, *plugins,
                          "-m", marks, *names], slices,
                         depth == "full" and shard["postgres"]))
    return runs


def shard_limit():
    text = (os.environ.get("CI_SHARD_LIMIT_SECONDS") or "").strip()
    try:
        value = float(text) if text else SHARD_LIMIT_SECONDS
        if 1 <= value <= SHARD_LIMIT_SECONDS:
            return value
    except ValueError:
        pass
    print(f"::warning::CI_SHARD_LIMIT_SECONDS must be from 1 to {SHARD_LIMIT_SECONDS}; using {SHARD_LIMIT_SECONDS}",
          flush=True)
    return SHARD_LIMIT_SECONDS


Process = namedtuple("Process", "parent group session start")


def process_table():
    """Every living process by its id. Its start time tells it from a later process with the same id."""
    table = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        with suppress(OSError, ValueError, IndexError):  # It ended meanwhile.
            state, *fields = stat.read_text(errors="replace").rpartition(")")[2].split()
            if state != "Z":
                table[int(stat.parent.name)] = Process(*map(int, fields[:3]), int(fields[18]))
    return table


def family(leader, known=()):
    """The living processes of a session, those known before, and all their descendants, by process id.

    A browser runs in a session of its own, so its parents are what ties it to the tests."""
    table, children = process_table(), defaultdict(list)
    for pid, process in table.items():
        children[process.parent].append(pid)
    spared, pid = {0, 1}, os.getpid()  # Never this process, those that started it, or its process group.
    while pid not in spared:
        spared.add(pid)
        pid = table[pid].parent if pid in table else 0
    known = dict(known)
    pending = [pid for pid, process in table.items() if process.session == leader
               or pid in known and known[pid].start == process.start]
    found = {}
    while pending:
        pid = pending.pop()
        if pid not in found and pid not in spared and table[pid].group != os.getpgrp():
            found[pid] = table[pid]
            pending += children[pid]
    return found


def send(pid, start, number):
    """Signal a process unless it has ended, even when another one has its id by now."""
    with suppress(OSError):  # Also when it has just ended, or belongs to someone else.
        handle = os.pidfd_open(pid)
        try:
            # The handle stays with one process, so what is checked here is what gets the signal.
            fields = Path(f"/proc/{pid}/stat").read_text(errors="replace").rpartition(")")[2].split()
            if int(fields[19]) == start:
                signal.pidfd_send_signal(handle, number)
        finally:
            os.close(handle)


def stop(process, grace):
    """End a process that leads its own session, and everything it started. Never raises for what it cannot stop."""
    found = family(process.pid)
    for number, seconds in ((signal.SIGTERM, grace), (signal.SIGKILL, KILL_SECONDS)):
        # Until wait() below collects the leader, no other process or group can get its id.
        grouped = False
        if process.returncode is None and process.pid != os.getpgrp():
            with suppress(OSError):
                os.killpg(process.pid, number)
                grouped = True
        for pid, member in found.items():
            if not grouped or member.group != process.pid:
                send(pid, member.start, number)
        deadline = time.monotonic() + seconds
        while (found := family(process.pid, found)) and time.monotonic() < deadline:
            time.sleep(0.05)
    with suppress(subprocess.TimeoutExpired):
        process.wait(KILL_SECONDS)
    if found:
        print(f"::warning::Processes that could not be stopped: {sorted(found)}", flush=True)


def report_running(process, directory):
    """Name the tests that still run and print their stacks, or those of every pytest process when none runs."""
    alive = family(process.pid)
    tests = {file: file.read_text(encoding="utf-8") for file in sorted(Path(directory).iterdir())
             if file.name.isdigit() and int(file.name) in alive}
    tests = {file: name for file, name in tests.items() if name} or tests
    for file in tests:
        send(int(file.name), alive[int(file.name)].start, signal.SIGUSR1)
    time.sleep(1)  # Writing the stacks takes a moment.
    for file, name in tests.items():
        stacks = Path(f"{file}.stacks").read_text(encoding="utf-8", errors="replace")
        print(f"\nProcess {file.name}, {name or 'no test'}:\n{stacks}", flush=True)
    names = ", ".join(filter(None, tests.values())).replace("%", "%25")
    print(f"\n::error::The shard reached its time limit. Still running: "
          f"{names or 'no test (pytest was starting, collecting or ending)'}", flush=True)


def run_limited(arguments, env, cwd, deadline):
    """The exit code of a pytest run, or TIMED_OUT when it has to be stopped at the deadline, however it then ends."""
    if time.monotonic() >= deadline:
        print("::error::The shard reached its time limit before all its tests had started", flush=True)
        return TIMED_OUT
    with tempfile.TemporaryDirectory(prefix="ci-running-", ignore_cleanup_errors=True) as directory:
        process = subprocess.Popen(arguments, env={**env, "CI_RUNNING_TESTS": directory}, cwd=cwd, start_new_session=True)
        grace = min(STOP_SECONDS, 5)  # A cancelled job is killed soon after its first signal.
        try:
            return process.wait(max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            grace = STOP_SECONDS
            try:
                report_running(process, directory)
            except Exception as error:  # Whatever goes wrong here, the shard still has to end by itself.
                print(f"::error::The shard reached its time limit. Its tests are unknown: {type(error).__name__}", flush=True)
            return TIMED_OUT
        finally:
            if process.returncode is None:
                stop(process, grace)


def run_shard(plan, bucket, number, call=None):
    shards = plan[bucket]
    if number > len(shards):
        print(f"{bucket} shard {number} is empty", flush=True)
        return 0
    shard = shards[number - 1]
    call = call or partial(run_limited, deadline=time.monotonic() + shard_limit())
    changed = plan.get("changed")
    status = 0
    failures = os.environ.get("CI_FAILED_NODEIDS")
    for arguments, slices, postgres in commands(shard, bucket, bool(os.environ.get("CI_HISTORY_DIR"))):
        environment = {**os.environ, "CI_TEST_SLICES": json.dumps(slices)}
        if not postgres:
            # Without the service, setting the URL would only make xdist seed a database template.
            environment.pop("TEST_POSTGRES_URL", None)
        if changed and _includes_marker_audit(arguments):
            environment["ROTA_POSTGRES_MARKER_CHANGED_FILES"] = "\n".join(changed)
        else:
            environment.pop("ROTA_POSTGRES_MARKER_CHANGED_FILES", None)
        # The variable gives way to --timeout in PYTEST_ADDOPTS, and to a value the caller has set.
        environment["PYTEST_TIMEOUT"] = environment.get("PYTEST_TIMEOUT") or str(TEST_TIMEOUT_SECONDS[bucket])
        print(f"{bucket} shard {number}/{len(shards)}: python {' '.join(arguments)}", slices or "", flush=True)
        code = call([sys.executable, *arguments], env=environment, cwd=ROOT)
        # A file whose tests are all benchmarks collects nothing here. A missing test name is a different code.
        status = status or (0 if code == NO_TESTS_COLLECTED else code)
        if code == TIMED_OUT:
            status = TIMED_OUT
            break
    if failures and status not in (0, 1):
        # Pytest stopped early, so the list is incomplete. An empty one says the shard failed outside a test.
        Path(failures).write_text("", encoding="utf-8")
    return status


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run one shard of a CI plan.")
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--bucket", choices=sorted(MARKS), required=True)
    parser.add_argument("--shard", type=int, required=True)
    options = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(128 + signal.SIGTERM))  # So that the tests are stopped as well.
    raise SystemExit(run_shard(json.loads(options.plan.read_text(encoding="utf-8")), options.bucket, options.shard))
