"""Staged draft edits need exact fingerprints and checks, without transferring source descriptions."""
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from apps.api import input_changes, models as m, snapshots
from apps.api.errors import Problem
from apps.api.services import planning, planning_preparation
from packages.domain import input_manifest
from packages.domain.input_manifest import manifest
from tests.clock_support import freeze_clock
from tests.test_validation_score_wave2_equivalence import _rich_department


@pytest.fixture
def draft(monkeypatch):
    """Use the real preparation cache and checks with in-memory rows and no bound database."""
    freeze_clock(monkeypatch, datetime(2026, 10, 3, tzinfo=UTC))
    data = _rich_department(n_people=12, n_days=3, shifts_per_day=3, include_shapes=False,
                            include_quotas=False, include_rot_leave=False)
    row = m.Workspace(**data['workspace'], revision=1, accepted_issues=[])
    stamp = {'validation_stamp': [1, 1, 'draft', None], 'input_revision': 1}

    def gather(db, workspace, *, include_manifest_sources=True, **kwargs):
        view = deepcopy(data)
        snapshots._refresh_workspace(view, workspace)
        view['input_manifest'] = manifest(view, include_sources=include_manifest_sources)
        view['fingerprint'] = view['input_manifest']['token']
        return view

    monkeypatch.setattr(snapshots, '_gather_snapshot', gather)
    monkeypatch.setattr(snapshots, 'preparation_stamp', lambda *_: stamp)
    monkeypatch.setattr(snapshots, 'snapshot_inputs', lambda *_: {})
    monkeypatch.setattr(snapshots, 'full_shifts', lambda *_: deepcopy(data['shifts']))
    with Session() as db:
        monkeypatch.setattr(db, 'connection', lambda: SimpleNamespace(info={}))
        monkeypatch.setattr(db, 'get', lambda *_: SimpleNamespace(organisation_id=data['organisation']['id']))
        yield db, row, data, stamp


def plan_for(kind):
    return {'kind': kind, 'seed': 'test', 'at': m.now(), 'checks': []}


@pytest.mark.parametrize('selection', [
    None,
    {'series': {'revisions': {'2026-10-01': 2}, 'omissions': {'2026-10-02': ['holiday', 'clinic']}}},
])
def test_precondition_keeps_fingerprint_selection_and_detached_retry(draft, selection):
    db, row, _, stamp = draft
    row.series_selection = selection
    planning_preparation.bind(db, plan_for('workspace.undo'))
    full = snapshots.precondition_snapshot(db, row)
    before = snapshots.take_precondition(db, row)['content']
    assert full['input_manifest']['sources'] and full['input_manifest']['selection']['person_ids']
    assert full['_series_selection'] == before['workspace']['series_selection'] == selection
    expected = {**full, 'input_manifest': {**full['input_manifest'], 'sources': {}}}

    plan = plan_for('shift.update')
    planning_preparation.bind(db, plan)
    assert snapshots.precondition_snapshot(db, row) == expected
    assert snapshots.take_precondition(db, row)['content'] == before
    planning_preparation.restore_replay(plan)
    for _ in range(2):
        planning_preparation.bind(db, plan, replay=True)
        restored = snapshots.precondition_snapshot(db, row)
        assert restored == expected
        assert snapshots.take_precondition(db, row)['content'] == before
        restored['input_manifest']['selection'].clear()
    stamp['input_revision'] += 1
    planning_preparation.bind(db, plan, replay=True)
    with pytest.raises(Problem) as stale:
        snapshots.precondition_snapshot(db, row)
    assert (stale.value.status, stale.value.code) == (409, 'STALE_INPUTS')


@pytest.mark.parametrize('case', ['preview', 'amendment', 'standalone'])
def test_other_preconditions_keep_comparable_sources(draft, case):
    db, row, _, _ = draft
    if case != 'standalone':
        planning_preparation.bind(db, plan_for('shift.update'))
    if case == 'preview':
        db.info['_planner_preview'] = True
    if case == 'amendment':
        row.base_publication_id = 'published'
    view = snapshots.precondition_snapshot(db, row)
    sources = input_changes.comparison_sources(view['input_manifest'])
    assert sources == manifest(view)['sources']


@pytest.mark.parametrize('baseline', ['current', 'stale', 'missing'])
def test_prepared_check_matches_full_check_and_preserves_scope(draft, monkeypatch, baseline):
    db, row, data, _ = draft
    before = snapshots.workspace_content(db, row)
    previous = planning.revalidate(db, row, include_internal=True) if baseline != 'missing' else None
    if baseline == 'stale':
        previous['input_manifest']['dirty_hint']['input_revision'] = -1
    data['shifts'][0]['participants'].pop()
    row.content_revision += 1
    row.revision += 1
    full = snapshots.domain_snapshot(db, row)
    assert full['input_manifest']['sources']
    expected = planning.revalidate(db, row, acquired_data=full, store=False, include_internal=True, _skip_rounds=True)
    assert expected['findings'] and expected['coverage'] and expected['fix_list_context']['sources']

    scopes, reconstructed = [], []
    evaluate = planning.evaluate_complete

    def observe_scope(view, **kwargs):
        scopes.append(view.get('_partial'))
        return evaluate(view, **kwargs)

    def observe_manifest(view, **kwargs):
        result = manifest(view, **kwargs)
        reconstructed.append(result)
        return result

    monkeypatch.setattr(planning, 'evaluate_complete', observe_scope)
    monkeypatch.setattr(input_manifest, 'manifest', observe_manifest)
    captured = []

    def attempt(plan, replay):
        planning_preparation.bind(db, plan, replay=replay)
        return planning.revalidate(db, row, data_out=captured, final_compute=True, include_internal=True,
                                   _skip_rounds=True, _incremental=(before, previous) if previous else None)

    result = planning_preparation.prepare_then_replay('shift.update', attempt)
    assert result == row.validation == expected
    assert len(scopes) == 1
    if baseline == 'current':
        assert scopes[0]['complete'] and 0 < len(scopes[0]['shifts']) < len(full['shifts'])
    else:
        assert scopes == [None]
    assert len(reconstructed) == int(previous is not None)
    assert all(not stamp['sources'] for stamp in reconstructed)
    assert captured[0]['input_manifest'] == {**full['input_manifest'], 'sources': {}}
