"""Reads over a department's history look only as far back as their page needs, and answer what a full read answers."""
from datetime import datetime, timedelta, timezone
import json
from urllib.parse import quote_plus

import pytest
from sqlalchemy import event, func, select, text

from apps.api import input_changes, models as m
from apps.api.db import transaction
from apps.api.services import audit_log, common, home
from apps.worker import cover_alerts, main as worker

BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
START = datetime(2026, 10, 3, 6, tzinfo=timezone.utc)


def add_events(h, rows):
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all([m.AuditEvent(**{'department_id': h.seed['department_id'],
            'actor_id': h.seed['identities']['coordinator'], 'action': 'shift.update', 'target_id': m.uid(),
            'reason': 'Synthetic change', 'detail': {}, 'correlation_id': 'synthetic', **row}) for row in rows])


def statements(h):
    seen = []
    event.listen(h.app.state.engine, 'before_cursor_execute', lambda _c, _cur, statement, *_: seen.append(statement))
    return seen


def pages(h, query):
    """Every page of the folded log, without the parts that name the reader's own sign-ins."""
    cursor, found = '', []
    while True:
        page = h.get('auditor', f'/api/audit?fold=true&people=false&action=shift&limit=2{query}{cursor}')
        found.append((page['events'], page['has_more'], page['changes']))
        if not page['has_more']:
            return found
        cursor = '&cursor=' + page['next_cursor']


@BOTH
def test_folded_pages_from_small_windows_equal_a_full_read(h, monkeypatch):
    # Runs of 1 to 9 events: windows of 2, 4, 8... end inside runs, on their edges and past the last one. Two share a time.
    rows = [{'reason': f'Change {run}', 'created_at': START - timedelta(minutes=n // 2)}
            for n, run in enumerate(run for run, size in enumerate((1, 3, 9, 1, 2, 5, 1, 1, 4)) for _ in range(size))]
    add_events(h, rows[::-1])  # of two at one time, the one recorded later comes first
    full = pages(h, '')
    assert sorted(e['count'] for events, _, _ in full for e in events) == [1, 1, 1, 1, 2, 3, 4, 5, 9]
    monkeypatch.setattr(audit_log, 'FOLD_WINDOW', 2)
    monkeypatch.setattr(audit_log, 'FOLD_GROWTH', 2)
    assert pages(h, '') == full
    assert pages(h, '&from=2026-10-01&to=2026-10-03') == full


@BOTH
def test_a_folded_page_reads_one_window_of_a_long_history(h, monkeypatch):
    add_events(h, [{'reason': f'Change {n}', 'created_at': START - timedelta(minutes=n)} for n in range(1500)])
    folded, read = audit_log.folded, []

    def counted(db, query, *args, **kwargs):
        read.append(db.scalar(select(func.count()).select_from(
            query.order_by(None).with_only_columns(m.AuditEvent.id).subquery())))
        return folded(db, query, *args, **kwargs)

    monkeypatch.setattr(audit_log, 'folded', counted)
    page = h.get('auditor', '/api/audit?fold=true&action=shift&limit=100')
    assert [e['reason'] for e in page['events']] == [f'Change {n}' for n in range(100)] and page['has_more']
    assert read == [audit_log.FOLD_WINDOW]


@BOTH
def test_folded_pages_can_be_chosen_by_their_reason(h):
    # The shown reason is worked out once: inside itself, PostgreSQL refused its name and older SQLite its depth.
    add_events(h, [{'reason': f'Change {n // 2}', 'created_at': START - timedelta(minutes=n)} for n in range(8)])
    condition = quote_plus(json.dumps({'conditions': {'conditions': [{'field': 'reason', 'values': ['Change 1']}]}}))
    for query, reasons in (('&filter=' + condition, ['Change 1']), ('&q=Change+2', ['Change 2'])):
        for path in ('/api/audit?fold=true', '/api/audit?fold=false'):
            events = h.get('auditor', f'{path}&people=false&action=shift&limit=100{query}')['events']
            assert [e['reason'] for e in events] == reasons * (1 if 'true' in path else 2)


@BOTH
def test_raw_pages_follow_each_other_through_ties(h):
    add_events(h, [{'reason': f'Change {n}', 'created_at': START - timedelta(minutes=n // 3)} for n in range(10)])
    whole = h.get('auditor', '/api/audit?people=false&action=shift&limit=100')['events']
    assert len(whole) == 10
    seen, cursor = [], ''
    while True:
        page = h.get('auditor', f'/api/audit?people=false&action=shift&limit=3{cursor}')
        seen += page['events']
        if not page['has_more']:
            break
        after = page['next_cursor']
        cursor = f"&before_at={after['before_at'].replace('+', '%2B')}&before_id={after['before_id']}"
    assert seen == whole
    assert [e for offset in (0, 3, 6, 9) for e in h.get('auditor',
        f'/api/audit?people=false&action=shift&limit=3&offset={offset}')['events']] == whole
    assert not h.get('auditor', '/api/audit?people=false&action=shift&limit=3&offset=50')['events']


@BOTH
def test_latest_changes_count_a_batch_that_reaches_beyond_the_first_read(h):
    single = [{'created_at': START - timedelta(minutes=n)} for n in range(600)]
    batch = [{'action': 'request.decide', 'detail': {'batch_id': 'synthetic-batch'}, 'correlation_id': 'synthetic-batch',
              'created_at': START + timedelta(minutes=1) - timedelta(minutes=700) * (n == 6)} for n in range(7)]
    add_events(h, single + batch)
    scope = (m.AuditEvent.department_id == h.seed['department_id'], m.AuditEvent.correlation_id.like('synthetic%'))
    with transaction(h.app.state.engine) as db:
        newest = home._recent_change_groups(db, scope, 40)
        assert list(newest.values()) == [7] + [1] * 39
        order = list(db.scalars(select(m.AuditEvent.id).where(*scope)
            .order_by(m.AuditEvent.created_at.desc(), m.AuditEvent.seq.desc()).limit(45)))
        assert list(newest) == [order[0], *order[6:45]]
        # A batch that fills the first read does not hide the changes before it.
        assert len(home._recent_change_groups(db, scope, 601)) == 601


@BOTH
def test_published_rota_names_are_read_once_and_only_for_whom_they_are_listed(h):
    published = h.publish(h.shift(h.workspace('Synthetic rota'), people=[h.seed['people'][1]])['workspace'])['publication_id']
    seen = statements(h)
    reads = lambda: sum('publications.snapshot' in statement for statement in seen)
    first = h.get('coordinator', '/api/publications')
    assert [(p['id'], p['name']) for p in first['publications']] == [(published, 'Synthetic rota')]
    assert reads() == 1
    assert h.get('coordinator', '/api/publications') == first
    assert h.get('staff', '/api/publications')['publications'] == []  # not on it, whatever is remembered
    assert reads() == 1
    with transaction(h.app.state.engine) as db:
        assert common.publication_labels(db, 'another-department', [published]) == {}


def test_cover_alerts_are_looked_for_once_a_minute_and_again_while_some_are_found(h, monkeypatch):
    looks, found, engine = [], [], h.app.state.engine
    monkeypatch.setattr(cover_alerts, 'due_checks', lambda db, organisation, now, limit: looks.append(now) or list(found))
    look = lambda seconds: worker.due_cover_checks(engine, START + timedelta(seconds=seconds), 10)
    for second in range(60):
        assert look(second) == {}
    assert looks == [START]
    found.append({'event_key': 'synthetic'})
    assert look(60) == look(61) == {h.seed['organisation_id']: found}  # the minute an alert is due, and every pass until none is left
    found.clear()
    assert look(62) == look(63) == {}
    assert len(looks) == 4


@pytest.mark.postgres
def test_queries_are_never_compiled(pg):
    with transaction(pg.app.state.engine) as db:
        assert db.scalar(text('SHOW jit')) == 'off'


@BOTH
def test_the_watermark_is_the_last_recorded_event_of_this_department(h, monkeypatch):
    engine, department = h.app.state.engine, h.seed['department_id']
    monkeypatch.setattr(input_changes, 'WATERMARK_EVENTS', 5)
    # Recorded last with an earlier time than others of its batch, as when several events are written at once.
    add_events(h, [{'created_at': START + timedelta(days=1, minutes=n)} for n in (3, 1, 2)] + [{'created_at': START}] * 20)
    add_events(h, [{'created_at': START + timedelta(days=2, minutes=n)} for n in (3, 1, 2)])
    with transaction(engine) as db:
        last = db.scalar(select(func.max(m.AuditEvent.seq)).where(m.AuditEvent.department_id == department))
        assert input_changes.watermark(db, department) == last
        assert input_changes.watermark(db, 'another-department') == 0
