"""Narrowed Publication.validation reads match full-blob reads across SQLite and PostgreSQL (#4853)."""
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, time, timedelta, timezone
import json
import re
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import JSON, Text, cast, event, literal, text
from sqlalchemy.dialects import postgresql

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.services import former_staff, schedule_view, timeline, whereabouts
from apps.api.services.audit_log import former_staff_label
from apps.api.settings import quota_policy_limit
from packages.contracts.schemas import CATALOGUE_SCHEMAS
from packages.domain.input_manifest import digest, toolchain
from packages.domain.validation import check_contracts
from .clock_support import freeze_clock
from .test_organisation_isolation import OTHER, second_organisation
from .test_organisation_row_security import owned  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401

ZONE = 'Etc/GMT-2'
FIRST = date(2026, 11, 2)
FULL_VALIDATION = re.compile(r'(?:SELECT|,)\s+publications\.validation(?: AS \w+)?\s*(?:,|FROM)')


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def backend(request):
    return request.getfixturevalue(request.param)


def _actor(h, role='coordinator', *, person_id=None, roles=None):
    role_set = set(roles or (role,))
    return SimpleNamespace(
        organisation_id=h.seed['organisation_id'],
        department_id=h.seed['department_id'],
        identity_id=h.seed['identities'][role],
        person_id=person_id,
        roles=role_set,
        is_test=False,
        support_grant_id=None,
        permits=lambda *allowed: bool(role_set & set(allowed)),
    )


def _zone(h):
    with transaction(h.app.state.engine) as db:
        return db.get(m.Organisation, h.seed['organisation_id']).timezone


def _place(h):
    return SimpleNamespace(
        organisation=h.seed['organisation_id'],
        department=h.seed['department_id'],
        identity=h.seed['identities']['coordinator'],
        type=h.seed['type'],
        location=h.seed['locations'][0],
        service=h.seed['services'][0],
    )


def _fresh_manifest(db, organisation_id, content_revision=1):
    org = db.get(m.Organisation, organisation_id)
    return {
        'dirty_hint': {
            'input_revision': org.input_revision,
            'availability_revision': org.availability_revision,
            'content_revision': content_revision,
        },
        'components': {'toolchain': digest(toolchain(quota_policy_limit()))},
    }


def _issue_pub(h, week, *, validation, at=None, shifts_spec=None, people_snapshot=None,
               person_ids=(), raw_validation=None, sequence=None, disable_pg_triggers=False):
    """Insert a published week directly with controlled validation payload."""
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
            department_id=at.department, name=f'Synthetic week {week}',
            starts_on=starts, ends_on=ends, created_by=at.identity, last_edited_by=at.identity,
            content_revision=1,
        )
        db.add(ws)
        db.flush()
        shift_ids = []
        linked_people = set(person_ids)
        for spec in shifts_spec:
            sid = spec.get('id') or str(uuid.uuid4())
            shift_ids.append(sid)
            begins = datetime.combine(starts + timedelta(days=spec.get('day_offset', 1)),
                                      time(spec.get('hour', 8)), timezone.utc)
            db.add(m.Shift(
                id=sid, workspace_id=ws.id, assignment_type_id=typ.id, type_revision=typ.revision,
                type_snapshot={'name': typ.name, 'short_code': typ.short_code, 'definition': typ.definition},
                location_id=at.location, start=begins, end=begins + timedelta(hours=2),
            ))
            db.flush()
            db.add(m.ShiftService(shift_id=sid, service_id=at.service))
            for pid in spec.get('people', ()):
                linked_people.add(pid)
                db.add(m.Assignment(
                    shift_id=sid, person_id=pid,
                    start=begins, end=begins + timedelta(hours=2),
                ))
        db.flush()
        ws.status = 'published'
        db.flush()
        val = validation(db, ws, shift_ids) if callable(validation) else validation
        if raw_validation is not None:
            raw = raw_validation(db, ws, shift_ids) if callable(raw_validation) else raw_validation
            val_col = cast(literal(raw, Text), JSON) if db.get_bind().dialect.name == 'postgresql' else literal(raw, Text)
        else:
            val_col = {'contracts': check_contracts(), **val} if isinstance(val, dict) else val
        snapshot = {'shifts': [], 'people': people_snapshot or {}}
        pub = m.Publication(
            workspace_id=ws.id, department_id=at.department,
            sequence=sequence if sequence is not None else 500 + week,
            starts_on=starts, ends_on=ends, current=True,
            published_by=at.identity, fingerprint='0' * 64,
            snapshot=snapshot, validation=val_col,
        )
        disable_triggers = disable_pg_triggers and db.get_bind().dialect.name == 'postgresql'
        if disable_triggers:
            db.execute(text('ALTER TABLE publications DISABLE TRIGGER USER'))
        try:
            db.add(pub)
            db.flush()
        finally:
            if disable_triggers:
                db.execute(text('ALTER TABLE publications ENABLE TRIGGER USER'))
        for pid in sorted(linked_people):
            db.add(m.PublicationPerson(publication_id=pub.id, person_id=pid))
        db.flush()
        return SimpleNamespace(id=pub.id, workspace_id=ws.id, shift_ids=shift_ids, starts_on=starts, ends_on=ends)


@contextmanager
def _recorded(h):
    found = SimpleNamespace(full=[], statements=[])

    def executed(_conn, _cursor, statement, _params, _ctx, _many):
        found.statements.append(statement)
        if FULL_VALIDATION.search(statement):
            found.full.append(statement)

    event.listen(h.app.state.engine, 'before_cursor_execute', executed)
    try:
        yield found
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', executed)


def _canon(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()


def _leave_person(h, ident, display_name):
    row = next(r for r in h.get('admin', '/api/catalogues?include=people')['people'] if r['id'] == ident)
    known = CATALOGUE_SCHEMAS['people'].model_fields
    updated = h.configure('people', {**{k: v for k, v in row.items() if k in known},
                                     'display_name': display_name, 'active': False}, ident, row['revision'])['record']
    return h.command('admin', 'person.anonymise', {'reason': 'Synthetic leaver'}, ident, updated['revision'])['record']['display_name']


def test_publication_checks_narrowed_fields_and_change_findings_fallback(backend):
    h = backend
    p1, p2 = h.seed['people'][:2]
    s1, s2, s3 = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    # 12 items to catch integer vs lexicographic ordering ('10' < '2') on SQLite json_each.key.
    ordered_findings = [
        {'code': 'BALANCE_GOAL', 'severity': 'warning', 'person_id': p1, 'shift_id': s1, 'index': i,
         'message': f'Synthetic item {i} – Überstunden 研修'}
        for i in range(12)
    ] + [{'code': 'BALANCE_GOAL', 'severity': 'warning', 'person_id': p2, 'shift_id': s2, 'index': 99}]

    pub_regular = _issue_pub(h, 0, validation={
        'coverage': [
            {'shift_id': s1, 'status': 'ok', 'required': 1, 'available_eligible': 1},
            {'shift_id': s2, 'status': 'gap', 'required': 2, 'available_eligible': 1},
            {'shift_id': s3, 'status': 'closed', 'required': 0, 'available_eligible': 0},
        ],
        'findings': ordered_findings,
        'score': {'score': 88, 'heavy': 'x' * 2000},
        'fix_list_context': {'people': {p1: 'A'}},
    })
    pub_amended = _issue_pub(h, 1, validation={
        'change_findings': [{'code': 'RESTRICTION', 'severity': 'error', 'person_id': p1, 'shift_id': s1}],
        'findings': [{'code': 'OLD_FINDING', 'severity': 'error', 'person_id': p1, 'shift_id': s1}],
    })
    pub_empty_change = _issue_pub(h, 2, validation={
        'change_findings': [],
        'findings': [{'code': 'SHOULD_NOT_FALLBACK', 'severity': 'error', 'person_id': p1, 'shift_id': s1}],
    })
    pub_malformed = _issue_pub(h, 3, validation={
        'coverage': {'not': 'a list'},
        'findings': [None, 123, 'str', [], {'shift_id': 123, 'person_id': p1},
                     {'shift_id': s1, 'person_id': p1, 'code': 'OK'}],
    })
    pub_bare = _issue_pub(h, 4, validation={})

    pub_ids = [pub_regular.id, pub_amended.id, pub_empty_change.id, pub_malformed.id, pub_bare.id]
    dep = h.seed['department_id']

    with transaction(h.app.state.engine) as db:
        full_all = former_staff.publication_checks(db, pub_ids, department_id=dep)

    # 1. Top-level field narrowing with ('change_findings', 'findings') fallback.
    with transaction(h.app.state.engine) as db, _recorded(h) as sql:
        narrow = former_staff.publication_checks(
            db, pub_ids, fields=(('change_findings', 'findings'),), department_id=dep)
    assert not sql.full
    expected = {pid: former_staff._project_check(full_all[pid], (('change_findings', 'findings'),)) for pid in pub_ids}
    assert _canon(narrow) == _canon(expected)
    assert narrow[pub_empty_change.id] == {'change_findings': []}
    assert 'findings' not in narrow[pub_amended.id]
    assert 'change_findings' not in narrow[pub_regular.id]

    # 2. Array-filtered narrowing by shift_ids (preserving order of >10 elements).
    with transaction(h.app.state.engine) as db, _recorded(h) as sql:
        by_shift = former_staff.publication_checks(
            db, pub_ids, fields=('coverage', 'findings'), shift_ids={s1}, department_id=dep)
    assert not sql.full
    expected_shift = {
        pid: former_staff._project_check(full_all[pid], (('coverage',), ('findings',)), shift_ids={s1})
        for pid in pub_ids
    }
    assert _canon(by_shift) == _canon(expected_shift)
    assert [f['index'] for f in by_shift[pub_regular.id]['findings']] == list(range(12))

    # 3. Array-filtered narrowing by person_ids with change_findings fallback.
    with transaction(h.app.state.engine) as db, _recorded(h) as sql:
        by_person = former_staff.publication_checks(
            db, pub_ids, fields=(('change_findings', 'findings'),), person_ids={p1}, department_id=dep)
    assert not sql.full
    expected_person = {
        pid: former_staff._project_check(full_all[pid], (('change_findings', 'findings'),), person_ids={p1})
        for pid in pub_ids
    }
    assert _canon(by_person) == _canon(expected_person)
    assert by_person[pub_empty_change.id] == {'change_findings': []}

    # 4. Empty publication_ids and empty shift_ids/person_ids do not load full blobs.
    with transaction(h.app.state.engine) as db, _recorded(h) as sql:
        assert former_staff.publication_checks(db, [], fields=('findings',), department_id=dep) == {}
    assert not sql.statements
    with transaction(h.app.state.engine) as db, _recorded(h) as sql:
        empty_filter = former_staff.publication_checks(
            db, pub_ids, fields=('coverage', 'findings'), shift_ids=set(), department_id=dep)
    assert not sql.full
    assert _canon(empty_filter) == _canon({
        pid: former_staff._project_check(full_all[pid], (('coverage',), ('findings',)), shift_ids=set())
        for pid in pub_ids
    })


def test_publication_checks_removed_staff_uses_full_read_and_preserves_other_names(backend):
    h = backend
    gone_pid, stayed_pid = h.seed['people'][:2]
    gone_name = 'Synthetic Zora'
    shift_id = str(uuid.uuid4())
    # Place name containing the former staff member's name appears ONLY in fix_list_context, outside findings.
    validation = {
        'findings': [{
            'code': 'BALANCE_GOAL', 'severity': 'warning', 'person_id': gone_pid, 'shift_id': shift_id,
            'message': f'{gone_name} assigned at {gone_name} Clinic',
        }],
        'coverage': [{'shift_id': shift_id, 'status': 'ok'}],
        'fix_list_context': {
            'people': {gone_pid: gone_name, stayed_pid: 'Synthetic Stayed'},
            'sessions': {shift_id: {'services': [{'name': f'{gone_name} Clinic'}]}},
        },
    }
    pub_gone = _issue_pub(
        h, 0, validation=validation,
        people_snapshot={gone_pid: {'display_name': gone_name}, stayed_pid: {'display_name': 'Synthetic Stayed'}},
        person_ids=[gone_pid, stayed_pid],
    )
    pub_clean = _issue_pub(
        h, 1, validation={'findings': [{'code': 'BALANCE_GOAL', 'severity': 'warning', 'person_id': stayed_pid, 'shift_id': shift_id}]},
        people_snapshot={stayed_pid: {'display_name': 'Synthetic Stayed'}},
        person_ids=[stayed_pid],
    )
    label = _leave_person(h, gone_pid, gone_name)
    assert label == former_staff_label(gone_pid)

    dep = h.seed['department_id']
    with transaction(h.app.state.engine) as db:
        full_expected = former_staff.publication_checks(db, [pub_gone.id, pub_clean.id], department_id=dep)
    with transaction(h.app.state.engine) as db, _recorded(h) as sql:
        narrowed = former_staff.publication_checks(
            db, [pub_gone.id, pub_clean.id],
            fields=('coverage', 'findings'), shift_ids={shift_id}, department_id=dep)

    # Only the publication with removed staff opened full validation (1 query); the clean one stayed narrowed.
    assert len(sql.full) == 1
    expected = {
        pid: former_staff._project_check(full_expected[pid], (('coverage',), ('findings',)), shift_ids={shift_id})
        for pid in (pub_gone.id, pub_clean.id)
    }
    assert _canon(narrowed) == _canon(expected)
    msg = narrowed[pub_gone.id]['findings'][0]['message']
    assert msg == f'{label} assigned at {gone_name} Clinic'


def test_timeline_skips_findings_when_checks_are_stale_and_matches_full_read(backend, monkeypatch):
    h = backend
    p1, p2 = h.seed['people'][:2]
    actor = _actor(h)
    zone = _zone(h)
    target_rev = 9001

    def manifest_at(db, content_revision, *, input_revision=target_rev, avail_revision=None, tc=None):
        org = db.get(m.Organisation, h.seed['organisation_id'])
        return {
            'dirty_hint': {
                'input_revision': input_revision,
                'availability_revision': org.availability_revision if avail_revision is None else avail_revision,
                'content_revision': content_revision,
            },
            'components': {'toolchain': tc if tc is not None else digest(toolchain(quota_policy_limit()))},
        }

    pub_fresh = _issue_pub(h, 0, validation=lambda db, ws, sids: {
        'input_manifest': manifest_at(db, ws.content_revision),
        'findings': [
            {'code': 'BALANCE_GOAL', 'severity': 'warning', 'person_id': p1, 'shift_id': sids[0],
             'message': 'Fresh finding'},
            {'code': 'BALANCE_GOAL', 'severity': 'warning', 'person_id': p2, 'shift_id': sids[0],
             'message': 'Other person'},
        ],
    }, person_ids=[p1, p2])
    pub_amended = _issue_pub(h, 1, validation=lambda db, ws, sids: {
        'input_manifest': manifest_at(db, ws.content_revision),
        'change_findings': [
            {'code': 'RESTRICTION', 'severity': 'error', 'person_id': p1, 'shift_id': sids[0],
             'message': 'Amendment finding'},
        ],
        'findings': [
            {'code': 'STALE_ORIGIN', 'severity': 'error', 'person_id': p1, 'shift_id': sids[0],
             'message': 'Must not be used when change_findings exists'},
        ],
    }, person_ids=[p1])
    _issue_pub(h, 2, validation=lambda db, ws, sids: {
        'input_manifest': manifest_at(db, ws.content_revision, tc='outdated-toolchain-digest'),
        'findings': [{'code': 'BALANCE_GOAL', 'severity': 'error', 'person_id': p1, 'shift_id': sids[0]}],
    }, person_ids=[p1])
    _issue_pub(h, 3, validation=lambda db, ws, sids: {
        'input_manifest': manifest_at(db, ws.content_revision, input_revision=-1, avail_revision=-1),
        'findings': [{'code': 'BALANCE_GOAL', 'severity': 'error', 'person_id': p1, 'shift_id': sids[0]}],
    }, person_ids=[p1])

    start, end = FIRST, FIRST + timedelta(weeks=5)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision = target_rev

    # Fresh + mixed stale: only fresh checks are queried via publication_checks, no full validation loaded.
    seen_pub_ids = []
    orig_pub_checks = former_staff.publication_checks

    def spy_pub_checks(db, publication_ids, **kwargs):
        seen_pub_ids.append(sorted(set(publication_ids)))
        return orig_pub_checks(db, publication_ids, **kwargs)

    with transaction(h.app.state.engine) as db, monkeypatch.context() as patch, _recorded(h) as sql:
        patch.setattr(former_staff, 'publication_checks', spy_pub_checks)
        actual = timeline._stored_findings(db, actor, start, end, {p1}, zone)
    assert not sql.full
    assert seen_pub_ids == [sorted([pub_fresh.id, pub_amended.id])]
    assert [f['message'] for f in actual] == ['Fresh finding', 'Amendment finding']

    # Now bump availability_revision (like a leave edit): ALL checks become stale -> publication_checks never called!
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        org.availability_revision += 1
    seen_pub_ids.clear()
    with transaction(h.app.state.engine) as db, monkeypatch.context() as patch, _recorded(h) as sql:
        patch.setattr(former_staff, 'publication_checks', spy_pub_checks)
        stale_actual = timeline._stored_findings(db, actor, start, end, {p1}, zone)
    assert stale_actual == []
    assert seen_pub_ids == []
    assert not sql.full


def test_timeline_stored_findings_relabels_removed_staff(backend):
    h = backend
    gone_pid = h.seed['people'][0]
    gone_name = 'Synthetic Zora'
    actor = _actor(h)
    zone = _zone(h)
    target_rev = 9002
    _issue_pub(
        h, 0,
        validation=lambda db, ws, sids: {
            'input_manifest': {
                'dirty_hint': {
                    'input_revision': target_rev,
                    'availability_revision': db.get(m.Organisation, h.seed['organisation_id']).availability_revision,
                    'content_revision': ws.content_revision,
                },
                'components': {'toolchain': digest(toolchain(quota_policy_limit()))},
            },
            'findings': [{
                'code': 'BALANCE_GOAL', 'severity': 'warning', 'person_id': gone_pid, 'shift_id': sids[0],
                'message': f'{gone_name} assigned at {gone_name} Clinic',
            }],
            'fix_list_context': {
                'people': {gone_pid: gone_name},
                'sessions': {sids[0]: {'services': [{'name': f'{gone_name} Clinic'}]}},
            },
        },
        people_snapshot={gone_pid: {'display_name': gone_name}},
        person_ids=[gone_pid],
    )
    label = _leave_person(h, gone_pid, gone_name)
    assert label == former_staff_label(gone_pid)
    # Keep the publication fresh so _stored_findings reads its findings after anonymisation.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision = target_rev
    with transaction(h.app.state.engine) as db:
        findings = timeline._stored_findings(db, actor, FIRST, FIRST + timedelta(weeks=2), {gone_pid}, zone)
    assert len(findings) == 1
    assert findings[0]['message'] == f'{label} assigned at {gone_name} Clinic'


def test_whereabouts_closed_sessions_filtered_in_sql(backend):
    h = backend
    p1 = h.seed['people'][0]
    s_closed, s_open = str(uuid.uuid4()), str(uuid.uuid4())
    pub_main = _issue_pub(h, 0, shifts_spec=[
        {'id': s_closed, 'day_offset': 1, 'hour': 8, 'people': [p1]},
        {'id': s_open, 'day_offset': 2, 'hour': 8, 'people': [p1]},
    ], validation={
        'coverage': [
            {'shift_id': s_closed, 'status': 'closed', 'required': 0},
            {'shift_id': s_open, 'status': 'ok', 'required': 1},
            {'shift_id': None, 'status': 'closed'},
            {'shift_id': 12345, 'status': 'closed'},
            None, 123, 'not-an-object', [],
        ],
    }, person_ids=[p1])
    pub_non_list = _issue_pub(h, 1, validation={'coverage': {'a': {'shift_id': s_open, 'status': 'closed'}}})
    pub_null_cov = _issue_pub(h, 2, validation={'coverage': None})
    pub_missing_cov = _issue_pub(h, 3, validation={})

    pub_ids = [pub_main.id, pub_non_list.id, pub_null_cov.id, pub_missing_cov.id]
    with transaction(h.app.state.engine) as db, _recorded(h) as sql:
        closed = whereabouts._closed_shift_ids(db, h.seed['department_id'], pub_ids)
    assert not sql.full
    assert any('whereabouts_coverage' in stmt for stmt in sql.statements)
    assert closed == {s_closed}

    # End-to-end whereabouts.read_work excludes closed shift and keeps open shift.
    actor = _actor(h)
    zone = _zone(h)
    with transaction(h.app.state.engine) as db, _recorded(h) as sql:
        work, _, _, _ = whereabouts.read_work(
            db, actor, {p1}, FIRST, FIRST + timedelta(weeks=1), zone, {'published'}, bucket='day')
    assert not sql.full
    # Day 1 shift was closed -> 0 duties; day 2 shift was open -> 1 duty.
    assert (FIRST + timedelta(days=1)) not in work[p1]
    assert work[p1][FIRST + timedelta(days=2)]['duties'] == 1


def test_schedule_view_sessions_narrows_coverage_and_findings_for_planner_and_staff(backend, monkeypatch):
    h = backend
    p1, p2 = h.seed['people'][:2]
    s_vis, s_other = str(uuid.uuid4()), str(uuid.uuid4())
    _issue_pub(h, 0, shifts_spec=[
        {'id': s_vis, 'day_offset': 1, 'hour': 8, 'people': [p1]},
        {'id': s_other, 'day_offset': 5, 'hour': 8, 'people': [p2]},
    ], validation={
        'coverage': [
            {'shift_id': s_vis, 'status': 'gap', 'required': 2, 'available_eligible': 1, 'places_needed': 2, 'places_open': 1},
            {'shift_id': s_other, 'status': 'ok', 'required': 1, 'available_eligible': 1, 'places_needed': 1, 'places_open': 0},
        ],
        'findings': [
            {'code': 'COVERAGE_GAP', 'severity': 'error', 'shift_id': s_vis, 'message': 'Need 1 more'},
            {'code': 'COVERAGE_GAP', 'severity': 'error', 'shift_id': s_other, 'message': 'Outside window'},
            {'code': 'MAX_HOURS', 'severity': 'error', 'shift_id': s_vis, 'person_id': p1, 'message': 'Own shift issue'},
            {'code': 'BALANCE_GOAL', 'severity': 'warning', 'shift_id': None, 'person_id': p1, 'message': 'Own period issue'},
            {'code': 'BALANCE_GOAL', 'severity': 'warning', 'shift_id': None, 'person_id': p2, 'message': 'Other person issue'},
        ],
        'score': {'score': 70},
    }, person_ids=[p1, p2])

    win_start, win_end = FIRST, FIRST + timedelta(days=3)
    planner = _actor(h, 'coordinator')
    staff = _actor(h, 'staff', person_id=p1, roles={'staff'})
    orig = former_staff.publication_checks

    def full_only(db, publication_ids, *, gone=None, **kwargs):
        return orig(db, publication_ids, gone=gone)

    fixed_now = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)
    for viewer in (planner, staff):
        with transaction(h.app.state.engine) as db, monkeypatch.context() as patch, _recorded(h) as sql:
            freeze_clock(patch, fixed_now)
            _, actual = schedule_view.sessions(db, viewer, win_start, win_end)
        assert not sql.full
        with transaction(h.app.state.engine) as db, monkeypatch.context() as patch:
            freeze_clock(patch, fixed_now)
            patch.setattr(former_staff, 'publication_checks', full_only)
            _, expected = schedule_view.sessions(db, viewer, win_start, win_end)
        assert _canon(actual) == _canon(expected)

    # Confirm planner got only visible shift coverage/findings, and staff got own shift + period findings.
    with transaction(h.app.state.engine) as db:
        _, p_body = schedule_view.sessions(db, planner, win_start, win_end)
        _, s_body = schedule_view.sessions(db, staff, win_start, win_end)
    assert [r['shift_id'] for r in p_body['coverage']] == [s_vis]
    assert {f['shift_id'] for f in p_body['findings']} == {s_vis}
    assert {f['code'] for f in s_body['findings']} == {'MAX_HOURS', 'BALANCE_GOAL'}


def test_escaped_nul_falls_back_only_on_postgresql(backend):
    h = backend
    p1 = h.seed['people'][0]
    s_closed = str(uuid.uuid4())
    # PostgreSQL BEFORE INSERT contract triggers evaluate NEW.validation->'contracts'->>..., which rejects \u0000.
    # Disable user triggers only for this legacy-row seed so the PG read fallback path is exercised end-to-end.
    pub_nul = _issue_pub(h, 0, shifts_spec=[{'id': s_closed, 'day_offset': 1, 'hour': 8, 'people': [p1]}],
                         validation=lambda db, ws, sids: {
                             'note': 'Synthetic\x00 note',
                             'input_manifest': _fresh_manifest(db, h.seed['organisation_id'], ws.content_revision),
                             'coverage': [{'shift_id': s_closed, 'status': 'closed', 'required': 0}],
                             'findings': [{'code': 'BALANCE_GOAL', 'severity': 'warning', 'person_id': p1, 'shift_id': s_closed}],
                         }, person_ids=[p1], disable_pg_triggers=True)
    dep = h.seed['department_id']
    is_pg = h.app.state.engine.dialect.name == 'postgresql'

    with transaction(h.app.state.engine) as db, _recorded(h) as sql:
        closed = whereabouts._closed_shift_ids(db, dep, [pub_nul.id])
    assert closed == {s_closed}
    assert len(sql.full) == (1 if is_pg else 0)

    with transaction(h.app.state.engine) as db, _recorded(h) as sql:
        _, stamps = former_staff.publication_manifest_stamps(db, [pub_nul.id], department_id=dep)
    dirty, tc = stamps[pub_nul.id]
    assert isinstance(dirty, dict) and tc == digest(toolchain(quota_policy_limit()))
    assert len(sql.full) == (1 if is_pg else 0)

    with transaction(h.app.state.engine) as db, _recorded(h) as sql:
        narrow = former_staff.publication_checks(db, [pub_nul.id], fields=('findings',), department_id=dep)
    assert len(narrow[pub_nul.id]['findings']) == 1
    assert len(sql.full) == (1 if is_pg else 0)

    with transaction(h.app.state.engine) as db, _recorded(h) as sql:
        filtered = former_staff.publication_checks(
            db, [pub_nul.id], fields=(('change_findings', 'findings'),), person_ids={p1}, department_id=dep)
    assert len(filtered[pub_nul.id]['findings']) == 1
    assert len(sql.full) == (1 if is_pg else 0)


def test_postgresql_compiled_sql_has_no_unsafe_casts_and_scopes_department(monkeypatch):
    compiled = []

    class FakePostgresSession:
        no_autoflush = nullcontext()

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name='postgresql'))

        def get(self, model, ident):
            return SimpleNamespace(id=ident, input_revision=1, availability_revision=1)

        def execute(self, statement):
            compiled.append(str(statement.compile(dialect=postgresql.dialect())))
            return []

    db = FakePostgresSession()
    pub_id, dep_id, org_id, shift_id, person_id, ws_id = [str(uuid.uuid4()) for _ in range(6)]

    former_staff._read_narrow_checks(db, [pub_id], (('change_findings', 'findings'), ('coverage',)), department_id=dep_id)
    former_staff._read_filtered_checks(
        db, [pub_id], (('coverage',), ('change_findings', 'findings')),
        shift_ids={shift_id}, person_ids={person_id}, department_id=dep_id,
    )
    whereabouts._closed_shift_ids(db, dep_id, [pub_id])

    from apps.api.services import schedule as schedule_svc
    fake_pub = SimpleNamespace(id=pub_id, workspace_id=ws_id, starts_on=FIRST, ends_on=FIRST + timedelta(weeks=1),
                               effective_until=None)
    actor = SimpleNamespace(organisation_id=org_id, department_id=dep_id)
    with monkeypatch.context() as patch:
        patch.setattr(schedule_svc, 'current_publications', lambda *args, **kwargs: [fake_pub])
        assert timeline._stored_findings(db, actor, FIRST, FIRST + timedelta(weeks=1), {person_id}, ZONE) == []

    assert len(compiled) == 4
    for idx, sql in enumerate(compiled):
        lower = sql.lower()
        assert 'numeric' not in lower, sql
        assert 'jsonb' not in lower, sql
        assert 'strpos' in lower, sql
        assert 'publications.department_id =' in lower, sql
        assert not FULL_VALIDATION.search(sql), sql
        if idx < 3:
            assert 'json_typeof' in lower, sql
    assert 'json_array_elements' in compiled[1].lower()
    assert 'json_array_elements' in compiled[2].lower()
    assert 'input_manifest' in compiled[3].lower() or 'dirty_hint' in compiled[3].lower() or '->' in compiled[3]


def test_another_organisation_never_leaks_narrowed_validation(backend):
    h = backend
    p1 = h.seed['people'][0]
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
    s_other = str(uuid.uuid4())
    foreign_pub = _issue_pub(
        h, 0, at=there, shifts_spec=[{'id': s_other, 'day_offset': 1, 'hour': 8, 'people': []}],
        validation={
            'coverage': [{'shift_id': s_other, 'status': 'closed', 'required': 0}],
            'findings': [{'code': 'BALANCE_GOAL', 'severity': 'error', 'shift_id': s_other, 'person_id': p1}],
        },
    )
    dep = h.seed['department_id']
    with transaction(h.app.state.engine) as db:
        assert former_staff.publication_checks(
            db, [foreign_pub.id], fields=('coverage', 'findings'), department_id=dep) == {}
        assert former_staff.publication_checks(
            db, [foreign_pub.id], fields=('coverage', 'findings'), shift_ids={s_other}, department_id=dep) == {}
        assert whereabouts._closed_shift_ids(db, dep, [foreign_pub.id]) == set()


@pytest.mark.postgres
def test_row_security_hides_another_organisations_validation(pg, owned):  # noqa: F811
    runtime_harness, first, second = owned
    s_closed = str(uuid.uuid4())
    p1 = pg.seed['people'][0]
    pub = _issue_pub(
        pg, 0, shifts_spec=[{'id': s_closed, 'day_offset': 1, 'hour': 8, 'people': [p1]}],
        validation={
            'coverage': [{'shift_id': s_closed, 'status': 'closed', 'required': 0}],
            'findings': [{'code': 'BALANCE_GOAL', 'severity': 'warning', 'shift_id': s_closed, 'person_id': p1}],
        },
        person_ids=[p1],
    )
    dep = pg.seed['department_id']

    def read_as(org):
        with transaction(runtime_harness.app.state.engine) as db:
            bind_organisation(db, org['id'])
            narrow = former_staff.publication_checks(db, [pub.id], fields=('coverage', 'findings'), department_id=dep)
            filtered = former_staff.publication_checks(
                db, [pub.id], fields=('coverage', 'findings'), shift_ids={s_closed}, department_id=dep)
            closed = whereabouts._closed_shift_ids(db, dep, [pub.id])
            return narrow, filtered, closed

    narrow_1, filtered_1, closed_1 = read_as(first)
    assert pub.id in narrow_1 and pub.id in filtered_1 and closed_1 == {s_closed}
    narrow_2, filtered_2, closed_2 = read_as(second)
    assert narrow_2 == {} and filtered_2 == {} and closed_2 == set()
