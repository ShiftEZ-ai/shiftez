"""A quota without an end, for a person whose rank changes near the rota: the quota page, a new rota and a check answered HTTP 500.

A rule's copies then carry the copy that is read in their place (`_read_as`). Each counted window was marked with its whole
period on the outer copy alone, so the copy that is read kept the rule's own dates: no end (TypeError), or a year in place of a
week (a mandatory minimum of two checked as one)."""
import copy
from datetime import date

import pytest

from packages.domain import quotas
from packages.domain.conditions import active_rules, read_for
from packages.domain.cp_sat import generate
from packages.domain.quotas import applicable_policies, period_bounds, quota_context_bounds
from packages.domain.time import local_midnight
from packages.domain.validation import evaluate
from packages.contracts.schemas import PolicyDefinition

from .test_blank_dated import DEPARTMENT, WHO, on, uid, world

SESSION_BASES = ['countable_session_days', 'eligible_duty_days']
WEEKS = [(on(0), on(7)), (on(7), on(14)), (on(14), on(21)), (on(21), on(28))]
WINDOWS = {'calendar_week': {}, 'fixed': {'window_days': 7}, 'rolling': {'window_days': 7}}
PROMOTED = 10  # the day on which the person's rank changes, inside the second week


def block(basis='countable_session_days', alignment='calendar_week', repeat=True, **changes):
    return {'starts_on': '2027-01-04', 'ends_on': None if repeat else '2027-12-27', 'repeat': repeat, 'metric': 'duties',
            'window_alignment': alignment, 'proration_basis': basis, **WINDOWS[alignment], **changes}


def line(name, who, settings, numbers, **dates):
    return {'id': uid(name), 'who': who, 'settings': {'block_quota': settings}, **dates,
            'numbers': {key: {'value': value, 'level': level} for key, (value, level) in numbers.items()}}


def catalogue(*lines):
    return {'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2, 'on': True, 'settings': {}, 'lines': list(lines)}


def quota(*lines):
    definition = PolicyDefinition.model_validate({'rule': catalogue(*lines)}, context={'historical': True}).model_dump(mode='json')
    return {'id': uid('open-quota'), 'name': 'open quota', 'kind': 'catalogue', 'department_id': DEPARTMENT, 'status': 'active',
            'active': True, 'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition}


def ranked(settings, least='min', level='mandatory'):
    """Everybody's numbers and those of one rank, over the same period."""
    return quota(line('everyone', None, settings, {least: (2, level), 'max': (6, 'mandatory')}),
                 line('rank', WHO[2], settings, {least: (2, level), 'max': (4, 'mandatory')}))


def numbers(data, comparison):
    report = evaluate(copy.deepcopy(data))['quota_report']
    return report, [(row['starts_on'], row['ends_on'], row['amount'], row['actual']) for row in report['rows']
                    if row['comparison'] == comparison]


@pytest.mark.unit
@pytest.mark.parametrize('alignment', list(WINDOWS))
@pytest.mark.parametrize('basis', [*SESSION_BASES, 'department_days'])
def test_the_copy_that_is_read_is_marked_with_the_same_period(basis, alignment):
    data = {**world(range(0, 28, 2), rank_from=PROMOTED), 'policies': [ranked(block(basis, alignment))]}
    windows = [policy for policy in applicable_policies(data) if '_read_as' in policy]
    assert windows, 'the rank change must part the copies, or this test shows nothing'
    for policy in windows:
        read = read_for(policy)[0]
        assert None not in read['_quota_full_window']
        assert read['_quota_full_window'] == policy['_quota_full_window']
        assert quota_context_bounds(read, 'Etc/UTC') == quota_context_bounds(policy, 'Etc/UTC')


@pytest.mark.unit
@pytest.mark.parametrize('repeat', [True, False], ids=['without an end', 'with an end'])
@pytest.mark.parametrize('alignment', ['calendar_week', 'fixed'])
@pytest.mark.parametrize('basis', [*SESSION_BASES, 'department_days'])
@pytest.mark.parametrize('least,comparison,level', [('min', 'minimum', 'mandatory'), ('target', 'target', 'medium')])
def test_a_changing_rank_keeps_the_whole_weekly_number(basis, alignment, repeat, least, comparison, level):
    """Every week is planned whole, so each asks for the full two duties: no crash, and no share of a year. Each of the two
    lines holds for a part of the week of the change (three working days, then two) and asks for its part of two, rounded up."""
    data = {**world(range(0, 28, 2), rank_from=PROMOTED), 'policies': [ranked(block(basis, alignment, repeat), least, level)]}
    report, rows = numbers(data, comparison)
    assert report['complete']
    assert sorted((first, last, amount) for first, last, amount, _ in rows) == sorted(
        [(*week, 2) for week in (WEEKS[0], *WEEKS[2:])] + [(*WEEKS[1], amount) for amount in (1, 2)])


@pytest.mark.unit
def test_a_mandatory_minimum_is_not_loosened_by_a_changing_rank():
    """One duty in the last week, which asks for two, is an error, whether or not the person's rank changes before it."""
    for rank_from in (None, PROMOTED):
        for repeat in (True, False):
            data = {**world([0, 2, 7, 8, 10, 11, 14, 16, 21], rank_from=rank_from),
                    'policies': [ranked(block('department_days', repeat=repeat))]}
            checked = evaluate(copy.deepcopy(data))
            assert [(row['starts_on'], row['amount'], row['actual']) for row in checked['quota_report']['rows']
                    if row['comparison'] == 'minimum' and row['status'] == 'below_minimum'] == [(on(21), 2, 1)], (rank_from, repeat)
            assert 'error' in {found['severity'] for found in checked['findings'] if found['code'] == 'QUOTA_BELOW_MINIMUM'}


@pytest.mark.unit
@pytest.mark.parametrize('repeat', [True, False], ids=['without an end', 'with an end'])
def test_an_exact_workload_beside_a_changing_rank(repeat):
    settings = block('department_days', repeat=repeat, workload_mode='exact', proration_bounds='both', overtime='exclude')
    both = {'min': (4, 'mandatory'), 'max': (4, 'mandatory')}
    data = {**world(range(0, 28, 2), rank_from=PROMOTED), 'policies': [quota(
        line('everyone', None, settings, both), line('rank', WHO[2], settings, both))]}
    for comparison in ('minimum', 'maximum'):  # 4 × 3 / 5 and 4 × 2 / 5 are both 2, to the nearest duty
        report, rows = numbers(data, comparison)
        assert report['complete']
        assert sorted((first, amount) for first, _, amount, _ in rows) == [(on(0), 4), (on(7), 2), (on(7), 2), (on(14), 4), (on(21), 4)]


@pytest.mark.unit
@pytest.mark.parametrize('alignment', ['calendar_week', 'fixed'])
def test_a_line_with_an_end_beside_a_later_one_without(alignment):
    """Lines that follow each other count from the first to the last day of both, so the one with an end has none either."""
    data = {**world(range(28)), 'policies': [quota(
        line('first', None, block('department_days', alignment, repeat=False), {'max': (3, 'mandatory')}, ends_on=on(9)),
        line('then', None, block('department_days', 'calendar_week'), {'max': (5, 'mandatory')}, starts_on=on(9)))]}
    joined = [copy_['definition']['rule'] for copy_ in active_rules(data['policies'], context=data) if '_others' in copy_]
    assert any(rule['ends_on'] is None and not rule['repeat'] for rule in joined), 'the shape under test'
    report, rows = numbers(data, 'maximum')
    assert report['complete']
    assert rows == [(*WEEKS[0], 3, 7), (*WEEKS[1], 3, 2), (*WEEKS[1], 5, 7), (*WEEKS[2], 5, 7), (*WEEKS[3], 5, 7)]


@pytest.mark.unit
def test_fixed_periods_without_an_end_keep_their_phase_when_a_line_begins_later():
    """The rule's own first day sets where each block begins. A line from another day must not move the blocks."""
    data = {**world(range(28)), 'policies': [quota(
        line('later', None, block('department_days', 'fixed'), {'max': (6, 'mandatory')}, starts_on='2027-01-07'))]}
    assert [policy['_quota_full_window'] for policy in applicable_policies(data)] == WEEKS


def direct(rule, **row):
    return {'id': uid('direct'), 'name': 'direct', 'kind': 'block_quota', 'department_id': DEPARTMENT, 'status': 'active',
            'active': True, 'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, **row,
            'definition': {'scope': {}, 'severity': 'advisory' if rule['comparison'] == 'target' else 'mandatory', 'rule': {
                'kind': 'block_quota', 'metric': 'duties', 'amount': 4, 'assignment_type_ids': [], 'participation': [],
                'overtime': 'include', **rule}}}


@pytest.mark.unit
def test_a_department_day_target_without_an_end_uses_the_rota_as_its_period():
    """Validation refuses such a rule; one stored all the same must not stop the page. Four in 28 days, and the rota has 28."""
    rule = {'starts_on': '2027-01-04', 'ends_on': None, 'comparison': 'target', 'prorate_department_days': True,
            'reference_days': 28, 'rounding': 'nearest'}
    data = {**world(range(0, 28, 2)), 'policies': [direct(rule)]}
    [policy] = applicable_policies(data)
    assert policy['_quota_full_window'] == (on(0), on(28))
    assert numbers(data, 'target')[1] == [(on(0), on(28), 4, 14)]


@pytest.mark.unit
def test_a_changing_rank_keeps_the_fingerprint_of_a_department_day_target():
    """An adjusted target names the rule by this; without it on the copy that is read, no adjustment could be saved."""
    settings = {'starts_on': '2027-01-04', 'ends_on': '2027-12-27', 'metric': 'duties', 'prorate_department_days': True}
    limits = block('department_days')

    def fingerprints(rank_from):
        policy = quota(line('goal', None, settings, {'target': (4, 'medium')}),
                       line('everyone', None, limits, {'max': (6, 'mandatory')}),
                       line('rank', WHO[2], limits, {'max': (4, 'mandatory')}))
        report, _ = numbers({**world(range(0, 28, 2), rank_from=rank_from), 'policies': [policy]}, 'target')
        return {row['target_calculation']['rule_fingerprint'] for row in report['rows'] if row['comparison'] == 'target'}
    assert None not in fingerprints(PROMOTED)
    assert fingerprints(PROMOTED) == fingerprints(None) != set()


@pytest.mark.unit
@pytest.mark.parametrize('comparison', ['minimum', 'maximum', 'target'])
def test_dates_that_are_no_text_read_as_the_same_dates(comparison):
    rule = {'starts_on': '2027-01-04', 'ends_on': '2027-12-27', 'comparison': comparison, 'window_alignment': 'calendar_week',
            'proration_basis': 'countable_session_days'}
    dates = {'starts_on': '2027-01-05', 'ends_on': '2027-12-01'}
    text = {**world(range(0, 28, 2)), 'policies': [direct(rule, **dates)]}
    typed = {**text, 'policies': [direct(
        {**rule, 'starts_on': date(2027, 1, 4), 'ends_on': date(2027, 12, 27)}, starts_on=date(2027, 1, 5), ends_on=date(2027, 12, 1))]}
    assert applicable_policies(typed) == applicable_policies(text) != []


@pytest.mark.unit
@pytest.mark.parametrize('stored', [('2027-01-04', None), (None, on(28)), None, (date(2027, 6, 14), date(2027, 6, 21)), (on(0), on(7))])
def test_the_whole_period_always_has_two_ends(stored):
    """Half a period is never completed with the other half of another one: that would change what is shared out."""
    policy = direct({'starts_on': on(0), 'ends_on': on(7), 'comparison': 'minimum', 'proration_basis': 'countable_session_days'})
    policy['_quota_full_window'] = stored
    assert quotas.full_window(policy) == WEEKS[0]
    assert quota_context_bounds(policy, 'Etc/UTC') == (local_midnight(date(2027, 6, 14), 'Etc/UTC'), local_midnight(date(2027, 6, 21), 'Etc/UTC'))


@pytest.mark.unit
def test_a_period_without_any_end_is_undecided_and_never_met():
    policy = direct({'starts_on': on(0), 'ends_on': None, 'comparison': 'minimum', 'proration_basis': 'countable_session_days'})
    for read in (quotas.full_window, lambda p: period_bounds(p, 'Etc/UTC'), lambda p: quota_context_bounds(p, 'Etc/UTC')):
        with pytest.raises(ValueError, match='no end'):
            read(policy)
    for dates in ({}, {'quota_dates': (on(0), on(7))}):
        checked = evaluate({**world(range(0, 28, 2)), 'policies': [copy.deepcopy(policy)], **dates})
        assert not checked['quota_report']['complete']
        assert 'QUOTA_TIME_AMBIGUOUS' in {finding['code'] for finding in checked['findings']}


@pytest.mark.parametrize('least,level', [('min', 'mandatory'), ('target', 'medium')])
@pytest.mark.parametrize('basis', SESSION_BASES)
def test_auto_schedule_reaches_the_weekly_minimum_of_a_person_whose_rank_changes(basis, least, level):
    data = {**world(range(0, 28, 2), placed=False, rank_from=PROMOTED), 'policies': [ranked(block(basis), least, level)]}
    solved = generate(copy.deepcopy(data), 10)
    assert solved['status'] in {'complete', 'partial'} or solved.get('solver_status') in {'OPTIMAL', 'FEASIBLE'}, solved['status']


@pytest.mark.parametrize('basis', SESSION_BASES)
def test_the_three_requests_that_failed_answer(h, basis):
    """The real routes over a real database: a rota is made, its quotas are read, it is checked and Auto-schedule prepares it."""
    from apps.api.db import transaction
    from apps.api import models as m
    from sqlalchemy import select

    person = h.seed['people'][0]
    with transaction(h.app.state.engine) as db:
        member = db.scalars(select(m.Membership).where(m.Membership.person_id == person)).first()
        new_rank = db.scalars(select(m.Category).where(m.Category.department_id == member.department_id,
                                                       m.Category.id != member.category_id)).first()
        db.add(m.Membership(department_id=member.department_id, person_id=person, category_id=new_rank.id, starts_on=date(2026, 10, 7)))
        member.ends_on = date(2026, 10, 7)
        old_rank = member.category_id
        settings = {**block(basis), 'starts_on': '2026-01-04'}
        stored = quota(line('everyone', None, settings, {'min': (1, 'mandatory'), 'max': (6, 'mandatory')}),
                       line('rank', {'conditions': [{'field': 'category_ids', 'values': [old_rank]}]}, settings,
                            {'min': (1, 'mandatory'), 'max': (4, 'mandatory')}))
        db.add(m.Policy(department_id=member.department_id, kind='catalogue', name='Synthetic open quota', owner='Test', source='Test',
                        starts_on=date(2020, 1, 1), definition=stored['definition'], status='active',
                        created_by=h.seed['identities']['coordinator'], approved_by=h.seed['identities']['approver']))
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    made = h.workspace('Open quota beside a rank change')
    made = h.shift(made, people=[person])['workspace']
    data = h.snapshot(made)
    assert any('_read_as' in policy for policy in applicable_policies(data)), 'the rank change must part the copies'

    exported = h.get('coordinator', f"/api/workspaces/{made['id']}/quotas?format=json")
    rows = [row for row in exported['rows'] if row['person_id'] == person and row['comparison'] == 'minimum']
    assert exported['complete']
    assert ('2026-10-04', '2026-10-11', 1, 1, 'met') in {
        (row['starts_on'], row['ends_on'], row['amount'], row['actual'], row['status']) for row in rows}

    checked = h.command('coordinator', 'workspace.validate', {'reason': 'Check an open quota'}, made['id'], made['revision'])
    assert checked['validation']['quota_report']['rows']
    assert generate(copy.deepcopy(data), 5, feasibility_only=True)['status'] != 'invalid_inputs'
