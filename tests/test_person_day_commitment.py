"""A duty commitment ("2 to 4 duties in this period") is shown on a day only when a duty that begins on that day enters the
rota check's count for that person: the check takes the person as part of the line for a night duty, a duty counts in the
period it begins in, and the person's own part in it (staff, trainee, supervisor) is one that the line counts."""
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
    """The numbers (minimum, maximum) whose count this duty enters for this person, by the rota check."""
    a = bounds(data, THURSDAY - timedelta(days=60))[0]
    day = datetime.fromisoformat(duty['start']).astimezone(ZoneInfo(data['organisation']['timezone'])).date()
    given = {**data, 'workspace': {**data['workspace'], 'starts_on': str(day - timedelta(days=1)), 'ends_on': str(day + timedelta(days=4))}, 'shifts': [duty],
             'quota_context': {'complete': True, 'start': a, 'end': bounds(data, THURSDAY + timedelta(days=90))[1], 'publications': []}}
    found = []
    report = evaluate_quotas(given, lambda *said, **more: found.append(said[0]), None, lambda *_: None)
    assert report is None or report['complete'], found
    return {row['slot'] for row in (report or {'rows': ()})['rows'] if row['person_id'] == person and row['actual'] > 0}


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
            nights, check = night_duties(data, [duty], THURSDAY, *bounds(data, THURSDAY)), counted(data, person, duty)
            within = {c['template_line']['slot'] for c in copies if holds_on_day(data, c, person, *bounds(data, THURSDAY))}
            over = {c['template_line']['slot'] for c in copies if night_duty(data, c, person, nights)}
            said = (people.index(person), begin, hours, source, within, over, check)
            assert over <= check, said  # nothing that the check does not count
            assert check <= within | over, said  # and nothing left out
            seen['a maximum by what they are at its start'] += check == {'max'}
            seen['counted over midnight only'] += bool(over - within)
            seen['touched, not counted'] += bool(nights) and not check and not within
    assert seen['counted over midnight only'] > 10 and seen['touched, not counted'] > 50 and seen['a maximum by what they are at its start'] > 10, seen


def test_a_commitment_is_shown_by_the_part_the_person_would_have_in_a_duty(h, facts):  # noqa: F811
    """Staff only, trainees only, supervisors only; weekends; credits that only one duty type gives; overtime and lead turns."""
    staff, supervisor, trainee = h.seed['people'][0], 'synthetic-supervisor', 'synthetic-trainee'
    teaching = '00000000-0000-4000-8000-000000000001'
    zone, kind, clinic, skill = ZoneInfo(facts['organisation']['timezone']), h.seed['type'], h.seed['services'][0], next(iter(facts['capabilities']))
    row = next(row for row in facts['memberships'] if row['person_id'] == staff)
    definition = {**facts['types'][kind]['definition'], 'supervision': {'capability_id': skill, 'trainee_category_ids': [h.seed['trainee_category']]},
                  'session_units': 1, 'training_credit_per_hour': 0}
    facts = {**facts, 'types': {kind: {**facts['types'][kind], 'definition': definition}, teaching: {
                 **facts['types'][kind], 'id': teaching, 'definition': {**definition, 'session_units': 0, 'training_credit_per_hour': 1}}},
             'people': {**facts['people'], **{pid: {**facts['people'][staff], 'id': pid} for pid in (supervisor, trainee)}},
             'memberships': [{**row, 'id': f'membership-{pid}', 'person_id': pid, 'starts_on': '2026-01-01', 'ends_on': None,
                              'category_id': h.seed['trainee_category' if pid == trainee else 'category']} for pid in (staff, supervisor, trainee)],
             'grants': [{'id': 'synthetic-grant', 'person_id': supervisor, 'department_id': h.seed['department_id'], 'capability_id': skill, 'service_id': None, 'starts_on': None, 'ends_on': None, 'revoked': False}]}
    parts = {staff: 'staff', supervisor: 'supervisor', trainee: 'trainee'}
    cases = [*({'participation': [part]} for part in parts.values()), {'participation': ['staff', 'supervisor']}, {'overtime': 'only'},
             {'overtime': 'only', 'participation': ['trainee']}, {'overtime': 'exclude'}, *({'metric': metric} for metric in (
                 'lead_turns', 'weekends', 'session_units', 'training_credit', 'scheduled_hours'))]
    seen = Counter()
    for settings, person, night, only in product(cases, parts, (False, True), (kind, teaching)):
        settings = dict(settings)
        source = commitment(measure=settings.pop('metric', 'duties'), where=tree(among('assignment_type_ids', only)), settings={'block_quota': settings} if settings else {})
        data = resolved(facts, rule(h, 'workload_limit', source))
        copies = [c for c in data['policies'] if c['definition']['rule']['kind'] == 'block_quota']
        assert copies
        for day in (THURSDAY, FRIDAY, FRIDAY + timedelta(days=1)):
            start = datetime(day.year, day.month, day.day, 23 if night else 9, tzinfo=zone)
            end = start + timedelta(hours=3)
            duty = {**facts['shifts'][0], 'id': 'synthetic-duty', 'assignment_type_id': only, 'service_ids': [clinic], 'type_snapshot': {'definition': data['types'][only]['definition']},
                    'start': start.isoformat(), 'end': end.isoformat(), 'participants': [{'id': 'synthetic', 'person_id': person, 'start': start.isoformat(), 'end': end.isoformat(),
                                                                                        'participation': parts[person], 'overtime': settings.get('overtime') == 'only', 'team_lead': True}]}
            check, limits = counted(data, person, duty), bounds(data, day)
            said = {c['template_line']['slot'] for c in copies if holds_on_day(data, c, person, *limits)}
            over = {c['template_line']['slot'] for c in copies if night_duty(data, c, person, night_duties(data, [duty], day, *limits))}
            # A duty in the daytime decides for the day; one over midnight also when nothing else that day counts.
            assert (said | over if night else said) == check, (source, person, day, night)
            seen[night, bool(check)] += 1
    assert all(seen[night, check] > 20 for night in (False, True) for check in (False, True)), seen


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


def test_somebody_who_holds_something_again_later_in_the_period_keeps_its_limits_on_the_page(h):
    """A night duty before a break in what they hold: its hours after midnight count in a period in which they hold it again."""
    from sqlalchemy import select
    from apps.api import models as m
    from apps.api.db import transaction
    away, moves, renews = h.seed['people'][:3]
    rank, other, department = h.seed['category'], h.seed['trainee_category'], h.seed['department_id']
    begins = {**WHOLE, 'starts_on': str(THURSDAY)}
    with transaction(h.app.state.engine, write=True) as db:
        skill = db.scalars(select(m.Capability.id).where(m.Capability.department_id == department).order_by(m.Capability.id)).first()
        for kind in (m.Membership, m.CapabilityGrant):
            for row in db.scalars(select(kind).where(kind.person_id.in_((away, moves, renews)), kind.department_id == department)):
                db.delete(row)
        db.flush()
        for person, kind, starts, ends in ((away, rank, date(2026, 1, 1), FRIDAY), (away, rank, date(2026, 10, 20), None), (renews, rank, date(2026, 1, 1), None),
                                           (moves, rank, date(2026, 1, 1), FRIDAY), (moves, other, FRIDAY, date(2026, 10, 20)), (moves, rank, date(2026, 10, 20), None)):
            db.add(m.Membership(person_id=person, department_id=department, category_id=kind, starts_on=starts, ends_on=ends))
        for starts, ends in ((date(2026, 1, 1), FRIDAY), (date(2026, 10, 12), None)):
            db.add(m.CapabilityGrant(person_id=renews, department_id=department, capability_id=skill, granted_by=h.seed['identities']['credentialer'],
                                     evidence='synthetic', starts_on=starts, ends_on=ends))
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    everybody, ranked, skilled = (line(numbers={'max': number(most)}, measure='scheduled_hours', period=begins, **who) for most, who in (
        (40, {}), (30, {'who': tree(among('category_ids', rank))}), (20, {'who': tree(among('capability_ids', skill))})))
    lines = [everybody, ranked, skilled]
    approve(h, propose(h, 'workload_limit', lines, catalogue_version=2, acknowledged=[row['id'] for row in lines])['record'])
    h.shift(h.workspace(), '2026-10-08T23:00:00+02:00', '2026-10-09T02:00:00+02:00', people=[])
    missing = []
    for name, person, limit in (('away', away, ranked), ('moves', moves, ranked), ('renews', renews, skilled)):
        week = h.get('coordinator', f'/api/policies/applies?person_id={person}&day={THURSDAY - timedelta(days=2)}&days=7')
        thursday = next(day for day in week['days'] if day['day'] == str(THURSDAY))
        missing += [(name, 'day')] * (limit['id'] not in shown(h, person, THURSDAY))
        missing += [(name, 'week')] * (limit['id'] not in {row['line_id'] for row in thursday['lines'] if row['state'] == 'holds'})
    assert not missing


def test_midnight_rank_change_uses_the_new_limit_for_an_overnight_duty(h):
    """An overnight duty crossing the period start applies the rank held at midnight in Which rule applies?"""
    from sqlalchemy import select
    from apps.api import models as m
    from apps.api.db import transaction

    person = h.seed['people'][0]
    rank, other, department = h.seed['category'], h.seed['trainee_category'], h.seed['department_id']
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.scalars(select(m.Membership).where(m.Membership.person_id == person,
                                                        m.Membership.department_id == department)):
            db.delete(row)
        db.flush()
        db.add(m.Membership(person_id=person, department_id=department, category_id=rank,
                            starts_on=date(2026, 1, 1), ends_on=FRIDAY))
        db.add(m.Membership(person_id=person, department_id=department, category_id=other,
                            starts_on=FRIDAY, ends_on=None))
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    begins = {**WHOLE, 'starts_on': str(FRIDAY)}
    ranked = line(numbers={'max': number(40)}, measure='scheduled_hours', period=begins, who=tree(among('category_ids', rank)))
    other_limit = line(numbers={'max': number(20)}, measure='scheduled_hours', period=begins, who=tree(among('category_ids', other)))
    approve(h, propose(h, 'workload_limit', [ranked, other_limit], catalogue_version=2,
                       acknowledged=[ranked['id'], other_limit['id']])['record'])
    workspace = h.shift(h.workspace(), '2026-10-08T23:00:00+02:00', '2026-10-09T02:00:00+02:00', people=[person])['workspace']

    applies = shown(h, person, THURSDAY)
    assert other_limit['id'] in applies
    assert ranked['id'] not in applies
    from packages.domain.validation import evaluate
    rows = {row['line_id']: row for row in evaluate(h.snapshot(workspace))['quota_report']['rows']
            if row['person_id'] == person}
    assert rows[other_limit['id']]['actual'] == 2.0
    assert ranked['id'] not in rows or rows[ranked['id']]['actual'] == 0.0
