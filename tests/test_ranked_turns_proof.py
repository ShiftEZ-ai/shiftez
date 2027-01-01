"""The independent ranked fair turn proof (issue 3851 review): what it may change and what it must hold.

Synthetic trainees A (first tier) and B (second tier) on the golden supervision fixture; rules are injected into the
snapshot (writes stay off). The proof compares the observed roster with the whole scheduling model: lead and overtime
flags stay free like any other choice, every dormant shortfall and earlier priority is held, a chosen selection is
proved within its launch, an unknown answer is never "no counted places", and only effective lines need a report.
"""
from copy import deepcopy
from datetime import date, timedelta
from time import monotonic
from uuid import uuid4

import pytest

from packages.contracts.schemas import RANKED_TURNS, PolicyDefinition
from packages.domain.cp_sat import generate
from packages.domain.quotas import quota_context_bounds
from packages.domain.ranked_turns import requires_ranked_solver
from packages.domain.validation import evaluate, prepare_draft_type_safety
from packages.domain.weekly_rounds import verified_rounds
from tests.golden_checks import feasible, place
from tests.scheduler_departments import apply
from tests.test_ranked_turns_solver import named, ranked_rule, saved_links, supervision, three_duties  # noqa: F401


def rule(data, definition, **extra):
    return {'id': str(uuid4()), 'name': 'Synthetic rule', 'department_id': data['workspace']['department_id'],
            'status': 'active', 'active': True, 'starts_on': None, 'ends_on': None, 'revision': 1,
            'definition': PolicyDefinition.model_validate(definition).model_dump(mode='json'), **extra}


def one_seat(supervision, *, lead=False):
    """One editable one-seat duty (no supervision) counted by a duties line: A in the first tier, B in the second."""
    data, _, (a, b, c, d) = three_duties(supervision)
    duty = data['shifts'][0]
    data['shifts'], data['focus_ids'] = [duty], [duty['id']]
    for definition in (data['types'][duty['assignment_type_id']]['definition'], duty['type_snapshot']['definition']):
        definition.pop('supervision', None)
        definition['requirements'][0].update(minimum=1, maximum=1)
        if lead:
            definition['lead'] = {'minimum': 1, 'maximum': 1, 'capability_ids': [], 'category_ids': []}
    data['policies'] = [rule(data, {'severity': 'mandatory', 'rule': {
        'kind': 'balance_goal', 'metric': 'duties', 'service_ids': list(duty['service_ids']), 'aim': RANKED_TURNS,
        'turn_period': 'rota', 'history_length': 0, 'tiers': [named([a]), named([b])]}})]
    return data, duty, a, b


def decision(check):
    report = check['ranked_turns']
    return report['decision'], report['reason']


def test_an_older_draft_keeps_ranked_proof_on_stricter_duty_type_safety(supervision):
    """The new and older #5315 ranked rows agree between auto-schedule and the check."""
    data, duty, a, b = one_seat(supervision)
    place(data, duty['id'], [a])

    new = generate(deepcopy(data), 10, deterministic=True)
    new_draft = apply(data, new)
    new_check = evaluate(new_draft)
    assert new['status'] == 'candidate_feasible'
    assert (new['validation']['ranked_turns']['decision'], new['validation']['ranked_turns']['reason']) == \
        (decision(new_check)) == ('proven', 'OPTIMAL')
    assert new_check['valid']

    issued = deepcopy(duty['type_snapshot']['definition'])
    issued['requirements'][0].update(minimum=0, maximum=1)
    current = deepcopy(issued)
    current['requirements'][0]['minimum'] = 1
    duty['type_snapshot']['definition'] = issued
    typ = data['types'][duty['assignment_type_id']]
    typ['definition'] = current
    typ['revision'] = duty['type_revision'] + 1
    data['_draft_type_safety'] = prepare_draft_type_safety(data, data['shifts'])

    old = generate(data, 10, deterministic=True)
    old_draft = feasible(data, old)
    old_check = evaluate(old_draft)
    assert (old['validation']['ranked_turns']['decision'], old['validation']['ranked_turns']['reason']) == \
        (decision(old_check)) == ('proven', 'OPTIMAL')
    assert old_check['valid']

    worse = deepcopy(old_draft)
    place(worse, duty['id'], [b])
    refused = evaluate(worse)
    assert not refused['valid'] and decision(refused) == ('avoidable', 'OPTIMAL')


def test_a_booked_lead_flag_never_hides_a_better_order(supervision):
    """B (second tier) leads the only seat; A (first tier) could lead it. Pinning B's lead flag in the comparison
    would force B to attend and call the worse order optimal."""
    data, duty, a, b = one_seat(supervision, lead=True)
    place(data, duty['id'], [{'person_id': b, 'team_lead': True}])
    assert decision(evaluate(data)) == ('avoidable', 'OPTIMAL')
    place(data, duty['id'], [{'person_id': a, 'team_lead': True}])  # control: the first tier leads
    assert decision(evaluate(data)) == ('proven', 'OPTIMAL')


def test_a_mandatory_minimum_the_roster_meets_is_never_traded_for_a_better_order(supervision):
    """B needs the only place for a mandatory minimum of one duty. Replacing B with A would open a shortfall the
    roster does not have: that is not a better legal order, so B's place is proven."""
    data, duty, a, b = one_seat(supervision)
    place(data, duty['id'], [b])
    assert decision(evaluate(data)) == ('avoidable', 'OPTIMAL')  # control: without the minimum A should take it
    quota = rule(data, {'severity': 'mandatory', 'scope': {'person_id': b}, 'rule': {
        'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1,
        'starts_on': str(data['workspace']['starts_on']), 'ends_on': str(data['workspace']['ends_on'])}})
    data['policies'].append(quota)
    # The snapshot holds the whole synthetic block, which has no publications.
    start, end = quota_context_bounds(quota, data['organisation']['timezone'])
    data['quota_context'] = {'start': start.isoformat(), 'end': end.isoformat(), 'complete': True, 'publications': []}
    check = evaluate(data)
    errors = [(f['code'], f.get('message')) for f in check['findings'] if f['severity'] == 'error']
    assert decision(check) == ('proven', 'OPTIMAL') and not errors, (decision(check), errors)
    assert verified_rounds(data, check)


def test_a_selection_is_proved_within_what_its_launch_could_change(supervision):
    """Fill-gaps kept B's saved link on the first duty and chose A for the other two. Against the whole rota, A could
    also take the first duty; within the launch (kept work fixed, only the chosen duties editable) it could not."""
    data, supervisor, (a, b, c, d) = three_duties(supervision)
    data['policies'] = [ranked_rule(data, supervisor, [[a], [b]])]
    first, second, third = data['shifts']
    saved_links(data, supervisor, [b])
    current = deepcopy(data)
    launch = {**deepcopy(data), 'generation_options': {'mode': 'fill_gaps'},
              'generation_session_ids': [second['id'], third['id']]}
    for duty in (second, third):
        place(data, duty['id'], [{'person_id': supervisor, 'participation': 'supervisor', 'fixed': True},
                                 {'person_id': a, 'supervisor_person_id': supervisor}])
    assert decision(evaluate(data)) == ('avoidable', 'OPTIMAL')
    assert decision(evaluate({**data, '_round_launch': (launch, current, set())})) == ('proven', 'OPTIMAL')


def test_an_unanswered_proof_stays_unknown_even_on_an_empty_rota(supervision):
    """No place is booked yet, but A and B could each take one: a proof that ran out of time has not shown that no
    place counts, so it is never accepted as not applicable."""
    data, duty, a, b = one_seat(supervision)
    place(data, duty['id'], [])
    expired = evaluate({**data, '_round_deadline': monotonic() - 1})
    assert decision(expired) == ('unverified', 'UNKNOWN') and not verified_rounds(data, expired)
    answered = evaluate(data)
    assert answered['ranked_turns']['decision'] != 'not_applicable'


def test_only_a_line_in_effect_for_this_rota_needs_a_report(supervision):
    data, duty, a, b = one_seat(supervision)
    place(data, duty['id'], [a])
    assert requires_ranked_solver(data)
    after = (date.fromisoformat(str(data['workspace']['ends_on'])) + timedelta(days=30)).isoformat()
    for dates in ({'starts_on': after}, {'ends_on': '2000-01-01'}):
        dated = {**data, 'policies': [{**data['policies'][0], **dates}]}
        check = evaluate(dated)
        assert not requires_ranked_solver(dated) and 'ranked_turns' not in check
        assert verified_rounds(dated, check)  # nothing asks for a report nobody makes


def test_an_order_no_choice_can_change_is_proven_without_a_solver_status(supervision):
    """Every counted place is on a locked duty: the order is what the roster shows. It is proven, but no CP-SAT status
    is claimed for a solve that never ran."""
    data, duty, a, b = one_seat(supervision)
    place(data, duty['id'], [b])
    duty['locked'] = True
    assert decision(evaluate(data)) == ('proven', 'no_choices')


def test_the_migration_proof_selects_the_engine_dispatch_selects(supervision):
    """A ranked line moves a legacy-engine request to the constraint scheduler (generation.effective_engine); the
    migration proof compares the same engine under both labels instead of running the legacy engine on it."""
    from packages.domain.rule_migration_proof import _solve
    data, duty, a, b = one_seat(supervision)
    place(data, duty['id'], [])
    proof = _solve(data, deepcopy(data), seconds=5)
    assert proof['greedy']['effective_engine'] == 'cp_sat'
    assert {k: v for k, v in proof['greedy'].items() if k != 'effective_engine'} == proof['cp_sat']


def test_fill_gaps_keeps_a_saved_named_supervisor_a_ranked_line_counts(supervision):
    """Re-linking A from Y to X would give A a turn with X. The rule never does that: the saved link is whatever the
    same run without the rule leaves (both supervisors are equal to it, so that run may itself name either)."""
    from tests.golden_checks import feasible
    from packages.domain.cp_sat import generate
    data, x, (a, b, c, d) = three_duties(supervision)
    y = c
    duty = data['shifts'][0]
    data['shifts'], data['focus_ids'] = [duty], [duty['id']]
    data['people'][y] = {**data['people'][x], 'id': y}
    for table in ('memberships', 'eligibilities', 'grants'):
        data[table] = [r for r in data[table] if r['person_id'] != y] + [
            {**r, 'id': str(uuid4()), 'person_id': y} for r in data[table] if r['person_id'] == x]
    for definition in (data['types'][duty['assignment_type_id']]['definition'], duty['type_snapshot']['definition']):
        definition['requirements'][0].update(minimum=3, maximum=3)
    place(data, duty['id'], [{'person_id': x, 'participation': 'supervisor', 'fixed': True},
                             {'person_id': y, 'participation': 'supervisor', 'fixed': True},
                             {'person_id': a, 'supervisor_person_id': y}])
    data['generation_options'] = {'mode': 'fill_gaps'}
    kept = []
    for policies in ([], [ranked_rule(data, x, [[a]])]):
        data['policies'] = policies
        draft = feasible(data, generate(data, 10, deterministic=True))
        kept.extend(p['supervisor_person_id'] for s in draft['shifts'] for p in s['participants'] if p['person_id'] == a)
    assert len(kept) == 2 and kept[0] == kept[1]


def test_each_place_shows_the_rank_in_force_when_that_person_starts(supervision):
    """An overnight duty that crosses B's rank change: B joins after midnight, under the new rank. The place shows
    that rank (the interval B's tier is read over), never the rank at the duty's own start."""
    from datetime import datetime, time
    from zoneinfo import ZoneInfo
    from packages.domain.ranked_turns import ranked_goals, ranked_report
    from tests.golden_checks import retime
    data, duty, a, b = one_seat(supervision)
    zone, department = ZoneInfo(data['organisation']['timezone']), data['workspace']['department_id']
    day = datetime.fromisoformat(duty['start']).astimezone(zone).date()
    start = datetime.combine(day, time(22), zone)
    retime(data, duty['id'], start.isoformat())
    duty['end'] = (start + timedelta(hours=8)).isoformat()
    joined = datetime.combine(day + timedelta(days=1), time(1), zone).isoformat()
    place(data, duty['id'], [{'person_id': b, 'start': joined, 'end': duty['end']}])
    change, later_rank = (day + timedelta(days=1)).isoformat(), str(uuid4())
    mine = [r for r in data['memberships'] if r['person_id'] == b and r['department_id'] == department]
    assert mine
    for row in mine:
        row['ends_on'] = change
    data['memberships'].append({**mine[0], 'id': str(uuid4()), 'category_id': later_rank, 'starts_on': change,
                                'ends_on': None})
    at_duty_start = {r['category_id'] for r in mine if str(r['starts_on']) <= day.isoformat() < change}
    assert at_duty_start and later_rank not in at_duty_start  # control: the duty starts under the earlier rank
    report = ranked_report(data, data['shifts'], ranked_goals(data), data['policies'], lambda *a, **k: None,
                           lambda: None, proof={'eligible': {}, 'values': {}})
    [link] = [link for row in report['rows'] if row['person_id'] == b for link in row['links']]
    assert link['rank_category_id'] == later_rank, (link, at_duty_start)


def test_a_rota_without_a_ranked_line_never_groups_or_compiles_one(supervision, monkeypatch):
    """Every check asks for ranked lines, so a rota with none must not pay for expanding them; nor does the weekly
    round proof compile them, whose result never reads them."""
    from copy import deepcopy
    from packages.domain import ranked_turns, weekly_rounds
    from tests.test_ranked_turns_only_who import stored
    data, supervisor, (a, b, c, d) = three_duties(supervision)
    data['policies'] = []
    ranked = ranked_rule(data, supervisor, [[a, b], [c], [d]])
    grouped, real = [], ranked_turns.goal_groups
    monkeypatch.setattr(ranked_turns, 'goal_groups', lambda *args, **kw: grouped.append(1) or real(*args, **kw))
    assert 'ranked_turns' not in evaluate(data) and not grouped
    assert evaluate({**data, 'policies': [ranked]})['ranked_turns'] and grouped  # control
    weekly = stored(supervision, 'Allocation order')
    [line] = weekly['definition']['rule']['lines']
    line['numbers']['session_priority']['level'] = 'mandatory'
    line['settings'] = {'allocation_preference': {'strict_weekly_group': 1}}
    saved_links(data, supervisor, [a, b, c])
    compiled, compile_ranked = [], ranked_turns.compile_ranked
    prove = weekly_rounds._prove

    def weekly_proof(*args, **kwargs):
        monkeypatch.setattr(ranked_turns, 'compile_ranked', lambda data, shifts, editable, policies, *rest: (
            compiled.append(list(policies)) or compile_ranked(data, shifts, editable, policies, *rest)))
        try:
            return prove(*args, **kwargs)
        finally:
            monkeypatch.setattr(ranked_turns, 'compile_ranked', compile_ranked)
    monkeypatch.setattr(weekly_rounds, '_prove', weekly_proof)
    evaluate({**deepcopy(data), 'policies': [weekly, ranked]})
    assert compiled and not any(compiled)


@pytest.mark.parametrize('damage', [
    lambda r: r.pop('rows'), lambda r: r.pop('pools'), lambda r: r.update(rows=[{'person_id': 'x'}]),
    lambda r: r.update(values={'ranked_tier:1': 'none'}), lambda r: r.update(unknown=1)])
def test_a_report_that_is_not_a_ranked_turn_report_never_clears(supervision, damage):
    from copy import deepcopy
    from packages.domain.cp_sat import generate
    from packages.domain.weekly_rounds import current_round_proof, strict_order_words
    from tests.scheduler_departments import apply
    data, supervisor, (a, b, c, d) = three_duties(supervision)
    data['policies'] = [ranked_rule(data, supervisor, [[a, b], [c], [d]])]
    data['fingerprint'] = 'current'
    draft = apply(data, generate(data, 10, deterministic=True))
    check = evaluate(draft)
    assert current_round_proof(draft, check)
    broken = deepcopy(check)
    damage(broken['ranked_turns'])
    assert not current_round_proof(draft, broken)
    assert strict_order_words(draft) == 'ranked fair turns'  # what a refusal names: the order in effect here


def test_a_review_blocked_by_ranked_turns_names_them(supervision):
    from apps.api.errors import Problem
    from apps.api.services.planning import require_verified_rounds
    from tests.test_ranked_turns_only_who import stored
    data, supervisor, (a, b, c, d) = three_duties(supervision)
    ranked = ranked_rule(data, supervisor, [[a, b], [c], [d]])
    weekly = stored(supervision, 'Allocation order')
    [line] = weekly['definition']['rule']['lines']
    line['numbers']['session_priority']['level'] = 'mandatory'
    line['settings'] = {'allocation_preference': {'strict_weekly_group': 1}}
    for policies, words in (([ranked], 'ranked fair turns'), ([weekly], 'weekly trainee rounds'),
                            ([weekly, ranked], 'weekly trainee rounds and ranked fair turns')):
        with pytest.raises(Problem) as refused:
            require_verified_rounds({**data, 'policies': policies}, {'findings': []})
        assert refused.value.code == 'CHECK_NOT_CURRENT'
        assert refused.value.message == f'Check and resolve {words} before review or publication.'
