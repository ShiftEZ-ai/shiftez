"""The last night of a replaced rota stays with that rota, and is shown until it ends: once, to the people who see it on
any other night. Rota A holds a night from 7 to 8 Oct; rota B replaces A from 8 Oct."""
import json
from types import SimpleNamespace

import pytest

from apps.api.db import transaction
from apps.api.services.published_changes import absence_attention
from packages.contracts.schemas import MAX_DUTY_DURATION_MINUTES
from packages.domain import time as clock

NIGHT = ('2026-10-07T20:00:00+02:00', '2026-10-08T08:00:00+02:00')


@pytest.fixture
def at():
    before = clock._offset
    clock.pin_clock('2026-10-07T17:00:00+00:00')
    yield clock.pin_clock
    clock._offset = before


@pytest.fixture
def rotas(h, at):
    own, colleague, _ = h.seed['people']
    w = h.shift(h.workspace('Rota A'), *NIGHT, people=[own])['workspace']
    w = h.shift(w, *NIGHT, people=[colleague], service=1)['workspace']
    # On a replaced day: it belongs to nobody once B is in force.
    w = h.shift(w, '2026-10-08T09:00:00+02:00', '2026-10-08T12:00:00+02:00', people=[own])['workspace']
    first = h.publish(w)['publication_id']
    night, = (r for r in h.detail(w)['shifts'] if r['start'].startswith('2026-10-07') and r['participants'][0]['person_id'] == own)
    b = h.command('coordinator', 'workspace.create', {'name': 'Rota B', 'starts_on': '2026-10-08', 'ends_on': '2026-10-15',
                                                      'replaces_publication_id': first})['workspace']
    b = h.shift(b, '2026-10-08T13:00:00+02:00', '2026-10-08T17:00:00+02:00', people=[colleague])['workspace']
    second = h.publish(b)['publication_id']
    return first, second, night


def shown(h, role, start, end, extra=''):
    body = h.get(role, f'/api/schedule/sessions?start={start}&end={end}{extra}')
    return sorted((r['start'][:13], r['publication_id']) for r in body['shifts'])


def test_the_night_is_shown_on_the_morning_it_ends_and_once_in_a_window_with_both_rotas(h, rotas):
    first, second, _ = rotas
    night, day = ('2026-10-07T18', first), ('2026-10-08T11', second)
    for start, end in (('2026-10-08', '2026-10-09'), ('2026-10-08', '2026-10-15'), ('2026-10-07', '2026-10-15')):
        assert shown(h, 'coordinator', start, end) == [night, night, day]
        assert shown(h, 'staff', start, end) == [night]
        assert shown(h, 'staff', start, end, '&include_colleagues=true') == [night, night, day]
    # Over: the day after shows neither the night nor its rota.
    after = h.get('coordinator', '/api/schedule/sessions?start=2026-10-09&end=2026-10-15')
    assert after['shifts'] == [] and [s['id'] for s in after['sources']] == [second]


def test_a_night_closed_in_the_old_rota_brings_nothing_back(h, at):
    w = h.shift(h.workspace('Rota A'), *NIGHT, people=[h.seed['people'][0]])['workspace']
    shift = h.detail(w)['shifts'][0]
    w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [shift['id']], 'action': 'cancel',
                                                  'reason': 'Synthetic closed night'}, revision=w['revision'])['workspace']
    first = h.publish(w)['publication_id']
    b = h.command('coordinator', 'workspace.create', {'name': 'Rota B', 'starts_on': '2026-10-08', 'ends_on': '2026-10-15',
                                                      'replaces_publication_id': first})['workspace']
    b = h.shift(b, '2026-10-09T13:00:00+02:00', '2026-10-09T17:00:00+02:00', people=[h.seed['people'][1]])['workspace']
    second = h.publish(b)['publication_id']
    body = h.get('coordinator', '/api/schedule/sessions?start=2026-10-08&end=2026-10-15')
    assert [r['publication_id'] for r in body['shifts']] == [second] and [s['id'] for s in body['sources']] == [second]


def test_a_reported_absence_stays_with_the_coordinator_until_the_night_ends(h, rotas, at):
    first, _, night = rotas
    h.command('staff', 'request.create', {'kind': 'absence_report', 'publication_id': first,
        'assignment_id': night['participants'][0]['id'], 'reason': 'Synthetic report', 'category': 'sick'})
    def reported():
        """Home stores its answer until something changes or the day turns, for every duty: the end is asked of the reader."""
        with transaction(h.app.state.engine) as db:
            actor = SimpleNamespace(department_id=h.seed['department_id'], permits=lambda *roles: 'coordinator' in roles)
            return absence_attention(db, actor) is not None

    for moment, running in (('2026-10-07T21:00:00+00:00', True), ('2026-10-07T22:30:00+00:00', True),
                            ('2026-10-08T05:59:00+00:00', True), ('2026-10-08T06:01:00+00:00', False)):
        at(moment)
        assert reported() is running, moment
        if running:
            assert 'absence_reported' in json.dumps(h.get('coordinator', '/api/home')), moment


def replace(h, publication, start, name, *shifts):
    w = h.command('coordinator', 'workspace.create', {'name': name, 'starts_on': start, 'ends_on': '2026-10-15',
                                                      'replaces_publication_id': publication})['workspace']
    for begin, end, person in shifts:
        w = h.shift(w, begin, end, people=[person])['workspace']
    return h.publish(w)['publication_id']


def test_a_rota_replaced_twice_shows_each_night_with_its_own_rota_and_once(h, at):
    own, colleague, _ = h.seed['people']
    a = h.publish(h.shift(h.workspace('Rota A'), *NIGHT, people=[own])['workspace'])['publication_id']
    b = replace(h, a, '2026-10-08', 'Rota B', ('2026-10-08T20:00:00+02:00', '2026-10-09T08:00:00+02:00', own),
                ('2026-10-10T08:00:00+02:00', '2026-10-10T12:00:00+02:00', own))
    # From the same morning a rota cannot be replaced again, only changed.
    again = h.command('coordinator', 'workspace.create', {'name': 'Same morning', 'starts_on': '2026-10-08', 'ends_on': '2026-10-15',
                                                          'replaces_publication_id': b}, status=409)
    assert again['error']['code'] == 'REPLACEMENT_SCOPE'
    c = replace(h, b, '2026-10-09', 'Rota C', ('2026-10-09T13:00:00+02:00', '2026-10-09T17:00:00+02:00', colleague))
    first, second, third = ('2026-10-07T18', a), ('2026-10-08T18', b), ('2026-10-09T11', c)
    for start, end, expected in (('2026-10-08', '2026-10-09', [first, second]), ('2026-10-09', '2026-10-10', [second, third]),
                                 ('2026-10-07', '2026-10-15', [first, second, third]), ('2026-10-10', '2026-10-15', [])):
        assert shown(h, 'coordinator', start, end) == expected
        assert shown(h, 'staff', start, end) == [row for row in expected if row != third]


def test_the_longest_allowed_duty_is_shown_on_every_day_it_runs(h, at):
    typ = h.configure('assignment_types', {'name': 'Longest duty', 'starts_on': '2020-01-01', 'definition': {
        'maximum_duration_minutes': MAX_DUTY_DURATION_MINUTES, 'requirements': [{'minimum': 1}]}})['record']['id']
    assert MAX_DUTY_DURATION_MINUTES == 36 * 60
    w = h.shift(h.workspace('Rota A'), '2026-10-07T23:59:00+02:00', '2026-10-09T11:59:00+02:00', people=[h.seed['people'][0]], typ=typ)['workspace']
    a = h.publish(w)['publication_id']
    b = replace(h, a, '2026-10-08', 'Rota B', ('2026-10-12T08:00:00+02:00', '2026-10-12T12:00:00+02:00', h.seed['people'][1]))
    for role in ('coordinator', 'staff'):
        assert shown(h, role, '2026-10-08', '2026-10-09') == shown(h, role, '2026-10-09', '2026-10-10') == [('2026-10-07T21', a)]
        assert shown(h, role, '2026-10-10', '2026-10-11') == []
    assert shown(h, 'coordinator', '2026-10-09', '2026-10-15') == [('2026-10-07T21', a), ('2026-10-12T06', b)]


def test_staff_who_see_their_own_duties_only_learn_nothing_of_a_colleagues_night(h, at):
    own, colleague, _ = h.seed['people']
    w = h.shift(h.workspace('Rota A'), *NIGHT, people=[colleague])['workspace']
    w = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[own])['workspace']  # staff is on rota A
    night, = (r for r in h.detail(w)['shifts'] if r['start'].startswith('2026-10-07'))
    a = h.publish(w)['publication_id']
    replace(h, a, '2026-10-08', 'Rota B', ('2026-10-12T08:00:00+02:00', '2026-10-12T12:00:00+02:00', own))
    name = next(p for p in h.get('admin', '/api/catalogues')['people'] if p['id'] == colleague)['display_name']
    path = '/api/schedule/sessions?start=2026-10-08&end=2026-10-15'
    body = h.get('staff', path)
    assert a not in {r['publication_id'] for r in body['shifts']} | {s['id'] for s in body['sources']}
    text = json.dumps(body)
    assert not [private for private in (night['id'], colleague, name) if private in text]
    # Where the department lets staff see each other's duties, the night is there as every other one.
    assert ('2026-10-07T18', a) in shown(h, 'staff', '2026-10-08', '2026-10-15', '&include_colleagues=true')


@pytest.mark.parametrize('role,extra', [('coordinator', ''), ('staff', ''), ('staff', '&include_colleagues=true')])
def test_day_summaries_say_the_same_of_the_night_before_and_after_the_replacement(h, at, role, extra):
    """The dots of Month and Year count a duty on its first day, inside one rota and across two: on the evening the night
    begins, and not on the morning it ends."""
    own, colleague, _ = h.seed['people']
    w = h.shift(h.workspace('Rota A'), *NIGHT, people=[own])['workspace']
    a = h.publish(h.shift(w, *NIGHT, people=[colleague], service=1)['workspace'])['publication_id']

    def days():
        return {span: h.get(role, '/api/schedule/days?start={}&end={}'.format(*span) + extra)['days'] for span in (
            ('2026-10-07', '2026-10-08'), ('2026-10-08', '2026-10-09'), ('2026-10-07', '2026-10-09'))}

    ordinary = days()
    evening, morning, both = ordinary.values()
    assert [(day, [(entry['source'], entry['sessions']) for entry in entries]) for day, entries in evening.items()] == [
        ('2026-10-07', [(a, 1 if (role, extra) == ('staff', '') else 2)])]
    assert morning == {} and both == evening
    replace(h, a, '2026-10-08', 'Rota B', ('2026-10-12T08:00:00+02:00', '2026-10-12T12:00:00+02:00', own))
    assert days() == ordinary


@pytest.mark.parametrize('role', ['coordinator', 'staff'])
def test_a_kept_page_is_refreshed_when_the_running_night_or_its_rota_changes(h, at, role):
    """The version mark follows what is shown. It stays while only the hour passes, also past the night's end: the day still
    shows the night that ran that morning. It changes when the rota is replaced, the night is closed, or a rota is replaced again."""
    own, colleague, _ = h.seed['people']
    a = h.publish(h.shift(h.workspace('Rota A'), *NIGHT, people=[own])['workspace'])['publication_id']
    path = '/api/schedule/sessions?start=2026-10-08&end=2026-10-10'
    marks = []

    def read(changed):
        response = h.client(role).get(path, headers={'if-none-match': marks[-1]} if marks else {})
        assert response.status_code == (200 if changed else 304), response.text
        if changed:
            assert response.headers['etag'] not in marks
            marks.append(response.headers['etag'])
            return [(row['start'][:13], row['publication_id'], row['cancelled']) for row in response.json()['shifts']]

    night = ('2026-10-07T18', a, False)
    assert read(True) == [night]
    b = replace(h, a, '2026-10-08', 'Rota B', ('2026-10-08T20:00:00+02:00', '2026-10-09T08:00:00+02:00', own),
                ('2026-10-12T08:00:00+02:00', '2026-10-12T12:00:00+02:00', own))
    second = ('2026-10-08T18', b, False)
    assert read(True) == [night, second]
    at('2026-10-08T05:59:00+00:00')
    h.clients.clear()  # thirteen hours later everyone has to sign in again
    assert read(True) == [night, second]  # the day has turned: its own mark
    read(False)
    at('2026-10-08T06:01:00+00:00')
    read(False)
    replace(h, b, '2026-10-09', 'Rota C', ('2026-10-09T13:00:00+02:00', '2026-10-09T17:00:00+02:00', own))
    assert read(True) == [night, second, ('2026-10-09T11', read_publication(h), False)]
    # The first night is closed afterwards, in a change to rota A: the page kept until then is refused as old.
    change = h.workspace('Change A', base=a)
    [row] = h.detail(change)['shifts']
    change = h.shift(change, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[colleague])['workspace']
    change = h.command('coordinator', 'shift.action', {'workspace_id': change['id'], 'shift_ids': [row['id']], 'action': 'cancel',
                                                       'reason': 'Synthetic closed night'}, revision=change['revision'])['workspace']
    h.publish(change)
    assert night not in read(True)


def read_publication(h):
    return max(h.get('coordinator', '/api/publications')['publications'], key=lambda row: row['sequence'])['id']


def test_everyone_sees_of_that_night_what_they_see_of_any_published_duty(h, at):
    """Rota B holds the same night a day later, for the same people. Whatever a reader gets of one, they get of the other."""
    from packages.contracts.schemas import ROLE_NAMES
    from .governance_support import identity
    own, colleague, _ = h.seed['people']
    readers = [role for role in ROLE_NAMES if role in h.seed['identities']]
    for name, roles in (('unlinked_staff', ['staff']), ('unlinked_auditor', ['auditor'])):
        identity(h, name, roles)
        readers.append(name)
    a = h.publish(h.shift(h.workspace('Rota A'), *NIGHT, people=[own, colleague])['workspace'])['publication_id']
    b = h.command('coordinator', 'workspace.create', {'name': 'Rota B', 'starts_on': '2026-10-08', 'ends_on': '2026-10-15',
                                                      'replaces_publication_id': a})['workspace']
    b = h.publish(h.shift(b, '2026-10-08T20:00:00+02:00', '2026-10-09T08:00:00+02:00', people=[own, colleague])['workspace'])['publication_id']

    def shape(value):
        """The answer without what must differ between two nights: ids and times."""
        if isinstance(value, dict):
            return {key: shape(item) for key, item in value.items() if key not in {
                'id', 'shift_id', 'publication_id', 'workspace_id', 'lineage_id', 'start', 'end', 'created_at', 'source_at', 'source_id'}}
        return [shape(item) for item in value] if isinstance(value, list) else value

    seen = {}
    for name in readers:
        for extra in ('', '&include_colleagues=true'):
            response = h.client(name).get('/api/schedule/sessions?start=2026-10-08&end=2026-10-10' + extra)
            if response.status_code != 200:
                seen[name, extra] = response.status_code
                continue
            rows = {row['publication_id']: shape(row) for row in response.json()['shifts']}
            assert rows.keys() in ({a, b}, set()), (name, extra)
            assert not rows or rows[a] == rows[b], (name, extra)
            seen[name, extra] = len(rows)
    assert seen['coordinator', ''] == seen['staff', ''] == seen['unlinked_auditor', ''] == 2
    assert seen['unlinked_staff', ''] == seen['unlinked_staff', '&include_colleagues=true'] == 0
