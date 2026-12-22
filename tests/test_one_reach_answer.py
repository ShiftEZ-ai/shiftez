"""One answer for whom a rule line reaches on a day: the Rules list, the rule page, a line's own read and the unsaved
preview agree, and a line that applies "no duties" shows no limit borrowed from another line (issue 373)."""
from datetime import date, timedelta

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.rule_lines import inherited
from .test_rule_catalogue_api import approve, entry, line, propose

WEEK = {'measure': 'duties', 'period': {'kind': 'calendar_week'}}


def number(value=None, level='mandatory'):
    return {'value': value, 'level': level}


def tree(*conditions):
    return {'match': 'all', 'conditions': [*conditions]}


def among(field, *values):
    return {'field': field, 'op': 'any', 'values': [*values]}


def on(day):
    return tree({'field': 'date', 'op': 'is', 'value': str(day)})


def limit(most, **fields):
    return line(numbers={'max': number(most)}, **WEEK, **fields)


def clinic_skill(h, person):
    """A skill `person` holds at the first clinic only."""
    department = h.seed['department_id']
    with transaction(h.app.state.engine, write=True) as db:
        skill = m.Capability(department_id=department, name='Synthetic clinic skill', starts_on=date(2020, 1, 1))
        db.add(skill)
        db.flush()
        db.add(m.CapabilityGrant(department_id=department, person_id=person, capability_id=skill.id,
                                 service_id=h.seed['services'][0], granted_by=h.seed['identities']['credentialer'],
                                 evidence='Synthetic clinic-scoped qualification', starts_on=date(2020, 1, 1)))
        return skill.id


def people_of(reply, rule_id, line_id):
    return {p['person_id'] for row in reply['details'].get(rule_id, {'lines': []})['lines'] if row['line_id'] == line_id for p in row['people']}


def assert_one_answer(h, catalogue_id, rule_id, lines, day):
    """{line id: people} on `day`, once every read of it has given the same number."""
    listed = next(e for e in h.get('coordinator', f'/api/rules/catalogue?version=2&day={day}')['entries'] if e['id'] == catalogue_id)
    whole = h.get('coordinator', f'/api/policies/reach?details=true&day={day}&policy_id={rule_id}')
    assert whole['reach'][rule_id] == listed['people']
    out = {}
    for source in lines:
        out[source['id']] = people_of(whole, rule_id, source['id'])
        assert listed['reach'][source['id']] == len(out[source['id']]), (source, day)
        if listed['line_validity'][source['id']]['effective'] != 'active' or source.get('starts_on') and source.get('ends_on'):
            continue
        for alone in (h.get('coordinator', f"/api/policies/reach?details=true&day={day}&policy_id={rule_id}&line_id={source['id']}"),
                      h.get('coordinator', f"/api/rules/catalogue/{catalogue_id}/detail?version=2&day={day}&line_id={source['id']}")['reach']):
            assert (alone['starts_on'], alone['ends_on']) == (str(day), str(day + timedelta(days=1)))
            assert people_of(alone, rule_id, source['id']) == out[source['id']], (source, day)
    return out


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_the_list_and_the_rule_page_reach_the_same_people_on_the_same_day(database, request):
    h = request.getfixturevalue(database)
    a, b, c = h.seed['people'][:3]
    here = among('service_ids', h.seed['services'][0])
    skill = clinic_skill(h, a)
    today = date.fromisoformat(h.get('coordinator', '/api/rules/catalogue?version=2')['day'])
    later = today + timedelta(days=3)
    everyone, skilled, far, now, free, off = lines = [
        limit(6),
        limit(5, who=tree(among('capability_ids', skill))),
        limit(4, who=tree(among('person_ids', a, b)), where=on(later)),
        limit(3, who=tree(among('person_ids', b)), where=on(today)),
        limit(None, who=tree(among('person_ids', c)), where=tree(here)),
        line(numbers={'apply': number()}, who=tree(among('person_ids', a)), settings={'restriction': {'leave_buffer_days': 1}})]
    dated = [limit(2, who=tree(among('person_ids', b)), where=tree(here), starts_on=str(today + timedelta(days=10))),
             limit(1, who=tree(among('person_ids', b)), where=tree(here), starts_on=str(today), ends_on=str(later))]
    record = approve(h, propose(h, 'workload_limit', [*lines, *dated], catalogue_version=2)['record'])

    found = assert_one_answer(h, 'workload_limit', record['id'], [*lines, *dated], today)
    assert (found[far['id']], found[now['id']], found[free['id']], found[off['id']]) == (set(), {b}, {c}, {a})
    assert found[skilled['id']] == {a} and found[everyone['id']] >= {b, c}
    assert (found[dated[0]['id']], found[dated[1]['id']]) == (set(), {b})
    found = assert_one_answer(h, 'workload_limit', record['id'], [*lines, *dated], later)
    assert (found[far['id']], found[now['id']], found[free['id']]) == ({a, b}, set(), {c})

    # Not begun yet: the line's own read answers for its first day and says so. Both ends given: for its own dates.
    path = f"/api/policies/reach?details=true&day={today}&policy_id={record['id']}&line_id="
    ahead, own = h.get('coordinator', path + dated[0]['id']), h.get('coordinator', path + dated[1]['id'])
    assert (ahead['starts_on'], ahead['ends_on'], ahead['reach'][record['id']]) == (
        dated[0]['starts_on'], str(today + timedelta(days=11)), 1)
    assert (own['starts_on'], own['ends_on'], own['reach'][record['id']]) == (str(today), str(later), 1)

    # The unsaved preview of the same lines reaches the same people.
    preview = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check', json={'catalogue_version': 2, 'lines': lines}).json()
    shown = {source['id']: {p['person_id'] for row in preview['reach_details']['lines'] if row['line_id'] == source['id'] for p in row['people']}
             for source in lines}
    assert (shown[far['id']], shown[now['id']], shown[free['id']], shown[off['id']]) == (set(), {b}, {c}, {a})


def test_a_line_without_dates_is_counted_today_however_old_its_rule(h):
    # The built-in Fair share rule began in 2000, before anyone belonged to the department.
    person = h.seed['people'][0]
    kept = entry(h, 'fair_share')['rule']['definition']['rule']['lines']
    mine = line(numbers={'apply': number(level='medium')}, who=tree(among('person_ids', person)), settings={'balance_goal': {'metric': 'duties'}})
    record = approve(h, propose(h, 'fair_share', [*kept, mine], catalogue_version=2)['record'])
    today = date.fromisoformat(h.get('coordinator', '/api/rules/catalogue?version=2')['day'])
    assert assert_one_answer(h, 'fair_share', record['id'], [mine], today) == {mine['id']: {person}}


@pytest.mark.parametrize('settings', [{}, {'restriction': {'leave_buffer_days': 1}}])
def test_a_no_duties_line_shows_no_borrowed_limit(h, settings):
    who = tree(among('person_ids', h.seed['people'][0]))
    broad, off, blank = limit(5), line(numbers={'apply': number()}, who=who, settings=settings), limit(3, who=who)
    reply = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check', json={'catalogue_version': 2, 'lines': [broad, off]}).json()
    assert reply['issues'] == [] and reply['inherited'] == {}
    record = approve(h, propose(h, 'workload_limit', [broad, off, blank], catalogue_version=2)['record'])
    page = next(e for e in h.get('coordinator', '/api/rules/catalogue?version=2')['entries'] if e['id'] == 'workload_limit')
    assert page['rule']['id'] == record['id'] and page['inherited'] == {}


def rule(catalogue_id, *lines):
    return {'id': 'rule', 'definition': {'severity': 'mandatory', 'rule': {
        'kind': 'catalogue', 'id': catalogue_id, 'catalogue_version': 2, 'on': True, 'lines': [*lines]}}}


def test_only_a_line_that_applies_something_else_takes_no_number():
    who = tree(among('person_ids', 'p'))
    apart = rule('duty_spacing', line(id='rest', numbers={'min': number(11)}), line(id='order', numbers={'apply': number()}, who=who))
    assert inherited(apart) == {}
    # A supervision line that applies its own ranks still counts under the broader number: the same limit.
    same = rule('supervision', line(id='all', numbers={'max': number(3)}), line(id='mine', numbers={'apply': number()}, who=who))
    assert inherited(same) == {'mine': {'max': {'value': 3, 'level': 'mandatory', 'from': 'all'}}}
