"""An amended subscription reuses only its issued duties, before any live filters."""
from collections import Counter, OrderedDict, namedtuple
from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import pytest

from apps.api.services import calendar_feeds, publication_facts, schedule
from packages.domain.reports import CALENDAR_FEED_DETAIL, calendar_feed, publication_duty_ids


class Pool:
    pass


class IssuedRows:
    """The two result sets returned by SQLite, without opening a database."""

    def __init__(self):
        self.info = {'rota_organisation_id': 'org'}
        self.engine = self
        self.pool = Pool()
        self.dialect = SimpleNamespace(name='sqlite')
        self.history_reads = 0
        self.pub = SimpleNamespace(id='v7', calendar_lineage=True, department_id='dep', workspace_id='w',
                                   starts_on=date(2026, 10, 20), supersedes_id='v6', effective_until=None, sequence=8, created_at='2026-10-01T00:00:00Z')
        self.rows = []
        for n in range(8):
            start, end = '2026-10-25T02:30:00+02:00', '2026-10-25T02:30:00+01:00'
            shift = {'id': f's{n}', 'lineage_id': 's0', 'location_id': 'a', 'assignment_type_id': 'b',
                     'type_snapshot': {'name': 'Early'}, 'start': start, 'end': end,
                     'participants': [{'id': pid, 'person_id': pid, 'start': start, 'end': end}
                                      for pid in ('me', 'other')]}
            previous = f'v{n - 1}' if n else None
            self.rows.append((f'v{n}', previous, bool(n), previous, date(2026, 10, 20), 'Europe/Berlin', shift))

    def get_bind(self):
        return self

    def connection(self):
        return self

    def execute(self, query):
        if 'feed_shift' in str(query):
            self.history_reads += 1
            return deepcopy(self.rows)
        return [namedtuple('Metadata', 'id fields')(self.pub.id, [{}, 'Europe/Berlin'])]

    def project(self, pub=None, person='me', zone='Europe/Berlin'):
        return calendar_feeds.publication_calendars(self, [pub or self.pub], person, zone)


def test_repeated_amendment_poll_skips_history_and_reapplies_running_assignments():
    db = IssuedRows()
    cold = db.project()
    assert db.history_reads == 1
    expected = publication_duty_ids([([db.rows[0][-1]], False, None)], 'me')['s0']
    assert cold[0][0]['_calendar_duty_ids'] == {'s7': expected}
    for detail in CALENDAR_FEED_DETAIL:
        body = calendar_feed(db.project(), 'me', 'Rota', detail=detail)
        assert body == calendar_feed(cold, 'me', 'Rota', detail=detail)
        assert 'DTSTART:20261025T003000Z' in body and 'DTEND:20261025T013000Z' in body
        assert 'other' not in body
    assert db.history_reads == 1
    cold[0][0]['shifts'][0]['participants'].clear()
    running = schedule.Running(db.pub, {'s7': {'me'}})
    assert [p['id'] for p in db.project(running)[0][0]['shifts'][0]['participants']] == ['me']
    running.running = {'s7': {'other'}}
    assert 'BEGIN:VEVENT' not in calendar_feed(db.project(running), 'me', 'Rota', detail='generic')
    db.pub.effective_until = date(2026, 10, 25)
    assert db.project()[0][0]['shifts'] == []
    assert db.history_reads == 1


def test_issued_duties_do_not_cross_readers_tenants_zones_or_pools():
    db = IssuedRows()
    db.project()
    db.project()
    assert db.history_reads == 1
    db.project(person='other')
    db.project(zone='UTC')
    db.info['rota_organisation_id'] = 'elsewhere'
    db.project()
    db.pub.department_id = 'another'
    db.project()
    db.pool = Pool()
    db.project()
    assert db.history_reads == 6


@pytest.mark.parametrize('reason', ['oversize', 'unbound', 'writer', 'missing', 'cycle'])
def test_unstable_or_oversized_duties_always_use_the_frozen_reader(reason, monkeypatch):
    db = IssuedRows()
    if reason == 'oversize':
        monkeypatch.setattr(publication_facts, '_CALENDAR_BYTES', 8)
    elif reason == 'unbound':
        db.info.clear()
    elif reason == 'writer':
        db.info['rota_write'] = True
    elif reason == 'missing':
        db.rows.pop(0)
    else:
        db.rows[0] = ('v0', 'v7', True, 'v7', *db.rows[0][4:])
    assert db.project() == db.project()
    assert db.history_reads == 2


def test_only_complete_oversized_histories_skip_repeat_encoding(monkeypatch):
    db = IssuedRows()
    batches, encodings = [], Counter()
    encode = publication_facts._calendar_payload

    def counted(shifts, ids):
        encodings[shifts[0]['id']] += 1
        return encode(shifts, ids)

    def read(db, pubs, person_id, zone):
        batches.append([p.id for p in pubs])
        rows = {p.id: ([{'id': p.id, 'note': 'x' * 100 if p.id == 'large' else ''}], {}) for p in pubs}
        complete = set(rows)
        if len(batches) <= 2:
            complete.remove('partial')
        return rows, complete

    monkeypatch.setattr(publication_facts, '_calendar_payload', counted)
    monkeypatch.setattr(publication_facts, '_CALENDAR_BYTES', 64)
    pubs = [SimpleNamespace(**{**vars(db.pub), 'id': pid}) for pid in ('small', 'large', 'partial')]
    for _ in range(4):
        result = publication_facts.calendar_duties(db, pubs, 'me', 'UTC', read)
        assert result['large'] == ([{'id': 'large', 'note': 'x' * 100}], {})
        assert result['small'] == ([{'id': 'small', 'note': ''}], {})
        assert result['partial'] == ([{'id': 'partial', 'note': ''}], {})
        result['large'][0].clear()
    assert batches == [['small', 'large', 'partial'], ['large', 'partial'], ['large', 'partial'], ['large']]
    assert encodings == {'small': 1, 'large': 1, 'partial': 1}


def test_oversize_markers_share_the_limit_and_yield_to_reusable_facts(monkeypatch):
    db = IssuedRows()
    cache = OrderedDict()
    monkeypatch.setattr(publication_facts, '_publication_facts', cache)
    monkeypatch.setattr(publication_facts, '_LIMIT', 2)
    db.project()
    monkeypatch.setattr(publication_facts, '_CALENDAR_BYTES', 8)
    db.project(person='other')
    db.project(person='other')
    assert len(cache) == 2 and db.history_reads == 3
    assert publication_facts._one(db, db.pub, 'issued_score', lambda: 10) == 10
    assert len(cache) == 2
    db.project()
    assert db.history_reads == 3
    db.project(person='other')
    assert len(cache) == 2 and db.history_reads == 4
    db.project()
    assert db.history_reads == 4
    assert publication_facts._one(db, db.pub, 'issued_score', lambda: 0) == 10


def test_oversize_hint_can_be_replaced_and_relearned(monkeypatch):
    db = IssuedRows()
    monkeypatch.setattr(publication_facts, '_publication_facts', OrderedDict())
    monkeypatch.setattr(publication_facts, '_LIMIT', 1)
    monkeypatch.setattr(publication_facts, '_CALENDAR_BYTES', 8)
    encode = publication_facts._calendar_payload
    attempts = []

    def counted(shifts, ids):
        attempts.append(tuple(ids))
        return encode(shifts, ids)

    monkeypatch.setattr(publication_facts, '_calendar_payload', counted)
    for person, count in [('me', 1), ('other', 2), ('other', 2), ('me', 3), ('me', 3)]:
        db.project(person=person)
        assert len(attempts) == count
    assert db.history_reads == 5
    assert attempts == [('s7',)] * 3


def test_mixed_publications_batch_only_misses_and_never_reuse_live_lead_marks(monkeypatch):
    from apps.api.services import leadership

    db = IssuedRows()
    db.rows[-1][-1]['participants'][0]['team_lead'] = True
    qualified = True

    def marks(db, department_id, shifts, *, publications):
        assert department_id == 'dep'
        return [{**s, 'participants': [{**p, 'team_lead': qualified} for p in s['participants']]} for s in shifts]

    monkeypatch.setattr(leadership, 'qualified_lead_marks', marks)
    assert 'team lead' in calendar_feed(db.project(), 'me', 'Rota', detail='event_date')
    qualified = False
    assert 'team lead' not in calendar_feed(db.project(), 'me', 'Rota', detail='event_date')
    assert db.history_reads == 1

    batches = []

    def read(db, pubs, person_id, zone):
        batches.append([p.id for p in pubs])
        return {p.id: ([], {}) for p in pubs}, {p.id for p in pubs}

    new = SimpleNamespace(**{**vars(db.pub), 'id': 'next'})
    root = SimpleNamespace(**{**vars(db.pub), 'id': 'root', 'supersedes_id': None})
    for _ in range(2):
        facts = publication_facts.calendar_duties(db, [new, db.pub, root], 'me', 'Europe/Berlin', read)
        assert facts['v7'][0][0]['id'] == 's7'
        assert facts['next'] == facts['root'] == ([], {})
    assert batches == [['next', 'root'], ['root']]
