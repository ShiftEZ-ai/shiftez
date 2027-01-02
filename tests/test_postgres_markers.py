"""Database-free test selection excludes every test requiring disposable PostgreSQL."""
import ast
from collections import Counter, defaultdict
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys

import pytest

pytestmark = pytest.mark.invariant


ROOT = Path(__file__).resolve().parents[1]

MARKER_AUDIT_ANCHORS = (
    'tests/test_signin_oidc_security.py',
    'tests/test_organisation_isolation.py',
)
_MARKER_AUDIT_ESCALATION_EXACT = frozenset({
    'tests/test_postgres_markers.py',
})
_MARKER_AUDIT_ESCALATION_PREFIXES = (
    'requirements/',
)
_MARKER_AUDIT_CONFIG_NAMES = frozenset({
    'conftest.py',
    'pyproject.toml',
    'pytest.ini',
    '.pytest.ini',
    'setup.cfg',
    'tox.ini',
})
_FIXTURE_DECORATOR_NAMES = frozenset({'fixture', 'yield_fixture'})


def _normalize_changed_path(path: str) -> str:
    normalized = path.strip().replace('\\', '/')
    while normalized.startswith('./'):
        normalized = normalized[2:]
    return normalized


def _is_malformed_path(path: str) -> bool:
    if not path:
        return True
    if path[0] in {'"', "'"} or path[-1] in {'"', "'"}:
        return True
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path) or ' -> ' in path:
        return True
    p = PurePosixPath(path)
    return p.is_absolute() or '..' in p.parts


def _parse_changed_files(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(p for line in raw.splitlines() if (p := _normalize_changed_path(line)))


def _is_test_module(path: str) -> bool:
    p = PurePosixPath(path)
    return bool(p.parts) and p.parts[0] == 'tests' and p.name.startswith('test_') and p.suffix == '.py'


def _module_import_names(rel_path: str) -> tuple[str, str, set[str]]:
    p = PurePosixPath(rel_path)
    no_suffix = p.with_suffix('')
    full_mod = '.'.join(no_suffix.parts)
    rel_mod = '.'.join(no_suffix.parts[1:])
    stem = p.stem
    return stem, full_mod, {full_mod, rel_mod, stem}


def _file_imports_targets(source: str, other_rel: str, target_full_mods: set[str], target_all_names: set[str]) -> bool:
    """Return True if a Python file under tests/ imports any changed test module (fail-closed on SyntaxError)."""
    try:
        tree = ast.parse(source, filename=other_rel)
    except SyntaxError:
        return True
    other_pkg_parts = PurePosixPath(other_rel).parts[:-1]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in target_all_names:
                    return True
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                up = node.level - 1
                if up > len(other_pkg_parts):
                    continue
                base_parts = other_pkg_parts[:len(other_pkg_parts) - up]
                if node.module:
                    resolved = '.'.join((*base_parts, *node.module.split('.')))
                    if resolved in target_full_mods:
                        return True
                    for alias in node.names:
                        if f'{resolved}.{alias.name}' in target_full_mods:
                            return True
                else:
                    for alias in node.names:
                        if '.'.join((*base_parts, alias.name)) in target_full_mods:
                            return True
            else:
                mod = node.module or ''
                if mod in target_all_names:
                    return True
                for alias in node.names:
                    qualified = f'{mod}.{alias.name}' if mod else alias.name
                    if qualified in target_all_names:
                        return True
        elif isinstance(node, ast.Call):
            func = node.func
            func_name = func.id if isinstance(func, ast.Name) else (
                func.attr if isinstance(func, ast.Attribute) else None)
            if func_name in {'import_module', '__import__'}:
                for arg in (*node.args, *(kw.value for kw in node.keywords)):
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value in target_all_names:
                        return True
        elif isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == 'pytest_plugins' for t in node.targets):
                if any(isinstance(sub, ast.Constant) and isinstance(sub.value, str) and sub.value in target_all_names
                       for sub in ast.walk(node.value)):
                    return True
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == 'pytest_plugins' and node.value is not None:
                if any(isinstance(sub, ast.Constant) and isinstance(sub.value, str) and sub.value in target_all_names
                       for sub in ast.walk(node.value)):
                    return True
    return False


def _is_imported_by_other_tests(changed_test_modules: list[str], *, root: Path) -> bool:
    """Return True if any other .py file under tests/ imports any changed test module (fail-closed)."""
    tests_root = root / 'tests'
    if not tests_root.is_dir():
        return False
    module_meta = {rel: _module_import_names(rel) for rel in changed_test_modules}
    all_stems = {stem for stem, _, _ in module_meta.values()}
    for dirpath, dirnames, filenames in os.walk(tests_root):
        dirnames[:] = [d for d in dirnames if d not in {'__pycache__', '.pytest_cache'}]
        for filename in filenames:
            if not filename.endswith('.py'):
                continue
            file_path = Path(dirpath) / filename
            other_rel = file_path.relative_to(root).as_posix()
            try:
                source = file_path.read_text(encoding='utf-8')
            except (OSError, UnicodeDecodeError):
                return True
            if not any(stem in source for stem in all_stems):
                continue
            if other_rel in module_meta:
                active = [meta for rel, meta in module_meta.items() if rel != other_rel]
                if not active:
                    continue
                target_full_mods = {full_mod for _, full_mod, _ in active}
                target_all_names = set().union(*(names for _, _, names in active))
            else:
                target_full_mods = {full_mod for _, full_mod, _ in module_meta.values()}
                target_all_names = set().union(*(names for _, _, names in module_meta.values()))
            if _file_imports_targets(source, other_rel, target_full_mods, target_all_names):
                return True
    return False


def _defines_pytest_fixture(path: Path) -> bool:
    """Return True if a Python module defines a pytest fixture or plugin hook (fail-closed)."""
    try:
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return True
    fixture_names = set(_FIXTURE_DECORATOR_NAMES)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or '').split('.')[0] in {'pytest', '_pytest'}:
            for alias in node.names:
                if alias.name in _FIXTURE_DECORATOR_NAMES and alias.asname:
                    fixture_names.add(alias.asname)

    def _is_fixture_ref(expr: ast.AST) -> bool:
        if isinstance(expr, ast.Name):
            return expr.id in fixture_names
        if isinstance(expr, ast.Attribute):
            return expr.attr in _FIXTURE_DECORATOR_NAMES
        return False

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                target = dec.func if isinstance(dec, ast.Call) else dec
                if _is_fixture_ref(target):
                    return True
        elif isinstance(node, ast.Call) and _is_fixture_ref(node.func):
            return True
        elif isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == 'pytest_plugins' for t in node.targets):
                return True
            if _is_fixture_ref(node.value):
                return True
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == 'pytest_plugins':
                return True
            if node.value is not None and _is_fixture_ref(node.value):
                return True
    return False


def marker_audit_paths(changed_files=None, *, root: Path = ROOT, anchors=MARKER_AUDIT_ANCHORS) -> tuple[str, ...]:
    """Single source of truth for PR-scoped vs full PostgreSQL marker audit targets.

    Fail-closed to ('tests',) whenever:
    - no changed files are provided (non-PR, local default, or empty diff),
    - any changed path is quoted or malformed,
    - any config/dependency/audit-guard file changed,
    - any non-test_*.py file under tests/ changed (conftest, helpers, fixtures),
    - any changed tests/**/test_*.py module is deleted, defines a pytest fixture,
      or is imported by another .py module under tests/.

    Otherwise returns all existing changed tests/**/test_*.py modules (including
    test_browser*.py) plus the anchor suites.
    """
    if changed_files is None:
        normalized = _parse_changed_files(os.getenv('ROTA_POSTGRES_MARKER_CHANGED_FILES'))
    else:
        normalized = tuple(p for raw in changed_files if (p := _normalize_changed_path(str(raw))))
    if not normalized:
        return ('tests',)

    selected = set()
    changed_test_modules = []
    for path in normalized:
        if _is_malformed_path(path):
            return ('tests',)
        p = PurePosixPath(path)
        if (path in _MARKER_AUDIT_ESCALATION_EXACT
                or any(path.startswith(prefix) for prefix in _MARKER_AUDIT_ESCALATION_PREFIXES)
                or p.name in _MARKER_AUDIT_CONFIG_NAMES):
            return ('tests',)
        if p.parts[:1] == ('tests',):
            if not _is_test_module(path):
                return ('tests',)
            candidate = root / path
            if not candidate.is_file():
                return ('tests',)
            if _defines_pytest_fixture(candidate):
                return ('tests',)
            selected.add(path)
            changed_test_modules.append(path)

    if changed_test_modules and _is_imported_by_other_tests(changed_test_modules, root=root):
        return ('tests',)

    for anchor in anchors:
        if (root / anchor).is_file():
            selected.add(anchor)
    return tuple(sorted(selected)) if selected else ('tests',)


COLLECTION_AUDIT = """
import ast
from functools import cache
import gc
import inspect
import json
from pathlib import Path
import sys
import textwrap
import pytest

@cache
def selects_runtime_fixture(function):
    source = ast.parse(textwrap.dedent(inspect.getsource(function)))
    return any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and node.func.attr == 'getfixturevalue' for node in ast.walk(source))

def postgres_parameter(item):
    parameters = getattr(getattr(item, 'callspec', None), 'params', {})
    return any(isinstance(value, str) and value in {'pg', 'postgres', 'postgresql'}
               for value in parameters.values())

def needs_postgres(item):
    if {'pg', 'postgres_worker_url', 'postgres_template'} & set(item.fixturenames):
        return True
    callspec = getattr(item, 'callspec', None)
    if (any(getattr(callspec, 'params', {}).get(name) == 'postgresql' for name in ('h', 'harness'))
            or ('postgresql' in getattr(callspec, 'id', '').split('-') and postgres_parameter(item))):
        return True
    # Dynamic fixture lookup is absent from pytest's static fixture closure. Inspect
    # the selected test and fixtures, so a plain config value such as image='postgres'
    # is never treated as a database dependency merely because of its spelling.
    if not postgres_parameter(item):
        return False
    functions = [item.obj, *(definitions[-1].func for definitions in
                            item._fixtureinfo.name2fixturedefs.values() if definitions)]
    return any(selects_runtime_fixture(function) for function in functions)

def missing_postgres_markers(items):
    return [item.nodeid for item in items if needs_postgres(item)
            and any(item.get_closest_marker(name) is None for name in ('postgres', 'postgresql'))]

class Audit:
    def pytest_collection_finish(self, session):
        dependent = [item for item in session.items if needs_postgres(item)]
        missing = missing_postgres_markers(dependent)
        dynamic = [item for item in dependent
                   if not {'pg', 'postgres_worker_url', 'postgres_template'} & set(item.fixturenames)]
        config_only = {item.nodeid: item.get_closest_marker('postgres') is not None
                       for item in session.items if postgres_parameter(item) and not needs_postgres(item)}
        cases = [(item.nodeid, item.get_closest_marker('browser') is not None) for item in session.items
                 if not (item.get_closest_marker('cpu_budget') or item.get_closest_marker('wall_benchmark'))]
        Path(sys.argv[1]).write_text(json.dumps({'cases': cases, 'paths': audit_args, 'dependent': len(dependent), 'dynamic': len(dynamic),
                                               'config_only': config_only, 'missing': missing}))

# This child retains the entire collection until it exits. Avoid repeatedly
# scanning that growing graph for garbage while pytest imports modules.
gc.disable()
# The audit reads fixture and marker metadata. Only the processes running
# the tests need rewritten assertions for failure diagnostics.
audit_args = sys.argv[2:] or ['tests']
raise SystemExit(pytest.main(['--collect-only', '--assert=plain', '-q', *audit_args, '-p', 'no:cacheprovider'], plugins=[Audit()]))
"""


def run_collection_audit(report: Path, *, root: Path = ROOT, changed_files=None,
                         anchors=MARKER_AUDIT_ANCHORS, extra_args=()):
    audit_paths = marker_audit_paths(changed_files, root=root, anchors=anchors)
    return subprocess.run(
        [sys.executable, '-c', COLLECTION_AUDIT, str(report), *extra_args, *audit_paths],
        cwd=root,
        env={**os.environ, 'PYTEST_ADDOPTS': ''},
        capture_output=True,
        text=True,
    )


# These seven v2 cases need the separate client build in #6055. Remove the entries with that change.
# This is an exact comparison against the audit result. It never filters what pytest runs.
V2_GAPS = {
    "tests/v2/test_csp_spike.py::test_csp_spike_all_browsers",
    "tests/v2/test_v2_verifier_suite.py::test_v2_multi_role_live_rbac_and_behavioral_sweep",
    "tests/v2/test_v2_verifier_suite.py::test_v2_responsive_overflow_phone_scope_and_touch_targets[light]",
    "tests/v2/test_v2_verifier_suite.py::test_v2_responsive_overflow_phone_scope_and_touch_targets[dark]",
    "tests/v2/test_v2_verifier_suite.py::test_v2_accessibility_keyboard_identity_and_invalid_form",
    "tests/v2/test_v2_verifier_suite.py::test_v2_large_department_performance_metrics",
    "tests/v2/test_walking_slice_e2e.py::test_live_fastapi_v2_walking_slice",
}


def check_shard_coverage(cases, paths):
    """Compare the real pytest collection with a full plan, including split functions and classes."""
    from scripts import ci_test_history
    from scripts.ci_select_tests import Repository
    from scripts.ci_shard_tests import case_target, parse_slices, plan_shards

    repository = Repository()
    full = paths == ['tests']
    files = repository.tests if full else set(paths).intersection(repository.tests)
    history = ci_test_history.load(ci_test_history.SEED)
    plan = plan_shards(dict.fromkeys(files, 'full'), history, repository.needs(history),
                       max_workers=120, target=600, cores=4)
    by_target = defaultdict(list)
    for nodeid, browser in cases:
        bucket = 'browser' if browser else 'tests'
        by_target[bucket, case_target(nodeid)].append(nodeid)
    counts = Counter()
    for bucket, shards in plan.items():
        for shard in shards:
            names, slices = parse_slices(shard['full'])
            for name in names:
                if name not in slices:
                    counts[bucket, name] += 1
                    continue
                size, numbers = slices[name]
                for index, nodeid in enumerate(sorted(by_target[bucket, name])):
                    if index % size + 1 in numbers:
                        counts[bucket, nodeid] += 1
    missing = set()
    for (bucket, target), nodes in by_target.items():
        count = counts[bucket, target.partition('::')[0]] + counts[bucket, target]
        for node in nodes:
            hits = count + (counts[bucket, node] if node != target else 0)
            assert hits <= 1, f'{node} assigned to {hits} shards'
            if not hits:
                missing.add(node)
    expected = {node for node in V2_GAPS if full or node.partition('::')[0] in paths}
    assert missing == expected, f'Unassigned cases: {missing - expected}. Stale #6055 entries: {expected - missing}'


def test_postgres_fixture_dependencies_have_selectable_marker(tmp_path):
    report = tmp_path / 'postgres-markers.json'
    collected = run_collection_audit(report)
    assert collected.returncode == 0, collected.stdout + collected.stderr
    result = json.loads(report.read_text())
    check_shard_coverage(result['cases'], result['paths'])
    assert result['dependent'] > 0, 'The audit must collect the real PostgreSQL-dependent tests'
    assert result['dynamic'] > 0, 'The audit must include request.getfixturevalue backend selections'
    oracle = 'tests/test_signin_oidc_security.py::test_provider_configuration_rejects_nonpublic_host_literals[postgres]'
    assert result['config_only'].get(oracle) is False, (
        'A configuration-only PostgreSQL value stays selectable without a database (oracle collected and unmarked): '
        + oracle)
    assert result['missing'] == [], 'Tests requiring PostgreSQL need postgres and postgresql markers:\n' + '\n'.join(result['missing'])

    probe = tmp_path / 'probe'
    probe.mkdir()
    (probe / 'conftest.py').write_text('''
import json
from pathlib import Path
from tests.conftest import pytest_collection_modifyitems

def pytest_deselected(items):
    Path(__file__).with_name('deselected.json').write_text(json.dumps({
        item.name: [mark.name for mark in item.iter_markers()] for item in items}))

def pytest_collection_finish(session):
    Path(__file__).with_name('selected.json').write_text(json.dumps([item.name for item in session.items]))
''')
    (probe / 'test_probe.py').write_text('''
import pytest

@pytest.fixture
def h(request):
    return request.param

@pytest.fixture
def pg():
    pytest.fail('Collection must never set up PostgreSQL')

@pytest.fixture
def postgres_worker_url():
    pytest.fail('Collection must never set up PostgreSQL')

@pytest.fixture
def postgres_template():
    pytest.fail('Collection must never set up PostgreSQL')

@pytest.fixture
def inherited(pg):
    return pg

@pytest.mark.parametrize('h', ['sqlite', 'postgresql'], indirect=True)
def test_h(h): pass
@pytest.mark.parametrize('backend', ['sqlite', 'pg'], ids=['sqlite', 'postgresql'])
def test_backend(backend): pass
@pytest.mark.parametrize('h', ['postgresql'], indirect=True, ids=['remote'])
def test_custom_id(h): pass
def test_pg(pg): pass
def test_transitive(inherited): pass
def test_worker(postgres_worker_url): pass
def test_template(postgres_template): pass
@pytest.mark.postgres
def test_legacy(): pass
@pytest.mark.postgresql
def test_alias(): pass
@pytest.mark.parametrize('image', ['postgres'])
def test_configuration_only(image): pass
@pytest.mark.parametrize('dialect', [object()], ids=['postgresql'])
def test_dialect_only(dialect): pass
''')
    collected = subprocess.run([sys.executable, '-m', 'pytest', '--collect-only', '-q', str(probe),
                               '-c', str(ROOT / 'pyproject.toml'), '--confcutdir', str(probe),
                               '-p', 'no:cacheprovider', '-m', 'not postgresql'], cwd=ROOT,
                              env={**os.environ, 'PYTEST_ADDOPTS': ''}, capture_output=True, text=True)
    assert collected.returncode == 0, collected.stdout + collected.stderr
    assert set(json.loads((probe / 'selected.json').read_text())) == {
        'test_h[sqlite]', 'test_backend[sqlite]', 'test_configuration_only[postgres]', 'test_dialect_only[postgresql]'}
    deselected = json.loads((probe / 'deselected.json').read_text())
    assert set(deselected) == {'test_h[postgresql]', 'test_backend[postgresql]', 'test_pg', 'test_transitive',
                               'test_worker', 'test_template', 'test_legacy', 'test_alias', 'test_custom_id[remote]'}
    assert all({'postgres', 'postgresql'} <= set(markers) for markers in deselected.values())


def test_marker_audit_scopes_ordinary_and_browser_tests(tmp_path, monkeypatch):
    tests_dir = tmp_path / 'tests'
    (tests_dir / 'sub').mkdir(parents=True)
    for rel in (*MARKER_AUDIT_ANCHORS, 'tests/test_version.py', 'tests/test_browser_foo.py', 'tests/sub/test_nested.py'):
        (tmp_path / rel).write_text('def test_ok():\n    assert True\n', encoding='utf-8')

    # Ordinary app/package PR stays scoped to anchors only.
    assert marker_audit_paths(('apps/api/version.py', 'packages/domain/time.py'), root=tmp_path) == (
        'tests/test_organisation_isolation.py',
        'tests/test_signin_oidc_security.py',
    )
    # Non-fixture test_*.py files — INCLUDING test_browser*.py and nested tests/**/test_*.py — are audited in scoped mode.
    assert marker_audit_paths(
        ('apps/api/version.py', 'tests/test_version.py', 'tests/test_browser_foo.py', 'tests/sub/test_nested.py'),
        root=tmp_path,
    ) == (
        'tests/sub/test_nested.py',
        'tests/test_browser_foo.py',
        'tests/test_organisation_isolation.py',
        'tests/test_signin_oidc_security.py',
        'tests/test_version.py',
    )
    # Reading from ROTA_POSTGRES_MARKER_CHANGED_FILES works without extra env vars.
    monkeypatch.setenv('ROTA_POSTGRES_MARKER_CHANGED_FILES', 'apps/api/version.py\ntests/test_browser_foo.py\n')
    assert marker_audit_paths(root=tmp_path) == (
        'tests/test_browser_foo.py',
        'tests/test_organisation_isolation.py',
        'tests/test_signin_oidc_security.py',
    )
    # Unset or blank env var fails closed to full audit.
    monkeypatch.setenv('ROTA_POSTGRES_MARKER_CHANGED_FILES', '   \n')
    assert marker_audit_paths(root=tmp_path) == ('tests',)
    monkeypatch.delenv('ROTA_POSTGRES_MARKER_CHANGED_FILES', raising=False)
    assert marker_audit_paths(root=tmp_path) == ('tests',)


def test_marker_audit_escalates_for_guard_config_helper_and_fixture_changes(tmp_path):
    tests_dir = tmp_path / 'tests'
    (tests_dir / 'sub').mkdir(parents=True)
    for rel in (*MARKER_AUDIT_ANCHORS, 'tests/test_plain.py'):
        (tmp_path / rel).write_text('def test_ok():\n    assert True\n', encoding='utf-8')

    # Non-test_*.py files under tests/ and config/dependency files always escalate to full audit.
    for path in (
        'tests/conftest.py',
        'tests/sub/conftest.py',
        'tests/helpers.py',
        'tests/browser_seed.py',
        'tests/test_postgres_markers.py',
        'pyproject.toml',
        'pytest.ini',
        'setup.cfg',
        'tox.ini',
        'requirements/test.lock',
    ):
        assert marker_audit_paths((path,), root=tmp_path) == ('tests',), f'expected full audit for {path}'

    # Any changed test module defining a fixture (decorator or direct call) escalates to full audit.
    fixture_forms = {
        'tests/test_deco_pytest.py': 'import pytest\n@pytest.fixture\ndef fx():\n    return 1\n',
        'tests/test_deco_pytest_call.py': 'import pytest\n@pytest.fixture(scope="module")\ndef fx():\n    return 1\n',
        'tests/test_deco_bare.py': 'from pytest import fixture\n@fixture\ndef fx():\n    return 1\n',
        'tests/test_deco_alias.py': 'from pytest import fixture as f\n@f\ndef fx():\n    return 1\n',
        'tests/test_direct_call.py': 'import pytest\ndef _fx():\n    return 1\nfx = pytest.fixture(_fx)\n',
    }
    for rel, source in fixture_forms.items():
        (tmp_path / rel).write_text(source, encoding='utf-8')
        assert marker_audit_paths((rel,), root=tmp_path) == ('tests',), f'expected full audit for {rel}'

    # Unchanged non-fixture test still stays scoped.
    assert marker_audit_paths(('tests/test_plain.py',), root=tmp_path) == (
        'tests/test_organisation_isolation.py',
        'tests/test_plain.py',
        'tests/test_signin_oidc_security.py',
    )

    # Deleted test modules and quoted/malformed paths fail closed to full audit.
    assert marker_audit_paths(('tests/test_deleted.py',), root=tmp_path) == ('tests',)
    for malformed in (
        '"tests/test_plain.py"',
        "'tests/test_plain.py'",
        'tests/helpers.py -> tests/test_plain.py',
        'tests/test_plain.py\x00',
        '/tests/test_plain.py',
        'tests/../tests/test_plain.py',
    ):
        assert marker_audit_paths((malformed,), root=tmp_path) == ('tests',), f'expected full audit for {malformed!r}'


def test_full_marker_audit_finds_suffix_modules_without_rewriting_assertions(tmp_path):
    tests = tmp_path / 'tests'
    tests.mkdir()
    (tests / 'conftest.py').write_text(
        "def pytest_configure(config):\n"
        "    assert config.getoption('--collect-only')\n"
        "    assert config.getoption('--assert') == 'plain'\n",
        encoding='utf-8',
    )
    # Pytest discovers *_test.py as well as the test_*.py files named in shard plans.
    (tests / 'route_test.py').write_text(
        "def test_route(pg):\n    raise AssertionError('collection ran a test')\n",
        encoding='utf-8',
    )
    report = tmp_path / 'report.json'
    collected = run_collection_audit(report, root=tmp_path, changed_files=(), extra_args=('--confcutdir', str(tmp_path)))
    assert collected.returncode == 0, collected.stdout + collected.stderr
    assert json.loads(report.read_text())['missing'] == ['tests/route_test.py::test_route']


def test_marker_audit_escalates_for_deleted_or_imported_test_modules_and_catches_reexported_pg_fixture(tmp_path):
    tests_dir = tmp_path / 'tests'
    tests_dir.mkdir()
    (tests_dir / '__init__.py').write_text('', encoding='utf-8')
    (tests_dir / 'conftest.py').write_text(
        'import pytest\n@pytest.fixture\ndef pg():\n    pytest.fail("collection must not run fixtures")\n',
        encoding='utf-8',
    )
    for anchor in MARKER_AUDIT_ANCHORS:
        (tmp_path / anchor).write_text('def test_anchor():\n    pass\n', encoding='utf-8')

    # Case 1: Deleted test module escalates to full audit.
    assert marker_audit_paths(('tests/test_removed_module.py',), root=tmp_path) == ('tests',)

    # Case 2: Changed test module whose fixture was removed (no @pytest.fixture left),
    # still imported by another test module -> escalates to full audit.
    (tests_dir / 'test_removed_fixture_source.py').write_text(
        'def helper():\n    return 1\n',
        encoding='utf-8',
    )
    (tests_dir / 'test_removed_fixture_consumer.py').write_text(
        'from .test_removed_fixture_source import helper\n'
        'def test_consumer():\n    assert helper() == 1\n',
        encoding='utf-8',
    )
    assert marker_audit_paths(('tests/test_removed_fixture_source.py',), root=tmp_path) == ('tests',)

    # Case 3: Changed test module re-exports a pg-backed fixture without defining @pytest.fixture ->
    # escalates to full audit and catches the unchanged unmarked importer.
    (tests_dir / 'test_pg_origin.py').write_text(
        'import pytest\n'
        '@pytest.fixture(params=["pg"])\n'
        'def pg_backend(request):\n'
        '    return request.getfixturevalue(request.param)\n',
        encoding='utf-8',
    )
    (tests_dir / 'test_reexporter.py').write_text(
        'from .test_pg_origin import pg_backend  # noqa: F401\n',
        encoding='utf-8',
    )
    (tests_dir / 'test_reexport_importer.py').write_text(
        'from .test_reexporter import pg_backend  # noqa: F401\n'
        'def test_uses_reexported_pg_fixture(pg_backend):\n'
        '    pass\n',
        encoding='utf-8',
    )

    changed = ('tests/test_reexporter.py',)
    assert marker_audit_paths(changed, root=tmp_path) == ('tests',)
    report = tmp_path / 'reexport-report.json'
    collected = run_collection_audit(
        report, root=tmp_path, changed_files=changed, extra_args=('--confcutdir', str(tmp_path)),
    )
    assert collected.returncode == 0, collected.stdout + collected.stderr
    result = json.loads(report.read_text(encoding='utf-8'))
    assert result['missing'] == ['tests/test_reexport_importer.py::test_uses_reexported_pg_fixture[pg]']


def test_marker_audit_pr_scoped_catches_unmarked_browser_test(tmp_path):
    tests_dir = tmp_path / 'tests'
    tests_dir.mkdir()
    (tests_dir / '__init__.py').write_text('', encoding='utf-8')
    (tests_dir / 'conftest.py').write_text(
        'import pytest\n@pytest.fixture\ndef pg():\n    pytest.fail("collection must not run fixtures")\n',
        encoding='utf-8',
    )
    for anchor in MARKER_AUDIT_ANCHORS:
        (tmp_path / anchor).write_text('def test_anchor():\n    pass\n', encoding='utf-8')
    (tests_dir / 'test_browser_foo.py').write_text(
        'import pytest\n'
        '@pytest.mark.parametrize("backend", ["pg"])\n'
        'def test_browser_dynamic_pg(request, backend):\n'
        '    request.getfixturevalue(backend)\n',
        encoding='utf-8',
    )
    (tests_dir / 'test_unrelated_unmarked.py').write_text(
        'def test_unrelated(pg):\n    pass\n',
        encoding='utf-8',
    )

    changed = ('tests/test_browser_foo.py',)
    assert marker_audit_paths(changed, root=tmp_path) == (
        'tests/test_browser_foo.py',
        'tests/test_organisation_isolation.py',
        'tests/test_signin_oidc_security.py',
    )
    report = tmp_path / 'browser-report.json'
    collected = run_collection_audit(
        report, root=tmp_path, changed_files=changed, extra_args=('--confcutdir', str(tmp_path)),
    )
    assert collected.returncode == 0, collected.stdout + collected.stderr
    result = json.loads(report.read_text(encoding='utf-8'))
    assert result['missing'] == ['tests/test_browser_foo.py::test_browser_dynamic_pg[pg]']


def test_marker_audit_fixture_change_escalates_and_catches_unmarked_importer(tmp_path):
    tests_dir = tmp_path / 'tests'
    tests_dir.mkdir()
    (tests_dir / '__init__.py').write_text('', encoding='utf-8')
    (tests_dir / 'conftest.py').write_text(
        'import pytest\n@pytest.fixture\ndef pg():\n    pytest.fail("collection must not run fixtures")\n',
        encoding='utf-8',
    )
    for anchor in MARKER_AUDIT_ANCHORS:
        (tmp_path / anchor).write_text('def test_anchor():\n    pass\n', encoding='utf-8')
    (tests_dir / 'test_fixture_provider.py').write_text(
        'import pytest\n'
        '@pytest.fixture(params=["pg"])\n'
        'def shared_backend(request):\n'
        '    return request.getfixturevalue(request.param)\n',
        encoding='utf-8',
    )
    (tests_dir / 'test_fixture_importer.py').write_text(
        'from .test_fixture_provider import shared_backend  # noqa: F401\n'
        'def test_uses_imported_fixture(shared_backend):\n'
        '    pass\n',
        encoding='utf-8',
    )

    changed = ('tests/test_fixture_provider.py',)
    assert marker_audit_paths(changed, root=tmp_path) == ('tests',)
    report = tmp_path / 'fixture-report.json'
    collected = run_collection_audit(
        report, root=tmp_path, changed_files=changed, extra_args=('--confcutdir', str(tmp_path)),
    )
    assert collected.returncode == 0, collected.stdout + collected.stderr
    result = json.loads(report.read_text(encoding='utf-8'))
    assert result['missing'] == ['tests/test_fixture_importer.py::test_uses_imported_fixture[pg]']

def test_postgres_marker_guard_detects_missing_markers():
    # Synthetic collection items exercise the real audit function, without executing product tests.
    from types import SimpleNamespace
    namespace = {}
    exec(COLLECTION_AUDIT.split('class Audit:', 1)[0], namespace)
    unmarked = SimpleNamespace(nodeid='test_h[postgresql]', fixturenames=[],
                               callspec=SimpleNamespace(params={'h': 'postgresql'}, id='postgresql'),
                               get_closest_marker=lambda name: None)
    assert namespace['missing_postgres_markers']([unmarked]) == [unmarked.nodeid]
    unmarked.get_closest_marker = lambda name: object() if name == 'postgres' else None
    assert namespace['missing_postgres_markers']([unmarked]) == [unmarked.nodeid]
    unmarked.get_closest_marker = lambda name: object()
    assert namespace['missing_postgres_markers']([unmarked]) == []
