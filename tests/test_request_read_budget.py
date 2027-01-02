"""Budgets for the foreground API reads that share the authenticated department."""
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import db as database, main, models as m
from apps.api.db import transaction
from apps.api.services import availability, read_projections, workspace_access
from packages.contracts.schemas import BILLING_ROLE, INSTALLATION_ADMIN_ROLE, DEPARTMENT_MEMBER_ROLES
from . import once_a_minute
from .clock_support import freeze_clock
from .governance_support import identity
from .test_planning_groups_drafts import private


READS = {
    "/api/me": 17,
    "/api/home": 36,
    "/api/workspaces?limit=50": 30,
    "/api/requests/all?for_me=true": 20,
}


def populated_reads(h):
    h.workspace()
    start = datetime(2026, 10, 4, 6, tzinfo=timezone.utc)
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all(m.RequestRecord(
            department_id=h.seed['department_id'], person_id=person, kind='meeting',
            start=start + timedelta(days=index), end=start + timedelta(days=index, hours=1),
            status='submitted', private_reason='Synthetic calendar request', created_by=h.seed['identities']['staff'],
        ) for index in range(5) for person in h.seed['people'][:10])


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_foreground_endpoint_select_budgets(request, backend):
    h = request.getfixturevalue(backend)
    populated_reads(h)
    client = h.client('admin')
    selects = 0

    def count(_connection, _cursor, statement, _parameters, _context, _many):
        nonlocal selects
        if statement.lstrip().upper().startswith('SELECT'):
            selects += 1

    engine = h.app.state.engine
    observed = {}
    once_a_minute.listen(engine, count)
    try:
        for path in READS:
            selects = 0
            assert client.get(path).status_code == 200
            observed[path] = selects
    finally:
        once_a_minute.remove(engine, count)

    assert all(count <= READS[path] for path, count in observed.items()), observed


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_warm_home_and_requests_query_and_criteria_budgets(request, backend, monkeypatch):
    h = request.getfixturevalue(backend)  # before the clock stops: a first use builds the shared template
    freeze_clock(monkeypatch, datetime(2026, 10, 4, tzinfo=timezone.utc))
    populated_reads(h)
    client = h.client('coordinator')
    home, requests = '/api/home', '/api/requests/all'
    assert client.get(home).status_code == 200
    first = client.get(requests)
    assert first.status_code == 200 and first.json()['items']
    counts, badge = requests + '?limit=1&offset=0', requests + '?status=waiting&limit=1'
    for path in (counts, badge):
        assert client.get(path).status_code == 200

    selects = relationship_options = workspace_builds = 0
    tag_queries = []
    make_option = database.with_loader_criteria
    make_workspace = workspace_access._workspace_graph_criteria
    tag = availability.requests_etag

    def count_sql(_conn, _cursor, statement, _parameters, _context, _many):
        nonlocal selects
        selects += statement.lstrip().upper().startswith('SELECT')

    def count_option(*args, **kwargs):
        nonlocal relationship_options
        relationship_options += 1
        return make_option(*args, **kwargs)

    def count_workspace(*args):
        nonlocal workspace_builds
        workspace_builds += 1
        return make_workspace(*args)

    def count_tag(*args):
        before = selects
        value = tag(*args)
        tag_queries.append(selects - before)
        return value

    monkeypatch.setattr(database, 'with_loader_criteria', count_option)
    monkeypatch.setattr(workspace_access, '_workspace_graph_criteria', count_workspace)
    monkeypatch.setattr(availability, 'requests_etag', count_tag)
    engine = h.app.state.engine
    once_a_minute.listen(engine, count_sql)
    try:
        for path, headers, status, budget in (
                (home, {}, 200, 13),
                (requests, {}, 200, 11),
                (counts, {}, 200, 11),
                (badge, {}, 200, 11),
                (requests, {'If-None-Match': first.headers['etag']}, 304, 9)):
            selects = relationship_options = workspace_builds = 0
            assert client.get(path, headers=headers).status_code == status
            assert 0 < selects <= budget, (path, status, selects)
            assert workspace_builds == 1, (path, status, workspace_builds)
            assert relationship_options == 0, (path, status, relationship_options)
    finally:
        once_a_minute.remove(engine, count_sql)
    assert tag_queries == [2, 2, 2, 2]


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_only_fixed_request_pages_persist_and_revalidate_per_reader(request, backend, monkeypatch):
    h = request.getfixturevalue(backend)
    freeze_clock(monkeypatch, datetime(2026, 10, 4, tzinfo=UTC))
    populated_reads(h)
    path = '/api/requests/all'
    coordinator, staff = h.client('coordinator'), h.client('staff')
    team = coordinator.get(path)
    mine = staff.get(path, headers={'If-None-Match': team.headers['etag']})
    assert team.status_code == mine.status_code == 200
    person, other = h.seed['people'][:2]
    assert {row['person_id'] for row in mine.json()['items']} == {person}
    peer = next(row for row in team.json()['items'] if row['person_id'] == other)

    def stored():
        projection = m.WorkspaceReadProjection
        with transaction(h.app.state.engine) as db:
            return db.execute(select(projection.audience, projection.stamp, projection.value)
                              .where(projection.kind == 'requests').order_by(projection.audience)).all()

    assert len(stored()) == 2
    counts = coordinator.get(path, params={'limit': 1, 'offset': 0})
    badge = coordinator.get(path, params={'status': 'waiting', 'limit': 1})
    assert counts.status_code == badge.status_code == 200
    assert counts.json()['items'] == team.json()['items'][:1]
    assert counts.json()['counts'] == team.json()['counts']
    assert badge.json()['counts']['to_decide'] == team.json()['counts']['to_decide']
    initial = stored()
    assert len(initial) == 4
    assert {stamp: value for _, stamp, value in initial} == {
        response.headers['etag']: response.json() for response in (team, mine, counts, badge)}

    for params in (
        {'q': 'meeting'}, {'q': 'no-match'}, {'person_id': person}, {'person_ids': other},
        {'limit': 2}, {'offset': 1}, {'id': peer['id']}, {'type': 'other'}, {'status': 'waiting'},
        {'limit': 1, 'offset': 1}, {'limit': 1, 'status': 'approved'}, {'limit': 1, 'q': 'meeting'},
        {'limit': 1, 'status': 'waiting', 'person_id': other},
        {'sort_by': 'when'}, {'sort_direction': 'desc'}, {'decided': True}, {'for_me': True},
        {'filter': '{"as_of":"2026-10-04"}'},
    ):
        variant = coordinator.get(path, params=params, headers={'If-None-Match': team.headers['etag']})
        assert variant.status_code == 200, params
        if 'id' in params:
            assert variant.json()['item']['id'] == peer['id']
        if params == {'limit': 2}:
            assert variant.json()['items'] == team.json()['items'][:2]
            assert coordinator.get(path, params=params).content == variant.content
        unchanged = coordinator.get(path, params=params, headers={'If-None-Match': variant.headers['etag']})
        assert unchanged.status_code == 304 and unchanged.content == b'', params
        assert unchanged.headers['etag'] == variant.headers['etag']
    assert staff.get(path, params={'id': peer['id']}).status_code == 404
    assert stored() == initial

    monkeypatch.setattr(availability, 'list_all', lambda *a, **kw: pytest.fail('Rebuilt a stored Requests page'))
    defaults = {'limit': 100, 'offset': 0, 'sort_direction': 'asc', 'decided': False, 'for_me': False, 'filter': '{}'}
    for client, first, params in (
        (coordinator, team, defaults), (staff, mine, defaults),
        (coordinator, counts, {'limit': 1}), (coordinator, badge, {'limit': 1, 'status': 'waiting', 'offset': 0}),
    ):
        warm = client.get(path, params=params)
        assert warm.status_code == 200 and warm.content == first.content
        assert warm.headers['etag'] == first.headers['etag']
        unchanged = client.get(path, params=params, headers={'If-None-Match': warm.headers['etag']})
        assert unchanged.status_code == 304 and unchanged.content == b''


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_home_and_requests_keep_role_response_bytes(request, backend, monkeypatch):
    h = request.getfixturevalue(backend)  # before the clock stops: a first use builds the shared template
    freeze_clock(monkeypatch, datetime(2026, 10, 4, tzinfo=timezone.utc))
    populated_reads(h)
    draft = private(h)
    with transaction(h.app.state.engine, write=True) as db:
        request_row = db.scalar(select(m.RequestRecord).where(m.RequestRecord.person_id == h.seed['people'][0])
                                .order_by(m.RequestRecord.start).limit(1))
        request_row.workspace_id = draft['id']
    if 'programme_lead' not in h.seed['identities']:
        identity(h, 'programme_lead', ['programme_lead'])
    clients = {role: h.client(role) for role in DEPARTMENT_MEMBER_ROLES}
    # Freeze the refusal correlation ID and force full projections for both reads.
    monkeypatch.setattr(main, 'secrets', SimpleNamespace(token_hex=lambda _size: 'a' * 24))
    monkeypatch.setattr(read_projections, 'cached_department', lambda _db, _actor, _kind, _stamp, build, **_: build())

    def responses():
        result = {}
        for role, client in clients.items():
            for path in ('/api/home', '/api/requests/all'):
                response = client.get(path)
                assert response.status_code == (403 if path.endswith('/all') and role in {'credentialer', 'operator', INSTALLATION_ADMIN_ROLE, BILLING_ROLE} else 200)
                result[role, path] = response.content, response.headers.get('etag')
        return result

    # The uncached factory constructs the same criteria per SELECT, as before reuse.
    with monkeypatch.context() as reference:
        reference.setattr(database, '_live_relationship_options', database._live_relationship_options.__wrapped__)
        expected = responses()
    assert responses() == expected
