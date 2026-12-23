"""Flake guard: tests wait for a state (expect(...), wait_for, a polled condition), never for a fixed time.
`networkidle` counts as one: it is 500 ms of quiet, and fires once per document (in-page navigation never waits for it
again); reads_settled (test_browser.py) waits until the requests themselves have answered.

A fixed sleep is either too short on a loaded CI runner (a flake) or longer than needed everywhere (slow). Existing
fixed waits are listed below with their count; a new one fails this test. When a fixed wait is truly the behaviour
under test (e.g. "nothing redraws during the next poll"), add it here with the count, in the same change. CI runs
each test once and never retries a failure. Reviewed tests/quarantine.json entries still execute as expected failures;
expired entries stay active and are reported for triage.
"""
import ast
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.invariant(guards=("tests/",))
ALLOWED = {
    "test_browser.py": 2,  # live_server's readiness poll of the starting server; PW_API_DELAY_MS (opt-in load simulation)
    "test_generated_undo.py": 1,  # Waits exactly as long as a 429 reply asks, and only the thorough profile ever gets one.
}
FIXED_WAIT = re.compile(r"wait_for_timeout\(|\bsleep\(|networkidle['\"]")


def test_no_new_fixed_waits_in_tests():
    found = {}
    for path in Path(__file__).parent.glob("test_*.py"):
        if path.name != Path(__file__).name:
            source = path.read_text(encoding="utf-8")
            if "sleep(" in source or "wait_for_timeout(" in source or "networkidle" in source:
                found[path.name] = len(FIXED_WAIT.findall(source))
    over = {name: count for name, count in found.items() if count > ALLOWED.get(name, 0)}
    assert not over, f"New fixed waits (wait_for_timeout/sleep/networkidle) in {over}; wait for a state with expect(...) instead"


# Playwright caches a function-form predicate after its first (CSP-exempt) evaluation; a bare expression is eval'd
# again on every poll, which the app's CSP (script-src 'self', no 'unsafe-eval') rejects with an EvalError.
BARE_PREDICATE = re.compile(r"""wait_for_function\(\s*[rbuf]?(?=(["']+))\1(?!\s*(async\s+)?(function\b|\([^()]*\)\s*=>|\w+\s*=>))""")


def test_polled_predicates_are_functions_under_csp():
    bare = [f"{p.name}:{text.count(chr(10), 0, m.start()) + 1}"
            for p in Path(__file__).parent.glob("test_*.py") if p.name != Path(__file__).name
            for text in [p.read_text(encoding="utf-8")] for m in BARE_PREDICATE.finditer(text)]
    assert not bare, f"wait_for_function with a bare expression at {bare}; pass a function, e.g. '() => window.ready'"


ASYNC_PREDICATE = re.compile(r"\s*(?:\(\s*)*async\b(?:\s+function\b|\s*\(|\s+[$\w]+\s*=>)")


def async_wait_predicate_lines(source):
    if "wait_for_function" not in source:
        return []
    lines = []
    for call in ast.walk(ast.parse(source)):
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
            continue
        if call.func.attr != "wait_for_function":
            continue
        expression = call.args[0] if call.args else next(
            (kw.value for kw in call.keywords if kw.arg == "expression"), None)
        if isinstance(expression, ast.JoinedStr) and expression.values:
            expression = expression.values[0]
        if isinstance(expression, ast.Constant) and isinstance(expression.value, str):
            if ASYNC_PREDICATE.match(expression.value):
                lines.append(call.lineno)
    return sorted(lines)


def test_wait_for_function_uses_synchronous_predicates():
    async_waits = [
        f"{path.relative_to(Path(__file__).parent)}:{line}"
        for path in sorted(Path(__file__).parent.rglob("*.py"))
        if path != Path(__file__)
        for line in async_wait_predicate_lines(path.read_text(encoding="utf-8"))
    ]
    assert not async_waits, (
        f"Async wait_for_function predicate at {async_waits}. Playwright tests the Promise for truthiness. "
        "Await the check separately or poll its result with a synchronous predicate."
    )


def test_async_wait_guard_distinguishes_predicates_from_awaited_checks():
    source = (
        'page.wait_for_function("async () => await ready()")\n'
        'page.wait_for_function(expression="async function (id) { return ready(id); }")\n'
        'page.wait_for_function(f"async id => ready(id, {arg})")\n'
        'page.evaluate("async () => await ready()")\n'
        'page.wait_for_function("() => window.ready === true")\n'
    )
    assert async_wait_predicate_lines(source) == [1, 2, 3]
