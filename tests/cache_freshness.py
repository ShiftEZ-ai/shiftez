"""A remembered answer is never out of date: the reads that use a cache, and how to compare them warm and cold (Refs #1227).

`Freshness.after(change)` reads every cached answer, makes the change, reads all of them again with the caches still
warm, sets every cache aside and reads once more. The last answers are the truth; the others must equal them. A warm read
sends the ETag it got before the change: with 304 the reader keeps the old answer, so the old one must still be true.

Three lists live here, each next to a check in test_cache_freshness_guards.py that fails when something is missing:
- EMPTIED and NOT_AN_ANSWER: every server cache declared in packages/contracts/tenancy.py CACHES
  (scripts/check_tenancy.py fails for an undeclared one);
- READS and NOT_READ: every route that answers from a cache or with an ETag;
- MOVES_WITH_TIME and NOT_CONTENT: the fields left out of a comparison, each with its reason."""
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
from importlib import import_module
import inspect
import json
import re

from sqlalchemy import delete, event, insert, select

from apps.api import models as m
from packages.contracts.tenancy import CACHES
from packages.domain import time as domain_time

# ---- The caches ----

PACKAGES = {'api': 'apps.api', 'worker': 'apps.worker', 'domain': 'packages.domain', 'contracts': 'packages.contracts'}
BY_WHOLE_INPUT = 'Keyed by all of its arguments or a digest of the complete input, so no revision can be missing'
ONLY_WHILE_BUILDING = 'Holds builds in progress and is empty between requests'

# Every cache of answers, emptied before the cold read. The value says why test_the_reads_fill_every_cache cannot see it
# filled; None: it must be full after the reads, or they would prove nothing about it.
EMPTIED = {
    'api/main:list_cache': None,
    'api/services/bulk_selection:_ROWS_CACHE': None,
    'api/services/fairness:_department_data_cache': None,
    'api/services/fairness:_eligibility_cache': None,
    'api/services/fairness:_goals_building': ONLY_WHILE_BUILDING,
    'api/services/fairness:_department_data_building': ONLY_WHILE_BUILDING,
    'api/services/fairness:_eligibility_building': ONLY_WHILE_BUILDING,
    'api/services/home:_HOME_CACHE': 'Only for a department without a rota: test_home_of_a_department_without_a_rota',
    'api/services/issues:PLANS': BY_WHOLE_INPUT,
    'api/services/rule_catalogue:_catalogue_cache': None,
    'api/services/rule_catalogue:_catalogue_building': ONLY_WHILE_BUILDING,
    'api/services/rule_catalogue:_baseline_catalogue_cache': None,
    'api/services/rule_masks:_MASKS': None,
    'api/services/schedule_view:_summaries': None,
    'api/services/schedule_view:_schedule_etags': None,
    'api/services/schedule_view:_operational_cache': None,
    'api/services/staffing:_WHY_SOURCE_CACHE': None,
    'api/services/staffing:_WHY_RESULT_CACHE': None,
    'api/services/workspace_reads:_SHARED_INPUTS_CACHE': None,
    **dict.fromkeys(('domain/conditions:_bucket_descriptor', 'domain/conditions:_bucket_tree', 'domain/date_sets:_resolved_entry',
                     'domain/participation:_cached_presence_intervals', 'domain/rule_lines:_valid', 'domain/rule_lines:_sources',
                     'domain/rule_lines:_expanded'), BY_WHOLE_INPUT),
    **{f'projection:{kind}': None for kind in (
        'fairness_eligible', 'fairness_goals', 'fingerprint', 'generation_defaults', 'home', 'publication_coverage',
        'requests', 'review_currency', 'rule_catalogue', 'rule_map', 'score_review', 'stored_check', 'summary_check')},
    'projection:workspace_score': 'Only for a rota whose last check covered one edit: test_the_score_of_a_partly_checked_rota',
    'projection:feasibility_fingerprint': 'Read by rule activation, which recomputes it in the writing transaction',
    'projection:warm': 'A receipt of the background warmer; no answer is read from it',
}

# A server cache that holds no answer about a department's data.
NOT_AN_ANSWER = {
    'api/oidc:_JWKS_CACHE': 'Public keys of the sign-in provider, with their own expiry',
    **dict.fromkeys(('api/live:_events', 'api/live:_waiters', 'api/live:_versions', 'api/live:_changes'),
                    'Wakes open pages; they then read the answers checked here'),
    'api/services/duty_reminders:_positions': 'Where the next reminder poll resumes',
    **{name: 'When this process last did a periodic task' for name in CACHES if name.startswith('worker/main:')},
    **{name: 'Database structure and connection state' for name in CACHES
       if name.startswith(('api/db:', 'api/schema:', 'api/serialization:', 'api/services/catalogue:'))},
    **{name: 'Built from the code, the same for every department' for name in CACHES
       if name.startswith(('contracts/', 'api/workspace_baselines:')) or name in {
           'domain/conditions:_is_date_field', 'domain/rule_lines:_defaults'}},
    **{name: 'Calendar arithmetic: the arguments are the whole input' for name in CACHES
       if name.startswith(('domain/time:', 'domain/validation:'))},
}
# Kept by one database session, which ends with its request, or by the browser.
NOT_ON_THE_SERVER = ('session:', 'web/')


def closure(app, name):
    """A cache that create_app() keeps in a closure, found through the routes that use it."""
    seen, waiting = set(), [route.endpoint for route in app.routes if inspect.isfunction(getattr(route, 'endpoint', None))]
    while waiting:
        function = waiting.pop()
        if id(function) in seen:
            continue
        seen.add(id(function))
        for free, cell in zip(function.__code__.co_freevars, function.__closure__ or ()):
            if free == name:
                return cell.cell_contents
            if inspect.isfunction(cell.cell_contents):
                waiting.append(cell.cell_contents)
    raise AssertionError(f'No route of this app uses {name}')


def held(app, name):
    """The object behind a declared process cache: a mapping, or a function with an lru_cache."""
    path, _, attribute = name.partition(':')
    if name == 'api/main:list_cache':
        return closure(app, attribute)
    package, _, module = path.partition('/')
    return getattr(import_module(f"{PACKAGES[package]}.{module.replace('/', '.')}"), attribute, None)


def empty(world):
    """Forget every remembered answer, in this process and in the database."""
    for name in EMPTIED:
        if not name.startswith('projection:') and (cache := held(world.api.app, name)) is not None:
            cache.cache_clear() if hasattr(cache, 'cache_clear') else cache.clear()
    with world.owner.begin() as db:
        db.execute(delete(m.WorkspaceReadProjection))


@contextmanager
def set_aside(world):
    """Nothing is remembered inside; afterwards everything is again, as if the reads inside had come from another process.

    A revision that repeats an earlier number finds the earlier entry only while that entry is still there."""
    table = m.WorkspaceReadProjection.__table__
    caches = [cache for name in EMPTIED if not name.startswith('projection:')
              and hasattr(cache := held(world.api.app, name), 'items')]
    entries = [list(cache.items()) for cache in caches]
    with world.owner.connect() as db:
        rows = [dict(row) for row in db.execute(select(table)).mappings()]
    empty(world)
    try:
        yield
    finally:
        empty(world)
        for cache, kept in zip(caches, entries):
            cache.update(kept)
        if rows:
            with world.owner.begin() as db:
                db.execute(insert(table), rows)


def filled(world):
    """The listed caches that remember something now."""
    with world.owner.connect() as db:
        found = {f'projection:{kind}' for kind in db.scalars(select(m.WorkspaceReadProjection.kind).distinct())}
    for name in EMPTIED:
        if not name.startswith('projection:') and (cache := held(world.api.app, name)) is not None:
            if cache.cache_info().currsize if hasattr(cache, 'cache_info') else len(cache):
                found.add(name)
    return found


# ---- The reads ----

WINDOW = {'start': '2026-09-28', 'end': '2026-11-30'}
PLANNER, STAFF = 'coordinator', 'staff'


@dataclass(frozen=True)
class Read:
    route: str
    readers: tuple = (PLANNER,)
    params: dict = field(default_factory=dict)
    body: object = None  # (facts of the record) -> JSON body, for a read sent as POST
    each: str = 'department'  # one request per 'workspace', 'publication' or 'person', or one for the department

    @property
    def path(self):
        return self.route.partition(' ')[2]


def session_body(facts):
    return {'shift': {**facts['shift'], 'participants': []}, 'shift_id': facts['shift_id'], 'person_ids': []}


def why_body(facts):
    return {'workspace_id': facts['workspace_id'], 'expected_revision': facts['workspace_revision'], 'shift_ids': [facts['shift_id']]}


def bulk(collection, sort):
    return Read('POST /api/bulk/rows', body=lambda facts: {'selection': {'collection': collection}, 'sort': [{'field': sort}]})


READS = (
    Read('GET /api/schedule/days', (PLANNER, STAFF), WINDOW),
    Read('GET /api/schedule/days', (STAFF,), {**WINDOW, 'include_colleagues': 'true'}),
    Read('GET /api/schedule/sessions', (PLANNER, STAFF), WINDOW),
    Read('GET /api/calendar', (PLANNER, STAFF), {'start': '2026-10-01', 'end': '2026-11-01'}),
    Read('GET /api/catalogues', (PLANNER, 'approver', 'admin')),
    Read('GET /api/catalogues', (PLANNER,), {'counts_only': 'true'}),
    Read('GET /api/rules/catalogue', (PLANNER, 'approver'), {'version': '2'}),
    Read('GET /api/rules/catalogue', (PLANNER,), {'version': '2'}, each='workspace'),
    Read('GET /api/workspaces', (PLANNER, 'approver'), {'include_archived': 'true'}),
    Read('GET /api/home', (PLANNER, STAFF, 'approver')),
    Read('GET /api/requests/all', (PLANNER, STAFF)),
    Read('GET /api/jobs'),
    Read('GET /api/jobs', each='workspace'),
    Read('GET /api/fairness/goals', (PLANNER, STAFF)),
    Read('GET /api/fairness/goals', each='workspace'),
    Read('GET /api/fairness/exposure', (PLANNER, STAFF)),
    Read('GET /api/fairness/distribution', (PLANNER, STAFF)),
    Read('GET /api/people/{person_id}/card', (PLANNER, STAFF), each='person'),
    Read('GET /api/people/{person_id}/workload', each='person'),
    bulk('people', 'display_name'),
    bulk('policies', 'name'),
    bulk('sessions', 'start'),
    Read('GET /api/workspaces/{workspace_id}', (PLANNER, 'approver'), each='workspace'),
    Read('GET /api/workspaces/{workspace_id}', params={'view': 'compact'}, each='workspace'),
    Read('GET /api/workspaces/{workspace_id}/parts', params={**WINDOW, 'part': 'shifts'}, each='workspace'),
    Read('GET /api/workspaces/{workspace_id}/fix-list', each='workspace'),
    Read('GET /api/workspaces/{workspace_id}/summary', each='workspace'),
    Read('GET /api/workspaces/{workspace_id}/summary', params={'view': 'causes'}, each='workspace'),
    Read('GET /api/workspaces/{workspace_id}/rule-map', (PLANNER, 'approver'), each='workspace'),
    Read('GET /api/workspaces/{workspace_id}/score-review', each='workspace'),
    Read('GET /api/workspaces/{workspace_id}/shifts/{shift_id}/rules', each='workspace'),
    Read('POST /api/workspaces/{workspace_id}/lead-context', body=session_body, each='workspace'),
    Read('POST /api/planner/why', body=why_body, each='workspace'),
    Read('GET /api/publications/{publication_id}', (PLANNER, STAFF), each='publication'),
    Read('GET /api/publications/{publication_id}/coverage', (PLANNER, STAFF), each='publication'),
)

FILE_BY_CONTENT = 'The address or the ETag is a hash of the file itself'
NOT_READ = {
    'GET /api/branding/images/{image_id}': FILE_BY_CONTENT,
    'GET /api/pwa/icons/{artifact_id}.png': FILE_BY_CONTENT,
    'GET /api/pwa/manifest.webmanifest': FILE_BY_CONTENT,
    'GET /assets/manifest.webmanifest': FILE_BY_CONTENT,
    'GET /calendar/{token}.ics': 'The feed is built on every request and its ETag is a hash of the bytes',
    'GET /api/workspaces/{workspace_id}/review': 'The same handler as GET /api/workspaces/{workspace_id}',
    'GET /api/bulk/rows': 'The same reader as POST /api/bulk/rows',
}
USES_A_CACHE = re.compile(r'conditional_response|conditional_json|cached_department|cached_projection|cached_shared_inputs|'
                          r'\bcached\(|revision_etag|ETag|[Ii]f-[Nn]one-[Mm]atch')


def cached_routes(app):
    """Every route whose handler names a cache helper or an ETag."""
    return {f'{method} {route.path}' for route in app.routes if inspect.isfunction(getattr(route, 'endpoint', None))
            and USES_A_CACHE.search(inspect.getsource(route.endpoint)) for method in route.methods - {'HEAD', 'OPTIONS'}}


# ---- Comparing ----

# Left out of a comparison: these say when the answer was made, and a reader with a 304 keeps an earlier one.
MOVES_WITH_TIME = {
    'as_of': 'The instant the current warnings were read',
    'checked_at': 'A read that works out a missing check itself puts its own instant here; the findings are compared',
    'evaluated_at': 'The same instant in the stored form of a check',
    'elapsed_ms': 'How long the rule map took to build',
    'correlation_id': 'The number of the request, in a refusal',
}


def settled(value):
    if isinstance(value, dict):
        return {key: settled(item) for key, item in value.items() if key not in MOVES_WITH_TIME}
    return [settled(item) for item in value] if isinstance(value, list) else value


def difference(warm, cold, path='$'):
    """The first few places where two answers differ, without the rest of them."""
    if type(warm) is not type(cold):
        return [f'{path}: remembered {str(warm)[:80]!r}, now {str(cold)[:80]!r}']
    if isinstance(warm, dict):
        found = []
        for key in sorted(warm.keys() | cold.keys()):
            if key not in warm or key not in cold:
                found.append(f"{path}.{key}: only in the {'remembered' if key in warm else 'current'} answer")
            else:
                found += difference(warm[key], cold[key], f'{path}.{key}')
        return found[:6]
    if isinstance(warm, list):
        found = [] if len(warm) == len(cold) else [f'{path}: remembered {len(warm)} rows, now {len(cold)}']
        for index, (left, right) in enumerate(zip(warm, cold)):
            found += difference(left, right, f'{path}[{index}]')
        return found[:6]
    return [] if warm == cold else [f'{path}: remembered {str(warm)[:80]!r}, now {str(cold)[:80]!r}']


class _Held:
    """Stands in for the clock's offset: whatever the machine clock says, now() is this instant."""

    def __init__(self, instant):
        self.instant = instant

    def __radd__(self, _machine):
        return self.instant


@contextmanager
def clock_at(instant=None):
    """Hold the one clock of the app still, so that the same read twice gives the same answer."""
    instant, before = instant or domain_time.now(), domain_time._offset
    domain_time._offset = _Held(instant)
    try:
        yield instant
    finally:
        domain_time._offset = before


SHIFT_INPUT = ('assignment_type_id', 'location_id', 'start', 'end', 'attributes')
MOST = 2  # rotas and publications read per department: the newest ones and the standing one; and people


class Freshness:
    """`world` is a CommandWorld. `readers` renames the roles, to read the same answers from another department."""

    def __init__(self, world, *, department=None, readers=None):
        self.world, self.department, self.readers = world, department or world.setup.seed['department_id'], readers or {}
        self.targets = self._targets()
        self.known = None  # the answers a reader has on the screen
        self.seen = {}  # read -> ETag -> the answer it stood for, over all steps

    def _targets(self):
        with self.world.owner.connect() as db:
            W, P = m.Workspace.__table__, m.Publication.__table__
            workspaces = db.scalars(select(W.c.id).where(W.c.department_id == self.department)
                                    .order_by(W.c.created_at.desc(), W.c.id).limit(MOST)).all()
            publications = db.scalars(select(P.c.id).where(P.c.department_id == self.department)
                                      .order_by(P.c.created_at.desc(), P.c.id).limit(MOST)).all()
            M = m.Membership.__table__
            people = db.scalars(select(M.c.person_id).distinct().where(M.c.department_id == self.department)
                                .order_by(M.c.person_id).limit(MOST)).all()
            standing = self.world.setup.seed.get('standing', {}) if self.department == self.world.setup.seed['department_id'] else {}
            workspaces = list(dict.fromkeys([*workspaces, *standing.get('workspaces', ())]))
            publications = list(dict.fromkeys([*publications, *standing.get('publications', ())]))
            shifts = {}
            S = m.Shift.__table__
            for workspace in workspaces:
                shifts[workspace] = db.scalar(select(S.c.id).where(S.c.workspace_id == workspace).order_by(S.c.start, S.c.id).limit(1))
        return {'department': [{}], 'workspace': [{'workspace_id': ident, 'shift_id': shifts[ident]} for ident in workspaces],
                'publication': [{'publication_id': ident} for ident in publications],
                'person': [{'person_id': ident} for ident in people]}

    def _facts(self, target):
        """What a POST read has to name: the rota's current revision and one saved session."""
        with self.world.owner.connect() as db:
            workspace = db.execute(select(m.Workspace.__table__.c.revision).where(m.Workspace.__table__.c.id == target['workspace_id'])).first()
            S, SS = m.Shift.__table__, m.ShiftService.__table__
            row = db.execute(select(S).where(S.c.id == target['shift_id'])).mappings().first()
            services = db.scalars(select(SS.c.service_id).where(SS.c.shift_id == target['shift_id']).order_by(SS.c.service_id)).all()
        if workspace is None or row is None:
            return None
        shift = {key: domain_time.aware(row[key]).isoformat() if key in ('start', 'end') else row[key] for key in SHIFT_INPUT}
        return {**target, 'workspace_revision': workspace.revision, 'shift': {**shift, 'service_ids': services}}

    def requests(self):
        for read in READS:
            for target in self.targets[read.each]:
                if '{shift_id}' in read.path and not target.get('shift_id'):
                    continue
                for reader in read.readers:
                    params = dict(read.params)
                    if read.each == 'workspace' and '{workspace_id}' not in read.path and read.body is None:
                        params['workspace_id'] = target['workspace_id']
                    name = ' '.join([reader, read.route, *(f'{key}={value}' for key, value in sorted({**params, **target}.items()))])
                    yield name, read, reader, target, params

    def answers(self, known=None):
        """Every read's (status, body, ETag). `known`: the answers a reader already has, whose ETags are sent along."""
        found = {}
        for name, read, reader, target, params in self.requests():
            client = self.world.client(self.readers.get(reader, reader))
            headers = {}
            if read.body is not None:
                facts = self._facts(target) if target else {}
                if facts is None:
                    continue
                reply = client.post(read.path.format(**target), headers={'origin': self.world.api.settings.public_origin,
                    'x-csrf-token': client.cookies['rota_csrf']}, json=read.body(facts))
            else:
                if known and (tag := known.get(name, (None,) * 3)[2]):
                    headers['if-none-match'] = tag
                reply = client.get(read.path.format(**target), params=params, headers=headers)
            if reply.status_code == 304:
                found[name] = known[name]
                continue
            assert reply.status_code < 500, (name, reply.status_code, reply.text[:300])
            body = json.loads(reply.content) if reply.content else None
            found[name] = reply.status_code, body, reply.headers.get('etag')
        return found

    def warm(self):
        with clock_at():
            self._remember(self.answers())
        return self.known

    def _remember(self, answers):
        self.known = answers
        for name, (_status, body, tag) in answers.items():
            if tag:
                self.seen.setdefault(name, {}).setdefault(tag, body)

    def compare(self, instant=None):
        """What the remembered answers get wrong now, one line per read. Afterwards the caches are as warm as before."""
        with clock_at(instant):
            warm = self.answers(self.known)
            with set_aside(self.world):
                cold = self.answers()
        problems = []
        for name, (status, body, tag) in cold.items():
            if name not in warm:
                continue
            old, current = warm[name], settled(body)
            found = ([f'status {old[0]} remembered, {status} now'] if old[0] != status
                     else difference(settled(old[1]), current))
            if found:
                how = '304 for an answer that changed' if old is self.known.get(name) else 'an old answer'
            elif tag in self.seen.get(name, {}) and (found := difference(settled(self.seen[name][tag]), current)):
                how = 'the ETag of an earlier, different answer'
            if found:
                problems.append(f'{name}: {how}: ' + '; '.join(found))
        self._remember(warm)
        return problems

    def after(self, change, what='the change'):
        """Make the change and require that no answer is out of date. Further steps keep everything read so far."""
        if self.known is None:
            self.warm()
        result = change()
        problems = self.compare()
        assert not problems, '\n'.join([f'after {what}:', *problems])
        return result


# ---- A rota's revision rises with its content ----

# Columns of a rota that may change while its revision stays, each with its reason.
NOT_CONTENT = {
    'revision': 'It is what the content is compared with',
    'validation': 'A background check stores its result without an edit; every reader adds that check\'s own stamp',
}


def rotas(connection):
    """Each visible rota's revision and a digest of its sessions, assignments, services and own settings."""
    parts = {}

    def add(workspace, kind, row):
        parts.setdefault(workspace, []).append(kind + json.dumps([[key, value] for key, value in row.items()], default=str))

    W, S, A, SS = (cls.__table__ for cls in (m.Workspace, m.Shift, m.Assignment, m.ShiftService))
    revisions = {}
    for row in connection.execute(select(W)).mappings():
        revisions[row['id']] = row['revision']
        add(row['id'], 'rota', {key: value for key, value in row.items() if key not in NOT_CONTENT})
    owner = {}
    for row in connection.execute(select(S)).mappings():
        owner[row['id']] = row['workspace_id']
        add(row['workspace_id'], 'session', {key: value for key, value in row.items() if key != 'revision'})
    for kind, table in (('assignment', A), ('service', SS)):
        for row in connection.execute(select(table)).mappings():
            if row['shift_id'] in owner:
                add(owner[row['shift_id']], kind, {key: value for key, value in row.items() if key != 'revision'})
    return {ident: (revision, hashlib.sha256('\n'.join(sorted(parts[ident])).encode()).hexdigest())
            for ident, revision in revisions.items()}


@contextmanager
def revisions_rise(world, what):
    """Within every transaction that changes a rota's content, the rota's revision rises too."""
    engines = {world.api.app.state.engine, world.owner}  # requests, and the worker or a case's own set-up
    with world.owner.connect() as db:
        known = rotas(db)
    problems = []

    def committing(connection):
        for ident, (revision, content) in rotas(connection).items():
            if ident in known and content != known[ident][1] and revision <= known[ident][0]:
                problems.append(f'{what}: rota {ident} changed and stayed at revision {revision}')
            elif ident in known and revision < known[ident][0]:
                problems.append(f'{what}: rota {ident} went back from revision {known[ident][0]} to {revision}')
            known[ident] = revision, content

    for engine in engines:
        event.listen(engine, 'commit', committing)
    try:
        yield
    finally:
        for engine in engines:
            event.remove(engine, 'commit', committing)
    with world.owner.connect() as db:
        stored = rotas(db)
    assert not problems, '\n'.join(problems)
    unseen = [ident for ident, state in stored.items() if ident in known and state != known[ident]]
    assert not unseen, f'{what}: rotas changed outside the watched transactions: {unseen}'

