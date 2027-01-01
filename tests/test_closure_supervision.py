"""Read-only absence closure decisions on synthetic draft rotas."""
from copy import deepcopy

import pytest

from packages.contracts.schemas import Supervision
from packages.domain.recurrence import automatic_closure_candidates, closure_proposal
from packages.domain.time import aware
from tests.rota_strategies import CLINIC, DEPARTMENT, RANK, participant, policy, snapshot, uid


USUAL, TRAINEE, BACKUP, JUNIOR, SKILL = map(uid, ('p0', 'p1', 'p2', 'junior', 'supervise'))


def supervised(*, minimum=True, backups=0, duties=('day',), placed=()):
    data = snapshot(dict(first='2027-06-14', zone='Etc/UTC', people=4,
                         duties=[[0, kind] for kind in duties], cover={kind: [1, 3] for kind in duties},
                         rules=[], leave=[[0, 0]], placed=[[0, person] for person in placed]))
    data['categories'][JUNIOR] = {**data['categories'][RANK], 'id': JUNIOR, 'name': 'Synthetic trainee'}
    data['memberships'][1]['category_id'] = JUNIOR
    data['capabilities'][SKILL] = dict(id=SKILL, name='Synthetic supervisor', active=True,
                                       starts_on='2020-01-01', ends_on=None)
    for pid in [USUAL, *[BACKUP, uid('p3')][:backups]]:
        data['grants'].append(dict(id=uid('grant' + pid), person_id=pid, capability_id=SKILL,
                                   department_id=DEPARTMENT, service_id=None, assignment_type_id=None,
                                   location_id=None, active=True, starts_on='2020-01-01', ends_on=None))
    for shift in data['shifts']:
        shift.update(series_id=uid('series' + shift['id']),
                     series_snapshot={'definition': {'default_person_ids': [USUAL]}})
        for typ in (shift['type_snapshot'], data['types'][shift['assignment_type_id']]):
            typ['definition']['supervision'] = Supervision(
                capability_id=SKILL, trainee_category_ids=[JUNIOR], trainees_per_supervisor=2).model_dump(mode='json')
    data['policies'] = [policy('close', {'kind': 'absence_closure', 'auto_close': True}, {'service_ids': [CLINIC]})]
    if minimum:
        data['policies'].append(policy('trainee', {'kind': 'minimum_cover', 'minimum': 1},
                                       {'category_ids': [JUNIOR], 'service_ids': [CLINIC]}))
    return data


def preview(data):
    before = deepcopy(data)
    rows = closure_proposal(data, min(aware(s['start']) for s in data['shifts']),
                            max(aware(s['end']) for s in data['shifts']))
    assert [c['shift_id'] for c in automatic_closure_candidates(data)] == [
        row['shift_id'] for row in rows if row['auto_close_eligible']]
    assert data == before
    return rows


@pytest.mark.parametrize('placed', [(), (0,)])
def test_only_the_session_needs_a_trainee_when_its_sole_supervisor_is_away(placed):
    [row] = preview(supervised(placed=placed))
    assert {line['kind'] for line in row['required_by']} == {'staffing', 'cover'}
    assert row['auto_close_eligible']
    assert row['closure_allowed'] and not row['selected']


@pytest.mark.parametrize('minimum', [False, True])
def test_unassigned_supervisor_keeps_the_session_open(minimum):
    [row] = preview(supervised(minimum=minimum, backups=1))
    assert not row['auto_close_eligible']
    assert row['auto_close_blocker'] == 'alternate_supervisor'


@pytest.mark.parametrize('exclusion', ['leave', 'fixed_pool', 'rank', 'restriction', 'booked', 'expired'])
def test_ineligible_or_unavailable_backup_cannot_keep_a_session_open(exclusion):
    data = supervised(backups=1)
    [shift] = data['shifts']
    if exclusion == 'leave':
        data['availability'].append({**data['availability'][0], 'id': uid('away'), 'person_id': BACKUP,
                                     'start': '2027-06-14T15:59:00+00:00'})
    elif exclusion == 'fixed_pool':
        shift['series_snapshot']['definition']['usual_assignees_fixed'] = True
    elif exclusion == 'rank':
        data['memberships'][2]['category_id'] = JUNIOR
    elif exclusion == 'restriction':
        data['policies'].append(policy('restricted', {'kind': 'restriction', 'weekdays': [0]}, {'person_id': BACKUP}))
    elif exclusion == 'booked':
        peer = {**shift, 'id': uid('peer'), 'series_snapshot': None, 'series_id': None, 'locked': True}
        peer['participants'] = [participant(peer['id'], BACKUP, peer['start'], peer['end'])]
        data['shifts'].append(peer)
        data['focus_ids'].append(peer['id'])
    else:
        data['grants'][-1]['ends_on'] = '2027-06-14'
    [row] = preview(data)
    assert row['auto_close_eligible']


@pytest.mark.parametrize('duties', [('day', 'day'), ('day', 'late')])
def test_overlapping_sessions_cannot_both_rely_on_one_backup(duties):
    data = supervised(minimum=False, backups=1, duties=duties)
    rows = preview(data)
    assert len(rows) == 2
    assert all(row['auto_close_blocker'] == 'supervision_unproven' and row['auto_close_review']
               and not row['selected'] and not row['auto_close_eligible'] for row in rows)
    enough = preview(supervised(minimum=False, backups=2, duties=duties))
    assert [row['auto_close_blocker'] for row in enough] == ['alternate_supervisor'] * 2


def test_nonoverlapping_sessions_can_share_a_backup_only_if_joint_limits_allow():
    data = supervised(minimum=False, backups=1, duties=('day', 'night'))
    data['availability'][0]['end'] = data['shifts'][1]['end']
    assert [row['auto_close_blocker'] for row in preview(data)] == ['alternate_supervisor'] * 2
    data['policies'].append(policy('rest', {'kind': 'min_rest', 'hours': 10}))
    assert [row['auto_close_blocker'] for row in preview(data)] == ['supervision_unproven'] * 2


@pytest.mark.parametrize('evidence', ['missing', 'unresolved'])
def test_incomplete_backup_evidence_requires_review(evidence):
    data = supervised(backups=1)
    if evidence == 'missing':
        del data['grants']
    else:
        data['availability'].append({**data['availability'][0], 'id': uid('unknown'), 'person_id': BACKUP,
                                     'unresolved': True})
    [row] = preview(data)
    assert row['auto_close_blocker'] == 'supervision_unproven' and not row['auto_close_eligible']


@pytest.mark.parametrize('aggregation,ranks', [('service_group', [JUNIOR]), ('assignment', []),
                                                ('assignment', [JUNIOR, RANK])])
def test_independent_minimum_survives_even_without_a_pool(aggregation, ranks):
    data = supervised(duties=('day', 'late'))
    data['policies'].append(policy('independent', {'kind': 'minimum_cover', 'aggregation': aggregation, 'minimum': 1},
                                   {'service_ids': [CLINIC], 'category_ids': ranks}))
    rows = preview(data)
    assert [row['auto_close_blocker'] for row in rows] == ['mandatory_cover'] * 2
    assert all(not row['auto_close_eligible'] for row in rows)


@pytest.mark.parametrize('placed', [(1,), (2,), (1, 2)])
def test_never_close_over_a_remaining_assignment_even_with_cover_gate_off(placed):
    data = supervised(placed=placed, backups=1)
    data['policies'][0]['definition']['rule']['block_when_mandatory_cover_affected'] = False
    [row] = preview(data)
    assert not row['auto_close_eligible'] and row['auto_close_blocker'] == 'protected_participants'


def test_protected_manual_work_and_legacy_gate():
    data = supervised(placed=(0,))
    [shift] = data['shifts']
    seat = shift['participants'][0]
    seat.update(fixed=True, source='manual')
    assert preview(data)[0]['auto_close_blocker'] == 'protected_participants'
    seat.update(source='recurring')
    assert preview(data)[0]['auto_close_eligible']
    shift['series_modified'] = True
    assert preview(data)[0]['auto_close_blocker'] == 'protected_session'
    shift['series_modified'] = False
    data['policies'][0]['definition']['rule']['mandatory_cover_block_scope'] = 'all_mandatory'
    assert preview(data)[0]['auto_close_blocker'] == 'mandatory_cover'


@pytest.mark.parametrize('field', ['cancelled', 'closed', 'locked'])
def test_inactive_or_locked_sessions_are_never_proposed(field):
    data = supervised()
    data['shifts'][0][field] = True
    assert preview(data) == []


@pytest.mark.parametrize('changes', [{'status': 'published'}, {'archived_at': '2027-02-03'},
                                     {'base_publication_id': uid('published')}])
def test_auto_closure_protects_issued_and_archived_work(changes):
    data = supervised()
    data['workspace'].update(changes)
    assert not preview(data)[0]['auto_close_eligible']


def test_an_independent_quota_survives_the_batch_but_each_single_close_is_safe():
    data = supervised(placed=(0,), duties=('day', 'night'))
    _, night = data['shifts']
    data['availability'][0]['end'] = night['end']
    night['participants'] = [participant(night['id'], USUAL, night['start'], night['end'])]
    data['quota_context'] = {'start': '2027-06-01T00:00:00+00:00', 'end': '2027-07-01T00:00:00+00:00',
                             'complete': True}
    data['policies'].append(policy('independent', {
        'kind': 'block_quota', 'starts_on': '2027-06-14', 'ends_on': '2027-06-19',
        'metric': 'duties', 'comparison': 'minimum', 'amount': 1}, {'person_id': USUAL}))
    assert [row['auto_close_blocker'] for row in preview(data)] == ['cover_unproven'] * 2
    for sid in data['focus_ids']:
        assert [row['shift_id'] for row in automatic_closure_candidates(data, shift_ids=[sid])] == [sid]
    assert automatic_closure_candidates(data, shift_ids=[]) == []


@pytest.mark.parametrize('change', [{'unresolved': True}, {'retracted': True}])
def test_absence_must_be_confirmed_before_closing(change):
    data = supervised()
    data['availability'][0].update(change)
    [row] = preview(data)
    assert row['auto_close_blocker'] == 'absence_unproven'
    assert not row['selected'] and not row['auto_close_eligible']


@pytest.mark.parametrize('collection', ['memberships', 'eligibilities'])
def test_missing_backup_qualification_needs_review_but_an_ended_record_is_conclusive(collection):
    data = supervised(backups=1)
    record = data[collection].pop(2)
    assert record['person_id'] == BACKUP
    [row] = preview(data)
    assert row['auto_close_blocker'] == 'supervision_unproven'
    assert row['auto_close_review'] and not row['selected'] and not row['auto_close_eligible']
    data[collection].append({**record, 'ends_on': '2027-06-14'})
    assert preview(data)[0]['auto_close_eligible']


@pytest.mark.parametrize('limit', [
    {'mode': 'capacity', 'maximum': 0},
    {'mode': 'capacity', 'maximum': 0, 'trainee_category_ids': [JUNIOR]},
    {'mode': 'allowed_ranks', 'trainee_category_ids': [RANK]},
])
def test_an_alternate_must_have_capacity_for_the_actual_trainee_rank(limit):
    data = supervised(backups=1)
    data['policies'].append(policy('limit', {'kind': 'supervision_limit', **limit}, {'person_id': BACKUP}))
    [row] = preview(data)
    assert row['auto_close_blocker'] == 'supervision_unproven'
    assert not row['auto_close_eligible'] and row['auto_close_review']
    data['policies'][-1] = policy('limit', {'kind': 'supervision_limit', 'mode': 'allowed_ranks',
                                           'trainee_category_ids': [JUNIOR]}, {'person_id': BACKUP})
    assert preview(data)[0]['auto_close_blocker'] == 'alternate_supervisor'


def overtime_backup(data):
    data['eligibilities'][2]['duty_mode'] = 'overtime'
    data['policies'].append(policy('offer', {'kind': 'allocation_overtime'}, {'person_id': BACKUP}, 'advisory'))


@pytest.mark.parametrize('extra', [False, True])
def test_overtime_only_backup_needs_live_permission_and_the_correct_trial_mode(extra):
    data = supervised(backups=1, minimum=False)
    [shift] = data['shifts']
    for typ in (shift['type_snapshot'], data['types'][shift['assignment_type_id']]):
        typ['definition']['extra_cover'] = extra
    overtime_backup(data)
    assert preview(data)[0]['auto_close_blocker'] == 'alternate_supervisor'
    data['_overtime_current_offers'] = []
    assert preview(data)[0]['auto_close_eligible']
    del data['_overtime_current_offers']
    data['policies'].pop()
    assert preview(data)[0]['auto_close_eligible']


@pytest.mark.parametrize('extra', [False, True])
@pytest.mark.parametrize('metric,limit,expected', [
    ('duties', 1, 'alternate_supervisor'),
    ('lead_turns', 1, 'alternate_supervisor'),
    ('lead_turns', 0, 'supervision_unproven'),
])
def test_voluntary_overtime_backup_must_trial_the_authorized_role(extra, metric, limit, expected):
    data = supervised(backups=1, minimum=False)
    [shift] = data['shifts']
    for typ in (shift['type_snapshot'], data['types'][shift['assignment_type_id']]):
        typ['definition'].update(extra_cover=extra, lead={'minimum': 0})
    data['eligibilities'][2]['duty_mode'] = 'overtime'
    scope = {'person_id': BACKUP}
    cap = policy('cap', {'kind': 'block_quota', 'starts_on': '2027-06-14', 'ends_on': '2027-06-19',
                         'metric': metric, 'comparison': 'maximum', 'amount': limit}, scope)
    offer = policy('standing', {'kind': 'allocation_overtime', 'required_policy_ids': [cap['id']],
                                'volunteer_required': True}, scope, 'advisory')
    request = policy('accepted', {'kind': 'allocation_overtime'}, scope, 'advisory')
    request.update(_overtime_request=True, _overtime_dates=['2027-06-14'], _overtime_source={'policy_id': offer['id']})
    data['policies'].extend([cap, offer, request])
    data['_overtime_authority'] = [{'sources': [cap['id']], 'pins': [cap['id']], 'cap': cap}]
    data['_overtime_current_offers'] = [{'sources': [offer['id']], 'offer': offer}]
    data['quota_context'] = {'start': '2027-06-01T00:00:00+00:00', 'end': '2027-07-01T00:00:00+00:00',
                             'complete': True}
    [row] = preview(data)
    assert not row['auto_close_eligible']
    assert row['auto_close_blocker'] == expected
    for typ in (shift['type_snapshot'], data['types'][shift['assignment_type_id']]):
        typ['definition']['lead']['category_ids'] = [JUNIOR]
    assert preview(data)[0]['auto_close_eligible'] == (metric == 'lead_turns')
    data['policies'].remove(request)
    assert preview(data)[0]['auto_close_eligible']


def test_overtime_cannot_bypass_shared_capacity_restrictions_or_population():
    data = supervised(backups=1, duties=('day', 'late'))
    overtime_backup(data)
    assert [row['auto_close_blocker'] for row in preview(data)] == ['supervision_unproven'] * 2
    data['planning_population'] = {sid: [TRAINEE] for sid in data['focus_ids']}
    assert all(row['auto_close_eligible'] for row in preview(data))
    del data['planning_population']
    data['policies'].append(policy('restricted', {'kind': 'restriction', 'weekdays': [0]}, {'person_id': BACKUP}))
    assert all(row['auto_close_eligible'] for row in preview(data))
