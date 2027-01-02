"""Shared coverage anchors prefer selected peers, then fall back to focus."""

import pytest

from packages.domain import generation_scope


@pytest.mark.parametrize(('selection', 'expected'), [
    ({}, 'a'),
    ({'generation_session_ids': None}, 'a'),
    ({'generation_session_ids': []}, 'a'),
    ({'generation_session_ids': ['outside']}, 'a'),
    ({'generation_session_ids': ['d', 'b', 'd']}, 'b'),
])
def test_pooled_anchor_uses_lowest_matching_peer(selection, expected):
    data = {'focus_ids': ['c', 'a', 'b', 'd'], **selection}
    selected = generation_scope.selected_session_ids(data)
    peers = iter(['d', 'b', 'b', 'c', 'a'])
    assert generation_scope.pooled_anchor(peers, selected, data['focus_ids']) == expected
    assert list(peers) == []


def test_pooled_anchor_consumes_only_needed_iterators():
    selected = iter(['b', 'outside'])
    focus = iter(['a', 'outside'])
    assert generation_scope.pooled_anchor(['a', 'b'], selected, focus) == 'b'
    assert list(selected) == []
    assert generation_scope.pooled_anchor(['a'], selected, focus) == 'a'
    assert list(focus) == []
    assert generation_scope.pooled_anchor(['b'], [], ['a']) is None


def test_pooled_anchor_ignores_custom_intersection_operators():
    class CustomIds(set):
        def __rand__(self, other):
            return {'unrelated'}

    assert generation_scope.pooled_anchor(['a'], CustomIds(['a']), []) == 'a'
    assert generation_scope.pooled_anchor(['a'], [], CustomIds(['a'])) == 'a'


def test_pooled_anchor_intersects_existing_sets_without_copying(monkeypatch):
    operands = []

    class RecordingSet(set):
        def __and__(self, other):
            operands.append(other)
            return super().__and__(other)

    monkeypatch.setattr(generation_scope, 'set', RecordingSet, raising=False)
    for first, second in [(RecordingSet, frozenset), (frozenset, RecordingSet)]:
        selected, focus = first('xy'), second('ab')
        operands.clear()
        assert generation_scope.pooled_anchor(['y', 'a', 'x'], selected, focus) == 'x'
        assert len(operands) == 1 and operands[0] is selected
        operands.clear()
        assert generation_scope.pooled_anchor(['b', 'a'], selected, focus) == 'a'
        assert len(operands) == 2
        assert operands[0] is selected and operands[1] is focus
        assert selected == {'x', 'y'} and focus == {'a', 'b'}

    class CustomFrozenIds(frozenset):
        pass

    operands.clear()
    assert generation_scope.pooled_anchor(['a'], CustomFrozenIds('x'), CustomFrozenIds('a')) == 'a'
    assert [type(ids) for ids in operands] == [RecordingSet, RecordingSet]
