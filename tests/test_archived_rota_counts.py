"""An archived published rota goes on counting as far as it was worked (issue 4840): its duties up to and including the
day it was archived count for rest, hours, limits and fairness of later rotas. Its later days are withdrawn and count
nowhere, as does a rota archived before its first day (issue 2146). The tests' today is Saturday 3 October, 09:00."""
import copy
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, select
from sqlalchemy.event import listen, remove
from sqlalchemy.orm import object_session

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.fairness import rebuild
from packages.domain.time import aware
from .test_planning_groups_drafts import group, settings


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def rotas(request):
    return request.getfixturevalue(request.param)


def day(value, start, end):
    """A duty on this October day (or `09-30`), from and to a time; '24:00' ends at the next midnight."""
    first = value if '-' in str(value) else f'10-{value:02}'
    stop = first if end != '24:00' else (datetime.fromisoformat('2026-' + first).toordinal() + 1)
    stop = datetime.fromordinal(stop).strftime('%m-%d') if isinstance(stop, int) else stop
    return f'2026-{first}T{start}:00+02:00', f"2026-{stop}T{'00:00' if end == '24:00' else end}:00+02:00"


def rota(h, name, start, end, *duties):
    w = h.workspace(name, '2026-' + start, '2026-' + end)
    for duty in duties:
        w = h.shift(w, *day(*duty))['workspace']
    return w


def archive(h, w):
    return h.lifecycle(h.detail(w)['workspace'], 'archive')['workspace']


def archived_at(h, w, value):
    """As archived at another moment, before this release for one."""
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, w['id']).archived_at = aware(value)
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1


def check(h, w):
    w = h.detail(w)['workspace']
    return h.command('coordinator', 'workspace.validate', {'reason': 'Check again'}, w['id'], w['revision'])['validation']


def short_rests(h, w):
    return [f['detail']['actual_hours'] for f in check(h, w)['findings'] if f['code'] == 'MIN_REST' and f['severity'] == 'error']


@pytest.fixture
def rest(rotas):
    rotas.policy({'kind': 'min_rest', 'hours': 11})
    return rotas


def test_the_last_night_of_a_finished_rota_still_blocks_a_new_duty_after_it_was_archived(rest):
    h = rest
    over = rota(h, 'September rota', '09-26', '10-03', (2, '18:00', '24:00'))
    over = h.publish(over)['workspace']
    draft = rota(h, 'Next rota', '10-03', '10-10', (3, '06:00', '10:00'))
    assert short_rests(h, draft) == [6.0]
    archived = archive(h, over)
    assert short_rests(h, draft) == [6.0]
    # A finding on the new duty: it blocks as always.
    assert h.lifecycle(h.detail(draft)['workspace'], 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    h.lifecycle(archived, 'restore')
    assert short_rests(h, draft) == [6.0]


def test_a_night_that_begins_on_the_day_of_the_archive_counts_whole_and_later_days_are_withdrawn(rest):
    h = rest
    running = h.publish(rota(h, 'Running rota', '09-28', '10-07', (3, '18:00', '24:00'), (5, '18:00', '24:00')))['workspace']
    archive(h, running)
    assert short_rests(h, rota(h, 'After the worked night', '10-04', '10-11', (4, '06:00', '10:00'))) == [6.0]
    assert short_rests(h, rota(h, 'After the withdrawn night', '10-06', '10-13', (6, '06:00', '10:00'))) == []


@pytest.mark.parametrize('moment, counts', [('2026-10-02T21:59:00+00:00', False), ('2026-10-02T22:01:00+00:00', True)])
def test_the_day_of_the_archive_is_the_departments_day(rest, moment, counts):
    """The department is two hours ahead: 22:01 UTC on 2 October is already 3 October there."""
    h = rest
    running = h.publish(rota(h, 'Running rota', '09-28', '10-05', (3, '18:00', '24:00')))['workspace']
    archive(h, running)
    archived_at(h, running, moment)
    assert short_rests(h, rota(h, 'Next rota', '10-04', '10-11', (4, '06:00', '10:00'))) == ([6.0] if counts else [])


@pytest.mark.parametrize('zone, last_minute, midnight', [
    ('Pacific/Auckland', '2026-10-13T10:59:00+00:00', '2026-10-13T11:00:00+00:00'),
    ('America/Los_Angeles', '2026-10-14T06:59:00+00:00', '2026-10-14T07:00:00+00:00'),
    # The clocks go back on 25 October: that day begins at 22:00 UTC, the next one at 23:00.
    ('Europe/Berlin', '2026-10-25T22:59:00+00:00', '2026-10-25T23:00:00+00:00')])
def test_at_midnight_another_day_counts_in_the_departments_own_time_zone(rotas, zone, last_minute, midnight):
    h = rotas
    first = aware(last_minute).astimezone(ZoneInfo(zone)).date()
    w = h.workspace('Long rota', '2026-10-04', '2026-11-02')
    for d in (first, first + timedelta(days=1)):  # at noon of the department's day
        noon = datetime.combine(d, time(12), ZoneInfo(zone)).astimezone(ZoneInfo('Etc/GMT-2'))
        w = h.shift(w, noon.isoformat(), (noon + timedelta(hours=1)).isoformat())['workspace']
    long = h.publish(w)['workspace']
    archive(h, long)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = zone
    later = h.workspace('Later rota', '2026-11-02', '2026-11-09')

    def read():
        return sorted(aware(s['start']).astimezone(ZoneInfo(zone)).date() for s in h.snapshot(later)['shifts'])
    archived_at(h, long, last_minute)
    assert read() == [first]
    archived_at(h, long, midnight)
    assert read() == [first, first + timedelta(days=1)]


@pytest.mark.parametrize('worked, counts', [(3, True), (4, False)])
def test_the_day_of_the_archive_counts_and_the_day_after_does_not(rest, worked, counts):
    h = rest
    running = h.publish(rota(h, 'Running rota', '09-28', '10-07', (worked, '18:00', '24:00')))['workspace']
    archive(h, running)
    following = worked + 1
    draft = rota(h, 'Next rota', f'10-{following:02}', '10-14', (following, '06:00', '10:00'))
    assert short_rests(h, draft) == ([6.0] if counts else [])


def test_a_designated_rota_counts_the_same_way_beside_the_next_designated_one(rest):
    h = rest
    settings(h, coordinator_identity_ids=[h.seed['identities']['coordinator']])
    group(h, people=h.seed['people'][:2])

    def designated(*args):
        w = rota(h, *args)
        return h.lifecycle(w, 'designate')['workspace']
    over = h.publish(designated('September rota', '09-26', '10-03', (2, '18:00', '24:00')))['workspace']
    archive(h, over)
    draft = designated('Next rota', '10-03', '10-10', (3, '06:00', '10:00'))
    assert short_rests(h, draft) == [6.0]
    assert h.lifecycle(h.detail(draft)['workspace'], 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_a_rota_archived_before_its_first_day_counts_nowhere(rest):
    h = rest
    trial = h.publish(rota(h, 'Test rota', '10-04', '10-11', (10, '18:00', '24:00')))['workspace']
    archive(h, trial)
    assert short_rests(h, rota(h, 'Next rota', '10-11', '10-18', (11, '06:00', '10:00'))) == []


def test_a_finding_on_past_duties_is_shown_and_blocks_no_later_rota(rest):
    """Before this release an archived rota counted nowhere, so a rota with a short rest after it could be published."""
    h = rest
    over = h.publish(rota(h, 'September rota', '09-24', '10-01', ('09-30', '18:00', '24:00')))['workspace']
    archive(h, over)
    archived_at(h, over, '2026-09-20T10:00:00+00:00')
    later = h.publish(rota(h, 'October rota', '10-01', '10-04', (1, '06:00', '10:00')))
    archived_at(h, over, '2026-10-01T10:00:00+00:00')
    live = h.get('coordinator', f"/api/publications/{later['publication_id']}/coverage")
    assert [f['code'] for f in live['evaluation']['findings'] if f['severity'] == 'error'] == ['MIN_REST']
    assert live['issued']['valid'] is True  # what was issued is not rewritten
    # The next rota has no finding of its own.
    following = rota(h, 'Following rota', '10-04', '10-11', (5, '08:00', '12:00'))
    assert short_rests(h, following) == []
    assert h.publish(following)['publication_id']


def test_worked_days_count_for_limits_and_hours(rotas):
    h = rotas
    person = h.seed['people'][0]
    h.policy({'kind': 'max_duties', 'maximum': 2, 'window': 'rolling', 'window_days': 7}, {'person_id': person})
    running = h.publish(rota(h, 'Running rota', '09-28', '10-05', (1, '08:00', '12:00'), (4, '08:00', '12:00')))['workspace']

    def month():
        periods = {p['key']: p for p in h.get('coordinator', f'/api/people/{person}/workload')['periods']}
        return periods['this_month']['totals']
    both = month()
    archive(h, running)
    one = month()
    assert both['duties'] == 2 and one['duties'] == 1  # 1 October was worked, 4 October is withdrawn
    draft = rota(h, 'Next rota', '10-05', '10-12', (5, '08:00', '12:00'), (6, '08:00', '12:00'))
    assert 'MAX_DUTIES' in {f['code'] for f in check(h, draft)['findings'] if f['severity'] == 'error'}


@pytest.mark.parametrize('from_ledger', [False, True])
def test_worked_days_count_for_fairness_and_withdrawn_ones_do_not(rotas, from_ledger):
    from apps.api.services.fairness import history
    from packages.domain.fairness import balance_goals
    h = rotas
    person = h.seed['people'][0]
    goal = h.policy({'kind': 'balance_goal', 'metric': 'duties', 'period': 'month'}, scope={'person_id': person}, severity='advisory')
    running = h.publish(rota(h, 'Running rota', '09-28', '10-05', (1, '08:00', '12:00'), (3, '18:00', '24:00'), (4, '08:00', '12:00')))['workspace']
    draft = h.workspace('Next rota', '2026-10-05', '2026-10-12')

    def earlier():
        data = h.snapshot(draft)
        if not from_ledger:
            return data['fairness_history'][goal['id']]['people'].get(person, {}).get('value', 0)
        data = {**data, 'fairness_semantics': 1,
                'people': {pid: {k: v for k, v in row.items() if k != 'active'} for pid, row in data['people'].items()}}
        with transaction(h.app.state.engine) as db:
            result = history(db, data, balance_goals(data))
        people = next((row['people'] for key, row in result.items() if key.split(':')[0] == goal['id']), {})
        return people.get(person, {}).get('value', 0)
    assert earlier() == 3
    archived = archive(h, running)
    assert earlier() == 2
    h.lifecycle(archived, 'restore')
    assert earlier() == 3


def test_people_see_an_archived_rota_no_more_than_before(rotas):
    """What this change leaves alone: the lists, the schedule and the calendar of an archived rota."""
    h = rotas
    over = h.publish(rota(h, 'September rota', '09-26', '10-03', (2, '18:00', '24:00')))['workspace']
    window = '/api/schedule/sessions?start=2026-09-26&end=2026-10-03'
    assert len(h.get('staff', window)['shifts']) == len(h.get('coordinator', window)['shifts']) == 1
    archive(h, over)
    assert h.get('staff', window)['shifts'] == h.get('coordinator', window)['shifts'] == []


def test_a_check_stored_before_the_update_is_out_of_date_and_says_the_short_rest_when_made_again(rest, monkeypatch):
    """Until this release an archived rota counted nowhere, so a stored check beside one can lack its last night."""
    from apps.api.services import schedule
    from packages.domain import generation, solver_rules
    from .test_blank_strength_stored import numbered
    h = rest
    archive(h, h.publish(rota(h, 'September rota', '09-26', '10-03', (2, '18:00', '24:00')))['workspace'])
    with numbered(monkeypatch, 'manual-core-earlier', solver_rules.COMPILER_VERSION, generation.ALGORITHM_VERSION) as before:
        before.setattr(schedule, 'counted_publications', schedule.current_publications)
        draft = rota(h, 'Next rota', '10-03', '10-10', (3, '06:00', '10:00'))
        assert short_rests(h, draft) == []
        assert h.detail(draft)['workspace']['validation_current'] is True
    assert h.detail(draft)['workspace']['validation_current'] is False
    assert short_rests(h, draft) == [6.0]
    assert h.lifecycle(h.detail(draft)['workspace'], 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_the_rest_noted_beside_a_duty_counts_worked_duties_and_no_withdrawn_one(rotas):
    from packages.domain.time import aware
    h = rotas
    # Yesterday's night was worked; the one before the next rota's first morning is withdrawn.
    old = h.publish(rota(h, 'Archived rota', '10-01', '10-09', (2, '18:00', '24:00'), (8, '18:00', '24:00')))['workspace']
    old = archive(h, old)
    h.publish(rota(h, 'Next rota', '10-09', '10-16', (9, '06:00', '10:00')))

    def noted():
        [event] = [e for e in h.get('staff', '/api/calendar?start=2026-10-04&end=2026-10-16')['events'] if e['kind'] == 'duty']
        assert aware(event['start']).day == 9
        return event['turnaround']['rest_before_hours']
    assert noted() == 150.0  # since midnight after 2 October, not the 6 hours since the withdrawn night
    h.command('coordinator', 'workspace.worked', {'worked': False, 'reason': 'Only a trial'}, old['id'], old['revision'])
    assert noted() is None  # nobody worked that rota


def test_the_rest_noted_on_a_swap_offer_counts_no_withdrawn_duty(h):
    from .governance_support import identity
    from .test_rest_gap_streak_cards import audience_ready
    a = h.get('staff', '/api/me')['person_id']
    b = next(p for p in h.seed['people'] if p != a)
    identity(h, 'staff_two', ['staff'], b)
    old = h.workspace('Archived rota', '2026-10-01', '2026-10-09')
    for night in (2, 8):
        old = h.shift(old, *day(night, '18:00', '24:00'), people=[b])['workspace']
    archive(h, h.publish(old)['workspace'])
    later = h.shift(h.workspace('Next rota', '2026-10-09', '2026-10-16'), *day(9, '06:00', '10:00'), people=[a])['workspace']
    published = h.publish(later)
    [duty] = h.detail(published['workspace'])['shifts']
    offer = h.command('staff', 'swap.offer', {'kind': 'give', 'publication_id': published['publication_id'],
        'assignment_id': duty['participants'][0]['id'], 'expires_at': (m.now() + timedelta(days=1)).isoformat(), 'reason': 'Open cover offer'})['swap']
    audience_ready(h)
    # Since midnight after 2 October, not the 6 hours since the withdrawn night.
    assert h.get('staff_two', '/api/swaps/' + offer['id'])['swap']['viewer_turnaround']['rest_before_hours'] == 150.0


THURSDAY = '2026-10-01T18:00:00+02:00', '2026-10-02T06:00:00+02:00'  # The night of the archive's day; today is 3 October.
FRIDAY_SATURDAY, SATURDAY_SUNDAY = {'weekend_start': 4}, {'weekend_start': 5}


def running_until_thursday(h, *duties):
    """Published for two weeks, and archived on Thursday 1 October (`thursday`): its later duties are withdrawn."""
    w = h.workspace('Running rota', '2026-09-28', '2026-10-07')
    for start, end, people in duties:
        w = h.shift(w, start, end, people=people)['workspace']
    return h.publish(w)['workspace']


def on_thursday(h, w, moment='2026-10-01T10:00:00+00:00'):
    archived = archive(h, w)
    archived_at(h, archived, moment)
    return archived


def published_in_parts(h, w, handover, first, second):
    """Published as an earlier release did it, `second` taking over at `handover`: today everybody takes the whole duty."""
    def rows(workspace, status, _old, _event):
        """While the rota is still a draft: the database keeps the duties of a published one as they are."""
        if status == 'published':
            table, at = m.Assignment.__table__, aware(datetime.fromisoformat(handover))
            connection = object_session(workspace).connection()
            connection.execute(table.update().where(table.c.person_id == first).values(end=at))
            connection.execute(table.update().where(table.c.person_id == second).values(start=at))

    def snapshot(_mapper, _connection, publication):
        stored = copy.deepcopy(publication.snapshot)
        for person in stored['shifts'][0]['participants']:
            person.update({'end': handover} if person['person_id'] == first else {'start': handover})
        publication.snapshot = stored
    listen(m.Workspace.status, 'set', rows)
    listen(m.Publication, 'before_insert', snapshot)
    try:
        w = h.publish(w)['workspace']
    finally:
        remove(m.Workspace.status, 'set', rows)
        remove(m.Publication, 'before_insert', snapshot)
    with transaction(h.app.state.engine, write=True) as db:
        rebuild(db, db.scalar(select(m.Publication).where(m.Publication.workspace_id == w['id'])))  # its figures, from the parts
        parts = {pid: (aware(start), aware(end)) for pid, start, end in db.execute(select(
            m.Assignment.person_id, m.Assignment.start, m.Assignment.end).join(m.Shift).where(m.Shift.workspace_id == w['id']))}
    assert parts[first][1] == parts[second][0] == aware(datetime.fromisoformat(handover))
    return w


def figures(h, draft, goals, person, metric):
    """What this person did before the draft: by each goal's history, in Insights, in the list behind their own number and
    in the lists of people."""
    period = 'starts_on=2026-10-01&ends_on=2026-11-01'
    history = h.snapshot(h.detail(draft)['workspace'])['fairness_history']
    shown = {r['person_id']: r['value'] for r in h.get('coordinator', f'/api/fairness/distribution?metric={metric}&{period}')['people']}
    own = h.get('coordinator', f'/api/fairness/sessions?person_id={person}&metric={metric}&{period}')['metric_value']
    lists = h.client('coordinator').post('/api/people/properties', json={'person_ids': [person], 'keys': ['person.workload:' + metric],
        'period': {'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}})
    assert lists.status_code == 200, lists.text
    return [history.get(goal['id'], {}).get('people', {}).get(person, {}).get('value', 0) for goal in goals] + [
        shown.get(person, 0), own, lists.json()[person]['person.workload:' + metric]]


def goal_of(h, metric, **more):
    return h.policy({'kind': 'balance_goal', 'metric': metric, 'period': 'month', **more}, severity='advisory')


@pytest.mark.parametrize('duties, before, after', [
    # The morning opens the weekend.
    ([(*THURSDAY, 0)], 1, 1),
    # A withdrawn duty of that Friday or Saturday adds nothing, for whoever did not work the night.
    ([(*THURSDAY, 1), ('2026-10-02T08:00:00+02:00', '2026-10-02T12:00:00+02:00', 0)], 1, 0),
    ([(*THURSDAY, 0), ('2026-10-03T08:00:00+02:00', '2026-10-03T12:00:00+02:00', 0)], 1, 1),
    # The night ends at midnight: no weekend, before or after.
    ([('2026-10-01T18:00:00+02:00', '2026-10-02T00:00:00+02:00', 0)], 0, 0),
], ids=['into the weekend', 'only a withdrawn duty', 'also a withdrawn duty', 'not into the weekend'])
def test_the_last_worked_night_counts_for_the_weekend_it_runs_into(rotas, duties, before, after):
    h = rotas
    person, goals = h.seed['people'][0], [goal_of(h, 'weekends', **FRIDAY_SATURDAY)]
    running = running_until_thursday(h, *((start, end, [h.seed['people'][n]]) for start, end, n in duties))
    draft = h.workspace('Next rota', '2026-10-07', '2026-10-14')
    assert figures(h, draft, goals, person, 'weekends') == [before] * 4
    archived = on_thursday(h, running)
    assert figures(h, draft, goals, person, 'weekends') == [after] * 4
    h.lifecycle(archived, 'restore')
    assert figures(h, draft, goals, person, 'weekends') == [before] * 4


@pytest.mark.parametrize('metric, value', [('weekends', 1), ('duties', 1), ('hours', 8)])
def test_the_list_behind_a_number_leaves_out_a_withdrawn_duty_of_the_morning_the_last_night_ends(rotas, metric, value):
    """Both have a row for the Friday, but the duty of the afternoon was withdrawn."""
    h = rotas
    person, goals = h.seed['people'][0], [goal_of(h, metric, **(FRIDAY_SATURDAY if metric == 'weekends' else {}))]
    running = running_until_thursday(h, ('2026-10-01T22:00:00+02:00', '2026-10-02T06:00:00+02:00', [person]),
                                     ('2026-10-02T14:00:00+02:00', '2026-10-02T20:00:00+02:00', [person]))
    draft = h.workspace('Next rota', '2026-10-07', '2026-10-14')

    def listed():
        found = h.get('coordinator', f'/api/fairness/sessions?person_id={person}&metric={metric}&starts_on=2026-10-01&ends_on=2026-11-01')
        return found['total'], [row['start'][:16] for rota in found['publications'] for row in rota['sessions']]
    night, afternoon = '2026-10-01T20:00', '2026-10-02T12:00'  # UTC
    assert listed() == (2, [night, afternoon])
    archived = on_thursday(h, running)
    assert listed() == (1, [night]) and figures(h, draft, goals, person, metric) == [value] * 4
    h.lifecycle(archived, 'restore')
    assert listed() == (2, [night, afternoon])


@pytest.mark.parametrize('closed, before, after', [('left out by the rule', 1, 0), ('counted by the rule', 1, 1), ('by an earlier release', 1, 0)])
def test_a_closed_last_night_counts_for_the_weekend_as_it_did_when_it_was_published(rotas, closed, before, after):
    """Beside it a withdrawn duty on the Friday, of the same type and place, whose rows are the same."""
    h = rotas
    person = h.seed['people'][0]
    if closed == 'counted by the rule':
        h.policy({'kind': 'absence_closure', 'exclude_from_workload_targets': False})
    w = h.workspace('Running rota', '2026-09-28', '2026-10-07')
    night = h.shift(w, *THURSDAY, people=[person])
    w = h.shift(night['workspace'], '2026-10-02T14:00:00+02:00', '2026-10-02T20:00:00+02:00', people=[person])['workspace']
    if closed != 'by an earlier release':
        w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [night['shift_id']], 'action': 'cancel',
                      'reason': 'Nobody is there'}, revision=w['revision'])['workspace']
    running = h.publish(w)['workspace']
    if closed == 'by an earlier release':  # It said so only in what it published: the session is not cancelled, and has no rows.
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(delete(m.FairnessLedger).where(m.FairnessLedger.person_id == person, m.FairnessLedger.bucket == datetime(2026, 10, 1).date(),
                                                      m.FairnessLedger.metric_key != 'available_days'))
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    def weekends():
        shown = h.get('coordinator', '/api/fairness/distribution?metric=weekends&starts_on=2026-10-01&ends_on=2026-11-01')['people']
        return {r['person_id']: r['value'] for r in shown}.get(person, 0)
    assert weekends() == before
    on_thursday(h, running)
    assert weekends() == after


def test_a_friday_night_counts_where_the_weekend_begins_on_saturday(rotas):
    """Insights counts Friday and Saturday, so the Friday itself is enough there; the goal's own weekend needs the morning."""
    h = rotas
    person, goals = h.seed['people'][0], [goal_of(h, 'weekends', **SATURDAY_SUNDAY)]
    running = running_until_thursday(h, ('2026-10-02T18:00:00+02:00', '2026-10-03T06:00:00+02:00', [person]))
    draft = h.workspace('Next rota', '2026-10-07', '2026-10-14')
    assert figures(h, draft, goals, person, 'weekends') == [1] * 4
    on_thursday(h, running, '2026-10-02T10:00:00+00:00')
    assert figures(h, draft, goals, person, 'weekends') == [1] * 4


def test_a_weekend_worked_in_the_archived_rota_and_in_the_next_one_counts_once(rotas):
    h = rotas
    person, goals = h.seed['people'][0], [goal_of(h, 'weekends', **FRIDAY_SATURDAY)]
    archived = on_thursday(h, running_until_thursday(h, (*THURSDAY, [person])))
    following = h.workspace('Following rota', '2026-10-02', '2026-10-07')
    h.publish(h.shift(following, '2026-10-02T14:00:00+02:00', '2026-10-02T18:00:00+02:00', people=[person])['workspace'])
    draft = h.workspace('Next rota', '2026-10-07', '2026-10-14')
    assert figures(h, draft, goals, person, 'weekends') == [1] * 4
    assert h.detail(archived)['workspace']['archived_at']


def test_the_weekend_of_somebody_who_left_that_morning_reads_as_before_the_archive(rotas):
    h = rotas
    person, goals = h.seed['people'][0], [goal_of(h, 'weekends', **FRIDAY_SATURDAY)]
    running = running_until_thursday(h, (*THURSDAY, [person]))
    draft = h.workspace('Next rota', '2026-10-07', '2026-10-14')
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Person, person)
        row.active, row.inactive_from = False, datetime(2026, 10, 2).date()
    before = figures(h, draft, goals, person, 'weekends')
    assert before[-1] == 1
    on_thursday(h, running)
    assert figures(h, draft, goals, person, 'weekends') == before


def test_a_last_night_shared_by_two_people_in_an_old_rota_is_read_without_an_error(rotas):
    """Whoever began before midnight keeps the night whole. The part begun after midnight keeps the weekend, not the duty:
    only an earlier release could publish one."""
    h = rotas
    first, second = h.seed['people'][:2]
    measures = {metric: goal_of(h, metric, **(FRIDAY_SATURDAY if metric == 'weekends' else {})) for metric in ('weekends', 'duties')}
    w = h.workspace('Running rota', '2026-09-28', '2026-10-07')
    w = published_in_parts(h, h.shift(w, *THURSDAY, people=[first, second])['workspace'], '2026-10-02T02:00:00+02:00', first, second)
    draft = h.workspace('Next rota', '2026-10-07', '2026-10-14')

    def read(person):
        return {metric: figures(h, draft, [goal], person, metric) for metric, goal in measures.items()}
    assert read(second)['duties'] == [1] * 4
    on_thursday(h, w)
    assert read(first)['duties'] == [1] * 4
    assert read(second) == {'weekends': [1] * 4, 'duties': [0] * 4}
