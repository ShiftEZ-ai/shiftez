"""A synchronous draft edit can reuse only the receipt of its own complete check."""
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace

import pytest

from apps.api.errors import Problem
from apps.api.services import planning, planning_preparation
from packages.domain import draft_assignment_rules, rota_summary as rs, score
from packages.domain.input_manifest import digest
from tests.clock_support import freeze_clock

START = '2026-10-04T05:00:00+00:00'
PREPARED = '2026-10-04T15:58:00+00:00'
SAVED = '2026-10-04T15:59:00+00:00'
MIDNIGHT = '2026-10-04T16:00:00+00:00'


@pytest.fixture
def edit(monkeypatch):
    data = dict(workspace={'id': 'w'}, department={}, organisation={'timezone': 'Asia/Singapore'},
                people={'p': {'display_name': 'Synthetic'}}, shifts=[], focus_ids=[],
                policies=[dict(id='r', status='active', name='Limit', definition=dict(severity='mandatory',
                               scope={'match': 'all', 'conditions': []}, rule={'kind': 'max_duties', 'maximum': 1}))],
                input_manifest={'format': 3, 'token': 'current'}, fingerprint='current')
    previous = rs.remember_fix_list(None, dict(evaluated_at=START, coverage=[], findings=[], valid=True,
                                               fix_list_context=rs.fix_list_context(data)))
    limit = dict(code='MAX_DUTIES', severity='error', message='Duty maximum exceeded', person_id='p',
                 rule_id='r', detail={'maximum': 1, 'actual': 2})
    current = dict(coverage=[], findings=[limit], valid=False, fingerprint='current', error_count=1, warning_count=0)
    fix = rs.rota_summary(dict(current, fix_list_context=rs.fix_list_context(data)), compact=True)['fix_list']
    cause, = fix['causes']
    accepted = [dict(key=rs.issue_key(limit), cause_id=cause['id'], evidence_hash=cause['evidence_hash'], reason='Reviewed')]
    remember, calls = rs.remember_fix_list, []

    def counted(*args, **kwargs):
        calls.append(args[1]['evaluated_at'])
        return remember(*args, **kwargs)

    monkeypatch.setattr(rs, 'remember_fix_list', counted)
    monkeypatch.setattr(planning, 'evaluate_complete', lambda *args, **kwargs: deepcopy(current))
    monkeypatch.setattr(score, 'schedule_score', lambda *args: None)

    def check(plan, replay, *, at=SAVED, prior=previous, issues=accepted, workspace_id='w', index=0, worker=False):
        state = dict(plan, replay=replay, pending_checks=[], next_check=index)
        for name in ('inputs', 'validation_baselines', 'summary_cache'):
            state[name] = plan.setdefault(name, {})
        db = SimpleNamespace(info={'_planning_preparation': state, '_background_checks_available': (None, worker)},
                             get_transaction=lambda: None, flush=lambda: None)
        workspace = SimpleNamespace(id=workspace_id, status='draft', base_publication_id=None,
                                    validation=deepcopy(prior), accepted_issues=deepcopy(issues))
        state['validation_baselines'].setdefault(workspace.id, workspace.validation)
        freeze_clock(monkeypatch, datetime.fromisoformat(at))
        planning.revalidate(db, workspace, acquired_data=data, final_compute=True)
        return workspace.validation

    def prepare(**options):
        freeze_clock(monkeypatch, datetime.fromisoformat(PREPARED))
        return planning_preparation.prepare_then_replay(
            'shift.update', lambda plan, replay: plan if replay else check(plan, False, **options))

    def save(plan, **options):
        result = check(plan, True, **options)
        clean = {k: v for k, v in result.items() if k not in ('fix_list_delta', 'fix_list_state')}
        assert result == remember(options.get('prior', previous), clean, accepted_issues=options.get('issues', accepted))
        return result

    return SimpleNamespace(prepare=prepare, save=save, previous=previous, calls=calls, data=data,
                           key=draft_assignment_rules.assignment_limit_key(limit))


@pytest.mark.parametrize('mode', ['keep', 'reset', 'absent', 'midnight', 'edits', 'limits'])
def test_draft_receipt_matches_recomputation(edit, mode):
    state = edit.previous['fix_list_state']
    if mode == 'reset':
        state['since']['day'] = '2026-10-03'
    elif mode == 'absent':
        del state['since']
    elif mode == 'edits':
        state['assignment_edits'] = {digest('p'): 'edit'}
    elif mode == 'limits':
        state['assignment_limits'] = {edit.key: 'edit'}
    at = MIDNIGHT if mode == 'midnight' else SAVED
    result = edit.save(edit.prepare(), at=at)
    assert edit.calls == ([PREPARED, at] if mode == 'midnight' else [PREPARED])
    summary = result['fix_list_delta']['summary']
    assert summary['checked_at'] == rs.checked_at({'evaluated_at': at})
    assert summary['since']['at'] == (at if mode in ('midnight', 'absent', 'reset') else START)
    if mode in ('edits', 'limits'):
        assert result['fix_list_state']['assignment_limits'] == {edit.key: 'edit'}
        assert summary['acknowledged'] == 0
    else:
        assert summary['acknowledged'] == 1


@pytest.mark.parametrize('change', ['validation', 'progress', 'accepted', 'edits', 'limits', 'result', 'receipt',
                                    'version', 'missing', 'workspace', 'worker', 'other_command'])
def test_draft_receipt_recomputes_on_mismatch(edit, change):
    plan = edit.prepare()
    options = {}
    if change == 'validation':
        edit.previous['valid'] = 1  # Equal to True in Python, distinct in a stored check.
    elif change == 'progress':
        edit.previous['fix_list_state']['since']['ids'].append('another')
    elif change == 'accepted':
        options['issues'] = []
    elif change == 'edits':
        edit.previous['fix_list_state']['assignment_edits'] = {digest('p'): 'late'}
    elif change == 'limits':
        edit.previous['fix_list_state']['assignment_limits'] = {edit.key: 'late'}
    elif change == 'result':
        plan['restored_checks'][0]['findings'][0]['detail']['actual'] = 3
    elif change == 'receipt':
        plan['restored_checks'][0]['fix_list_delta']['summary']['must'] = -1
    elif change == 'version':
        plan['restored_checks'][0]['diagnostic_version'] = -1
    elif change == 'missing':
        plan['inputs'].clear()
    elif change == 'workspace':
        options['workspace_id'] = 'another'
    elif change == 'worker':
        options['worker'] = True
    elif change == 'other_command':
        plan['kind'] = 'shift.copy'
    edit.save(plan, **options)
    assert edit.calls == [PREPARED, SAVED]


def test_absent_validation_still_requires_bound_evidence(edit):
    options = dict(prior=None, issues=[])
    plan = edit.prepare(**options)
    assert edit.save(plan, **options)['fix_list_state']['since']['at'] == SAVED
    assert edit.calls == [PREPARED]
    plan['inputs'].clear()
    edit.save(plan, **options)
    assert edit.calls == [PREPARED, SAVED]


def test_draft_receipt_is_per_check_and_retried_from_detached_evidence(edit):
    plan = edit.prepare()
    edit.data['fingerprint'] = 'changed'
    with pytest.raises(Problem) as error:
        edit.save(plan)
    assert error.value.code == 'STALE_INPUTS'
    edit.data['fingerprint'] = 'current'
    first = edit.save(plan)
    first['fix_list_state']['since']['ids'].append('changed')
    first['fix_list_delta']['summary'].clear()
    first['findings'].clear()
    assert edit.save(plan)['fix_list_state']['since'] == edit.previous['fix_list_state']['since']
    assert edit.calls == [PREPARED]
    # The same scheduling key at a different position has no proof of its own.
    plan['checks'].append(plan['checks'][0])
    edit.save(plan, index=1)
    assert edit.calls == [PREPARED, SAVED]


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_workerless_fill_stores_the_single_prepared_receipt(h, monkeypatch):
    from apps.api import models as m
    from apps.api.db import transaction
    from tests.test_edit_reply_fix_list import fill

    workspace = h.shift(h.workspace(), people=[])['workspace']
    with transaction(h.app.state.engine) as db:
        previous = db.get(m.Workspace, workspace['id']).validation
    assert previous['fix_list_state']['since']
    remember, calls = rs.remember_fix_list, []

    def counted(*args, **kwargs):
        calls.append(args[0]['fingerprint'])
        return remember(*args, **kwargs)

    monkeypatch.setattr(rs, 'remember_fix_list', counted)
    reply = fill(h, workspace)
    assert calls == [previous['fingerprint']]
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, workspace['id'])
        saved = row.validation
        fresh = {k: v for k, v in saved.items() if k not in ('fix_list_state', 'fix_list_delta')}
        assert saved == remember(previous, fresh, accepted_issues=row.accepted_issues or [])
        assert saved['fix_list_delta']['cleared']
        assert reply['fix_list_delta']['summary'] == saved['fix_list_delta']['summary']
