"""One valid request, refused for everyone who may not make it and then accepted (Refs #109).

Shared by the command sweep and the write route sweep; each supplies the request and its expected answers."""
import copy
from dataclasses import dataclass, field
import os
import re
import uuid

import pytest
from sqlalchemy import String, literal, select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .api_command_world import LOCAL, NONMEMBER, SCOPES, postgres_worlds, sqlite_worlds
from .api_security_support import NON_DATA_MUTATION_TABLES

NOT_FOUND = (404, 'NOT_FOUND')
STALE_REVISION = (409, 'STALE_REVISION')
DONE = (200, None)
# An answer that is a success without an effect still keeps its receipt.
RECEIPTS = {'command_receipts'}
# A refused attempt may be written to the caller's own security audit, with its place in the insertion order.
ATTEMPT_RECORDS = {'audit_events', 'record_insertions'}
REVISION_FIELDS = ('revision', 'expected_revision', 'department_revision', 'other_expected_revision', 'profile_revision',
                   'earlier_revision', 'later_revision')


@dataclass
class Expected:
    """The reviewed answers for one request, where they differ from the usual ones."""
    allowed: frozenset  # every other role gets `role_refusal`
    role_refusal: tuple = (403, 'FORBIDDEN')
    together: bool = False  # it takes all of `allowed` at once: each of them alone is refused as well
    own_scope: dict | None = None  # it names no stored record: a neighbour's answer in its own department, 200 by default
    keeps_text: bool = False  # it does name records, but only keeps them as text in the caller's own unapplied draft
    installation: bool = False  # it changes what every organisation on the deployment shares, so it has no neighbour
    # scope, or scope:admin where an administrator there gets another answer -> answer, 404 NOT_FOUND by default.
    # A success must have no effect here.
    neighbours: dict = field(default_factory=dict)
    # table -> the other organisation's answer when only this department's record in that table is left in the request
    single: dict = field(default_factory=dict)
    stand_ins: dict = field(default_factory=dict)  # table -> ids of the other organisation that fit this request
    colleague: tuple | None = NOT_FOUND  # the same role on somebody else's own record; None: it is addressed to them too
    stale: tuple | None = STALE_REVISION  # None: this request deliberately takes no revision
    reads: bool = False  # it stores nothing, so every other role the table allows can make it too
    limited: frozenset = frozenset()  # allowed roles that this particular request is not for
    csrf: bool = True  # a read sent as POST needs no token


def older(value):
    """The payload as it reads when every record it names has another revision."""
    if isinstance(value, dict):
        return {key: type(item)(int(item) + 1) if key in REVISION_FIELDS and isinstance(item, (int, str)) else older(item)
                for key, item in value.items()}
    return [older(item) for item in value] if isinstance(value, list) else copy.copy(value)


def outcome(reply):
    if reply.status_code < 300:
        return DONE
    return reply.status_code, reply.json()['error']['code'] if reply.content else None


def headers(world, client, csrf=True):
    token = getattr(client, 'cookies', {}).get('rota_csrf', '') if csrf else ''
    return {'origin': world.api.settings.public_origin, 'x-csrf-token': token, 'idempotency-key': str(uuid.uuid4())}


def roles_of(world, username):
    with transaction(world.owner) as db:
        return set(db.scalars(select(m.RoleBinding.role).where(m.RoleBinding.revoked.is_(False),
            m.RoleBinding.identity_id == world.setup.seed['identities'][username],
            m.RoleBinding.department_id == world.setup.seed['department_id'])))


def named_records(world, request):
    """The stored records a request names, by id; a fresh id the client made up for a new line names nothing."""
    ids = set(re.findall(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', str(request)))
    if not ids:
        return {}
    with world.owner.connect() as db:
        return {found: table for table in m.Base.metadata.tables.values()
                if 'id' in table.columns and isinstance(table.columns.id.type, String)
                for found in db.scalars(select(table.columns.id).where(table.columns.id.in_(ids)))}


def names_here(world):
    """The people of this department: no answer to somebody else may name one."""
    with transaction(world.owner) as db:
        return list(db.scalars(select(m.Person.display_name).where(m.Person.id.in_(world.setup.seed['people']))))


def stored(world):
    """Every record by table, with the scope that owns it, and which sessions have been ended.

    Sign-in counters and a session's other columns move with each request, refused ones included."""
    records = {}
    with world.owner.connect() as db:
        for name, table in m.Base.metadata.tables.items():
            if name in NON_DATA_MUTATION_TABLES:
                continue
            columns = table.columns
            owner = next((columns[key] for key in ('department_id', 'organisation_id') if key in columns),
                         columns.id if name == 'organisations' else literal(None))
            records[name] = sorted((str(row[0]), repr(row[1:])) for row in db.execute(select(owner, *columns)))
        ended = db.scalars(select(m.Session.id).where(m.Session.revoked.is_(True)).order_by(m.Session.id)).all()
    return {**records, 'ended sessions': [('None', session) for session in ended]}


def changed(before, after, ignored=frozenset(), owners=None):
    """The tables that differ, for every record or for those of the given departments and organisations."""
    def rows(records):
        return records if owners is None else [row for row in records if row[0] in owners]
    return sorted(table for table in before if table not in ignored and rows(before[table]) != rows(after[table]))


# The command sweep is split across modules, but each `world()` call still restores a fresh database copy.
# Keep the expensive seeded world shared across those modules without sharing mutable test state.
@pytest.fixture(scope='session', params=['sqlite', pytest.param('postgres', marks=pytest.mark.postgres)])
def worlds(request, tmp_path_factory):
    if request.param == 'sqlite':
        made = sqlite_worlds(tmp_path_factory.mktemp('worlds'), *request.getfixturevalue('database_template'))
    else:
        if os.getenv('ROTA_ALLOW_TEST_ROLES') != 'yes':
            pytest.fail('The production-shaped database role needs ROTA_ALLOW_TEST_ROLES=yes')
        made = postgres_worlds(request.getfixturevalue('postgres_worker_url'), request.getfixturevalue('postgres_template'))
    with made as world:
        yield world


@pytest.fixture
def prepared(worlds, monkeypatch, tmp_path):
    """A case's fresh database with its request built and the remote services it would call replaced."""
    from apps.api.services import branding
    from packages import web_assets
    (tmp_path / 'index.html').write_text('<script type="module" src="/assets/' + 'a' * 64 + '/app.js"></script>', encoding='utf-8')
    monkeypatch.setattr(branding, 'asset_url', lambda name: web_assets.asset_url(name, web=tmp_path))
    with worlds() as world:
        def prepare(build, *args):
            change = build(world.setup, *args)
            for patch in change.patches:
                monkeypatch.setattr(*patch)
            for key, value in change.environ.items():
                monkeypatch.setenv(key, value)
            if world.api is not world.setup:  # deployment settings the case switched on
                for name in vars(world.setup.settings):
                    if name != 'database_url':
                        object.__setattr__(world.api.settings, name, getattr(world.setup.settings, name))
            return world, change
        yield prepare


def stand_ins(world, table, count, given):
    """Records the other organisation has in this table, with their revision, to put in the place of this department's."""
    owners, columns = world.setup.seed['neighbours']['organisation'], table.columns
    if 'department_id' in columns:
        where = columns.department_id == owners['department_id']
    elif 'organisation_id' in columns:
        where = columns.organisation_id == owners['organisation_id']
    else:
        return []
    if table.name in given:
        where = columns.id.in_(given[table.name])
    with world.owner.connect() as db:
        revision = columns.revision if 'revision' in columns else literal(None)
        return db.execute(select(columns.id, revision).where(where).order_by(columns.id).limit(count)).all()


def substitute(value, replaced):
    if isinstance(value, dict):
        return {key: substitute(item, replaced) for key, item in value.items()}
    if isinstance(value, list):
        return [substitute(item, replaced) for item in value]
    return replaced.get(value, value) if isinstance(value, str) else value


def one_foreign_record(world, request, given):
    """The request with only one of this department's records left in it, once for each record it names.

    A request that names several is refused by the first check it meets; these reach the others."""
    tables = {}
    for ident, table in named_records(world, request).items():
        tables.setdefault(table, []).append(ident)
    theirs = {ident: own for table, idents in tables.items() for ident, own in zip(sorted(idents), stand_ins(world, table, len(idents), given))}
    target = request.get('target_id')
    for table, idents in tables.items():
        for ident in sorted(idents):
            others = {key: own.id for key, own in theirs.items() if key != ident}
            if others:
                current = {'expected_revision': theirs[target].revision} if target in others else {}
                yield table.name, {**substitute(request, others), **current}


def neighbours_of(world):
    """Whose records each neighbour owns: the other organisation with its department, or the sibling department."""
    neighbours = world.setup.seed['neighbours']
    return {'organisation': set(neighbours['organisation'].values()), 'sibling': {neighbours['sibling']['department_id']}}


def refuse_then_accept(world, username, request, stale, send, expected):
    """`send(client, request, csrf)` sends `request`; `stale` is the same one against another revision, or None."""
    actor_roles = roles_of(world, username)
    assert actor_roles & expected.allowed, 'the case sends its request as a role the reviewed table does not allow'
    role = sorted(actor_roles & expected.allowed)[0]
    private = names_here(world)
    owner = world.client(username)  # signed in before the first digest
    problems, before = [], stored(world)

    def refused(who, client, answer, value=request, csrf=True):
        reply = send(client, value, csrf)
        if (outcome(reply) if reply.content else (reply.status_code, answer[1])) != answer:  # HEAD has no body to read
            problems.append(f'{who}: {outcome(reply)} instead of {answer}')
        if who not in {'no CSRF token', 'another revision', 'colleague'} and (told := [name for name in private if name in reply.text]):
            problems.append(f'{who}: the answer names {told}')

    # 1. Nobody, a request another site could forge, a former member, and every role the table leaves out.
    refused('signed out', world.anonymous, (401, 'AUTH_REQUIRED'))
    if expected.csrf:
        refused('no CSRF token', owner, (403, 'CSRF_FAILED'), csrf=False)
    refused('former member', world.client(NONMEMBER), (403, 'FORBIDDEN'))
    for other in s.ROLE_NAMES:
        if other not in expected.allowed or expected.together:
            refusal = (403, 'FORBIDDEN') if other == s.BILLING_ROLE and other not in expected.allowed else expected.role_refusal
            refused('role ' + other, world.client(LOCAL + other), refusal)

    # 2. The same role elsewhere, when the request names a record of this department.
    own_scope = expected.own_scope is not None
    if not expected.installation:
        if bool(named_records(world, request)) == (own_scope and not expected.keeps_text):
            problems.append('own_scope belongs to exactly the requests that name no stored record')
        if not own_scope:
            for scope, prefix in SCOPES.items():
                for held in sorted({role, 'admin'} & expected.allowed, key=lambda held: held != role):
                    who = scope if held == role else scope + ':admin'
                    refused(who, world.client(prefix + held), expected.neighbours.get(who, expected.neighbours.get(scope, NOT_FOUND)))
            held = 'admin' if 'admin' in expected.allowed and role != 'staff' else role
            for table, single in one_foreign_record(world, request, expected.stand_ins):
                refused(f'organisation, only {table} foreign', world.client(SCOPES['organisation'] + held),
                        expected.single.get(table, NOT_FOUND), single)
            # 3. A colleague with the same role, for what belongs to one member of staff.
            if role == 'staff' and expected.colleague is not None:
                refused('colleague', world.client(LOCAL + 'staff'), expected.colleague)

    # 4. The rightful actor, with a revision that is not the current one.
    if stale is not None and expected.stale is not None:
        refused('another revision', owner, expected.stale, stale)
    assert not problems, '\n'.join(problems)
    after = stored(world)
    assert changed(before, after, ATTEMPT_RECORDS | RECEIPTS) == [], 'a refused request changed stored records'

    before = after
    reply = send(owner, request, True)
    assert reply.status_code < 300, reply.text
    after = stored(world)
    stores = changed(before, after, ATTEMPT_RECORDS | RECEIPTS)
    assert bool(stores) != expected.reads, f'the accepted request stored {stores}'
    if not expected.installation:
        for scope, owners in neighbours_of(world).items():
            assert changed(before, after, owners=owners) == [], f'the accepted request reached the {scope}'
    if expected.reads:
        turned_away = {other: outcome(got) for other in sorted(expected.allowed - expected.limited)
                       if (got := send(world.client(LOCAL + other), request, True)).status_code >= 300}
        assert not turned_away, f'the reviewed table allows roles the product refuses: {turned_away}'
        if own_scope:
            # Each local refresh adds its own audit row before the neighbours act.
            local = stored(world)
            assert changed(after, local, ATTEMPT_RECORDS) == []
            for owners in neighbours_of(world).values():
                assert changed(after, local, owners=owners) == []
            after = local

    # A request that names nothing here works in the neighbour's own scope and leaves this department alone.
    if own_scope:
        for scope, prefix in SCOPES.items():
            got = outcome(send(world.client(prefix + role), request, True))
            assert got == expected.own_scope.get(scope, DONE), (scope, got)
        assert changed(after, stored(world), owners={world.setup.seed['department_id']}) == [], 'a neighbour changed this department'
    return reply
