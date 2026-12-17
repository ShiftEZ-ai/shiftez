"""Check a partition against an independent, unfiltered pytest collection.

Run with python3 -I from the trusted checkout (including quarantine_registry.py).
Inputs are JSON. Collection and each observed layer are arrays of node IDs, with
repetitions intact. Use the registry's anonymous IDs for shareable inventories.
Use unfiltered pytest collection and item.iter_markers() after layer assignment.
Supply --markers as a mapping from each ID to its marker names. Only use
--root for offline AST diagnostics without pytest's resolved markers. For
collected markers and verification, point --repo-root at the candidate checkout
(defaults to the working directory). Candidate modules are never imported.
Shadow predicts placement only. Verify requires independently observed,
completed IDs per layer, excluding skips, cancellations and filtered tests.

    python3 -I ci/layer_parity.py ids.json shadow --markers markers.json
    python3 -I ci/layer_parity.py ids.json verify assignments.json observed.json
"""
import argparse
import ast
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Collection, Mapping
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path


# Isolated mode excludes even the script directory. Never import the candidate.
_REGISTRY = run_path(str(Path(__file__).with_name("quarantine_registry.py")))
_NODE = re.compile(_REGISTRY["BASE_NODE"] + r"(?:\[.*\])?")
UNIT, REQUIRED_PROOF = REQUIRED_PR_LAYERS = ("tier1_unit", "tier1_required_proof")
INTEGRATION, BROWSER, HEAVY = ("tier2_integration", "tier3_browser", "tier3_heavy")
LAYERS = (*REQUIRED_PR_LAYERS, INTEGRATION, BROWSER, HEAVY)

# Reviewed suites stay mandatory even when the individual test names are opaque.
PROTECTED_TEST_FILES = frozenset({
    "tests/test_mandatory_safety_rules.py", "tests/test_mandatory_duty_runs.py",
    "tests/test_cp_sat_generation.py", "tests/test_golden_scenarios.py",
    "tests/test_organisation_isolation.py", "tests/test_data_safety.py",
    "tests/test_public_denylist.py",
    "tests/test_readme_empty.py", "tests/test_auditor_write_guards.py",
    "tests/test_duty_rank_visibility.py", "tests/test_contact_configuration.py",
    "tests/test_account_onboarding.py", "tests/test_accounts.py", "tests/test_identity_store.py",
    "tests/test_identity_person_link.py", "tests/test_person_accounts.py", "tests/test_self_profile.py",
    "tests/test_person_history.py", "tests/test_person_activity.py", "tests/test_person_availability.py",
    "tests/test_person_record.py", "tests/test_person_label_properties.py", "tests/test_employee_read_contracts.py",
    "tests/test_directory.py", "tests/test_directory_endpoint.py", "tests/test_directory_fields_ssot.py",
    "tests/test_people_catalogue_scope.py", "tests/test_browser_people_merged.py",
    "tests/test_browser_person_card.py", "tests/test_browser_person_profile.py", "tests/test_browser_person_record.py",
    "tests/test_client_person_route.py", "tests/test_browser_person_dated_deactivation.py",
    "tests/test_person_fairness.py", "tests/test_person_score.py", "tests/test_person_workload.py",
    "tests/test_browser_session.py", "tests/test_browser_session_shell.py", "tests/test_web_session_reset.py",
    "tests/test_audit_filters.py", "tests/test_conditional_reads.py", "tests/test_department_create.py",
    "tests/test_bulk_linked_people.py", "tests/test_bulk_planner_read_scope.py", "tests/test_bulk_swap_scope.py",
    "tests/test_bulk_staged.py", "tests/test_bulk_action_subject_binding.py", "tests/test_generation_sequence.py",
    "tests/test_view_defaults_print_api.py", "tests/test_requests_decided_filter.py",
    "tests/test_read_io.py", "tests/test_live_scopes.py",
    "tests/test_calendar_feed.py", "tests/test_data_crypto.py", "tests/test_rate_limits.py",
    "tests/test_monitor_events.py", "tests/test_production_identity_guard.py", "tests/test_github_integrations.py",
    "tests/test_feedback_api.py", "tests/test_feedback_service.py", "tests/test_feedback_contracts.py",
    "tests/test_pwa_push.py", "tests/test_pwa_push_postgres.py", "tests/test_schedule_export.py",
    "tests/test_request_decide_many.py", "tests/test_residency.py", "tests/test_residency_receipts.py",
    "tests/test_review_routes.py", "tests/test_subject_independence.py", "tests/test_governance_guards.py",
    "tests/test_leavers.py", "tests/test_backup_job.py", "tests/test_deployment_preflight.py",
})
PROTECTED_TEST_PREFIXES = ("tests/test_publish_test_people_guard",)

# Also cover protected cases in mixed suites. Match whole words, including
# CamelCase class names, without treating parameter labels as evidence.
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_PROTECTED = re.compile(
    r"(?:^|[_.:/])(?:"
    r"oauth|(?:un|re)?auth(?:enticat[a-z]*|ori[szt][a-z]*)?|authors?|authorship|"
    r"permissions?|access|inaccessible|security|rbac|forbidden|(?:un)?privilege[ds]?|"
    r"logins?|sign_?ins?|signing|sign_?out|signed_(?:in|out)|logout|csrf|cookies?|bearer|"
    r"anonymous|accounts?|credentials?|credentialers?|secrets?|data_key|encrypted|encryption|hardening|rate_limits?|"
    r"identity_disable|session_rotation|(?:gh|app|agent|api)_tokens?|tamper(?:ed|ing)?|"
    r"expired_sessions?|session_expiry|mailbox(?:es)?|onboarding|grants?|auditors?|authorit(?:y|ies)|"
    r"ownership|independen(?:ce|t)|actor_scoped|scoped_to_the_actor|linked_person|someone_elses?|"
    r"owner_only|(?:requires|checks)_owner|only_to_its_writer|read_only_(?:reader|viewer)s?|"
    r"privati[sz]\w*|withh(?:old|eld)\w*|escap(?:e[ds]?|ing)|redirect(?:s|ed|ing)?|"
    r"viewer_tokens?|refus(?:e[ds]?|ing)_outside\w*|travers(?:al|e[ds]?|ing)|symlinks?|"
    r"reader_scope|unreadable_fields?|only_(?:own|visible)|own_(?:duties|requests?|devices)|"
    r"programme_leads?|(?:non_?)?coordinators?|non_editor|requires?_(?:management|creator|a_session)|"
    r"(?:non_?)?admins?|administrators?|staff|unlinked|unaffiliated|(?:un)?permitted|"
    r"(?:manager|developer|operator)s?_only|only_(?:managers?|developers?|operators?|creator)|"
    r"cannot_(?:read|download|see|view|edit|write|change|open|list|restore|reveal|decide|withdraw)|den(?:y|ies|ied)|"
    r"delegat(?:ed|ion)|revok(?:e[ds]?|ing)|revocation|"
    r"privacy|private|tenan(?:cy|ts?)|isolat(?:ion|e[ds]?)|foreign|organi[sz]ations?|org_sharing|"
    r"same_(?:department|dept|org(?:anisation)?)|"
    r"(?:cross|crosses|other|another|across|wrong|different|outside|sibling|between|acting|original)_"
    r"(?:org(?:ani[sz]er)?|department|dept|person|user|owner|actor|identity|programme)s?|"
    r"departments?_(?:scope[ds]?|scoping|bound|boundar(?:y|ies)|separate|shared|sharing)|"
    r"personal|sensitive|contacts?|leavers?|anonymi[sz](?:e[ds]?|ing|ation)|audiences?|visibility|"
    r"disclos(?:e[ds]?|ing|ures?)|leak(?:s|ed|ing|age)?|(?:not|never)_expose[ds]?|without_exposing|"
    r"never_names|colleagues?|consent|leave_(?:flags?|reasons?)|"
    r"redact(?:s|ed|ion|ing)?|scrub(?:s|bed|bing)?|readme_empty|"
    r"migrat(?:e[ds]?|ing|ions?)|alembic|concurren(?:cy|t(?:ly)?)|parallel|deadlocks?|"
    r"atomic(?:ity|ally)?|serializ(?:able|ation)|lost_updates?|races?|locks?|locking|roles?|"
    r"verdicts?|gates?|gated|(?:un|re|auto)?approv(?:als?|e[ds]?|ers?|ing)|working_?policy|"
    r"(?:un)?trust(?:s|ed)?|(?:un)?quarantined?|known_failures|census|safety|mandatory|duty_runs?|"
    r"unsafe|restrict(?:ed|ions?)|rests?|consecutive|streaks?|supervis(?:ion|ors?|ed)|team_leads?|"
    r"(?:min(?:imum)?|maximum|required)_cover(?:age)?|max(?:imum)?_participants|(?:duty|hours|overtime)_caps?|"
    r"double_book(?:ed|ings?)|hard_(?:rules?|constraints?)|infeasible|"
    r"(?:not|never|cannot)_(?:be_)?relax\w*|without_weakening|strictest|cannot_override|keeps_\w+_hard|"
    r"cp_sat_generation|golden_scenarios?|deny_?lists?|pii|"
    r"clinical_rules?|selfapproval|hosted_ci|layer_parity|layer_segregation|merge_queue|"
    r"queue_reuse|session_hardening|passwords?|oidc|"
    r"test_(?:policy_(?:importer_)?v\d+|postgres_markers|stop_loss|timing_guard)\.py"
    r")(?:[_.:/]|$)",
    re.IGNORECASE,
)


_DENIAL = {"401", "403", "Forbidden", "FORBIDDEN", "PermissionError", "ALWAYS_MANDATORY_KINDS", "SAFETY_RULE"}
_PREFIXES = ("SAFETY_", "other_org", "other_dept", "other_department", "second_org", "second_dept", "second_department")
_TENANT_WORDS = ("foreign", "outsider")
_TENANT = re.compile(r"(?:^|[\W_])(?:" + "|".join(_TENANT_WORDS) + r")(?:[\W_]|$)")
_TENANT_TYPES = {"Department", "Organisation"}
_TRAVERSAL = "../../"
_HINTS = tuple(word.encode() for word in (*_DENIAL, *_PREFIXES, *_TENANT_WORDS, *_TENANT_TYPES, _TRAVERSAL))


def _source_path(root, file):
    path = (root / file).resolve(strict=True)
    if not path.is_relative_to(root):
        raise ValueError("test file outside source tree")
    return path


def _protected_body(fn, lines):
    # Include parametrized expected statuses and calls to helpers that check
    # them. A bare 404 can also mean an ordinary missing resource.
    start = fn.decorator_list[0].lineno if fn.decorator_list else fn.lineno
    source = b"\n".join(lines[start - 1:fn.end_lineno])
    if not any(hint in source for hint in _HINTS):
        return False
    constructed = set()
    for part in ast.walk(fn):
        if isinstance(part, ast.Call):
            name = getattr(part.func, "id", None) or getattr(part.func, "attr", None)
            if name in _TENANT_TYPES:
                if name in constructed:
                    return True
                constructed.add(name)
            continue
        if isinstance(part, ast.Constant):
            value = part.value
            if value in (401, 403):
                return True
        elif isinstance(part, ast.Name):
            value = part.id
        elif isinstance(part, ast.Attribute):
            value = part.attr
        elif isinstance(part, (ast.keyword, ast.arg)):
            value = part.arg
        else:
            continue
        if isinstance(value, str) and (value in _DENIAL or value.startswith(_PREFIXES)
                                      or _TENANT.search(value) or _TRAVERSAL in value):
            return True
    return False


_BODY_CACHE = OrderedDict()


def _body_names(file, source):
    # Keep edits visible between shadow and verification without retaining source bytes.
    key = (file, hashlib.sha256(source).digest())
    if key in _BODY_CACHE:
        _BODY_CACHE.move_to_end(key)
        return _BODY_CACHE[key]
    names = _parse_body_names(file, source)
    _BODY_CACHE[key] = names
    if len(_BODY_CACHE) > 2048:
        _BODY_CACHE.popitem(last=False)
    return names


def _parse_body_names(file, source):
    # Ignore the common unused-import annotation when selecting files to parse.
    candidates = source.replace(b"F401", b"")
    if not any(hint in candidates for hint in _HINTS):
        return frozenset()
    lines = source.splitlines()

    def declarations(body, prefix):
        for stmt in body:
            if isinstance(stmt, ast.ClassDef):
                yield from declarations(stmt.body, prefix + stmt.name + "::")
            elif (isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
                  and stmt.name.startswith("test_") and _protected_body(stmt, lines)):
                yield prefix + stmt.name

    return frozenset(declarations(ast.parse(source, filename=file).body, file + "::"))


def protected_body_nodes(repo_root, files=None):
    """Index candidate declarations without executing any candidate code."""
    root = Path(repo_root).resolve(strict=True)
    if files is None:
        files = (path.relative_to(root).as_posix() for path in (root / "tests").rglob("test_*.py"))
    result = set()
    for file in files:
        result.update(_body_names(file, _source_path(root, file).read_bytes()))
    return result


def _collected_bodies(repo_root, files):
    if repo_root is None:
        # Standalone callers may supply synthetic IDs. Explicit roots (including
        # the CLI) always require every collected file to be readable.
        repo_root = Path(__file__).resolve().parents[1]
        files = {file for file in files if (repo_root / file).is_file()}
    return protected_body_nodes(repo_root, files)


def is_protected(node, *, extra_protected_files=(), repo_root=None):
    file = node.partition("::")[0]
    return (file in PROTECTED_TEST_FILES or file.startswith(PROTECTED_TEST_PREFIXES)
            or file in extra_protected_files
            or bool(_PROTECTED.search(_CAMEL.sub("_", node.partition("[")[0])))
            or repo_root is not None and node.partition("[")[0] in protected_body_nodes(repo_root, [file]))


def _reviewed(values, label):
    if (not isinstance(values, Collection) or isinstance(values, (str, bytes, Mapping))
            or not all(isinstance(value, str) for value in values)):
        raise ValueError(f"invalid {label}")
    result = frozenset(values)
    if len(result) != len(values):
        raise ValueError(f"duplicate {label}")
    return result


def _strings(values, label):
    if not isinstance(values, (list, tuple)) or not all(isinstance(s, str) for s in values):
        raise ValueError(f"{label} must be an array of strings")
    return values


def _collection(values):
    nodes = _strings(values, "collection")
    if not nodes or any(not _NODE.fullmatch(node) for node in nodes):
        raise ValueError("empty or invalid pytest collection")
    return sorted(nodes)


def verify_layer_parity(collected_ids, assignments, *, observed=None, enabled_layers=LAYERS,
                        extra_protected_files: Collection[str] = (), allowed_skips: Collection[str] = (),
                        repo_root=None):
    """Expand file defaults and exact-ID overrides. Return sorted buckets or raise.

    Each occurrence has one destination. Compare observations per bucket, so a
    swap cannot pass even when the combined multiset and all counts match.
    Pass the reviewed node strings from known-skips.json for confirmed skips.
    Each excuses at most one missing occurrence, never a protected ID.
    """
    nodes = _collection(collected_ids)
    enabled = _strings(enabled_layers, "enabled layers")
    if not enabled or len(set(enabled)) != len(enabled) or set(enabled).difference(LAYERS):
        raise ValueError("invalid enabled layers")
    buckets = {layer: [] for layer in enabled}
    files = {node.partition("::")[0] for node in nodes}
    extra = _reviewed(extra_protected_files, "extra protected file")
    if extra - files:
        raise ValueError("orphan extra protected file")
    skips = _reviewed(allowed_skips, "allowed skip")
    if any(not _NODE.fullmatch(node) for node in skips):
        raise ValueError("invalid allowed skip ID")
    if not isinstance(assignments, Mapping):
        raise ValueError("expected assignment mapping")
    if set(assignments).difference(files, nodes):
        raise ValueError("orphan assignment")
    if any(layer not in enabled for layer in assignments.values()):
        raise ValueError("invalid or disabled layer assignment")
    bodies = _collected_bodies(repo_root, files)
    for node in nodes:
        layer = assignments.get(node, assignments.get(node.partition("::")[0]))
        if layer is None:
            raise ValueError(f"unassigned ID in {node.partition('[')[0]}")
        if layer != REQUIRED_PROOF and node.partition("[")[0] in bodies:
            raise ValueError(f"protected ID requires {REQUIRED_PROOF}: {node.partition('[')[0]}")
        if layer not in REQUIRED_PR_LAYERS and is_protected(node, extra_protected_files=extra):
            raise ValueError(f"protected ID requires a PR layer: {node.partition('[')[0]}")
        buckets[layer].append(node)

    if observed is not None and (not isinstance(observed, Mapping) or set(observed) != set(enabled)):
        raise ValueError("observed layers differ from enabled layers")
    for layer, expected in buckets.items():
        if not expected:
            raise ValueError(f"unexpected zero IDs in {layer}")
        if observed is not None:
            actual = Counter(_strings(observed[layer], layer))
            planned = Counter(expected)
            missing, unexpected = planned - actual, actual - planned
            for node in skips.intersection(missing):
                if node.partition("[")[0] in bodies or is_protected(node, extra_protected_files=extra):
                    raise ValueError(f"protected ID cannot be skipped: {node.partition('[')[0]}")
                missing[node] -= 1
            if missing.total() or unexpected:
                raise ValueError(f"{layer} observation mismatch: {missing.total()} missing, "
                                 f"{unexpected.total()} extra")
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


def build_shadow_plan(collected_ids, *, markers=None, root=None, enabled_layers=LAYERS,
                      extra_protected_files: Collection[str] = (), repo_root=None):
    """Plan from pytest markers, or explicitly supply root for offline diagnostics.

    Match the functional census by excluding non-browser budget cases from
    file types, retaining PostgreSQL as integration and counting budget-only
    files separately. Every case still gets a destination.
    """
    nodes = _collection(collected_ids)
    if (markers is None) == (root is None):
        raise ValueError("provide collected markers or an offline source root")
    if markers is not None and (not isinstance(markers, Mapping) or set(markers) != set(nodes)):
        raise ValueError("marker inventory differs from collection")
    if root is not None:
        if repo_root is not None:
            raise ValueError("provide only one source root")
        repo_root = root = Path(root).resolve(strict=True)
    extra = _reviewed(extra_protected_files, "extra protected file")
    files = {node.partition("::")[0] for node in nodes}
    bodies = _collected_bodies(repo_root, files)
    source = defaultdict(set)
    predictions = {}
    assignments = {}
    pins = Counter()
    for node in nodes:
        file, _, name = node.partition("[")[0].partition("::")
        if markers is None:
            if file not in predictions:
                predictions[file] = _ast_markers(_source_path(root, file))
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
        body_proof = node.partition("[")[0] in bodies
        if body_proof or is_protected(node, extra_protected_files=extra):
            pins[layer] += 1
            if body_proof or layer != UNIT:
                layer = REQUIRED_PROOF
        assignments[node] = layer

    buckets = verify_layer_parity(nodes, assignments, enabled_layers=enabled_layers,
                                  extra_protected_files=extra, repo_root=repo_root)
    promoted = len(buckets.get(REQUIRED_PROOF, ()))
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
            "protected_total": pins.total(), "protected_already_unit": pins.total() - promoted,
            "protected_promoted_to_required_pr": promoted,
            "pinned_from": dict(pins),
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
    shadow.add_argument("--repo-root", type=Path)
    source = shadow.add_mutually_exclusive_group(required=True)
    source.add_argument("--markers", type=Path, help="resolved pytest collection markers")
    source.add_argument("--root", type=Path, help="offline AST diagnostic only")
    verify = commands.add_parser("verify")
    verify.add_argument("--repo-root", type=Path, default=Path.cwd())
    verify.add_argument("assignments", type=Path)
    verify.add_argument("observed", type=Path)
    args = parser.parse_args()
    try:
        nodes = _read(args.collection)
        if args.command == "shadow":
            marks = _read(args.markers) if args.markers else None
            if args.markers and marks is None:
                raise ValueError("missing marker inventory")
            repo_root = args.repo_root if args.root else args.repo_root or Path.cwd()
            report = build_shadow_plan(nodes, markers=marks, root=args.root, repo_root=repo_root)
        else:
            observed = _read(args.observed)
            if observed is None:
                raise ValueError("missing observations")
            buckets = verify_layer_parity(nodes, _read(args.assignments), observed=observed,
                                          repo_root=args.repo_root)
            report = {"parity": "PASS", "layers": {key: len(ids) for key, ids in buckets.items()}}
    except (ValueError, OSError, SyntaxError) as exc:
        print(json.dumps({"parity": "FAIL", "error": str(exc)}))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
