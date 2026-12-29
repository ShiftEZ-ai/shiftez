"""Published follow-ups refresh carried supervisor findings with the real validator (#4874)."""
from apps.api.services import published_changes
from apps.api.snapshots import _obsolete_published_check
from packages.domain.validation import evaluate

from .test_supervisor_required_override_safety import FIRST, REASON, RULE, TRAINEE, rota


def _refresh(data, *legacy):
    shifts = {shift['id'] for shift in data['shifts']}
    mapping = {shift_id: shift_id for shift_id in shifts}
    return published_changes._refresh_retained_supervisor_findings(data, list(legacy), mapping)


def _supervisor(findings):
    return [(finding['shift_id'], finding['severity'], bool((finding.get('detail') or {}).get('override_applied')))
            for finding in findings if finding['code'] == 'SUPERVISOR_REQUIRED']


def _legacy(shift_id, severity='warning'):
    return {'code': 'SUPERVISOR_REQUIRED', 'shift_id': shift_id, 'person_id': TRAINEE,
            'rule_id': RULE, 'severity': severity, 'detail': {'override_applied': True}}


def test_single_carried_warning_becomes_current_error():
    data = rota((5, None, None))
    finding, = _refresh(data, _legacy('duty-5'))
    assert (finding['code'], finding['shift_id'], finding['severity']) == ('SUPERVISOR_REQUIRED', 'duty-5', 'error')


def test_same_week_waived_and_unwaived_duties_keep_both_findings():
    data = rota((5, None, REASON), (6, None, None))
    refreshed = _refresh(data, _legacy('duty-5'), _legacy('duty-5'))
    assert _supervisor(refreshed) == [
        ('duty-5', 'warning', True),
        ('duty-6', 'error', False),
    ]


def test_cross_week_legacy_anchor_is_replaced_by_current_week_error():
    data = rota((5, FIRST, None), (12, None, None))
    refreshed = _refresh(data, _legacy('duty-5'))
    assert _supervisor(refreshed) == [('duty-12', 'error', False)]
    assert _supervisor(evaluate(data)['findings']) == [('duty-12', 'error', False)]


def test_older_problems_setting_keeps_follow_up_scope_and_stop_parity():
    data = rota((5, None, None))
    refreshed = _refresh(data, _legacy('duty-5'))
    for stops in (False, True):
        check = {'scope': 'published_changes', 'findings': refreshed, 'change_findings': [],
                 'older_problems_stop': stops}
        applied = published_changes.with_older_problems_setting(type('Workspace', (), {})(), check, stops=stops)
        assert applied['older_problems_stop'] is stops
        assert _supervisor(applied['findings']) == [('duty-5', 'error', False)]


def test_published_check_version_10_invalidates_versions_6_through_9():
    assert published_changes.PUBLISHED_CHECK_VERSION == 10
    assert all(_obsolete_published_check({'scope': 'published_changes', 'published_check_version': version})
               for version in range(6, 10))
    assert not _obsolete_published_check({'scope': 'published_changes', 'published_check_version': 10})


def test_real_follow_up_retain_issued_checks_respects_older_problem_setting(h, monkeypatch):
    """The publication-change path carries and refreshes the legacy finding in a real follow-up."""
    from .test_older_problems_stop import switch_older_problems
    from .test_supervisor_required_override_safety import reviewed_by_an_earlier_version, staffed, supervised, on

    trainee, first, _, typ = supervised(h)
    workspace = staffed(h, h.workspace(), 5, typ, [first], trainee, None)
    workspace = staffed(h, workspace, 6, typ, [first], trainee, first)
    reply = reviewed_by_an_earlier_version(h, monkeypatch, workspace, 'submit', 'approve', 'publish')
    publication = reply['publication_id']

    for stops in (False, True):
        switch_older_problems(h, stops)
        draft = h.workspace(f'Follow-up {stops}', base=publication)
        detail = h.detail(draft)
        row = on(detail['shifts'], 6)
        unsupervised = on(detail['shifts'], 5)['id']
        participants = [{key: participant.get(key) for key in
                         ('person_id', 'start', 'end', 'participation', 'supervisor_person_id')}
                        for participant in row['participants']]
        for participant in participants:
            if participant['person_id'] == trainee:
                participant['overtime'] = True
        changed = h.command('coordinator', 'shift.update', {
            'workspace_id': draft['id'], 'shift_id': row['id'], 'participants': participants,
            'assignment_type_id': row['assignment_type_id'], 'location_id': row['location_id'],
            'service_ids': row['service_ids'], 'start': row['start'], 'end': row['end'],
        }, revision=draft['revision'])['workspace']
        result = h.lifecycle(changed, 'submit', status=422 if stops else 200)
        if stops:
            assert result['error']['code'] == 'VALIDATION_FAILED'
            assert _supervisor(result['error']['details']['findings']) == [(unsupervised, 'error', False)]
        else:
            assert result['workspace']['status'] == 'submitted'
