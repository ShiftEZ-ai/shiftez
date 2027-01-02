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

# Raw JS fixed sleeps inside browser tests bypass FIXED_WAIT (which checks Python/Playwright calls).
# Zero-delay macrotask yields (`setTimeout(done)` / `setTimeout(r, 0)`) are allowed; non-zero Promise sleeps must use
# deterministic waits or `page.clock.run_for(...)`, or be listed here with the reason they test a real timer/SW thread.
ALLOWED_JS_SLEEP = {
    "test_browser.py": 2,  # FONT_DIAGNOSTICS 1 s rAF-stall fallback; navigate()'s 2 s hashchange fallback
    "test_browser_overflow_roles.py": 1,  # unit-tests GUARD_SETTLED with a synthetic ResizeObserver settle delay
    "test_browser_signin_cover.py": 1,  # simulates a slow /auth/config reply while the sign-in cover is visible
    "test_browser_startup.py": 1,  # negative check waiting on service-worker waitUntil outside page.clock
}
_NEW_PROMISE = re.compile(r"\bnew\s+Promise\s*\(")
_SET_TIMEOUT = re.compile(r"\bsetTimeout\s*\(")


def _call_span(text, open_paren):
    """Return the index after the matching `)` for `text[open_paren] == '('`, or None."""
    depth = 0
    for idx in range(open_paren, len(text)):
        ch = text[idx]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return idx + 1
    return None


def _second_arg(call_body):
    """Return the stripped 2nd top-level argument inside `(...)`, or None if there is only 1 argument."""
    depth = 0
    for idx, ch in enumerate(call_body):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            rest = call_body[idx + 1:]
            # Stop at a 3rd argument if present.
            sub_depth = 0
            for j, c in enumerate(rest):
                if c in "([{":
                    sub_depth += 1
                elif c in ")]}":
                    sub_depth -= 1
                elif c == "," and sub_depth == 0:
                    rest = rest[:j]
                    break
            return rest.strip()
    return None


def js_fixed_wait_lines(source):
    """Line numbers of `new Promise(... setTimeout(cb, delay))` sleeps with a non-zero delay."""
    if "setTimeout" not in source or "Promise" not in source:
        return []
    lines = []
    for pm in _NEW_PROMISE.finditer(source):
        end = _call_span(source, pm.end() - 1)
        if end is None:
            continue
        body = source[pm.start():end]
        # Skip Promise.race rejection deadlines (`new Promise((_, fail) => setTimeout(() => fail(...), limit))`).
        prefix = source[max(0, pm.start() - 80):pm.start()]
        if "Promise.race(" in prefix and "fail(" in body:
            continue
        for tm in _SET_TIMEOUT.finditer(body):
            t_end = _call_span(body, tm.end() - 1)
            if t_end is None:
                continue
            delay = _second_arg(body[tm.end():t_end - 1])
            if delay is not None and delay != "0":
                lines.append(source.count("\n", 0, pm.start() + tm.start()) + 1)
    return lines


def test_no_new_fixed_waits_in_tests():
    found = {}
    for path in Path(__file__).parent.glob("test_*.py"):
        if path.name != Path(__file__).name:
            source = path.read_text(encoding="utf-8")
            if "sleep(" in source or "wait_for_timeout(" in source or "networkidle" in source:
                found[path.name] = len(FIXED_WAIT.findall(source))
    over = {name: count for name, count in found.items() if count > ALLOWED.get(name, 0)}
    assert not over, f"New fixed waits (wait_for_timeout/sleep/networkidle) in {over}; wait for a state with expect(...) instead"


def test_no_new_js_fixed_waits_in_browser_tests():
    found = {}
    for path in sorted(Path(__file__).parent.glob("test_browser*.py")):
        lines = js_fixed_wait_lines(path.read_text(encoding="utf-8"))
        if lines:
            found[path.name] = len(lines)
    over = {name: count for name, count in found.items() if count > ALLOWED_JS_SLEEP.get(name, 0)}
    assert not over, (
        f"New JS setTimeout fixed waits in {over}; wait for a state or advance page.clock.run_for(...) instead"
    )


def test_js_fixed_wait_guard_catches_sleeps_and_allows_zero_delay_yields():
    assert js_fixed_wait_lines("page.evaluate('() => new Promise(r => setTimeout(r, 300))')") == [1]
    assert js_fixed_wait_lines("page.evaluate('() => new Promise(r => requestAnimationFrame(() => setTimeout(r, 100)))')") == [1]
    assert js_fixed_wait_lines("page.evaluate('() => new Promise(done => setTimeout(() => done(), 500))')") == [1]
    assert js_fixed_wait_lines("page.evaluate('() => new Promise(r => setTimeout(r, 0))')") == []
    assert js_fixed_wait_lines("page.evaluate('() => new Promise(r => requestAnimationFrame(() => setTimeout(r)))')") == []


def test_fonts_ready_uses_a_synchronous_wait_predicate():
    source = (Path(__file__).parent / "test_browser.py").read_text(encoding="utf-8")
    start = source.index("def fonts_ready(")
    end = source.index("\ndef ", start + 1)
    body = source[start:end]
    assert "document.fonts.ready.then" not in body, (
        "fonts_ready must poll synchronously; Playwright treats a returned Promise as truthy"
    )
    assert "document.fonts.status === 'loaded'" in body


# Playwright caches a function-form predicate after its first (CSP-exempt) evaluation; a bare expression is eval'd
# again on every poll, which the app's CSP (script-src 'self', no 'unsafe-eval') rejects with an EvalError.
BARE_PREDICATE = re.compile(r"""wait_for_function\(\s*[rbuf]?(?=(["']+))\1(?!\s*(async\s+)?(function\b|\([^()]*\)\s*=>|\w+\s*=>))""")


def test_polled_predicates_are_functions_under_csp():
    bare = [f"{p.name}:{text.count(chr(10), 0, m.start()) + 1}"
            for p in Path(__file__).parent.glob("test_*.py") if p.name != Path(__file__).name
            for text in [p.read_text(encoding="utf-8")] for m in BARE_PREDICATE.finditer(text)]
    assert not bare, f"wait_for_function with a bare expression at {bare}; pass a function, e.g. '() => window.ready'"


ASYNC_PREDICATE = re.compile(r"\s*(?:\(\s*)*async\b(?:\s+function\b|\s*\(|\s+[$\w]+\s*=>)")
THEN_PREDICATE = re.compile(r"^\s*(?:\([^()]*\)|[$\w]+)\s*=>\s*[^\s{][\s\S]*\.then\s*\(")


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
            if ASYNC_PREDICATE.match(expression.value) or THEN_PREDICATE.match(expression.value):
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
        'page.wait_for_function("() => document.fonts.ready.then(() => false)")\n'
        'page.wait_for_function("id => fetch(id).then(r => r.ok)")\n'
        'page.evaluate("async () => await ready()")\n'
        'page.wait_for_function("() => { if (!window.p) window.p = fetch(u).then(() => true); return window.done; }")\n'
        'page.wait_for_function("() => window.ready === true")\n'
    )
    assert async_wait_predicate_lines(source) == [1, 2, 3, 4, 5]
