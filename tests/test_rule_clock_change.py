"""One line's hours at a clock change never stop a check: a time that the clocks skip is the first that exists after it. Of a
time that comes twice, the first is the start and the second is the end, for the check and Auto-schedule alike."""
import copy
from datetime import date, timedelta

import pytest

from packages.domain.cp_sat import generate
from packages.domain.quotas import period_bounds
from packages.domain.time import LocalTimeUnresolved, aware, local_clock, local_midnight, local_stamp
from packages.domain.validation import evaluate
from .test_finding_causes import cause_data, cause_snapshot, policy, uid  # noqa: F401
from .test_mandatory_quota_capacity import opportunities
from .test_quota_working_day_proration import working_data  # noqa: F401

NEW_YORK, CAIRO = 'America/New_York', 'Africa/Cairo'
SKIPPED, TWICE = date(2027, 3, 14), date(2027, 11, 7)  # New York: 02:00 becomes 03:00; 02:00 becomes 01:00


@pytest.mark.parametrize('day,clock,zone,instant', [
    (SKIPPED, '02:30', NEW_YORK, '2027-03-14T03:00:00-04:00'), (SKIPPED, '01:30', NEW_YORK, '2027-03-14T01:30:00-05:00'),
    (TWICE, '01:30', NEW_YORK, '2027-11-07T01:30:00-04:00'), (TWICE, '02:00', NEW_YORK, '2027-11-07T02:00:00-05:00'),
    (date(2027, 4, 30), '00:30', CAIRO, '2027-04-30T01:00:00+03:00'), (date(2027, 4, 29), '24:00', CAIRO, '2027-04-30T01:00:00+03:00'),
    (date(2027, 10, 28), '23:30', CAIRO, '2027-10-28T23:30:00+03:00')])
def test_a_daily_time_at_a_clock_change(day, clock, zone, instant):
    assert local_clock(day, clock, zone) == aware(instant)
    if clock != '02:00' and (day, clock) != (SKIPPED, '01:30'):
        with pytest.raises(LocalTimeUnresolved):  # an exact time a person types is still refused
            local_stamp(day, clock, zone)


@pytest.mark.parametrize('zone', [NEW_YORK, CAIRO, 'America/Havana', 'Atlantic/Azores', 'Asia/Beirut', 'Etc/GMT-2'])
def test_midnight_is_the_whole_day_rule(zone):
    for n in range(366):
        day = date(2027, 1, 1) + timedelta(days=n)
        assert local_clock(day, '00:00', zone) == local_midnight(day, zone) == local_clock(day - timedelta(days=1), '24:00', zone)


def rota(working_data, zone, *slots):  # noqa: F811
    """One session for each (start, end) instant, with the same person on all of them."""
    data, pid = working_data
    first = aware(slots[0][0]).date() - timedelta(days=2)
    data['organisation']['timezone'] = zone
    data['workspace'].update(starts_on=str(first), ends_on=str(first + timedelta(days=7)))
    data['quota_context'].update(start=f'{first - timedelta(days=1)}T00:00:00Z', end=f'{first + timedelta(days=9)}T00:00:00Z')
    sessions = opportunities(data, *((str(first), f'{8 + n:02d}:00') for n in range(len(slots))))
    for session, (start, end) in zip(sessions, slots):
        session.update(start=start, end=end)
    return data, pid, sessions


def book(data, pid, sessions):
    out = copy.deepcopy(data)
    for session in out['shifts']:
        session['participants'] = [{'id': uid('on-' + session['id']), 'shift_id': session['id'], 'person_id': pid, 'start': session['start'],
                                    'end': session['end'], 'participation': 'staff', 'team_lead': False, 'overtime': False, 'revision': 1}]
    return out


# (hours without duties, sessions as instants, which of them are inside)
CASES = [
    pytest.param(NEW_YORK, ('02:30', '05:00'), [('2027-03-14T00:00:00-05:00', '2027-03-14T01:45:00-05:00'),
                 ('2027-03-14T03:00:00-04:00', '2027-03-14T04:00:00-04:00'), ('2027-03-14T09:00:00-04:00', '2027-03-14T12:00:00-04:00')], [1], id='skipped-start'),
    pytest.param(NEW_YORK, ('02:15', '02:45'), [('2027-03-14T00:00:00-05:00', '2027-03-14T05:00:00-04:00')], [], id='only-skipped-hours'),
    pytest.param(NEW_YORK, ('01:30', '05:00'), [('2027-11-07T01:00:00-04:00', '2027-11-07T01:30:00-04:00'),
                 ('2027-11-07T01:30:00-04:00', '2027-11-07T01:50:00-04:00'), ('2027-11-07T01:00:00-05:00', '2027-11-07T01:20:00-05:00')], [1, 2], id='start-comes-twice'),
    pytest.param(NEW_YORK, ('00:00', '01:30'), [('2027-11-07T01:00:00-04:00', '2027-11-07T01:30:00-04:00'),
                 ('2027-11-07T01:00:00-05:00', '2027-11-07T01:20:00-05:00'), ('2027-11-07T01:30:00-05:00', '2027-11-07T03:00:00-05:00')], [0, 1], id='end-comes-twice'),
    pytest.param(CAIRO, ('00:00', '06:00'), [('2027-04-29T22:00:00+02:00', '2027-04-30T01:00:00+03:00'),
                 ('2027-04-30T01:00:00+03:00', '2027-04-30T02:00:00+03:00')], [1], id='skipped-midnight-start'),
    pytest.param(CAIRO, ('18:00', '24:00'), [('2027-04-29T20:00:00+02:00', '2027-04-29T22:00:00+02:00'),
                 ('2027-04-30T01:00:00+03:00', '2027-04-30T02:00:00+03:00')], [0], id='skipped-midnight-end'),
]


@pytest.mark.parametrize('zone,hours,slots,inside', CASES)
def test_the_check_reads_the_hours_and_leaves_other_lines_alone(working_data, zone, hours, slots, inside):  # noqa: F811
    data, pid, sessions = rota(working_data, zone, *slots)
    policy(data, {'kind': 'max_duties', 'window': 'week', 'maximum': 0}, {'person_id': pid}, name='other-line')
    data = book(data, pid, sessions)
    without = evaluate(copy.deepcopy(data))['findings']
    odd = policy(data, {'kind': 'restriction', 'weekdays': list(range(7)), 'start_time': hours[0], 'end_time': hours[1]},
                 {'person_id': pid}, name='odd-hours')
    found = evaluate(copy.deepcopy(data))['findings']
    assert {f['shift_id'] for f in found if f['rule_id'] == odd['id']} == {sessions[n]['id'] for n in inside}
    assert without and [f for f in found if f.get('rule_id') != odd['id']] == without


@pytest.mark.parametrize('zone,hours,slots,inside', CASES)
def test_auto_schedule_reads_the_same_hours(working_data, zone, hours, slots, inside):  # noqa: F811
    data, pid, sessions = rota(working_data, zone, *slots)
    policy(data, {'kind': 'restriction', 'weekdays': list(range(7)), 'start_time': hours[0], 'end_time': hours[1]}, {'person_id': pid}, name='odd-hours')
    need = policy(data, {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': len(slots) - len(inside),
                         'starts_on': data['workspace']['starts_on'], 'ends_on': data['workspace']['ends_on']}, {'person_id': pid}, name='all-the-rest')
    solve = lambda value: generate(copy.deepcopy(value), 10, deterministic=True, feasibility_only=True)['solver_status']  # noqa: E731
    assert solve(data) in {'OPTIMAL', 'FEASIBLE'}
    if inside:
        need['definition']['rule']['amount'] += 1
        assert solve(data) == 'INFEASIBLE'


@pytest.mark.parametrize('day,clock,zone,instant', [
    (TWICE, '01:30', NEW_YORK, '2027-11-07T01:30:00-05:00'), (TWICE, '02:00', NEW_YORK, '2027-11-07T02:00:00-05:00'),
    (SKIPPED, '02:30', NEW_YORK, '2027-03-14T03:00:00-04:00'), (date(2027, 4, 4), '01:45', 'Australia/Lord_Howe', '2027-04-04T01:45:00+10:30'),
    (date(2027, 10, 28), '23:30', CAIRO, '2027-10-28T23:30:00+02:00'), (date(2027, 10, 28), '24:00', CAIRO, '2027-10-29T00:00:00+02:00'),
    (date(2025, 11, 1), '24:00', 'America/Havana', '2025-11-02T00:00:00-04:00')])  # midnight itself comes twice: the day ends with the first
def test_hours_end_at_the_second_of_two_times(day, clock, zone, instant):
    assert local_clock(day, clock, zone, end=True) == aware(instant)


HOURS = {'start_time': '00:30', 'end_time': '01:30'}


@pytest.mark.parametrize('rule,scope,booked,code', [
    pytest.param({'kind': 'restriction', 'weekdays': list(range(7)), **HOURS}, {}, True, 'RESTRICTION', id='no-duties'),
    pytest.param({'kind': 'max_duties', 'window': 'week', 'maximum': 0}, HOURS, True, 'MAX_DUTIES', id='at-most-0-duties'),
    pytest.param({'kind': 'minimum_cover', 'minimum': 1}, HOURS, False, 'SCOPED_COVERAGE_GAP', id='at-least-1-person'),
    pytest.param({'kind': 'maximum_participants', 'maximum': 0}, HOURS, True, 'SCOPED_PARTICIPANT_LIMIT', id='at-most-0-people'),
    pytest.param({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 0}, HOURS, True, 'QUOTA_ABOVE_MAXIMUM', id='quota')])
@pytest.mark.parametrize('start,inside', [('01:00', True), ('01:30', False)])
def test_every_kind_of_rule_covers_the_repeated_hour(working_data, rule, scope, booked, code, start, inside):  # noqa: F811
    """Hours from 00:30 to 01:30 and one session in the second 01:00 to 01:20, or after the second 01:30."""
    begin = aware(f'2027-11-07T{start}:00-05:00')
    data, pid, sessions = rota(working_data, NEW_YORK, (begin.isoformat(), (begin + timedelta(minutes=20)).isoformat()))
    if rule['kind'] == 'block_quota':
        rule = {**rule, 'starts_on': data['workspace']['starts_on'], 'ends_on': data['workspace']['ends_on']}
    odd = policy(data, rule, scope, name='hours')
    found = {f['code'] for f in evaluate(book(data, pid, sessions) if booked else data)['findings'] if f.get('rule_id') == odd['id']}
    assert found == ({code} if inside else set())


def test_a_quota_period_begins_with_the_first_moment_of_its_day():
    period = {'definition': {'rule': {'starts_on': '2027-04-30', 'ends_on': '2027-05-07'}}}
    assert period_bounds(period, CAIRO) == (aware('2027-04-30T01:00:00+03:00'), aware('2027-05-07T00:00:00+03:00'))


def test_a_check_stored_before_this_reading_is_renewed(h, monkeypatch):
    """A quota from a skipped midnight never stopped a check: it was stored as "not counted". Its report must not stay."""
    from apps.api import models as m, snapshots
    from apps.api.db import transaction
    from packages.domain import quotas, validation

    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = CAIRO
    h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1, 'starts_on': '2027-04-30', 'ends_on': '2027-05-07'})
    draft = h.workspace('Synthetic clock change', '2027-04-30', '2027-05-07')

    def quota_codes(checked):
        return {f['code'] for f in checked['validation']['findings'] if f['code'].startswith('QUOTA')}

    def fresh(workspace):
        read = h.detail(workspace)
        return read['current_fingerprint'] == read['workspace']['validation']['fingerprint']

    with monkeypatch.context() as before:
        before.setattr(quotas, 'local_midnight', lambda day, zone: local_stamp(day, '00:00', zone))
        for module in (validation, snapshots):
            before.setattr(module, 'ENGINE_VERSION', 'manual-core-75')
        stored = h.lifecycle(draft, 'validate')
        assert 'QUOTA_TIME_AMBIGUOUS' in quota_codes(stored) and fresh(stored['workspace'])
        old_report = stored['validation']['quota_report']
        assert old_report['rows'] == []
    assert not fresh(stored['workspace'])
    renewed = h.lifecycle(h.detail(draft)['workspace'], 'validate')
    assert 'QUOTA_TIME_AMBIGUOUS' not in quota_codes(renewed) and fresh(renewed['workspace'])
    # The report is counted anew, in the same format: its own version stays.
    report = renewed['validation']['quota_report']
    assert report['rows'] and report['metric_version'] == old_report['metric_version']
    assert h.detail(draft)['workspace']['validation']['quota_report'] == report


def test_all_day_weekday_rule_across_skipped_midnight_never_errors(working_data):  # noqa: F811
    """Issue #4538: an all-day weekday-subset rule in a spring-forward skipped-midnight zone uses local_midnight semantics."""
    # Africa/Cairo skips 2027-04-30 00:00 (Friday, weekday=4) -> 01:00+03:00.
    slots = [
        ('2027-04-29T20:00:00+02:00', '2027-04-29T23:30:00+02:00'),  # Thursday (outside weekdays=[4])
        ('2027-04-30T01:00:00+03:00', '2027-04-30T05:00:00+03:00'),  # Friday after skipped midnight (inside)
        ('2027-05-01T00:00:00+03:00', '2027-05-01T04:00:00+03:00'),  # Saturday (outside)
    ]
    data, pid, sessions = rota(working_data, CAIRO, *slots)
    fri_only = policy(data, {'kind': 'restriction', 'weekdays': [4], 'start_time': '00:00', 'end_time': '24:00'},
                      {'person_id': pid}, name='friday-all-day')
    scoped_cap = policy(data, {'kind': 'max_duties', 'window': 'week', 'maximum': 0},
                        {'person_id': pid, 'weekdays': [4], 'start_time': '00:00', 'end_time': '24:00'},
                        name='friday-all-day-scope')
    found = evaluate(book(data, pid, sessions))['findings']
    assert {f['shift_id'] for f in found if f.get('rule_id') == fri_only['id']} == {sessions[1]['id']}
    assert {f['code'] for f in found if f.get('rule_id') == scoped_cap['id']} == {'MAX_DUTIES'}
