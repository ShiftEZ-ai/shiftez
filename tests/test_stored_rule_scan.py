"""The scans of every stored rule skip its plain values and give the same answers."""
import json

import pytest

from packages.contracts.schemas import DUTY_RELATIVE_TOKENS, duty_relative_dates
from packages.domain import rule_damage
from packages.domain.rule_serialization import stored_definition


@pytest.mark.parametrize('definition', (
    {'rule': {'kind': 'min_rest', 'hours': 11}},
    {'rule': {'kind': 'min_rest', 'hours': 11, '_noted': {'any': 1}}, '_source': 'app'},
    {'rule': {'kind': '_odd'}}, None, 'text', [{'_note': 1}],
))
def test_damage_is_judged_on_the_public_definition(definition, monkeypatch):
    texts = []
    monkeypatch.setattr(rule_damage, '_judged', texts.append)
    rule_damage.damaged({'definition': definition, 'kind': 'min_rest'})
    assert json.loads(texts[0])[:2] == ['definition', stored_definition(definition)]


def test_duty_relative_dates_are_found_at_any_depth():
    token = min(DUTY_RELATIVE_TOKENS)
    date = {'kind': 'relative', 'token': token}
    for tree in (date, [date], {'a': [1, 'x', None, {'b': (date,)}]}):
        assert duty_relative_dates(tree)
    for tree in ('relative', None, 1, [], {}, {'kind': 'relative', 'token': 'today'}, {'a': [token, {'kind': 'fixed', 'token': token}]}):
        assert not duty_relative_dates(tree)
