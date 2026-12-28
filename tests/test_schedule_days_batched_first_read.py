"""Batched cold-read facts and narrowed stored checks for GET /api/schedule/days (#4958)."""
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, time, timedelta, timezone
import json
import re
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import JSON, Text, cast, event, literal, select, text
from sqlalchemy.dialects import postgresql

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.services import former_staff, schedule_view
from apps.api.services.audit_log import former_staff_label
from packages.domain.coverage import COUNTED_SESSIONS, PENDING_ASSIGNMENT_COVERAGE
from packages.domain.validation import check_contracts
from .clock_support import freeze_clock
from .test_organisation_isolation import OTHER, second_organisation
from .test_organisation_row_security import owned  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401
from .test_publication_validation_narrow_reads import (
    FIRST,
    FULL_VALIDATION,
    _canon,
    _issue_pub,
    _leave_person,
    _place,
    _recorded,
)

FULL_WORKSPACE_VALIDATION = re.compile(r'(?:SELECT|,)\s+workspaces\.validation(?: AS \w+)?\s*(?:,|FROM)')
FIXED_NOW = datetime(2026, 10, 3, 7, 0, tzinfo=timezone.utc)
WINDOW_START = '2026-11-01'
WINDOW_END = '2027-04-01'


def _warm_session(h, role, monkeypatch):
    """Sign in and warm session activity at FIXED_NOW so throttled session touches never skew SQL counts."""
    with monkeypatch.context() as patch:
        freeze_clock(patch, FIXED_NOW)
        assert h.client(role).get('/api/me').status_code == 200


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def backend(request):
    return request.getfixturevalue(request.param)


def _clear_schedule_caches():
    schedule_view._summaries.clear()
    schedule_view._operational_cache.clear()
    schedule_view._schedule_etags.clear()


def _issue_draft(h, week, *, validation=None, at=None, shifts_spec=None, person_ids=(),
                 raw_validation=None, name=None):
    """Insert a draft workspace with controlled validation payload."""
    at = at or _place(h)
    starts = FIRST + timedelta(weeks=week)
    ends = starts + timedelta(weeks=1)
    shifts_spec = shifts_spec if shifts_spec is not None else [
        {'id': str(uuid.uuid4()), 'day_offset': 1, 'hour': 8, 'people': list(person_ids)}
    ]
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, at.organisation)
        typ = db.get(m.AssignmentType, at.type)
        ws = m.Workspace(
            department_id=at.department,
            name=name or f'Synthetic draft {week}',
            starts_on=starts,
            ends_on=ends,
            created_by=at.identity,
            last_edited_by=at.identity,
            content_revision=1,
        )
        db.add(ws)
        db.flush()
        shift_ids = []
        for spec in shifts_spec:
            sid = spec.get('id') or str(uuid.uuid4())
            shift_ids.append(sid)
            begins = datetime.combine(
                starts + timedelta(days=spec.get('day_offset', 1)),
                time(spec.get('hour', 8)),
                timezone.utc,
            )
            db.add(m.Shift(
                id=sid,
                workspace_id=ws.id,
                assignment_type_id=typ.id,
                type_revision=typ.revision,
                type_snapshot={'name': typ.name, 'short_code': typ.short_code, 'definition': typ.definition},
                location_id=at.location,
                start=begins,
                end=begins + timedelta(hours=2),
            ))
            db.flush()
            db.add(m.ShiftService(shift_id=sid, service_id=at.service))
            for pid in spec.get('people', ()):
                db.add(m.Assignment(
                    shift_id=sid,
                    person_id=pid,
                    start=begins,
                    end=begins + timedelta(hours=2),
                ))
        if raw_validation is not None:
            raw = raw_validation(db, ws, shift_ids) if callable(raw_validation) else raw_validation
            val_col = cast(literal(raw, Text), JSON) if db.get_bind().dialect.name == 'postgresql' else literal(raw, Text)
            ws.validation = val_col
        elif validation is not None:
            val = validation(db, ws, shift_ids) if callable(validation) else validation
            ws.validation = {'contracts': check_contracts(), **val} if isinstance(val, dict) else val
        db.flush()
        return SimpleNamespace(id=ws.id, shift_ids=shift_ids, starts_on=starts, ends_on=ends)


@contextmanager
def _recorded_both(h):
    found = SimpleNamespace(full_pub=[], full_ws=[], statements=[])

    def executed(_conn, _cursor, statement, _params, _ctx, _many):
        found.statements.append(statement)
        if FULL_VALIDATION.search(statement):
            found.full_pub.append(statement)
        if FULL_WORKSPACE_VALIDATION.search(statement):
            found.full_ws.append(statement)

    event.listen(h.app.state.engine, 'before_cursor_execute', executed)
    try:
        yield found
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', executed)


def _cold_days(h, role, monkeypatch, *, start=WINDOW_START, end=WINDOW_END, extra=''):
    client = h.client(role)
    _clear_schedule_caches()
    path = f'/api/schedule/days?start={start}&end={end}{extra}'
    with monkeypatch.context() as patch, _recorded_both(h) as sql:
        freeze_clock(patch, FIXED_NOW)
        response = client.get(path)
    assert response.status_code == 200, response.text
    return response.json(), sql


def _rich_validation(shift_ids, person_id, *, day_iso, extra_blob=True):
    sid = shift_ids[0]
    payload = {
        'evaluated_at': '2026-11-01T08:00:00+00:00',
        'valid': False,
        'coverage': [{
            'shift_id': sid,
            'status': 'gap',
            'required': 2,
            'available_eligible': 1,
            'places_needed': 2,
            'places_filled': 1,
            'places_open': 1,
        }],
        'findings': [
            {
                'code': 'COVERAGE_GAP',
                'severity': 'error',
                'shift_id': sid,
                'person_id': None,
                'start': f'{day_iso}T08:00:00+00:00',
                'message': 'Need 1 more person',
                'detail': {'required': 2, 'available': 1},
            },
            {
                'code': 'BALANCE_GOAL',
                'severity': 'warning',
                'shift_id': None,
                'person_id': person_id,
                'start': f'{day_iso}T08:00:00+00:00',
                'message': 'Period target warning',
            },
        ],
    }
    if extra_blob:
        payload['score'] = {'score': 72, 'blob': 'x' * 4000}
        payload['fix_list_context'] = {'people': {person_id: 'Synthetic Staff'}, 'sessions': {}}
    return payload


def test_cold_schedule_days_query_count_is_constant_for_published_rotas(backend, monkeypatch):
    h = backend
    p1 = h.seed['people'][0]
    _warm_session(h, 'coordinator', monkeypatch)
    _warm_session(h, 'staff', monkeypatch)

    _issue_pub(
        h, 0,
        validation=lambda db, ws, sids: _rich_validation(sids, p1, day_iso=(ws.starts_on + timedelta(days=1)).isoformat()),
        person_ids=[p1],
    )
    body_coord_1, sql_coord_1 = _cold_days(h, 'coordinator', monkeypatch)
    body_staff_1, sql_staff_1 = _cold_days(h, 'staff', monkeypatch)
    assert len(body_coord_1['sources']) == 1
    assert len(body_staff_1['sources']) == 1
    assert not sql_coord_1.full_pub and not sql_coord_1.full_ws
    assert not sql_staff_1.full_pub and not sql_staff_1.full_ws

    for week in range(1, 6):
        _issue_pub(
            h, week,
            validation=lambda db, ws, sids: _rich_validation(sids, p1, day_iso=(ws.starts_on + timedelta(days=1)).isoformat()),
            person_ids=[p1],
        )
    body_coord_6, sql_coord_6 = _cold_days(h, 'coordinator', monkeypatch)
    body_staff_6, sql_staff_6 = _cold_days(h, 'staff', monkeypatch)
    assert len(body_coord_6['sources']) == 6
    assert len(body_staff_6['sources']) == 6
    assert not sql_coord_6.full_pub and not sql_coord_6.full_ws
    assert not sql_staff_6.full_pub and not sql_staff_6.full_ws
    assert len(sql_coord_6.statements) == len(sql_coord_1.statements)
    assert len(sql_staff_6.statements) == len(sql_staff_1.statements)

    # Warm second read reuses cached summaries without re-reading shifts, assignments, or checks.
    with monkeypatch.context() as patch, _recorded_both(h) as warm_sql:
        freeze_clock(patch, FIXED_NOW)
        warm = h.client('coordinator').get(f'/api/schedule/days?start={WINDOW_START}&end={WINDOW_END}')
    assert warm.status_code == 200
    assert _canon(warm.json()) == _canon(body_coord_6)
    assert len(warm_sql.statements) < len(sql_coord_6.statements)


def test_cold_schedule_days_query_count_is_constant_for_draft_rotas(backend, monkeypatch):
    h = backend
    p1 = h.seed['people'][0]
    _warm_session(h, 'coordinator', monkeypatch)

    _issue_draft(
        h, 0,
        validation=lambda db, ws, sids: _rich_validation(sids, p1, day_iso=(ws.starts_on + timedelta(days=1)).isoformat()),
        person_ids=[p1],
    )
    body_1, sql_1 = _cold_days(h, 'coordinator', monkeypatch)
    assert len(body_1['sources']) == 1
    assert not sql_1.full_pub and not sql_1.full_ws

    for week in range(1, 4):
        _issue_draft(
            h, week,
            validation=lambda db, ws, sids: _rich_validation(sids, p1, day_iso=(ws.starts_on + timedelta(days=1)).isoformat()),
            person_ids=[p1],
        )
    body_4, sql_4 = _cold_days(h, 'coordinator', monkeypatch)
    assert len(body_4['sources']) == 4
    assert not sql_4.full_pub and not sql_4.full_ws
    assert len(sql_4.statements) == len(sql_1.statements)


def test_cold_schedule_days_query_count_is_constant_for_mixed_published_and_draft_rotas(backend, monkeypatch):
    h = backend
    p1 = h.seed['people'][0]
    _warm_session(h, 'coordinator', monkeypatch)

    _issue_pub(
        h, 0,
        validation=lambda db, ws, sids: _rich_validation(sids, p1, day_iso=(ws.starts_on + timedelta(days=1)).isoformat()),
        person_ids=[p1],
    )
    _issue_draft(
        h, 10,
        validation=lambda db, ws, sids: _rich_validation(sids, p1, day_iso=(ws.starts_on + timedelta(days=1)).isoformat()),
        person_ids=[p1],
    )
    body_small, sql_small = _cold_days(h, 'coordinator', monkeypatch)
    assert len(body_small['sources']) == 2
    assert not sql_small.full_pub and not sql_small.full_ws

    for week in range(1, 4):
        _issue_pub(
            h, week,
            validation=lambda db, ws, sids: _rich_validation(sids, p1, day_iso=(ws.starts_on + timedelta(days=1)).isoformat()),
            person_ids=[p1],
        )
        _issue_draft(
            h, 10 + week,
            validation=lambda db, ws, sids: _rich_validation(sids, p1, day_iso=(ws.starts_on + timedelta(days=1)).isoformat()),
            person_ids=[p1],
        )
    body_many, sql_many = _cold_days(h, 'coordinator', monkeypatch)
    assert len(body_many['sources']) == 8
    assert not sql_many.full_pub and not sql_many.full_ws
    assert len(sql_many.statements) == len(sql_small.statements)


def test_batched_narrow_schedule_days_matches_full_blob_reads_across_roles_and_edge_cases(backend, monkeypatch):
    h = backend
    p1, p2 = h.seed['people'][:2]

    # 1. Published rota with mandatory gap, advisory open place, period warning, shared finding, and cut-short replacement.
    s_day1, s_day2, s_trimmed = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    pub_trimmed = _issue_pub(
        h, 0,
        shifts_spec=[
            {'id': s_day1, 'day_offset': 1, 'hour': 8, 'people': [p1]},
            {'id': s_day2, 'day_offset': 2, 'hour': 8, 'people': [p1, p2]},
            {'id': s_trimmed, 'day_offset': 5, 'hour': 8, 'people': [p1]},
        ],
        validation=lambda db, ws, sids: {
            'evaluated_at': '2026-11-01T08:00:00+00:00',
            'valid': False,
            'coverage': [
                {'shift_id': s_day1, 'status': 'gap', 'required': 2, 'available_eligible': 1, 'places_needed': 2, 'places_open': 1},
                {'shift_id': s_day2, 'status': 'covered', 'required': 1, 'available_eligible': 2, 'places_needed': 1, 'places_open': 0},
                {'shift_id': s_trimmed, 'status': 'gap', 'required': 1, 'available_eligible': 0, 'places_needed': 1, 'places_open': 1},
            ],
            'findings': [
                {'code': 'COVERAGE_GAP', 'severity': 'error', 'shift_id': s_day1, 'person_id': None,
                 'start': f'{(ws.starts_on + timedelta(days=1)).isoformat()}T08:00:00+00:00',
                 'message': 'Shared cover shortfall',
                 'detail': {'required': 2, 'available': 1, 'affected_shift_ids': [s_day1, s_day2]}},
                {'code': 'BALANCE_GOAL', 'severity': 'warning', 'shift_id': None, 'person_id': p1,
                 'start': f'{(ws.starts_on + timedelta(days=2)).isoformat()}T08:00:00+00:00',
                 'message': 'Period warning'},
            ],
            'score': {'score': 65},
        },
        person_ids=[p1, p2],
    )
    # Trim pub_trimmed from day +4 so s_trimmed (day +5) is no longer in force; issue replacement starting day +4.
    cut_day = pub_trimmed.starts_on + timedelta(days=4)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Publication, pub_trimmed.id).effective_until = cut_day
    s_rep = str(uuid.uuid4())
    at = _place(h)
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, at.organisation)
        typ = db.get(m.AssignmentType, at.type)
        rep_ws = m.Workspace(
            department_id=at.department, name='Synthetic replacement',
            starts_on=cut_day, ends_on=cut_day + timedelta(weeks=1),
            replaces_publication_id=pub_trimmed.id,
            created_by=at.identity, last_edited_by=at.identity, content_revision=1,
        )
        db.add(rep_ws)
        db.flush()
        rep_begins = datetime.combine(cut_day + timedelta(days=1), time(10, 0), timezone.utc)
        db.add(m.Shift(
            id=s_rep, workspace_id=rep_ws.id, assignment_type_id=typ.id, type_revision=typ.revision,
            type_snapshot={'name': typ.name, 'short_code': typ.short_code, 'definition': typ.definition},
            location_id=at.location, start=rep_begins, end=rep_begins + timedelta(hours=2),
        ))
        db.flush()
        db.add(m.ShiftService(shift_id=s_rep, service_id=at.service))
        db.add(m.Assignment(shift_id=s_rep, person_id=p2, start=rep_begins, end=rep_begins + timedelta(hours=2)))
        db.flush()
        rep_ws.status = 'published'
        db.flush()
        rep_pub = m.Publication(
            workspace_id=rep_ws.id, department_id=at.department, sequence=599,
            starts_on=cut_day, ends_on=cut_day + timedelta(weeks=1), current=True,
            published_by=at.identity, fingerprint='0' * 64,
            snapshot={'shifts': [], 'people': {}},
            validation={'contracts': check_contracts(), 'evaluated_at': '2026-11-01T08:00:00+00:00', 'valid': True,
                        'coverage': [{'shift_id': s_rep, 'status': 'covered', 'required': 1, 'available_eligible': 1}],
                        'findings': []},
        )
        db.add(rep_pub)
        db.flush()
        db.add(m.PublicationPerson(publication_id=rep_pub.id, person_id=p2))
        db.flush()
        pub_replacement = SimpleNamespace(id=rep_pub.id, workspace_id=rep_ws.id)

    # 2. Draft with waiting stale_shift_ids + pending coverage + counted_sessions, plus an unchecked draft.
    s_wait = str(uuid.uuid4())
    with transaction(h.app.state.engine) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        org_inputs = [org.input_revision, org.availability_revision]
    draft_waiting = _issue_draft(
        h, 3,
        shifts_spec=[{'id': s_wait, 'day_offset': 1, 'hour': 8, 'people': []}],
        validation={
            'evaluated_at': '2026-11-01T08:00:00+00:00',
            'valid': True,
            'coverage': [{'shift_id': s_wait, 'status': 'covered', 'required': 1, 'available_eligible': 1,
                          'places_needed': 1, 'places_filled': 1, 'places_open': 0}],
            'findings': [{'code': 'BALANCE_GOAL', 'severity': 'error', 'shift_id': s_wait, 'message': 'Old stale error'}],
            'stale_shift_ids': [s_wait],
            PENDING_ASSIGNMENT_COVERAGE: [{'shift_id': s_wait, 'status': 'gap', 'required': 1, 'available_eligible': 0,
                                           'places_needed': 1, 'places_filled': 0, 'places_open': 1}],
            COUNTED_SESSIONS: {'inputs': org_inputs, 'shift_ids': [s_wait]},
        },
    )
    _issue_draft(h, 4, validation=None, person_ids=[p1])

    orig_pub_checks = former_staff.publication_checks

    def full_pub_checks(db, publication_ids, *, gone=None, **kwargs):
        return orig_pub_checks(db, publication_ids, gone=gone, department_id=kwargs.get('department_id'))

    def full_ws_checks(db, workspace_ids, fields, *, department_id=None):
        W, ids = m.Workspace, sorted(set(workspace_ids))
        scope = (W.id.in_(ids), *((W.department_id == department_id,) if department_id is not None else ()))
        return dict(db.execute(select(W.id, W.validation).where(*scope).order_by(W.id)).all())

    for role, extra in (('coordinator', ''), ('staff', ''), ('staff', '&include_colleagues=true')):
        actual, sql = _cold_days(h, role, monkeypatch, extra=extra)
        assert not sql.full_pub and not sql.full_ws
        with monkeypatch.context() as patch:
            patch.setattr(former_staff, 'publication_checks', full_pub_checks)
            patch.setattr(schedule_view, '_workspace_checks', full_ws_checks)
            expected, _ = _cold_days(h, role, patch, extra=extra)
        assert _canon(actual) == _canon(expected), (role, extra)

    # Confirm trimmed shift on cut_day+1 does NOT belong to pub_trimmed and waiting draft reports sessions_waiting=1.
    coord_body, _ = _cold_days(h, 'coordinator', monkeypatch)
    cut_plus_1 = (cut_day + timedelta(days=1)).isoformat()
    assert [entry['source'] for entry in coord_body['days'][cut_plus_1]] == [pub_replacement.id]
    wait_day = (draft_waiting.starts_on + timedelta(days=1)).isoformat()
    [wait_entry] = coord_body['days'][wait_day]
    assert wait_entry['source'] == draft_waiting.id
    assert (wait_entry['sessions_waiting'], wait_entry['errors'], wait_entry['places_open']) == (1, 0, 1)


def test_cold_schedule_days_relabels_removed_staff_and_keeps_clean_publications_narrow(backend, monkeypatch):
    h = backend
    gone_pid, stayed_pid = h.seed['people'][:2]
    gone_name = 'Synthetic Zora'
    s_gone, s_clean = str(uuid.uuid4()), str(uuid.uuid4())
    pub_gone = _issue_pub(
        h, 0,
        shifts_spec=[{'id': s_gone, 'day_offset': 1, 'hour': 8, 'people': [gone_pid]}],
        validation=lambda db, ws, sids: {
            'evaluated_at': '2026-11-01T08:00:00+00:00',
            'valid': False,
            'coverage': [{'shift_id': s_gone, 'status': 'covered', 'required': 1, 'available_eligible': 1}],
            'findings': [{
                'code': 'RESTRICTION',
                'severity': 'error',
                'person_id': gone_pid,
                'shift_id': s_gone,
                'message': f'{gone_name} assigned at {gone_name} Clinic',
            }],
            'fix_list_context': {
                'people': {gone_pid: gone_name, stayed_pid: 'Synthetic Stayed'},
                'sessions': {s_gone: {'services': [{'name': f'{gone_name} Clinic'}]}},
            },
        },
        people_snapshot={gone_pid: {'display_name': gone_name}, stayed_pid: {'display_name': 'Synthetic Stayed'}},
        person_ids=[gone_pid, stayed_pid],
    )
    _issue_pub(
        h, 1,
        shifts_spec=[{'id': s_clean, 'day_offset': 1, 'hour': 8, 'people': [stayed_pid]}],
        validation={'evaluated_at': '2026-11-01T08:00:00+00:00', 'valid': True,
                    'coverage': [{'shift_id': s_clean, 'status': 'covered', 'required': 1, 'available_eligible': 1}],
                    'findings': []},
        people_snapshot={stayed_pid: {'display_name': 'Synthetic Stayed'}},
        person_ids=[stayed_pid],
    )
    label = _leave_person(h, gone_pid, gone_name)
    assert label == former_staff_label(gone_pid)

    body, sql = _cold_days(h, 'coordinator', monkeypatch)
    # Only the publication with removed staff opened full validation (1 query); the clean one stayed narrowed.
    assert len(sql.full_pub) == 1
    assert not sql.full_ws
    gone_day = (pub_gone.starts_on + timedelta(days=1)).isoformat()
    [entry] = body['days'][gone_day]
    assert entry['issue'] == f'{label} assigned at {gone_name} Clinic'
    assert f'{gone_name} assigned' not in json.dumps(body)


def test_draft_escaped_nul_falls_back_only_on_postgresql(backend, monkeypatch):
    h = backend
    p1 = h.seed['people'][0]
    s1 = str(uuid.uuid4())
    draft = _issue_draft(
        h, 0,
        shifts_spec=[{'id': s1, 'day_offset': 1, 'hour': 8, 'people': [p1]}],
        validation={
            'note': 'Synthetic\x00 note',
            'evaluated_at': '2026-11-01T08:00:00+00:00',
            'valid': False,
            'coverage': [{'shift_id': s1, 'status': 'gap', 'required': 2, 'available_eligible': 1, 'places_needed': 2, 'places_open': 1}],
            'findings': [{'code': 'COVERAGE_GAP', 'severity': 'error', 'shift_id': s1, 'message': 'Escaped NUL gap'}],
        },
    )
    is_pg = h.app.state.engine.dialect.name == 'postgresql'
    with transaction(h.app.state.engine) as db, _recorded_both(h) as sql:
        checks = schedule_view._workspace_checks(
            db, [draft.id], schedule_view._draft_day_check_fields(),
            department_id=h.seed['department_id'],
        )
    assert len(checks[draft.id]['findings']) == 1
    assert checks[draft.id]['findings'][0]['message'] == 'Escaped NUL gap'
    assert len(sql.full_ws) == (1 if is_pg else 0)


def test_postgresql_compiled_batched_days_sql_is_cast_free_and_scoped():
    compiled = []

    class FakePostgresSession:
        no_autoflush = nullcontext()

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name='postgresql'))

        def execute(self, statement):
            compiled.append(str(statement.compile(dialect=postgresql.dialect())))
            return []

    db = FakePostgresSession()
    pub_id, pub_ws, draft_id, dep_id = [str(uuid.uuid4()) for _ in range(4)]
    pub_row = SimpleNamespace(id=pub_id, workspace_id=pub_ws, effective_until=date(2026, 11, 6))
    draft_row = SimpleNamespace(id=draft_id)

    schedule_view._prefetch_summaries(
        db,
        [('published', pub_row), ('draft', draft_row)],
        'Etc/GMT-2',
        {},
        department_id=dep_id,
    )
    # 4 queries: batched shifts, batched assignments, narrow publication checks, narrow workspace checks.
    assert len(compiled) == 4
    shifts_sql, assignments_sql, pub_check_sql, ws_check_sql = compiled
    for sql in compiled:
        lower = sql.lower()
        assert 'numeric' not in lower, sql
        assert 'jsonb' not in lower, sql
        assert not FULL_VALIDATION.search(sql), sql
        assert not FULL_WORKSPACE_VALIDATION.search(sql), sql
    assert 'from shifts' in shifts_sql.lower() and 'shifts.workspace_id' in shifts_sql.lower()
    assert 'from assignments join shifts' in assignments_sql.lower()
    for check_sql, table in ((pub_check_sql, 'publications'), (ws_check_sql, 'workspaces')):
        lower = check_sql.lower()
        assert 'strpos' in lower, check_sql
        assert 'json_typeof' in lower, check_sql
        assert f'{table}.department_id =' in lower, check_sql


def test_another_organisation_never_leaks_workspace_checks(backend):
    h = backend
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, None)
    there = SimpleNamespace(
        organisation=other['organisation_id'],
        department=other['department_id'],
        identity=other['identities'][OTHER + 'coordinator'],
        type=other['type'],
        location=other['location'],
        service=other['service'],
    )
    foreign_draft = _issue_draft(
        h, 0, at=there,
        validation={'coverage': [], 'findings': [{'code': 'BALANCE_GOAL', 'severity': 'error', 'message': 'Foreign'}]},
    )
    with transaction(h.app.state.engine) as db:
        assert schedule_view._workspace_checks(
            db, [foreign_draft.id], schedule_view._draft_day_check_fields(),
            department_id=h.seed['department_id'],
        ) == {}


@pytest.mark.postgres
def test_row_security_hides_another_organisations_schedule_days_checks(pg, owned):  # noqa: F811
    runtime_harness, first, second = owned
    p1 = pg.seed['people'][0]
    pub = _issue_pub(
        pg, 0,
        validation={'coverage': [], 'findings': [{'code': 'BALANCE_GOAL', 'severity': 'warning', 'person_id': p1}]},
        person_ids=[p1],
    )
    draft = _issue_draft(
        pg, 1,
        validation={'coverage': [], 'findings': [{'code': 'BALANCE_GOAL', 'severity': 'error', 'message': 'Own draft'}]},
        person_ids=[p1],
    )
    dep = pg.seed['department_id']

    def read_as(org):
        with transaction(runtime_harness.app.state.engine) as db:
            bind_organisation(db, org['id'])
            pub_checks = former_staff.publication_checks(
                db, [pub.id], gone={}, fields=schedule_view._PUBLISHED_DAY_CHECK_FIELDS, department_id=dep,
            )
            ws_checks = schedule_view._workspace_checks(
                db, [draft.id], schedule_view._draft_day_check_fields(), department_id=dep,
            )
            return pub_checks, ws_checks

    pub_1, ws_1 = read_as(first)
    assert pub.id in pub_1 and draft.id in ws_1
    pub_2, ws_2 = read_as(second)
    assert pub_2 == {} and ws_2 == {}
