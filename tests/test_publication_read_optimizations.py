"""Narrow reads, deferred validation, and single-pass encoding for publication detail, reports, and changes (#4823)."""
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, time, timedelta, timezone
import json
import re
from types import SimpleNamespace
import uuid
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event, select, text, true
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import defer
from sqlalchemy.orm.attributes import set_committed_value

from apps.api import main, models as m, serialization, snapshots
from apps.api.db import bind_organisation, transaction
from apps.api.services import publication_facts, schedule
from packages.domain import rota_summary
from packages.domain.time import aware
from packages.domain.validation import check_contracts
from packages.web_assets import WEB
from .clock_support import freeze_clock
from .test_organisation_isolation import OTHER, second_organisation
from .test_organisation_row_security import owned  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401
from .test_former_staff_label import FIRST as FORMER_NAME, leave, person as rename_person

ZONE = 'Etc/GMT-2'
FIRST = date(2026, 10, 4)

# Whole JSON columns selected bare (not inside a SQL JSON operator or strpos cast).
FULL_PUB_SNAPSHOT = re.compile(r'(?:SELECT|,)\s+publications\.snapshot(?: AS \w+)?\s*(?:,|FROM)')
FULL_PUB_VALIDATION = re.compile(r'(?:SELECT|,)\s+publications\.validation(?: AS \w+)?\s*(?:,|FROM)')
ANY_PUB_VALIDATION = re.compile(r'publications\.validation')
ANY_PUB_SNAPSHOT = re.compile(r'publications\.snapshot')


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def backend(request):
    return request.getfixturevalue(request.param)


def _ensure_print_asset(monkeypatch):
    if not (WEB / 'index.html').exists():
        monkeypatch.setattr(main, 'asset_url', lambda name, *_: f'/assets/{name}')


@contextmanager
def recorded_sql(h):
    found = SimpleNamespace(all=[], full_snapshot=[], full_validation=[], any_validation=[], any_snapshot=[])

    def executed(_connection, _cursor, statement, _parameters, _context, _many):
        found.all.append(statement)
        if FULL_PUB_SNAPSHOT.search(statement):
            found.full_snapshot.append(statement)
        if FULL_PUB_VALIDATION.search(statement):
            found.full_validation.append(statement)
        if ANY_PUB_VALIDATION.search(statement):
            found.any_validation.append(statement)
        if ANY_PUB_SNAPSHOT.search(statement):
            found.any_snapshot.append(statement)

    event.listen(h.app.state.engine, 'before_cursor_execute', executed)
    try:
        yield found
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', executed)


def _shift(h, day, start_hour, end_hour, people, *, shift_id=None, cancelled=False, closed=False, zone=ZONE):
    tz = ZoneInfo(zone)
    start = datetime.combine(day, time(start_hour), tz).isoformat()
    end = datetime.combine(day, time(end_hour), tz).isoformat()
    return {
        'id': shift_id or str(uuid.uuid4()),
        'assignment_type_id': h.seed['type'],
        'location_id': h.seed['locations'][0],
        'service_ids': [h.seed['services'][0]],
        'start': start,
        'end': end,
        'cancelled': cancelled,
        'closed': closed,
        'participants': [{'id': str(uuid.uuid4()), 'person_id': pid, 'start': start, 'end': end, 'overtime': False}
                         for pid in people],
    }


def _place(h):
    return SimpleNamespace(
        organisation=h.seed['organisation_id'],
        department=h.seed['department_id'],
        identity=h.seed['identities']['coordinator'],
    )


def _insert_publication(h, starts, ends, *, sequence, snapshot, validation=None, supersedes_id=None,
                        effective_until=None, current=True, at=None, person_ids=(), disable_pg_triggers: bool = False):
    at = at or _place(h)
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, at.organisation)
        workspace = m.Workspace(
            department_id=at.department,
            name=f'Synthetic pub {sequence}',
            starts_on=starts,
            ends_on=ends,
            status='published' if current else 'superseded',
            created_by=at.identity,
            last_edited_by=at.identity,
        )
        db.add(workspace)
        db.flush()
        pub = m.Publication(
            workspace_id=workspace.id,
            department_id=at.department,
            sequence=sequence,
            starts_on=starts,
            ends_on=ends,
            current=current,
            supersedes_id=supersedes_id,
            effective_until=effective_until,
            published_by=at.identity,
            fingerprint='0' * 64,
            snapshot=snapshot,
            validation=({'valid': True, 'contracts': check_contracts()} if validation is None
                        else {'contracts': check_contracts(), **validation}),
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
        for pid in person_ids:
            db.add(m.PublicationPerson(publication_id=pub.id, person_id=pid))
        db.flush()
        return SimpleNamespace(id=pub.id, workspace_id=workspace.id)


def _reference_publication_changes(db, pub, previous):
    """Pre-#4823 reference logic using in_force_snapshot."""
    if previous is None:
        return {'publication_id': pub.id, 'supersedes_id': None, 'days': []}
    zone = (ZoneInfo(pub.snapshot['timezone']) if pub.snapshot.get('timezone')
            else ZoneInfo(db.get(m.Organisation, db.get(m.Department, pub.department_id).organisation_id).timezone))

    def sessions(snapshot):
        rows = {}
        for sh in snapshot['shifts']:
            key = (sh['assignment_type_id'], sh['location_id'], aware(sh['start']).isoformat(), aware(sh['end']).isoformat())
            rows.setdefault(key, []).append((
                bool(sh.get('cancelled') or sh.get('closed')),
                tuple(sorted(p['person_id'] for p in sh['participants'])),
            ))
        return rows

    before = sessions(schedule.in_force_snapshot(db, previous))
    after = sessions(schedule.in_force_snapshot(db, pub))
    days = {}
    for key in before.keys() | after.keys():
        if sorted(before.get(key, [])) == sorted(after.get(key, [])):
            continue
        day = aware(key[2]).astimezone(zone).date().isoformat()
        kind = 'added' if key not in before else 'removed' if key not in after else 'changed'
        days.setdefault(day, {'date': day, 'added': 0, 'removed': 0, 'changed': 0})[kind] += 1
    return {'publication_id': pub.id, 'supersedes_id': previous.id, 'days': sorted(days.values(), key=lambda d: d['date'])}


def _seed_live_publication(h):
    h.policy(
        {'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
         'metric': 'duties', 'comparison': 'maximum', 'amount': 5},
        {},
        'mandatory',
    )
    people = h.seed['people']
    ws = h.workspace('Synthetic read perf')
    ws = h.shift(ws, '2026-10-05T08:00:00+03:00', '2026-10-05T12:00:00+03:00', people=[people[0]])['workspace']
    ws = h.shift(ws, '2026-10-06T08:00:00+03:00', '2026-10-06T12:00:00+03:00', people=[people[1]])['workspace']
    return h.publish(ws)['publication_id']


def test_publication_detail_single_serialization_etag_and_staff_deferred_validation(backend, monkeypatch):
    h = backend
    monkeypatch.setattr(publication_facts, '_publication_facts', OrderedDict())
    pub_id = _seed_live_publication(h)
    url = f'/api/publications/{pub_id}'

    t0 = m.now()
    freeze_clock(monkeypatch, t0)

    # Count how many times the large payload (containing 'snapshot') is JSON-serialized per request.
    large_dumps = []
    real_dumps = serialization.json.dumps

    def counted_dumps(obj, *args, **kwargs):
        if isinstance(obj, dict) and 'snapshot' in obj:
            large_dumps.append(set(obj.keys()))
        return real_dumps(obj, *args, **kwargs)

    monkeypatch.setattr(serialization.json, 'dumps', counted_dumps)
    monkeypatch.setattr(main.json, 'dumps', counted_dumps)

    client = h.client('coordinator')
    first = client.get(url)
    assert first.status_code == 200
    assert first.headers['content-type'] == 'application/json'
    assert first.headers['etag'].startswith('W/"') and first.headers['etag'].endswith('"')
    assert len(large_dumps) == 1, f'Expected single serialization of large payload, got {len(large_dumps)}'

    # The 200 body must be byte-for-byte identical to fast_json_response(parsed_body).
    parsed = first.json()
    assert first.content == serialization.fast_json_response(parsed).body

    # Advance the shared clock so operational.as_of changes: ETag stays identical and If-None-Match returns 304!
    t1 = t0 + timedelta(minutes=15)
    freeze_clock(monkeypatch, t1)
    large_dumps.clear()
    cached = client.get(url, headers={'If-None-Match': first.headers['etag']})
    assert cached.status_code == 304
    assert cached.headers['etag'] == first.headers['etag']
    assert cached.content == b''
    assert len(large_dumps) == 1

    # Fresh 200 at t1 updates operational.as_of while preserving the exact ETag.
    later = client.get(url)
    assert later.status_code == 200
    assert later.headers['etag'] == first.headers['etag']
    assert later.json()['operational']['as_of'] != parsed['operational']['as_of']
    assert {k: v for k, v in later.json()['operational'].items() if k != 'as_of'} == {
        k: v for k, v in parsed['operational'].items() if k != 'as_of'
    }

    # Meaningful change (absence report) invalidates the ETag.
    shift = next(sh for sh in parsed['snapshot']['shifts']
                 if any(p['person_id'] == h.seed['people'][0] for p in sh['participants']))
    assignment_id = shift['participants'][0]['id']
    h.command('staff', 'request.create', {
        'kind': 'absence_report', 'publication_id': pub_id,
        'assignment_id': assignment_id, 'reason': 'Cannot attend duty',
    })
    changed = client.get(url, headers={'If-None-Match': first.headers['etag']})
    assert changed.status_code == 200
    assert changed.headers['etag'] != first.headers['etag']

    # Staff read: defers full publications.validation even on a cold cache and returns boolean valid_at_publication.
    monkeypatch.setattr(publication_facts, '_publication_facts', OrderedDict())
    large_dumps.clear()
    with recorded_sql(h) as sql:
        staff_resp = h.client('staff').get(url)
    assert staff_resp.status_code == 200
    assert not sql.full_validation, sql.full_validation
    assert len(large_dumps) == 1
    staff_body = staff_resp.json()
    assert staff_body['original_validation'] == {'valid_at_publication': True}
    assert type(staff_body['original_validation']['valid_at_publication']) is bool
    assert staff_resp.content == serialization.fast_json_response(staff_body).body
    staff_304 = h.client('staff').get(url, headers={'If-None-Match': staff_resp.headers['etag']})
    assert staff_304.status_code == 304 and staff_304.headers['etag'] == staff_resp.headers['etag']


def test_publication_detail_and_print_preserve_former_staff_privacy(h, monkeypatch):
    _ensure_print_asset(monkeypatch)
    person_id = h.seed['people'][0]
    rename_person(h, person_id, display_name=FORMER_NAME)
    h.policy(
        {'kind': 'balance_goal', 'metric': 'duties', 'aim': 'target', 'amount': 10,
         'period': 'rota', 'tolerance_percent': 0, 'tolerance_units': 0},
        severity='advisory',
    )
    pub_id = _seed_live_publication(h)
    before_detail = h.client('coordinator').get(f'/api/publications/{pub_id}')
    assert before_detail.status_code == 200 and FORMER_NAME in before_detail.text

    label = leave(h, person_id)
    after_detail = h.client('coordinator').get(f'/api/publications/{pub_id}',
                                               headers={'If-None-Match': before_detail.headers['etag']})
    assert after_detail.status_code == 200
    assert after_detail.headers['etag'] != before_detail.headers['etag']
    assert FORMER_NAME not in after_detail.text and label in after_detail.text

    print_resp = h.client('coordinator').get(f'/api/reports/{pub_id}', params={
        'format': 'print', 'layout': 'week', 'on': '2026-10-05',
    })
    assert print_resp.status_code == 200
    assert FORMER_NAME not in print_resp.text and label in print_resp.text


def test_publication_reports_defer_validation_and_match_scores(backend, monkeypatch):
    h = backend
    _ensure_print_asset(monkeypatch)
    monkeypatch.setattr(publication_facts, '_publication_facts', OrderedDict())
    pub_id = _seed_live_publication(h)
    person_id = h.seed['people'][0]

    with transaction(h.app.state.engine) as db:
        pub = db.get(m.Publication, pub_id)
        expected_score = ((rota_summary.normalized_check(pub.validation) or {}).get('score') or {}).get('score')

    # ICS and assignment CSV must never query publications.validation or run normalized_check / workload.
    norm_calls = []
    real_norm = rota_summary.normalized_check

    def watched_norm(check):
        norm_calls.append(True)
        return real_norm(check)

    monkeypatch.setattr(rota_summary, 'normalized_check', watched_norm)

    for params, expected_mime in (
        ({'format': 'ics', 'person_id': person_id}, 'text/calendar'),
        ({'format': 'assignments'}, 'text/csv'),
        ({'format': 'assignments', 'person_id': person_id}, 'text/csv'),
        ({'format': 'quotas'}, 'text/csv'),
        ({'format': 'json', 'person_id': person_id}, 'application/json'),
        ({'format': 'csv', 'person_id': person_id}, 'text/csv'),
    ):
        norm_calls.clear()
        with recorded_sql(h) as sql:
            resp = h.client('coordinator').get(f'/api/reports/{pub_id}', params=params)
        assert resp.status_code == 200, (params, resp.text)
        assert resp.headers['content-type'].startswith(expected_mime), params
        assert not sql.any_validation, (params, sql.any_validation)
        assert not norm_calls, (params, 'normalized_check should not run')

    # Staff (own_only) reports never touch publications.validation for json/csv/assignments/ics.
    for params in (
        {'format': 'json'},
        {'format': 'csv'},
        {'format': 'assignments'},
        {'format': 'ics'},
    ):
        norm_calls.clear()
        with recorded_sql(h) as sql:
            resp = h.client('staff').get(f'/api/reports/{pub_id}', params=params)
        assert resp.status_code == 200, (params, resp.text)
        assert not sql.any_validation, (params, sql.any_validation)
        assert not norm_calls

    # Staff attempting another person's export is still forbidden (403).
    assert h.client('staff').get(
        f'/api/reports/{pub_id}', params={'format': 'ics', 'person_id': h.seed['people'][1]}
    ).status_code == 403

    # Team JSON & CSV read issued_score narrowly (zero full publications.validation select) and match expected_score!
    monkeypatch.setattr(publication_facts, '_publication_facts', OrderedDict())
    norm_calls.clear()
    with recorded_sql(h) as json_sql:
        json_resp = h.client('coordinator').get(f'/api/reports/{pub_id}', params={'format': 'json'})
    assert json_resp.status_code == 200
    assert not json_sql.full_validation, json_sql.full_validation
    assert not norm_calls
    if expected_score is not None:
        assert json_resp.json()['schedule_score'] == expected_score
    else:
        assert 'schedule_score' not in json_resp.json()

    with recorded_sql(h) as csv_sql:
        csv_resp = h.client('coordinator').get(f'/api/reports/{pub_id}', params={'format': 'csv'})
    assert csv_resp.status_code == 200
    assert not csv_sql.any_validation, csv_sql.any_validation  # warm publication_facts cache
    if expected_score is not None:
        assert f'"schedule_score",{expected_score}' in csv_resp.text.splitlines()[0]

    # Print format calls normalized_check ONCE (no duplicate call for issued_score) and returns 200 HTML.
    norm_calls.clear()
    print_resp = h.client('coordinator').get(f'/api/reports/{pub_id}', params={
        'format': 'print', 'layout': 'week', 'on': '2026-10-05',
    })
    assert print_resp.status_code == 200
    assert print_resp.headers['content-type'].startswith('text/html')
    assert len(norm_calls) == 1

    # Invalid grouping on assignments/ics still returns 422 REPORT_GROUPING (preserving validation order).
    assert h.client('coordinator').get(
        f'/api/reports/{pub_id}', params={'format': 'ics', 'person_id': person_id, 'grouping': 'year'}
    ).status_code == 422
    assert h.client('coordinator').get(
        f'/api/reports/{pub_id}', params={'format': 'bogus'}
    ).status_code == 422


def test_issued_score_and_valid_edge_shapes_and_escaped_nul(backend, monkeypatch):
    h = backend
    monkeypatch.setattr(publication_facts, '_publication_facts', OrderedDict())
    cases = [
        ('normal', {'valid': True, 'score': {'score': 87.5}, 'coverage': [{'shift_id': 's1', 'status': 'ok'}]}),
        ('zero_score', {'valid': False, 'score': {'score': 0}, 'coverage': [{'shift_id': 's2', 'status': 'under'}]}),
        ('all_closed', {'valid': True, 'score': {'score': 92},
                        'coverage': [{'shift_id': 's3', 'status': 'cancelled'}, {'shift_id': 's4', 'status': 'closed'}]}),
        ('empty_cov', {'valid': True, 'score': {'score': 92}, 'coverage': []}),
        ('no_cov_key', {'valid': True, 'score': {'score': 81}}),
        ('partial_scope', {'valid': True, 'score': {'score': 95}, 'scope': 'partial',
                           'coverage': [{'shift_id': 's5', 'status': 'ok'}]}),
        ('escaped_nul', {'valid': False, 'note': 'synthetic\x00note', 'score': {'score': 73},
                         'coverage': [{'shift_id': 's6', 'status': 'ok'}]}),
    ]
    is_pg = h.app.state.engine.dialect.name == 'postgresql'
    for index, (label, validation) in enumerate(cases):
        start = FIRST + timedelta(weeks=index + 2)
        end = start + timedelta(weeks=1)
        # PostgreSQL BEFORE INSERT contract triggers evaluate NEW.validation->'contracts'->>..., which rejects \u0000.
        pub = _insert_publication(
            h, start, end, sequence=500 + index,
            snapshot={'workspace': {'starts_on': start.isoformat(), 'ends_on': end.isoformat()},
                      'timezone': ZONE, 'shifts': []},
            validation=validation, current=False,
            disable_pg_triggers='\\u0000' in json.dumps(validation),
        )
        expected_score = ((rota_summary.normalized_check(validation) or {}).get('score') or {}).get('score')
        expected_valid = validation['valid']

        with transaction(h.app.state.engine) as db, recorded_sql(h) as sql:
            deferred = db.scalar(select(m.Publication).where(m.Publication.id == pub.id).options(
                defer(m.Publication.snapshot), defer(m.Publication.validation),
            ))
            got_score = publication_facts.issued_score(db, deferred)
            got_valid = publication_facts.issued_valid(db, deferred)
        assert got_score == expected_score, label
        assert got_valid is expected_valid, label
        if label == 'escaped_nul' and is_pg:
            assert len(sql.full_validation) == 2
        else:
            assert not sql.full_validation, (label, sql.full_validation)
        assert not sql.full_snapshot


def test_malformed_validation_shapes_are_total_across_loaded_sql_nul_and_api(backend, monkeypatch):
    h = backend
    monkeypatch.setattr(publication_facts, '_publication_facts', OrderedDict())
    seed_pub_id = _seed_live_publication(h)
    with transaction(h.app.state.engine) as db:
        staff_person_id = db.get(m.Identity, h.seed['identities']['staff']).person_id
        template_snapshot = db.get(m.Publication, seed_pub_id).snapshot

    dict_cases = [
        ('missing_valid', {'score': {'score': 88}}, False, 88),
        ('null_valid', {'valid': None, 'score': {'score': 88}}, False, 88),
        ('non_bool_int_valid', {'valid': 2}, False, None),
        ('non_bool_str_valid', {'valid': 'true'}, False, None),
        ('numeric_valid_1', {'valid': 1, 'score': {'score': 77}, 'coverage': [{'status': 'ok'}]}, True, 77),
        ('numeric_valid_0', {'valid': 0, 'score': {'score': 77}, 'coverage': [{'status': 'ok'}]}, False, 77),
        ('coverage_string', {'valid': True, 'score': {'score': 66}, 'coverage': 'bad'}, True, None),
        ('coverage_null', {'valid': True, 'score': {'score': 66}, 'coverage': None}, True, None),
        ('coverage_scalar', {'valid': True, 'score': {'score': 66}, 'coverage': 123}, True, None),
        ('coverage_non_dict_elements', {'valid': True, 'score': {'score': 66}, 'coverage': [None, 'bad', 123, []]}, True, None),
        ('coverage_mixed_elements', {'valid': True, 'score': {'score': 66}, 'coverage': [None, 'bad', {'status': 'ok'}]}, True, 66),
        ('coverage_missing_status', {'valid': True, 'score': {'score': 66}, 'coverage': [{}]}, True, 66),
        ('nul_numeric_valid_1_str_cov', {'valid': 1, 'note': 'synthetic\x00note', 'score': {'score': 55}, 'coverage': 'bad'}, True, None),
        ('nul_numeric_valid_0_nondict_cov', {'valid': 0, 'note': 'synthetic\x00note', 'score': {'score': 55}, 'coverage': ['bad']}, False, None),
    ]

    staff_client = h.client('staff')
    coord_client = h.client('coordinator')
    first_pub_id = None
    for index, (label, validation, expected_valid, expected_score) in enumerate(dict_cases):
        start = FIRST + timedelta(weeks=index + 20)
        end = start + timedelta(weeks=1)
        # PostgreSQL BEFORE INSERT contract triggers evaluate NEW.validation->'contracts'->>..., which rejects \u0000.
        pub = _insert_publication(
            h, start, end, sequence=800 + index,
            snapshot=template_snapshot,
            validation=validation, current=False,
            person_ids=(staff_person_id,),
            disable_pg_triggers='\\u0000' in json.dumps(validation),
        )
        if first_pub_id is None:
            first_pub_id = pub.id

        # 1. Already-loaded path
        publication_facts._publication_facts.clear()
        with transaction(h.app.state.engine) as db:
            loaded = db.get(m.Publication, pub.id)
            got_valid = publication_facts.issued_valid(db, loaded)
            got_score = publication_facts.issued_score(db, loaded)
        assert type(got_valid) is bool and got_valid is expected_valid, (label, 'loaded', got_valid)
        assert got_score == expected_score, (label, 'loaded', got_score)

        # 2. Deferred SQL path
        publication_facts._publication_facts.clear()
        with transaction(h.app.state.engine) as db:
            deferred = db.scalar(select(m.Publication).where(m.Publication.id == pub.id).options(
                defer(m.Publication.snapshot), defer(m.Publication.validation),
            ))
            got_valid = publication_facts.issued_valid(db, deferred)
            got_score = publication_facts.issued_score(db, deferred)
        assert type(got_valid) is bool and got_valid is expected_valid, (label, 'sql', got_valid)
        assert got_score == expected_score, (label, 'sql', got_score)

        # 3. Escaped-NUL fallback path (forced on both SQLite and PostgreSQL)
        publication_facts._publication_facts.clear()
        with monkeypatch.context() as patch, transaction(h.app.state.engine) as db:
            patch.setattr(snapshots, 'holds_escaped_nul', lambda _db, _doc: true())
            deferred = db.scalar(select(m.Publication).where(m.Publication.id == pub.id).options(
                defer(m.Publication.snapshot), defer(m.Publication.validation),
            ))
            got_valid = publication_facts.issued_valid(db, deferred)
            got_score = publication_facts.issued_score(db, deferred)
        assert type(got_valid) is bool and got_valid is expected_valid, (label, 'nul_fallback', got_valid)
        assert got_score == expected_score, (label, 'nul_fallback', got_score)

        # 4. API endpoints: never HTTP 500 and strict bool valid_at_publication
        publication_facts._publication_facts.clear()
        staff_resp = staff_client.get(f'/api/publications/{pub.id}')
        assert staff_resp.status_code == 200, (label, staff_resp.text)
        valid_at_pub = staff_resp.json()['original_validation']['valid_at_publication']
        assert type(valid_at_pub) is bool and valid_at_pub is expected_valid, (label, 'api_detail', valid_at_pub)

        report_resp = coord_client.get(f'/api/reports/{pub.id}', params={'format': 'json'})
        assert report_resp.status_code == 200, (label, report_resp.text)
        assert report_resp.json().get('schedule_score') == expected_score, (label, 'api_report', report_resp.json())

    # 5. Non-mapping validation payloads (NULL, scalars, lists): total on loaded and escaped-NUL paths.
    non_dict_cases = [
        ('none', None),
        ('scalar_str', 'malformed'),
        ('scalar_bool_true', True),
        ('scalar_bool_false', False),
        ('scalar_int_1', 1),
        ('scalar_int_0', 0),
        ('list_json', [{'valid': True}]),
    ]
    for label, raw_val in non_dict_cases:
        assert publication_facts._facts_from_validation(raw_val) == (False, None), label

        # Already-loaded ORM publication with non-dict validation
        publication_facts._publication_facts.clear()
        with transaction(h.app.state.engine) as db:
            loaded = db.get(m.Publication, first_pub_id)
            set_committed_value(loaded, 'validation', raw_val)
            got_valid = publication_facts.issued_valid(db, loaded)
            got_score = publication_facts.issued_score(db, loaded)
        assert type(got_valid) is bool and got_valid is False, (label, 'loaded', got_valid)
        assert got_score is None, (label, 'loaded', got_score)

        # Escaped-NUL fallback returning non-dict validation
        publication_facts._publication_facts.clear()
        with monkeypatch.context() as patch, transaction(h.app.state.engine) as db:
            patch.setattr(snapshots, 'holds_escaped_nul', lambda _db, _doc: true())
            deferred = db.scalar(select(m.Publication).where(m.Publication.id == first_pub_id).options(
                defer(m.Publication.snapshot), defer(m.Publication.validation),
            ))
            patch.setattr(db, 'scalar', lambda _stmt, _v=raw_val: _v)
            got_valid = publication_facts.issued_valid(db, deferred)
            got_score = publication_facts.issued_score(db, deferred)
        assert type(got_valid) is bool and got_valid is False, (label, 'nul_fallback', got_valid)
        assert got_score is None, (label, 'nul_fallback', got_score)


def test_publication_changes_narrow_reads_cut_short_and_escaped_nul(backend, monkeypatch):
    h = backend
    p0, p1, p2 = h.seed['people'][:3]
    is_pg = h.app.state.engine.dialect.name == 'postgresql'

    # Fail loudly if publication_changes ever falls back to in_force_snapshot (which re-evaluates wishes).
    def forbidden_in_force_snapshot(*_args, **_kwargs):
        raise AssertionError('publication_changes must use in_force_shifts, not in_force_snapshot')

    # Base publication (no supersedes_id) with heavy unrelated snapshot fields and wishes.
    base_shifts = [
        _shift(h, FIRST + timedelta(days=0), 8, 12, [p0]),           # unchanged
        _shift(h, FIRST + timedelta(days=1), 8, 12, [p0]),           # changed assignee
        _shift(h, FIRST + timedelta(days=2), 8, 12, [p1]),           # removed in amendment
        _shift(h, FIRST + timedelta(days=3), 23, 23, [p0]),          # before effective_until (kept)
        _shift(h, FIRST + timedelta(days=4), 8, 12, [p2]),           # cut off by effective_until
    ]
    base_snap = {
        'workspace': {'starts_on': FIRST.isoformat(), 'ends_on': (FIRST + timedelta(weeks=1)).isoformat()},
        'timezone': ZONE,
        'shifts': base_shifts,
        'wishes': [{'id': 'w1', 'person_id': p0, 'kind': 'prefer_off', 'first_day': FIRST.isoformat(), 'last_day': FIRST.isoformat()}],
        'people': {p0: {'display_name': 'Synthetic A'}},
    }
    base_pub = _insert_publication(
        h, FIRST, FIRST + timedelta(weeks=1), sequence=601,
        snapshot=base_snap, effective_until=FIRST + timedelta(days=4), current=False,
    )

    # First, no-predecessor read touches ZERO snapshot/validation columns.
    with recorded_sql(h) as sql, monkeypatch.context() as patch:
        patch.setattr(main, 'in_force_snapshot', forbidden_in_force_snapshot)
        resp = h.client('coordinator').get(f'/api/publications/{base_pub.id}/changes')
    assert resp.status_code == 200
    assert resp.json() == {'publication_id': base_pub.id, 'supersedes_id': None, 'days': []}
    assert not sql.any_snapshot and not sql.any_validation

    # Amendment publication: changes day+1, removes day+2, adds day+3 morning, and itself is cut short at day+5.
    amend_shifts = [
        base_shifts[0],                                              # unchanged
        _shift(h, FIRST + timedelta(days=1), 8, 12, [p1]),           # changed assignee
        _shift(h, FIRST + timedelta(days=3), 8, 12, [p2]),           # added
        base_shifts[3],                                              # unchanged
        _shift(h, FIRST + timedelta(days=5), 8, 12, [p0]),           # cut off by amend.effective_until
    ]
    amend_snap = {
        'workspace': {'starts_on': FIRST.isoformat(), 'ends_on': (FIRST + timedelta(weeks=1)).isoformat()},
        'timezone': ZONE,
        'shifts': amend_shifts,
        'wishes': [{'id': 'w2', 'person_id': p1, 'kind': 'prefer_off', 'first_day': FIRST.isoformat(), 'last_day': FIRST.isoformat()}],
    }
    amend_pub = _insert_publication(
        h, FIRST, FIRST + timedelta(weeks=1), sequence=602,
        snapshot=amend_snap, supersedes_id=base_pub.id, effective_until=FIRST + timedelta(days=5), current=False,
    )

    with transaction(h.app.state.engine) as db:
        expected = _reference_publication_changes(db, db.get(m.Publication, amend_pub.id), db.get(m.Publication, base_pub.id))

    with recorded_sql(h) as sql, monkeypatch.context() as patch:
        patch.setattr(main, 'in_force_snapshot', forbidden_in_force_snapshot)
        actual_resp = h.client('coordinator').get(f'/api/publications/{amend_pub.id}/changes')
    assert actual_resp.status_code == 200
    assert actual_resp.json() == expected
    assert not sql.full_snapshot, sql.full_snapshot
    assert not sql.any_validation, sql.any_validation

    # Staff is still forbidden (403) on /changes.
    assert h.client('staff').get(f'/api/publications/{amend_pub.id}/changes').status_code == 403

    # Legacy snapshot without 'timezone' key falls back to organisation timezone identically.
    no_tz_pub = _insert_publication(
        h, FIRST, FIRST + timedelta(weeks=1), sequence=603,
        snapshot={'workspace': {'starts_on': FIRST.isoformat(), 'ends_on': (FIRST + timedelta(weeks=1)).isoformat()},
                  'shifts': [base_shifts[0]]},
        supersedes_id=base_pub.id, current=False,
    )
    with transaction(h.app.state.engine) as db:
        expected_no_tz = _reference_publication_changes(db, db.get(m.Publication, no_tz_pub.id), db.get(m.Publication, base_pub.id))
    with recorded_sql(h) as sql:
        resp_no_tz = h.client('coordinator').get(f'/api/publications/{no_tz_pub.id}/changes')
    assert resp_no_tz.status_code == 200 and resp_no_tz.json() == expected_no_tz
    assert not sql.full_snapshot and not sql.any_validation

    # Escaped NUL in snapshot: SQLite stays narrow; PostgreSQL falls back to snapshot only (never validation).
    nul_pub = _insert_publication(
        h, FIRST, FIRST + timedelta(weeks=1), sequence=604,
        snapshot={**amend_snap, 'note': 'synthetic\x00note'},
        supersedes_id=base_pub.id, effective_until=FIRST + timedelta(days=5), current=False,
    )
    with transaction(h.app.state.engine) as db:
        expected_nul = _reference_publication_changes(db, db.get(m.Publication, nul_pub.id), db.get(m.Publication, base_pub.id))
    with recorded_sql(h) as sql:
        resp_nul = h.client('coordinator').get(f'/api/publications/{nul_pub.id}/changes')
    assert resp_nul.status_code == 200 and resp_nul.json() == expected_nul
    assert len(sql.full_snapshot) == (1 if is_pg else 0)
    assert not sql.any_validation


def test_cross_organisation_isolation_for_publication_detail_reports_and_changes(backend):
    h = backend
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, None)
    there = SimpleNamespace(
        organisation=other['organisation_id'],
        department=other['department_id'],
        identity=other['identities'][OTHER + 'coordinator'],
    )
    other_pub = _insert_publication(
        h, FIRST, FIRST + timedelta(weeks=1), sequence=701, at=there,
        snapshot={'workspace': {'starts_on': FIRST.isoformat(), 'ends_on': (FIRST + timedelta(weeks=1)).isoformat()},
                  'timezone': ZONE, 'shifts': []},
        current=False,
    )
    # Coordinator from org 1 cannot read org 2's publication on any of the three endpoints.
    for path in (
        f'/api/publications/{other_pub.id}',
        f'/api/reports/{other_pub.id}?format=json',
        f'/api/reports/{other_pub.id}?format=assignments',
        f'/api/publications/{other_pub.id}/changes',
    ):
        assert h.client('coordinator').get(path).status_code == 404, path

    # Direct helper call scoped to org 1 department must not return org 2's publication.
    with transaction(h.app.state.engine) as db:
        assert schedule.publication_in_force_shifts(
            db, [other_pub.id], department_id=h.seed['department_id']
        ) == {}


@pytest.mark.postgres
def test_row_security_hides_other_organisations_narrow_publication_reads(pg, owned):  # noqa: F811
    runtime_harness, first, second = owned
    # `owned` already publishes FIRST..FIRST+1w as current=True for first's department; use non-overlapping weeks.
    start = FIRST + timedelta(weeks=2)
    end = start + timedelta(weeks=1)
    pub = _insert_publication(
        pg, start, end, sequence=702,
        snapshot={'workspace': {'starts_on': start.isoformat(), 'ends_on': end.isoformat()},
                  'timezone': ZONE, 'shifts': [_shift(pg, start + timedelta(days=1), 8, 12, [pg.seed['people'][0]])]},
        validation={'valid': True, 'score': {'score': 91}, 'coverage': [{'status': 'ok'}]},
        current=True,
    )
    pub_ref = SimpleNamespace(id=pub.id, department_id=pg.seed['department_id'])

    def probe(organisation):
        with transaction(runtime_harness.app.state.engine) as db:
            bind_organisation(db, organisation['id'])
            slices = schedule.publication_in_force_shifts(db, [pub.id], department_id=pg.seed['department_id'])
            score = publication_facts._read_issued_score(db, pub_ref)
            valid = publication_facts._read_issued_valid(db, pub_ref)
            return len(slices), score, valid

    assert probe(first) == (1, 91, True)
    assert probe(second) == (0, None, None)


def test_postgresql_dialect_compilation_is_cast_free_and_narrow():
    compiled = []

    class FakeResult:
        def first(self):
            return None

        def all(self):
            return []

    class FakePostgresSession:
        no_autoflush = nullcontext()

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name='postgresql'))

        def execute(self, statement):
            compiled.append(str(statement.compile(dialect=postgresql.dialect())))
            return FakeResult()

    db = FakePostgresSession()
    dept = str(uuid.uuid4())
    pub_id = str(uuid.uuid4())
    pub_ref = SimpleNamespace(id=pub_id, department_id=dept)

    schedule.publication_in_force_shifts(db, [pub_id], department_id=dept)
    publication_facts._read_issued_score(db, pub_ref)
    publication_facts._read_issued_valid(db, pub_ref)

    assert len(compiled) == 3
    changes_sql, score_sql, valid_sql = compiled
    for sql in (changes_sql, score_sql, valid_sql):
        lower = sql.lower()
        assert 'case when' in lower, sql
        assert ' -> ' in lower, sql
        assert 'strpos(cast(' in lower, sql
        assert '::jsonb' not in lower, sql
        assert '::numeric' not in lower, sql
        assert 'publications.department_id' in lower, sql
        assert not FULL_PUB_SNAPSHOT.search(sql), sql
        assert not FULL_PUB_VALIDATION.search(sql), sql
    assert not ANY_PUB_VALIDATION.search(changes_sql), changes_sql
    assert not ANY_PUB_SNAPSHOT.search(score_sql), score_sql
    assert not ANY_PUB_SNAPSHOT.search(valid_sql), valid_sql
