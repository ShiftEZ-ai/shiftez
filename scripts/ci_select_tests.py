"""Choose the tests a CI run needs and plan its shards. Standard library only, so planning needs no installation.

Push, merge group, nightly and manual runs always get every test file. A pull request gets the invariant tests, the deterministic
performance-counter guards whose subsystem changed, the test files it
changes, every test file that directly or transitively imports a changed tests/*.py module, the client tests that name
a changed client module, and then the browser and Python tests closest to its changed code until its workers are full.
When forced reverse importers exceed the ordinary pull-request time budget, a ready pull request auto-escalates to a
full run so its shards stay well below the 30-minute limit. A change to a web file that much of the client depends on
gets every browser test. The full-ci label, or a change to one of FULL_CI_PATHS, gives a pull request every test file,
except that a backend-only critical change (outside FULL_CI_EXTRA_PATHS, with populated test history and no frontend,
contract, workflow, script, infra or test-infra changes) keeps every Python test while narrowing browser tests to
browser invariants, directly changed browser tests, and statically or history-proven affected browser tests (falling
back to every browser test when history cannot prove them). A draft gets neither, and at most DRAFT_WORKERS shards,
until it is marked ready. main runs everything after merge.
"""
import argparse
import ast
from collections import Counter, defaultdict
from functools import cache
import hashlib
from html.parser import HTMLParser
import json
import math
import os
from pathlib import Path
import posixpath
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from scripts import ci_change_scope, ci_first_stage, ci_test_history  # noqa: E402 - needs the path above
from scripts.ci_review_gate import CRITICAL_PATHS, names_on  # noqa: E402 - needs the path above
from scripts.ci_shard_tests import (  # noqa: E402 - needs the path above
    MARKER_AUDIT_TEST, MATRIX_LIMIT, STARTUP_SECONDS, _make_postgres_audit_cache, durations, is_browser, matrix, plan_shards,
    source_needs_postgres,
)

CODE = ("apps", "packages", "scripts", "tests")
CONFTEST = "tests/conftest.py"
IMPORT = re.compile(r"^[ \t]*((?:from[ \t]+[.\w]+[ \t]+import[ \t]*(?:\([^)]*\)|(?:\\\n|[^\n])*))|import[ \t]+(?:\\\n|[^\n])+)", re.M)
POSTGRES = re.compile(r"\bpg\b|postgres|\bscore_check_enabled\b", re.I)  # The last fixture adds a PostgreSQL case.
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:-[A-Za-z0-9_]+)*")  # Identifiers, CSS classes and words of labels.
CODE_FILES = (".py", ".ts", ".css", ".html")
PRODUCT = ("apps/", "packages/", "migrations/")
WEB = "apps/web/"
WEB_WORKERS = 32  # Default of CI_PR_WEB_MAX_WORKERS.
WEB_SOURCE, WEB_PUBLIC = f"{WEB}src/", f"{WEB}public/"
WEB_APP = f"{WEB_SOURCE}app.ts"  # The page's script opens it with an import().
# A changed web file that at least this share of the client depends on runs every browser test, on up to this many
# workers. Defaults of CI_PR_WEB_BLAST_THRESHOLD and CI_PR_FULL_WEB_WORKERS.
WEB_BLAST_THRESHOLD, FULL_WEB_WORKERS = 0.25, 60
# A static import or re-export of a client module, types included. The sources can hold several on one line.
WEB_IMPORT = re.compile(r"(?:^|;)[ \t]*(?:import|export)\b(?:[^'\"`;=()]*?\bfrom)?\s*(['\"])(\.[^'\"\n]*)\.js\1", re.M)
# A client test runs the compiled modules in Node, outside Python's own file reads, so only its text says which it uses.
CLIENT_TEST = "test_client_"
MODULE_NAME = re.compile(r"([\w-]*\w)\.[jt]s\b")
COMPUTED_NAME, QUOTED_NAME = re.compile(r"\}\.[jt]s\b"), re.compile(r"[\"'](\w+)[\"']")  # f"{name}.js" for name in ("api", "dom")
# The closest browser and Python tests always get these shares. The required tests of a large change can use the whole
# budget, and such a change needs its closest tests most. CI_PR_BROWSER_FLOOR replaces the first.
BROWSER_FLOOR, DIRECT_SHARE = 1 / 16, 1 / 4
# These read the built client or run Node outside Python's own file reads, which the history cannot see, so a
# recorded run never clears them.
WEB_REQUIRED = re.compile(r"client_modules|compiled_client|web_assets|build_web|preload_web|node_modules|apps/web"
                          r"|[\"']apps[\"']\s*[/,]\s*[\"']web|generated\.[jt]s|playwright"
                          r"|[\"'](?:node|npm|npx|dist)[\"']|which\([\"']node|\bnode -", re.I)
# Without a recorded run, anything that starts the app might serve the built client.
WEB_POSSIBLE_AST_NAMES = frozenset({
    "h", "pg", "harness", "postgres_harness", "sqlite_harness", "scale_harness",
    "TestClient", "create_app", "client", "getfixturevalue", "live_server", "cp_server",
})
WEB_POSSIBLE = re.compile(
    r"\b(?:" + "|".join(re.escape(name) for name in sorted(WEB_POSSIBLE_AST_NAMES)) + r")\b|harness",
    re.I,
)
# On PRs where the marker audit narrows to changed files (plan["changed"] set), test_postgres_markers.py runs in ~1.5s
# rather than main's ~234s full-tree scan. Keep the full duration whenever audit-escalating files change.
MARKER_AUDIT_PR_SECONDS = 5.0
MARKER_AUDIT_FULL_CONFIG_NAMES = frozenset({
    "conftest.py", "pyproject.toml", "pytest.ini", ".pytest.ini", "setup.cfg", "tox.ini",
})
# Lightweight, non-PostgreSQL guards for fast-path PR tiers (docs_only / tests_only).
DOC_DEFAULT_GUARDS = ("tests/test_legacy_prefix_guard.py",)
DOC_TESTS = {
    "DESIGN.md": ("tests/test_web_design.py", "tests/test_touch_target_caret.py"),
    "AGENTS.md": ("tests/test_web_design.py",),
    "DELIVERY.md": ("tests/test_ci_lkgr_revert.py", "tests/test_ci_tailscale_oidc.py", "tests/test_deploy_digest.py"),
    ".github/pull_request_template.md": ("tests/test_ci_review_gate.py",),
}
TESTS_ONLY_LIGHTWEIGHT_GUARDS = (
    MARKER_AUDIT_TEST,
    "tests/test_ci_guard_lists.py",
    "tests/test_legacy_prefix_guard.py",
    "tests/test_no_control_characters.py",
)
FULL_RUNS = ("merge_group", "push", "schedule", "workflow_dispatch")
# A pull request that changes one of these runs every test file, as with the full-ci label: the paths that need a
# review, and the parts of the worker, the data model, the job queue and the rules whose faults show far from the change.
# A name ending in "/" covers the whole directory. tests/test_ci_guard_lists.py checks that every path exists.
FULL_CI_EXTRA_PATHS = (
    "apps/worker/",
    "tests/conftest.py",
    "tests/unit_seed.py",
    "tests/test_browser.py",
    "tests/browser_seed.py",
    "apps/api/snapshots.py",
    "apps/api/services/availability.py",
    "apps/api/services/bulk_rule_lines.py",
    "apps/api/services/job_recovery.py",
    "apps/api/services/job_slots.py",
    "apps/api/services/jobs.py",
    "apps/api/services/rule_catalogue.py",
    "apps/api/services/rule_catalogue_v2.py",
    "apps/api/services/rule_effects.py",
    "apps/api/services/rule_family.py",
    "apps/api/services/rule_masks.py",
    "apps/api/services/rule_numbers.py",
)
FULL_CI_PATHS = CRITICAL_PATHS + FULL_CI_EXTRA_PATHS
# Backend-only critical changes outside FULL_CI_EXTRA_PATHS may narrow browser tests when history proves affected
# browser tests and no non-backend path is touched. API modules that serve or read web assets always keep full browser.
BACKEND_ONLY_SOURCE_PREFIXES = ("packages/domain/", "apps/api/", "migrations/")
BACKEND_WEB_ASSET_PATHS = (
    "apps/api/main.py",
    "apps/api/read_io.py",
    "apps/api/services/branding.py",
    "apps/api/services/pwa.py",
)
# The verifier starts a separate worker process, so Python import tracing cannot record its backend use.
ALWAYS_BROWSER_INVARIANTS = frozenset({"tests/test_browser_verify_journeys.py"})
# Defaults of CI_MAIN_MAX_WORKERS and CI_MAIN_TARGET_SHARD_SECONDS, which size every run of the whole suite. The work in it
# decides the number of shards, never the number of runners: more shards than this cost all waiting runs more than they
# save one, whatever the limit on concurrent jobs is. The time also keeps a slow runner's shard within its 24 minutes.
FULL_WORKERS, FULL_TARGET_SECONDS = MATRIX_LIMIT, 600.0
# The same for any other pull request: CI_PR_MAX_WORKERS and CI_PR_TARGET_SHARD_SECONDS.
PR_WORKERS, PR_TARGET_SECONDS = 16, 60.0
# Runner minutes of the first stage of a full pull request run, start-up included: CI_PR_FIRST_STAGE_MINUTES. 0 means none.
FIRST_STAGE_MINUTES = 0
DRAFT_WORKERS = 16  # The most shards of a draft pull request, whatever it changes. Lower limits still apply.
MIN_TARGET_SECONDS = 1  # Far less, such as 1e-320, would ask for endless shards.
MAX_TARGET_SECONDS = 20 * 60  # A longer shard could reach its 30-minute job limit.
# Until main has recorded which tests use which files, changes in these areas also run these tests' unit layer.
COLD_AREAS = {
    "packages/domain/": ("quotas", "condition_cases", "rule_lines", "rule_groups", "weighted_score", "weekend_rules",
                         "weekly_rounds", "whereabouts"),
    "packages/contracts/": ("contracts_generation_stop", "bulk_contracts", "rule_catalogue_contracts",
                            "rule_catalogue_v2_contracts", "collection_condition_contracts",
                            "condition_operand_contracts", "environment_contracts", "quota_line_contract"),
    "apps/api/": ("api_startup", "api_lifecycle", "api_drain", "access_bootstrap", "account_onboarding",
                  "client_routes", "review_routes", "about"),
    "apps/worker/": ("worker_heartbeat", "worker_restart_recovery", "worker_first_progress", "worker_outbox",
                     "worker_job_claims", "worker_check_finish", "worker_claim_deferral", "worker_email_fairness"),
    "apps/web/": ("build_web", "compiled_client", "web_import_cycles", "web_permissions_ssot", "web_collection_ssot",
                  "web_controls_guard", "web_css_tokens", "web_page_build_guard", "web_copy"),
    "migrations/": ("migration_sql_safety", "audit_migration_detection", "backend_wave2_migrations",
                    "bulk_dev_migration_upgrade"),
}
# Deterministic, fast (<10s wall on 4 cores) performance-counter tests promoted into blocking PR CI whenever their
# guarded subsystem changes: SQL query-count / N+1 / payload-byte caps, web cold-bundle isolation & work bounds, and
# memory / listener-leak / O(1) DOM-patch ceilings. Wall-clock and CPU-seconds benchmarks remain strictly excluded by
# ci_shard_tests.MARKS ("not (browser or cpu_budget or wall_benchmark)").
# tests/test_ci_guard_lists.py checks that every file and prefix exists, stays non-browser, and has core counter tests.
PERF_COUNTER_GUARDS = {
    # SQL query-count / N+1 / read-bound / payload-byte caps
    "tests/test_read_latency_guards.py": ("apps/api/", "packages/domain/"),
    "tests/test_bulk_parent_counts.py": ("apps/api/services/bulk", "apps/api/main.py", "apps/api/db.py"),
    "tests/test_planning_revalidation_queries.py": ("apps/api/services/planning.py", "apps/api/snapshots.py", "apps/api/db.py"),
    "tests/test_performance_quick_wins.py": ("apps/api/snapshots.py", "apps/api/services/workspace_reads.py", "apps/api/main.py"),
    "tests/test_be_wave4_hotpaths.py": ("apps/api/",),
    "tests/test_draft_open_reads_304_bounds.py": (
        "apps/api/main.py",
        "apps/api/read_io.py",
        "apps/api/auth.py",
        "apps/api/snapshots.py",
        "apps/api/services/workspace_detail.py",
        "apps/api/services/workspace_reads.py",
        "apps/api/services/schedule.py",
    ),
    "tests/test_perf_audit_fairness_catalogue_leave_sql.py": (
        "apps/api/services/audit_log.py",
        "apps/api/services/fairness.py",
        "apps/api/services/person_fairness.py",
        "apps/api/services/catalogue.py",
        "apps/api/services/contacts.py",
        "apps/api/services/people.py",
        "apps/api/services/policies.py",
        "apps/api/services/tags.py",
        "apps/api/services/settings_history.py",
        "apps/api/services/leave_balances.py",
        "apps/api/services/leave_types.py",
    ),
    "tests/test_exports_inbox_notifications_sql_speed.py": (
        "apps/api/services/schedule_export.py",
        "apps/api/services/announcements.py",
        "apps/api/services/notifications.py",
        "apps/api/services/notification_audience.py",
        "apps/api/services/audiences.py",
        "packages/domain/schedule_export.py",
    ),
    "tests/test_audit_bounded_readers.py": ("apps/api/services/audit_log.py", "apps/api/main.py"),
    "tests/test_read_projection_cache.py": ("apps/api/services/read_projections.py", "apps/api/db.py", "apps/api/snapshots.py"),
    "tests/test_rule_reads_bounded.py": (
        "packages/domain/rule_lines.py",
        "packages/domain/rule_map.py",
        "packages/domain/conditions.py",
        "apps/api/services/rule_catalogue.py",
        "apps/api/services/policies.py",
    ),
    "tests/test_worker_idle_polls.py": ("apps/worker/", "apps/api/services/jobs.py", "apps/api/services/job_slots.py"),
    "tests/test_be_wave4_worker_performance.py": ("apps/worker/", "apps/api/services/schedule.py"),
    "tests/test_perf_worker_write_audit.py": (
        "apps/worker/",
        "apps/api/services/notifications.py",
        "apps/api/services/announcements.py",
        "apps/api/services/events.py",
    ),
    # Deterministic memory-lifetime / WeakRef retainer release ceilings
    "tests/test_memory_lifetime.py": ("apps/api/", "apps/worker/", "apps/process_memory.py", "packages/domain/"),
    # Web cold-bundle isolation, asset/work bounds, listener-leak & O(1) DOM-patch ceilings
    # (SCRIPT_BUDGET_BYTES / STYLE_BUDGET_BYTES in test_web_ssot_guards.py and startup bundle
    # file count / compression in test_web_preloads.py are already pytest.mark.invariant.)
    "tests/test_client_cold_render_perf.py": ("apps/web/",),
    "tests/test_client_schedule_patch.py": ("apps/web/",),
    "tests/test_client_drawings_let_go.py": ("apps/web/",),
    "tests/test_client_observe_size.py": ("apps/web/",),
    "tests/test_client_event_stream_unwatch.py": ("apps/web/",),
    "tests/test_client_planner_bounds_and_coverage_index.py": ("apps/web/",),
    "tests/test_client_rules_workbench_perf.py": ("apps/web/",),
}

# Short guards that broke main because the run of the pull request left them out, with the paths they check; "" is any path.
# They run on top of the time budget and are not ranked, so they never push out another test. Keep them short.
EXTRA_GUARDS = {
    "tests/test_ci_guard_lists.py": ("",),
    "tests/test_css_has_selector_guard.py": (WEB_PUBLIC,),
    "tests/test_web_has_selectors.py": (WEB_PUBLIC,),
    # Pure AST/text source-scanning guards with no import edges to every scanned module.
    "tests/test_unavailable_outcome_contract.py": ("apps/api/", "packages/contracts/"),
    "tests/test_snapshot_input_writers.py": ("apps/api/", "apps/worker/", "packages/"),
    "tests/test_web_copy.py": (WEB_SOURCE,),
    # Runs the generator in a subprocess, so no recorded use connects it to a route or a schema.
    "tests/v2/test_gate_0c_prep.py": ("apps/api/", "packages/contracts/", "apps/web-v2/", "scripts/generate_web_v2_contracts.py"),
}


@cache
def imported_names(statement):
    try:
        nodes = ast.parse(statement.strip()).body
    except SyntaxError:
        return ()  # Prose or code inside a string.
    found = []
    for node in nodes:
        if isinstance(node, ast.Import):
            found += [(0, alias.name, "") for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            found += [(node.level, node.module or "", alias.name) for alias in node.names]
    return tuple(found)


@cache
def invariant_guards(source):
    """None without the marker, () when it always applies in full, otherwise the path prefixes it guards."""
    if "mark.invariant" not in source:
        return None
    result = None
    calls = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("mark.invariant"):
            calls.add(id(node.func))
            try:
                guards = next(ast.literal_eval(word.value) for word in node.keywords if word.arg == "guards")
                guards = tuple(guards) if isinstance(guards, (list, tuple)) else ()
            except (StopIteration, ValueError):
                guards = ()
            result = guards if result is None else result + guards if result and guards else ()
        elif isinstance(node, ast.Attribute) and ast.unparse(node).endswith("mark.invariant") and id(node) not in calls:
            result = ()
    return result


def changes_web(paths):
    return any(path.startswith(WEB) for path in paths)


class PageAssets(HTMLParser):
    """The /assets/ files that an HTML page itself links as stylesheets or runs as scripts."""

    def __init__(self, html):
        super().__init__()
        self.styles, self.modules, self.scripts = set(), set(), set()
        self.feed(html)

    def handle_starttag(self, tag, attributes):
        found = {name: value or "" for name, value in attributes}
        if tag == "link" and "stylesheet" in found.get("rel", "").lower().split():
            self.styles.add(found.get("href", ""))
        elif tag == "script":
            (self.modules if found.get("type", "").lower() == "module" else self.scripts).add(found.get("src", ""))


def web_structure(root):
    """The files every page starts with, and the direct importers of each client module.

    Recorded use cannot tell modules apart: the page preloads nearly all of them, and the build inlines the others.
    Import cycles join most of the client, so only direct importers say how shared a module is."""
    modules = {path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
               for path in sorted((root / WEB_SOURCE).rglob("*.ts"))}
    imports = {path: {posixpath.normpath(posixpath.join(posixpath.dirname(path), target)) + ".ts"
                      for _, target in WEB_IMPORT.findall(text)} - {path} for path, text in modules.items()}
    importers = {path: set() for path in modules}
    for path, targets in imports.items():
        for target in targets & modules.keys():
            importers[target].add(path)

    def source(url):
        return f"{WEB_SOURCE}{url.removeprefix('/assets/').removesuffix('.js')}.ts"

    shell = {WEB_APP} & modules.keys()
    for page in sorted((root / WEB_PUBLIC).glob("*.html")):
        assets = PageAssets(page.read_text(encoding="utf-8"))
        boot = {source(url) for url in assets.scripts}
        shell |= {page.relative_to(root).as_posix(), *boot, *map(source, assets.modules),
                  *(WEB_PUBLIC + url.removeprefix("/") for url in assets.styles)}
        # The page's plain scripts run before the app, and the build inlines what they import.
        shell.update(*(imports.get(path, ()) for path in boot))
    return shell, importers


def web_reach(changed, repository, history, root):
    """The share of the client, from 0 to 1, that depends on each changed web file."""
    paths = [path for path in changed if path.startswith(WEB) and (root / path).is_file()]
    if not paths:
        return {}
    shell, importers = web_structure(root)
    browser = {path for path in repository.tests if is_browser(path)}
    recorded = browser.intersection(set().union(*history["sources"].values()))

    def reach(path):
        if path in shell:
            return 1.0
        if path in importers:
            return len(importers[path]) / len(importers)
        if path.startswith(WEB_PUBLIC) and recorded:  # Not preloaded, so its recorded use does mean something.
            return len(recorded.intersection(history["sources"].get(path, ()))) / len(recorded)
        return 0.0

    return {path: reach(path) for path in paths}


def web_blast_radius(changed, repository, history, threshold, root=None):
    """The changed web files, with their reach, that so much of the client depends on that every browser test runs."""
    found = web_reach(changed, repository, history, root or ROOT)
    return [(path, reach) for path, reach in found.items() if reach > 0 and reach >= threshold]


def words(text):
    return frozenset(word for word in WORD.findall(text) if len(word) > 3)


def _is_web_possible_name(name):
    return name in WEB_POSSIBLE_AST_NAMES or "harness" in name.lower()


@cache
def source_might_need_web(source):
    """AST-based check for app/harness fixtures or constructors, ignoring strings/comments (fails closed on SyntaxError)."""
    if not WEB_POSSIBLE.search(source):
        return False
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return True
    for node in ast.walk(tree):
        if isinstance(node, ast.arg) and _is_web_possible_name(node.arg):
            return True
        if isinstance(node, ast.Name) and _is_web_possible_name(node.id):
            return True
        if isinstance(node, ast.Attribute) and _is_web_possible_name(node.attr):
            return True
    return False


def _assign_target_names(node):
    if isinstance(node, ast.Name):
        return (node.id,)
    if isinstance(node, (ast.Tuple, ast.List)):
        names = []
        for elt in node.elts:
            sub = _assign_target_names(elt)
            if sub is None:
                return None
            names.extend(sub)
        return tuple(names)
    return None


def _parse_top_level_symbols(source):
    """Split a Python module body into named bindings, their AST nodes, and non-binding module-level statements."""
    tree = ast.parse(source)
    defs, def_nodes, other_dumps, other_refs = {}, {}, [], set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defs.setdefault(node.name, []).append(ast.dump(node))
            def_nodes.setdefault(node.name, []).append(node)
        elif isinstance(node, ast.Assign):
            names, ok = [], True
            for target in node.targets:
                target_names = _assign_target_names(target)
                if not target_names:
                    ok = False
                    break
                names.extend(target_names)
            if ok and names:
                dumped = ast.dump(node)
                for name in names:
                    defs.setdefault(name, []).append(dumped)
                    def_nodes.setdefault(name, []).append(node)
            else:
                other_dumps.append(ast.dump(node))
                other_refs.update(sub.id for sub in ast.walk(node) if isinstance(sub, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            defs.setdefault(node.target.id, []).append(ast.dump(node))
            def_nodes.setdefault(node.target.id, []).append(node)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".", 1)[0]
                defs.setdefault(local, []).append(f"import:{alias.name}:{alias.asname}")
                def_nodes.setdefault(local, []).append(node)
        elif isinstance(node, ast.ImportFrom):
            if any(alias.name == "*" for alias in node.names):
                other_dumps.append(ast.dump(node))
            else:
                for alias in node.names:
                    local = alias.asname or alias.name
                    defs.setdefault(local, []).append(
                        f"from:{node.level}:{node.module}:{alias.name}:{alias.asname}",
                    )
                    def_nodes.setdefault(local, []).append(node)
        else:
            other_dumps.append(ast.dump(node))
            other_refs.update(sub.id for sub in ast.walk(node) if isinstance(sub, ast.Name))
    return tree, defs, def_nodes, other_dumps, other_refs


def _intra_module_ref_graph(def_nodes_maps):
    """Reverse intra-module reference map: symbol -> top-level definitions that reference it."""
    all_names = set()
    for node_map in def_nodes_maps:
        all_names.update(node_map.keys())
    ref_by = defaultdict(set)
    for node_map in def_nodes_maps:
        for sym, nodes in node_map.items():
            for node in nodes:
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Name):
                        if sub.id == "globals":
                            for any_sym in all_names:
                                ref_by[any_sym].add(sym)
                        else:
                            ref_by[sub.id].add(sym)
                    elif isinstance(sub, ast.arg):
                        ref_by[sub.arg].add(sym)
    return ref_by


def _expand_symbol_closure(seeds, ref_by):
    affected = set(seeds)
    pending = list(seeds)
    while pending:
        current = pending.pop()
        for user in ref_by.get(current, ()):
            if user not in affected:
                affected.add(user)
                pending.append(user)
    return frozenset(affected)


def diff_changed_symbols(old_source, new_source):
    """Return top-level symbols affected between old_source and new_source, or None to fail closed.

    Fails closed (returns None) on missing/new/deleted files, SyntaxError, star imports, any change to
    module-level non-definition statements, or when any affected symbol is referenced by a module-level
    non-definition statement. Expands changed symbols across intra-module references so editing a constant
    or helper referenced by an exported function marks the exported function affected too.
    """
    if old_source is None or new_source is None:
        return None
    try:
        _, old_defs, old_nodes, old_other, old_other_refs = _parse_top_level_symbols(old_source)
        _, new_defs, new_nodes, new_other, new_other_refs = _parse_top_level_symbols(new_source)
    except (SyntaxError, ValueError):
        return None
    if old_other != new_other:
        return None
    directly_changed = {
        name for name in (old_defs.keys() | new_defs.keys())
        if old_defs.get(name) != new_defs.get(name)
    }
    if not directly_changed:
        return frozenset()
    ref_by = _intra_module_ref_graph((old_nodes, new_nodes))
    affected = _expand_symbol_closure(directly_changed, ref_by)
    if affected & (old_other_refs | new_other_refs):
        return None
    return affected


def _normalize_changed_symbols(changed_symbols):
    if changed_symbols is None:
        return None
    normalized = {}
    for path, symbols in changed_symbols.items():
        key = ci_change_scope.normalize_repo_path(path)
        if key in normalized:
            prev = normalized[key]
            normalized[key] = (
                None if (prev is None or symbols is None) else (frozenset(prev) | frozenset(symbols))
            )
        else:
            normalized[key] = symbols
    return normalized


def base_file_text(base, path, root=None):
    """Read a file's contents at commit ``base``, returning None on any error (caller fails closed)."""
    if not base or not path:
        return None
    proc = subprocess.run(
        ["git", "show", f"{base}:{path}"],
        cwd=root or ROOT,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    return proc.stdout if proc.returncode == 0 else None


def changed_test_symbols(base, changed, repository, root=None):
    """Map each changed ``tests/*.py`` path to its affected top-level symbols (or None to fail closed).

    Returns ``None`` (full unfiltered reverse-importer fallback) when ``base`` is missing or is not a valid commit.
    """
    if not base:
        return None
    verify = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"],
        cwd=root or ROOT,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if verify.returncode != 0:
        return None
    result = {}
    for path in changed:
        if not (path.startswith("tests/") and path.endswith(".py")):
            continue
        if Path(path).name == "conftest.py" or path not in repository.text:
            result[path] = None
            continue
        result[path] = diff_changed_symbols(base_file_text(base, path, root=root), repository.text[path])
    return result


def pr_planning_history(history, changed):
    """Return a non-mutated planning history with PR-scoped cost for test_postgres_markers.py when applicable."""
    if not changed:
        return history
    if any(
        path == MARKER_AUDIT_TEST
        or path.startswith("requirements/")
        or Path(path).name in MARKER_AUDIT_FULL_CONFIG_NAMES
        for path in changed
    ):
        return history
    files = history.get("files") or {}
    record = files.get(MARKER_AUDIT_TEST)
    if not record or record.get("seconds", 0) <= MARKER_AUDIT_PR_SECONDS:
        return history
    adjusted = {
        **record,
        "seconds": min(record["seconds"], MARKER_AUDIT_PR_SECONDS),
        "items": {},
        "cases": {},
    }
    return {**history, "files": {**files, MARKER_AUDIT_TEST: adjusted}}


class Repository:
    """The Python import graph of the checkout, read once."""

    def __init__(self, root=ROOT, removed=()):
        self.text = {path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
                     for top in CODE for path in sorted((root / top).rglob("*.py")) if "node_modules" not in path.parts}
        self.tests = [path for path in self.text if path.startswith("tests/") and Path(path).name.startswith("test_")]
        self.modules = {self.module(path): path for path in [*removed, *self.text]}
        self.web_modules = {path.stem for path in (root / WEB_SOURCE).rglob("*.ts")}
        self.imports = {path: self.resolve(path) for path in self.text}
        self.importers = defaultdict(set)
        self._symbol_cache = {}
        for path, targets in self.imports.items():
            for target in targets:
                self.importers[target].add(path)

    @staticmethod
    def module(path):
        return path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")

    def resolve(self, path):
        package = path.split("/")[:-1]
        targets = set()
        for statement in IMPORT.findall(self.text[path]):
            for level, module, name in imported_names(statement):
                base = ".".join([*package[:len(package) - level + 1], *filter(None, [module])]) if level else module
                for candidate in (f"{base}.{name}" if name else base, base):
                    if candidate in self.modules:
                        targets.add(self.modules[candidate])
                        break
        return targets - {path}

    def distances(self, changed):
        """How many imports away each file is from the nearest changed one."""
        found, frontier = dict.fromkeys(changed, 0), list(changed)
        while frontier:
            step = []
            for path in frontier:
                for importer in sorted(self.importers[path]):
                    # Every test loads conftest, so passing through it would say nothing about a test.
                    if importer not in found and importer != CONFTEST:
                        found[importer] = found[path] + 1
                        step.append(importer)
            frontier = step
        return found

    def _symbol_info(self, path):
        """Cached AST symbol graph and resolved test-import edges for one file, or None on SyntaxError."""
        if path in self._symbol_cache:
            return self._symbol_cache[path]
        source = self.text.get(path)
        if source is None:
            self._symbol_cache[path] = None
            return None
        try:
            tree, _, def_nodes, _, other_refs = _parse_top_level_symbols(source)
        except (SyntaxError, ValueError):
            self._symbol_cache[path] = None
            return None
        ref_by = _intra_module_ref_graph((def_nodes,))
        package = path.split("/")[:-1]
        edges = defaultdict(list)

        def record_import(stmt, scope):
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    target = self.modules.get(alias.name)
                    if target and target != path:
                        edges[target].append((None, alias.asname or alias.name.split(".", 1)[0], scope))
            elif isinstance(stmt, ast.ImportFrom):
                base = (
                    ".".join([*package[:len(package) - stmt.level + 1], *filter(None, [stmt.module or ""])])
                    if stmt.level else (stmt.module or "")
                )
                for alias in stmt.names:
                    if alias.name == "*":
                        target = self.modules.get(base)
                        if target and target != path:
                            edges[target].append((None, None, scope))
                        continue
                    sub_candidate = f"{base}.{alias.name}" if base else alias.name
                    if sub_candidate in self.modules and self.modules[sub_candidate] != path:
                        # Importing a submodule object (e.g. ``from tests import test_foo``) fails closed.
                        edges[self.modules[sub_candidate]].append((None, alias.asname or alias.name, scope))
                    elif base in self.modules and self.modules[base] != path:
                        edges[self.modules[base]].append((alias.name, alias.asname or alias.name, scope))

        for top in tree.body:
            scope = top.name if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else None
            for node in ast.walk(top):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    record_import(node, scope)
        info = {
            "ref_by": ref_by,
            "other_refs": frozenset(other_refs),
            "edges": {target: tuple(items) for target, items in edges.items()},
        }
        self._symbol_cache[path] = info
        return info

    def _conftest_subtree_tests(self, path):
        prefix = "" if path == CONFTEST else f"{Path(path).parent.as_posix()}/"
        return [test for test in self.tests if not prefix or test.startswith(prefix)]

    def test_importers(self, changed, changed_symbols=None):
        """Every test file in tests/ affected via imports of a changed tests/*.py module.

        When ``changed_symbols`` maps a changed path to a frozenset of affected top-level symbol names, only importers
        referencing those symbols (or importing the whole module / using ``*``) are traversed, propagating through
        intra-module references. Any missing diff, new/deleted file, syntax error, module-level edit, wildcard/module
        import, or ``conftest.py`` edit fails closed.
        """
        normalized_changed = [ci_change_scope.normalize_repo_path(path) for path in changed]
        seeds = list(dict.fromkeys(
            path for path in normalized_changed if path.startswith("tests/") and path.endswith(".py")
        ))
        if not seeds:
            return set()
        seed_set = set(seeds)
        matched = set()
        if changed_symbols is None:
            # No symbol diff supplied: fail closed with full transitive reverse-importer traversal.
            seen, pending = set(), []
            for seed in seeds:
                if Path(seed).name == "conftest.py":
                    matched.update(self._conftest_subtree_tests(seed))
                    if seed != CONFTEST and seed not in seen:
                        seen.add(seed)
                        pending.append(seed)
                elif seed not in seen:
                    seen.add(seed)
                    pending.append(seed)
            while pending:
                for importer in self.importers[pending.pop()]:
                    if importer.startswith("tests/") and importer != CONFTEST and importer not in seen:
                        seen.add(importer)
                        pending.append(importer)
                        if Path(importer).name == "conftest.py":
                            matched.update(self._conftest_subtree_tests(importer))
            return ((seen | matched) - seed_set) & set(self.tests)

        normalized_symbols = _normalize_changed_symbols(changed_symbols)
        affected = {}
        pending = []

        for seed in seeds:
            if Path(seed).name == "conftest.py":
                # Any conftest.py edit affects every test under its directory (fail closed) and, for nested
                # conftest.py modules, also propagates to explicit external importers.
                matched.update(self._conftest_subtree_tests(seed))
                if seed != CONFTEST and affected.get(seed, ()) is not None:
                    affected[seed] = None
                    pending.append(seed)
                continue
            symbols = None if seed not in normalized_symbols else normalized_symbols[seed]
            affected[seed] = None if symbols is None else set(symbols)
            if affected[seed] is None or affected[seed]:
                pending.append(seed)

        while pending:
            source_path = pending.pop()
            source_syms = affected[source_path]
            if source_syms is not None and not source_syms:
                continue
            for importer in self.importers[source_path]:
                if not importer.startswith("tests/") or importer == CONFTEST:
                    continue
                info = self._symbol_info(importer)
                if info is None:
                    matched.add(importer)
                    if Path(importer).name == "conftest.py":
                        matched.update(self._conftest_subtree_tests(importer))
                    if affected.get(importer, ()) is not None:
                        affected[importer] = None
                        pending.append(importer)
                    continue
                edges = info["edges"].get(source_path, ())
                if not edges:
                    continue
                fail_closed = False
                local_seeds = set()
                edge_hit = False
                for imported_name, local_name, scope in edges:
                    if imported_name is None:
                        edge_hit = True
                        if scope is None:
                            fail_closed = True
                        else:
                            local_seeds.add(scope)
                    elif source_syms is None or imported_name in source_syms:
                        edge_hit = True
                        if scope is not None:
                            local_seeds.add(scope)
                        elif local_name in info["other_refs"]:
                            fail_closed = True
                        elif local_name:
                            local_seeds.add(local_name)
                if not edge_hit:
                    continue
                matched.add(importer)
                if Path(importer).name == "conftest.py":
                    matched.update(self._conftest_subtree_tests(importer))
                if not fail_closed:
                    expanded = _expand_symbol_closure(local_seeds, info["ref_by"])
                    if expanded & info["other_refs"]:
                        fail_closed = True
                prev = affected.get(importer, ())
                if fail_closed:
                    if prev is not None:
                        affected[importer] = None
                        pending.append(importer)
                elif prev is not None:
                    merged = set(prev) | expanded
                    if prev == () or len(merged) > len(prev):
                        affected[importer] = merged
                        pending.append(importer)

        return (matched - seed_set) & set(self.tests)

    @cache
    def helpers(self, path):
        """The test modules a test file is built from, itself included."""
        seen, pending = {path}, [path]
        while pending:
            for target in self.imports[pending.pop()]:
                if target.startswith("tests/") and target != CONFTEST and target not in seen:
                    seen.add(target)
                    pending.append(target)
        return frozenset(seen)

    @cache
    def matches(self, pattern, path):
        return bool(pattern.search(self.text[path]))

    @cache
    def words(self, path):
        return words(self.text[path])

    @cache
    def digest(self, path):
        return hashlib.blake2b(self.text[path].encode(), digest_size=8).digest()

    @cache
    def signature(self, path):
        """Changes whenever the test file or its tests/ helpers do (independent of conftest.py churn)."""
        parts = sorted(self.helpers(path) & self.text.keys())
        return hashlib.blake2b(b"".join(map(self.digest, parts)), digest_size=8).hexdigest()

    def needs(self, history):
        pg_cache = _make_postgres_audit_cache(self.text.__getitem__)

        def answer(path):
            record = history["files"].get(path, {})
            current = record.get("signature") == self.signature(path)

            def uses(pattern):
                return any(self.matches(pattern, helper) for helper in self.helpers(path))

            if current and "postgres" in record:
                postgres = record["postgres"]
            else:
                postgres = bool(record.get("postgres", False))
            if not postgres and path in self.text:
                if uses(POSTGRES) or any("getfixturevalue" in self.text[helper] for helper in self.helpers(path)):
                    postgres = source_needs_postgres(
                        self.text[path], path=path, read=self.text.__getitem__, _cache=pg_cache, _fast=True,
                    )
                    # Top-level whole-module audit is exhaustive even across import cycles; memoize to avoid O(N^2) re-walks.
                    pg_cache["results"][(path, None)] = postgres
                else:
                    pg_cache["results"][(path, None)] = False
            elif not postgres and path not in self.text:
                postgres = uses(POSTGRES)
            required = Path(path).name.startswith("test_web_") or uses(WEB_REQUIRED)
            if required:
                web = True
            elif current and "web" in record:
                web = record["web"]
            else:
                web = bool(record.get("web", False)) or any(
                    self.matches(WEB_POSSIBLE, helper) and source_might_need_web(self.text[helper])
                    for helper in self.helpers(path)
                )
            return postgres, web

        answer._pg_cache = pg_cache
        answer._pg_read = self.text.__getitem__
        return answer


def guards_of(changed, repository, table):
    """The tests of a table of guards that run in full, because this change touches one of them or a path it guards."""
    if not changed:
        return set()
    return {
        path for path, prefixes in table.items()
        if path in repository.text and (path in changed or any(name.startswith(prefixes) for name in changed))
    }


def client_tests(changed, repository):
    """The client tests a change to apps/web/src/ always runs: those that name a changed module, and those that name none.

    Only a test's own text counts, and that of helper modules it imports. A module that a named module imports does not,
    nor does another test file: most client tests share a few of those, so nearly every change would run them all."""
    stems = {Path(path).stem for path in changed if path.startswith(WEB_SOURCE)}
    if not stems:
        return set()
    known = repository.web_modules | stems  # A deleted module is no longer in the checkout. "Node.js" never was.
    found = set()
    for test in repository.tests:
        if not Path(test).name.startswith(CLIENT_TEST):
            continue
        helpers = {path for path in repository.imports[test] if path.startswith("tests/") and path != CONFTEST
                   and not Path(path).name.startswith("test_")}
        named = set()
        for text in (repository.text[path] for path in {test, *helpers}):
            named.update(MODULE_NAME.findall(text))
            if COMPUTED_NAME.search(text):
                named.update(QUOTED_NAME.findall(text))
        named &= known
        if not named or named & stems or Path(test).stem.removeprefix(CLIENT_TEST) in stems:
            found.add(test)
    return found


def relevance(tests, sources, edited, repository, users, cost):
    """Score how much each test shares with a change: words of its changed lines, imports of its modules and recorded
    use of its files. Each counts by how few of these tests share it, and not at all when more than a tenth do: a web
    module that every page preloads, or a hub like models.py, says nothing about one test. A long test must share more."""
    edited = edited | {Path(source).stem for source in sources}
    shared = {test: {("word", word) for word in repository.words(test) & edited}
              | {("import", source) for source in repository.imports[test].intersection(sources)} for test in tests}
    for source, callers in users.items():
        for test in shared.keys() & callers:
            shared[test].add(("use", source))
    holders = Counter(feature for features in shared.values() for feature in features)
    weight = {feature: math.log(len(shared) / count) ** 2 if count <= len(shared) / 10 else 0
              for feature, count in holders.items()}
    # The 20 seconds stand for a test's share of starting its shard, so that very short tests do not always win.
    return {test: sum(map(weight.get, features)) / math.sqrt(cost(test) + 20) for test, features in shared.items()}


def reverse_importer_escalation(changed, repository, history, budget, changed_symbols=None):
    """When forced reverse importers of changed tests/*.py modules exceed budget, return escalation details else None.

    Forcing a widely imported test module (such as tests/test_events.py) onto 16 ordinary-PR workers pushes shards past
    the 30-minute job limit; escalating to the full-CI shard pool keeps every shard bounded.
    """
    if budget <= 0:
        return None
    importers = repository.test_importers(changed, changed_symbols=changed_symbols)
    if not importers:
        return None
    cost = durations(history)
    importer_seconds = sum(cost(path, "full") for path in importers)
    if importer_seconds <= budget:
        return None
    files = sorted({
        path for path in changed
        if path.startswith("tests/") and path.endswith(".py")
        and repository.test_importers([path], changed_symbols=changed_symbols)
    })
    return {
        "files": files,
        "reverse_importers": len(importers),
        "importer_seconds": importer_seconds,
        "budget_seconds": budget,
    }


def select(changed, repository, history, budget, edited="", python_budget=None, browser_floor=BROWSER_FLOOR,
           force_test_importers=True, changed_symbols=None):
    """Map each test file a pull request runs to "full" or "unit". edited is the text of its changed code lines.

    python_budget is what a change without web code gets: the extra workers of a web change are for browser tests.
    When forced reverse importers exceed a positive ordinary budget, select() escalates to every test file in "full"
    mode; main() pairs this with full-CI worker sizing so shards never overflow the 30-minute limit."""
    python_budget = budget if python_budget is None else min(python_budget, budget)
    chosen = {}
    invariants = {path: guards for path in repository.tests
                  if (guards := invariant_guards(repository.text[path])) is not None}
    if not invariants:
        raise SystemExit("No invariant tests found; refusing to plan a pull request without them")
    for path, guards in invariants.items():
        if not guards or path in changed or any(name.startswith(guards) for name in changed):
            chosen[path] = "full"
        elif not is_browser(path):  # A browser file has no unit layer, and an empty shard would start a browser.
            chosen[path] = "unit"
    chosen.update((path, "full") for path in changed if path in repository.tests)
    chosen.update((path, "full") for path in guards_of(changed, repository, PERF_COUNTER_GUARDS))

    cost = durations(history)  # What plan_shards() packs, or a plan would take longer than its budget says.
    if force_test_importers:
        importers = repository.test_importers(changed, changed_symbols=changed_symbols)
        if importers and budget > 0 and sum(cost(path, "full") for path in importers) > budget:
            print(f"Reverse importers ({len(importers)} files) exceed ordinary budget ({budget:.0f}s); selecting full suite")
            return dict.fromkeys(repository.tests, "full")
        chosen.update((path, "full") for path in importers)
    spent = sum(cost(path, depth) for path, depth in chosen.items())

    sources = [path for path in changed if path not in repository.tests and path != CONFTEST]
    users = {source: set(history["sources"].get(source, ())) for source in sources}
    edited = words(edited)
    distances = repository.distances([path for path in sources if path.endswith(".py")])
    extra = guards_of(changed, repository, EXTRA_GUARDS)
    python_tests = [test for test in repository.tests if not is_browser(test) and test not in extra]
    scores = relevance(python_tests, sources, edited, repository, users, cost)
    rank = {}
    for test in python_tests:
        text = repository.text[test]
        named = any(Path(test).stem == f"test_{Path(source).stem}" for source in sources)
        mentioned = any(source in text or source.endswith(".py") and repository.module(source) in text for source in sources)
        used = any(test in tests for tests in users.values())
        if named or mentioned or used or test in distances:
            direct = distances.get(test) == 1 or used  # However much a distant test shares, it comes after these.
            rank[test] = (not named, not direct, -scores[test], distances.get(test, math.inf), cost(test), test)
    browser_tests = [test for test in repository.tests if is_browser(test)]
    browser_scores = relevance(browser_tests, sources, edited, repository, users, cost)

    # Web changes share what the required tests leave in proportion to the related test time on each side. Python keeps
    # its guaranteed share as far as it has related tests, but gets no more than the same change without web code would.
    # Other product changes run only the closest browser tests.
    python_room, room = python_budget - spent, 0
    if any(source.startswith(PRODUCT) for source in sources):
        room = budget * browser_floor
    if changes_web(sources):
        related = [sum(cost(test) for test in tests if found[test] > 0 and chosen.get(test) != "full")
                   for tests, found in ((rank, scores), (browser_tests, browser_scores))]
        left = max(budget - spent, 0)
        python = max(left * related[0] / (sum(related) or 1), budget * DIRECT_SHARE)
        python = max(min(python, python_room), python_budget * DIRECT_SHARE)
        room = max(room, left - min(related[0], python))
    # Browser tests come first, within their share: Python tests closer to a large change would leave them no room.
    for test in sorted(browser_tests, key=lambda test: (-browser_scores[test], cost(test), test)):
        if browser_scores[test] > 0 and test not in chosen and room and cost(test) <= room:
            chosen[test] = "full"
            room -= cost(test)
            spent += cost(test)

    room = max(min(budget - spent, python_room), python_budget * DIRECT_SHARE)
    for test in sorted(rank, key=rank.get):
        unnamed, *_ = rank[test]  # The changed code's own tests run even when nothing is left for the others.
        if chosen.get(test) != "full" and (not unnamed or cost(test) <= room):
            chosen[test] = "full"
            room -= cost(test)

    if not history["sources"]:
        for prefix, names in COLD_AREAS.items():
            if any(path.startswith(prefix) for path in changed):
                for name in names:
                    if f"tests/test_{name}.py" in repository.text:
                        chosen.setdefault(f"tests/test_{name}.py", "unit")
    # Whatever the budget, and last: they must neither be left out nor push out a test chosen above. plan_shards() gives
    # them their share of the workers.
    chosen.update(dict.fromkeys(client_tests(changed, repository) | extra, "full"))
    skipped = sum(test not in chosen for test in rank)
    print(f"{len(chosen)} test files for {len(changed)} changed files; {skipped} distant matches left to main")
    return chosen


@cache
def integration_module(source):
    """Only an explicit module marker proves there is no unit layer, even with missing or stale history."""
    if "pytest.mark.integration" not in source:
        return False
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets):
            marks = node.value.elts if isinstance(node.value, ast.List) else [node.value]
            return any(ast.unparse(mark) == "pytest.mark.integration" for mark in marks)
    return False


def without_empty_unit_layers(selection, repository):
    # Filter only after relevance ranking and escalation so an affected integration guard always runs in full.
    omitted = {path for path, depth in selection.items()
               if depth == "unit" and integration_module(repository.text[path])}
    if not omitted:
        return selection
    print("No unit tests in these integration modules: " + ", ".join(sorted(omitted)))
    return {path: depth for path, depth in selection.items() if path not in omitted}


def apply_fast_path(selection, changed, repository, *, changed_symbols=None, force_test_importers=True):
    """Narrow non-escalated docs-only or isolated tests-only PR selections without dropping required guards.

    Any runtime, contract, migration, workflow, script, config, helper, or conftest change classifies as ``standard``
    and keeps ``selection`` untouched so every mandatory clinical-safety, tenancy, and migration invariant runs.
    """
    raw_changed = list(changed or ())
    tier = ci_change_scope.classify_pr_tier(raw_changed)
    if tier == ci_change_scope.PR_TIER_STANDARD:
        return selection

    normalized_changed = list(dict.fromkeys(ci_change_scope.normalize_repo_path(path) for path in raw_changed))
    changed_set = set(normalized_changed)
    test_set = set(repository.tests)
    if tier == ci_change_scope.PR_TIER_DOCS_ONLY:
        chosen = {path: "full" for path in DOC_DEFAULT_GUARDS if path in test_set}
        for path in normalized_changed:
            for doc_test in DOC_TESTS.get(path, ()):
                if doc_test in test_set:
                    chosen[doc_test] = "full"
        if chosen:
            return chosen
        # Fallback for synthetic checkouts without DOC_DEFAULT_GUARDS: keep non-browser unguarded invariants.
        fallback = {
            path: "full" for path in selection
            if not is_browser(path) and invariant_guards(repository.text[path]) == ()
        }
        return fallback or selection

    # PR_TIER_TESTS_ONLY: run directly changed tests, symbol-matched reverse importers, and required test-tree guards.
    normalized_symbols = _normalize_changed_symbols(changed_symbols)
    chosen = {path: "full" for path in normalized_changed if path in test_set}
    if force_test_importers:
        for path in repository.test_importers(normalized_changed, changed_symbols=normalized_symbols):
            chosen[path] = "full"
    for path in TESTS_ONLY_LIGHTWEIGHT_GUARDS:
        if path in test_set:
            chosen[path] = "full"
    for path in repository.tests:
        guards = invariant_guards(repository.text[path])
        if guards and (path in changed_set or any(name.startswith(guards) for name in normalized_changed)):
            chosen[path] = "full"
    for path in guards_of(normalized_changed, repository, PERF_COUNTER_GUARDS):
        chosen[path] = "full"
    for path, prefixes in EXTRA_GUARDS.items():
        if path in test_set and (
            path in changed_set
            or any(prefix and name.startswith(prefix) for prefix in prefixes for name in normalized_changed)
        ):
            chosen[path] = "full"
    for path in normalized_changed:
        for doc_test in DOC_TESTS.get(path, ()):
            if doc_test in test_set:
                chosen[doc_test] = "full"
    if not any(not is_browser(path) for path in chosen):
        for path in selection:
            if not is_browser(path) and invariant_guards(repository.text[path]) == ():
                chosen[path] = "full"
    return chosen or selection


def git(*arguments, check=True):
    errors = None if check else subprocess.DEVNULL
    return subprocess.run(["git", *arguments], cwd=ROOT, check=check, stdout=subprocess.PIPE, stderr=errors,
                          text=True).stdout.strip()


def prepare_base(branch):
    """Point origin/<branch> at a commit that shares history with this shallow checkout, and return the merge base."""
    remote = f"refs/remotes/origin/{branch}"
    if os.environ.get("BASE_REF") == branch and git("rev-parse", "--verify", "-q", "HEAD^2", check=False):
        git("update-ref", remote, "HEAD^1")  # GitHub's pull request merge commit: its first parent is the base.
    if not git("rev-parse", "--verify", "-q", remote, check=False):
        git("fetch", "--no-tags", "--depth=1", "origin", f"+refs/heads/{branch}:{remote}")
    for depth in ("--deepen=50", "--deepen=500", "--unshallow"):
        if base := git("merge-base", "HEAD", remote, check=False):
            return base
        git("fetch", "--no-tags", depth, "origin", f"+refs/heads/{branch}:{remote}", check=False)
    return git("merge-base", "HEAD", remote)


def full_ci():
    """Whether this is a pull request with the full-ci label, which runs every test file."""
    return os.environ.get("EVENT_NAME") == "pull_request" and os.environ.get("FULL_CI") == "true"


def draft_pull_request():
    """Whether this is a draft, which never runs every test. Marking it ready starts a new run without this limit."""
    return os.environ.get("EVENT_NAME") == "pull_request" and os.environ.get("PR_DRAFT") == "true"


def full_ci_escalation(changed):
    """The changed paths, sorted, that make a pull request run every test file without the full-ci label."""
    return names_on(FULL_CI_PATHS, changed)


def is_backend_only_source(path):
    """Whether a changed path is pure backend source eligible for backend-only critical browser scoping."""
    if ".." in Path(path).parts or path in BACKEND_WEB_ASSET_PATHS or names_on(FULL_CI_EXTRA_PATHS, [path]):
        return False
    return path.startswith(BACKEND_ONLY_SOURCE_PREFIXES) and (path.startswith("migrations/") or path.endswith(".py"))


def is_backend_only_companion(path):
    """Non-source paths (non-browser Python tests/helpers, non-infra docs) allowed beside backend-only sources."""
    if ".." in Path(path).parts:
        return False
    if path.startswith("tests/") and path.endswith(".py"):
        name = Path(path).name
        return (path != CONFTEST
                and not is_browser(path)
                and not name.startswith(("browser_", CLIENT_TEST, "cross_browser_", "ui_coverage_")))
    return path.endswith(".md") and not path.startswith((".github/", WEB, "packages/contracts/", "infra/"))


def is_backend_only_critical_escalation(changed, escalated=None):
    """Whether an escalated pull request touches strictly backend-only critical paths (and safe companions).

    Any change to FULL_CI_EXTRA_PATHS, contracts, web/client assets, workflows, scripts, infra, dependencies, or
    test infrastructure returns False so the full browser suite runs.
    """
    escalated = full_ci_escalation(changed) if escalated is None else escalated
    if not escalated or names_on(FULL_CI_EXTRA_PATHS, changed):
        return False
    if not all(is_backend_only_source(path) for path in escalated):
        return False
    return all(is_backend_only_source(path) or is_backend_only_companion(path) for path in changed)


def select_backend_critical_browser_tests(changed, repository, history):
    """Return (selected_browser_set, None) when history proves affected browser tests, else (None, fallback_reason).

    Always retains every browser invariant (regardless of its guards), every directly changed browser test, every
    browser test directly importing a changed file, and every browser test recorded as using a changed file in
    history["sources"]. Fails safe whenever history has no recorded sources, no recorded browser dependencies, or no
    recorded dependencies for any changed backend source file.
    """
    all_browser = {path for path in repository.tests if is_browser(path)}
    backend_sources = [path for path in changed if is_backend_only_source(path)]
    sources = history.get("sources") or {}
    if not sources:
        return None, "test history has no recorded source dependencies"
    recorded_browser = {test for tests in sources.values() for test in tests if test in all_browser}
    if not recorded_browser:
        return None, "test history has no recorded browser test dependencies"
    missing = sorted({
        path for path in backend_sources
        if not any(test in all_browser for test in sources.get(path, ()))
    })
    if missing:
        shown = ", ".join(missing[:3]) + (f" and {len(missing) - 3} more" if len(missing) > 3 else "")
        return None, f"test history has no recorded dependencies for {shown}"

    invariant_browser = ({path for path in all_browser if invariant_guards(repository.text[path]) is not None}
                         | ALWAYS_BROWSER_INVARIANTS & all_browser)
    changed_set = set(changed)
    changed_browser = changed_set & all_browser
    static_browser = {path for path in all_browser if repository.imports[path] & changed_set}
    history_browser = {
        test for path in changed
        for test in sources.get(path, ())
        if test in all_browser
    }
    return invariant_browser | changed_browser | static_browser | history_browser | (all_browser - set(history.get("files", ()))), None


def setting(name, default, kind, low, high, above_low=False):
    """An optional repository variable. A value that makes no sense must not fail or distort a pull request's plan.
    above_low also refuses low itself."""
    text = (os.environ.get(name) or "").strip()
    try:
        value = kind(text) if text else default
        if low <= value <= high and math.isfinite(value) and not (above_low and value == low):
            return value
    except ValueError:
        pass
    limits = f"above {low} and up to {high}" if above_low else f"from {low} to {high}"
    print(f"::warning::{name} must be a number {limits}; using {default}")
    return default


def changed_lines(base):
    """The text of the code lines that changed since base, outside the tests."""
    lines = git("diff", "--unified=0", "--no-renames", "--no-color", "--no-ext-diff", base, "HEAD", "--",
                *(f"*{suffix}" for suffix in CODE_FILES), ":(exclude)tests").splitlines()
    return "\n".join(line[1:] for line in lines if line.startswith(("+", "-")) and not line.startswith(("+++ ", "--- ")))


def write_summary(title, note):
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as file:
            file.write(f"### {title}\n\n{note}\n")


def main():
    parser = argparse.ArgumentParser(description="Select tests and write the CI shard plan.")
    parser.add_argument("--history", type=Path, default=ROOT / "ci-history/history.json")
    parser.add_argument("--plan", type=Path, default=ROOT / "ci-plan.json")
    parser.add_argument("--changed", nargs="*", help="plan a pull request that changes these paths")
    parser.add_argument("--base", help="optional base git commit/ref for AST symbol-aware test_importers")
    parser.add_argument("--failed-before", type=Path, help="a directory with lists of tests that failed earlier")
    parser.add_argument("--prepare-base", action="append", metavar="BRANCH", help="only make origin/BRANCH usable")
    options = parser.parse_args()
    if options.prepare_base:
        for branch in dict.fromkeys(filter(None, options.prepare_base)):
            print(f"origin/{branch} merge base: {prepare_base(branch)}")
        return
    draft = options.changed is None and draft_pull_request()
    labelled = options.changed is None and full_ci() and not draft
    changed = options.changed
    base = options.base
    # Without a comparison, every line of the given files counts as changed.
    edited = "\n".join((ROOT / path).read_text(encoding="utf-8") for path in changed or ()
                       if path.endswith(CODE_FILES) and not path.startswith("tests/") and (ROOT / path).is_file())
    if labelled:
        print("The full-ci label is set: every test file runs")
    elif changed is None and os.environ.get("EVENT_NAME") == "pull_request":
        base = prepare_base(os.environ["BASE_REF"])
        changed = list(filter(None, git("-c", "core.quotepath=false", "diff", "--name-only",
                                        "--no-renames", "-z", base, "HEAD").split("\0")))
        edited = changed_lines(base)
    escalated = [] if draft else full_ci_escalation(changed or ())
    if escalated:  # ci.yml sized this run as an ordinary pull request, before anyone knew what it changes.
        fixed = setting("CI_MAIN_MAX_WORKERS", FULL_WORKERS, int, 1, MATRIX_LIMIT)
        target = setting("CI_MAIN_TARGET_SHARD_SECONDS", FULL_TARGET_SECONDS, float, MIN_TARGET_SECONDS, MAX_TARGET_SECONDS)
    else:
        full = labelled or os.environ.get("EVENT_NAME") in FULL_RUNS
        # A limit above MATRIX_LIMIT is only lowered to it.
        fixed = min(setting("CI_MAX_WORKERS", FULL_WORKERS if full else PR_WORKERS, int, 1, 10_000), MATRIX_LIMIT)
        target = setting("CI_TARGET_SHARD_SECONDS", FULL_TARGET_SECONDS if full else PR_TARGET_SECONDS, float,
                         MIN_TARGET_SECONDS, MAX_TARGET_SECONDS)
    if draft:
        fixed = min(fixed, DRAFT_WORKERS)
    cores = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 4
    # The target covers the whole pytest step, so shards are packed with what is left of it after start-up. The choice
    # of tests keeps the whole target: start-up must not cost a pull request any coverage.
    packed = max(target - STARTUP_SECONDS, target / 4)
    # From here on an escalated change is planned like a labelled one: nothing below may narrow or resize it.
    selected = None if escalated else changed
    history = ci_test_history.load(ci_test_history.SEED, options.history)
    web = changes_web(selected or ())
    workers = setting("CI_PR_WEB_MAX_WORKERS", WEB_WORKERS, int, 1, MATRIX_LIMIT) if web else fixed
    if draft:
        workers = min(workers, fixed)
    repository = Repository(removed=[path for path in changed if path.endswith(".py")]) if changed else Repository()
    changed_symbols = changed_test_symbols(base, changed, repository) if base and changed else None
    importer_overflow = None
    if selected is not None:
        importer_overflow = reverse_importer_escalation(
            changed, repository, history, workers * target * cores, changed_symbols=changed_symbols,
        )
    if importer_overflow and not draft:
        fixed = setting("CI_MAIN_MAX_WORKERS", FULL_WORKERS, int, 1, MATRIX_LIMIT)
        target = setting("CI_MAIN_TARGET_SHARD_SECONDS", FULL_TARGET_SECONDS, float, MIN_TARGET_SECONDS, MAX_TARGET_SECONDS)
        packed = max(target - STARTUP_SECONDS, target / 4)
        workers = fixed
        selected = None
        web = False
    backend_only_escalation = bool(escalated) and is_backend_only_critical_escalation(changed, escalated)
    selected_browser = None
    browser_fallback_reason = None
    blast = []
    if selected is None:
        if backend_only_escalation:
            selected_browser, browser_fallback_reason = select_backend_critical_browser_tests(changed, repository, history)
        if selected_browser is not None:
            selection = dict.fromkeys(
                [path for path in repository.tests if not is_browser(path)] + sorted(selected_browser),
                "full",
            )
        else:
            selection = dict.fromkeys(repository.tests, "full")
    else:
        select_options = dict(
            budget=workers * target * cores,
            edited=edited,
            python_budget=fixed * target * cores,
            browser_floor=setting("CI_PR_BROWSER_FLOOR", BROWSER_FLOOR, float, 0, 0.5),
            force_test_importers=not (draft and importer_overflow),
        )
        if changed_symbols is not None:
            select_options["changed_symbols"] = changed_symbols
        selection = select(changed, repository, history, **select_options)
        selection = apply_fast_path(
            selection, changed, repository,
            changed_symbols=changed_symbols,
            force_test_importers=not (draft and importer_overflow),
        )
    if web and not draft:
        threshold = setting("CI_PR_WEB_BLAST_THRESHOLD", WEB_BLAST_THRESHOLD, float, 0, 1, above_low=True)
        blast = web_blast_radius(changed, repository, history, threshold)
    if blast:  # The Python tests stay as selected above.
        selection.update((path, "full") for path in repository.tests if is_browser(path))
        workers = setting("CI_PR_FULL_WEB_WORKERS", FULL_WEB_WORKERS, int, 1, MATRIX_LIMIT)
        target = setting("CI_MAIN_TARGET_SHARD_SECONDS", FULL_TARGET_SECONDS, float, MIN_TARGET_SECONDS, MAX_TARGET_SECONDS)
        packed = max(target - STARTUP_SECONDS, target / 4)
    selection = without_empty_unit_layers(selection, repository)
    plan_history = pr_planning_history(history, changed) if selected is not None else history
    plan = plan_shards(selection, plan_history, repository.needs(plan_history), max_workers=workers, target=packed, cores=cores,
                       read=repository.text.__getitem__)
    # The first stage only adds shards: nothing above knows of it, so the full suite is the same with and without it. Only
    # a pull request that runs the full suite has changed paths and no selection. The full-ci label reads no paths.
    first = []
    if selected is None and changed:
        minutes = setting("CI_PR_FIRST_STAGE_MINUTES", FIRST_STAGE_MINUTES, float, 0, 200)
        first = ci_first_stage.plan(minutes, selection, set(changed), words(edited), options.failed_before, repository,
                                    history, words, cores)
    if first:
        note = (f"First stage: {sum(len(shard['full']) for shard in first)} tests or files in {len(first)} shards. The full "
                f"suite, {len(plan['tests'])} Python and {len(plan['browser'])} browser shards, starts only after they pass.")
        print(note)
        write_summary("First stage", note)
    plan["first"] = first
    if selected is not None:  # Shards narrow their marker audit to these paths, which a full run must not.
        plan["changed"] = changed
    if draft:
        note = (f"Draft pull request: capped at fast selective CI (<= {DRAFT_WORKERS} shards), here "
                f"{len(plan['tests'])} Python and {len(plan['browser'])} browser shards. "
                "Marking it ready for review starts a new run, with full CI when the change needs it.")
        print(note)
        write_summary("Draft pull request", note)
    if escalated:
        shown = ", ".join(escalated[:5]) + (f" and {len(escalated) - 5} more" if len(escalated) > 5 else "")
        if selected_browser is not None:
            python_count = sum(not is_browser(path) for path in selection)
            total_browser = sum(is_browser(path) for path in repository.tests)
            note = (f"Automatic backend-only critical run, because this pull request changes {shown}: "
                    f"all {python_count} Python test files across {len(plan['tests'])} shards, and "
                    f"{len(selected_browser)}/{total_browser} invariant, changed, and affected browser test files "
                    f"across {len(plan['browser'])} shards.")
            plan["full_ci_escalation"] = {
                "triggered": True,
                "scope": "backend_only",
                "files": escalated,
                "browser_tests": len(selected_browser),
                "total_browser_tests": total_browser,
                "browser_shards": len(plan["browser"]),
                "note": note,
            }
            print(note)
            write_summary("Automatic backend-only critical run", note)
        else:
            fallback = f" (full browser fallback: {browser_fallback_reason})" if browser_fallback_reason else ""
            note = (f"Automatic full run, because this pull request changes {shown}{fallback}: "
                    f"{len(selection)} test files across {len(plan['tests'])} Python and "
                    f"{len(plan['browser'])} browser shards.")
            escalation = {"triggered": True, "scope": "full", "files": escalated, "note": note}
            if browser_fallback_reason:
                escalation["browser_fallback_reason"] = browser_fallback_reason
            plan["full_ci_escalation"] = escalation
            print(note)
            write_summary("Automatic full run", note)
    elif importer_overflow and not draft:
        files = importer_overflow["files"]
        shown = ", ".join(files[:5]) + (f" and {len(files) - 5} more" if len(files) > 5 else "")
        note = (f"Automatic full run, because reverse importers of {shown} "
                f"({importer_overflow['reverse_importers']} files, {importer_overflow['importer_seconds']:.0f}s) "
                f"exceed the ordinary PR budget ({importer_overflow['budget_seconds']:.0f}s): "
                f"{len(selection)} test files across {len(plan['tests'])} Python and "
                f"{len(plan['browser'])} browser shards.")
        plan["full_ci_escalation"] = {
            "triggered": True,
            "scope": "full",
            "reason": "reverse_importers_budget",
            "files": files,
            "reverse_importers": importer_overflow["reverse_importers"],
            "importer_seconds": round(importer_overflow["importer_seconds"], 1),
            "budget_seconds": round(importer_overflow["budget_seconds"], 1),
            "note": note,
        }
        print(note)
        write_summary("Automatic full run", note)
    if blast:
        browser_count = sum(is_browser(path) for path in selection)
        details = ", ".join(f"{path} ({reach:.0%})" for path, reach in blast)
        note = (f"Web blast-radius escalation: {details} >= {threshold * 100:g}%; "
                f"{browser_count} browser tests across {len(plan['browser'])} shards.")
        plan["web_blast_radius"] = {
            "triggered": True,
            "threshold": threshold,
            "files": [{"path": path, "reach": reach} for path, reach in blast],
            "browser_tests": browser_count,
            "browser_shards": len(plan["browser"]),
            "note": note,
        }
        print(note)
        write_summary("Web blast-radius escalation", note)
    encoded = json.dumps(plan).encode("utf-8")
    options.plan.write_bytes(encoded)
    buckets = ("tests", "browser")
    total_browser_files = sum(is_browser(path) for path in repository.tests)
    for bucket in buckets:
        shards = plan[bucket]
        loads = [shard["full_seconds"] + shard["unit_seconds"] for shard in shards]
        print(f"{bucket}: {len(shards)} shards, {sum(loads):.0f}s of tests, "
              f"{min(loads, default=0):.0f}-{max(loads, default=0):.0f}s each")
        if selected is not None or (
            selected_browser is not None and bucket == "browser" and len(selected_browser) < total_browser_files
        ):
            for path, depth in sorted(selection.items()):
                if is_browser(path) == (bucket == "browser"):
                    print(f"  {path} ({depth})")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as file:
            file.write(f"full_ci={json.dumps(selected is None)}\n")
            file.write(f"plan_sha256={hashlib.sha256(encoded).hexdigest()}\n")
            for bucket in buckets:
                file.write(f"{bucket}={json.dumps(matrix(plan[bucket]), separators=(',', ':'))}\n")
            kinds = [{**row, "browser": shard["bucket"] == "browser"} for row, shard in zip(matrix(first), first, strict=True)]
            file.write(f"first={json.dumps(kinds, separators=(',', ':'))}\n")


if __name__ == "__main__":
    main()
