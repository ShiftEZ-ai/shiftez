"""Dates relative to the duty cannot limit a rule: each one holds for every duty or for none, in the rota check and in the
solver alike. Writing one is refused with that reason; a stored one keeps every Rules read working."""
from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone

import pytest

from packages.contracts import schemas as s
from packages.contracts.schemas import CONDITION_OPERATORS, DUTY_RELATIVE_TOKENS, PolicyDefinition
from packages.domain.conditions import conditions_match
from packages.domain.cp_sat import generate
from packages.domain.validation import evaluate, finding_observations
from tests.scheduler_departments import apply
from tests.test_rule_catalogue_api import approve, line

TOKENS = sorted(DUTY_RELATIVE_TOKENS)
# What each comparison says about a duty and a range that always holds the duty's own day.
ALWAYS = {'is': True, 'within': True, 'on_or_before': True, 'on_or_after': True, 'before': False, 'after': False}


def relative(token):
    return {'kind': 'relative', 'token': token, **({'n': 3} if token.startswith('days_') else {})}


def where(token, op='within'):
    return {'match': 'all', 'conditions': [{'field': 'date', 'op': op, 'value': relative(token)}]}


def test_every_token_and_comparison_is_covered():
    assert TOKENS == ['days_after_duty', 'days_before_duty', 'duty_day', 'duty_month', 'duty_week']
    assert set(CONDITION_OPERATORS['date']) == {*ALWAYS, 'between', 'empty', 'not_empty'}


@pytest.mark.parametrize('token', TOKENS)
@pytest.mark.parametrize('week_start', [0, 6])
def test_no_comparison_ever_separates_one_day_from_another(token, week_start):
    """Two years of day and night duties, so across every week, month and year boundary."""
    data = {'organisation': {'timezone': 'Europe/London', 'week_start': week_start}}
    fixed = [relative(token), '2027-01-01']
    for offset in range(731):
        for clock in (time(8), time(23, 30)):
            start = datetime.combine(date(2026, 6, 1) + timedelta(days=offset), clock, timezone.utc)
            duty = {'id': 'duty', 'start': start.isoformat(), 'end': (start + timedelta(hours=10)).isoformat(), 'participants': [],
                    'service_ids': [], 'location_id': None, 'assignment_type_id': 'type'}
            for op, answer in ALWAYS.items():
                assert conditions_match(data, where(token, op), None, duty, None, None) is answer, (op, start)
            # Even beside a fixed date the range still reaches back to, or forward to, the duty itself.
            for pair in (fixed, fixed[::-1]):
                tree = {'conditions': [{'field': 'date', 'op': 'between', 'value': pair}]}
                assert conditions_match(data, tree, None, duty, None, None) is True, (pair, start)


@pytest.fixture
def new_year(h):
    """Empty sessions on both sides of a week, month and year boundary, one of them overnight."""
    kind = h.configure('assignment_types', {'name': 'Synthetic boundary duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0}], 'maximum_duration_minutes': 960}})['record']['id']
    draft = h.workspace(start='2026-12-30', end='2027-01-05')
    for start, end in (('2026-12-31T08', '2026-12-31T12'), ('2026-12-31T22', '2027-01-01T06'), ('2027-01-02T08', '2027-01-02T12'),
                       ('2027-01-03T08', '2027-01-03T12'), ('2027-01-04T08', '2027-01-04T12')):
        draft = h.shift(draft, start + ':00:00+02:00', end + ':00:00+02:00', people=[], typ=kind)['workspace']
    return h.snapshot(draft)


def one_person_each(data, tree):
    """A rota under "at least one person" on these sessions: which ones the check reports, and which ones the solver fills."""
    definition = PolicyDefinition.model_validate({'rule': {'kind': 'catalogue', 'id': 'people_per_session', 'catalogue_version': 2,
        'lines': [line(numbers={'min': {'value': 1, 'level': 'mandatory'}}, where=tree)]}}).model_dump(mode='json')
    policy = {'id': '00000000-0000-4000-8000-00000000abcd', 'name': 'One person', 'kind': 'catalogue', 'status': 'active', 'active': True,
              'revision': 1, 'department_id': data['workspace']['department_id'], 'starts_on': '2020-01-01', 'ends_on': None,
              'definition': definition}
    data = {**deepcopy(data), 'policies': [policy]}
    reported = {row['shift_id'] for row in finding_observations(evaluate(deepcopy(data))) if row.get('rule_id') == policy['id']}
    result = generate(deepcopy(data), 5, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    return reported, {row['id'] for row in apply(data, result)['shifts'] if row['participants']}


@pytest.mark.parametrize('token', TOKENS)
def test_the_check_and_the_solver_apply_it_to_every_session_or_to_none(new_year, token):
    sessions = set(new_year['focus_ids'])
    assert len(sessions) == 5
    assert one_person_each(new_year, where(token)) == one_person_each(new_year, None) == (sessions, sessions)
    reported, _ = one_person_each(new_year, where(token, 'before'))
    assert reported == set()


def test_a_fixed_date_does_select_days(new_year):
    """The same rule with real dates, so the comparison above is a finding and not a blind spot."""
    tree = {'conditions': [{'field': 'date', 'op': 'on_or_after', 'value': '2027-01-03'}]}
    reported, _ = one_person_each(new_year, tree)
    assert len(reported) == 2


def old_style(token):
    return {'name': 'Relative limit', 'owner': 'Rule coordinator', 'source': 'Synthetic rule', 'starts_on': '2020-01-01',
            'definition': {'scope': {'conditions': where(token)}, 'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'day'}}}


@pytest.mark.parametrize('token', TOKENS)
def test_writing_one_is_refused_with_the_line_and_the_reason(h, token):
    lines = [line(numbers={'max': {'value': 4, 'level': 'mandatory'}}), line(numbers={'max': {'value': 2, 'level': 'mandatory'}}, where=where(token))]
    [issue] = h.client('coordinator').post('/api/rules/catalogue/people_per_session/check',
                                           json={'catalogue_version': 2, 'lines': lines}).json()['issues']
    assert issue['field'].endswith('lines.1.where') and issue['message'] == 'Line 2: ' + s.DUTY_RELATIVE_REASON
    proposal = {'catalogue_id': 'people_per_session', 'catalogue_version': 2, 'lines': lines, 'reason': 'Relative dates'}
    refused = h.command('coordinator', 'rule.propose', proposal, status=422)['error']
    assert s.DUTY_RELATIVE_REASON in str(refused['details'])
    refused = h.command('coordinator', 'policy.create', old_style(token), status=422)['error']
    assert (refused['code'], refused['message']) == ('DUTY_RELATIVE_DATE', s.DUTY_RELATIVE_REASON)


def test_a_stored_one_keeps_the_rules_reads_working(h, monkeypatch):
    """Such a rule could be stored before this refusal, and then the whole Rules page failed."""
    monkeypatch.setattr(s, 'duty_relative_dates', lambda node: False)
    record = approve(h, h.command('coordinator', 'policy.create', old_style('duty_week'))['record'])
    monkeypatch.undo()
    page = h.get('coordinator', '/api/rules/catalogue?version=2')
    assert any(row['id'] == record['id'] for row in page['not_on_catalogue']) or any(
        row['id'] == record['id'] for entry in page['entries'] for row in entry['also_in_force'])
    applies = h.get('coordinator', f"/api/policies/applies?person_id={h.seed['people'][0]}")
    assert any(row['policy_id'] == record['id'] and row['applies'] for row in applies['rules'])
