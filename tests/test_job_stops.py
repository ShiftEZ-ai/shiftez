"""Every code an auto-schedule run or a rota check can store has its advice (contracts JOB_STOPS).

The codes are found by following the worker's own calls through the source, so a new refusal anywhere on these paths
fails here until it is told apart: run it again, do something first, or report it."""
import ast
import re
from functools import lru_cache
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError, TimeoutError as PoolTimeout

from apps.api.errors import Problem
from apps.worker.failure_logging import failure_code
from packages.contracts import schemas as s

ROOT = Path(__file__).resolve().parents[1]
CODE = re.compile(r'[A-Z][A-Z0-9_]{3,}[A-Z0-9]')
STARTS = ('apps.worker.main.process_one', 'apps.worker.main.claim_job', 'apps.api.services.job_slots.expire_validation')
# Work the same worker functions do for other job kinds, or a step whose refusal no run or check stores.
OTHER_WORK = (
    'apps.worker.workspace_merge.', 'apps.worker.catalogue_proof.', 'apps.api.services.planner_tools.',
    'apps.api.services.staffing.', 'apps.api.services.swaps.', 'apps.api.services.jobs.catalogue_proof_stale',
    'apps.api.services.generation_sequence.run_step', 'apps.api.services.generation_sequence.StepOutcome',
    'apps.api.services.generation_sequence.finish', 'apps.worker.main.housekeeping', 'apps.worker.main.dispatch_pending',
    'apps.worker.main.ping_app_heartbeat', 'apps.worker.email_delivery.', 'apps.worker.unsent.',
    'apps.api.services.read_projection_warming.',
    'apps.api.services.planning.admit_assignment_change',  # only an edit's own check; a check job admits no edit
    'apps.api.schema.require_current_schema',  # refuses the finishing write itself, so nothing is stored
)
OTHER_KINDS = {'STALE_PREVIEW'}  # a planner preview's, raised in process_one


@lru_cache(maxsize=None)
def source(module):
    base = ROOT.joinpath(*module.split('.'))
    path = base / '__init__.py' if base.is_dir() else base.with_suffix('.py')
    return path.read_text(encoding='utf-8') if path.is_file() else None


class Module:
    def __init__(self, name, text):
        self.name, tree = name, ast.parse(text)
        self.functions = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
        self.constants = {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign)
                          and isinstance(n.value, ast.Constant) for t in n.targets if isinstance(t, ast.Name)}
        self.imports, package = {}, (ROOT.joinpath(*name.split('.'))).is_dir()
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                self.imports.update({a.asname: a.name for a in n.names if a.asname})
            elif isinstance(n, ast.ImportFrom):
                parts = name.split('.') if package else name.split('.')[:-1]
                base = '.'.join([*parts[:len(parts) - n.level + 1], *filter(None, [n.module])]) if n.level else n.module
                self.imports.update({a.asname or a.name: f'{base}.{a.name}' for a in n.names})


@lru_cache(maxsize=None)
def unchanged(name):
    text = source(name) if name.startswith(('apps.', 'packages.')) else None
    return Module(name, text) if text is not None else None


def stored_codes(changed=None):
    """{code: the function that raises or stores it} for the two job kinds; `changed` replaces a module's source."""
    replaced = {name: Module(name, text) for name, text in (changed or {}).items()}

    def module(name):
        return replaced.get(name) or unchanged(name)

    def resolve(target):
        for _ in range(8):  # a name imported again by the module it came from
            owner, _, name = target.rpartition('.')
            home = module(owner) if owner else None
            if home is None:
                return None
            if name in home.functions or name in home.constants:
                return home, name
            if name not in home.imports:
                return None
            target = home.imports[name]
        return None

    def value(node, home):
        """A code written here, or the constant that holds it."""
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in home.imports:
            found = resolve(f'{home.imports[node.value.id]}.{node.attr}')
        elif isinstance(node, ast.Name):
            found = (home, node.id) if node.id in home.constants else resolve(home.imports.get(node.id, ''))
        else:
            return None
        return found[0].constants.get(found[1]) if found else None

    found, queue = {}, list(STARTS)
    seen = set(queue)
    while queue:
        at = queue.pop()
        home, name = module(at.rpartition('.')[0]), at.rpartition('.')[2]
        for node in ast.walk(home.functions[name]):
            named = []
            if isinstance(node, ast.Call):
                called = getattr(node.func, 'id', None) or getattr(node.func, 'attr', '')
                if called in {'Problem', '__init__'} or called.startswith('require') or 'refus' in called:
                    named = [part for argument in (*node.args, *(k.value for k in node.keywords)) for part in ast.walk(argument)]
                else:
                    named = [k.value for k in node.keywords if k.arg == 'error_code']
            elif home.name.startswith('apps.worker.') and isinstance(node, ast.Constant) and '_' in str(node.value):
                named = [node]
            for part in named:
                code = value(part, home)
                if isinstance(code, str) and CODE.fullmatch(code):
                    found.setdefault(code, at)
            target = None
            if isinstance(node, ast.Name):
                target = f'{home.name}.{node.id}' if node.id in home.functions else home.imports.get(node.id)
            elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in home.imports:
                target = f'{home.imports[node.value.id]}.{node.attr}'
            reached = resolve(target) if target else None
            if reached and reached[1] in reached[0].functions:
                there = f'{reached[0].name}.{reached[1]}'
                if there not in seen and not there.startswith(OTHER_WORK) and not there.startswith('packages.contracts.'):
                    seen.add(there)
                    queue.append(there)
    return {code: where for code, where in found.items() if code not in OTHER_KINDS}


def test_every_code_a_run_or_rota_check_can_store_has_its_advice():
    found = stored_codes()
    listed = {code for code in s.JOB_STOPS['generation'] if code and code.isupper()}
    assert not {code: where for code, where in found.items() if code not in listed}, \
        'add each code to _JOB_STOPS in packages/contracts/schemas.py: run it again, do something first, or report it'
    assert not listed - found.keys(), 'no run or rota check can store these codes any more'


def test_a_new_refusal_on_the_way_to_a_run_or_a_check_is_found():
    """The search itself: a code added deep in a run's preparation or in a check's inputs does not go unseen."""
    changed = {}
    for module, function, code in (('apps.api.services.planning_groups', 'def guard_generation(', 'NEW_RUN_CODE'),
                                   ('apps.api.services.planning', 'def revalidate(', 'NEW_CHECK_CODE')):
        text = source(module)
        body = text.index('\n    ', text.index(':\n', text.index(')', text.index(function))))
        changed[module] = f"{text[:body]}\n    require(True, '{code}', 'x'){text[body:]}"
    assert {'NEW_RUN_CODE', 'NEW_CHECK_CODE'} <= stored_codes(changed).keys()


@pytest.mark.parametrize('kind,at_once,after', [('generation', 'Run it again', 'then run auto-schedule again'),
                                                ('validation', 'Check again', 'then check again')])
def test_each_advice_says_what_happened_whether_anything_changed_and_what_to_do(kind, at_once, after):
    for code, stop in s.JOB_STOPS[kind].items():
        what, then = stop['what'], stop['next']
        # A lost answer may be the one to a save of the job's own record: only the rota is known to be as it was.
        unsure = s.UNAVAILABLE_OUTCOME.get(code) == 'unknown'
        assert what.endswith('the rota was not changed.' if unsure else ('nothing was changed.', 'its result was not used.')), code
        assert what.count('.') == 1, code
        assert not re.search(r'[{}]|error|code|worker|lease|baseline_|solver', what + then), code  # words for people
        if stop['advice'] == 'report':
            assert then.startswith('Report the problem.') and 'the same result' in then, code
        else:
            assert 'the same result' not in then, code
            assert then.startswith(at_once) if stop['advice'] == 'run_again' else after in then, code
    assert s.job_stop(kind, 'RuntimeError')['advice'] == s.job_stop(kind, 'A_CODE_NOT_LISTED')['advice'] == 'report'


def test_the_examples_the_advice_was_decided_on():
    def advice(code):
        return s.job_stop('generation', code)['advice']
    assert advice('STALE_SCHEDULER') == advice('WORKER_LEASE_EXPIRED') == 'run_again'
    assert advice('WORKER_ATTEMPTS_USED') == advice('ACCESS_REVOKED') == advice('SOLVER_RULE_INCOMPATIBLE') == advice('BASELINE_INVALID') == 'do_first'
    assert advice('implementation_error') == 'report'
    # The fault a run's result names repeats, however its worker ended.
    assert s.job_stop_code('WORKER_LEASE_EXPIRED', 'implementation_error') == 'implementation_error'
    assert s.job_stop_code('STALE_SCHEDULER', 'candidate_feasible') == 'STALE_SCHEDULER'


class Lost(Exception):
    def __init__(self, sqlstate=None, words='server closed the connection unexpectedly'):
        super().__init__(words)
        self.sqlstate = sqlstate


@pytest.mark.parametrize('failure,code', [
    (OperationalError('SELECT 1', None, Lost()), 'DATABASE_UNAVAILABLE'),
    (OperationalError('SELECT 1', None, Lost('57014', 'canceling statement due to statement timeout')), 'DATABASE_UNAVAILABLE'),
    (PoolTimeout('no connection was free'), 'DATABASE_UNAVAILABLE'),
    (OperationalError('SELECT 1', None, Lost(words='no such table: jobs')), 'OperationalError'),
    (IntegrityError('INSERT', None, Lost('23505', 'duplicate key')), 'IntegrityError'),
    (Problem(409, 'STALE_INPUTS', 'Synthetic refusal'), 'STALE_INPUTS'),
    (RuntimeError('Synthetic fault'), 'RuntimeError'),
])
def test_a_failure_is_stored_by_a_code_that_can_be_told_apart(failure, code):
    """SQLAlchemy's own `code` names a page of its manual, or nothing at all: neither says what stopped the job."""
    assert failure_code(failure) == code


@pytest.mark.parametrize('kind', ['generation', 'validation'])
def test_a_database_that_does_not_answer_stops_the_job_and_says_run_it_again(h, monkeypatch, kind):
    """A pool timeout has no code of its own: it was stored as no failure at all."""
    from apps.worker import main as worker
    from apps.api.services import planning
    w = h.workspace()
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': kind}, revision=w['revision'])['job']

    def unavailable(*_args, **_kwargs):
        raise PoolTimeout('no connection was free')
    monkeypatch.setattr(*((worker, 'prepare_deferred_generation') if kind == 'generation' else (planning, 'revalidate')), unavailable)
    assert worker.process_one(h.app.state.engine)
    detail = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert (detail['status'], detail['error_code']) == ('failed', 'DATABASE_UNAVAILABLE')
    assert detail['recovery']['action'] == 'run_again'
    assert detail['recovery']['message'] == s.job_stop(kind, 'DATABASE_UNAVAILABLE')['message']


def test_a_database_that_does_not_answer_as_a_run_finishes_costs_the_run_nothing(h, monkeypatch):
    """The search has ended and its result is there, so it waits for the database while the lease lasts (issue 4750).

    Until then such a run failed with DATABASE_UNAVAILABLE. That came with a change of the stored code only (#4110: before,
    it was the name of the exception), not from a limit of the lease or of the result."""
    from apps.worker import main as worker
    w = h.workspace()
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'}, revision=w['revision'])['job']
    prepare, unavailable = worker.prepare_generation_finish, [PoolTimeout('no connection was free')]

    def once_unavailable(*args, **kwargs):
        if unavailable:
            raise unavailable.pop()
        return prepare(*args, **kwargs)
    monkeypatch.setattr(worker, 'prepare_generation_finish', once_unavailable)
    assert h.process_jobs()
    detail = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert not unavailable and (detail['status'], detail['error_code']) == ('succeeded', None)
