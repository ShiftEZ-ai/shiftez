"""Approval patches must detach reader-specific evidence without copying the entire check twice."""
from copy import deepcopy
from types import SimpleNamespace

from apps.api import models as m
from apps.api.serialization import fast_json_bytes, schedule_check
from apps.api.services import workspace_detail
from apps.api.services.finding_privacy import seed_policy_cache
from tests.test_leave_disclosure_walk import DETAILS, SHOWN, WHEN, LeaveRows, reader


class ApprovalRows(LeaveRows):
    def __init__(self, validation):
        super().__init__()
        self.deleted = []
        self.workspace = SimpleNamespace(
            id='w', department_id='department', revision=2, status='approved', base_publication_id=None,
            validation=validation, accepted_issues=[], rule_adjustments=[], target_overrides=[],
            review_snapshot={'stages': [{'roles': ['approver']}]},
        )
        seed_policy_cache(self, [{'id': 'foreign', 'department_id': 'other', 'name': 'Renamed rule'}])

    def get(self, model, ident, **kwargs):
        if model is m.Workspace:
            assert ident == self.workspace.id
            return self.workspace
        if model is m.Organisation:
            return SimpleNamespace(timezone='UTC', input_revision=3, availability_revision=4)
        assert model is m.Department
        return SimpleNamespace(leave_reason_display=self.mode, generation_defaults={})

    def scalars(self, statement):
        if statement.column_descriptions[0]['entity'] in (m.Approval, m.SwapRequest):
            return []
        return super().scalars(statement)


def approval():
    shared = {'code': 'UNAVAILABLE', 'severity': 'warning', 'detail': {'values': [1]}}
    findings = [{'code': 'UNAVAILABLE', 'severity': 'warning', 'person_id': person, **WHEN,
                 'detail': {'derived_findings': [shared]}} for person in ('p', 'other')]
    db = ApprovalRows({
        'fingerprint': 'fp', 'findings': findings,
        'coverage': [{'shift_id': 's', 'status': 'covered', 'seats': [{'person_id': 'p'}],
                      'availability_basis': ['private']}],
        'fix_list_context': {'sources': {'foreign': {'kind': 'min_rest', 'name': 'Original rule'}}},
        'score': {'score': 91, 'why': [{'text': 'Original rule'}], 'people': {'p': {'issues': []}}},
    })
    saved = dict(id='w', name='Example', status='approved', revision=2, submitted_at=None,
                 accepted_issues=[], purpose='alternative')
    return db, {'workspace': saved, 'approval_base_revision': 1}


def test_approval_skips_the_extra_copy_of_discarded_evidence():
    class Counted(list):
        copies = 0

        def __deepcopy__(self, memo):
            self.copies += 1
            return deepcopy(list(self), memo)

    db, result = approval()
    row = db.workspace.validation['coverage'][0]
    evidence = row['availability_basis'] = Counted(row['availability_basis'])
    actor = reader('approver')
    reply = workspace_detail.approval_reply(db, actor, result, current_fingerprint='fp')
    assert 'availability_basis' not in reply['approval_detail']['validation']['coverage'][0]
    assert evidence.copies == 0
    direct = workspace_detail.reader_validation(db, actor, db.workspace, 'fp')
    direct['coverage'][0]['availability_basis'].clear()
    assert evidence == ['private']


def test_approval_and_direct_reads_isolate_nested_findings_and_review_evidence():
    db, result = approval()
    workspace = db.workspace
    sources = [workspace.validation, workspace.review_snapshot, result]
    before = deepcopy(sources)
    previous = workspace_detail.approval_reply(db, reader('approver'), result, current_fingerprint='fp')
    encoded = fast_json_bytes(previous)
    for actor, shown in [(reader('programme_lead'), SHOWN), (reader('auditor', support='grant'), None),
                         (reader('approver'), DETAILS)]:
        reply = workspace_detail.approval_reply(db, actor, result, current_fingerprint='fp')
        detail = reply['approval_detail']
        validation = detail['validation']
        direct = workspace_detail.reader_validation(db, actor, workspace, 'fp')
        expected = fast_json_bytes(schedule_check(direct))
        assert 'fix_list_context' not in validation
        assert validation['score']['why'] == [{'text': 'Rest rule of another department'}]
        own, other = validation['findings']
        assert own.get('leave') == own['detail']['derived_findings'][0].get('leave') == shown
        assert 'leave' not in other and 'leave' not in other['detail']['derived_findings'][0]
        for check in (direct, validation):
            assert fast_json_bytes(validation) == expected
            child = check['findings'][0]['detail']['derived_findings'][0]
            child['detail']['values'].clear()
            if shown:
                child['leave'].clear()
            check['coverage'][0]['seats'][0]['person_id'] = 'edited'
            check['score']['people']['p']['issues'].append({'text': 'edited'})
            assert sources == before
        detail['review_snapshot']['stages'][0]['roles'].clear()
        assert sources == before
        assert fast_json_bytes(previous) == encoded
    workspace.validation['coverage'][0]['seats'].clear()
    workspace.review_snapshot['stages'].clear()
    assert fast_json_bytes(previous) == encoded
