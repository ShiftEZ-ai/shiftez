"""A duty commitment ("2 to 4 duties in this period") is shown on a day only when a duty that begins on that day enters the
rota check's count for that person: the person's place in the line holds during all of a night duty, and a duty counts in the
period it begins in."""
from collections import Counter
from datetime import date, datetime, timedelta
from itertools import product
from zoneinfo import ZoneInfo

from packages.domain.person_day import holds_on_day, night_duties, night_duty
from packages.domain.quotas import evaluate_quotas
from .test_one_reach_answer import among, number, tree
from .test_person_day import bounds, facts, resolved, rule  # noqa: F401
from .test_rule_catalogue_api import approve, line, propose

THURSDAY, FRIDAY = date(2026, 10, 8), date(2026, 10, 9)
WHOLE = {'kind': 'block', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}


def commitment(most=4, period=WHOLE, measure='duties', **more):
    return line(numbers={'min': number(1), 'max': number(most)}, measure=measure, period=period, **more)


def counted(data, person, duty):
    """The lines whose count this duty enters for this person, by the rota check."""
    a = bounds(data, THURSDAY - timedelta(days=60))[0]
    day = datetime.fromisoformat(duty['start']).astimezone(ZoneInfo(data['organisation']['timezone'])).date()
    given = {**data, 'workspace': {**data['workspace'], 'starts_on': str(day - timedelta(days=1)), 'ends_on': str(day + timedelta(days=4))}, 'shifts': [duty],
             'quota_context': {'complete': True, 'start': a, 'end': bounds(data, THURSDAY + timedelta(days=90))[1], 'publications': []}}
    found = []
    report = evaluate_quotas(given, lambda *said, **more: found.append(said[0]), None, lambda *_: None)
    assert report is None or report['complete'], found
    return {row['line_id'] for row in (report or {'rows': ()})['rows'] if row['person_id'] == person and row['actual'] > 0}


def test_a_night_duty_is_shown_for_a_commitment_when_the_check_counts_it_and_only_then(h, facts):  # noqa: F811
    stays, joins, leaves = h.seed['people'][:3]
    changes, people = 'synthetic-changes', (stays, joins, leaves, 'synthetic-changes')
    rank, other, zone = h.seed['category'], h.seed['trainee_category'], ZoneInfo(facts['organisation']['timezone'])
    row = next(row for row in facts['memberships'] if row['person_id'] == stays)
    spans = [(stays, rank, '2026-01-01', None), (joins, rank, '2026-10-09', None), (leaves, rank, '2026-01-01', '2026-10-09'),
             (changes, rank, '2026-01-01', '2026-10-09'), (changes, other, '2026-10-09', None)]
    facts = {**facts, 'people': {**facts['people'], changes: {**facts['people'][stays], 'id': changes}}, 'memberships': [{**row, 'id': f'membership-{n}', 'person_id': pid, 'category_id': kind, 'starts_on': a, 'ends_on': b}
                                      for n, (pid, kind, a, b) in enumerate(spans)]}
    from_friday, until_friday = {'kind': 'block', 'starts_on': '2026-10-09', 'ends_on': '2026-11-01'}, {'kind': 'block', 'starts_on': '2026-10-07', 'ends_on': '2026-10-09'}
    lines = [commitment(n + 2, **more) for n, more in enumerate([
        {**who, **when, **how} for who, when, how in product(
            [{}, {'who': tree(among('category_ids', rank))}, {'who': tree(among('category_ids', other))}],
            [{}, {'weekdays': [4]}, {'weekdays': [3]}, {'weekdays': [3, 4]}, {'weekdays': [3], 'start_time': '22:00', 'end_time': '06:00'}],
            [{}, {'measure': 'scheduled_hours'}, {'period': from_friday}, {'period': from_friday, 'measure': 'scheduled_hours'}, {'period': until_friday}])])]
    example, seen = facts['shifts'][0], Counter()
    # One line at a time: together they would replace one another, which is another question.
    for source, person in product(lines, people):
        data = resolved(facts, rule(h, 'workload_limit', source))
        copies = [c for c in data['policies'] if c['definition']['rule']['kind'] == 'block_quota']
        for begin, hours in ((23, 3), (20, 4), (20, 10)):
            start = datetime(2026, 10, 8, begin, tzinfo=zone)
            duty = {**example, 'id': 'synthetic-night', 'start': start.isoformat(), 'end': (start + timedelta(hours=hours)).isoformat(), 'participants': [
                {'id': 'synthetic', 'person_id': person, 'start': start.isoformat(), 'end': (start + timedelta(hours=hours)).isoformat(), 'participation': 'staff', 'overtime': False}]}
            nights, check = night_duties(data, [duty], THURSDAY, *bounds(data, THURSDAY)), bool(counted(data, person, duty))
            within = any(holds_on_day(data, c, person, *bounds(data, THURSDAY)) for c in copies)
            over = any(night_duty(data, c, person, nights) for c in copies)
            said = (people.index(person), begin, hours, source)
            assert not over or check, said  # nothing that the check does not count
            assert within or over or not check, said  # and nothing left out
            seen['counted over midnight only'] += over and not within
            seen['touched, not counted'] += bool(nights) and not check and not within
    assert seen['counted over midnight only'] > 10 and seen['touched, not counted'] > 100, seen


def shown(h, person, day):
    return {row['own_line']['id'] for row in h.get('coordinator', f'/api/policies/applies?person_id={person}&day={day}')['rules'] if row['own_line']}


def test_the_page_shows_a_night_duty_s_commitment_as_the_check_counts_it(h):
    person, begins = h.seed['people'][0], {**WHOLE, 'starts_on': str(FRIDAY)}
    duties, hours, fridays = commitment(period=begins), commitment(3, period=begins, measure='scheduled_hours'), commitment(5, weekdays=[4])
    approve(h, propose(h, 'workload_limit', [duties, hours, fridays], catalogue_version=2, acknowledged=[x['id'] for x in (duties, hours, fridays)])['record'])
    assert not {duties['id'], hours['id'], fridays['id']} & shown(h, person, THURSDAY)  # no duty over midnight
    h.shift(h.workspace(), '2026-10-08T23:00:00+02:00', '2026-10-09T02:00:00+02:00', people=[])
    # A duty counts in the period it begins in, its hours in every period they reach; a line's weekdays are met by a duty that reaches one.
    assert {duties['id'], hours['id'], fridays['id']} & shown(h, person, THURSDAY) == {hours['id'], fridays['id']}
    assert {duties['id'], hours['id'], fridays['id']} <= shown(h, person, FRIDAY)


def test_a_commitment_is_not_shown_for_somebody_who_is_not_in_the_department_in_its_period(h):
    from sqlalchemy import select
    from apps.api import models as m
    from apps.api.db import transaction
    person = h.seed['people'][0]
    earlier, later = commitment(period={**WHOLE, 'ends_on': '2026-10-12'}), commitment(3, period={**WHOLE, 'starts_on': '2026-10-12'})
    approve(h, propose(h, 'workload_limit', [earlier, later], catalogue_version=2)['record'])
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.scalars(select(m.Membership).where(m.Membership.person_id == person)):
            row.ends_on = date(2026, 10, 6)
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    # They left on the 6th: the check still counts what they do in the period they were there for, and nothing after it.
    assert earlier['id'] in shown(h, person, THURSDAY)
    assert later['id'] not in shown(h, person, date(2026, 10, 14))
