"""Ranked fair turns reuse the Fair share counting units, periods and history (issue 3851).

The first group pins what the existing rule contract already offers and where it
stops, so the strict aim extends one model instead of adding a parallel one.
"""
import pytest
from pydantic import ValidationError

from packages.contracts.schemas import RANKED_TURNS, PolicyDefinition
from packages.domain import fairness
from packages.domain.ranked_turns import compare, stage_values, tier_losses, turn_levels
from packages.domain.validation import scope_matches
from tests.test_rule_conditions import OCT, SEPT, SHIFT, data, line, tree

SUPERVISOR, CLINIC_A, CLINIC_B = ('00000000-0000-4000-8000-0000000003a1', '00000000-0000-4000-8000-0000000003a2',
                                  '00000000-0000-4000-8000-0000000003a3')
NAMED = {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [SUPERVISOR]}]}
LINKS = {'kind': 'balance_goal', 'metric': 'pair_exposure', 'pairing': 'supervised', 'partners': NAMED}
DUTIES = {'kind': 'balance_goal', 'metric': 'duties', 'service_ids': [CLINIC_A, CLINIC_B]}


def check(severity, rule, **context):
    return PolicyDefinition.model_validate({'severity': severity, 'rule': rule}, context=context)


def refused(severity, rule, **context):
    with pytest.raises(ValidationError) as error:
        check(severity, rule, **context)
    return str(error.value)


def test_existing_units_periods_and_history_are_advisory_fair_share_settings():
    check('advisory', {**LINKS, 'aim': 'min_per_pair', 'amount': 1})
    for period in ({'period': 'block'}, {'period': 'rolling', 'period_days': 84},
                   {'period': 'rolling', 'period_months': 6}, {'period': 'all_history'},
                   {'period': 'since', 'starts_on': '2026-01-05'}):
        check('advisory', {**DUTIES, 'aim': 'equal_share', **period})
    assert 'advisory' in refused('mandatory', {**LINKS, 'aim': 'min_per_pair', 'amount': 1})
    assert 'advisory' in refused('mandatory', {**DUTIES, 'aim': 'equal_share'})


def test_supervised_links_are_ledgered_per_named_partner_and_duties_once_per_service_group():
    assert fairness.keys_for(LINKS) == ['supervised']
    assert fairness.keys_for(DUTIES) == ['duties|service:' + CLINIC_A, 'duties|service:' + CLINIC_B]
    # One duty at both selected clinics is counted once by the evaluator's duty filter.
    duty = {'assignment_type_id': 'T', 'service_ids': [CLINIC_A, CLINIC_B]}
    assert fairness.counts(DUTIES, duty) is True
    assert fairness.counts(DUTIES, {**duty, 'service_ids': ['elsewhere']}) is False


def test_candidate_conditions_read_the_rank_in_force_at_duty_time():
    first_rank = {'conditions': tree(line('category_ids', 'R1'))}
    assert scope_matches(data(), first_rank, 'p', SHIFT, *SEPT)
    assert not scope_matches(data(), first_rank, 'p', SHIFT, *OCT)


def test_gap_no_strict_candidate_order_exists_before_ranked_fair_turns():
    # Preferred people ranks candidates only as an advisory score.
    named = {'kind': 'allocation_preference', 'priority': 10, 'supervisor_ids': [SUPERVISOR]}
    check('advisory', named)
    assert 'Allocation order' in refused('mandatory', named)
    # Mandatory Allocation order ranks places and refuses supervisor filters; that stays unchanged.
    order = {'kind': 'allocation_preference', 'priority': 0, 'session_priority': 5}
    check('mandatory', order, resolved_catalogue_line=True)
    assert 'independently of the supervisor' in refused(
        'mandatory', {**order, 'supervisor_ids': [SUPERVISOR]}, resolved_catalogue_line=True)
    # The lead-turn tie-break is limited to lead turns.
    assert 'Lead turns' in refused('advisory', {**DUTIES, 'aim': 'least_used_lead'})


WEEK = {'turn_period': 'week', 'history_length': 28, 'history_unit': 'days'}


def ranked(rule=None, **definition):
    tiers = [{'match': 'all', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': ['R1']}]}]
    return check('mandatory', {**DUTIES, 'aim': RANKED_TURNS, 'tiers': tiers, **WEEK, **(rule or {})}, **definition)


def test_ranked_fair_turns_have_their_own_turn_period_and_history_and_round_trip():
    stored = ranked().model_dump(mode='json')['rule']
    assert {key: stored[key] for key in WEEK} == WEEK and stored['period'] == 'rota'
    assert PolicyDefinition.model_validate({'severity': 'mandatory', 'rule': stored}).model_dump(mode='json')['rule'] == stored
    for settings in ({'turn_period': 'month', 'history_length': 0, 'history_unit': None},
                     {'turn_period': 'rota', 'history_length': 12, 'history_unit': 'weeks'},
                     {'turn_period': 'week', 'history_length': 3, 'history_unit': 'months'}):
        ranked(settings)
    errors = [refused('mandatory', {**DUTIES, 'aim': RANKED_TURNS, 'tiers': [NAMED], **WEEK, **change})
              for change in ({'period': 'rolling', 'period_days': 84}, {'period': 'block'}, {'turn_period': None},
                             {'history_length': None}, {'history_unit': None}, {'history_length': 0},
                             {'history_length': 13, 'history_unit': 'months'})]
    assert all('urn period' in error or 'istory' in error or 'window' in error for error in errors), errors
    # The weighted aims never take the strict settings, and keep their own window and distribution period.
    assert 'Only ranked' in refused('advisory', {**DUTIES, 'aim': 'equal_share', 'turn_period': 'week'})
    assert 'Only ranked' in refused('advisory', {**DUTIES, 'aim': 'equal_share', 'history_length': 0})
    weighted = check('advisory', {**DUTIES, 'aim': 'equal_share'}).model_dump(mode='json')['rule']
    assert 'turn_period' not in weighted and weighted['period'] == 'rolling' and weighted['distribution_period'] == 'week'


def test_ranked_fair_turns_are_strict_only_and_reuse_the_fair_share_units():
    ranked()
    ranked({**LINKS, 'aim': RANKED_TURNS, 'service_ids': []})
    errors = [refused('advisory', {**DUTIES, 'aim': RANKED_TURNS, 'tiers': [NAMED], **WEEK}),
              refused('mandatory', {**DUTIES, 'aim': RANKED_TURNS, 'tiers': [], **WEEK}),
              refused('mandatory', {**DUTIES, 'aim': RANKED_TURNS, 'tiers': [NAMED], 'service_ids': [], **WEEK}),
              refused('mandatory', {**LINKS, 'aim': RANKED_TURNS, 'tiers': [NAMED], 'pairing': 'present', **WEEK}),
              refused('mandatory', {**DUTIES, 'metric': 'hours', 'aim': RANKED_TURNS, 'tiers': [NAMED], **WEEK}),
              refused('mandatory', {**DUTIES, 'aim': RANKED_TURNS, 'tiers': [NAMED], 'weight': 2, **WEEK}),
              refused('mandatory', {**DUTIES, 'aim': RANKED_TURNS, 'tiers': [NAMED], 'amount': 3, **WEEK}),
              refused('advisory', {**DUTIES, 'aim': 'equal_share', 'tiers': [NAMED]})]
    assert all('anked fair turns' in error for error in errors), errors
    for strength in ('off', 'high'):
        with pytest.raises(ValidationError, match='strict order'):
            PolicyDefinition.model_validate({'severity': 'mandatory', 'strength': strength,
                                             'rule': {**DUTIES, 'aim': RANKED_TURNS, 'tiers': [NAMED], **WEEK}})
    with pytest.raises(ValidationError, match='cannot filter on: service_ids'):
        check('mandatory', {**DUTIES, 'aim': RANKED_TURNS, **WEEK, 'tiers': [
            {'match': 'all', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': [CLINIC_A]}]}]})
    # Every existing aim keeps its advisory-only contract.
    assert 'advisory' in refused('mandatory', {**DUTIES, 'aim': 'equal_share'})


def vector(rows, totals, tiers=3):
    """rows: (pool, shift, person, tier); totals: (tier, pool, person) -> (prior, turns)."""
    return stage_values(tier_losses(rows, tiers), turn_levels(
        {key: {'prior': prior, 'earlier': 0, 'turns': turns} for key, (prior, turns) in totals.items()}))


def plan(assigned, tiers, priors=None, eligible=None):
    rows = [('pool', f'duty{n}', pid, tiers.get(pid)) for n, pid in enumerate(assigned)]
    people = eligible or [pid for pid in tiers if tiers[pid]]
    totals = {(tiers[pid], 'pool', pid): ((priors or {}).get(pid, 0), assigned.count(pid))
              for pid in people if tiers[pid]}
    return vector(rows, totals)


def test_three_opportunities_split_two_and_one_in_the_first_tier_before_any_lower_tier():
    tiers = {'A': 1, 'B': 1, 'C': 2, 'D': 3}
    best = plan(['A', 'B', 'A'], tiers)
    assert compare(best, plan(['B', 'A', 'B'], tiers)) == 0  # equal history: equivalent choices
    for worse in (['A', 'A', 'A'], ['A', 'B', 'C'], ['C', 'D', 'A'], ['A', 'B', 'D']):
        assert compare(best, plan(worse, tiers)) < 0, worse


def test_unequal_history_serves_the_least_served_before_a_free_repeat():
    tiers = {'A': 1, 'B': 1}
    priors = {'A': 2}
    assert compare(plan(['B', 'B'], tiers, priors), plan(['A', 'B'], tiers, priors)) < 0
    assert compare(plan(['A', 'B'], tiers, priors), plan(['A', 'A'], tiers, priors)) < 0
    # Once both have the same number of turns, the next one is a free repeat for either.
    assert compare(plan(['B', 'B', 'A'], tiers, priors), plan(['B', 'B', 'B'], tiers, priors)) == 0


def test_every_tier_count_precedes_any_fairness_even_when_it_unbalances_the_first_tier():
    # A takes every first-tier place so that the second place stays in tier 2. Interleaving
    # first-tier fairness before the tier-2 count would let B take it and push C's place to D.
    tiers = {'A': 1, 'B': 1, 'C': 2, 'D': 3}
    counts_first = vector([('pool', 'd1', 'A', 1), ('pool', 'd2', 'A', 1), ('pool', 'd3', 'C', 2)],
                          {(1, 'pool', 'A'): (0, 2), (1, 'pool', 'B'): (0, 0), (2, 'pool', 'C'): (0, 1)})
    fair_first = vector([('pool', 'd1', 'A', 1), ('pool', 'd2', 'B', 1), ('pool', 'd3', 'D', 3)],
                        {(1, 'pool', 'A'): (0, 1), (1, 'pool', 'B'): (0, 1), (2, 'pool', 'C'): (0, 0)})
    assert tiers and compare(counts_first, fair_first) < 0


def test_unknown_history_is_reported_as_unknown_and_ordered_as_no_earlier_turns():
    # The search orders an unknown count as zero; the report and proof then refuse to call it proven.
    assert turn_levels({(1, 'pool', 'A'): {'prior': None, 'earlier': 0, 'turns': 1},
                        (1, 'pool', 'B'): {'prior': 0, 'earlier': None, 'turns': 1}}) == {(1, 1): 2}
