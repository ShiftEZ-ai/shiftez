"""Issued closure facts come from one narrow read of the publications a reader holds, never their whole snapshots (#4807)."""
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, time, timedelta, timezone
import json
import re
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import JSON, Text, cast, event, inspect, literal
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import make_transient_to_detached
from sqlalchemy.orm.attributes import set_committed_value

from apps.api import models as m, snapshots
from apps.api.db import bind_organisation, transaction
from apps.api.services import schedule_view, wishes
from apps.api.services.schedule import current_publications, in_force_snapshot, until
from packages.domain.recurrence import SERIES_STATE_FIELDS
from packages.domain.validation import check_contracts
from .test_organisation_isolation import OTHER, second_organisation
from .test_organisation_row_security import owned  # noqa: F401 (two organisations under enforced row security)
from .test_postgres_roles import runtime  # noqa: F401 (used by `owned`)

ZONE = 'Etc/GMT-2'
# The whole column in a select list, labelled (a deferred load) or not (an entity load); never an argument of a JSON function.
FULL_SNAPSHOT = re.compile(r'(?:SELECT|,)\s+publications\.snapshot(?: AS \w+)?\s*(?:,|FROM)')
FIRST, WEEKS = date(2026, 10, 4), 6
LAST = FIRST + timedelta(weeks=WEEKS)
CLOSED = {'series_state_frozen': True, 'closed': True, 'closure_reason': 'usual_assignees_unavailable',
          'usual_assignee_unavailability': [{'person_id': 'synthetic', 'reason': 'Überstunden – 研修', 'share': 0.5, 'until': None}]}
OPEN = {'series_state_frozen': True, 'closed': False, 'closure_reason': None, 'usual_assignee_unavailability': []}
# What one publication may say about its sessions; None leaves the session out of the snapshot.
STATES = (CLOSED, OPEN, {'series_state_frozen': True}, {**CLOSED, 'series_state_frozen': False},
          {**CLOSED, 'series_state_frozen': None}, {'closed': True}, None)


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def backend(request):
    return request.getfixturevalue(request.param)


def through_snapshot(rows, publication):
    """The reader before #4807, kept as the reference: it opens each publication's whole snapshot."""
    if not any((row.get('series_snapshot') or {}).get('definition', {}).get(key) for row in rows
               for key in ('usual_assignees_fixed', 'close_when_all_usual_unavailable')):
        return rows
    frozen = {row['id']: row for row in publication.snapshot.get('shifts', []) if row.get('series_state_frozen')}
    return [{**row, **{key: frozen[row['id']].get(key) for key in SERIES_STATE_FIELDS}, 'series_state_frozen': True}
            if row['id'] in frozen else row for row in rows]


def place(h):
    return SimpleNamespace(organisation=h.seed['organisation_id'], department=h.seed['department_id'],
                           identity=h.seed['identities']['coordinator'], type=h.seed['type'], location=h.seed['locations'][0])


def issue(h, week, states=STATES, *, at=None, followed=True, ids=None, shifts=None, raw_tokens=None, **extra):
    """One published week straight in the database: a session per state, and a snapshot saying what was issued."""
    at, starts = at or place(h), FIRST + timedelta(weeks=week)
    ids = ids or [str(uuid.uuid4()) for _ in states]
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, at.organisation)
        typ = db.get(m.AssignmentType, at.type)
        workspace = m.Workspace(department_id=at.department, name=f'Synthetic week {week}', starts_on=starts,
                                ends_on=starts + timedelta(weeks=1), created_by=at.identity, last_edited_by=at.identity)
        db.add(workspace)
        db.flush()
        for hour, ident in enumerate(ids):
            begins = datetime.combine(starts + timedelta(days=1), time(6 + hour), timezone.utc)
            db.add(m.Shift(id=ident, workspace_id=workspace.id, assignment_type_id=typ.id, type_revision=typ.revision,
                           type_snapshot={'name': typ.name, 'definition': typ.definition}, location_id=at.location,
                           start=begins, end=begins + timedelta(hours=1),
                           series_snapshot={'definition': {'usual_assignees_fixed': True}} if followed else None))
        db.flush()
        workspace.status = 'published'
        db.flush()
        if shifts is None:
            shifts = [{'id': ident, **state} for ident, state in zip(ids, states) if state is not None]
        snapshot = {'shifts': shifts, **extra}
        if raw_tokens:
            raw = json.dumps(snapshot)
            for placeholder, token in raw_tokens.items():
                raw = raw.replace(json.dumps(placeholder), token)
            snapshot = cast(literal(raw, Text), JSON) if db.get_bind().dialect.name == 'postgresql' else literal(raw, Text)
        publication = m.Publication(
            workspace_id=workspace.id, department_id=at.department, sequence=100 + week, starts_on=starts,
            ends_on=starts + timedelta(weeks=1), current=True, published_by=at.identity, fingerprint='0' * 64,
            snapshot=snapshot, validation={'contracts': check_contracts()})
        db.add(publication)
        db.flush()
        return SimpleNamespace(id=publication.id, sessions=ids)


@contextmanager
def recorded(h):
    """SQL run inside: `batched` reads of the issued facts, and `full` loads of a publication's snapshot column."""
    found = SimpleNamespace(batched=[], full=[])

    def executed(_connection, _cursor, statement, _parameters, _context, _many):
        if 'issued_shift' in statement:
            found.batched.append(statement)
        if FULL_SNAPSHOT.search(statement):
            found.full.append(statement)

    event.listen(h.app.state.engine, 'before_cursor_execute', executed)
    try:
        yield found
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', executed)


def light(db, h):
    return current_publications(db, [h.seed['department_id']], light=True)


def read(db, pubs, **options):
    return schedule_view.published_shifts(db, pubs, ZONE, FIRST, LAST, **options)


def text(rows):
    """The exact bytes a reader would send, key order included."""
    return json.dumps(rows, ensure_ascii=False, default=str).encode()


def read_both(h, monkeypatch):
    """Today's read and the reference, each in its own transaction, with the SQL each one ran."""
    with transaction(h.app.state.engine) as db, recorded(h) as today:
        actual = read(db, light(db, h))
    with transaction(h.app.state.engine) as db, monkeypatch.context() as patch, recorded(h) as before:
        patch.setattr(schedule_view, 'frozen_series_states', through_snapshot)
        expected = read(db, light(db, h))
    assert text(actual) == text(expected)
    return actual, today, before


def test_six_publications_answer_as_before_from_one_narrow_read(backend, monkeypatch):
    h = backend
    weeks = [issue(h, week) for week in range(WEEKS)]
    rows, today, before = read_both(h, monkeypatch)
    assert (len(today.batched), len(today.full)) == (1, 0)
    assert (len(before.batched), len(before.full)) == (0, WEEKS), 'The reference opens every snapshot'
    by_id = {row['id']: row for row in rows}
    assert len(by_id) == WEEKS * len(STATES)
    for week in weeks:
        closed, opened, bare, *unfrozen = (by_id[ident] for ident in week.sessions)
        assert {key: closed[key] for key in CLOSED} == CLOSED
        assert {key: opened[key] for key in OPEN} == OPEN
        assert bare['series_state_frozen'] and all(bare[key] is None for key in SERIES_STATE_FIELDS)
        assert all('series_state_frozen' not in row and 'closed' not in row for row in unfrozen)


def test_a_later_read_of_the_same_publications_runs_no_other_query(backend):
    h = backend
    weeks = [issue(h, week) for week in range(3)]
    with transaction(h.app.state.engine) as db, recorded(h) as sql:
        pubs = light(db, h)
        first = read(db, pubs, shift_ids=[weeks[0].sessions[0]])
        rest = read(db, pubs)
        assert all({'snapshot', 'validation'} <= inspect(pub).unloaded for pub in pubs)
    assert (len(sql.batched), len(sql.full)) == (1, 0)
    assert first == [row for row in rest if row['id'] == weeks[0].sessions[0]]


def test_nothing_is_read_without_publications_sessions_or_usual_assignees(backend):
    h = backend
    with transaction(h.app.state.engine) as db, recorded(h) as sql:
        assert read(db, light(db, h)) == []
    assert not sql.batched and not sql.full
    issue(h, 0, followed=False)
    issue(h, 1, states=())
    with transaction(h.app.state.engine) as db, recorded(h) as sql:
        pubs = light(db, h)
        assert len(pubs) == 2 and len(read(db, pubs)) == len(STATES)
        assert snapshots.frozen_series_states([], pubs[0]) == []
    assert not sql.batched and not sql.full


def test_empty_and_repeated_issued_sessions(backend, monkeypatch):
    h = backend
    twice, once = str(uuid.uuid4()), str(uuid.uuid4())
    issue(h, 0, ids=[twice, once], shifts=[
        {'id': twice, **CLOSED}, {'id': once, **CLOSED}, {'id': twice, **OPEN}, {'id': once, **CLOSED, 'series_state_frozen': False}])
    issue(h, 1, shifts=[])
    rows, today, _ = read_both(h, monkeypatch)
    by_id = {row['id']: row for row in rows}
    assert by_id[twice]['closed'] is False, 'The last frozen entry wins'
    assert by_id[once]['closed'] is True, 'An entry that is not frozen replaces nothing'
    assert (len(today.batched), len(today.full)) == (1, 0)


def test_series_state_frozen_truthiness_matches_python_across_json_types(backend, monkeypatch):
    h = backend
    falsy = (0, 0.0, '', [], {}, None, False)
    truthy = ('false', 1, [1], {'a': 1}, True)
    # Valid JSON numbers whose exponents underflow Python float (0.0 -> falsy) or overflow PG Numeric (inf -> truthy).
    raw_tokens = {'__RAW_UNDERFLOW__': '1e-500', '__RAW_OVERFLOW__': '1e200000'}
    values = (*falsy, '__RAW_UNDERFLOW__', *truthy, '__RAW_OVERFLOW__')
    expected_truthy = (*(bool(v) for v in falsy), False, *(bool(v) for v in truthy), True)
    week = issue(h, 0, states=[{**CLOSED, 'series_state_frozen': value} for value in values], raw_tokens=raw_tokens)
    # Entries without an id whose series_state_frozen is falsy must never open the snapshot.
    issue(h, 1, states=(OPEN,), shifts=[{'series_state_frozen': value} for value in (*falsy, '__RAW_UNDERFLOW__')],
          raw_tokens=raw_tokens)
    rows, today, _ = read_both(h, monkeypatch)
    assert (len(today.batched), len(today.full)) == (1, 0)
    by_id = {row['id']: row for row in rows}
    for ident, is_truthy in zip(week.sessions, expected_truthy):
        if is_truthy:
            assert by_id[ident]['series_state_frozen'] is True
            assert by_id[ident]['closed'] is True
        else:
            assert 'series_state_frozen' not in by_id[ident]
            assert 'closed' not in by_id[ident]


def test_postgresql_series_state_frozen_predicate_has_no_numeric_cast():
    compiled = []

    class FakePostgresSession:
        no_autoflush = nullcontext()

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name='postgresql'))

        def execute(self, statement):
            compiled.append(str(statement.compile(dialect=postgresql.dialect())))
            return []

    publication = m.Publication(id=str(uuid.uuid4()), department_id=str(uuid.uuid4()))
    snapshots._read_series_states(FakePostgresSession(), [publication])
    assert len(compiled) == 1
    sql = compiled[0].lower()
    assert 'json_typeof' in sql
    assert 'numeric' not in sql


def test_a_snapshot_without_a_session_list_has_no_issued_states(backend):
    h = backend
    issue(h, 0, shifts=[])
    with transaction(h.app.state.engine, write=True) as db:
        for week, snapshot in ((1, {'shifts': None}), (2, {}), (3, {'shifts': {}})):
            add_bare(db, h, week, snapshot)
    with transaction(h.app.state.engine) as db, recorded(h) as sql:
        pubs = light(db, h)
        rows = [{'id': 'any', 'series_snapshot': {'definition': {'usual_assignees_fixed': True}}}]
        assert len(pubs) == 4
        assert all(snapshots.frozen_series_states(rows, pub) == rows for pub in pubs)
    assert (len(sql.batched), len(sql.full)) == (1, 0)


def add_bare(db, h, week, snapshot):
    at, starts = place(h), FIRST + timedelta(weeks=week)
    workspace = m.Workspace(department_id=at.department, name=f'Synthetic bare week {week}', starts_on=starts,
                            ends_on=starts + timedelta(weeks=1), status='published', created_by=at.identity,
                            last_edited_by=at.identity)
    db.add(workspace)
    db.flush()
    db.add(m.Publication(workspace_id=workspace.id, department_id=at.department, sequence=100 + week, starts_on=starts,
                         ends_on=starts + timedelta(weeks=1), current=True, published_by=at.identity,
                         fingerprint='0' * 64, snapshot=snapshot, validation={'contracts': check_contracts()}))


def test_escaped_nul_opens_only_the_snapshot_postgresql_cannot_search(backend, monkeypatch):
    h = backend
    issue(h, 0)
    issue(h, 1, note='A synthetic\x00 note')
    issue(h, 2)
    _, today, _ = read_both(h, monkeypatch)
    assert len(today.batched) == 1
    assert len(today.full) == (1 if h.app.state.engine.dialect.name == 'postgresql' else 0)


def test_a_loaded_snapshot_and_a_plain_holder_are_read_in_memory(backend):
    h = backend
    week = issue(h, 0)
    rows = [{'id': ident, 'series_snapshot': {'definition': {'close_when_all_usual_unavailable': True}}}
            for ident in week.sessions]
    with transaction(h.app.state.engine) as db:
        publication = db.get(m.Publication, week.id)
        plain = SimpleNamespace(snapshot={'shifts': publication.snapshot['shifts']})
        with recorded(h) as sql:
            expected = through_snapshot(rows, publication)
            assert snapshots.frozen_series_states(rows, publication) == expected
            assert snapshots.frozen_series_states(rows, plain) == expected
            assert snapshots.frozen_series_states(rows, SimpleNamespace(snapshot={'shifts': None})) == rows
    assert not sql.batched and not sql.full


def test_a_draft_reads_the_requested_neighbours_once(backend, monkeypatch):
    h = backend
    draft = h.shift(h.workspace('Synthetic draft', FIRST.isoformat(), LAST.isoformat()), people=[])['workspace']
    weeks = [issue(h, week) for week in range(WEEKS)]

    def shifts():
        with transaction(h.app.state.engine) as db, recorded(h) as sql:
            workspace = db.get(m.Workspace, draft['id'])
            return snapshots.domain_snapshot(db, workspace, include_fairness=False)['shifts'], sql

    actual, today = shifts()
    with monkeypatch.context() as patch:
        patch.setattr(snapshots, 'frozen_series_states', through_snapshot)
        expected, _ = shifts()
    assert text(actual) == text(expected)
    assert {ident for week in weeks for ident in week.sessions}.issubset({row['id'] for row in actual})
    assert (len(today.batched), len(today.full)) == (1, 0)


def reserved_from_snapshots(db, department_ids, lo, hi, base_id, replaces_id, replaces_on):
    """The wish reservations as read before #4807, kept as the reference: every whole snapshot is opened."""
    found = []
    for pub in current_publications(db, department_ids, lo, hi):
        if base_id and pub.id == base_id:
            continue
        if replaces_id and pub.id == replaces_id:
            pub = SimpleNamespace(id=pub.id, snapshot=pub.snapshot, department_id=pub.department_id, starts_on=pub.starts_on,
                                  ends_on=pub.ends_on, effective_until=min(until(pub), replaces_on), created_at=pub.created_at)
        found.append((pub, in_force_snapshot(db, pub).get('wishes', [])))
    return found


def test_wish_reservations_open_only_the_rotas_cut_short(backend, monkeypatch):
    h, person = backend, backend.seed['people'][0]
    starts = [FIRST + timedelta(weeks=week) for week in range(4)]

    def wished(week, days):
        # The label is there for its bytes. The first wish ends before a cut on day 3, the last one starts after it.
        return [{'id': f'standing:synthetic:{(starts[week] + timedelta(days=day)).isoformat()}', 'standing_wish_id': 'synthetic',
                 'person_id': person, 'kind': 'prefer_off', 'points': points, 'label': 'Überstunden – 研修',
                 'first_day': (starts[week] + timedelta(days=day)).isoformat(),
                 'last_day': (starts[week] + timedelta(days=day)).isoformat()} for day, points in days]

    weeks = [issue(h, 0, shifts=[], wishes=wished(0, [(1, 1), (5, 2)])), issue(h, 1, shifts=[], wishes=wished(1, [(1, 1), (5, 3)])),
             issue(h, 2, shifts=[], wishes=wished(2, [(1, 2), (5, 1)])), issue(h, 3, shifts=[])]

    def reserved(**links):
        draft = SimpleNamespace(id=None, department_id=h.seed['department_id'], starts_on=FIRST, ends_on=LAST, **links)
        with transaction(h.app.state.engine) as db, recorded(h) as sql:
            report = []
            rows = wishes.snapshot_wishes(db, [draft.department_id], draft, person_id=person, report=report)
            return text([rows, report]), report[0]['used'], len(sql.full)

    def check(used, opened, **links):
        actual = reserved(**links)
        with monkeypatch.context() as patch:
            patch.setattr(wishes, '_issued_reservations', reserved_from_snapshots)
            expected = reserved(**links)
        assert actual[0] == expected[0] and actual[1:] == (used, opened)

    check(10, 0)
    check(6, 0, base_publication_id=weeks[1].id)
    check(8, 1, replaces_publication_id=weeks[0].id, replacement_starts_on=starts[0] + timedelta(days=3))
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Publication, weeks[1].id).effective_until = starts[1] + timedelta(days=3)
    check(7, 1)
    # Two rotas to open are still one query.
    check(5, 1, replaces_publication_id=weeks[0].id, replacement_starts_on=starts[0] + timedelta(days=3))


def test_wishes_beside_an_escaped_nul_are_still_reserved(backend):
    h, person = backend, backend.seed['people'][0]
    day = (FIRST + timedelta(days=1)).isoformat()
    issue(h, 0, shifts=[], note='A synthetic\x00 note', wishes=[
        {'id': 'synthetic', 'person_id': person, 'kind': 'prefer_off', 'points': 4, 'first_day': day, 'last_day': day}])
    draft = SimpleNamespace(id=None, department_id=h.seed['department_id'], starts_on=FIRST, ends_on=LAST)
    with transaction(h.app.state.engine) as db, recorded(h) as sql:
        report = []
        wishes.snapshot_wishes(db, [draft.department_id], draft, person_id=person, report=report)
    assert report[0]['used'] == 4
    assert len(sql.full) == (1 if h.app.state.engine.dialect.name == 'postgresql' else 0)


def test_requested_sessions_bound_what_the_database_returns(backend):
    h = backend
    weeks = [issue(h, week) for week in range(2)]
    wanted = {weeks[0].sessions[0], weeks[1].sessions[1], weeks[1].sessions[3], "unusual ' \\ \" id"}
    with transaction(h.app.state.engine) as db:
        pubs = light(db, h)
        snapshots._read_series_states(db, pubs, wanted)
        kept = {pub.id: inspect(pub).info[snapshots._SERIES_STATES] for pub in pubs}
        assert kept == {
            weeks[0].id: (wanted, {weeks[0].sessions[0]: {key: CLOSED[key] for key in SERIES_STATE_FIELDS}}),
            weeks[1].id: (wanted, {weeks[1].sessions[1]: {key: OPEN[key] for key in SERIES_STATE_FIELDS}})}
        with recorded(h) as sql:
            assert not any(snapshots._series_states_unread(pub, wanted) for pub in pubs)
            assert len(read(db, pubs)) == 2 * len(STATES), 'Sessions nobody asked for yet are read when needed'
    assert (len(sql.batched), len(sql.full)) == (1, 0)


def test_another_organisation_never_supplies_a_state(backend):
    h = backend
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, None)
    there = SimpleNamespace(organisation=other['organisation_id'], department=other['department_id'],
                            identity=other['identities'][OTHER + 'coordinator'], type=other['type'], location=other['location'])
    mine = issue(h, 0, states=(OPEN, None))
    # Rows no command can write: their snapshot also names both sessions of this organisation, as closed.
    theirs = issue(h, 0, states=(CLOSED,), at=there, shifts=[{'id': ident, **CLOSED} for ident in mine.sessions])
    parameters = []

    def executed(_connection, _cursor, statement, values, _context, _many):
        if 'issued_shift' in statement:
            parameters.append(str(values))

    with transaction(h.app.state.engine) as db:
        pubs = light(db, h)
        assert [pub.id for pub in pubs] == [mine.id]
        event.listen(h.app.state.engine, 'before_cursor_execute', executed)
        try:
            opened, unissued = read(db, pubs)
        finally:
            event.remove(h.app.state.engine, 'before_cursor_execute', executed)
        assert opened['closed'] is False and 'closed' not in unissued
        [values] = parameters
        assert mine.id in values and h.seed['department_id'] in values
        assert theirs.id not in values and there.department not in values
    with transaction(h.app.state.engine) as db:
        # The id alone opens nothing: the department has to match as well.
        [publication] = light(db, h)
        set_committed_value(publication, 'department_id', there.department)
        snapshots._read_series_states(db, [publication])
        assert inspect(publication).info[snapshots._SERIES_STATES] == (None, {})


@pytest.mark.postgres
def test_row_security_hides_another_organisations_issued_states(pg, owned):  # noqa: F811
    runtime_harness, first, second = owned
    week = issue(pg, 2, states=(CLOSED,))

    def states(organisation):
        with transaction(runtime_harness.app.state.engine) as db:
            bind_organisation(db, organisation['id'])
            # A known id and department, as if a reader had been handed the wrong publication.
            publication = m.Publication(id=week.id, department_id=pg.seed['department_id'])
            make_transient_to_detached(publication)
            db.add(publication)
            snapshots._read_series_states(db, [publication])
            return inspect(publication).info[snapshots._SERIES_STATES][1]

    assert states(first) == {week.sessions[0]: {key: CLOSED[key] for key in SERIES_STATE_FIELDS}}
    assert states(second) == {}
