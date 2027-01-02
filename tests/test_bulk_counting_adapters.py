"""Bulk quota edits validate every selected value with bounded adapter construction."""
from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID

import pytest
from pydantic import TypeAdapter, ValidationError

from apps.api import models as m
from apps.api.errors import Problem
from apps.api.services import bulk
from packages.contracts import schemas as s


def proposals(lines, selected, changes, catalogue='duties_per_period'):
    policy = m.Policy(id='policy', revision=2, active=True, definition={'rule': {'id': catalogue, 'lines': lines}})
    rows = {m.Policy: [policy], m.PolicySeedLine: []}
    bind = SimpleNamespace(get_execution_options=lambda: {}, dialect=SimpleNamespace(name='postgresql'))
    db = SimpleNamespace(get_bind=lambda: bind, scalars=lambda query: rows[query.column_descriptions[0]['entity']])
    records = [{'policy_id': policy.id, 'id': line['id']} for line in selected]
    return bulk._rule_items(db, SimpleNamespace(department_id='dept'),
                            {'changes': changes, 'reason': 'Update quotas'}, records)


@pytest.mark.parametrize('selected_count,counting', [(400, True), (1, True), (400, False)])
def test_counting_reuses_adapters_but_validates_each_value(monkeypatch, selected_count, counting):
    lines = [{'id': str(UUID(int=i + 1)), 'numbers': {'min': {'value': 2}},
              'settings': {'block_quota': {'overtime': 'exclude' if i else 'include'}}} for i in range(400)]
    original = deepcopy(lines)
    patch = {'starts_on': '2026-11-01', 'ends_on': None, 'repeat': 'yes', 'window_anchor_on': '2026-10-25'}
    changes = [{'field': 'note', 'value': 'Updated'}]
    if counting:
        changes.append({'field': 'counting', 'value': patch})
    calls = []
    validate = TypeAdapter.validate_python

    def track(adapter, value, *args, **kwargs):
        calls.append((adapter, value))
        return validate(adapter, value, *args, **kwargs)

    monkeypatch.setattr(TypeAdapter, 'validate_python', track)
    item, = proposals(lines, lines[:selected_count], changes)
    assert [value for _, value in calls] == (list(patch.values()) * selected_count if counting else [])
    assert len({id(adapter) for adapter, _ in calls}) <= len(patch)
    expected = deepcopy(original)
    for line in expected[:selected_count]:
        line['note'] = 'Updated'
        if counting:
            line['settings']['block_quota'].update({**patch, 'repeat': True})
    actual = item['payload']['lines']
    assert actual == expected
    actual[0]['settings']['block_quota']['repeat'] = False
    assert actual[1] == expected[1]
    assert lines == original
    assert patch['repeat'] == 'yes'


@pytest.mark.parametrize('patch', [
    {'repeat': 'invalid', 'starts_on': None}, {'starts_on': None, 'repeat': 'invalid'},
    {'ends_on': '2026-02-30'}, {'window_anchor_on': 'invalid'},
])
def test_counting_preserves_first_validation_error(patch):
    lines = [{'id': 'line', 'numbers': {'min': {'value': 2}}}]
    first = next(iter(patch))
    with pytest.raises(ValidationError) as expected:
        TypeAdapter(s.BlockQuota.model_fields[first].annotation).validate_python(patch[first])
    with pytest.raises(ValidationError) as actual:
        proposals(lines, lines, [{'field': 'counting', 'value': patch}])
    assert actual.value.errors() == expected.value.errors()
    assert actual.value.title == expected.value.title


@pytest.mark.parametrize('catalogue,slot,message', [
    ('duties_per_period', 'min', 'Choose counting dates, repeat or the block anchor'),
    ('duties_per_week', 'max', 'Counting windows belong to quota lines'),
])
def test_counting_checks_eligibility_and_allowed_keys_before_values(catalogue, slot, message):
    lines = [{'id': 'line', 'numbers': {slot: {'value': 5}}}]
    with pytest.raises(Problem) as error:
        proposals(lines, lines, [{'field': 'counting', 'value': {'repeat': 'invalid', 'amount': 1}}], catalogue)
    assert (error.value.status, error.value.code, error.value.message) == (422, 'BULK_CHANGE_UNSUPPORTED', message)
