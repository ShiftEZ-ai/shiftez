"""An amended subscription reuses only its issued duties, before any live filters."""
from collections import namedtuple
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
