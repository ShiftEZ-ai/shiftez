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
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
MATRIX_LIMIT = 256  # GitHub rejects a matrix with more jobs.
STARTUP_SECONDS = 60  # Baseline pytest collection and xdist startup on ubuntu-24.04.
WEB_BLAST_STARTUP_SECONDS = 300  # Web-blast shards can spend about 261s collecting thousands of tests.
SERIAL_SECONDS = 15  # Below this, starting xdist workers costs more than it saves.
MARKS = {"tests": "not (browser or cpu_budget or wall_benchmark)",
         "browser": "browser and not (cpu_budget or wall_benchmark)"}
USAGE_ERROR, NO_TESTS_COLLECTED = 4, 5  # Pytest's own. A name it cannot find gives the first, and under xdist the second.
BENCHMARKS_ONLY = object()
# One hung test fails by name instead of using up the 30-minute job. A test, its fixtures included, took at most 331s,
# and a browser test 195s, in nine main runs (December 2026); the same test can take twice its usual time on a slow
# runner. pytest-timeout lets a test's own @pytest.mark.timeout replace this.
TEST_TIMEOUT_SECONDS = {"tests": 600, "browser": 400}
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
HEAVY_FIXTURE_NAMES = frozenset({
    "live_server", "cp_server", "page", "browser", "context",
    "authenticated_page", "signed_in_page", "browser_context", "playwright",
})
# Empirical floors for unrecorded test files with dynamic @pytest.mark.parametrize (run 53268045314:
# dynamic Python files p75=132s vs 43.8s overall; dynamic browser files p75=240s vs 119.1s overall).
DYNAMIC_PARAMETRIZE_CASES = 20
DYNAMIC_PARAMETRIZE_TYPICAL_FACTOR = 2.0
_SEQUENCE_WRAPPERS = frozenset({"list", "tuple", "set", "frozenset", "sorted", "reversed"})
_MAX_STATIC_CASES = 10_000
BACKEND_PARAM_NAMES = frozenset({"backend", "database", "db", "fixture", "harness"})
SAFE_BACKEND_VALUES = frozenset({"h", "sqlite", "sqlite_harness", "live_server", "cp_server"})
_FIXTURE_DECORATORS = frozenset({"fixture", "yield_fixture"})
_DIRECT_PG_WORDS = ("postgres", "pg", "score_check_enabled", "getfixturevalue", "usefixtures", "indirect", "params")
_TEST_IMPORT_RE = re.compile(
    r"^[ \t]*((?:from[ \t]+(?:\.+[\w.]*|tests(?:\.[\w.]+)?)[ \t]+import[ \t]*(?:\([^)]*\)|(?:\\\n|[^\n])*))"
    r"|import[ \t]+(?:[^\n]*\btests\b(?:\\\n|[^\n])*))",
    re.M,
)


def _has_direct_pg_hint(source):
    lowered = source.lower()
    return any(word in lowered for word in _DIRECT_PG_WORDS)


def _fast_test_imports(source):
    if "import " not in source:
        return []
    statements = []
    for match in _TEST_IMPORT_RE.findall(source):
        try:
            statements.extend(ast.parse(match.strip()).body)
        except SyntaxError:
            return None
    return statements


def _is_fixture_fn(node):
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Name) and target.id in _FIXTURE_DECORATORS:
            return True
        if isinstance(target, ast.Attribute) and target.attr in _FIXTURE_DECORATORS:
            return True
    return False


def _param_names_of(node):
    names = {arg.arg for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)}
    if node.args.vararg:
        names.add(node.args.vararg.arg)
    if node.args.kwarg:
        names.add(node.args.kwarg.arg)
    return names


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
    if not node.args:
        return False
    raw_targets = _constant_strings(node.args[0])
    targets = {part.strip() for raw in raw_targets for part in raw.split(",") if part.strip()}
    backend_targets = POSTGRES_FIXTURE_NAMES | BACKEND_PARAM_NAMES | {"h"}
    is_backend_target = bool(targets & backend_targets) or any(_is_postgres_name(value) for value in targets)
    if not is_backend_target:
        return False
    indirect = next((keyword.value for keyword in node.keywords if keyword.arg == "indirect"), None)
    values = _constant_strings(node.args[1]) if len(node.args) > 1 else set()
    if indirect is not None:
        return not values or any(value.lower() not in SAFE_BACKEND_VALUES for value in values)
    return any(_is_postgres_name(value) for value in values)


def _fixture_params_need_postgres(params):
    strings = _constant_strings(params)
    if any(_is_postgres_name(value) for value in strings):
        return True
    if isinstance(params, (ast.List, ast.Tuple, ast.Set)):
        def is_safe_element(element):
            if isinstance(element, ast.Constant):
                return not isinstance(element.value, str) or not _is_postgres_name(element.value)
            if isinstance(element, ast.Call) and isinstance(element.func, ast.Attribute) and element.func.attr == "param":
                return all(is_safe_element(arg) for arg in element.args)
            return False

        if all(is_safe_element(element) for element in params.elts):
            return False
        if all(isinstance(element, (ast.Name, ast.Attribute, ast.Constant)) for element in params.elts):
            return any(
                (isinstance(element, ast.Name) and _is_postgres_name(element.id))
                or (isinstance(element, ast.Attribute) and _is_postgres_name(element.attr))
                for element in params.elts
            )
    return not strings


def _assigned_names(target):
    if isinstance(target, ast.Name):
        return (target.id,)
    if isinstance(target, (ast.Tuple, ast.List)):
        names = []
        for element in target.elts:
            names.extend(_assigned_names(element))
        return tuple(names)
    return ()


def _node_summary(node, *, collect_refs=True):
    """Single AST walk for one top-level node: ``(needs_postgres, referenced_names, nested_imports)``."""
    needs_pg = False
    referenced = set() if collect_refs else None
    nested_imports = []
    excluded_locals = set()
    ignored_type_nodes = set()
    if collect_refs and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        if not node.name.startswith("test") and not _is_fixture_fn(node):
            excluded_locals = _param_names_of(node)
    for current in ast.walk(node):
        kind = type(current)
        if kind is ast.Import or kind is ast.ImportFrom:
            nested_imports.append(current)
            continue
        if kind is ast.Name:
            if collect_refs and current.id not in excluded_locals and id(current) not in ignored_type_nodes:
                referenced.add(current.id)
            continue
        if kind is ast.FunctionDef or kind is ast.AsyncFunctionDef:
            inject = current.name.startswith("test") or _is_fixture_fn(current)
            for argument in (*current.args.posonlyargs, *current.args.args, *current.args.kwonlyargs):
                arg_name = argument.arg
                if collect_refs and inject and arg_name not in excluded_locals:
                    referenced.add(arg_name)
                if not needs_pg and _is_postgres_name(arg_name):
                    needs_pg = True
                    if not collect_refs:
                        return True, (), ()
            continue
        if kind is ast.Call:
            func = current.func
            func_kind = type(func)
            if collect_refs and func_kind is ast.Name and func.id in {"isinstance", "issubclass"} and len(current.args) >= 2:
                for sub in ast.walk(current.args[1]):
                    if isinstance(sub, ast.Name):
                        ignored_type_nodes.add(id(sub))
            if not needs_pg:
                if func_kind is ast.Attribute:
                    attr = func.attr
                    if attr == "getfixturevalue" and _backend_request_is_postgres(current):
                        needs_pg = True
                    elif _is_postgres_name(attr):
                        needs_pg = True
                    elif attr == "parametrize" and _parametrize_needs_postgres(current):
                        needs_pg = True
                    elif attr == "usefixtures" and any(_is_postgres_name(value) for value in _constant_strings(current)):
                        needs_pg = True
                    elif attr == "fixture":
                        params = next((keyword.value for keyword in current.keywords if keyword.arg == "params"), None)
                        if params is not None and _fixture_params_need_postgres(params):
                            needs_pg = True
                elif func_kind is ast.Name and _is_postgres_name(func.id):
                    needs_pg = True
                if needs_pg and not collect_refs:
                    return True, (), ()
            continue
        if not needs_pg and kind is ast.Attribute and _postgres_marker(current):
            needs_pg = True
            if not collect_refs:
                return True, (), ()
    return needs_pg, frozenset(referenced) if collect_refs else (), tuple(nested_imports)


def _parse_module(source):
    tree = ast.parse(source)
    marker_nodes = []
    definitions = defaultdict(list)
    top_imports = defaultdict(list)
    wildcard_imports = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            definitions[node.name].append(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
            names = [name for target in targets for name in _assigned_names(target)]
            if "pytestmark" in names:
                marker_nodes.append(node)
            for name in names:
                definitions[name].append(node)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".", 1)[0]
                top_imports[local].append((node, alias))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    wildcard_imports.append(node)
                else:
                    local = alias.asname or alias.name
                    top_imports[local].append((node, alias))
    marker_needs_pg = any(_node_summary(node)[0] for node in marker_nodes)
    return {
        "tree": tree,
        "marker_needs_pg": marker_needs_pg,
        "definitions": definitions,
        "top_imports": top_imports,
        "wildcard_imports": tuple(wildcard_imports),
        "summaries": {},
    }


def _reachable_nodes(tree, nodes, *, module_info=None, include_wildcards=False):
    """Collect module definitions reachable from ``nodes`` plus top-level and nested imports they reference.

    Returns ``(needs_postgres, reachable_nodes, reachable_imports)`` using lazy per-node summaries so each
    AST node in a shared helper module is walked at most once.
    """
    if module_info is None:
        module_info = _parse_module(ast.unparse(tree))
    definitions = module_info["definitions"]
    top_imports = module_info["top_imports"]
    summaries = module_info["summaries"]
    found, pending = list(nodes), list(nodes)
    seen = {id(node) for node in found}
    imports, seen_imports = [], set()
    needs_pg = False

    def record_import(statement, alias=None):
        key = (id(statement), None if alias is None else alias.name)
        if key not in seen_imports:
            seen_imports.add(key)
            imports.append((statement, alias))

    if include_wildcards:
        for statement in module_info["wildcard_imports"]:
            record_import(statement, None)

    while pending:
        node = pending.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            record_import(node, None)
            continue
        node_id = id(node)
        summary = summaries.get(node_id)
        if summary is None:
            summary = _node_summary(node)
            summaries[node_id] = summary
        node_pg, referenced, nested_imports = summary
        if node_pg:
            needs_pg = True
            break
        for statement in nested_imports:
            record_import(statement, None)
        for name in referenced:
            for definition in definitions.get(name, ()):
                if id(definition) not in seen:
                    seen.add(id(definition))
                    found.append(definition)
                    pending.append(definition)
            for statement, alias in top_imports.get(name, ()):
                record_import(statement, alias)
    return needs_pg, found, imports


def _make_postgres_audit_cache(read):
    sources = {}
    parsed = {}

    def cached_read(path):
        if path in sources:
            return sources[path]
        try:
            text = read(path)
        except (KeyError, OSError, UnicodeError, TypeError, ValueError):
            sources[path] = None
            return None
        sources[path] = text
        return text

    def cached_parse(path, source):
        if path is not None and path in parsed:
            return parsed[path]
        try:
            entry = _parse_module(source)
        except (SyntaxError, TypeError, ValueError):
            entry = None
        if path is not None:
            parsed[path] = entry
        return entry

    return {"read": cached_read, "parse": cached_parse, "parsed": parsed, "results": {}}


def _source_needs_postgres(source, *, path=None, read=None, _visiting=None, _selected=None, _cache=None, _fast=False):
    """Return ``(needs_postgres, hit_cycle)`` for one module or selected symbol set."""
    if _cache is None:
        _cache = _make_postgres_audit_cache(read) if read is not None else {
            "read": None, "parse": lambda _p, text: _parse_module(text), "parsed": {}, "results": {},
        }
    if _selected is not None and len(_selected) > 1:
        hit_cycle = False
        for name in sorted(_selected):
            needs_pg, cycled = _source_needs_postgres(
                source, path=path, read=read, _visiting=_visiting,
                _selected=frozenset((name,)), _cache=_cache, _fast=_fast,
            )
            hit_cycle = hit_cycle or cycled
            if needs_pg:
                return True, False
        return False, hit_cycle

    selected_key = None if _selected is None else next(iter(_selected), "")
    identity = (path, selected_key) if path is not None else None
    if identity is not None and identity in _cache["results"]:
        return _cache["results"][identity], False
    if path is not None and _cache["results"].get((path, None)) is False:
        return False, False
    if _visiting is None:
        _visiting = set()
    if identity is not None and identity in _visiting:
        return False, True

    imports = None
    if _fast and not _has_direct_pg_hint(source):
        statements = _fast_test_imports(source)
        if statements is not None:
            if not statements:
                if path is not None:
                    _cache["results"][(path, None)] = False
                if identity is not None:
                    _cache["results"][identity] = False
                return False, False
            if _selected is None:
                imports = [(statement, None) for statement in statements]

    if imports is None:
        try:
            module_info = _cache["parse"](path, source)
        except (SyntaxError, TypeError, ValueError):
            module_info = None
        if module_info is None:
            if identity is not None:
                _cache["results"][identity] = True
            return True, False

        tree = module_info["tree"]
        if _selected is None and module_info["marker_needs_pg"]:
            if identity is not None:
                _cache["results"][identity] = True
            return True, False

        definitions = module_info["definitions"]
        top_imports = module_info["top_imports"]
        wildcard_imports = module_info["wildcard_imports"]
    if identity is not None:
        _visiting.add(identity)
    hit_cycle = False
    try:
        if imports is None:
            seed_imports = []
            if _selected is None:
                direct_pg, _, whole_imports = _node_summary(tree, collect_refs=False)
                if direct_pg:
                    if identity is not None:
                        _cache["results"][identity] = True
                    return True, False
                imports = [(statement, None) for statement in whole_imports]
            else:
                nodes = []
                seen_nodes = set()
                unresolved = False
                for name in _selected:
                    matched = False
                    for definition in definitions.get(name, ()):
                        matched = True
                        if id(definition) not in seen_nodes:
                            seen_nodes.add(id(definition))
                            nodes.append(definition)
                    for pair in top_imports.get(name, ()):
                        matched = True
                        seed_imports.append(pair)
                    if not matched:
                        unresolved = True
                if unresolved and not wildcard_imports:
                    if identity is not None:
                        _cache["results"][identity] = True
                    return True, False

                direct_pg, _, imports = _reachable_nodes(
                    tree, nodes, module_info=module_info, include_wildcards=True,
                )
                if direct_pg:
                    if identity is not None:
                        _cache["results"][identity] = True
                    return True, False

                if seed_imports:
                    seen_pairs = {(id(stmt), None if alias is None else alias.name) for stmt, alias in imports}
                    for stmt, alias in seed_imports:
                        key = (id(stmt), None if alias is None else alias.name)
                        if key not in seen_pairs:
                            seen_pairs.add(key)
                            imports.append((stmt, alias))

        cached_read = _cache["read"]
        if cached_read is None or path is None:
            if identity is not None:
                _cache["results"][identity] = False
            return False, False

        def load_module(parts):
            for candidate in ("/".join(parts) + ".py", "/".join(parts) + "/__init__.py"):
                imported = cached_read(candidate)
                if imported is not None:
                    return candidate, imported
            return None, None

        for statement, alias in imports:
            if isinstance(statement, ast.Import):
                aliases = (alias,) if alias is not None else tuple(statement.names)
                for entry in aliases:
                    parts = tuple(filter(None, entry.name.split(".")))
                    if not parts or parts[0] != "tests":
                        continue
                    candidate, imported = load_module(parts)
                    if imported is None:
                        if identity is not None:
                            _cache["results"][identity] = True
                        return True, False
                    needs_pg, cycled = _source_needs_postgres(
                        imported, path=candidate, read=read, _visiting=_visiting,
                        _selected=None, _cache=_cache, _fast=_fast,
                    )
                    hit_cycle = hit_cycle or cycled
                    if needs_pg:
                        if identity is not None:
                            _cache["results"][identity] = True
                        return True, False
            elif isinstance(statement, ast.ImportFrom):
                aliases = (alias,) if alias is not None else tuple(statement.names)
                package = Path(path).with_suffix("").parts[:-1]
                if statement.level:
                    if statement.level - 1 > len(package):
                        if identity is not None:
                            _cache["results"][identity] = True
                        return True, False
                    package = package[:len(package) - statement.level + 1]
                module = tuple(filter(None, (statement.module or "").split(".")))
                base = (*package, *module) if statement.level else module
                if not base:
                    if statement.level:
                        if identity is not None:
                            _cache["results"][identity] = True
                        return True, False
                    continue
                if base[0] != "tests":
                    continue
                if any(_is_postgres_name(entry.name) for entry in aliases):
                    if identity is not None:
                        _cache["results"][identity] = True
                    return True, False
                if any(entry.name == "*" for entry in aliases):
                    candidate, imported = load_module(base)
                    if imported is None:
                        if identity is not None:
                            _cache["results"][identity] = True
                        return True, False
                    needs_pg, cycled = _source_needs_postgres(
                        imported, path=candidate, read=read, _visiting=_visiting,
                        _selected=None, _cache=_cache, _fast=_fast,
                    )
                    hit_cycle = hit_cycle or cycled
                    if needs_pg:
                        if identity is not None:
                            _cache["results"][identity] = True
                        return True, False
                    continue

                module_file = "/".join(base) + ".py"
                module_source = cached_read(module_file)
                if module_source is not None:
                    selected = frozenset(entry.name for entry in aliases)
                    needs_pg, cycled = _source_needs_postgres(
                        module_source, path=module_file, read=read, _visiting=_visiting,
                        _selected=selected, _cache=_cache, _fast=_fast,
                    )
                    hit_cycle = hit_cycle or cycled
                    if needs_pg:
                        if identity is not None:
                            _cache["results"][identity] = True
                        return True, False
                    continue

                pkg_file = "/".join(base) + "/__init__.py"
                pkg_source = cached_read(pkg_file)
                for entry in aliases:
                    sub_candidate, sub_imported = load_module((*base, entry.name))
                    if sub_imported is not None:
                        needs_pg, cycled = _source_needs_postgres(
                            sub_imported, path=sub_candidate, read=read, _visiting=_visiting,
                            _selected=None, _cache=_cache, _fast=_fast,
                        )
                    elif pkg_source is not None:
                        needs_pg, cycled = _source_needs_postgres(
                            pkg_source, path=pkg_file, read=read, _visiting=_visiting,
                            _selected=frozenset({entry.name}), _cache=_cache, _fast=_fast,
                        )
                    else:
                        if identity is not None:
                            _cache["results"][identity] = True
                        return True, False
                    hit_cycle = hit_cycle or cycled
                    if needs_pg:
                        if identity is not None:
                            _cache["results"][identity] = True
                        return True, False

        if identity is not None and not hit_cycle:
            _cache["results"][identity] = False
        return False, hit_cycle
    finally:
        if identity is not None:
            _visiting.discard(identity)


def source_needs_postgres(source, *, path=None, read=None, _seen=None, _selected=None, _cache=None, _fast=False):
    """Whether a test module or one of its imported helpers requires PostgreSQL.

    Dynamic fixture names are classified conservatively. Relative and ``tests.*`` helpers are followed by symbol,
    walking both top-level and nested imports referenced by reachable code so transitive helper chains are audited
    without pulling unrelated PostgreSQL journeys from shared helper modules. Parsing, import resolution, or dynamic
    fixture resolution failures return ``True``.
    """
    needs_pg, _ = _source_needs_postgres(
        source, path=path, read=read, _visiting=_seen, _selected=_selected, _cache=_cache, _fast=_fast,
    )
    return needs_pg


def browser_needs_postgres(source, *, path=None, read=None, _seen=None, _selected=None, _cache=None):
    """Backward-compatible alias for ``source_needs_postgres``."""
    return source_needs_postgres(
        source, path=path, read=read, _seen=_seen, _selected=_selected, _cache=_cache,
    )


def percentile_75(values, default=5.0):
    values = sorted(values)
    return values[math.ceil(0.75 * len(values)) - 1] if values else default


def durations(history, *, read=None):
    """Return whole-file and per-case estimates for each test bucket.

    When ``read`` is provided, unrecorded full-depth test files use the same AST-based estimate as ``plan_shards``
    so test selection and shard packing agree on every file's duration.
    """
    records = history["files"]
    defaults = {browser: percentile_75([record["seconds"] for path, record in records.items()
                                        if is_browser(path) == browser]) for browser in (False, True)}
    pg_defaults = {
        browser: max(
            defaults[browser],
            percentile_75(
                [record["seconds"] for path, record in records.items()
                 if is_browser(path) == browser and record.get("postgres")],
                defaults[browser],
            ),
        )
        for browser in (False, True)
    }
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
    estimated_cache = {}
    pg_cache = _make_postgres_audit_cache(read) if read is not None else None

    def typical(path, postgres=False):
        browser = is_browser(path)
        return pg_defaults[browser] if postgres else defaults[browser]

    def seconds(path, depth="full"):
        record = records.get(path, {})
        if record:
            full = record.get("seconds", defaults[is_browser(path)])
            return record.get("unit", full) if depth == "unit" else full
        if depth == "unit" or read is None:
            return defaults[is_browser(path)]
        if path not in estimated_cache:
            browser = is_browser(path)
            source = pg_cache["read"](path)
            if source is None:
                estimated_cache[path] = pg_defaults[browser]
            else:
                postgres = (
                    source_needs_postgres(source, path=path, read=read, _cache=pg_cache, _fast=not browser)
                    if source else False
                )
                base = typical(path, postgres=postgres)
                estimated = (
                    estimate_unrecorded(source, base, per_case[browser], postgres=postgres, browser=browser)
                    if source else None
                )
                estimated_cache[path] = estimated["seconds"] if estimated else base
        return estimated_cache[path]

    def case_seconds(path):
        return per_case[is_browser(path)]

    seconds.typical = typical
    seconds.case_seconds = case_seconds
    return seconds


def item_names(source):
    """Module-level test names in order, or None when only pytest can tell what the file collects."""
    if isinstance(source, ast.AST):
        tree = source
    else:
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            return None
    names = []
    for node in tree.body:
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


def _static_int(node, constants, seen=frozenset()):
    """Resolve a simple static integer expression from literals and module constants, or None."""
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if isinstance(node, ast.Name) and node.id in constants and node.id not in seen:
        return _static_int(constants[node.id], constants, seen | {node.id})
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = _static_int(node.operand, constants, seen)
        return None if value is None else (+value if isinstance(node.op, ast.UAdd) else -value)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.FloorDiv)):
        left = _static_int(node.left, constants, seen)
        right = _static_int(node.right, constants, seen)
        if left is None or right is None or abs(left) > _MAX_STATIC_CASES or abs(right) > _MAX_STATIC_CASES:
            return None
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if right != 0:
            return left // right
    return None


def _range_length(bounds):
    """Exact length of ``range(*bounds)`` using unbounded Python integer arithmetic."""
    if len(bounds) == 1:
        start, stop, step = 0, bounds[0], 1
    elif len(bounds) == 2:
        start, stop, step = bounds[0], bounds[1], 1
    else:
        start, stop, step = bounds
    if step > 0:
        return max(0, (stop - start + step - 1) // step)
    return max(0, (start - stop - step - 1) // (-step))


def _raw_parametrize_count(node, constants, seen=frozenset()):
    """Return ``(exact_element_count, is_dynamic)`` before clamping to ``[1, _MAX_STATIC_CASES]``."""
    if isinstance(node, ast.Name):
        if node.id in constants and node.id not in seen:
            return _raw_parametrize_count(constants[node.id], constants, seen | {node.id})
        return 0, True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        total, dynamic = 0, False
        for element in node.elts:
            if isinstance(element, ast.Starred):
                count, star_dynamic = _raw_parametrize_count(element.value, constants, seen)
                total += count
                dynamic = dynamic or star_dynamic
            else:
                total += 1
        return min(total, _MAX_STATIC_CASES), dynamic
    if isinstance(node, ast.Dict):
        total, dynamic = 0, False
        for key, value in zip(node.keys, node.values, strict=True):
            if key is None:
                count, star_dynamic = _raw_parametrize_count(value, constants, seen)
                total += count
                dynamic = dynamic or star_dynamic
            else:
                total += 1
        return min(total, _MAX_STATIC_CASES), dynamic
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
        if node.func.id == "range" and 1 <= len(node.args) <= 3:
            bounds = [_static_int(arg, constants, seen) for arg in node.args]
            if all(value is not None for value in bounds) and (len(bounds) < 3 or bounds[2] != 0):
                return min(_range_length(bounds), _MAX_STATIC_CASES), False
            return 0, True
        if node.func.id in _SEQUENCE_WRAPPERS and len(node.args) == 1:
            return _raw_parametrize_count(node.args[0], constants, seen)
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Add):
            left_count, left_dynamic = _raw_parametrize_count(node.left, constants, seen)
            right_count, right_dynamic = _raw_parametrize_count(node.right, constants, seen)
            return min(left_count + right_count, _MAX_STATIC_CASES), left_dynamic or right_dynamic
        if isinstance(node.op, ast.Mult):
            left_int = _static_int(node.left, constants, seen)
            right_int = _static_int(node.right, constants, seen)
            if left_int is not None and right_int is None:
                count, dynamic = _raw_parametrize_count(node.right, constants, seen)
                return min(count * max(left_int, 0), _MAX_STATIC_CASES), dynamic
            if right_int is not None and left_int is None:
                count, dynamic = _raw_parametrize_count(node.left, constants, seen)
                return min(count * max(right_int, 0), _MAX_STATIC_CASES), dynamic
    return 0, True


def _parametrize_count(node, constants, seen=frozenset()):
    """Return ``(proven_case_count, is_dynamic)`` for a parametrize values expression."""
    count, dynamic = _raw_parametrize_count(node, constants, seen)
    if dynamic:
        return 1, True
    return max(1, min(count, _MAX_STATIC_CASES)), False


def _parametrize_cases(node, constants):
    """Return a safe proven case count for a parametrize values expression."""
    return _parametrize_count(node, constants)[0]


def _item_is_heavy(node):
    """Whether a test function or class contains loops or requests heavy database/browser fixtures."""
    for current in ast.walk(node):
        if isinstance(current, (ast.For, ast.AsyncFor, ast.While)):
            return True
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)) and current.name.startswith("test"):
            for arg in _param_names_of(current):
                if _is_postgres_name(arg) or arg in HEAVY_FIXTURE_NAMES:
                    return True
    return False


def _estimated_items(source):
    """Return safe module test or class names with ``(name, cases, dynamic, heavy)``."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    constants = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            constants[node.targets[0].id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            constants[node.target.id] = node.value

    def multiplier(decorators):
        count, dynamic = 1, False
        for decorator in decorators:
            if (isinstance(decorator, ast.Call) and len(decorator.args) > 1 and
                    isinstance(decorator.func, ast.Attribute) and decorator.func.attr == "parametrize" and
                    isinstance(decorator.func.value, ast.Attribute) and decorator.func.value.attr == "mark"):
                cases, is_dynamic = _parametrize_count(decorator.args[1], constants)
                count = min(count * cases, _MAX_STATIC_CASES)
                dynamic = dynamic or is_dynamic
        return (1, True) if dynamic else (count, False)

    found = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            cases, dynamic = multiplier(node.decorator_list)
            found.append((node.name, cases, dynamic, _item_is_heavy(node)))
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            class_cases, class_dynamic = multiplier(node.decorator_list)
            methods = [
                (child, *multiplier(child.decorator_list)) for child in node.body
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith("test")
            ]
            if methods:
                any_dynamic = class_dynamic or any(is_dynamic for _, _, is_dynamic in methods)
                total_cases = 1 if any_dynamic else min(class_cases * sum(cases for _, cases, _ in methods), _MAX_STATIC_CASES)
                any_heavy = any(_item_is_heavy(child) for child, _, _ in methods)
                found.append((node.name, total_cases, any_dynamic, any_heavy))
    return found or None


def estimate_unrecorded(source, typical, per_case=None, *, postgres=False, browser=False):
    """Estimate a new file from test functions without importing or executing it.

    Static ``range(...)`` and constant expressions use their exact proven case count (and can be sliced).
    Dynamic ``@pytest.mark.parametrize`` items keep ``cases=1`` so planning never creates empty slices, while
    receiving an evidence-based duration floor. Files with loops or heavy database/browser fixtures floor at
    ``typical`` so single-function integration or browser tests are not collapsed to one fast case.
    """
    items = _estimated_items(source)
    if not items:
        return None
    rate = typical if per_case is None else per_case
    dynamic_floor = max(
        typical * DYNAMIC_PARAMETRIZE_TYPICAL_FACTOR,
        DYNAMIC_PARAMETRIZE_CASES * per_case if per_case is not None else 0.0,
    )
    costs = {}
    cases_map = {}
    for name, cases, dynamic, _ in items:
        costs[name] = max(rate * cases, dynamic_floor) if dynamic else rate * cases
        cases_map[name] = cases
    total = sum(costs.values())
    heavy_names = [name for name, _, _, heavy in items if heavy]
    if total < typical and (postgres or browser or heavy_names):
        targets = heavy_names or [name for name, _, _, _ in items]
        target_sum = sum(costs[name] for name in targets)
        deficit = typical - total
        if target_sum > 0:
            for name in targets:
                costs[name] += deficit * (costs[name] / target_sum)
        else:
            share = deficit / len(targets)
            for name in targets:
                costs[name] += share
        total = sum(costs.values())
    return {"seconds": total, "items": costs, "cases": cases_map}


def _pack_into(units, shards, files):
    """Place each unit on the lightest shard, spreading pieces of one file across shards when possible."""
    heap = [(sum(unit["seconds"] for unit in shard), index) for index, shard in enumerate(shards)]
    heapq.heapify(heap)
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


def pack(units, count):
    """Longest processing time first: each unit joins the lightest shard. Every unit lands in exactly one shard.

    Pieces of one file go to different shards while there are any, because they tend to be underestimated together."""
    return _pack_into(units, [[] for _ in range(count)], [set() for _ in range(count)])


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
    if len(items) <= 1:
        return whole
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

    def pack_groups(candidate_groups, candidate_keys, candidate_shares):
        """Pack each service group and backfill underfilled PostgreSQL shards with compatible non-PG units.

        PostgreSQL units stay fixed on their allocated PostgreSQL shards (zero extra PG containers are ever
        started), while excess non-PG units may fill idle headroom on already-allocated PG shards when doing
        so strictly lowers peak load or eliminates an over-capacity shard without adding web setup.
        """
        packed = {key: pack(candidate_groups[key], share) for key, share in zip(candidate_keys, candidate_shares, strict=True)}
        pg_keys = [key for key in candidate_keys if key[0]]
        if not pg_keys:
            return [shard for key in candidate_keys for shard in packed[key] if shard]
        # Track current shards per group; backfill from heavier non-PG groups into lighter compatible PG groups.
        for src in [key for key in candidate_keys if not key[0]]:
            compatible = [
                dst for dst in pg_keys
                if (not src[1] or dst[1])
                and sum(sum(u["seconds"] for u in shard) for shard in packed[dst]) / max(len(packed[dst]), 1)
                < sum(sum(u["seconds"] for u in shard) for shard in packed[src]) / max(len(packed[src]), 1)
            ]
            if not compatible:
                continue
            # Prefer exact web match first, then the lightest compatible PG group.
            dst = min(
                compatible,
                key=lambda k: (
                    k[1] != src[1],
                    sum(sum(u["seconds"] for u in shard) for shard in packed[k]) / max(len(packed[k]), 1),
                    k,
                ),
            )
            dst_shards = [list(shard) for shard in packed[dst]]
            dst_files = [{file_of(u) for u in shard} for shard in dst_shards]
            src_share = len(packed[src])
            src_shards = [[] for _ in range(src_share)]
            src_files = [set() for _ in range(src_share)]
            old_peak = max(
                (sum(u["seconds"] for u in shard) for shard in (*packed[dst], *packed[src])),
                default=0.0,
            )
            combined_shards = dst_shards + src_shards
            combined_files = dst_files + src_files
            _pack_into(candidate_groups[src], combined_shards, combined_files)
            new_peak = max((sum(u["seconds"] for u in shard) for shard in combined_shards if shard), default=0.0)
            if new_peak < old_peak:
                packed[dst] = dst_shards
                packed[src] = [shard for shard in src_shards if shard]
        return [shard for key in candidate_keys for shard in packed[key] if shard]

    def effective_group_avg(candidate_groups, candidate_keys, candidate_shares, index):
        """Effective average load per shard for group ``index``, accounting for compatible PG shard headroom."""
        key = candidate_keys[index]
        raw_avg = sum(unit["seconds"] for unit in candidate_groups[key]) / candidate_shares[index]
        if key[0] or raw_avg <= capacity:
            return raw_avg
        # Check if already-allocated compatible PG shards have unused capacity that can absorb the overflow.
        headroom = 0.0
        for other_index, other_key in enumerate(candidate_keys):
            if other_key[0] and (not key[1] or other_key[1]):
                other_load = sum(unit["seconds"] for unit in candidate_groups[other_key])
                headroom += max(0.0, candidate_shares[other_index] * capacity - other_load)
        remaining = max(0.0, sum(unit["seconds"] for unit in candidate_groups[key]) - headroom)
        return remaining / candidate_shares[index]

    def allocate_with_spare(candidate_groups):
        candidate_keys = sorted(candidate_groups)
        candidate_shares = allocate(
            [max(sum(unit["seconds"] for unit in candidate_groups[key]), 0.001) for key in candidate_keys],
            count,
        )
        candidate_spare = min(spare, MATRIX_LIMIT - sum(candidate_shares))
        for _ in range(candidate_spare):
            over = [
                index for index, key in enumerate(candidate_keys)
                if candidate_shares[index] < len(candidate_groups[key])
                and effective_group_avg(candidate_groups, candidate_keys, candidate_shares, index) > capacity
            ]
            if not over:
                break
            index = max(
                over,
                key=lambda i: (
                    effective_group_avg(candidate_groups, candidate_keys, candidate_shares, i),
                    -i,
                ),
            )
            candidate_shares[index] += 1
        return candidate_keys, candidate_shares

    def projected_peak(candidate_groups):
        """Return the longest projected shard after allocating workers to groups.

        A service group may only be merged when this measured projection improves. Keeping the
        comparison here, beside the final packer, prevents a heuristic merge from trading a
        lower group count for a longer critical path.
        """
        candidate_keys, candidate_shares = allocate_with_spare(candidate_groups)
        return max(
            (sum(unit["seconds"] for unit in shard)
             for shard in pack_groups(candidate_groups, candidate_keys, candidate_shares)),
            default=0,
        )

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
    # Web setup is additive, while PostgreSQL remains an isolation boundary. Merge a no-web
    # group into its same-PostgreSQL web group only when the actual projected peak improves.
    while True:
        current_peak = projected_peak(groups)
        candidates = []
        for key in sorted(groups):
            if key[1]:
                continue
            host = (key[0], True)
            if host not in groups:
                continue
            candidate_groups = {other: values for other, values in groups.items() if other not in (key, host)}
            merged = (key[0], True)
            candidate_groups[merged] = groups[key] + groups[host]
            peak = projected_peak(candidate_groups)
            if peak < current_peak:
                candidates.append((current_peak - peak, key, host, candidate_groups))
        if not candidates:
            break
        _, key, host, groups = max(candidates, key=lambda item: (item[0], tuple(-part for part in item[1]), item[2]))
    keys, shares = allocate_with_spare(groups)
    shards = []
    for units_in_shard in pack_groups(groups, keys, shares):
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
    read = read or getattr(needs, "_pg_read", None) or (lambda path: (ROOT / path).read_text(encoding="utf-8"))
    pg_cache = getattr(needs, "_pg_cache", None) if read == getattr(needs, "_pg_read", None) else None
    if pg_cache is None:
        pg_cache = _make_postgres_audit_cache(read)
    records, expected = history["files"], durations(history)
    # A caller may subtract the measured startup budget from a short target. Keep the
    # capacity positive so collection overhead cannot make the packer create zero shards.
    target = max(float(target), 1.0)
    limit = target * cores / 2
    units = {"tests": [], "browser": []}
    for path, depth in sorted(selection.items()):
        record = records.get(path, {})
        browser = is_browser(path)
        postgres, web = needs(path)
        source_for_flags = None
        if browser:
            source_for_flags = pg_cache["read"](path)
            if source_for_flags is None:
                # A browser source that cannot be audited must receive the PostgreSQL environment.
                postgres = True
            elif source_for_flags or "postgres" in record:
                # The source audit is authoritative for browser files.  This discards helper-text fallback matches
                # while retaining a previously recorded positive marker until the source proves otherwise.
                postgres = bool(record.get("postgres")) or source_needs_postgres(
                    source_for_flags, path=path, read=read, _cache=pg_cache,
                )
        elif depth == "full" and not postgres:
            source_for_flags = pg_cache["read"](path)
            if source_for_flags is None:
                # A non-browser source that cannot be audited must receive the PostgreSQL environment.
                postgres = True
            elif source_for_flags:
                # Self-heal a stale or poisoned history record ("postgres": False) when the file's AST needs PG.
                postgres = source_needs_postgres(
                    source_for_flags, path=path, read=read, _cache=pg_cache, _fast=True,
                )
        flags = {"depth": depth, "postgres": postgres and depth == "full", "web": web or browser}
        seconds = expected(path, depth) if record or depth == "unit" else expected.typical(path, postgres=flags["postgres"])
        if depth == "unit":
            pieces = [{"args": [path], "seconds": seconds, "longest": seconds}]
        else:
            if browser:
                source = source_for_flags or ""
            elif seconds > limit or not record:
                source = source_for_flags if source_for_flags is not None else (pg_cache["read"](path) or "")
            else:
                source = ""
            if not record and source:
                estimated = estimate_unrecorded(
                    source, seconds, expected.case_seconds(path),
                    postgres=flags["postgres"], browser=browser,
                )
                if estimated:
                    record, seconds = estimated, estimated["seconds"]
            parsed_entry = pg_cache["parsed"].get(path) if seconds > limit else None
            pieces = split_file(path, record, seconds, limit, parsed_entry["tree"] if parsed_entry is not None else source)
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
    # SIGUSR1 runs faulthandler once at the very end of a timed-out shard right before termination, so any cross-thread
    # frame-walking crash cannot affect healthy tests.
    faulthandler.register(signal.SIGUSR1, file=os.open(f"{file}.stacks", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644))
    file.write_text("", encoding="utf-8")
    if hasattr(config, "workerinput") or not getattr(config.option, "numprocesses", None):
        running = file  # The xdist controller only hears of its workers' tests.


def pytest_sessionstart(session):
    """Avoid building collectors for thousands of unrelated siblings for each whole file in a shard."""
    config = session.config
    if config.option.pyargs or not config.args:
        return
    paths = {config.invocation_params.dir / arg.partition("::")[0] for arg in config.args}
    if not all(path.suffix == ".py" and path.is_file() for path in paths):
        return  # Let pytest handle directories, missing targets and other forms of discovery.

    class ShardFiles:
        @staticmethod
        def pytest_ignore_collect(collection_path):
            # Pytest resolves the actual arguments (including node IDs) before directory collection.
            if collection_path.suffix == ".py" and not session.isinitpath(collection_path, with_parents=True):
                return True

    config.pluginmanager.register(ShardFiles())


def pytest_runtest_logstart(nodeid):
    if running:
        with suppress(OSError):
            running.write_text(nodeid, encoding="utf-8")


def pytest_runtest_logfinish():
    if running:
        with suppress(OSError):
            running.write_text("", encoding="utf-8")


def case_target(nodeid):
    """A shard can name a module-level test or class, including all its parameter values."""
    path, _, name = nodeid.partition("[")[0].partition("::")
    return f"{path}::{name.partition('::')[0]}"


def pytest_collection_modifyitems(config, items):
    slices = json.loads(os.environ.get("CI_TEST_SLICES") or "{}")
    if not slices:
        return
    cases = defaultdict(list)
    for item in items:
        cases[case_target(item.nodeid)].append(item.nodeid)
    dropped = set()
    for name, (count, numbers) in slices.items():
        dropped.update(nodeid for index, nodeid in enumerate(sorted(cases[name])) if index % count + 1 not in numbers)
    config.hook.pytest_deselected(items=[item for item in items if item.nodeid in dropped])
    items[:] = [item for item in items if item.nodeid not in dropped]


def pytest_deselected(items):
    """Only the workers see what the marker and slice filters removed. Keep evidence across all of them."""
    directory = os.environ.get("CI_RUNNING_TESTS")
    if directory and items:
        benchmarks = all(item.get_closest_marker("cpu_budget") or item.get_closest_marker("wall_benchmark")
                         for item in items)
        (Path(directory) / ("benchmarks" if benchmarks else "other")).touch()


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
            runs.append((["-m", "pytest", *parallel, *plugins, "-m", marks, *names], slices,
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
    """Return the pytest exit code, BENCHMARKS_ONLY for an intentional exclusion, or TIMED_OUT at the deadline."""
    if time.monotonic() >= deadline:
        print("::error::The shard reached its time limit before all its tests had started", flush=True)
        return TIMED_OUT
    with tempfile.TemporaryDirectory(prefix="ci-running-", ignore_cleanup_errors=True) as directory:
        process = subprocess.Popen(arguments, env={**env, "CI_RUNNING_TESTS": directory}, cwd=cwd, start_new_session=True)
        grace = min(STOP_SECONDS, 5)  # A cancelled job is killed soon after its first signal.
        try:
            code = process.wait(max(0, deadline - time.monotonic()))
            if code == NO_TESTS_COLLECTED and (Path(directory) / "benchmarks").exists() and not (Path(directory) / "other").exists():
                return BENCHMARKS_ONLY
            return code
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


def load_plan(path, bucket, digest, total):
    """A failed-job rerun can reuse the original plan, but never a different plan under the same artifact name."""
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise SystemExit("::error::Downloaded ci-plan differs from the matrix plan. Re-run the whole workflow.")
    plan = json.loads(data)
    if str(len(plan[bucket])) != total:
        raise SystemExit(f"::error::{bucket} matrix size differs from ci-plan. Re-run the whole workflow.")
    return plan


def run_shard(plan, bucket, number, call=None):
    shards = plan[bucket]
    if not 1 <= number <= len(shards):
        print(f"::error::{bucket} shard {number} is missing from ci-plan ({len(shards)} shards)", flush=True)
        return 2
    shard = shards[number - 1]
    kind = shard.get("bucket", bucket)  # The first stage has both kinds of shards.
    runs = commands(shard, kind, bool(os.environ.get("CI_HISTORY_DIR")))
    if not runs:
        print(f"::error::{bucket} shard {number} has no planned tests", flush=True)
        return 2
    call = call or partial(run_limited, deadline=time.monotonic() + shard_limit())
    changed = plan.get("changed")
    status = 0
    failures = os.environ.get("CI_FAILED_NODEIDS")
    ran_tests = False
    for arguments, slices, postgres in runs:
        environment = {**os.environ, "CI_TEST_SLICES": json.dumps(slices)}
        if not postgres:
            # Without the service, setting the URL would only make xdist seed a database template.
            environment.pop("TEST_POSTGRES_URL", None)
        if changed and _includes_marker_audit(arguments):
            environment["ROTA_POSTGRES_MARKER_CHANGED_FILES"] = "\n".join(changed)
        else:
            environment.pop("ROTA_POSTGRES_MARKER_CHANGED_FILES", None)
        # The variable gives way to --timeout in PYTEST_ADDOPTS, and to a value the caller has set.
        environment["PYTEST_TIMEOUT"] = environment.get("PYTEST_TIMEOUT") or str(TEST_TIMEOUT_SECONDS[kind])
        print(f"{bucket} shard {number}/{len(shards)}: python {' '.join(arguments)}", slices or "", flush=True)
        code = call([sys.executable, *arguments], env=environment, cwd=ROOT)
        if code is BENCHMARKS_ONLY:
            print("Only benchmarks were collected. They run in the quality lane.", flush=True)
            continue
        if bucket == "first" and code in (USAGE_ERROR, NO_TESTS_COLLECTED):
            # The first stage is a hint, and the full suite follows. A shard in which no test ran has found no failure.
            print(f"::warning::First stage shard {number} ran no test (pytest exit {code}). The full suite decides.", flush=True)
            continue
        # A second, unit-only pass over invariant files can find only integration cases. It cannot pass a shard alone.
        if code == NO_TESTS_COLLECTED:
            if ran_tests:
                continue
            print(f"::error::{bucket} shard {number} collected no runnable tests", flush=True)
        ran_tests = code == 0
        status = status or code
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
    parser.add_argument("--bucket", choices=sorted([*MARKS, "first"]), required=True)
    parser.add_argument("--shard", type=int, required=True)
    options = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(128 + signal.SIGTERM))  # So that the tests are stopped as well.
    plan = load_plan(options.plan, options.bucket, os.environ.get("CI_PLAN_SHA256"), os.environ.get("CI_SHARD_TOTAL"))
    raise SystemExit(run_shard(plan, options.bucket, options.shard))
