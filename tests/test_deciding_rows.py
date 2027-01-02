"""Rows kept by linked limits, including the placement literals used by CP-SAT."""
from copy import deepcopy
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from ortools.sat.python import cp_model

from packages.domain import cp_sat_workload, validation
from packages.domain.conditions import COUNTED, resolved_rule_context
from packages.domain.time import aware
from tests.rota_strategies import uid
from tests.test_blank_dated import MUST, world
from tests.test_cp_sat_workload_speedup_parity import _build_direct_inputs
from tests.test_night_two_weeks import hours

pytestmark = pytest.mark.unit
PERSON = uid('p0')


def linked_nights():
    """Rank changes on Wednesday night. Sunday's shift spans two weeks."""
    data = world([0, 2, 3, 6, 7], rank_from=3, duty='night')
    data['policies'] = [hours([(1, 16, MUST, None, None), (2, 28, MUST, None, None)])]
    data['availability'] = [{
        'id': 'outside', 'person_id': PERSON, 'kind': 'external_commitment',
        'start': '2027-06-15T10:00:00+00:00', 'end': '2027-06-15T11:00:00+00:00',
    }]
    return resolved_rule_context(data)


def test_rank_change_keeps_whole_rows_and_orders_partial_sibling_and_outside_hours():
    data = linked_nights()
    before = deepcopy(data)
    general, = [p for p in data['policies']
                if '_others' in p and p['definition']['rule']['hours'] == 16]
    rows = [(s, s['participants'][0], aware(s['start']), aware(s['end']), n, 'extra')
            for n, s in enumerate(data['shifts'])]
    own = validation.deciding(data, general, PERSON, rows, 1, 'fixed')
    first, partial, outside = own
    assert first is rows[0]
    midnight = aware('2027-06-17T00:00:00Z')
    assert partial == (*rows[1][:3], midnight, 1, 'extra')
    assert outside[0]['id'] == 'external:outside'
    commitment, = data['availability']
    assert outside[2:4] == (aware(commitment['start']), aware(commitment['end']))
    assert outside[4:] == (1, 'fixed')
    assert own.through == [rows[0], rows[1], outside]
    assert own.alone == {rows[0][0]['id'], rows[1][0]['id'], 'external:outside'}
    later, thursday, sunday, monday, last = own.others
    assert later == (*rows[1][:2], midnight, rows[1][3], 1, 'extra')
    assert thursday == rows[2] and last == rows[4]
    week = aware('2027-06-21T00:00:00Z')
    assert sunday[2:] == (rows[3][2], week, 3, 'extra')
    assert monday[2:] == (week, rows[3][3], 3, 'extra')
    assert sunday[0][COUNTED][1:] == monday[0][COUNTED][1:] == rows[3][2:4]
    assert data == before


def test_empty_and_overtime_decisions_without_an_independent_scope():
    data = world([0])
    shift, = data['shifts']
    participant = dict(shift['participants'][0], overtime=True)
    row = (shift, participant, aware(shift['start']), aware(shift['end']))
    rule = {'kind': 'max_duties', 'window': 'week', 'include_overtime': False}
    policy = {'definition': {'rule': rule, 'scope': {}},
              '_counted_scope': {}, '_beside': []}
    for entries in ([], [row]):
        own = validation.deciding(data, policy, PERSON, entries)
        assert own == own.others == own.through == [] and own.alone == set()
    del rule['include_overtime']
    own = validation.deciding(data, policy, PERSON, [row])
    assert own[0] is row and own.through == [row]
    mutable = list(row)
    copied, = validation.deciding(data, policy, PERSON, [mutable])
    assert type(copied) is tuple and copied == row


def test_same_wall_time_at_a_different_instant_is_a_partial_interval(monkeypatch):
    zone = ZoneInfo('America/New_York')
    start = datetime(2027, 11, 7, 1, 30, tzinfo=zone)
    later, end = start.replace(fold=1), start.replace(hour=3)
    row = ({}, {}, start, end, 3)
    rule = {'kind': 'max_consecutive_days'}
    policy = {'definition': {'rule': rule}, '_counted_scope': {}}
    monkeypatch.setattr(validation, '_hours_of',
                        lambda *args: [(later, end)] if args[-1] else [])
    part, = validation.deciding({}, policy, PERSON, [row])
    assert start == later and part[2] is later and aware(part[2]) > aware(start)
    assert part[3:] == row[3:]


def test_several_intervals_keep_their_order_and_placement_fields(monkeypatch):
    a, b, c, d = [aware(f'2027-06-14T{hour}:00:00Z') for hour in range(10, 14)]
    shift, participant, literal = {}, {}, object()
    row = (shift, participant, a, d, literal, 2)
    policy = {'definition': {'rule': {'kind': 'max_duties'}}, '_counted_scope': {}}
    monkeypatch.setattr(validation, '_hours_of', lambda *args: [(a, b), (c, d)])
    assert validation.deciding({}, policy, PERSON, [row]) == [
        (shift, participant, a, b, literal, 2),
        (shift, participant, c, d, literal, 2),
    ]


def test_reusing_duty_rows_builds_the_same_solver_model_as_rebuilding_them(monkeypatch):
    def build():
        model, data, people, pairs = _build_direct_inputs(linked_nights())
        cp_sat_workload.add_workload_limits(
            model, data, people, pairs, lambda *args: pytest.fail('mandatory limits')
        )
        assert model.proto.constraints
        return str(model.proto).encode()

    rebuilt = []

    def copy_rows(data, policy, person, entries, *placed):
        mutable = [list(row) for row in entries]
        rows = validation.deciding(data, policy, person, mutable, *placed)
        rebuilt.extend(rows)
        return rows

    original = build()
    monkeypatch.setattr(cp_sat_workload, 'deciding', copy_rows)
    assert build() == original
    assert any(isinstance(row[4], cp_model.IntVar) for row in rebuilt)
