"""A hypothetical absence must agree with recording the same synthetic facts, without a trial write."""
from datetime import datetime

from apps.api import publication_rules
from packages.contracts.schemas import PUBLISHED_RULES_UNKNOWN
from packages.domain.validation import finding_observations

from .api_security_support import db_digest
from .test_handover_overlap import KIND, activate, handover
from .test_leave_types import absence, selected, value
from .test_planning_groups_drafts import private
from .test_supervisor_options import supervised, seat, NIGHT


def body(h, *people):
    return dict(kind='recorded_leave', person_ids=list(people), leave_type_id=selected(h)['id'],
                start='2026-10-04T00:00:00+02:00', end='2026-10-05T00:00:00+02:00')


def preview(h, w, data, role='coordinator', status=200):
    reply = h.client(role).post(f"/api/workspaces/{w['id']}/leave-preview", json=data)
    assert reply.status_code == status, reply.text
    return reply.json()


def observation(row):
    detail = row.get('detail') or row
    return (row['code'], row['severity'], datetime.fromisoformat(row['start']), datetime.fromisoformat(row['end']),
            detail.get('required', detail.get('minimum_minutes')), detail.get('available', detail.get('observed_minutes')))


def test_preview_matches_record_and_recheck_for_cover_supervision_and_prorated_quota(h):
    case = supervised(h, grant={}, minimum=2)
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
              'window_alignment': 'calendar_week', 'metric': 'duties', 'comparison': 'minimum',
              'amount': 7, 'proration_weekdays': list(range(7)), 'proration_bounds': 'minimum'},
             {'person_id': case.supervisor})
    w = h.shift(h.workspace(), typ=case.typ, people=[seat(case.trainee, participation='trainee'),
                seat(case.supervisor, participation='supervisor')])['workspace']
    request = body(h, case.supervisor)
    saved = db_digest(h.app.state.engine)
    result = preview(h, w, request)
    assert preview(h, w, request) == result
    assert db_digest(h.app.state.engine) == saved
    assert not result['before'] and result['quotas_complete']
    assert {r['area'] for r in result['after']} == {'cover', 'supervision', 'unavailable'}
    assert {r['code'] for r in result['after']} == {'UNAVAILABLE', 'COVERAGE_GAP', 'SUPERVISION_GAP'}
    [change] = result['quota_changes']
    assert change['before'] == {'actual': 1, 'amount': 7, 'status': 'below_minimum'}
    assert change['after'] == {'actual': 1, 'amount': 6, 'status': 'below_minimum'}
    absence(h, person_id=case.supervisor, start=request['start'], end=request['end'])
    h.lifecycle(w, 'validate')
    check = h.detail(w)['workspace']['validation']
    [quota] = check['quota_report']['rows']
    assert change['after'] == {k: quota[k] for k in change['after']}
    assert {observation(row) for row in result['after']} == {
        observation(row) for row in finding_observations(check) if row['code'] in {'COVERAGE_GAP', 'SUPERVISION_GAP', 'UNAVAILABLE'}}
    again = preview(h, w, request)
    assert again['after'] == again['before'] == again['quota_changes'] == []


def test_preview_is_half_open_scoped_to_one_rota_and_respects_nonblocking_types(h):
    a, b = h.seed['people'][:2]
    w = h.shift(h.workspace(), *NIGHT, people=[a, b])['workspace']
    h.shift(h.workspace('Another rota'), *NIGHT, people=[a])
    data = {**body(h, a, b), 'start': '2026-10-05T00:00:00+02:00', 'end': NIGHT[1]}
    result = preview(h, w, data)
    assert [r['area'] for r in result['after']].count('unavailable') == 2
    assert any(r['area'] == 'cover' and r['available'] == 0 for r in result['after'])
    assert not preview(h, w, {**data, 'start': NIGHT[1], 'end': '2026-10-05T10:00:00+02:00'})['after']
    typ = selected(h, 'STUDY')
    h.configure('leave_types', value(typ, counts_as_unavailable=False), typ['id'], typ['revision'])
    assert preview(h, w, {**data, 'leave_type_id': typ['id']}) == {
        'counts_as_unavailable': False, 'before': [], 'after': [], 'quotas_complete': True, 'quota_changes': []}


def test_private_drafts_notes_and_unauthorised_roles(h):
    a, b = h.seed['people'][:2]
    w = h.shift(h.workspace(), people=[a, b])['workspace']
    data = body(h, a)
    for role in ('staff', 'auditor', 'approver', 'operator'):
        assert preview(h, w, data, role, 403)['error']['code'] == 'FORBIDDEN'
    assert preview(h, private(h, role='admin'), data, status=404)['error']['code'] == 'NOT_FOUND'
    preview(h, w, {**data, 'private_reason': 'Never part of this read'}, status=422)
    preview(h, w, {**data, 'person_ids': [a, a]}, status=422)
    note = 'Synthetic confidential text'
    stored = absence(h, person_id=b, private_reason=note)
    result = preview(h, w, data)
    assert result['after']
    for marker in (note, b, stored['id'], stored['leave_type_id'], 'private_reason', 'message', 'detail'):
        assert marker not in str(result)


def test_published_leave_preview_does_not_change_the_issued_rota(h):
    w = h.shift(h.workspace())['workspace']
    publication = h.publish(w)
    data = body(h, h.seed['people'][0])
    path = '/api/publications/' + publication['publication_id']
    before = h.get('coordinator', path)['snapshot']
    saved = db_digest(h.app.state.engine)
    result = preview(h, w, data)
    assert {r['area'] for r in result['after']} >= {'cover', 'unavailable'}
    assert result['quotas_complete'] and not result.get('rules_note')
    assert db_digest(h.app.state.engine) == saved
    assert h.get('coordinator', path)['snapshot'] == before


def publish_without_rules(h, w, monkeypatch):
    # Simulate a publication from before publication_rules was stored, as in test_publication_rules.
    with monkeypatch.context() as earlier:
        earlier.setattr(publication_rules, 'keep', lambda *args: None)
        h.publish(w)


def test_preview_warns_when_published_rules_are_unknown(h, monkeypatch):
    w = h.shift(h.workspace())['workspace']
    publish_without_rules(h, w, monkeypatch)
    result = preview(h, w, body(h, h.seed['people'][1]))
    assert result['before'] == result['after'] == result['quota_changes'] == []
    assert not result['quotas_complete']
    assert result['rules_note'] == PUBLISHED_RULES_UNKNOWN
    affected = preview(h, w, body(h, h.seed['people'][0]))
    assert affected['rules_note'] == PUBLISHED_RULES_UNKNOWN
    assert any(r['area'] == 'cover' for r in affected['after'])


def test_preview_matches_recorded_leave_interrupting_only_handover_cover(h):
    first, second = h.seed['people'][:2]
    row = handover(h, cover_from=16, who={'conditions': [{'field': 'person_ids', 'values': [first, second]}]})
    activate(h, row)
    w = h.shift(h.workspace(), people=[first])['workspace']
    w = h.shift(w, '2026-10-04T11:30:00+02:00', '2026-10-04T15:00:00+02:00', people=[second],
                typ=row['settings'][KIND]['to_type_id'])['workspace']
    # Ordinary cover starts at 11:46. Neither remaining 14-minute fragment is long enough.
    data = {**body(h, second), 'start': '2026-10-04T11:44:00+02:00', 'end': '2026-10-04T11:46:00+02:00'}
    result = preview(h, w, data)
    absence(h, person_id=second, start=data['start'], end=data['end'])
    h.lifecycle(w, 'validate')
    check = h.detail(w)['workspace']['validation']
    [gap] = [r for r in finding_observations(check) if r['code'] == 'HANDOVER_OVERLAP']
    assert gap['severity'] == 'error'
    assert (gap['detail']['observed_minutes'], gap['detail']['minimum_minutes']) == (14, 15)
    assert not result['before']
    assert [observation(r) for r in result['after'] if r['area'] == 'cover'] == [observation(gap)]
