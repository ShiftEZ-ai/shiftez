"""The pending reply can omit work only for sessions whose coverage cannot have changed."""
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace

import pytest

from apps.api.services import planning
from packages.contracts.schemas import EDIT_DELTA_LIMITS
from packages.domain import coverage
from packages.domain.coverage import PENDING_ASSIGNMENT_COVERAGE as PENDING

pytestmark = pytest.mark.unit


def interval(sid, start=8, end=12):
    return {'shift_id': sid, 'status': 'covered', 'required': 1, 'available_eligible': 1,
            'start': f'2026-10-04T{start:02}:00:00Z', 'end': f'2026-10-04T{end:02}:00:00Z'}


def reply(previous, current, overlay, *, token='current', pending=True):
    before = {'workspace': {'revision': 7}, 'shifts': [{'id': 'edit', 'participants': [{'person_id': 'old'}]}]}
    workspace = SimpleNamespace(revision=8, validation={PENDING: overlay})
    return planning.edit_delta(before, workspace, [{'id': 'edit', 'participants': [{'person_id': 'new'}]}],
                               [], previous, {**current, 'checking': pending, 'scope': 'command_changes'},
                               current_fingerprint=token, validation_job_id='queued')


@pytest.fixture
def enriched(monkeypatch):
    seen = []
    original = coverage.coverage_places

    def track(row, requirements):
        seen.append(row['shift_id'])
        return original(row, requirements)

    monkeypatch.setattr(coverage, 'coverage_places', track)
    return seen


@pytest.mark.parametrize('size', [2, 1500])
def test_pending_only_enriches_new_touched_intervals(monkeypatch, enriched, size):
    rows = [interval(str(i)) for i in range(size - 1)]
    pending = {**rows[0], 'places_open': 2}
    child = {'shift_id': 'edit', 'code': 'CAPABILITY_GAP', 'start': interval('edit', 10)['start'],
             'end': interval('edit')['end'], 'detail': {'required': 3, 'available': 1}}
    gap = {'shift_id': '0', 'code': 'COVERAGE_GAP', 'severity': 'error', 'detail': {'derived_findings': [child]}}
    previous = {'coverage': [interval('edit'), *rows], PENDING: [pending], 'fingerprint': 'held',
                'display_pending': True, 'stale_shift_ids': ['0'], 'findings': [gap]}
    current = {'coverage': [*deepcopy(rows), interval('edit', 10), interval('edit', 8, 10)], 'findings': [gap]}
    overlay = [dict(pending)]
    original = deepcopy((previous, current, overlay))
    delta = reply(previous, current, overlay)
    assert enriched == ['edit', 'edit']
    assert delta['coverage']['shift_ids'] == ['edit']
    assert [row['places_open'] for row in delta['coverage']['items']] == [2, 0]
    assert delta['validation_job_id'] == 'queued' and 'summary_counts' not in delta
    assert delta['base_check'] == '/held'
    assert (previous, current, overlay) == original
    monkeypatch.setattr(planning, '_pending_coverage_unchanged', lambda *_: False)
    assert reply(previous, current, overlay) == delta


def test_undo_drops_pending_intervals_and_redo_restores_them(enriched):
    rows = [interval('edit'), interval('other')]
    split = [{**interval('edit', start, end), 'places_open': 1} for start, end in [(8, 10), (10, 12)]]
    retained = {'coverage': rows}
    undo = reply({**retained, PENDING: split}, retained, [])
    assert undo['coverage']['items'] == [{**rows[0], 'places_needed': 1, 'places_filled': 1, 'places_open': 0}]
    redo = reply(retained, retained, split)
    assert redo['coverage']['items'] == split
    assert enriched == ['edit', 'edit']


def test_changed_finding_expands_the_patch_before_comparing_coverage(enriched):
    previous = {'coverage': [interval('edit'), interval('peer'), interval('other')]}
    gap = {'shift_id': 'edit', 'code': 'SCOPED_COVERAGE_GAP', 'severity': 'error',
           'detail': {'affected_shift_ids': ['peer'], 'required': 2, 'available': 1}}
    refreshed = {**interval('peer'), 'places_open': 1}
    delta = reply(previous, {**previous, 'findings': [gap]}, [refreshed])
    assert enriched == ['edit', 'peer']
    assert delta['coverage']['shift_ids'] == ['edit', 'peer']
    assert delta['coverage']['items'][1] == refreshed
    assert delta['findings']['items'] == [gap]


@pytest.mark.parametrize('case', ['reordered', 'removed', 'split', 'changed', 'offset', 'new pending', 'old pending',
                                  'derived', 'plain'])
def test_unproven_neighbours_use_full_comparison(case, enriched):
    rows = [interval('edit'), interval('peer'), interval('other')]
    previous, current, overlay = {'coverage': rows}, {'coverage': list(rows)}, []
    refreshed = {**rows[1], 'places_open': 4}
    if case == 'reordered':
        current['coverage'].reverse()
    elif case == 'removed':
        current['coverage'].pop(1)
    elif case == 'split':
        current['coverage'][1:2] = [interval('peer', 8, 10), interval('peer', 10)]
    elif case == 'changed':
        current['coverage'][1] = {**rows[1], 'required': 3}
    elif case == 'offset':
        rows[1]['start'] = datetime.fromisoformat(rows[1]['start'])
        current['coverage'][1] = {**rows[1], 'start': datetime.fromisoformat('2026-10-04T09:00:00+01:00')}
        assert rows[1] == current['coverage'][1]
    elif case == 'new pending':
        overlay.append(refreshed)
    elif case == 'old pending':
        previous[PENDING] = [refreshed]
    else:
        child = {'shift_id': 'peer', 'code': 'CAPABILITY_GAP', 'detail': {'required': 3, 'available': 1}}
        parent = {'shift_id': 'edit', 'code': 'REST', 'severity': 'error', 'detail': {'derived_findings': [child]}}
        current['findings'] = [parent]
        if case == 'plain':
            previous.update(findings=[parent], _plain_findings=True)
    original = deepcopy((previous, current, overlay))
    delta = reply(previous, current, overlay)
    assert enriched == [row['shift_id'] for row in rows + current['coverage']]
    assert delta['coverage']['shift_ids'] == (['edit'] if case == 'reordered' else ['edit', 'peer'])
    peers = [row for row in delta['coverage']['items'] if row['shift_id'] == 'peer']
    expected = {'reordered': [], 'removed': [], 'split': [0, 0], 'offset': [0], 'new pending': [4], 'old pending': [0]}
    assert [row['places_open'] for row in peers] == expected.get(case, [2])
    assert (previous, current, overlay) == original


def test_missing_currency_limits_and_completed_summary(enriched):
    check = {'coverage': [interval('edit'), interval('other')]}
    assert reply(check, check, [], token='') is None
    assert not enriched
    assert reply(check, check, [interval('edit')] * (EDIT_DELTA_LIMITS['coverage'] + 1)) is None
    complete = reply(check, check, [], pending=False)
    assert complete['summary_counts'] == {'sessions': 2, 'places_needed': 2, 'places_filled': 2,
                                          'places_open': 0, 'open_sessions': 0}
