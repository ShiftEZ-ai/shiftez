"""A person's week of rules (the week of the Rules page): one read gives for each of its days what "Which rule applies?" says
of that day alone, also when a rule changes in the middle of the week, a line has dates, and an exception lifts a rule."""
from datetime import date

from .test_one_reach_answer import among, limit, number, tree
from .test_rule_catalogue_api import approve, line, propose

DAYS = [str(date(2026, 10, n)) for n in range(4, 11)]


def alone(h, person, day):
    answer = h.get('coordinator', f'/api/policies/applies?person_id={person}&day={day}&partial=true')
    return {'day': day, 'incomplete': answer['incomplete'], 'lines': [
        {'policy_id': row['policy_id'], 'line_id': (row['own_line'] or {}).get('id'), 'state': 'holds' if row['applies'] else 'replaced',
         **({'lifted': True} if row.get('exception', {}).get('whole') else {})} for row in answer['rules']]}


def week(h, person, status=200, days=7):
    return h.get('coordinator', f'/api/policies/applies?person_id={person}&day={DAYS[0]}&days={days}', status=status)


def test_a_week_says_for_each_day_what_that_day_says_alone(h):
    a, b = h.seed['people'][:2]
    mine, rank = tree(among('person_ids', a)), tree(among('category_ids', h.seed['category']))
    everyone, own, weekend, dated = lines = [limit(6), limit(4, who=mine), limit(1, weekdays=[5, 6]),
                                             limit(3, who=rank, starts_on='2026-10-07', ends_on='2026-10-09')]
    approve(h, propose(h, 'workload_limit', lines, catalogue_version=2, acknowledged=[row['id'] for row in lines])['record'])
    # Another limit counts from Wednesday on.
    later = line(numbers={'max': number(5)}, starts_on='2026-10-07')
    approve(h, propose(h, 'days_in_a_row', [later], catalogue_version=2)['record'])
    # A limit for each day, which an exception lifts for three of them.
    daily = h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'day'}, exception=True)
    asked = h.command('coordinator', 'exception.create', {'policy_id': daily['id'], 'person_id': a, 'starts_on': DAYS[1], 'ends_on': DAYS[4],
                                                          'reason': 'Synthetic exception'})['record']
    h.command('approver', 'exception.approve', {'reason': 'Synthetic exception'}, asked['id'], asked['revision'])
    # A duty that runs into Monday brings Monday what holds for it.
    h.shift(h.workspace(), '2026-10-04T20:00:00+02:00', '2026-10-05T08:00:00+02:00', people=[a])
    for person in (a, b):
        assert week(h, person)['days'] == [alone(h, person, day) for day in DAYS]

    def held(person, line_id):
        return [row['day'] for row in week(h, person)['days'] if any(said['line_id'] == line_id and said['state'] == 'holds' for said in row['lines'])]
    assert held(a, own['id']) == DAYS
    assert held(b, dated['id']) == [DAYS[3], DAYS[4]] and later['id'] and held(b, later['id']) == DAYS[3:]
    assert held(b, weekend['id']) == [DAYS[0], DAYS[6]]
    lifted = [row['day'] for row in week(h, a)['days'] if any(said.get('lifted') for said in row['lines'] if said['policy_id'] == daily['id'])]
    assert lifted == DAYS[1:4]
    assert not any(said.get('lifted') for row in week(h, b)['days'] for said in row['lines'])
    for days in (0, 8):
        week(h, a, status=422, days=days)


def test_a_week_names_the_rules_that_could_not_be_worked_out_on_a_day(h, monkeypatch):
    a = h.seed['people'][0]
    approve(h, propose(h, 'workload_limit', [limit(4)], catalogue_version=2)['record'])
    from packages.domain import person_day
    from packages.domain.conditions import ScopeContextLimit

    def refuses(*_args, **_named):
        raise ScopeContextLimit('Synthetic budget')
    monkeypatch.setattr(person_day, 'holds_on_day', refuses)
    assert all('Workload limit' in {row['name'] for row in day['incomplete']} and not day['lines'] for day in week(h, a)['days'])


def test_a_week_reads_whom_each_line_is_for_as_that_day_alone_does(h, monkeypatch):
    """One read serves all seven days. It leaves the deciding line's `scope` as written: a tag by its id, not its members."""
    from apps.api.services import policies
    a, b = h.seed['people'][:2]
    tag = h.configure('tags', {'name': 'Synthetic senior', 'labels': ['people'], 'colour': 'violet'})['record']
    h.command('admin', 'tag.members', {'add': [{'kind': 'people', 'id': b}], 'reason': 'Synthetic tag'}, tag['id'], tag['revision'])
    lines = [limit(6), limit(4, who=tree(among('person_ids', tag['id']))), limit(3, who=tree(among('person_ids', a)), starts_on='2026-10-07')]
    rule = approve(h, propose(h, 'workload_limit', lines, catalogue_version=2, acknowledged=[row['id'] for row in lines])['record'])
    read, one_day = [], policies.rules_for_person

    def kept(*args, loaded=None, **named):
        answer = one_day(*args, loaded=loaded, **named)
        read.append((loaded is not None, answer))
        return answer
    monkeypatch.setattr(policies, 'rules_for_person', kept)

    def scopes(answer):
        return [row['scope'] for row in answer['rules'] if row['policy_id'] == rule['id']]
    for person in (a, b):
        read.clear()
        week(h, person)
        assert [(shared, answer['day']) for shared, answer in read] == [(True, day) for day in DAYS]
        alone_ = [scopes(h.get('coordinator', f'/api/policies/applies?person_id={person}&day={day}&partial=true')) for day in DAYS]
        assert [scopes(answer) for _, answer in read] == alone_ and all(alone_)
        named = [str(found) for found in alone_]
        assert all(tag['id'] in found and b not in found for found in named) if person == b else [a in found for found in named] == [False] * 3 + [True] * 4
