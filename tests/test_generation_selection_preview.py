"""Detached scheduling previews retain the writer's decision without preparing a write."""
from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from apps.api.services import planning
from apps.api.services.generation_reconciliation import solve_selection
from apps.api.snapshots import snapshot_hash
from packages.domain import input_manifest, overlap, rota_summary
from packages.domain.solver_control import Cancelled
from tests.clock_support import freeze_clock
from tests.test_validation_score_wave2_equivalence import _id, _rich_department, _stamp_previous


def selection_inputs(*, allow_partial=False):
    current = _rich_department(n_people=18, n_days=2, shifts_per_day=6, include_quotas=False)
    for row in current['shifts']:
        row['revision'] = 1
    current['input_manifest'] = input_manifest.manifest(current)
    current['fingerprint'] = current['input_manifest']['token']
    # Remove an overlapping assignment while leaving the session staffed.
    shift = current['shifts'][0]
    person = shift['participants'][-1]
    proposal = {'additions': [], 'removals': [{'shift_id': shift['id'], 'assignment_id': person['id'],
                                              'person_id': person['person_id']}]}
    identity = {'actor_id': _id('actor'), 'department_id': current['department']['id'],
                'workspace_id': current['workspace']['id'], 'result_guard': (None, snapshot_hash(proposal)),
                'current_data': current, 'current_stamp': (1,), 'currency_hint': {'revision': 1},
                'assignment_ids': {}, 'job_payload': None, 'population_contribution': None}
    previous = _stamp_previous(planning.evaluate_complete(current), current)
    previous['fix_list_context'] = rota_summary.fix_list_context(current)
    return dict(current=current, frozen=deepcopy(current), normalized=proposal, ai=[], ri=[0],
                baseline=previous, previous=previous, accepted_issues=[], subset_search_percent=20,
                allow_partial=allow_partial, job_id=_id('job'), source_fingerprint=current['fingerprint'],
                content_revision=current['workspace']['content_revision'], facts=[], identity=identity, check_budget=None)


@pytest.mark.parametrize('allow_partial', [False, True])
def test_preview_retains_the_complete_receipt_and_continuation_data_without_writer_work(monkeypatch, allow_partial):
    freeze_clock(monkeypatch, datetime(2026, 10, 1, tzinfo=UTC))
    inputs = selection_inputs(allow_partial=allow_partial)
    spies = {}
    for module, name in ((overlap, 'per_session_overlaps'), (rota_summary, 'fix_list_context'),
                         (rota_summary, 'remember_fix_list'), (rota_summary, 'rota_summary')):
        spies[name] = Mock(wraps=getattr(module, name))
        monkeypatch.setattr(module, name, spies[name])

    writer = solve_selection(**deepcopy(inputs))
    assert writer['receipt']['status'] == 'ready'
    assert writer['receipt']['removal_indexes'] == [0]
    assert writer['receipt']['validation']['score']
    assert writer['data']['fingerprint'] != inputs['current']['fingerprint']
    after, before = writer['overlap_flags']
    assert before and before != after
    assert spies['per_session_overlaps'].call_count == 2
    if allow_partial:
        assert writer['validation']['scope'] == 'command_changes'
        assert not writer['summary_cache']
    else:
        assert writer['validation']['fix_list_state'] and writer['summary_cache']
        assert spies['fix_list_context'].call_count == spies['remember_fix_list'].call_count == 1
        assert spies['rota_summary'].called
    for spy in spies.values():
        spy.reset_mock()

    preview = solve_selection(**deepcopy(inputs), preview_only=True)
    assert {name: spy.call_count for name, spy in spies.items() if spy.called} == {}
    assert preview == {**inputs['identity'], 'receipt': writer['receipt'], 'data': writer['data']}
    assert preview['receipt']['id'] == snapshot_hash({k: v for k, v in preview['receipt'].items() if k != 'id'})


def test_preview_preserves_rule_drift_hold(monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 10, 1, tzinfo=UTC))
    inputs = selection_inputs()
    inputs['facts'] = [{'kind': 'live_safety', 'after': {'policies': [inputs['current']['policies'][0]]}}]
    writer = solve_selection(**deepcopy(inputs))
    preview = solve_selection(**deepcopy(inputs), preview_only=True)
    receipt = preview['receipt']
    assert receipt == writer['receipt']
    assert receipt['status'] == 'revalidation_required'
    assert not receipt['validation_current'] and not receipt['removal_indexes']


def test_preview_propagates_cancellation():
    def cancel():
        raise Cancelled

    inputs = selection_inputs()
    inputs['check_budget'] = cancel
    with pytest.raises(Cancelled):
        solve_selection(**inputs, preview_only=True)
