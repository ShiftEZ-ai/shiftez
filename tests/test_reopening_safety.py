"""Current authority and joint coverage for proposed draft reopenings."""
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from tests.test_absence_closure_automation import _absence_policy, _series_with_type, _zero_min_type
from tests.test_automatic_reopening import auto_closed, clear, leave, reconcile
from tests.test_closure_proposal import changes
from tests.test_series_reconciliation import materialise


def assert_review_only(h, w, *ids):
    before, count = h.detail(w)['shifts'], changes(h, w)
    preview = h.get('coordinator', f"/api/workspaces/{w['id']}/closure-proposal")
    assert preview['reopen_shift_ids'] == []
    assert set(preview['closure_review_shift_ids']) == set(ids)
    result = reconcile(h, w)
    assert not result['applied_count'] and not result['reopened_shift_ids']
    assert result['closure_review_shift_ids'] == preview['closure_review_shift_ids']
    assert h.detail(w)['shifts'] == before and changes(h, w) == count


def test_department_only_closure_blocks_reopening_even_after_capture(h):
    from tests.test_department_quota_calendar import settings
    from tests.test_resources_calendars import calendar

    w, closed, (first,) = auto_closed(h)
    clear(h, first)
    monday = {'weekday': 0, 'windows': [{'start_time': '08:00', 'end_time': '12:00'}]}
    cal = calendar(h, week=[monday], overrides=[{'on': '2026-10-05', 'windows': [], 'label': 'Closed'}])
    settings(h, operating_calendar_id=cal['id'])
    assert_review_only(h, w, closed['id'])


def test_retired_captured_rule_cannot_authorise_reopening(h):
    w, closed, (first,) = auto_closed(h)
    clear(h, first)
    pid = closed['closure_policy_id']
    with transaction(h.app.state.engine) as db:
        revision = db.get(m.Policy, pid).revision
    retired = h.command('approver', 'policy.retire', {'reason': 'Withdraw synthetic automation'}, pid, revision)
    assert retired['record']['status'] == 'retired'
    _absence_policy(h, auto_close=True, scope={'service_ids': [h.seed['services'][1]]})
    assert_review_only(h, w, closed['id'])


@pytest.mark.parametrize('loss', ['grant', 'capacity'])
def test_unstaffed_closure_needs_a_current_eligible_supervisor(h, loss):
    from tests.test_apply_keeps_typed_reason import supervised

    _, supervisor, _, typ = supervised(h, minimum=1)
    template = _series_with_type(h, 'Supervised Monday', 0, [supervisor], 0, type_id=typ)
    _absence_policy(h, auto_close=True)
    first = leave(h, supervisor)
    w = materialise(h, template)
    [closed] = h.detail(w)['shifts']
    assert closed['auto_closed'] and not closed['participants']
    clear(h, first)
    url = f"/api/workspaces/{w['id']}/closure-proposal"
    assert h.get('coordinator', url)['reopen_shift_ids'] == [closed['id']]
    if loss == 'capacity':
        h.policy({'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 0}, {'person_id': supervisor})
        assert_review_only(h, w, closed['id'])
        return
    with transaction(h.app.state.engine) as db:
        grant = db.scalars(select(m.CapabilityGrant).where(
            m.CapabilityGrant.person_id == supervisor, m.CapabilityGrant.capability_id == h.seed['supervisor_capability'])).one()
        grant_id, revision = grant.id, grant.revision
    h.command('credentialer', 'grant.revoke', {'ends_on': '2026-10-01', 'reason': 'Synthetic credential ended'},
              grant_id, revision)
    assert_review_only(h, w, closed['id'])


def test_mixed_reopening_rejects_the_whole_unproven_cover_trial(h):
    one, two, _ = h.seed['people']
    typ = _zero_min_type(h)
    staffed = _series_with_type(h, 'Staffed clinic', 0, [one], 0, type_id=typ)
    empty = _series_with_type(h, 'Unstaffed clinic', 1, [two], 0, type_id=typ)
    w = materialise(h, staffed)
    _absence_policy(h, auto_close=True)
    first, second = leave(h, one), leave(h, two)
    w = materialise(h, empty, reconcile(h, w)['workspace'])
    mon, tue = h.detail(w)['shifts']
    assert mon['auto_closed'] and mon['participants'] and tue['auto_closed'] and not tue['participants']
    clear(h, first)
    clear(h, second)
    w = h.shift(w, mon['start'], mon['end'], people=[one], location=1, typ=typ)['workspace']
    # The selection narrows the trial, while the unselected booking remains part of the evidence.
    from apps.api.services.planning import automatic_closure_snapshot
    from apps.api.snapshots import workspace_shifts
    from packages.domain.time import aware

    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, w['id'])
        shifts = workspace_shifts(db, w['id'])
        for row in (mon, tue):
            snap, reopened, review = automatic_closure_snapshot(
                db, workspace, shifts, aware(mon['start']), aware(tue['end']), shift_ids=[row['id']])
            assert set(snap['focus_ids']) == {r['id'] for r in shifts}
            assert list(reopened) == ([tue['id']] if row is tue else [])
            assert review == ([mon['id']] if row is mon else [])
    assert_review_only(h, w, mon['id'], tue['id'])


def test_selected_generation_leaves_unrelated_reopenings_untouched(h):
    w, closed, (first,) = auto_closed(h)
    clear(h, first)
    w = h.shift(w, people=[], typ=closed['assignment_type_id'])['workspace']
    selected, untouched = h.detail(w)['shifts']
    assert untouched['id'] == closed['id']
    result = h.command('coordinator', 'job.create', {'kind': 'generation', 'workspace_id': w['id'],
                       'session_ids': [selected['id']]}, revision=w['revision'])
    assert 'auto_reopened_shift_ids' not in result and 'auto_closure_review_shift_ids' not in result
    assert h.detail(w)['shifts'] == [selected, untouched]
    with transaction(h.app.state.engine) as db:
        snap = db.get(m.Job, result['job']['id']).input_snapshot
        assert snap['generation_session_ids'] == snap['generation_request']['session_ids'] == [selected['id']]
        assert snap['workspace']['revision'] == w['revision']
    assert reconcile(h, w)['reopened_shift_ids'] == [closed['id']]
