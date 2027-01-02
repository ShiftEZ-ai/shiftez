"""Preparation keeps draft, selected and editable duties distinct."""
from copy import deepcopy

import pytest

from packages.contracts.schemas import GenerationOptions
from packages.domain import cp_sat, generation
from packages.domain.solver_control import SolverControl
from tests.rota_strategies import ROOM, snapshot, uid


def scoped_draft(*, fully_booked=False):
    people = 2 if fully_booked else 3
    data = snapshot({
        'first': '2027-06-01', 'zone': 'UTC', 'people': people,
        'duties': [[0, 'day'], [1, 'day'], [0, 'day'], [2, 'day']],
        'cover': {'day': [1, 1]}, 'neighbours': [[0, 'day', people - 1]],
        'placed': [[2, 0]] if fully_booked else [], 'leave': [], 'rules': [],
    })
    data['shifts'][1]['locked'] = True
    data['shifts'][3]['cancelled'] = True
    data['generation_session_ids'] = [uid(name) for name in ('d0', 'd1', 'd3')]
    return data


def prepare(data):
    return cp_sat._prepare(
        data, 5, 1, SolverControl(), GenerationOptions(), False, False)


def test_setup_reuses_draft_focus_without_widening_shortage_checks(monkeypatch):
    data = scoped_draft()
    original = deepcopy(data)
    setup = cp_sat.validate_session_setup
    shortages = cp_sat.direct_coverage_shortages
    seen = {}
    scopes = []

    def check_setup(view, shift, *args):
        seen[shift['id']] = view.get('_focus_set')
        return setup(view, shift, *args)

    def check_shortages(view, *args, **kwargs):
        assert '_focus_set' not in view
        scopes.append(view['focus_ids'])
        return shortages(view, *args, **kwargs)

    monkeypatch.setattr(cp_sat, 'validate_session_setup', check_setup)
    monkeypatch.setattr(cp_sat, 'direct_coverage_shortages', check_shortages)
    prepared = prepare(data)
    assert data == original
    assert '_focus_set' not in prepared['data']
    assert scopes == [set(data['generation_session_ids'])]
    focus = set(data['focus_ids'])
    assert seen == {uid('d0'): focus, uid('d1'): focus}
    assert seen[uid('d0')] is seen[uid('d1')]
    assert prepared['editable'] == {uid('d0')}
    assert prepared['protected_conflicts'] == prepared['locked_staffing']
    assert [(f['code'], f['shift_id']) for f in prepared['protected_conflicts']] == [
        ('COVERAGE_GAP', uid('d1')),
    ]
    assert [row['shift_id'] for row in prepared['shortages']] == [uid('d1')]


@pytest.mark.parametrize('engine', [cp_sat, generation], ids=['cp-sat', 'greedy'])
def test_scope_set_work_is_independent_of_duties_and_findings(monkeypatch, engine):
    # Every greedy candidate would displace an unselected or external booking.
    data = scoped_draft(fully_booked=engine is generation)
    focus = set(data['focus_ids'])
    selected = set(data['generation_session_ids'])
    operations = []

    class CountedSet(set):
        def __and__(self, other):
            if self == focus and other == selected:
                operations.append('intersect')
            return super().__and__(other)

        def __sub__(self, other):
            if self == selected and other == {uid('d0')}:
                operations.append('subtract')
            return super().__sub__(other)

    monkeypatch.setattr(engine, 'set', CountedSet, raising=False)
    if engine is cp_sat:
        assert prepare(data)['editable'] == {uid('d0')}
        assert operations == ['subtract']
    else:
        data['generation_options'] = {'mode': 'rebalance'}
        result = generation._generate(data, 5)
        assert result['status'] == 'candidate_with_gaps'
        assert result['additions'] == result['removals'] == []
        assert operations == ['intersect']


def test_setup_capacity_counts_only_external_duties_as_published():
    data = scoped_draft()
    data['locations'][ROOM]['capacity'] = 2
    result = prepare(data)
    assert result['status'] == 'invalid_inputs'
    assert [(f['code'], f['shift_id'], f['detail']) for f in result['issues']] == [
        ('RESOURCE_CAPACITY', uid('d0'), {
            'scheduled_sessions': 3, 'capacity': 2,
            'resource_id': ROOM, 'published_sessions': 1,
        }),
    ]


def test_empty_selection_and_selected_external_duty():
    data = scoped_draft()
    data['generation_session_ids'] = []
    prepared = prepare(data)
    assert prepared['selected'] == prepared['editable'] == set()
    assert prepared['evidence'] == prepared['shortages'] == []
    assert prepared['protected_conflicts'] == []
    assert generation._generate(data, 5)['additions'] == []

    data['shifts'][-1]['participants'] = []
    data['generation_session_ids'] = [uid('d0'), uid('n0')]
    assert prepare(data)['status'] == 'unsupported_size'
    result = generation._generate(data, 5)
    assert result['status'] == 'candidate_with_gaps'
    assert [row['shift_id'] for row in result['additions']] == [uid('d0')]
    assert result['removals'] == []
