"""A duty that had begun when its rota was archived stays visible until it ends, is only shown, and whoever is on it hears
that once (issue 5049). It is 3 October, 09:00 in the department."""
from datetime import timedelta

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import MAX_DUTY_DURATION_MINUTES
from packages.domain.time import aware
from .clock_support import freeze_clock
from .governance_support import identity
from .test_archived_rota_counts import archive, day, published_in_parts, rota, rotas  # noqa: F401
from .test_archived_rota_withdrawn import deliver, inbox, publication_of, two_people
from .test_lane_r_read_speedups import _count_queries

TODAY = 'start=2026-10-03&end=2026-10-04'
RUNNING, TONIGHT = '10-03T06:00', '10-03T16:00'  # in UTC: 08:00 and 18:00 in the department
COUNTED = ("a planner's month", 'calendar feed', 'density', 'workplaces')
NAMED = ('own schedule', 'who is on, for a colleague', 'who is on, for a planner', 'own month', 'card', 'calendar')


def me(h):
    return h.get('staff', '/api/me')['person_id']


@pytest.fixture
def pages(rotas):  # noqa: F811
    """{page: the starts of the staff member's duties of the day it shows, or how many}."""
    h, person = rotas, me(rotas)
    feed = h.command('staff', 'calendar_feed.create', {})['path']

    def starts(rows):
        return sorted({aware(row['start']).isoformat()[5:16] for row in rows})

    def by_day(role, query):
        return [source for row in h.get(role, '/api/schedule/days?' + query)['days'].values() for source in row]

    def read(query=TODAY):
        sessions, timeline = '/api/schedule/sessions?' + query, f'/api/timeline?{query}&person_ids={person}'
        density, = h.get('coordinator', timeline + '&layers=duty_density')['people']
        places, = h.get('coordinator', timeline + '&bucket=day&layers=none&source=published')['people']
        return {
            'own schedule': starts(h.get('staff', sessions)['shifts']),
            'who is on, for a colleague': starts(h.get('staff', sessions + '&include_colleagues=true')['shifts']),
            'who is on, for a planner': starts(h.get('coordinator', sessions)['shifts']),
            'own month': starts(duty for source in by_day('staff', query) for duty in source['duties']),
            "a planner's month": sum(source['sessions'] for source in by_day('coordinator', query)),
            'card': starts(h.get('staff', f'/api/people/{person}/card')['today']),
            'calendar': starts(e for e in h.get('staff', '/api/calendar?' + query)['events'] if e['kind'] == 'duty'),
            'calendar feed': h.client('staff').get(feed).text.count('BEGIN:VEVENT'),
            'density': sum(cell['count'] for cell in density['duty_density']),
            'workplaces': sum(place['count'] for part in places['segments'] if part['kind'] == 'work' for place in part['clinics'])}
    return read


def shown(*starts):
    return {**dict.fromkeys(NAMED, sorted(starts)), **dict.fromkeys(COUNTED, len(starts))}


def later(h, monkeypatch, hour, on=3):
    """A minute past this hour, in the department; everybody signs in again."""
    freeze_clock(monkeypatch, aware(f'2026-10-{on:02}T{hour:02}:01:00+02:00'))
    h.clients.clear()


def test_a_running_duty_stays_on_every_page_until_it_ends_and_a_later_one_is_gone_at_once(rotas, pages, monkeypatch):  # noqa: F811
    h = rotas
    w = h.publish(rota(h, 'October rota', '10-01', '10-10', (3, '08:00', '10:00'), (3, '18:00', '23:00')))['workspace']
    assert pages() == shown(RUNNING, TONIGHT)
    archive(h, w)
    assert pages() == shown(RUNNING)
    source, = h.get('coordinator', '/api/schedule/sessions?' + TODAY)['sources']
    assert source['in_force_until'] == source['starts_on']  # it is shown, and its rota has no day
    assert h.get('coordinator', '/api/schedule/sessions?start=2026-10-04&end=2026-10-11')['sources'] == []
    later(h, monkeypatch, 10)
    assert pages() == shown()


def test_a_duty_that_was_over_before_the_archive_is_gone_with_its_rota(rotas, pages):  # noqa: F811
    h = rotas
    archive(h, h.publish(rota(h, 'October rota', '10-01', '10-10', (3, '06:00', '08:30')))['workspace'])
    assert pages() == shown()


def test_a_night_stays_until_it_ends_on_the_next_day(rotas, pages, monkeypatch):  # noqa: F811
    h = rotas
    w = h.shift(h.workspace('October rota', '2026-10-01', '2026-10-04'), '2026-10-03T20:00:00+02:00', '2026-10-04T08:00:00+02:00')['workspace']
    w = h.publish(w)['workspace']
    later(h, monkeypatch, 21)
    archive(h, w)
    assert pages() == shown('10-03T18:00')
    later(h, monkeypatch, 7, on=4)
    tomorrow = '/api/schedule/sessions?start=2026-10-04&end=2026-10-05'
    assert len(h.get('staff', tomorrow)['shifts']) == len(h.get('coordinator', tomorrow)['shifts']) == 1
    later(h, monkeypatch, 8, on=4)
    assert pages() == shown() and h.get('staff', tomorrow)['shifts'] == []


@pytest.mark.parametrize('start, end', [('2026-10-17T08:59:00+01:00', '2026-10-18T20:59:00+01:00'),
                                        ('2026-10-24T08:59:00+01:00', '2026-10-25T20:59:00+00:00')],
                         ids=['36 hours', '37 hours, the clocks go back'])
def test_the_longest_duty_begun_just_before_the_archive_stays_until_its_end(rotas, monkeypatch, start, end):  # noqa: F811
    h, person = rotas, me(rotas)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = 'Europe/London'
    typ = h.configure('assignment_types', {'name': 'Longest duty', 'starts_on': '2020-01-01', 'definition': {
        'maximum_duration_minutes': MAX_DUTY_DURATION_MINUTES, 'requirements': [{'minimum': 0}]}})['record']['id']
    w = h.publish(h.shift(h.workspace('October rota', '2026-10-12', '2026-10-26'), start, end, typ=typ)['workspace'])['workspace']
    begun, over, minute = aware(start), aware(end), timedelta(minutes=1)

    def at(moment):
        freeze_clock(monkeypatch, moment)
        h.clients.clear()

    def seen():
        day = over.date()
        rows = h.get('staff', f'/api/schedule/sessions?start={day}&end={day + timedelta(days=1)}')['shifts']
        return len(rows), len(h.get('staff', f'/api/people/{person}/card')['today'])

    at(begun + minute)
    archive(h, w)
    at(over - minute)
    assert seen() == (1, 1)
    at(over + minute)
    assert seen() == (0, 0)


@pytest.mark.parametrize('when', ['with the archive', 'afterwards'])
def test_a_running_duty_of_a_rota_that_was_not_worked_is_gone_at_once_and_nobody_hears_of_it(rotas, pages, when):  # noqa: F811
    h = rotas
    w = h.publish(rota(h, 'October rota', '10-01', '10-10', (3, '08:00', '10:00')))['workspace']
    deliver(h)
    known = len(inbox(h))
    w = h.command('coordinator', 'workspace.archive', {'reason': 'A test', 'worked': when != 'with the archive'}, w['id'], w['revision'])['workspace']
    if when == 'afterwards':
        h.command('coordinator', 'workspace.worked', {'worked': False, 'reason': 'It was a test'}, w['id'], w['revision'])
    deliver(h)
    assert pages() == shown() and len(inbox(h)) == known


@pytest.mark.parametrize('way', ['restored', 'corrected', 'another rota from tomorrow'])
def test_the_duty_is_shown_once_when_its_rota_comes_back_or_another_takes_its_days(rotas, pages, way):  # noqa: F811
    h = rotas
    w = h.publish(rota(h, 'October rota', '10-01', '10-10', (3, '08:00', '10:00')))['workspace']
    publication = publication_of(h, w)
    w = archive(h, w)
    if way == 'restored':
        h.lifecycle(w, 'restore')
    elif way == 'corrected':
        draft = h.command('coordinator', 'workspace.create', {'name': 'Corrected rota', 'starts_on': '2026-10-01', 'ends_on': '2026-10-10',
                          'replaces_publication_id': publication})['workspace']
        h.publish(h.detail(draft)['workspace'])
    else:
        h.publish(rota(h, 'Next rota', '10-04', '10-10', (5, '08:00', '10:00')))
    archived = way == 'another rota from tomorrow'
    row, = h.get('staff', '/api/schedule/sessions?' + TODAY)['shifts']
    assert row.get('rota_archived', False) == archived
    assert pages() == {**shown(RUNNING), 'calendar feed': 1 + archived}  # the feed has the 5th too


def test_the_running_duty_is_only_shown(rotas):  # noqa: F811
    """No change, no swap and no absence report: the page is told so, and the server refuses them."""
    h = rotas
    w = h.publish(rota(h, 'October rota', '10-01', '10-10', (3, '08:00', '10:00')))['workspace']
    publication, other = publication_of(h, w), next(p for p in h.seed['people'] if p != me(h))
    archive(h, w)
    for role in ('staff', 'coordinator'):
        duty, = h.get(role, '/api/schedule/sessions?' + TODAY)['shifts']
        assert duty['rota_archived'] is True
        h.get(role, f'/api/publications/{publication}/coverage')  # the page's staffing check of every rota it shows
    event, = (e for e in h.get('staff', '/api/calendar?' + TODAY)['events'] if e['kind'] == 'duty')
    assert event['rota_archived'] is True
    seat = duty['participants'][0]['id']
    h.command('coordinator', 'publication.change', {'kind': 'replace', 'shift_id': duty['id'], 'assignment_id': seat, 'person_id': other,
              'reason': 'Change of plan'}, target=publication, status=(404, 409))
    h.command('staff', 'request.create', {'kind': 'absence_report', 'publication_id': publication, 'assignment_id': seat, 'reason': 'sick', 'category': 'sick'}, status=409)
    h.command('staff', 'swap.offer', {'publication_id': publication, 'assignment_id': seat, 'kind': 'give', 'reason': 'Please take it',
              'recipient_person_id': other, 'expires_at': '2026-10-03T09:30:00+02:00'}, status=(404, 409))


def test_an_absence_reported_before_the_archive_asks_nobody_for_cover_any_more(rotas):  # noqa: F811
    h = rotas
    w = h.publish(rota(h, 'October rota', '10-01', '10-10', (3, '08:00', '10:00')))['workspace']
    duty, = h.detail(w)['shifts']
    h.command('staff', 'request.create', {'kind': 'absence_report', 'publication_id': publication_of(h, w), 'assignment_id': duty['participants'][0]['id'],
              'reason': 'sick', 'category': 'sick'})

    def asked():
        return 'absence_reported' in h.client('coordinator').get('/api/home').text
    assert asked()
    archive(h, w)
    assert not asked()


def test_only_whoever_is_on_duty_now_is_shown_in_a_duty_taken_in_turns(rotas):  # noqa: F811
    h = rotas
    a = me(h)
    b = next(p for p in h.seed['people'] if p != a)
    start, noon, end = (f'2026-10-03T{hour}:00:00+02:00' for hour in ('08', '14', '20'))
    w = h.command('coordinator', 'workspace.create', {'name': 'October rota', 'starts_on': '2026-10-03', 'ends_on': '2026-10-10'})['workspace']
    w = published_in_parts(h, h.shift(w, start, end, people=[b, a])['workspace'], noon, b, a)
    archive(h, w)
    assert h.get('staff', '/api/schedule/sessions?' + TODAY)['shifts'] == []  # A's part had not begun: it is withdrawn
    duty, = h.get('coordinator', '/api/schedule/sessions?' + TODAY)['shifts']
    assert [p['person_id'] for p in duty['participants']] == [b]


def test_whoever_is_on_duty_hears_once_that_it_goes_on(rotas):  # noqa: F811
    h = rotas
    w = h.publish(rota(h, 'October rota', '10-01', '10-10', (3, '08:00', '10:00')))['workspace']
    deliver(h)
    known = len(inbox(h))
    for _ in range(2):  # archived, back and archived again: the duty went on all the time
        archived = archive(h, w)
        deliver(h)
        deliver(h)
        w = h.lifecycle(archived, 'restore')['workspace']
        deliver(h)
    assert len(inbox(h)) == known + 1
    title, message = inbox(h)[0]
    assert title == 'Your duty in October rota goes on'
    assert '03 Oct 2026 08:00–10:00' in message and message.endswith('The rota was archived. This duty stays yours, and in Schedule, until it ends.')


def test_whoever_is_on_duty_and_loses_a_later_one_hears_both_in_one_message(rotas):  # noqa: F811
    h = rotas
    _, _, w = two_people(h)
    deliver(h)
    known = {role: len(inbox(h, role)) for role in ('staff', 'staff_b')}
    archive(h, w)
    deliver(h)
    assert {role: len(inbox(h, role)) - n for role, n in known.items()} == {'staff': 1, 'staff_b': 1}
    title, message = inbox(h)[0]
    assert title == 'Your duties in October rota changed'
    was, on = message.split('Goes on until it ends: ')
    assert '05 Oct' in was and 'Now: No duty' in was and '03 Oct' in on
    assert 'Goes on' not in inbox(h, 'staff_b')[0][1]


def test_a_duty_that_ended_before_the_message_went_out_is_no_news(rotas, monkeypatch):  # noqa: F811
    h = rotas
    w = h.publish(rota(h, 'October rota', '10-01', '10-10', (3, '08:00', '10:00')))['workspace']
    deliver(h)
    known = len(inbox(h))
    archive(h, w)
    later(h, monkeypatch, 10)
    deliver(h)
    assert len(inbox(h)) == known


def test_an_archived_rota_costs_a_read_nothing_once_no_duty_of_it_can_still_run(rotas, monkeypatch):  # noqa: F811
    """The question whether one still runs goes along in a statement that is sent anyway, and reads no duties for it."""
    h, person = rotas, me(rotas)
    w = h.publish(rota(h, 'October rota', '10-01', '10-10', (3, '08:00', '10:00')))['workspace']
    archive(h, w)
    month, card = '/api/schedule/sessions?start=2026-10-01&end=2026-11-01', f'/api/people/{person}/card'

    def reads_duties(path):
        client = h.client('staff')
        tag = client.get(path).headers['etag']
        again, statements = _count_queries(h.app.state.engine, lambda: client.get(path, headers={'If-None-Match': tag}))
        assert again.status_code == 304
        return any('FROM shifts' in sql or 'JOIN shifts' in sql or ', shifts' in sql for sql in statements)

    assert reads_duties(month) and reads_duties(card)  # one runs: they have to be read, and would be seen here
    later(h, monkeypatch, 10, on=8)
    assert not reads_duties(month) and not reads_duties(card)


def test_the_calendar_feed_has_the_running_duty_also_where_the_department_names_dates(rotas):  # noqa: F811
    """None of the archived rota's days is in force: it brings the duty, and no date set."""
    h = rotas
    h.configure('date_sets', {'name': 'Public holidays', 'entries': [
        {'name': 'Today', 'first_day': '2026-10-03', 'last_day': '2026-10-03'}, {'name': 'Later', 'first_day': '2026-10-05', 'last_day': '2026-10-05'}]})
    feed = h.command('staff', 'calendar_feed.create', {})['path']
    w = h.publish(rota(h, 'October rota', '10-01', '10-10', (3, '08:00', '10:00'), (5, '08:00', '10:00')))['workspace']
    assert h.client('staff').get(feed).text.count('BEGIN:VEVENT') == 4
    archive(h, w)
    after = h.client('staff').get(feed)
    assert after.status_code == 200, after.text
    assert after.text.count('BEGIN:VEVENT') == 1 and 'DTSTART:20261003T060000Z' in after.text


@pytest.mark.parametrize('kind', ['publication.change', 'publication.changes.prepare', 'publication.changes.submit',
                                  'publication.changes.withdraw', 'publication.change.undo'])
def test_changes_started_before_the_archive_go_no_further(rotas, kind):  # noqa: F811
    h = rotas
    other = next(p for p in h.seed['people'] if p != me(h))
    w = h.publish(rota(h, 'October rota', '10-01', '10-10', (3, '08:00', '10:00'), (5, '08:00', '10:00')))['workspace']
    publication, (duty, _) = publication_of(h, w), sorted(h.detail(w)['shifts'], key=lambda shift: shift['start'])
    change = {'kind': 'replace', 'shift_id': duty['id'], 'assignment_id': duty['participants'][0]['id'], 'person_id': other, 'reason': 'Change of plan'}
    draft = h.command('coordinator', 'publication.changes.prepare', {'reason': 'Look'}, target=publication)['workspace']
    archive(h, w)
    refused = h.command('coordinator', kind, change if kind == 'publication.change' else {'reason': 'Go on'}, target=publication,
                        revision=draft['revision'], status=409)['error']
    assert refused['code'] == 'WORKFLOW_STATE' and 'archived' in refused['message']


def test_an_open_page_changes_when_one_turn_ends_and_the_duty_goes_on(rotas, monkeypatch):  # noqa: F811
    h = rotas
    a = me(h)
    b, c = [p for p in h.seed['people'] if p != a][:2]
    w = h.command('coordinator', 'workspace.create', {'name': 'October rota', 'starts_on': '2026-10-03', 'ends_on': '2026-10-10'})['workspace']
    w = h.shift(w, '2026-10-03T08:00:00+02:00', '2026-10-03T14:00:00+02:00', people=[a, b, c])['workspace']
    archive(h, published_in_parts(h, w, '2026-10-03T10:00:00+02:00', a, c))  # A until ten, B all the time
    pages = ['/api/schedule/sessions?' + TODAY, '/api/schedule/days?' + TODAY, f'/api/people/{b}/card']
    before = [h.client('coordinator').get(page) for page in pages]
    assert {p['person_id'] for p in before[0].json()['shifts'][0]['participants']} == {a, b}
    assert {p['person_id'] for p in before[2].json()['today'][0]['team']} == {a, b}
    assert h.client('coordinator').get(pages[2]).content == before[2].content
    later(h, monkeypatch, 10)
    after = [h.client('coordinator').get(page, headers={'If-None-Match': was.headers['etag']}) for page, was in zip(pages, before)]
    assert [answer.status_code for answer in after] == [200, 200, 200]
    assert [p['person_id'] for p in after[0].json()['shifts'][0]['participants']] == [b]
    assert [p['person_id'] for p in after[2].json()['today'][0]['team']] == [b]
    later(h, monkeypatch, 14)
    ended = h.client('coordinator').get(pages[2], headers={'If-None-Match': after[2].headers['etag']})
    assert ended.status_code == 200 and ended.json()['today'] == []


def test_calendar_etag_changes_when_a_paired_running_assignment_ends(
        rotas, monkeypatch):  # noqa: F811
    h = rotas
    a = me(h)
    b, c = [p for p in h.seed['people'] if p != a][:2]
    w = h.command('coordinator', 'workspace.create', {
        'name': 'October rota', 'starts_on': '2026-10-03', 'ends_on': '2026-10-10',
    })['workspace']
    w = h.shift(w, '2026-10-03T08:00:00+02:00', '2026-10-03T14:00:00+02:00',
                people=[a, b, c])['workspace']
    archive(h, published_in_parts(h, w, '2026-10-03T10:00:00+02:00', a, c))
    client = h.client('coordinator')
    params = {'start': '2026-10-03', 'end': '2026-10-04'}
    first = client.get('/api/calendar', params=params)
    assert first.status_code == 200
    [session] = first.json()['sessions']
    assert session['assigned_people'] == 2

    later(h, monkeypatch, 10)
    changed = client.get(
        '/api/calendar', params=params, headers={'If-None-Match': first.headers['etag']})
    assert (
        changed.status_code == 200 and changed.headers['etag'] != first.headers['etag'])
    [session] = changed.json()['sessions']
    assert session['assigned_people'] == 1


def goes_on(h, role='staff'):
    """The duties of which this person heard that they go on, the newest message first."""
    return [text.split('Goes on until it ends: ')[-1] for title, text in inbox(h, role) if title.endswith('goes on') or 'Goes on until' in text]


def test_another_duty_at_a_second_archive_is_said_too(rotas, monkeypatch):  # noqa: F811
    h = rotas
    w = h.publish(rota(h, 'October rota', '10-01', '10-10', (3, '08:00', '10:00'), (5, '08:00', '10:00')))['workspace']
    deliver(h)
    archived = archive(h, w)
    deliver(h)
    assert ['03 Oct' in text for text in goes_on(h)] == [True]
    w = h.lifecycle(archived, 'restore')['workspace']
    deliver(h)
    later(h, monkeypatch, 9, on=5)
    archive(h, w)
    deliver(h)
    assert ['05 Oct' in text for text in goes_on(h)] == [True, False]


def amended(h, w, *duty, person):
    """The published rota with one more duty, published as its next version."""
    change = h.command('coordinator', 'workspace.create', {'name': 'October rota', 'starts_on': w['starts_on'], 'ends_on': w['ends_on'],
                       'base_publication_id': publication_of(h, w)})['workspace']
    return h.publish(h.shift(change, *day(*duty), people=[person])['workspace'])['workspace']


def test_the_same_duty_in_a_newer_version_is_not_said_again(rotas):  # noqa: F811
    h = rotas
    _, b, w = two_people(h)
    deliver(h)
    archived = archive(h, w)
    deliver(h)
    w = h.lifecycle(archived, 'restore')['workspace']
    deliver(h)
    assert len(goes_on(h)) == 1
    w = amended(h, w, 7, '08:00', '12:00', person=b)
    deliver(h)
    archive(h, w)
    deliver(h)
    assert len(goes_on(h)) == 1


def test_a_duty_nobody_told_them_of_does_not_go_on(rotas):  # noqa: F811
    """It came with a version whose notice was never sent: of that version nobody hears once its rota is archived."""
    h = rotas
    a = me(h)
    w = h.publish(rota(h, 'October rota', '10-01', '10-10', (6, '08:00', '12:00')))['workspace']
    deliver(h)
    archive(h, amended(h, w, 3, '08:30', '12:00', person=a))
    deliver(h)
    title, message = inbox(h)[0]
    assert goes_on(h) == [] and '06 Oct' in message and '03 Oct' not in message


def test_whoever_takes_over_a_night_after_the_last_midnight_of_its_rota_hears_it_too(rotas, monkeypatch):  # noqa: F811
    """A duty belongs to the rota of the day it begins, also for the person whose turn begins on the next day."""
    h = rotas
    a = me(h)
    b = next(p for p in h.seed['people'] if p != a)
    identity(h, 'staff_b', ['staff'], person=b)
    w = h.command('coordinator', 'workspace.create', {'name': 'October rota', 'starts_on': '2026-10-01', 'ends_on': '2026-10-04'})['workspace']
    w = h.shift(w, '2026-10-03T20:00:00+02:00', '2026-10-04T08:00:00+02:00', people=[a, b])['workspace']
    w = published_in_parts(h, w, '2026-10-04T02:00:00+02:00', a, b)
    deliver(h)
    later(h, monkeypatch, 3, on=4)
    archive(h, w)
    deliver(h)
    assert goes_on(h) == [] and ['04 Oct 2026 02:00–08:00' in text for text in goes_on(h, 'staff_b')] == [True]


def test_a_duty_that_begins_with_the_archive_is_withdrawn_and_nobody_is_on_it(rotas, monkeypatch):  # noqa: F811
    h = rotas
    freeze_clock(monkeypatch, aware('2026-10-03T09:00:00+02:00'))
    w = h.publish(rota(h, 'October rota', '10-01', '10-10', (3, '09:00', '12:00')))['workspace']
    effect = h.get('coordinator', f"/api/workspaces/{w['id']}/archive-effect")
    assert (effect['worked'], effect['coming'], effect['on_duty']) == (0, 1, 0)


def test_a_draft_in_place_of_the_archived_rota_shows_the_running_duty_once(rotas):  # noqa: F811
    h = rotas
    archived = archive(h, h.publish(rota(h, 'October rota', '10-03', '10-10', (3, '08:00', '10:00')))['workspace'])
    draft = h.command('coordinator', 'workspace.create', {'name': 'Corrected', 'starts_on': '2026-10-03', 'ends_on': '2026-10-10',
                      'replaces_publication_id': publication_of(h, archived)})['workspace']  # it starts with the sessions of the archived one
    duties = [e for e in h.get('coordinator', f"/api/calendar?{TODAY}&workspace_id={draft['id']}")['events'] if e['kind'] == 'duty']
    assert [e['source_id'] for e in duties] == [draft['id']]


@pytest.mark.parametrize(('change', 'zone', 'start', 'expected'), [
    ('added', 'America/Los_Angeles', '2026-10-05T00:30:00Z', '2026-10-04'),
    ('removed', 'Asia/Tokyo', '2026-10-04T23:30:00Z', '2026-10-05'),
    ('goes_on', 'Europe/Berlin', '2026-10-03T08:00:00+02:00', '2026-10-03'),
])
def test_alert_date_localises_person_change_duties(change, zone, start, expected):
    from types import SimpleNamespace
    from apps.api import models as m
    from apps.api.services.pwa import _alert_date
    duty = {'start': start}
    event = SimpleNamespace(department_id='department', kind='publication',
        payload={'person_changes': {'p': {'removed': [], 'added': [], 'goes_on': [], change: [duty]}}})
    def get(model, key):
        if model is m.Department:
            return SimpleNamespace(organisation_id='organisation')
        if model is m.Organisation:
            return SimpleNamespace(timezone=zone)
        raise AssertionError(model)
    db = SimpleNamespace(get=get)
    assert _alert_date(db, event, SimpleNamespace(person_id='p'), None) == expected


def test_alert_date_requires_organisation_scope_for_person_changes():
    from types import SimpleNamespace
    from apps.api.services.pwa import _alert_date
    event = SimpleNamespace(department_id='department', kind='publication',
        payload={'person_changes': {'p': {'added': [{'start': '2026-10-05T00:30:00Z'}]}}})
    assert _alert_date(None, event, SimpleNamespace(person_id='p'), None) is None
