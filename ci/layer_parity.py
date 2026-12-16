"""Check a partition against an independent, unfiltered pytest collection.

Run with python3 -I from the trusted checkout (including quarantine_registry.py).
Inputs are JSON. Collection and each observed layer are arrays of node IDs, with
repetitions intact. Use the registry's anonymous IDs for shareable inventories.
Shadow predicts placement only. Verify requires independently observed, completed
IDs per layer, excluding skips, cancellations and filtered tests.

    python3 -I ci/layer_parity.py ids.json shadow --markers markers.json
    python3 -I ci/layer_parity.py ids.json verify assignments.json observed.json
"""
import argparse
import ast
from collections import Counter, defaultdict
from collections.abc import Mapping
import json
from pathlib import Path
import re
from runpy import run_path


# Isolated mode excludes even the script directory. Never import the candidate.
_REGISTRY = run_path(str(Path(__file__).with_name("quarantine_registry.py")))
_NODE = re.compile(_REGISTRY["BASE_NODE"] + r"(?:\[.*\])?")
UNIT, INTEGRATION, BROWSER, HEAVY = LAYERS = (
    "tier1_unit", "tier2_integration", "tier3_browser", "tier3_heavy",
)

# Older protected bases have the registry's identity grammar but no category matcher.
_PROTECTED = _REGISTRY.get("PROTECTED_TEST") or re.compile(
    r"auth|permission|access|security|rbac|forbidden|privilege|login|sign_?in|csrf|"
    r"privac|private|tenan|isolation|(?:cross|other|across)_org|redact|disclosure|readme_empty|"
    r"migrat|alembic|concurren|parallel|deadlock|atomic|serializ(?:able|ation)|lost_update|"
    r"(?:^|[^a-z])(?:races?|locks?|locking|roles?)(?![a-z])|"
    r"verdict|gate|approv|working_policy|trusted_|quarantine|known_failures|census|"
    r"safety|mandatory|duty_runs?|consecutive_dut|cp_sat_generation|golden_scenarios",
    re.IGNORECASE,
)
_EXTRA = re.compile(
    r"deny_?list|pii|clinical_rule|golden_scenario|self_?approval|workingpolicy|"
    r"hosted_ci|layer_parity|layer_segregation|merge_queue|queue_reuse|session_hardening|password|oidc|"
    r"test_(?:policy_(?:importer_)?v\d+|postgres_markers|stop_loss|timing_guard)\.py",
    re.IGNORECASE,
)


def is_protected(node):
    identity = node.partition("[")[0]
    return bool(_PROTECTED.search(identity) or _EXTRA.search(identity))


def _strings(values, label):
    if not isinstance(values, (list, tuple)) or not all(isinstance(s, str) for s in values):
        raise ValueError(f"{label} must be an array of strings")
    return values


def _collection(values):
    nodes = _strings(values, "collection")
    if not nodes or any(not _NODE.fullmatch(node) for node in nodes):
        raise ValueError("empty or invalid pytest collection")
    return sorted(nodes)


def verify_layer_parity(collected_ids, assignments, *, observed=None, enabled_layers=LAYERS):
    """Expand file defaults and exact-ID overrides. Return sorted buckets or raise.

    Each occurrence has one destination. Compare observations per bucket, so a
    swap cannot pass even when the combined multiset and all counts match.
    """
    nodes = _collection(collected_ids)
    enabled = _strings(enabled_layers, "enabled layers")
    if not enabled or len(set(enabled)) != len(enabled) or set(enabled).difference(LAYERS):
        raise ValueError("invalid enabled layers")
    buckets = {layer: [] for layer in enabled}
    files = {node.partition("::")[0] for node in nodes}
    if not isinstance(assignments, Mapping):
        raise ValueError("expected assignment mapping")
    if set(assignments).difference(files, nodes):
        raise ValueError("orphan assignment")
    if any(layer not in enabled for layer in assignments.values()):
        raise ValueError("invalid or disabled layer assignment")
    for node in nodes:
        layer = assignments.get(node, assignments.get(node.partition("::")[0]))
        if layer is None:
            raise ValueError(f"unassigned ID in {node.partition('[')[0]}")
        if layer != UNIT and is_protected(node):
            raise ValueError(f"protected ID requires {UNIT}: {node.partition('[')[0]}")
        buckets[layer].append(node)

    if observed is not None and (not isinstance(observed, Mapping) or set(observed) != set(enabled)):
        raise ValueError("observed layers differ from enabled layers")
    for layer, expected in buckets.items():
        if not expected:
            raise ValueError(f"unexpected zero IDs in {layer}")
        if observed is not None:
            actual = Counter(_strings(observed[layer], layer))
            planned = Counter(expected)
            if planned != actual:
                raise ValueError(f"{layer} observation mismatch: {(planned - actual).total()} missing, "
                                 f"{(actual - planned).total()} extra")
    return buckets


_BUDGETS = {"cpu_budget", "wall_benchmark"}
_DATABASE = {"postgres", "postgresql"}
_FIXTURES = {
    "h", "database_template", "postgres_url", "live_server", "client", "app",
    "budget_h", "issued_harness", "harness", "sqlite_harness", "db", "server",
    "http_client", "api_client", "worker", "tmp_path", "tmp_path_factory", "tmpdir",
}
_POSTGRES_FIXTURES = {"pg", "postgres_worker_url", "postgres_template"}
_BOUNDARIES = {
    "getfixturevalue", "Harness",
    "postgres_harness", "TestClient", "FastAPI", "create_app", "make_engine",
    "create_engine", "sqlite3", "subprocess", "sleep", "read_text", "read_bytes",
    "write_text", "write_bytes", "HTTPServer", "ThreadingHTTPServer", "TCPServer",
    "ThreadingTCPServer", "process_one",
}


def _layer(marks):
    if len(marks & {"unit", "integration", "browser"}) > 1:
        raise ValueError("conflicting layer markers")
    if "browser" in marks:
        return BROWSER
    if marks & (_BUDGETS | _DATABASE):
        return HEAVY
    return INTEGRATION if "integration" in marks else UNIT


def _marks(expressions):
    marks = set()
    for expr in expressions:
        if isinstance(expr, (ast.List, ast.Tuple)):
            marks.update(_marks(expr.elts))
        if isinstance(expr, ast.Call):
            expr = expr.func
        if isinstance(expr, ast.Attribute) and ast.unparse(expr.value) == "pytest.mark":
            marks.add(expr.attr)
    return marks


def _boundary_marks(function, helpers):
    pending = {function}
    seen = set()
    fixtures = set()
    names = set()
    while pending:
        fn = pending.pop()
        seen.add(fn)
        fixtures.update(arg.arg for arg in (*fn.args.args, *fn.args.kwonlyargs))
        for decorator in fn.decorator_list:
            if isinstance(decorator, ast.Call) and ast.unparse(decorator.func) == "pytest.mark.usefixtures":
                fixtures.update(arg.value for arg in decorator.args if isinstance(arg, ast.Constant))
        for part in ast.walk(fn):
            if isinstance(part, ast.Name):
                names.add(part.id)
            elif isinstance(part, ast.Attribute):
                names.add(part.attr)
        pending.update(helpers[name] for name in (names | fixtures) & helpers.keys() if helpers[name] not in seen)
    if fixtures & {"browser", "page", "chromium"}:
        return {"browser"}
    if fixtures & _POSTGRES_FIXTURES:
        return {"postgres"}
    if fixtures & _FIXTURES or names & _BOUNDARIES:
        return {"integration"}
    return set()


def _ast_markers(path):
    """Predict layers by qualified test name without importing the test module.

    This static estimate follows local helpers. Use collection markers for
    resolved fixture closures, indirect parameters and generated tests.
    """
    path = Path(path)
    tree = ast.parse(path.read_bytes(), filename=str(path))
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    helpers = {stmt.name: stmt for stmt in tree.body if isinstance(stmt, functions)}
    result = {}

    def classify(body, prefix, inherited):
        common = inherited | _marks(stmt.value for stmt in body if isinstance(stmt, ast.Assign)
                                    and any(isinstance(t, ast.Name) and t.id == "pytestmark"
                                            for t in stmt.targets))
        for stmt in body:
            if isinstance(stmt, ast.ClassDef):
                classify(stmt.body, prefix + stmt.name + "::", common | _marks(stmt.decorator_list))
            if not isinstance(stmt, functions) or not stmt.name.startswith("test_"):
                continue
            marks = common | _marks(stmt.decorator_list)
            if path.name.startswith("test_browser"):
                marks.add("browser")
            if "browser" not in marks:
                marks.update(_boundary_marks(stmt, helpers))
            result[prefix + stmt.name] = marks

    classify(tree.body, "", set())
    return result


def classify_test_file_ast(path):
    """Map qualified test names to predicted layers before Tier 1 protection."""
    return {name: _layer(marks) for name, marks in _ast_markers(path).items()}


def build_shadow_plan(collected_ids, *, markers=None, root=Path("."), enabled_layers=LAYERS):
    """Return a JSON-ready per-ID plan. Count source files before protection.

    Match the functional census by excluding non-browser budget cases from
    file types, retaining PostgreSQL as integration and counting budget-only
    files separately. Every case still gets a destination.
    """
    nodes = _collection(collected_ids)
    if markers is not None and (not isinstance(markers, Mapping) or set(markers) != set(nodes)):
        raise ValueError("marker inventory differs from collection")
    source = defaultdict(set)
    predictions = {}
    assignments = {}
    pins = Counter()
    for node in nodes:
        file, _, name = node.partition("[")[0].partition("::")
        if markers is None:
            if file not in predictions:
                path = (Path(root) / file).resolve(strict=True)
                if not path.is_relative_to(Path(root).resolve()):
                    raise ValueError("test file outside source tree")
                predictions[file] = _ast_markers(path)
            if name not in predictions[file]:
                raise ValueError(f"missing test declaration in {file}: {name}")
            marks = predictions[file][name]
        else:
            marks = set(_strings(markers[node], "markers"))
            if not marks & {"unit", "integration", "browser"}:
                raise ValueError("missing collected layer marker")
        layer = _layer(marks)
        kinds = source[file]
        if layer == BROWSER or not marks & _BUDGETS:
            kinds.add(INTEGRATION if layer == HEAVY else layer)
        if is_protected(node):
            pins[layer] += 1
            layer = UNIT
        assignments[node] = layer

    buckets = verify_layer_parity(nodes, assignments, enabled_layers=enabled_layers)
    categories = Counter()
    for kinds in source.values():
        if len(kinds) > 1:
            categories["mixed"] += 1
        else:
            categories[next(iter(kinds), "budget_only")] += 1
    return {
        "assignments": assignments,
        "summary": {
            "parity": "PASS", "collected": len(nodes), "files": len(source),
            "unit_only": categories[UNIT], "integration_only": categories[INTEGRATION],
            "mixed": categories["mixed"], "browser": categories[BROWSER],
            "budget_only": categories["budget_only"],
            "protected_pinned": pins.total(), "pinned_from": dict(pins),
            "layers": {key: len(ids) for key, ids in buckets.items()},
        },
    }


def _read(path):
    def unique(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError("duplicate JSON key")
        return data
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("collection", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    shadow = commands.add_parser("shadow")
    shadow.add_argument("--root", type=Path, default=Path("."))
    shadow.add_argument("--markers", type=Path)
    verify = commands.add_parser("verify")
    verify.add_argument("assignments", type=Path)
    verify.add_argument("observed", type=Path)
    args = parser.parse_args()
    try:
        nodes = _read(args.collection)
        if args.command == "shadow":
            marks = _read(args.markers) if args.markers else None
            if args.markers and marks is None:
                raise ValueError("missing marker inventory")
            report = build_shadow_plan(nodes, markers=marks, root=args.root)
        else:
            observed = _read(args.observed)
            if observed is None:
                raise ValueError("missing observations")
            buckets = verify_layer_parity(nodes, _read(args.assignments), observed=observed)
            report = {"parity": "PASS", "layers": {key: len(ids) for key, ids in buckets.items()}}
    except (ValueError, OSError, SyntaxError) as exc:
        print(json.dumps({"parity": "FAIL", "error": str(exc)}))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
