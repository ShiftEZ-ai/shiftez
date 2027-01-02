"""A day's History reads that day's sessions out of the kept rota copies, and answers as if it had read them whole."""
import copy
import json
import random
import tracemalloc
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import quote
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import PASSWORDS
from apps.api.db import transaction
from apps.api.services import session_history
from apps.api.services.access import department_person, scoped
from apps.api.snapshots import workspace_content
from packages.domain.time import aware
from tests.conftest import TEST_PASSWORD
from tests.governance_support import identity, second_department
from tests.test_organisation_isolation import OTHER, second_organisation
from tests.test_planner_redo import redo, undo
from tests.test_series_reconciliation import edit

BOTH = pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)], ids=['sqlite', 'postgresql'])
REASON = 'Synthetic session change'


# The reference: every kept copy and the whole current rota decoded and held at once, as History read them before.

def bulk_edits(db, actor, workspace_id):
    workspace = scoped(db, m.Workspace, workspace_id, actor)
    sets = list(db.scalars(select(m.ChangeSet).where(m.ChangeSet.workspace_id == workspace.id)
                           .order_by(m.ChangeSet.created_at.desc(), m.ChangeSet.seq.desc()).limit(60)))
    people = dict(db.execute(select(m.Person.id, m.Person.display_name).where(
        department_person(actor.organisation_id, actor.department_id))).all())
    from apps.api.change_snapshots import ADDED_SHIFT_IDS_KEY, DELTA_FORMAT, SNAPSHOT_FORMAT_KEY
    after, steps = {x['id']: x for x in workspace_content(db, workspace)['shifts']}, []
    for change in sets:
        snap = change.before_snapshot
        if snap.get(SNAPSHOT_FORMAT_KEY) == DELTA_FORMAT:
            added = set(snap.get(ADDED_SHIFT_IDS_KEY) or ())
            before = {sid: row for sid, row in after.items() if sid not in added}
            before.update({x['id']: x for x in snap.get('shifts', [])})
        else:
            before = {x['id']: x for x in snap.get('shifts', [])}
        steps.append((change, before, after))
        after = before

    def entry(change, changes):
        return {'at': change.created_at.isoformat(), 'by': db.get(m.Identity, change.actor_id).display_name,
                'reason': change.reason, 'undone': change.undone, 'changes': changes}
    return steps, people, entry


def bulk_of_session(db, actor, workspace_id, shift_id):
    steps, people, entry = bulk_edits(db, actor, workspace_id)
    entries = [entry(change, changes) for change, before, after in steps
               if (changes := session_history.words(before.get(shift_id), after.get(shift_id), people))]
    return {'shift_id': shift_id, 'entries': entries, 'partial': len(steps) == 60}


def bulk_of_day(db, actor, workspace_id, day):
    steps, people, entry = bulk_edits(db, actor, workspace_id)
    zone, entries = ZoneInfo(db.get(m.Organisation, actor.organisation_id).timezone), []
    for change, before, after in steps:
        found = {key: row for rows in (before, after) for key, row in rows.items()
                 if aware(row['start']).astimezone(zone).date() == day}
        for key, row in sorted(found.items(), key=lambda x: (x[1]['start'], x[0])):
            if changes := session_history.words(before.get(key), after.get(key), people):
                entries.append({**entry(change, changes), 'session': {
                    'id': key, 'start': row['start'], 'end': row['end'], 'assignment_type_id': row.get('assignment_type_id'),
                    'location_id': row.get('location_id'), 'service_ids': row.get('service_ids') or []}})
    return {'day': day.isoformat(), 'entries': entries, 'partial': len(steps) == 60}


@pytest.mark.parametrize('carried, edits', [(1, 1), (96, 60)])
def test_day_history_skips_unchanged_rows_shared_by_compact_edits(monkeypatch, carried, edits):
    """Compact edits reuse the same row for unchanged sessions. Whole copies supply independent rows."""
    db = SimpleNamespace(get=lambda *_: SimpleNamespace(timezone='Europe/Copenhagen'))
    actor = SimpleNamespace(organisation_id='org')
    day, next_day = date(2026, 10, 25), date(2026, 10, 26)

    def session(key):
        return {'id': key, 'start': '2026-10-24T22:30:00Z', 'end': '2026-10-25T02:30:00Z'}

    unchanged = {str(i): session(str(i)) for i in range(carried)}
    before = {**unchanged, 'move': session('move'), 'remove': session('remove'), 'copy': session('copy'),
              'staff': {**session('staff'), 'participants': [{'person_id': 'hidden'}]}}
    after = {**unchanged, 'move': {**session('move'), 'start': '2026-10-25T23:30:00Z', 'end': '2026-10-26T02:30:00Z'},
             'add': session('add'), 'copy': session('copy'), 'staff': session('staff')}
    steps = [('Edit', before, after)] + [('Elsewhere', before.copy(), before) for _ in range(edits - 1)]
    original = copy.deepcopy(steps)

    def entry(change, changes):
        return {'reason': change, 'changes': changes}

    def describe(_change, old, new):
        return session_history.words(old, new, {})

    monkeypatch.setattr(f'{__name__}.bulk_edits', lambda *_: (steps, {}, entry))
    monkeypatch.setattr(session_history, 'edits', lambda *_: (steps, describe, entry))
    expected = [bulk_of_day(db, actor, 'rota', d) for d in (day, next_day)]
    compared, words = [], session_history.words

    def counted(old, new, people):
        compared.append((old or new)['id'])
        return words(old, new, people)

    monkeypatch.setattr(session_history, 'words', counted)
    shown, moved = [session_history.of_day(db, actor, 'rota', d) for d in (day, next_day)]
    assert json.dumps([shown, moved]) == json.dumps(expected)
    assert [entry['changes'] for entry in shown['entries']] == [
        ['Session created'], ['Time changed'], ['Session removed'], ['Removed Unknown']]
    assert [entry['changes'] for entry in moved['entries']] == [['Time changed']]
    assert compared == ['add', 'copy', 'move', 'remove', 'staff', 'move']
    assert steps == original


def day_path(workspace, day):
    return f"/api/workspaces/{workspace['id']}/days/{day}/history"


def session_path(workspace, shift_id):
    return f"/api/workspaces/{workspace['id']}/shifts/{quote(shift_id)}/history"


def answer(h, path):
    response = h.client('auditor').get(path)
    assert response.status_code == 200, response.text
    return response.content


def reference(h, monkeypatch, path):
    with monkeypatch.context() as patch:
        patch.setattr(session_history, 'of_day', bulk_of_day)
        patch.setattr(session_history, 'of_session', bulk_of_session)
        return answer(h, path)


def walked(h, monkeypatch, path):
    """The answer when the database cannot open the copies, so they are walked one at a time."""
    with monkeypatch.context() as patch:
        patch.setattr(session_history, 'read', lambda db, query, otherwise: otherwise())
        return answer(h, path)


def same(h, monkeypatch, path):
    """The history, after checking that both ways of reading it give the bytes of the reference."""
    shown = answer(h, path)
    expected = reference(h, monkeypatch, path)
    assert shown == expected
    assert walked(h, monkeypatch, path) == expected
    return json.loads(shown)


def keep_copies(h, workspace, copies):
    """Edits after the rota's own ones, oldest first, that kept these sessions; every fifth was undone."""
    first = m.now() + timedelta(minutes=1)
    actors = [h.seed['identities'][role] for role in ('coordinator', 'approver')]
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all([m.ChangeSet(workspace_id=workspace['id'], actor_id=actors[n % 2], before_snapshot=content,
                                resulting_content_revision=workspace['content_revision'], reason=f'Edit {n}',
                                undone=n % 5 == 0, created_at=first + timedelta(seconds=n))
                    for n, content in enumerate(copies)])


def use_zone(h, name):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = name


def by_reason(shown, session_id):
    return {entry['reason']: entry['changes'] for entry in shown['entries'] if entry['session']['id'] == session_id}


@BOTH
def test_day_history_is_byte_identical_through_real_edits(request, monkeypatch, database):
    h = request.getfixturevalue(database)
    w = h.shift(h.workspace(), '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[])['workspace']
    [moved] = h.detail(w)['shifts']
    w = h.shift(w, '2026-10-05T22:00:00+02:00', '2026-10-06T06:00:00+02:00', people=[])['workspace']
    [night] = [row for row in h.detail(w)['shifts'] if row['id'] != moved['id']]
    w = edit(h, w, moved, start='2026-10-07T08:00:00+02:00', end='2026-10-07T12:00:00+02:00', override_reason=REASON)

    def days():
        return {day: same(h, monkeypatch, day_path(w, f'2026-10-0{day}')) for day in range(4, 9)}

    def changes(shown, row):
        return [entry['changes'] for entry in shown['entries'] if entry['session']['id'] == row['id']]

    shown = days()
    # A move is on the day it left and the day it went to; a night only on the day it starts.
    assert changes(shown[5], moved) == [['Time changed'], ['Session created']]
    assert changes(shown[7], moved) == [['Time changed']]
    assert changes(shown[5], night) == [['Session created']] and not changes(shown[6], night)
    assert not shown[4]['entries'] and not shown[8]['entries']
    assert not any(value['partial'] for value in shown.values())

    w = undo(h, w)['workspace']
    shown = days()
    assert changes(shown[7], moved) == [['Time changed'], ['Time changed']]
    # The Undo step cannot be undone itself, so it carries the mark as well as the edit it took back.
    assert [entry['undone'] for entry in shown[7]['entries']] == [True, True]
    assert [entry['undone'] for entry in shown[5]['entries']] == [True, True, False, False]
    w = redo(h, w)['workspace']
    days()
    w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [moved['id']], 'action': 'remove',
                                                  'reason': REASON}, revision=w['revision'])['workspace']
    assert changes(days()[7], moved)[0] == ['Session removed']

    # The first and last days a date can name have no day beyond them to read.
    for day in ('0001-01-01', '9999-12-31'):
        assert same(h, monkeypatch, day_path(w, day)) == {'day': day, 'entries': [], 'partial': False}


@BOTH
def test_sixty_edits_across_clock_changes_and_time_zones_read_the_same(request, monkeypatch, database):
    """Random adds, removals, moves and changes, by hour around both clock changes, with instants written in any offset."""
    h = request.getfixturevalue(database)
    w = h.shift(h.workspace('Clock changes', '2026-10-19', '2026-11-02'), '2026-10-25T08:00:00+02:00',
                '2026-10-25T12:00:00+02:00', people=[])['workspace']
    rng, people = random.Random(60), h.seed['people'][:3]
    # Copenhagen changes its clock on 29 March and 25 October, Havana at midnight on 8 March and 1 November.
    middles = [datetime(2026, month, day, 1, tzinfo=timezone.utc) for month, day in ((3, 29), (10, 25), (3, 8), (11, 1))]
    offsets = [timezone(timedelta(hours=hours)) for hours in (0, 0, 0, 14, -12)]

    def times():
        start = rng.choice(middles) + timedelta(minutes=30 * rng.randint(-96, 96))
        zone = rng.choice(offsets)
        start, end = (value.astimezone(zone).isoformat() for value in (start, start + timedelta(hours=rng.choice((4, 12)))))
        return {'start': start.replace('+00:00', rng.choice(('+00:00', 'Z'))), 'end': end}

    rota, copies = {}, []

    def add():
        row = {'id': m.uid(), **times(), 'cancelled': False, 'locked': False, 'location_id': h.seed['locations'][0],
               'assignment_type_id': h.seed['type'], 'service_ids': [h.seed['services'][0]], 'participants': []}
        rota[row['id']] = row

    for _ in range(40):
        add()
    for _ in range(64):
        copies.append({'shifts': copy.deepcopy(list(rota.values()))})
        for _ in range(rng.randint(1, 6)):
            row = rng.choice(list(rota.values()))
            action = rng.choice(('add', 'remove', 'move', 'move', 'close', 'staff'))
            if action == 'add':
                add()
            elif action == 'remove':
                del rota[row['id']]
            elif action == 'move':
                row.update(times())
            elif action == 'close':
                row['cancelled'] = not row['cancelled']
            else:
                row['participants'] = [{'person_id': person} for person in rng.sample(people, rng.randint(0, 2))]
    # Named cases, in the last copies: half an hour either side of the midnights that 25 and 29 lie between.
    edges = {'2026-10-24T21:30:00+00:00': '2026-10-24', '2026-10-24T22:30:00+00:00': '2026-10-25',
             '2026-10-25T22:30:00+00:00': '2026-10-25', '2026-10-25T23:30:00+00:00': '2026-10-26',
             '2026-03-28T22:30:00+00:00': '2026-03-28', '2026-03-28T23:30:00+00:00': '2026-03-29',
             '2026-03-29T21:30:00+00:00': '2026-03-29', '2026-03-29T22:30:00+00:00': '2026-03-30'}
    named = {start: {'id': m.uid(), 'start': start, 'end': start[:11] + '23:59:00+00:00'} for start in edges}
    copies[-1]['shifts'] += named.values()
    keep_copies(h, w, copies)

    days = [(middle + timedelta(days=n)).date().isoformat() for middle in middles for n in (-1, 0, 1)]
    seen, undone = set(), set()
    for zone in ('Europe/Copenhagen', 'America/Havana', 'Pacific/Kiritimati', 'Pacific/Pago_Pago'):
        use_zone(h, zone)
        shown = {day: same(h, monkeypatch, day_path(w, day)) for day in days}
        assert all(value['partial'] for value in shown.values())
        assert sum(len(value['entries']) for value in shown.values()) > 50
        seen |= {line.split(' ')[0] for value in shown.values() for entry in value['entries'] for line in entry['changes']}
        undone |= {entry['undone'] for value in shown.values() for entry in value['entries']}
        if zone == 'Europe/Copenhagen':
            for start, day in edges.items():
                assert [on for on, value in shown.items() if by_reason(value, named[start]['id'])] == [day], start
    assert {'Session', 'Time', 'Closed', 'Added', 'Removed'} <= seen and undone == {True, False}

    # One session's History reads the copies the same way.
    lasting = max(copies[-1]['shifts'], key=lambda row: sum(row['id'] in {x['id'] for x in kept['shifts']} for kept in copies))
    assert same(h, monkeypatch, session_path(w, lasting['id']))['entries']
    for missing in (m.uid(), '\x00', lasting['id'] + '\x00'):
        assert same(h, monkeypatch, session_path(w, missing)) == {'shift_id': missing, 'entries': [], 'partial': True}


@BOTH
def test_older_and_awkward_copies_read_the_same(request, monkeypatch, database):
    """PostgreSQL stores escapes its text cannot hold but opens no JSON around them: those copies are read whole, in turn."""
    h = request.getfixturevalue(database)
    w = h.shift(h.workspace(), people=[])['workspace']
    [row] = h.detail(w)['shifts']
    bare = {key: row[key] for key in ('id', 'start', 'end')}
    elsewhere = {**bare, 'id': m.uid(), 'start': '2026-10-08T08:00:00+00:00', 'end': '2026-10-08T12:00:00+00:00'}
    quoted = {**elsewhere, 'attributes': {'id': row['id'], 'start': row['start'], 'note': f'"id": "{row["id"]}" \\ Ä \U0001f4c5'}}
    keep_copies(h, w, [{}, {'shifts': []}, {'shifts': [quoted]}, {'shifts': [quoted, bare]},
                       {'shifts': [{**bare, 'cancelled': None, 'participants': [{'person_id': h.seed['people'][0]}]}]},
                       {'shifts': [{**bare, 'locked': True}, elsewhere]}])
    whole, real = [], session_history.whole_copies

    def counted(db, change_ids):
        whole.append(len(change_ids))
        return real(db, change_ids)

    def check():
        shown = {day: same(h, monkeypatch, day_path(w, day)) for day in ('2026-10-04', '2026-10-08')}
        with monkeypatch.context() as patch:
            patch.setattr(session_history, 'whole_copies', counted)
            whole.clear()
            answer(h, day_path(w, '2026-10-04'))
        return shown

    shown = check()
    assert whole == []
    changes = by_reason(shown['2026-10-04'], row['id'])
    assert changes['Edit 2'] == ['Session created'] and 'Unlocked' in changes['Edit 5']
    assert by_reason(shown['2026-10-08'], elsewhere['id'])['Edit 3'] == ['Session removed']

    for n, note in enumerate(('\x00', '\ud800')):
        with transaction(h.app.state.engine, write=True) as db:
            db.add(m.ChangeSet(workspace_id=w['id'], actor_id=h.seed['identities']['coordinator'], reason=f'Awkward {n}',
                before_snapshot={'shifts': [{**quoted, 'attributes': {'note': note}}, {**bare, 'cancelled': True}]},
                resulting_content_revision=w['content_revision'], created_at=m.now() + timedelta(hours=1 + n)))
        assert 'Reopened' in by_reason(check()['2026-10-04'], row['id'])[f'Awkward {n}']
        assert bool(whole) == (database == 'pg')


@BOTH
def test_day_history_stays_closed_to_others_and_to_other_rotas(request, monkeypatch, database):
    h = request.getfixturevalue(database)
    w = h.shift(h.workspace())['workspace']
    [row] = h.detail(w)['shifts']
    w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [row['id']], 'action': 'lock',
                                                  'reason': REASON}, revision=w['revision'])['workspace']
    beside = h.shift(h.workspace('Another rota'), people=[])['workspace']
    private = h.command('coordinator', 'workspace.create', {'name': 'Private draft', 'starts_on': '2026-10-04',
        'ends_on': '2026-10-11', 'visibility': 'private', 'purpose': 'sandbox'})['workspace']
    private = h.shift(private, people=[])['workspace']
    department = second_department(h)
    identity(h, 'separate-coordinator', ['coordinator'], department=department)
    with transaction(h.app.state.engine, write=True) as db:
        h.seed['identities'].update(second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))['identities'])

    day = '2026-10-04'
    h.get('staff', day_path(w, day), status=403)
    for outsider in ('separate-coordinator', OTHER + 'coordinator'):
        h.get(outsider, day_path(w, day), status=404)
    for role in ('auditor', 'approver', 'separate-coordinator', OTHER + 'coordinator'):
        h.get(role, day_path(private, day), status=404)
    # The same day in three rotas: each shows its own session only.
    assert {entry['session']['id'] for entry in same(h, monkeypatch, day_path(w, day))['entries']} == {row['id']}
    assert {entry['session']['id'] for entry in same(h, monkeypatch, day_path(beside, day))['entries']} == {
        x['id'] for x in h.detail(beside)['shifts']}
    assert {entry['session']['id'] for entry in h.get('coordinator', day_path(private, day))['entries']} == {
        x['id'] for x in h.detail(private)['shifts']}

    label = 'Fictional person of another department'
    outside = h.configure('people', {'display_name': label}, role='separate-admin')['record']['id']
    with transaction(h.app.state.engine, write=True) as db:
        kept = db.scalar(select(m.ChangeSet).where(m.ChangeSet.workspace_id == w['id'])
                         .order_by(m.ChangeSet.created_at.desc(), m.ChangeSet.seq.desc()).limit(1))
        content = copy.deepcopy(kept.before_snapshot)
        content['shifts'][0]['participants'][0]['person_id'] = outside
        kept.before_snapshot = content
    shown = same(h, monkeypatch, day_path(w, day))
    assert 'Removed Unknown' in shown['entries'][0]['changes'] and label not in json.dumps(shown)


@BOTH
def test_sixty_kept_rotas_are_never_in_memory_for_one_day(request, monkeypatch, database):
    h = request.getfixturevalue(database)
    w = h.shift(h.workspace(), people=[])['workspace']
    [row] = h.detail(w)['shifts']
    others = [{**row, 'id': m.uid(), 'start': '2026-10-09T08:00:00+00:00', 'end': '2026-10-09T12:00:00+00:00',
               'attributes': {'note': f'{n:04}' * 1250}} for n in range(100)]
    keep_copies(h, w, [{'shifts': [*others, {**row, 'cancelled': n % 2 == 0}]} for n in range(60)])
    one_copy, path = len(json.dumps(others)), day_path(w, '2026-10-04')
    shown = same(h, monkeypatch, path)
    # The session's creation is the 61st edit: outside the 60 shown.
    assert shown['partial'] is True and len(shown['entries']) == 59

    # The other day's sessions are never sent: first the day's ids, then those sessions.
    results, real = [], session_history.read

    def recorded(*args):
        results.append(list(real(*args)))
        return results[-1]

    with monkeypatch.context() as patch:
        patch.setattr(session_history, 'read', recorded)
        answer(h, path)
    ids, sessions = results
    assert [tuple(x) for x in ids] == [(row['id'], row['start'])]
    assert len(sessions) == 60 and {entry[1]['id'] for entry in sessions} == {row['id']}

    def peak(find, *args):
        tracemalloc.start()
        try:
            find(*args)
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    assert peak(reference, h, monkeypatch, path) > 50 * one_copy, 'the measure sees whole copies'
    assert peak(answer, h, path) < 4 * one_copy
    assert peak(walked, h, monkeypatch, path) < 8 * one_copy, 'walked copies are let go one by one'
