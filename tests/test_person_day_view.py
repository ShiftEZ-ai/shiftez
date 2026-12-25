"""What Which rule applies? draws for one person and one day: the number that holds, what it replaced, what is covered by
another limit, and what each kind of session needs. Precedence, "covered" and "cannot be met" come from their one judge each."""
from copy import deepcopy
from datetime import date
from itertools import product

import pytest

from packages.domain.validation import evaluate
from .test_one_reach_answer import WEEK, among, limit, number, tree
from .test_rule_catalogue_api import approve, line, propose

SUNDAY, MONDAY = date(2026, 10, 4), date(2026, 10, 5)


def view(h, person, day, role='coordinator', status=200, more='&partial=true'):
    return h.get(role, f'/api/policies/applies?person_id={person}&day={day}&view=true{more}', status=status)


def states(answer):
    return {row['line_id']: (row['state'], row['behind']) for row in answer['lines']}


def rest(hours, **fields):
    return line(numbers={'min': number(hours)}, **fields)


def test_each_line_says_whether_it_holds_was_replaced_or_has_no_effect(h):
    a, b = h.seed['people'][:2]
    mine, rank, clinic = tree(among('person_ids', a)), tree(among('category_ids', h.seed['category'])), tree(among('service_ids', h.seed['services'][0]))
    everyone, ranked, own, weekend, looser_here = lines = [
        limit(6), limit(4, who=rank), limit(5, who=mine), limit(1, weekdays=[5, 6]), limit(5, who=mine, where=clinic)]
    approve(h, propose(h, 'workload_limit', lines, catalogue_version=2, acknowledged=[row['id'] for row in lines])['record'])
    strict, short = spacing = [rest(20, who=rank), rest(8, who=mine)]
    approve(h, propose(h, 'duty_spacing', spacing, catalogue_version=2)['record'])

    answer = view(h, a, MONDAY)
    found = states(answer)
    assert found[own['id']] == ('holds', []) and weekend['id'] not in found
    # A person's own line replaces the others, also when it is looser.
    assert found[everyone['id']][0] == found[ranked['id']][0] == 'replaced' and own['id'] in found[ranked['id']][1]
    # The same number at one clinic can never decide anything beside the one everywhere; a looser rest never helps.
    assert found[looser_here['id']] == ('no_effect', [own['id']]) and found[short['id']] == ('no_effect', [strict['id']])
    assert found[strict['id']][0] == 'holds'
    assert len({row['group'] for row in answer['lines'] if row['line_id'] in {everyone['id'], ranked['id'], own['id'], looser_here['id']}}) == 1
    assert 'rules' not in answer and 'lines' not in h.get('coordinator', f'/api/policies/applies?person_id={a}&day={MONDAY}')
    assert states(view(h, b, MONDAY))[ranked['id']][0] == 'holds'
    assert states(view(h, a, date(2026, 10, 10)))[weekend['id']][0] == 'holds'


def test_the_check_says_the_same_without_the_lines_that_have_no_effect(h):
    a = h.seed['people'][0]
    mine, (clinic, other) = tree(among('person_ids', a)), [tree(among('service_ids', service)) for service in h.seed['services'][:2]]
    lines = [limit(1), limit(2, where=clinic), limit(2, where=other), limit(3, who=mine, where=other)]
    spacing = [rest(20), rest(8, who=mine), rest(12, who=tree(among('category_ids', h.seed['category'])))]
    records = [approve(h, propose(h, entry, rows, catalogue_version=2)['record']) for entry, rows in (('workload_limit', lines), ('duty_spacing', spacing))]
    found = states(view(h, a, MONDAY))
    idle = {line_id for line_id, (state, _) in found.items() if state == 'no_effect'}
    # Two at a clinic decide nothing beside one a week. The person's own number replaces a clinic's: an exception is never covered.
    assert idle == {lines[1]['id'], spacing[1]['id'], spacing[2]['id']}
    assert found[lines[2]['id']] == ('replaced', [lines[3]['id']]) and found[lines[3]['id']] == ('holds', [])
    w = h.shift(h.workspace(), people=[a])['workspace']
    data = h.snapshot(w)
    less = deepcopy(data)
    for policy in less['policies']:
        rule = policy['definition']['rule']
        rule['lines'] = [row for row in rule.get('lines') or [] if row['id'] not in idle]
    first = data['shifts'][0]

    def broken(source, starts):
        shifts = [{**first, 'id': f'{first["id"][:-2]}{n:02d}', 'start': f'2026-10-{day:02d}T{hour:02d}:00:00+02:00', 'end': f'2026-10-{day:02d}T{hour + 4:02d}:00:00+02:00',
                   'participants': [{**p, 'start': f'2026-10-{day:02d}T{hour:02d}:00:00+02:00', 'end': f'2026-10-{day:02d}T{hour + 4:02d}:00:00+02:00'} for p in first['participants']]}
                  for n, (day, hour) in enumerate(starts)]
        rota = {**source, 'shifts': shifts, 'focus_ids': [shift['id'] for shift in shifts]}
        return {f['rule_id'] for f in evaluate(rota)['findings'] if f.get('rule_id') in {record['id'] for record in records} and f.get('person_id') == a}
    seen = set()
    for second in product((4, 5, 6), (13, 18)):
        with_all = broken(data, [(4, 8), second])
        assert with_all == broken(less, [(4, 8), second]), second
        seen |= with_all
    assert seen == {record['id'] for record in records}  # both rules were broken somewhere


def test_a_session_shows_what_each_rank_needs_and_what_cannot_be_met(h):
    a, clinic, rank = h.seed['people'][0], h.seed['services'][0], among('category_ids', h.seed['category'])
    lines = [line(numbers={'min': number(1), 'max': number(2)}), line(numbers={'min': number(1)}, who=tree(rank)),
             line(numbers={'min': number(3)}, where=tree(among('service_ids', clinic)), weekdays=[0])]
    approve(h, propose(h, 'people_per_session', lines, catalogue_version=2)['record'])
    w = h.shift(h.workspace(), people=[])['workspace']
    h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[])
    [sunday], [monday] = (view(h, a, day)['sessions'] for day in (SUNDAY, MONDAY))
    assert (sunday['min'], sunday['max'], sunday['impossible']) == (1, 2, False) and sunday['service_ids'] == [clinic]
    assert [(group['min'], group['who'][0]['values']) for group in sunday['groups']] == [(1, [h.seed['category']])]
    assert (monday['min'], monday['max'], monday['impossible']) == (3, 2, True)
    assert {row['line_id'] for row in monday['lines']} == {row['id'] for row in lines}
    assert not {row['line_id'] for row in view(h, a, MONDAY)['lines']} & {row['id'] for row in lines}  # not about one person


@pytest.mark.parametrize('role,status', [('coordinator', 200), ('approver', 200), ('auditor', 200), ('staff', 403)])
def test_who_may_read_the_view_does_not_change(h, role, status):
    a = h.seed['people'][0]
    view(h, a, MONDAY, role, status)
    h.get(role, f'/api/policies/applies?person_id={a}&day={MONDAY}', status=status)


def test_a_private_draft_shows_neither_its_sessions_nor_its_nights(h):
    person = h.seed['people'][0]
    fridays = limit(5, weekdays=[4])
    approve(h, propose(h, 'workload_limit', [fridays], catalogue_version=2)['record'])
    private = h.command('coordinator', 'workspace.create', {'name': 'Synthetic private draft', 'starts_on': '2026-10-18', 'ends_on': '2026-10-25',
                                                            'visibility': 'private', 'purpose': 'sandbox'})['workspace']
    h.shift(private, '2026-10-22T23:00:00+02:00', '2026-10-23T02:00:00+02:00', people=[])
    owner, other = (view(h, person, date(2026, 10, 22), role) for role in ('coordinator', 'approver'))
    assert len(owner['sessions']) == 1 and fridays['id'] in states(owner)
    assert other['sessions'] == [] and fridays['id'] not in states(other)


def test_an_advice_from_a_day_never_takes_a_mandatory_limit_away(h):
    """Everyone at most 2 (mandatory, all dates), a rank 3 as advice from a day, a person 4 without a strength: the 2 holds before and after."""
    a = h.seed['people'][0]
    everyone = line(numbers={'max': number(2)}, **WEEK)
    ranked = line(numbers={'max': number(3, 'high')}, who=tree(among('category_ids', h.seed['category'])), starts_on='2026-10-05', **WEEK)
    blank = line(numbers={'max': {'value': 4, 'level': None}}, who=tree(among('person_ids', a)), **WEEK)
    approve(h, propose(h, 'workload_limit', [everyone, ranked, blank], catalogue_version=2, acknowledged=[row['id'] for row in (everyone, ranked, blank)])['record'])
    for day in (date(2026, 10, 4), date(2026, 10, 5), date(2026, 10, 12)):
        [row] = [row for row in view(h, a, day)['lines'] if row['line_id'] == everyone['id']]
        assert (row['state'], row['severity']) == ('holds', 'mandatory'), day


def test_a_line_that_lifts_a_tighter_one_is_never_without_effect(h):
    """Everyone at most 1 at a clinic, a person at most 4 there, everyone at most 3 everywhere: the 4 decides nothing itself, but it
    is what lifts the 1."""
    a, b = h.seed['people'][:2]
    clinic = tree(among('service_ids', h.seed['services'][0]))
    here, lifted, everywhere = lines = [limit(1, where=clinic), limit(4, who=tree(among('person_ids', a)), where=clinic), limit(3)]
    approve(h, propose(h, 'workload_limit', lines, catalogue_version=2, acknowledged=[row['id'] for row in lines])['record'])
    found = states(view(h, a, MONDAY))
    assert found[everywhere['id']][0] == 'holds' and found[here['id']] == ('replaced', [lifted['id']])
    assert found[lifted['id']][0] == 'holds'
    other = states(view(h, b, MONDAY))
    assert other[here['id']][0] == other[everywhere['id']][0] == 'holds' and lifted['id'] not in other


def test_a_used_up_budget_never_calls_a_line_replaced_or_covered_by_guess(h, monkeypatch):
    """Whatever the budget: what the view says is what it says with a large one, and a rule that is not whole is named."""
    person, clinic = h.seed['people'][0], h.seed['services'][0]
    own = tree(among('person_ids', person))
    lines = [limit(6), limit(4, who=tree(among('category_ids', h.seed['category']))), limit(5, who=own),
             limit(9, who=own, where=tree(among('service_ids', clinic)))]
    made = approve(h, propose(h, 'workload_limit', lines, catalogue_version=2)['record'])

    def answer(budget):
        monkeypatch.setattr('packages.domain.quotas.MAX_SUBJECT_CONTEXTS', budget)
        found = view(h, person, MONDAY)
        rules = {}
        for row in found['lines']:
            rules.setdefault(row['policy_id'], []).append((row['line_id'], row['state'], row['behind'], row['rule']))
        return rules, {row['policy_id'] for row in found['incomplete']}

    whole, none = answer(65536)
    assert none == set() and {row[1] for rows in whole.values() for row in rows} >= {'holds', 'replaced', 'no_effect'}
    enough = next(budget for budget in range(400) if not answer(budget)[1])
    assert enough > len(lines)
    for budget in range(enough):
        found, unsettled = answer(budget)
        assert unsettled and all(found.get(rule) == rows or rule in unsettled for rule, rows in whole.items())
        assert all(row in whole[rule] or rule in unsettled and row[1] == 'holds' for rule, rows in found.items() for row in rows)
        assert all(row[1] == 'holds' for rule in unsettled for row in found.get(rule, []) if rule == made['id'])
    monkeypatch.setattr('packages.domain.quotas.MAX_SUBJECT_CONTEXTS', enough - 1)
    view(h, person, MONDAY, status=422, more='')  # who did not ask for a part is refused
