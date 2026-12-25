"""One strength in a week is worked out once, and a quota asks about many duties without comparing its facts for each."""
from collections import Counter

import pytest

from packages.domain import conditions
from packages.domain.conditions import EvaluationSnapshot
from packages.domain.finding_causes import quota_shortfalls
from packages.domain.quota_capacity import quota_lookup_context
from packages.domain.time import aware
from tests.test_blank_dated import ADVICE, BLANK, MUST, errors, on_dates, rule, world

pytestmark = pytest.mark.unit

LINES = [(1, 9, MUST, None, None), (2, 9, ADVICE, 9, None), (3, 4, BLANK, None, None)]


def counted(monkeypatch, name, seen=lambda *args: True):
    calls, original = Counter(), getattr(conditions, name)

    def count(*args, **kwargs):
        calls[name] += bool(seen(*args))
        return original(*args, **kwargs)
    monkeypatch.setattr(conditions, name, count)
    return calls


@pytest.mark.parametrize('hours', [False, True], ids=['duties', 'hours'])
def test_a_week_is_asked_day_by_day_once_for_one_kind_of_duty(monkeypatch, hours):
    """Seven duties of one person in one week cost no more questions about its days than one duty."""
    possible = counted(monkeypatch, 'scope_matches_throughout',
                       lambda data, scope, person, shift, *_: shift is not None and not isinstance(shift['start'], str))
    asked = []
    for days in ([7], range(7, 14)):
        possible.clear()
        errors(*on_dates('a limit a week', LINES, list(days), list(range(7, 14)), weekdays=range(7), hours=hours))
        asked.append(possible.total())
    assert 0 < asked[1] == asked[0], asked


def test_a_week_without_any_day_of_the_set_is_still_read_from_each_duty(monkeypatch):
    """The set holds no day of the second week, so its duties count for no line, before the rank's advice begins and after."""
    for days in ([7, 8, 9, 10, 11], [11, 10, 9, 8, 7]):
        assert errors(*on_dates('a limit a week', [(1, 0, MUST, None, None), *LINES[1:]], days, [0, 21], weekdays=range(7))) == set()
        assert errors(*on_dates('a limit a week', [(1, 0, MUST, None, None), *LINES[1:]], [*days, 21], [0, 21], weekdays=range(7))) == {0}


def test_a_quota_reader_compares_its_facts_once_for_all_duties(monkeypatch):
    data = world(list(range(14)))
    data.update(policies=conditions.active_rules([rule('a limit a week', LINES)]), _line_index_cache={})
    tokens = counted(monkeypatch, '_fact_token')
    context = quota_lookup_context(data)
    for shift in data['shifts']:
        for policy in data['policies']:
            conditions.scope_applies(context, policy['definition']['scope'], shift['participants'][0]['person_id'], shift,
                                     aware(shift['start']), aware(shift['end']))
    assert tokens.total() == 1


def test_a_quota_reader_has_fixed_facts_of_its_own_and_never_changes_the_callers():
    data = {**world([7, 8]), 'policies': [rule('a quota each calendar week', LINES)], '_categories_cache': {'kept': 1}}
    context = quota_lookup_context(data)
    assert type(context) is EvaluationSnapshot and context['_categories_cache'] == {} and data['_categories_cache'] == {'kept': 1}
    assert context['policies'] is data['policies'] and not hasattr(context, 'read_quality')
    policies = data['policies']
    quota_shortfalls(data)
    assert data['policies'] is policies and context.fact_token == conditions._fact_token(context)
