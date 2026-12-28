"""Fairness reads that never touch Publication.validation defer it on SQLite and PostgreSQL."""
from contextlib import contextmanager
from datetime import date
import json
import re
from uuid import uuid4

import pytest
from sqlalchemy import delete, event

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import fairness, schedule
from packages.domain.quotas import METRIC_VERSION

PERIOD = '&starts_on=2026-10-01&ends_on=2026-10-31'
VALIDATION_COL = re.compile(r'["`]?publications["`]?\s*\.\s*["`]?validation["`]?', re.IGNORECASE)
FROM_PUBLICATIONS = re.compile(r'\b(?:FROM|JOIN)\s+["`]?publications["`]?\b', re.IGNORECASE)


def _at(day, start='08:00', end='12:00'):
    return f'2026-10-{day:02d}T{start}:00+02:00', f'2026-10-{day:02d}T{end}:00+02:00'


@contextmanager
def _capture_sql(engine):
    statements = []

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, 'before_cursor_execute', before_cursor_execute)
    try:
        yield statements
    finally:
        event.remove(engine, 'before_cursor_execute', before_cursor_execute)


def _seed_multi_clinic_publication(h):
    a, b, c = h.seed['people']
    s0, s1 = h.seed['services'][0], h.seed['services'][1]
    shared_type = h.configure('assignment_types', {
        'name': 'Shared coverage', 'starts_on': '2020-01-01',
        'definition': {'allow_shared_services': True, 'shared_duty_reason': 'One team covers both clinics'},
    })['record']['id']
    w = h.workspace()
    w = h.shift(w, *_at(4), people=[a, b], service=0)['workspace']
    w = h.shift(w, *_at(5), people=[a, c], service=1)['workspace']
    # A duty spanning both clinics must count once (not twice) in multi-clinic exposure and distribution.
    start, end = _at(6)
    w = h.command('coordinator', 'shift.create', {
        'workspace_id': w['id'], 'assignment_type_id': shared_type,
        'location_id': h.seed['locations'][0], 'service_ids': [s0, s1],
        'start': start, 'end': end,
        'participants': [{'person_id': pid, 'start': start, 'end': end} for pid in (a, b)],
        'attributes': {}, 'override_reason': 'Synthetic multi-clinic assignment',
    }, revision=w['revision'])['workspace']
    h.publish(w)
    return a, b, c, s0, s1


def _seed_other_tenant_publication(engine):
    """Create a second organisation/department with a published rota in the same period."""
    with transaction(engine, write=True) as db:
        org = m.Organisation(id=str(uuid4()), name='Other Org', timezone='Etc/GMT-2')
        db.add(org)
        db.flush()
        dept = m.Department(id=str(uuid4()), organisation_id=org.id, name='Other Dept')
        db.add(dept)
        db.flush()
        identity = m.Identity(
            id=str(uuid4()), issuer='local', subject=f'other-{uuid4().hex[:8]}',
            display_name='Other Coordinator', password_hash='!',
        )
        person = m.Person(id=str(uuid4()), organisation_id=org.id, display_name='Other Clinician')
        db.add_all([identity, person])
        db.flush()
        ws = m.Workspace(
            id=str(uuid4()), department_id=dept.id, name='Other Rota',
            starts_on=date(2026, 10, 1), ends_on=date(2026, 10, 31),
            status='draft', created_by=identity.id, last_edited_by=identity.id,
        )
        db.add(ws)
        db.flush()
        pub = m.Publication(
            id=str(uuid4()), department_id=dept.id, workspace_id=ws.id,
            sequence=1, starts_on=date(2026, 10, 1), ends_on=date(2026, 10, 31),
            current=True, published_by=identity.id, fingerprint='0' * 64,
            validation={'contracts': {'block_quota': METRIC_VERSION, 'programmes': 'programmes-v1'},
                        'sentinel': 'other-tenant-validation-blob'},
            snapshot={'timezone': 'Etc/GMT-2', 'shifts': []},
        )
        db.add(pub)
        ws.status = 'published'
        return dept.id, pub.id


def _clear_fairness_caches(engine):
    fairness._eligibility_cache.clear()
    fairness._department_data_cache.clear()
    with transaction(engine, write=True) as db:
        db.execute(delete(m.WorkspaceReadProjection))


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_multi_clinic_fairness_defers_publication_validation_with_byte_parity(h, monkeypatch):
    a, b, c, s0, s1 = _seed_multi_clinic_publication(h)
    _seed_other_tenant_publication(h.app.state.engine)

    multi_clinics = f'service_ids={s0}&service_ids={s1}'
    exposure_url = f'/api/fairness/exposure?{multi_clinics}{PERIOD}'
    distribution_url = f'/api/fairness/distribution?metric=duties&{multi_clinics}{PERIOD}'
    sessions_url = f'/api/fairness/sessions?person_id={a}&{multi_clinics}{PERIOD}'

    _clear_fairness_caches(h.app.state.engine)
    deferred_results = {}
    for name, url in (('exposure', exposure_url), ('distribution', distribution_url), ('sessions', sessions_url)):
        with _capture_sql(h.app.state.engine) as statements:
            deferred_results[name] = h.get('coordinator', url)
        pub_queries = [stmt for stmt in statements if FROM_PUBLICATIONS.search(stmt)]
        assert pub_queries, f'Expected {name} to query publications'
        validation_queries = [stmt for stmt in statements if VALIDATION_COL.search(stmt)]
        assert not validation_queries, f'{name} unexpectedly selected publications.validation: {validation_queries}'

    # Verify multi-clinic deduplication and zero leakage from the other tenant.
    exp = deferred_results['exposure']
    row_ids = [r['person_id'] for r in exp['rows']]
    col_ids = [r['person_id'] for r in exp['cols']]
    assert set(row_ids) == {a, b, c}
    assert exp['cells'][row_ids.index(a)][col_ids.index(b)] == 2.0  # day 4 (s0) + day 6 (s0+s1 counted once)
    assert exp['cells'][row_ids.index(a)][col_ids.index(c)] == 1.0  # day 5 (s1)

    dist = deferred_results['distribution']
    assert {r['person_id']: r['value'] for r in dist['people']} == {a: 3.0, b: 2.0, c: 1.0}

    sess = deferred_results['sessions']
    assert sess['total'] == 3
    assert len(sess['publications']) == 1

    # Compare against eager (non-deferred) loading to prove byte-identical JSON outputs.
    real_counted = schedule.counted_publications
    real_current = schedule.current_publications
    monkeypatch.setattr(
        schedule, 'counted_publications',
        lambda db, department_ids, start=None, end=None, light=False, *, defer_validation=False:
            real_counted(db, department_ids, start, end, light, defer_validation=False),
    )
    monkeypatch.setattr(
        schedule, 'current_publications',
        lambda db, department_ids, start=None, end=None, light=False, workspace_ids=None, *, as_query=False,
               also=(), defer_validation=False:
            real_current(db, department_ids, start, end, light, workspace_ids, as_query=as_query, also=also,
                         defer_validation=False),
    )
    _clear_fairness_caches(h.app.state.engine)
    for name, url in (('exposure', exposure_url), ('distribution', distribution_url), ('sessions', sessions_url)):
        eager = h.get('coordinator', url)
        assert json.dumps(deferred_results[name], sort_keys=True) == json.dumps(eager, sort_keys=True)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_backfill_and_score_trend_publication_validation_behavior(h):
    _seed_multi_clinic_publication(h)

    with _capture_sql(h.app.state.engine) as statements:
        with transaction(h.app.state.engine, write=True) as db:
            summary = fairness.backfill(db, department_id=h.seed['department_id'])
    assert summary['publications'] == 1
    backfill_pub_queries = [stmt for stmt in statements if FROM_PUBLICATIONS.search(stmt) and 'ORDER BY publications.starts_on' in stmt]
    assert backfill_pub_queries
    assert not [stmt for stmt in backfill_pub_queries if VALIDATION_COL.search(stmt)]

    # score_trend legitimately reads Publication.validation and must remain intact.
    with transaction(h.app.state.engine) as db:
        trend = fairness.score_trend(db, h.seed['department_id'], date(2026, 10, 1), date(2026, 11, 1))
    assert len(trend) == 1
    assert trend[0]['score'] is not None
