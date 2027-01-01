"""Per-person limits for open places, including peers whose credit can change during a trial."""
from copy import deepcopy

import pytest

from packages.contracts.schemas import TypeDefinition
from packages.domain import candidate_evidence, validation
from packages.domain.validation import evaluate, finding_observations

from .test_fix_list_open_place_limits import _policy, _snapshot, _uid

OPEN = _uid('open')
PEER = _uid('peer')
PEER_IDS = ('00000000-0000-4000-8000-000000000001', 'ffffffff-ffff-4fff-8fff-ffffffffffff')
TYPE = _uid('type-sat-clinic')
SERVICE = _uid('service-sat-clinic')
OTHER = _uid('other-service')
PERSON = _uid('person-0')
START = '2026-10-17T08:00:00+02:00'
END = '2026-10-17T16:00:00+02:00'
DUTY = {'id': OPEN, 'start': START, 'end': END}
OVERLAP = {'name': 'Another duty at this time', 'rule_id': None, 'personal': False, 'count': 1}
UNAVAILABLE = {'name': 'Unavailability', 'rule_id': None, 'personal': False, 'count': 1}
SUPERVISION = {'name': 'Supervision', 'rule_id': None, 'personal': False, 'count': 1}


def _cause(data):
    before = deepcopy(data)
    result = evaluate(data)
    assert data == before
    [gap] = [row for row in finding_observations(result)
             if row['code'] == 'COVERAGE_GAP' and row['shift_id'] == OPEN]
    assert gap['cause']['code'] == 'unfilled'
    return gap['cause']


def _limit(name, count=1):
    return {'name': name, 'rule_id': _uid(f'policy-{name}'), 'personal': False, 'count': count}


def _cap(maximum=1, **kwargs):
    return _policy('Duty capacity', {'kind': 'maximum_participants', 'maximum': maximum}, **kwargs)


@pytest.mark.parametrize('cap', [_cap(), _cap(0, scope={'service_ids': [OTHER]})],
                         ids=['room-for-one', 'other-service-closed'])
def test_assignment_ceiling_cannot_bind_no_candidate_trial(cap, monkeypatch):
    data = _snapshot(shifts=[DUTY], policies=[cap], extra_services=[(OTHER, 'Other')])
    trials = []
    compare = candidate_evidence.new_candidate_findings

    def counted(*args, **kwargs):
        trials.append(1)
        return compare(*args, **kwargs)

    monkeypatch.setattr(candidate_evidence, 'new_candidate_findings', counted)
    assert 'limit_blocks' not in _cause(data)
    assert not trials


def _shared(kind, *, peer_id=PEER, peer_start=START):
    # One person can cover the morning but has protected time in the afternoon.
    # Their existing duty counts by override until the trial double-books them.
    lead = kind == 'lead'
    if lead:
        policy = _policy('Concurrent lead', {
            'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 1,
            'count_scope': 'concurrent_duties',
        })
    else:
        policy = _policy('Pooled cover', {'kind': 'minimum_cover', 'minimum': 1, 'aggregation': 'service_group'},
                         scope={'service_ids': [OTHER] if kind == 'peer-only' else [SERVICE, OTHER]})
    data = _snapshot(
        shifts=[{**DUTY, 'id': peer_id, 'start': peer_start, 'service_ids': [OTHER], 'people': [PERSON]}, DUTY],
        policies=[policy],
        extra_services=[(OTHER, 'Other')],
        availability=[{'id': _uid('away'), 'person_id': PERSON, 'kind': 'protected_time',
                       'start': '2026-10-17T12:00:00+02:00', 'end': END}],
    )
    definition = TypeDefinition(
        requirements=[{'from_minute': 0, 'to_minute': 240, 'minimum': 1, 'maximum': 2}],
        allow_shared_services=True, shared_duty_reason='Concurrent duties',
    ).model_dump(mode='json')
    data['types'][TYPE]['definition'] = definition
    for shift in data['shifts']:
        shift['type_snapshot']['definition'] = deepcopy(definition)
    data['shifts'][0]['participants'][0].update(team_lead=lead, override_reason='Afternoon cover')
    return data


def _shared_blocks(kind):
    return {
        'eligible_people': 1,
        'limits': [OVERLAP, _limit('Concurrent lead' if kind == 'lead' else 'Pooled cover'), UNAVAILABLE],
    }


@pytest.mark.parametrize('kind', ['lead', 'pooled'])
def test_concurrent_duty_loses_credit_on_double_booking(kind):
    assert _cause(_shared(kind))['limit_blocks'] == _shared_blocks(kind)


@pytest.mark.parametrize('peer_id', PEER_IDS)
@pytest.mark.parametrize('kind', ['lead', 'pooled', 'peer-only'])
def test_staggered_override_loss_follows_the_shared_finding_anchor(kind, peer_id):
    data = _shared(kind, peer_id=peer_id, peer_start='2026-10-17T07:00:00+02:00')
    _assert_shared_loss(data, kind, peer_id if kind == 'peer-only' else min(peer_id, OPEN))


@pytest.mark.parametrize('peer_id', PEER_IDS)
@pytest.mark.parametrize('kind', ['pooled', 'lead'])
@pytest.mark.parametrize('occupied', [False, True], ids=['empty', 'no-override'])
def test_existing_shared_gap_is_not_a_new_limit(kind, peer_id, occupied):
    data = _shared(kind, peer_id=peer_id, peer_start='2026-10-17T07:00:00+02:00')
    participants = data['shifts'][0]['participants']
    participants[0].pop('override_reason')
    if not occupied:
        participants.clear()
    before = deepcopy(data)
    baseline, changes = _shared_trial(data)
    code = 'LEAD_GAP' if kind == 'lead' else 'SCOPED_COVERAGE_GAP'
    assert any(row['code'] == code and row['severity'] == 'error' for row in finding_observations(baseline))
    assert {row['code'] for row in changes if row['severity'] == 'error'} == (
        {'TIME_OVERLAP', 'UNAVAILABLE'} if occupied else {'UNAVAILABLE'}
    )
    limits = [OVERLAP, UNAVAILABLE] if occupied else [UNAVAILABLE]
    _assert_shared_blocks(data, {'eligible_people': 1, 'limits': limits})
    assert data == before


@pytest.mark.parametrize('peer_id', PEER_IDS)
@pytest.mark.parametrize('occupied', [False, True], ids=['new-trigger', 'existing-trigger'])
def test_conditional_pool_only_blocks_when_the_trial_triggers_cover(peer_id, occupied):
    data = _shared('pooled', peer_id=peer_id)
    data['policies'] = [_policy('Pooled cover', {
        'kind': 'minimum_cover', 'minimum': 1, 'aggregation': 'service_group', 'when_person_ids': [PERSON],
    }, scope={'service_ids': [SERVICE, OTHER]})]
    participants = data['shifts'][0]['participants']
    if occupied:
        participants[0].pop('override_reason')
    else:
        participants.clear()
    before = deepcopy(data)
    _, changes = _shared_trial(data)
    blocker = 'TIME_OVERLAP' if occupied else 'SCOPED_COVERAGE_GAP'
    assert {row['code'] for row in changes if row['severity'] == 'error'} == {blocker, 'UNAVAILABLE'}
    limits = [OVERLAP if occupied else _limit('Pooled cover'), UNAVAILABLE]
    _assert_shared_blocks(data, {'eligible_people': 1, 'limits': limits})
    assert data == before


def test_selected_third_duty_reports_lost_cover_without_its_existing_shortfall():
    data = _shared('pooled', peer_start='2026-10-17T07:00:00+02:00')
    anchor = _uid('selected')
    data['shifts'].append(dict(data['shifts'][1], id=anchor, service_ids=[OTHER]))
    data['focus_ids'].append(anchor)
    data['generation_session_ids'] = [anchor]
    assert any(row['code'] == 'COVERAGE_GAP' and row['shift_id'] == anchor
               for row in finding_observations(evaluate(data, explain_findings=False)))
    _assert_shared_loss(data, 'pooled', anchor)


def _shared_trial(data):
    trial = deepcopy(data)
    trial['shifts'][1]['participants'] = [
        dict(id=_uid('candidate'), person_id=PERSON, shift_id=OPEN, start=START, end=END,
             participation='staff', overtime=False, team_lead=False, override_reason=None),
    ]
    baseline = evaluate(data, explain_findings=False)
    return baseline, candidate_evidence.new_candidate_findings(baseline, evaluate(trial, explain_findings=False))


def _handover_rule():
    return _policy('Handover', {
        'kind': 'handover_overlap', 'service_id': SERVICE, 'minutes': 15,
        'from_type_id': TYPE, 'from_start': '07:00', 'to_type_id': TYPE, 'to_start': '08:00',
    })


def _handover(peer_id, *, ambiguous=False, blocked=False):
    outgoing = {**DUTY, 'id': peer_id, 'start': '2026-10-17T07:00:00+02:00'}
    shifts = [outgoing, DUTY]
    if ambiguous:
        shifts.append({**outgoing, 'id': _uid('duplicate-outgoing')})
    if blocked:
        shifts.append({**DUTY, 'id': PEER, 'people': [PERSON], 'service_ids': [OTHER]})
    data = _snapshot(shifts=shifts, policies=[_handover_rule()], extra_services=[(OTHER, 'Other')])
    if blocked:
        _require_supervision(data)
    return data


@pytest.mark.parametrize('peer_id', PEER_IDS)
@pytest.mark.parametrize('ambiguous', [False, True])
@pytest.mark.parametrize('blocked', [False, True])
def test_existing_handover_does_not_block_the_incoming_duty(peer_id, ambiguous, blocked):
    data = _handover(peer_id, ambiguous=ambiguous, blocked=blocked)
    before = deepcopy(data)
    baseline, changes = _shared_trial(data)
    code = 'HANDOVER_AMBIGUOUS' if ambiguous else 'HANDOVER_OVERLAP'
    [transfer] = [row for row in finding_observations(baseline) if row['code'] == code]
    assert transfer['severity'] == 'error'
    affected = set(data['focus_ids']) - {PEER}
    assert transfer['shift_id'] == min(affected)
    assert set(transfer['detail']['affected_shift_ids']) == affected
    if not ambiguous:
        assert transfer['detail']['observed_minutes'] == 0
        assert transfer['detail']['minimum_minutes'] == 15
    assert {row['code'] for row in changes if row['severity'] == 'error'} == (
        {'TIME_OVERLAP', 'SUPERVISION_GAP'} if blocked else set()
    )
    if blocked:
        _assert_shared_blocks(data, {'eligible_people': 1, 'limits': [OVERLAP, SUPERVISION]})
    else:
        assert 'limit_blocks' not in _cause(data)
    assert data == before


def test_touching_outgoing_duty_does_not_turn_ambiguity_into_a_new_shortfall():
    data = _handover(PEER_IDS[0], ambiguous=True)
    # Only the other outgoing duty overlaps the incoming trial.
    data['shifts'][0]['end'] = START
    baseline, changes = _shared_trial(data)
    assert any(row['code'] == 'HANDOVER_AMBIGUOUS' for row in finding_observations(baseline))
    assert not [row for row in changes if row['severity'] == 'error']
    assert 'limit_blocks' not in _cause(data)


def test_handover_can_move_even_without_overlapping_duties():
    # Both earlier duties are kept for this person, but only the nearer one is focused.
    middle = '2026-10-17T07:30:00+02:00'
    data = _snapshot(shifts=[
        {'id': PEER_IDS[0], 'start': '2026-10-17T07:00:00+02:00', 'end': middle, 'people': [PERSON]},
        DUTY,
        {'id': PEER, 'start': middle, 'end': START, 'people': [PERSON]},
    ], policies=[_handover_rule()])
    baseline, changes = _shared_trial(data)
    [transfer] = [row for row in finding_observations(baseline) if row['code'] == 'HANDOVER_OVERLAP']
    assert transfer['shift_id'] == PEER_IDS[0]
    assert not [row for row in changes if row['severity'] == 'error']
    assert 'limit_blocks' not in _cause(data)


def _assert_shared_loss(data, kind, anchor):
    before = deepcopy(data)
    _, changes = _shared_trial(data)
    code = 'LEAD_GAP' if kind == 'lead' else 'SCOPED_COVERAGE_GAP'
    assert {row['shift_id'] for row in changes if row['code'] == code and row['severity'] == 'error'} == {anchor}
    _assert_shared_blocks(data, _shared_blocks(kind))
    assert data == before


def _assert_shared_blocks(data, expected):
    gaps = [row for row in finding_observations(evaluate(data))
            if row['code'] == 'COVERAGE_GAP' and row['shift_id'] == OPEN]
    assert gaps
    for gap in gaps:
        assert gap['cause']['code'] == 'unfilled'
        assert gap['cause']['limit_blocks'] == expected


def _worked(day, *people):
    return {'id': _uid(f'prior-{day}'), 'people': people,
            'start': f'2026-10-{day:02}T08:00:00+02:00', 'end': f'2026-10-{day:02}T16:00:00+02:00'}


@pytest.mark.parametrize(('days', 'rule'), [
    ((14, 15, 16), {'kind': 'max_consecutive_duty_days', 'maximum': 3, 'assignment_type_ids': [TYPE]}),
    ((14, 15), {'kind': 'rest_after_duty_run', 'run_days': 2, 'hours': 41, 'assignment_type_ids': [TYPE]}),
    ((3, 10), {'kind': 'max_consecutive_weekends', 'maximum': 2}),
    ((16,), {'kind': 'min_rest', 'hours': 17}),
    ((16,), {'kind': 'max_hours', 'hours': 12, 'window': 'week'}),
    ((16,), {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}),
])
def test_assignment_room_keeps_mandatory_person_limits(days, rule):
    data = _snapshot(shifts=[*(_worked(day, PERSON) for day in days), DUTY],
                     policies=[_cap(), _policy('Person limit', rule)])
    assert _cause(data)['limit_blocks'] == {'eligible_people': 1, 'limits': [_limit('Person limit')]}
    data['shifts'][0]['participants'] = []
    assert 'limit_blocks' not in _cause(data)


def test_blocked_pair_checks_rest_once_before_trial(monkeypatch):
    data = _snapshot(shifts=[_worked(16, PERSON), DUTY],
                     policies=[_policy('Rest', {'kind': 'min_rest', 'hours': 17})])
    checked = []
    shortest = validation.shortest_rest_hours

    def counted(snapshot, pid, *args):
        checked.append(pid)
        return shortest(snapshot, pid, *args)

    monkeypatch.setattr(validation, 'shortest_rest_hours', counted)
    assert _cause(data)['limit_blocks'] == {'eligible_people': 1, 'limits': [_limit('Rest')]}
    assert checked == [PERSON]


def _require_supervision(data):
    capability = _uid('supervisor')
    data['capabilities'][capability] = {'id': capability, 'active': True, 'starts_on': '2020-01-01'}
    definition = TypeDefinition(
        requirements=[{'minimum': 1, 'maximum': 3}],
        supervision={'trainee_category_ids': [_uid('rank-main')], 'capability_id': capability,
                     'trainees_per_supervisor': 1, 'require_pairing': False},
    ).model_dump(mode='json')
    data['types'][TYPE]['definition'] = definition
    for shift in data['shifts']:
        shift['type_snapshot']['definition'] = deepcopy(definition)


def test_assignment_room_does_not_replace_supervision():
    data = _snapshot(shifts=[DUTY], policies=[_cap()])
    _require_supervision(data)
    assert _cause(data)['limit_blocks'] == {'eligible_people': 1, 'limits': [SUPERVISION]}


def test_distinct_people_keep_all_their_blockers():
    second = _uid('person-1')
    data = _snapshot(
        ('A', 'B'), shifts=[_worked(16, PERSON), DUTY],
        policies=[_cap(0, scope={'person_ids': [PERSON, second]}), _policy('Rest', {'kind': 'min_rest', 'hours': 17}),
                  _policy('No duties', {'kind': 'max_duties', 'maximum': 0, 'window': 'week'},
                          scope={'person_ids': [second]})],
    )
    assert _cause(data)['limit_blocks'] == {
        'eligible_people': 2,
        'limits': [_limit('Duty capacity', 2), _limit('No duties'), _limit('Rest')],
    }


def test_revoked_grant_lets_one_of_two_otherwise_identical_people_cover():
    capability = _uid('named-capability')
    scope = {'conditions': {'match': 'all', 'conditions': [
        {'field': 'capability_ids', 'op': 'any', 'values': [capability]},
    ]}}
    data = _snapshot(('A', 'B'), shifts=[DUTY], policies=[_cap(0, scope=scope)])
    data['capabilities'][capability] = {'id': capability, 'active': True, 'starts_on': '2020-01-01'}
    data['grants'] = [
        {'id': _uid(f'grant-{pid}'), 'department_id': _uid('dept-main'), 'person_id': pid,
         'capability_id': capability, 'service_id': None, 'starts_on': '2020-01-01', 'revoked': False}
        for pid in sorted(data['people'])
    ]
    assert _cause(data)['limit_blocks'] == {'eligible_people': 2, 'limits': [_limit('Duty capacity', 2)]}
    data['grants'][-1]['revoked'] = True
    assert 'limit_blocks' not in _cause(data)


def test_service_cap_includes_overlapping_peer():
    data = _snapshot(
        ('A', 'B'), shifts=[DUTY, {**DUTY, 'id': PEER, 'people': [PERSON]}],
        policies=[_cap(), _policy('Service capacity', {
            'kind': 'maximum_participants', 'aggregation': 'service', 'maximum': 1,
        })],
    )
    assert _cause(data)['limit_blocks'] == {
        'eligible_people': 2,
        'limits': [OVERLAP, _limit('Service capacity')],
    }
