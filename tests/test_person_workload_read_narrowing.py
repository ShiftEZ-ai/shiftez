"""A person's workload opens only the sessions of each stored rota, and answers with the bytes it always did (#4820)."""
import json
import re
from collections.abc import Mapping

import pytest
from sqlalchemy import event, inspect, select
from sqlalchemy.dialects import postgresql

from apps.api import models as m
from apps.api.auth import PASSWORDS
from apps.api.db import transaction
from apps.api.services import person_workload
from apps.api.services.schedule import in_force_shifts, until
from packages.domain.overlap import overlap_dates
from packages.domain.time import aware
from .conftest import TEST_PASSWORD
from .governance_support import second_department
from .test_calendar_feed_performance_parity import Rotas
from .test_organisation_isolation import OTHER, second_organisation

BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
OWN_READERS = ('_totals', '_weekends', '_limits')


def test_publication_projection_has_no_full_snapshot_postgresql_cast():
    class Bind:
        dialect = postgresql.dialect()

        def get_bind(self):
            return self

    escaped, shifts, metric_version = person_workload._publication_snapshot_projection(Bind())
    sql = str(select(escaped, shifts, metric_version).compile(dialect=Bind.dialect))
    assert 'publications.snapshot -> %(snapshot_' in sql
    assert 'publications.snapshot ->> %(snapshot_' in sql
    assert 'SELECT publications.snapshot' not in sql
    assert 'CAST(publications.snapshot AS JSON)' not in sql


def path(person, on='2026-10-06', draft=None):
    return f'/api/people/{person}/workload?on={on}' + (f'&workspace_id={draft}' if draft else '')


def periods(response):
    return {row['key']: row for row in response.json()['periods']}


def seat(duty, **changes):
    """The duty with its first participant changed."""
    duty['participants'][0].update(changes)
    return duty


def stored(h, draft=None):
    """The department's current publications with everything they hold, and the selected draft."""
    with transaction(h.app.state.engine) as db:
        pubs = list(db.scalars(select(m.Publication).where(
            m.Publication.department_id == h.seed['department_id'], m.Publication.current.is_(True),
        ).order_by(m.Publication.starts_on, m.Publication.sequence)))
        return pubs, db.get(m.Workspace, draft) if draft else None


def previous_sessions(pubs, chosen, data):
    """The session list before #4820, kept as the reference: whole snapshots, trimmed to what is in force."""
    zone, context = data['organisation']['timezone'], data['quota_context']
    first, last = overlap_dates(aware(context['start']), aware(context['end']), zone)
    sessions = []
    for pub in pubs:
        if pub.starts_on >= last or until(pub) <= first or chosen and pub.id == chosen.base_publication_id:
            continue
        before = chosen.starts_on if chosen and pub.id == chosen.replaces_publication_id else None
        for shift in in_force_shifts(pub, pub.snapshot['shifts'], zone, before):
            if pub.snapshot.get('metric_version', 'scheduled-v1') == 'scheduled-v1':
                shift = {**shift, 'participants': [{k: v for k, v in p.items() if k != 'segments'}
                                                   for p in shift['participants']]}
            sessions.append(shift)
    if chosen:
        sessions += [shift for shift in data['shifts'] if shift['workspace_id'] == chosen.id]
    return sessions


def same_as_before(h, person, monkeypatch, *, role='coordinator', on='2026-10-06', draft=None):
    """Read with today's service, then with every reader given the full reference list: the same bytes."""
    pubs, chosen = stored(h, draft)
    originals = {name: getattr(person_workload, name) for name in ('evaluate_quotas', *OWN_READERS)}
    reference, calls = [], []

    def quotas(data, *args):
        # The first period always asks for quotas before its totals, so the reference is ready for every reader.
        sessions = previous_sessions(pubs, chosen, data)
        assert json.dumps(data['shifts'], default=str) == json.dumps(sessions, default=str), 'Quotas still see every session, unchanged and in order'
        reference[:] = [sessions]
        return originals['evaluate_quotas']({**data, 'shifts': sessions}, *args)

    def whole(name):
        def reader(data, person_id, *args):
            assert all(any(p['person_id'] == person_id for p in shift['participants']) for shift in data['shifts'])
            calls.append(name)
            return originals[name]({**data, 'shifts': reference[0], '_person_dates_cache': {},
                                    '_scope_interval_cache': {}, '_line_index_cache': {}}, person_id, *args)
        return reader

    client, url = h.client(role), path(person, on, draft)
    current = client.get(url)
    with monkeypatch.context() as patch:
        patch.setattr(person_workload, 'evaluate_quotas', quotas)
        for name in OWN_READERS:
            patch.setattr(person_workload, name, whole(name))
        before = client.get(url)
    assert current.status_code == before.status_code == 200, (current.text, before.text)
    assert current.content == before.content
    assert calls == list(OWN_READERS) * len(current.json()['periods']), 'The reference answered every period'
    return current


def rules(h, person):
    """Every rule kind these readers count, over windows that reach outside the displayed periods."""
    h.policy({'kind': 'max_hours', 'hours': 60})
    h.policy({'kind': 'max_duties', 'maximum': 14, 'window': 'rolling', 'window_days': 14, 'include_overtime': False},
             {'person_id': person})
    h.policy({'kind': 'max_duties', 'maximum': 9, 'group_by': 'supervisor'})
    h.policy({'kind': 'max_duties', 'maximum': 9, 'window': 'rolling', 'window_days': 28, 'group_by': 'weekday'})
    h.policy({'kind': 'max_consecutive_weekends', 'maximum': 4, 'weekend_start': 5}, {'person_id': person})
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'metric': 'reserved_hours',
              'comparison': 'maximum', 'amount': 200}, {'person_id': person})
    # Its share of the block counts the session days of the whole department, not only this person's.
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2027-01-01', 'metric': 'duties',
              'comparison': 'minimum', 'amount': 12, 'proration_basis': 'countable_session_days'}, {'person_id': person})


def published_autumn(rotas):
    """A legacy rota, one cut short, its replacement and a later one, with duties at every edge a reader looks at."""
    me, other, split = rotas.me, rotas.other, [
        {'start': '2026-10-08T08:00:00+02:00', 'end': '2026-10-08T10:00:00+02:00'},
        {'start': '2026-10-08T12:00:00+02:00', 'end': '2026-10-08T16:00:00+02:00'}]
    rotas.issue('2026-09-01', '2026-10-01', [
        # Issued before split presence was counted: its whole envelope stays the scheduled time.
        seat(rotas.duty('2026-09-15T08:00:00+02:00', hours=8), segments=[
            {'start': '2026-09-15T08:00:00+02:00', 'end': '2026-09-15T10:00:00+02:00'},
            {'start': '2026-09-15T12:00:00+02:00', 'end': '2026-09-15T16:00:00+02:00'}]),
        rotas.duty('2026-09-16T08:00:00+02:00', other)], metric_version=...)
    cut_short = rotas.issue('2026-10-01', '2026-10-20', [
        rotas.duty('2026-10-04T08:00:00+02:00', other, me),
        rotas.duty('2026-10-05T08:00:00+02:00', cancelled=True),
        rotas.duty('2026-10-05T14:00:00+02:00', closed=True),
        # This person is named only as the supervisor: the duty is the other person's.
        seat(rotas.duty('2026-10-05T18:00:00+02:00', other), participation='trainee', supervisor_person_id=me),
        seat(rotas.duty('2026-10-06T08:00:00+02:00'), participation='trainee', supervisor_person_id=other),
        seat(rotas.duty('2026-10-07T08:00:00+02:00'), overtime=True, team_lead=True),
        seat(rotas.duty('2026-10-08T08:00:00+02:00', hours=8), segments=split),
        rotas.duty('2026-10-09T20:00:00+02:00', hours=12),
        rotas.duty('2026-10-13T08:00:00+02:00'),
        rotas.duty('2026-10-14T08:00:00+02:00', other)], effective_until='2026-10-12')
    rotas.issue('2026-10-12', '2026-10-20', [rotas.duty('2026-10-13T10:00:00+02:00')], replaces=cut_short)
    rotas.issue('2026-10-20', '2026-12-01', [
        rotas.duty('2026-10-31T22:00:00+02:00'), rotas.duty('2026-11-02T08:00:00+02:00', other)])


@BOTH
def test_published_workload_bytes_match_the_full_snapshot_reader(h, monkeypatch):
    rotas = Rotas(h)
    rules(h, rotas.me)
    published_autumn(rotas)
    mine = same_as_before(h, rotas.me, monkeypatch)
    assert mine.content == same_as_before(h, rotas.me, monkeypatch, role='staff').content
    same_as_before(h, rotas.other, monkeypatch)
    for day in ('2026-10-13', '2026-11-01'):
        same_as_before(h, rotas.me, monkeypatch, on=day)

    found = periods(mine)
    totals = found['this_month']['totals']
    # 4, 6, 7, 8 and 9 October, the replacement's 13th, and the 31st with two of its four hours in October.
    assert (totals['duties'], totals['hours'], totals['reserved_hours']) == (7, 36, 38)
    assert (totals['overtime_duties'], totals['lead_turns']) == (1, 1)
    # The legacy rota's eight hours, then 4 and 6 October.
    assert (found['rolling_12_weeks']['totals']['duties'], found['rolling_12_weeks']['totals']['hours']) == (3, 16)
    assert found['this_rota']['ends_on'] == '2026-10-12'
    assert {row['kind'] for row in found['this_month']['limits']} == {'max_hours', 'max_duties'}
    assert found['this_month']['quotas'] and found['this_month']['weekends']


@BOTH
@pytest.mark.parametrize('kind', ['amendment', 'replacement'])
def test_draft_workload_bytes_match_the_full_snapshot_reader(h, kind, monkeypatch):
    person, other = h.seed['people'][:2]
    first = h.workspace()
    for start, end, people in (('2026-10-04T08:00', '2026-10-04T12:00', [person]),
                               ('2026-10-05T08:00', '2026-10-05T12:00', [other]),
                               ('2026-10-08T08:00', '2026-10-08T12:00', [person])):
        first = h.shift(first, f'{start}:00+02:00', f'{end}:00+02:00', people=people)['workspace']
    publication = h.publish(first)['publication_id']
    later = h.workspace('Later rota', '2026-10-11', '2026-10-18')
    h.publish(h.shift(later, '2026-10-12T08:00:00+02:00', '2026-10-12T12:00:00+02:00', people=[person])['workspace'])
    rules(h, person)
    if kind == 'amendment':
        draft = h.detail(h.workspace(base=publication))['workspace']
    else:
        draft = h.command('coordinator', 'workspace.create', {
            'name': 'Synthetic replacement', 'starts_on': '2026-10-07', 'ends_on': '2026-10-11',
            'replaces_publication_id': publication})['workspace']
    draft = h.shift(draft, '2026-10-09T08:00:00+02:00', '2026-10-09T12:00:00+02:00', people=[person])['workspace']

    found = periods(same_as_before(h, person, monkeypatch, draft=draft['id']))
    # An amendment carries both earlier duties; a replacement ends the old rota before 8 October.
    assert found['this_month']['totals']['duties'] == (4 if kind == 'amendment' else 3)
    assert periods(same_as_before(h, person, monkeypatch))['this_month']['totals']['duties'] == 3


@BOTH
def test_workload_without_active_duties_matches_the_full_snapshot_reader(h, monkeypatch):
    person = h.seed['people'][0]
    unpublished = same_as_before(h, person, monkeypatch)
    assert unpublished.json()['workspace'] is None and 'this_rota' not in periods(unpublished)
    rotas = Rotas(h)
    rotas.issue('2026-10-04', '2026-10-11', [
        rotas.duty('2026-10-05T08:00:00+02:00', cancelled=True), rotas.duty('2026-10-06T08:00:00+02:00', closed=True)])
    rotas.issue('2026-10-11', '2026-10-18', [])
    inactive = same_as_before(h, rotas.me, monkeypatch)
    assert {row['totals']['duties'] for row in periods(inactive).values()} == {0}
    assert {row['totals']['reserved_hours'] for row in periods(inactive).values()} == {0}


@BOTH
def test_each_issued_metric_version_keeps_its_meaning(h):
    """No recorded version, or a recorded null, is the first one: it counts the envelope of a split duty."""
    rotas = Rotas(h)
    weeks = [('2026-09-07', '2026-09-14', ..., 8), ('2026-09-14', '2026-09-21', None, 8),
             ('2026-09-21', '2026-09-28', 'scheduled-v1', 8), ('2026-09-28', '2026-10-05', 'scheduled-v2', 6)]
    for starts, ends, version, _ in weeks:
        rotas.issue(starts, ends, [seat(rotas.duty(f'{starts}T08:00:00+02:00', hours=8), segments=[
            {'start': f'{starts}T08:00:00+02:00', 'end': f'{starts}T10:00:00+02:00'},
            {'start': f'{starts}T12:00:00+02:00', 'end': f'{starts}T16:00:00+02:00'}])], metric_version=version)
    for starts, _, version, hours in weeks:
        totals = periods(h.client('coordinator').get(path(rotas.me, starts)))['this_week']['totals']
        assert (totals['duties'], totals['hours'], totals['reserved_hours']) == (1, hours, 8), version


@BOTH
def test_only_sessions_and_their_metric_leave_the_stored_snapshot(h, monkeypatch):
    rotas = Rotas(h)
    published_autumn(rotas)
    assert len(rotas.snapshot) > 10 and rotas.validation, 'The stored rota holds far more than its sessions'
    opened, statements = [], []
    interval = person_workload.planned_publication_interval

    def seen(pub, before=None):
        opened.append(pub)
        return interval(pub, before)

    def executed(conn, cursor, statement, parameters, context, many):
        statements.append((statement, parameters))

    h.client('coordinator')  # sign in first
    monkeypatch.setattr(person_workload, 'planned_publication_interval', seen)
    event.listen(h.app.state.engine, 'before_cursor_execute', executed)
    try:
        response = h.client('coordinator').get(path(rotas.me))
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', executed)
    assert response.status_code == 200, response.text
    assert periods(response)['this_month']['totals']['duties'] == 7

    assert len(opened) == 4
    for pub in opened:
        assert {'snapshot', 'validation'} <= inspect(pub).unloaded
    assert not [statement for statement, _ in statements if 'publications.validation' in statement]
    (statement, parameters), = [row for row in statements if 'publications.snapshot' in row[0]]
    # The base column itself is absent. Every remaining mention is a JSON key/type projection.
    assert not re.search(r'(?:^|,\s*)publications\.snapshot\s*(?:,|FROM)', statement, re.I)
    values = parameters.values() if isinstance(parameters, Mapping) else parameters
    keys = {value.strip('$."') for value in values if isinstance(value, str)} & set(rotas.snapshot)
    assert keys == {'shifts', 'metric_version'}


@BOTH
def test_workload_counts_only_the_readers_department_and_organisation(h, monkeypatch):
    rotas = Rotas(h)
    sibling = second_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        there = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
    here = rotas.issue('2026-10-04', '2026-10-11', [rotas.duty('2026-10-05T08:00:00+02:00')])
    # Rows no command can write: rotas of another department and another organisation that list this person.
    elsewhere = [
        rotas.issue('2026-10-04', '2026-10-11', [rotas.duty('2026-10-06T08:00:00+02:00', hours=5)], department_id=sibling),
        rotas.issue('2026-10-04', '2026-10-11', [rotas.duty('2026-10-07T08:00:00+02:00', hours=6)],
                    department_id=there['department_id'], created_by=there['identities'][OTHER + 'coordinator'])]
    issued, evaluate_quotas = [], person_workload.evaluate_quotas

    def quotas(data, *args):
        issued.append([row['publication_id'] for row in data['quota_context']['publications']])
        return evaluate_quotas(data, *args)

    with monkeypatch.context() as patch:
        patch.setattr(person_workload, 'evaluate_quotas', quotas)
        assert h.client('coordinator').get(path(rotas.me)).status_code == 200
    assert issued and all(ids == [here] for ids in issued)
    response = same_as_before(h, rotas.me, monkeypatch)
    totals = periods(response)['this_month']['totals']
    assert (totals['duties'], totals['hours']) == (1, 4)
    assert not [ident for ident in elsewhere if ident in response.text]
    h.seed['identities'].update(there['identities'])
    refused = h.client(OTHER + 'coordinator').get(path(rotas.me))
    assert refused.status_code == 404 and rotas.me not in refused.text
