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


POSTGRES_FIXTURE_NAMES = frozenset({
    "pg", "postgres", "postgres_harness", "postgres_worker_url", "postgres_template", "score_check_enabled",
})
BACKEND_PARAM_NAMES = frozenset({"backend", "database", "db", "fixture", "harness"})
SAFE_BACKEND_VALUES = frozenset({"h", "sqlite", "sqlite_harness", "live_server", "cp_server"})


def _is_postgres_name(value):
    value = value.lower()
    return value == "pg" or value.startswith(("postgres", "pg_")) or value == "score_check_enabled"


def _postgres_marker(node):
    return (isinstance(node, ast.Attribute) and node.attr in {"postgres", "postgresql"}
            and isinstance(node.value, ast.Attribute) and node.value.attr == "mark")


def _constant_strings(node):
    return {value.value for value in ast.walk(node) if isinstance(value, ast.Constant) and isinstance(value.value, str)}


def _backend_request_is_postgres(node):
    """Classify one dynamic fixture request, retaining a conservative unknown case."""
    if not node.args:
        return True
    argument = node.args[0]
    if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
        return _is_postgres_name(argument.value)
    if isinstance(argument, ast.Name):
        # A variable can carry an indirect parameter value that the AST cannot resolve. Keep this fail-closed.
        return True
    if isinstance(argument, ast.Attribute) and argument.attr == "param":
        return True
    strings = _constant_strings(argument)
    return not strings or any(_is_postgres_name(value) for value in strings)


def _parametrize_needs_postgres(node):
    strings = _constant_strings(node)
    if any(_is_postgres_name(value) for value in strings):
        return True
    indirect = next((keyword.value for keyword in node.keywords if keyword.arg == "indirect"), None)
    if indirect is None:
        return False
    targets = _constant_strings(node.args[0]) if node.args else set()
    backend_targets = POSTGRES_FIXTURE_NAMES | BACKEND_PARAM_NAMES | {"h"}
    if not targets & backend_targets and not any(_is_postgres_name(value) for value in targets):
        return False
    values = _constant_strings(node.args[1]) if len(node.args) > 1 else set()
    return not values or any(value.lower() not in SAFE_BACKEND_VALUES for value in values)


def _node_needs_postgres(nodes):
    for node in nodes:
        for current in ast.walk(node):
            if _postgres_marker(current):
                return True
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
                arguments = (*current.args.posonlyargs, *current.args.args, *current.args.kwonlyargs)
                if any(_is_postgres_name(argument.arg) for argument in arguments):
                    return True
            if isinstance(current, ast.Call):
                if (isinstance(current.func, ast.Attribute) and current.func.attr == "getfixturevalue"
                        and _backend_request_is_postgres(current)):
                    return True
                if isinstance(current.func, ast.Name) and _is_postgres_name(current.func.id):
                    return True
                if isinstance(current.func, ast.Attribute) and _is_postgres_name(current.func.attr):
                    return True
                if isinstance(current.func, ast.Attribute) and current.func.attr == "parametrize":
                    if _parametrize_needs_postgres(current):
                        return True
                if isinstance(current.func, ast.Attribute) and current.func.attr == "fixture":
                    params = next((keyword.value for keyword in current.keywords if keyword.arg == "params"), None)
                    if params is not None:
                        values = _constant_strings(params)
                        if not values or any(_is_postgres_name(value) for value in values):
                            return True
    return False


def _import_candidates(path, node):
    if isinstance(node, ast.Import):
        modules = [alias.name.split(".") for alias in node.names]
    elif isinstance(node, ast.ImportFrom):
        package = Path(path).with_suffix("").parts[:-1]
        if node.level:
            package = package[:len(package) - node.level + 1]
        module = tuple(filter(None, (node.module or "").split(".")))
        base = (*package, *module) if node.level else module
        modules = [base, *((*base, alias.name) for alias in node.names if alias.name != "*")]
        if not modules and node.names:
            modules = [base]
    else:
        return ()
    candidates = []
    for parts in modules:
        if not parts or parts[0] != "tests":
            continue
        candidates += ["/".join(parts) + ".py", "/".join(parts) + "/__init__.py"]
    return tuple(dict.fromkeys(candidates))


def _imported_nodes(tree, names):
    found = []
    wanted = set(names)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in wanted:
            found.append(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
            if any(isinstance(target, ast.Name) and target.id in wanted for target in targets):
                found.append(node)
    return found


def _reachable_nodes(tree, nodes):
    definitions = {node.name: node for node in tree.body
                   if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
    found, pending = list(nodes), list(nodes)
    seen = {id(node) for node in found}
    while pending:
        for current in ast.walk(pending.pop()):
            if isinstance(current, ast.Call) and isinstance(current.func, ast.Name):
                called = definitions.get(current.func.id)
                if called is not None and id(called) not in seen:
                    seen.add(id(called))
                    found.append(called)
                    pending.append(called)
    return found


def browser_needs_postgres(source, *, path=None, read=None, _seen=None, _selected=None):
    """Whether a browser module or one of its imported helpers requires PostgreSQL.

    Dynamic fixture names are classified conservatively. Relative test helpers are followed by symbol, so a helper
    module's unrelated PostgreSQL journey cannot turn every browser module that imports it into a PostgreSQL shard.
    Parsing, import resolution, or dynamic fixture resolution failures return ``True``.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, TypeError, ValueError):
        return True
    if _seen is None:
        _seen = set()
    identity = (path, tuple(sorted(_selected or ())))
    if identity in _seen:
        return False
    _seen.add(identity)
    nodes = tree.body if _selected is None else _imported_nodes(tree, _selected)
    if _selected is not None and not nodes:
        return True
    marker_nodes = [node for node in tree.body if isinstance(node, (ast.Assign, ast.AnnAssign))
                    and any(target.id == "pytestmark" for target in
                            (node.targets if isinstance(node, ast.Assign) else (node.target,))
                            if isinstance(target, ast.Name))]
    if _node_needs_postgres([*marker_nodes, *_reachable_nodes(tree, nodes)]):
        return True
    if read is None or path is None:
        return False
    for statement in (current for node in _reachable_nodes(tree, nodes) for current in ast.walk(node)
                      if isinstance(current, (ast.Import, ast.ImportFrom))):
        candidates = _import_candidates(path, statement)
        if not candidates:
            continue
        if isinstance(statement, ast.ImportFrom) and any(_is_postgres_name(alias.name) for alias in statement.names):
            return True
        names = ({alias.name for alias in statement.names} if isinstance(statement, ast.ImportFrom)
                 else None)
        loaded = False
        for candidate in candidates:
            try:
                imported = read(candidate)
            except (OSError, UnicodeError, TypeError, ValueError):
                continue
            loaded = True
            selected = names if isinstance(statement, ast.ImportFrom) else None
            if browser_needs_postgres(imported, path=candidate, read=read, _seen=_seen, _selected=selected):
                return True
            break
        absolute_tests_import = isinstance(statement, ast.ImportFrom) and not statement.level and (
            statement.module or "").split(".", 1)[0] == "tests"
        if not loaded and isinstance(statement, ast.ImportFrom) and (statement.level or absolute_tests_import):
            return True
    return False


def percentile_75(values, default=5.0):
    values = sorted(values)
    return values[math.ceil(0.75 * len(values)) - 1] if values else default


def durations(history):
    """The seconds a plan expects a test file to take at a depth. Without a record it is a typical file of its kind, and a
    record without unit times counts in full, so that a new test never looks free."""
    records = history["files"]
    defaults = {browser: percentile_75([record["seconds"] for path, record in records.items()
                                        if is_browser(path) == browser]) for browser in (False, True)}

    def seconds(path, depth="full"):
        record = records.get(path, {})
        full = record.get("seconds", defaults[is_browser(path)])
        return record.get("unit", full) if depth == "unit" else full
    return seconds


def item_names(source):
    """Module-level test names in order, or None when only pytest can tell what the file collects."""
    names = []
    for node in ast.parse(source).body:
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
        if browser:
            try:
                source_for_flags = read(path)
            except (OSError, UnicodeError, TypeError, ValueError):
                source_for_flags = None
            if source_for_flags is None:
                # A browser source that cannot be audited must receive the PostgreSQL environment.
                postgres = True
            elif source_for_flags or "postgres" in record:
                # The source audit is authoritative for browser files.  This discards helper-text fallback matches
                # while retaining a previously recorded positive marker until the source proves otherwise.
                postgres = bool(record.get("postgres")) or browser_needs_postgres(source_for_flags, path=path, read=read)
        flags = {"depth": depth, "postgres": postgres and depth == "full", "web": web or browser}
        seconds = expected(path, depth)
        if depth == "unit":
            pieces = [{"args": [path], "seconds": seconds, "longest": seconds}]
        else:
            source = read(path) if seconds > limit else ""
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
