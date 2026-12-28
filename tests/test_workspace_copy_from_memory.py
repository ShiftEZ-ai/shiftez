"""A new rota's sessions are checked from the rows the command saved, and one rota's links stay behind its visibility."""
import json

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import aliased

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.services import planning
from apps.api.services.workspace_access import _workspace_graph_criteria
from packages.domain.time import duration_hours
from tests.governance_support import identity
from tests.test_assignment_source import template
from tests.test_copy_sessions_clock_change import with_a_break, with_a_session_that_the_clocks_skip
from tests.test_planning_groups_drafts import private

both = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
WEEK = {'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
NEXT = {'starts_on': '2026-10-11', 'ends_on': '2026-10-18'}


def source_rota(h, *, notes=False, staffed=False):
    """Sessions that fill the fields a copy carries: clinics, people out of id order, notes, a lock, a cancelled one."""
    people = sorted(h.seed['people'], reverse=True)[:2]
    with transaction(h.app.state.engine, write=True) as db:
        typ = db.get(m.AssignmentType, h.seed['type'])
        typ.definition = {**typ.definition, 'allow_shared_services': True, 'shared_duty_reason': 'Synthetic shared duty'}
    w = h.shift(h.workspace(), people=people)['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00',
                people=people[:1] if staffed else [])['workspace']
    w = h.shift(w, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', people=people[:1])['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        first, second, third = db.scalars(select(m.Shift).where(m.Shift.workspace_id == w['id']).order_by(m.Shift.start))
        for service in sorted(h.seed['services'], reverse=True)[:2]:
            if db.get(m.ShiftService, (first.id, service)) is None:
                db.add(m.ShiftService(shift_id=first.id, service_id=service))
        if notes:  # Only a copy on the same days carries fields its session type no longer names.
            first.attributes = {'note': 'Synthetic nöte', 'nested': {'b': [1, 2.5, None], 'a': True}}
        first.locked = True
        third.cancelled, third.cancellation_reason, third.auto_closed = True, 'Synthetic closure', True
        third.closure_source_absences = [{'id': 'synthetic'}]
        seat = db.scalar(select(m.Assignment).where(m.Assignment.shift_id == first.id,
                                                    m.Assignment.person_id == people[0]))
        seat.segments = [{'start': '2026-10-04T06:00:00+00:00', 'end': '2026-10-04T07:00:00+00:00'},
                         {'start': '2026-10-04T08:00:00+00:00', 'end': '2026-10-04T10:00:00+00:00'}]
        seat.fixed, seat.overtime, seat.override_reason = True, True, 'Synthetic reason'
    detail = h.detail(w)
    assert len(detail['shifts'][0]['service_ids']) == len(detail['shifts'][0]['participants']) == 2
    return detail['workspace']


def recurring(h):
    return template(h, days=(6, 0), definition={'timezone': 'Etc/GMT-2', 'anchor': '2026-10-04',
        'days': [{'weekday': day, 'start_time': '08:00', 'end_time': '12:00'} for day in (6, 0)],
        'service_ids': [h.seed['services'][0]], 'default_person_ids': [min(h.seed['people'])]})


def published(h):
    return h.publish(source_rota(h, staffed=True))


# A copy one week later, onto the Sunday on which the clocks change: the source, its days, and the real hours of the
# copied session from 00:00 to 05:00 with a break.
CLOCK_CHANGES = {
    'clocks forward': (lambda h: with_a_break(h, '2027-03-07', '2027-03-14', '03:00', '03:30', '-05:00'), '2027-03-14', '2027-03-21', 4),
    'clocks back': (lambda h: with_a_break(h, '2027-10-31', '2027-11-07', '01:00', '01:30', '-04:00'), '2027-11-07', '2027-11-14', 6),
    'a session the clocks skip': (lambda h: with_a_session_that_the_clocks_skip(h, end='2027-03-14')[0], '2027-03-14', '2027-03-21', None)}


def request_for(h, case):
    if case in CLOCK_CHANGES:
        source, starts_on, ends_on, _ = CLOCK_CHANGES[case]
        w = source(h)
        return {'starts_on': starts_on, 'ends_on': ends_on, 'source_workspace_id': w['id'],
                'source_revision': w['revision'], 'copy_people': True}
    if case == 'amendment':
        return {**WEEK, 'base_publication_id': published(h)['publication_id']}
    if case == 'empty':
        source = h.workspace()
        return {**NEXT, 'source_workspace_id': source['id'], 'source_revision': source['revision'], 'copy_people': True}
    if case == 'recurring only':
        return {**NEXT, 'series_ids': [recurring(h)['id']]}
    w = source_rota(h, notes=case.startswith('fork'))
    copy = {'source_workspace_id': w['id'], 'source_revision': w['revision'], 'copy_people': case != 'without people'}
    if case.startswith('fork'):
        return {**WEEK, **copy, 'visibility': 'private' if case == 'fork' else 'shared', 'purpose': 'sandbox'}
    return {**NEXT, **copy}


def differences(held, stored):
    """Every field whose JSON differs, key order included. Named one by one: a diff of whole rotas takes minutes."""
    if [row['id'] for row in held] != [row['id'] for row in stored]:
        return ['sessions or their order']
    found = [(row['id'], 'key order') for row, saved in zip(held, stored) if list(row) != list(saved)]
    return found + [(key, json.dumps(row.get(key))[:300], json.dumps(saved.get(key))[:300])
                    for row, saved in zip(held, stored) for key in {**row, **saved}
                    if json.dumps(row.get(key)) != json.dumps(saved.get(key))]


CASES = ('with people', 'without people', 'amendment', 'fork', 'fork shared', 'empty', 'recurring only', *CLOCK_CHANGES)


@both
@pytest.mark.parametrize('case', CASES)
def test_a_new_rota_is_checked_from_the_rows_it_saved(h, monkeypatch, case):
    """The records held in memory are the stored ones, byte for byte, and no statement reads the links back."""
    payload, held, statements, comparing = request_for(h, case), [], [], []
    real = planning.domain_snapshot

    def compared(db, workspace, *args, **options):
        rows = options.get('own_shifts')
        assert rows is not None and options['complete_own_shifts'] is True
        comparing.append(True)
        try:
            db.flush()
            stored = snapshots.workspace_content(db, workspace)['shifts']
        finally:
            comparing.pop()
        assert differences(rows, stored) == []
        held.append(rows)
        return real(db, workspace, *args, **options)

    def seen(_connection, _cursor, statement, parameters, *_):
        if not comparing and 'UNION ALL' in statement and 'shift_services' in statement and 'assignments' in statement:
            statements.append(repr(parameters))
    monkeypatch.setattr(planning, 'domain_snapshot', compared)
    event.listen(h.app.state.engine, 'before_cursor_execute', seen)
    try:
        created = h.command('coordinator', 'workspace.create', {'name': 'Synthetic copy', **payload},
                            hydrate_validation=False)
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', seen)
    assert held
    ids = {row['id'] for row in held[-1]}
    assert bool(ids) == (case != 'empty')
    assert not [found for found in statements if any(ident in found for ident in ids)]
    if case == 'with people':
        assert statements, 'The source rota is still read, so the probe sees link reads'
    if case in CLOCK_CHANGES:
        first, _ = held[-1]
        if hours := CLOCK_CHANGES[case][-1]:
            person, = first['participants']
            assert len(person['segments']) == 2 and created['left_out'] == []
            assert duration_hours(first['start'], first['end']) == hours
        else:
            assert len(created['left_out']) == 1
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, created['workspace']['id'])
        final = snapshots.workspace_content(db, row)['shifts']
        assert differences(held[-1], final) == []
        if case != 'fork':  # A private copy is checked by its own job.
            assert row.validation['fingerprint'] == snapshots.domain_snapshot(db, row)['fingerprint']


@both
def test_links_of_one_rota_follow_its_visibility(h):
    """Naming the rota gives exactly the rows the general rule gives for it, for every reader and any session id."""
    identity(h, 'second_coordinator', ['coordinator'])
    people = h.seed['people'][:2]
    hidden = h.shift(private(h), people=people)['workspace']['id']
    shared = h.shift(h.workspace(), people=people)['workspace']['id']
    owner, other = (h.seed['identities'][name] for name in ('coordinator', 'second_coordinator'))
    readers = {'owner': (owner, True), 'owner, shared rows only': (owner, False),
               'other planner': (other, True), 'staff': (h.seed['identities']['staff'], False)}
    with transaction(h.app.state.engine) as db:
        sessions = {w: set(db.scalars(select(m.Shift.id).where(m.Shift.workspace_id == w))) for w in (hidden, shared)}
        every = [ident for ids in sessions.values() for ident in ids]
        for name, (reader, planner) in readers.items():
            general = _workspace_graph_criteria(reader, planner)
            for rota in (hidden, shared, 'missing'):
                named = _workspace_graph_criteria(reader, planner, rota)
                for cls in (m.Assignment, m.ShiftService):
                    alias = aliased(cls)
                    expected = set(db.scalars(select(cls.shift_id).join(m.Shift, m.Shift.id == cls.shift_id).where(
                        m.Shift.workspace_id == rota).options(*general)))
                    # The outer query may itself hold sessions and rotas: neither may stand in for the check's own.
                    queries = (
                        select(cls.shift_id).where(cls.shift_id.in_(every)),
                        select(alias.shift_id).where(alias.shift_id.in_(every)),
                        select(cls.shift_id).join(m.Shift, m.Shift.id == cls.shift_id)
                        .join(m.Workspace, m.Workspace.id == m.Shift.workspace_id))
                    for query in queries:
                        assert set(db.scalars(query.options(*named))) == expected, (name, rota, cls)
                    visible = rota == shared or rota == hidden and name == 'owner'
                    assert expected == (sessions[rota] if visible else set()), (name, rota, cls)
                    # A session of another rota is never answered under this rota's name.
                    foreign = [ident for w, ids in sessions.items() if w != rota for ident in ids]
                    assert not list(db.scalars(select(cls.shift_id).where(cls.shift_id.in_(foreign)).options(*named)))


@pytest.mark.postgres
def test_postgres_checks_the_rota_once_without_statistics(pg):
    """The plan asks for the rota once, beside the links, however little PostgreSQL knows about the new rows."""
    w = pg.shift(private(pg), people=pg.seed['people'][:2])['workspace']['id']
    owner = pg.seed['identities']['coordinator']
    plans = []

    def explain(connection, _cursor, statement, parameters, _context, _many):
        if statement.startswith('SELECT assignments'):
            raw = connection.connection.driver_connection.cursor()
            raw.execute('EXPLAIN (FORMAT JSON) ' + statement, parameters)
            plans.append(raw.fetchone()[0][0]['Plan'])
    with transaction(pg.app.state.engine) as db:
        ids = list(db.scalars(select(m.Shift.id).where(m.Shift.workspace_id == w)))
        event.listen(pg.app.state.engine, 'before_cursor_execute', explain)
        try:
            found = db.scalars(select(m.Assignment.shift_id).where(m.Assignment.shift_id.in_(ids)).options(
                *_workspace_graph_criteria(owner, True, w))).all()
        finally:
            event.remove(pg.app.state.engine, 'before_cursor_execute', explain)
    assert set(found) == set(ids)

    def scans(node, once=False):
        once = once or node.get('Parent Relationship') == 'InitPlan'
        if 'Relation Name' in node:
            yield node['Relation Name'], once
        for child in node.get('Plans', ()):
            yield from scans(child, once)
    plan, = plans
    rotas = [once for relation, once in scans(plan) if relation == 'workspaces']
    assert rotas == [True], json.dumps(plan)
