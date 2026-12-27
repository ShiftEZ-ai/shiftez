"""Keep timing budgets isolated and operation counts in the core gate."""
import ast
from contextlib import nullcontext
from functools import cache
import gc
from pathlib import Path
import re

import pytest


pytestmark = pytest.mark.invariant(guards=("tests/",))
COUNTER = re.compile(r'(^|_)(queries|query|statements?|calls?|reads?|count|counter)($|_)')
CLOCKS = {'process_time', 'process_time_ns', 'perf_counter', 'perf_counter_ns',
          'thread_time', 'thread_time_ns', 'monotonic', 'monotonic_ns', 'time'}
TIMING_VALUE = re.compile(r'(^|_)(elapsed|cpu|wall|timings?|times|seconds|took|built)($|_)')


@pytest.fixture(scope='session')
def parsed_test_modules():
    # These trees have no parent links. Avoid cyclic GC scanning the entire
    # corpus repeatedly and release the trees before restoring collection.
    enabled = gc.isenabled()
    gc.disable()
    try:
        return scan_test_modules()
    finally:
        if enabled:
            gc.enable()


def statements(tree):
    # Statements can nest in other statements, exception handlers and match
    # cases, but never in expressions. Keep ast.walk's breadth-first order.
    pending = [tree]
    for node in pending:
        yield node
        pending.extend(child for child in ast.iter_child_nodes(node)
                       if isinstance(child, (ast.stmt, ast.ExceptHandler, ast.match_case)))


def scan_test_modules():
    modules = []
    for path in Path(__file__).parent.glob('test_*.py'):
        tree = ast.parse(path.read_text(encoding='utf-8'))
        functions = [node for node in statements(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        modules.append((path, tree, functions))
    # Calls are fixed while imported clock aliases propagate between modules.
    calls = cache(called_functions)
    returns = cache(returns_clock)
    providers = {}
    exports = {path.stem: {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
               | {name.asname or name.name for node in tree.body if isinstance(node, ast.ImportFrom) for name in node.names}
               | {target.id for node in tree.body if isinstance(node, ast.Assign) for target in node.targets if isinstance(target, ast.Name)}
               for path, tree, _ in modules}
    while True:
        aliases = {path.stem: timing_aliases(tree, providers=providers, calls=calls, returns=returns)
                   for path, tree, _ in modules}
        updated = {name: names & exports[name] for name, names in aliases.items()}
        if updated == providers:
            break
        providers = updated
    timing = []
    counters = []
    for path, _, functions in modules:
        for node in functions:
            if any(ast.unparse(decorator) in {'pytest.mark.cpu_budget', 'pytest.mark.wall_benchmark'}
                   for decorator in node.decorator_list):
                counters.extend(f'{path.name}:{line} ({node.name})' for line in counter_assertions(node))
            elif node.name.startswith('test_'):
                lines = timing_assertions(node, aliases[path.stem], providers, calls=calls)
                timing.extend(f'{path.name}:{line} ({node.name})' for line in lines)
    return tuple(timing), tuple(counters)


def reported_search_budget(node):
    """The reported remaining-budget identity is a functional contract, not a measured runtime ceiling."""
    if not (isinstance(node, ast.Compare) and isinstance(node.left, ast.Constant) and node.left.value == 0
            and len(node.ops) == 2 and isinstance(node.ops[0], ast.Lt) and isinstance(node.ops[1], ast.LtE)):
        return False
    limit, remaining = node.comparators
    if not (isinstance(limit, ast.Subscript) and isinstance(limit.slice, ast.Constant)
            and limit.slice.value == 'time_limit_seconds' and isinstance(remaining, ast.BinOp)
            and isinstance(remaining.op, ast.Sub) and isinstance(remaining.left, ast.Constant)
            and isinstance(remaining.left.value, (int, float)) and remaining.left.value > 0):
        return False
    start = remaining.right
    return (isinstance(start, ast.Subscript) and isinstance(start.slice, ast.Constant)
            and start.slice.value == 'search_started_seconds' and ast.dump(start.value) == ast.dump(limit.value))


def call_name(func):
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return func.value.id + '.' + func.attr
    return ast.unparse(func)


def descendants(tree):
    # Calls, names and comparisons cannot nest under names or constants.
    # Keep breadth-first order and reuse the list for both assertion checks.
    pending = [tree]
    for node in pending:
        if isinstance(node, (ast.Name, ast.Constant)):
            continue
        for field in node._fields:
            value = getattr(node, field, None)
            if isinstance(value, ast.AST):
                pending.append(value)
            elif isinstance(value, list):
                pending.extend(child for child in value if isinstance(child, ast.AST))
    return pending


def called_functions(node):
    return {call_name(value.func) for value in descendants(node) if isinstance(value, ast.Call)}


READ_ONLY_METHODS = {'get', 'keys', 'values', 'items', 'index', 'count', 'find', 'copy'}


def root_name(node):
    while True:
        if isinstance(node, (ast.Subscript, ast.Attribute)):
            node = node.value
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            node = node.func.value
        elif isinstance(node, ast.NamedExpr):
            node = node.value
        else:
            return node.id if isinstance(node, ast.Name) else None


def from_clock(value, aliases, names, capture_locals=False):
    return any(
        (isinstance(part, ast.Call) and (
            call_name(part.func) in aliases
            or (capture_locals and names and call_name(part.func) in {'locals', 'vars'})))
        or (isinstance(part, ast.Name) and part.id in names)
        for part in ast.walk(value))


def clock_flows(node, fills):
    """(source, receivers, mutates) tuples: assignments, loop targets and, with fills, container mutations."""
    if isinstance(node, ast.Assign):
        flows = [(node.value, [target], isinstance(target, (ast.Subscript, ast.Attribute))) for target in node.targets]
        if fills:
            flows.extend((part.slice, [target], True) for target in node.targets
                         for part in ast.walk(target) if isinstance(part, ast.Subscript))
        return flows
    if isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
        flows = [(node.value, [node.target], isinstance(node.target, (ast.Subscript, ast.Attribute)))]
        if fills and isinstance(node.target, ast.Subscript):
            flows.append((node.target.slice, [node.target], True))
        return flows
    if isinstance(node, ast.AugAssign):
        flows = [(node.value, [node.target], True)]
        if fills and isinstance(node.target, ast.Subscript):
            flows.append((node.target.slice, [node.target], True))
        return flows
    if isinstance(node, (ast.For, ast.AsyncFor)):
        return [(node.iter, [node.target], False)]
    if fills and isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute) and node.func.attr in READ_ONLY_METHODS:
            return []
        if root_name(node.func):
            # Container/method calls (including chained, walrus, or bound-method aliases) fill the root container.
            return [(argument, [node.func], True)
                    for argument in node.args + [keyword.value for keyword in node.keywords]]
    return []


def container_aliases(tree):
    """Map an alias name to the container roots it points into (assignments, annotations, loops)."""
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            pairs = [(target, node.value) for target in node.targets]
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            pairs = [(node.target, node.value)]
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            pairs = [(node.target, node.iter)]
        else:
            continue
        for target, value in pairs:
            if isinstance(value, ast.Attribute) and value.attr in READ_ONLY_METHODS:
                continue
            source = root_name(value)
            if source:
                for part in ast.walk(target):
                    if isinstance(part, ast.Name):
                        aliases.setdefault(part.id, set()).add(source)
    return aliases


def clock_names(tree, aliases, fills=False):
    """Names that hold a value from a clock, a timing helper or another such name."""
    names, mutated = set(), set()
    flows = [flow for node in ast.walk(tree) for flow in clock_flows(node, fills)]
    links = container_aliases(tree) if fills else {}
    while True:
        previous = (names.copy(), mutated.copy())
        for source, receivers, mutates in flows:
            if from_clock(source, aliases, names, capture_locals=fills):
                if mutates:
                    targets = {name for receiver in receivers if (name := root_name(receiver))}
                    mutated.update(targets)
                else:
                    targets = {value.id for receiver in receivers for value in ast.walk(receiver)
                               if isinstance(value, ast.Name)}
                names.update(targets)
        for alias in list(mutated & names):
            for owner in links.get(alias, ()):
                names.add(owner)
                mutated.add(owner)
        if (names, mutated) == previous:
            return names


def returns_clock(node, aliases):
    """A helper whose result carries a measurement, not one that only waits on a clock deadline."""
    # ponytail: timings a callee writes into a passed dict are not followed into the caller's return; readers still
    # fail through TIMING_VALUE names (timings, elapsed). Upgrade: mark parameters a timer writes as clock receivers.
    # A helper may collect its samples with append before returning them.
    names = clock_names(node, aliases, fills=True)
    return any(isinstance(value, (ast.Return, ast.Yield, ast.YieldFrom)) and value.value is not None
               and from_clock(value.value, aliases, names, capture_locals=True)
               for value in ast.walk(node))


def timing_aliases(tree, aliases=(), providers=None, *, calls=called_functions, returns=returns_clock):
    """Follow clocks through real helper definitions/imports, not common helper names."""
    providers = providers or {}
    aliases = set(aliases) | CLOCKS | {'time.' + clock for clock in CLOCKS}
    body = getattr(tree, 'body', [])
    definitions = [node for node in body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    for node in body:
        if isinstance(node, ast.ImportFrom):
            clocks = CLOCKS if node.module == 'time' else providers.get((node.module or '').rsplit('.', 1)[-1], ())
            aliases.update(value.asname or value.name for value in node.names if value.name in clocks)
        elif isinstance(node, ast.Import):
            for value in node.names:
                clocks = CLOCKS if value.name == 'time' else providers.get(value.name.rsplit('.', 1)[-1], ())
                aliases.update((value.asname or value.name) + '.' + clock for clock in clocks)
    # A local definition shadows an imported function with the same name.
    aliases.difference_update(node.name for node in definitions)
    while True:
        previous = aliases.copy()
        for node in definitions:
            # Only a measured result makes a timer: a clock kept for a wait deadline does not taint what is returned.
            # Only aliases actually called here can affect the result across provider passes.
            relevant = calls(node) & aliases
            if relevant and returns(node, frozenset(relevant)):
                aliases.add(node.name)
        for node in body:
            if (isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None
                    and isinstance(node.value, (ast.Name, ast.Attribute)) and ast.unparse(node.value) in aliases):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                aliases.update(target.id for target in targets if isinstance(target, ast.Name))
        if aliases == previous:
            return aliases


def timing_assertions(tree, aliases=(), providers=None, *, calls=called_functions):
    """Catch direct clocks/helpers, elapsed variables and measured metric ceilings."""
    aliases = timing_aliases(tree, aliases, providers, calls=calls)
    # Clock propagation starts with no names. Only a call to an in-scope
    # alias can seed it, including aliases defined inside the test.
    has_clock = not calls(tree).isdisjoint(aliases)
    clock_values = clock_names(tree, aliases) if has_clock else set()
    assertions = [node for node in statements(tree) if isinstance(node, ast.Assert)]

    def measured(value):
        if isinstance(value, ast.Call):
            name = call_name(value.func)
            if name in aliases:
                return True
            if name in {'len', 'isinstance', 'type'}:
                return False
        if isinstance(value, ast.Subscript):
            # A timing report may also carry correctness fields such as row counts.
            key = value.slice
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                return bool(TIMING_VALUE.search(key.value)) or key.value in {'pin', 'highlight'}
        if isinstance(value, ast.Name) and (TIMING_VALUE.search(value.id) or value.id in clock_values):
            return True
        return any(measured(child) for child in ast.iter_child_nodes(value))

    for node in assertions:
        values = descendants(node.test)
        direct = has_clock and any(isinstance(value, ast.Call) and call_name(value.func) in aliases
                                   for value in values)
        ceiling = any(isinstance(value, ast.Compare) and
                      any(isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)) for op in value.ops) and
                      not reported_search_budget(value) and
                      not (all(isinstance(op, ast.GtE) for op in value.ops) and
                           all(isinstance(v, ast.Constant) and v.value == 0 for v in value.comparators)) and
                      measured(value) for value in values)
        if direct or ceiling:
            yield node.lineno


def test_unmarked_tests_do_not_assert_timing_budgets(parsed_test_modules):
    failures, _ = parsed_test_modules
    assert not failures, 'Move timing assertions into cpu_budget or wall_benchmark tests: ' + ', '.join(failures)


def counter_assertions(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            for value in ast.walk(node.test):
                name = value.id if isinstance(value, ast.Name) else value.attr if isinstance(value, ast.Attribute) else ''
                if COUNTER.search(name) or (isinstance(value, ast.Constant) and value.value == 'sql'):
                    yield node.lineno
                    break
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr.startswith(('assert_called', 'assert_not_called', 'assert_has_calls', 'assert_any_call')):
                yield node.lineno


def test_cpu_budget_tests_do_not_assert_operation_counts(parsed_test_modules):
    _, failures = parsed_test_modules
    assert not failures, 'Keep operation-count assertions unmarked in core tests: ' + ', '.join(failures)


@pytest.mark.parametrize('expression', [
    'len(queries) <= 20', 'len(statements) <= 32', 'outcome_calls == [1]',
    'len(day_calls) < 10', 'reader.call_count == 1', "metrics['sql']['SELECT'] < 25",
    "sum('snapshot' in statement for statement in statements) == 1",
])
def test_counter_guard_detects_count_assertions(expression):
    assert list(counter_assertions(ast.parse('assert ' + expression))) == [1]


def test_counter_guard_allows_timing_assertions_and_catches_mock_checks():
    assert not list(counter_assertions(ast.parse('assert elapsed < budget')))
    assert list(counter_assertions(ast.parse('reader.assert_called_once()'))) == [1]


@pytest.mark.parametrize('expression', [
    'time.process_time() - started < 2', 'perf_counter() - began < 5',
    'time.thread_time() < limit', 'time.monotonic() - started >= 4.5',
    'elapsed < _budget(60)', "metrics['cpu_seconds'] < python_budget(1)",
    "metrics['wall_seconds'] < 5", 'min(times) < 2', 'took < budget',
    "timings['pin'] < 2500", 'measure(h, "read", operation) < 5',
    'checked(definition)[0] < 2', '_run(data)[1] < 150', 'built < 5000',
    "u['search_started_seconds'] < 2", "u['time_limit_seconds'] < 10",
    "0 < u['time_limit_seconds'] <= 30 - other['search_started_seconds']",
    "0 < u['time_limit_seconds'] <= time.monotonic() - u['search_started_seconds']",
])
def test_timing_guard_detects_budget_assertions(expression):
    helpers = ('def measure(*args): return time.perf_counter()\n'
               'def checked(*args): return time.perf_counter(), None\n'
               'def _run(*args): return None, time.process_time()\n')
    assert list(timing_assertions(ast.parse(helpers + 'assert ' + expression))) == [4]


@pytest.mark.parametrize('name', ['checked', '_run', 'measure'])
def test_timing_guard_does_not_treat_semantic_helpers_as_timers(name):
    source = f'def {name}(data): return staffing.check_people(data)[0]\nassert {name}(data)["supervisor_id"] == person_id'
    assert not list(timing_assertions(ast.parse(source)))


def test_timing_guard_resolves_imported_helper_provenance_and_aliases():
    timed = timing_aliases(ast.parse('def checked(data): return time.perf_counter()'))
    semantic = timing_aliases(ast.parse('def checked(data): return staffing.check_people(data)[0]'))
    source = 'from provider import checked as verify\nassert verify(data) < 2'
    assert list(timing_assertions(ast.parse(source), providers={'provider': timed})) == [2]
    assert not list(timing_assertions(ast.parse(source), providers={'provider': semantic}))
    qualified = 'import provider as observed\nassert observed.checked(data) < 2'
    assert list(timing_assertions(ast.parse(qualified), providers={'provider': timed})) == [2]
    assert not list(timing_assertions(ast.parse(qualified), providers={'provider': semantic}))


def test_timing_guard_preserves_local_timer_wrappers_and_function_aliases():
    source = ('from time import perf_counter as clock\n'
              'def checked(data): return clock()\n'
              'def wrapped(data): return checked(data)\n'
              'observed = wrapped\nassert observed(data) < 2')
    assert list(timing_assertions(ast.parse(source))) == [5]


def test_timing_guard_local_semantic_definition_shadows_a_timer_import():
    timed = timing_aliases(ast.parse('def checked(data): return time.perf_counter()'))
    source = ('from provider import checked\n'
              'def checked(data): return staffing.check_people(data)[0]\n'
              'assert checked(data)["supervisor_id"] == person_id')
    assert not list(timing_assertions(ast.parse(source), providers={'provider': timed}))


DEADLINE_WAIT = ('import time\n'
                 'def wait_until(done, seconds=30):\n'
                 '    deadline = time.monotonic() + seconds\n'
                 '    while not done() and time.monotonic() < deadline:\n'
                 '        pass\n'
                 '    assert done()\n'
                 'def wait_held(held, seconds=30):\n'
                 '    wait_until(lambda: held, seconds)\n'
                 'def wait_for_record(read, seconds=5):\n'
                 '    deadline = time.monotonic() + seconds\n'
                 '    while time.monotonic() < deadline:\n'
                 '        record = read()\n'
                 '        if record:\n'
                 '            break\n'
                 '    return record\n')


@pytest.mark.parametrize('assertion', [
    'assert {(job, "job.continue")} <= wait_for_record(read)',
    'assert len(wait_for_record(read)) < 4',
    'continued = redraw(held)\nevents = {continued["id"]}\nassert {job} <= events',
], ids=['record-subset', 'record-count', 'redraw-result-subset'])
def test_timing_guard_ignores_results_of_helpers_that_only_wait_on_a_deadline(assertion):
    source = DEADLINE_WAIT + 'def redraw(held):\n    wait_held(held)\n    return {"id": job}\n' + assertion
    assert not list(timing_assertions(ast.parse(source)))
    providers = {'waits': timing_aliases(ast.parse(DEADLINE_WAIT))}
    imported = 'from waits import wait_held, wait_for_record\ndef redraw(held):\n    wait_held(held)\n    return {"id": job}\n'
    assert not list(timing_assertions(ast.parse(imported + assertion), providers=providers))
    read_get = (
        'import time\n'
        'def lookup(record):\n'
        '    deadline = time.monotonic() + 5\n'
        '    _ = record.get("deadline", deadline)\n'
        '    return record\n'
        'assert len(lookup(item)) < 4\n'
    )
    assert not list(timing_assertions(ast.parse(read_get)))


@pytest.mark.parametrize('helper', [
    'def run(work):\n    start = time.monotonic()\n    work()\n    return time.monotonic() - start',
    'def run(work):\n    start = time.monotonic()\n    result = work()\n    elapsed = time.monotonic() - start\n    return result, elapsed',
    'def run(work):\n    start = time.process_time()\n    work()\n    return {"rows": 3, "spent": time.process_time() - start}',
    'def run(work):\n    samples = []\n    for _ in range(3):\n        began = time.process_time()\n        work()\n'
    '        samples.append(time.process_time() - began)\n    return samples',
    'def run(work):\n    deadline = time.monotonic() + 5\n    spent = time.monotonic() - deadline\n    return locals()',
    'def run(work):\n    spent = time.monotonic()\n    report = locals()\n    return report',
    'def run(work):\n    yield from [time.perf_counter()]',
    'def run(work):\n    for stamp in [time.monotonic()]:\n        yield stamp',
    'def run(work):\n    data = {"inner": []}\n    data["inner"].append(time.process_time())\n    return data',
    'def run(work):\n    data = {"inner": []}\n    box = data["inner"]\n    box.append(time.process_time())\n    return data',
    'def run(work):\n    data = {"inner": []}\n    box: list = data["inner"]\n    box.append(time.process_time())\n    return data',
    'def run(work):\n    data = {"inner": []}\n    a = b = data["inner"]\n    b.append(time.process_time())\n    return data',
    'def run(work):\n    data = {"inner": []}\n    for box in data.values():\n        box.append(time.process_time())\n    return data',
    'def run(work):\n    data = {}\n    start = time.process_time()\n    data.setdefault("inner", []).append(time.process_time() - start)\n    return data',
    'def run(work):\n    data = {}\n    start = time.process_time()\n    (box := data.setdefault("inner", [])).append(time.process_time() - start)\n    return data',
    'def run(work):\n    data = {}\n    start = time.process_time()\n    record = data.setdefault("inner", []).append\n    record(time.process_time() - start)\n    return data',
    'def run(work):\n    data = {}\n    start = time.process_time()\n    (record := data.setdefault("inner", []).append)(time.process_time() - start)\n    return data',
    'def run(work):\n    data = {}\n    start = time.process_time()\n    data[time.process_time() - start] = "step"\n    return data',
], ids=['elapsed', 'result-and-elapsed', 'report-dict', 'appended-samples', 'locals',
        'locals-variable', 'yield-from', 'for-loop-yield', 'nested-container-append', 'container-alias-mutate',
        'annotated-alias', 'chained-alias', 'for-values-alias', 'setdefault-append',
        'walrus-setdefault-append', 'bound-method-alias', 'walrus-bound-method', 'clock-subscript-key'])
def test_timing_guard_tracks_helpers_returning_measurements(helper):
    source = 'import time\n' + helper + '\nassert max(run(work)) < 2.0'
    assert list(timing_assertions(ast.parse(source))) == [len(source.splitlines())]


def test_timing_guard_follows_reexported_timers_but_not_reexported_waits():
    timer = 'import time\ndef measure(work):\n    start = time.perf_counter()\n    work()\n    return time.perf_counter() - start\n'
    providers = {'timers': timing_aliases(ast.parse(timer)), 'waits': timing_aliases(ast.parse(DEADLINE_WAIT))}
    reexport = 'from timers import measure\nfrom waits import wait_for_record\ntimed = measure\n'
    providers['shared'] = timing_aliases(ast.parse(reexport), providers=providers)
    assert list(timing_assertions(ast.parse('from shared import timed as clocked\nassert clocked(work) < 2.0'),
                                  providers=providers)) == [2]
    assert list(timing_assertions(ast.parse('import shared\nduration = shared.measure(work)\nassert duration < 2.0'),
                                  providers=providers)) == [3]
    assert not list(timing_assertions(ast.parse('from shared import wait_for_record\nassert len(wait_for_record(read)) < 4'),
                                      providers=providers))


def test_timing_guard_detects_imported_clock_alias():
    source = 'from time import perf_counter as clock\nassert clock() - began < 2'
    assert list(timing_assertions(ast.parse(source))) == [2]


def test_timing_guard_detects_clock_values_with_arbitrary_names():
    source = 'from time import thread_time as clock\nvalue = clock() - began\nresult = value\nassert result < 2'
    assert list(timing_assertions(ast.parse(source))) == [4]


def test_timing_guard_detects_class_method_assertions():
    tree = ast.parse('class TestExample:\n def test_budget(self):\n  assert time.perf_counter() - began < 2')
    assert list(timing_assertions(tree)) == [3]


@pytest.mark.parametrize('expression', [
    'len(queries) <= 20', "timings['rows'] <= 45", 'len(preparation) == 1',
    "result['phase_timings']['search_seconds'] == 0", "result['phase_timings']['diagnostic_seconds'] >= 0",
    "isinstance(result['elapsed_ms'], int)", 'actual == ceiling * factor',
    "all(0 < u['time_limit_seconds'] <= 30 - u['search_started_seconds'] and u['search_started_seconds'] >= 0 for u in searching)",
])
def test_timing_guard_allows_correctness_assertions(expression):
    # Zero/positive reported durations describe the result contract, rather than a runtime budget.
    tree = ast.parse('assert ' + expression)
    assert not list(timing_assertions(tree))


@pytest.mark.parametrize('module_name,fixture_name', [
    ('test_rule_lines_scale', 'department_rule_checks'),
    ('test_home_request_summary', 'personal_home_summary_scale'),
])
def test_operation_budget_fixtures_read_process_cpu(module_name, fixture_name, monkeypatch):
    import importlib
    from types import SimpleNamespace
    module = importlib.import_module('tests.' + module_name)
    ticks = iter([0.0, 0.3])
    walls = iter([0.0, 30_000.0])
    monkeypatch.setattr(module, 'time', SimpleNamespace(process_time=lambda: next(ticks),
                                                       perf_counter=lambda: next(walls)))
    if module_name == 'test_rule_lines_scale':
        monkeypatch.setattr(module, 'R', SimpleNamespace(**{name: lambda *args: [] for name in
                            ('duplicates', 'outranking_by_number', 'both_apply', 'inherited', 'attention')}))
        monkeypatch.setattr(module, 'department_rule', lambda: ({'definition': {'rule': {}}}, {}))
        measured, _ = getattr(module, fixture_name).__wrapped__()
        assert measured == 0.3
    else:
        monkeypatch.setattr(module, 'big_department', lambda h: ['person'])
        monkeypatch.setattr(module, 'identity', lambda *args: None)
        harness = SimpleNamespace(get=lambda *args: {'my_requests': []})
        _, _, measured, wall = getattr(module, fixture_name).__wrapped__(SimpleNamespace(param='h'), lambda name: harness)
        assert measured == 0.3 / 3
        assert wall == 10_000


def test_rule_map_cpu_budget_excludes_descheduled_time():
    from tests.test_rule_map import test_large_department_mapping_time
    test_large_department_mapping_time((None, None, 10_000, 0.1))


def test_requests_page_limits_each_read_their_own_clock():
    from types import SimpleNamespace
    from tests import test_requests_unified as requests
    waiting = SimpleNamespace(cpu_seconds=0.1, wall_seconds=10_000)
    requests.test_department_scale_page_is_fast_and_small_cpu_budget(waiting)
    with pytest.raises(AssertionError):
        requests.test_department_scale_request_page_wall_benchmark(waiting)


@pytest.mark.parametrize('times,runs,late', [
    ([1600], 1, False),  # at most 80 % of the limit: once is enough
    ([2400, 1700, 1900, 1950, 1800], 5, False),  # one slow run does not decide
    ([1700, 2100, 2200, 1900, 2050], 5, True)])
def test_a_browser_time_near_its_limit_is_judged_by_the_middle_one_of_five(times, runs, late):
    from .test_browser_frontend_budget import within_limit
    left, recorded = list(times), {}

    def measure():
        return {'open_ms': left.pop(0)}
    with pytest.raises(AssertionError, match='over 2000 ms') if late else nullcontext():
        within_limit(measure, 2000, recorded.__setitem__)
    assert len(times) - len(left) == runs
    assert recorded['open_ms'] == sorted(times)[len(times) // 2]
    assert ('open_ms_each' in recorded) == (runs == 5)
