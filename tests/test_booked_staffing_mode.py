"""Qualification for a shared lead or a handover follows the person occupying each seat."""
from copy import deepcopy
from datetime import timedelta

import pytest
from ortools.sat.python import cp_model

from packages.contracts.schemas import GenerationOptions
from packages.domain import cp_sat, feasibility, generation, leadership, validation
from packages.domain.handover import handovers
from packages.domain.participation import presence_intervals
from packages.domain.solver_control import SolverControl
from packages.domain.time import aware
from tests.scheduler_departments import apply
from tests.test_domain_validation_large_scale_speed import _policy
from tests.test_validation_score_wave2_equivalence import _id, _rich_department


def _pair(kind, side, mode='overtime', *, overtime=True, rotation=False):
    data = _rich_department(n_people=4, n_days=1, shifts_per_day=2, tz='UTC', include_rot_leave=False)
    first, second = data['shifts']
    dept = data['department']['id']
    typ = first['assignment_type_id']
    [service] = first['service_ids']
    if kind == 'lead':
        second.update(start=first['start'], end=first['end'])
        rule = {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 1, 'count_scope': 'concurrent_duties'}
    else:
        second['start'] = first['start'].replace('08:00:', '11:30:')
        rule = {'kind': 'handover_overlap', 'service_id': service, 'from_type_id': typ, 'from_start': '08:00',
                'to_type_id': typ, 'to_start': '11:30', 'minutes': 15}
    data['policies'] = [_policy(kind, dept, rule)]
    data['types'][typ]['definition']['requirements'][0].update(minimum=0, maximum=1)
    for i, duty in enumerate(data['shifts']):
        duty['service_ids'] = [service]
        duty['type_snapshot']['definition']['requirements'][0].update(minimum=0, maximum=1)
        duty['participants'] = duty['participants'][:1]
        duty['participants'][0].update(start=duty['start'], end=duty['end'], fixed=True,
                                       overtime=i == side and overtime, team_lead=i == side and kind == 'lead')
    person = data['shifts'][side]['participants'][0]['person_id']
    other = data['shifts'][1 - side]['participants'][0]['person_id']
    data['eligibilities'] = [row for row in data['eligibilities']
                             if row['service_id'] == service and row['person_id'] in (person, other)]
    for row in data['eligibilities']:
        row['duty_mode'] = mode if row['person_id'] == person else 'regular'
    if rotation:
        data['eligibilities'] = [row for row in data['eligibilities'] if row['person_id'] != person]
        rt = next(iter(data['rotation_types']))
        data['rotation_types'][rt]['department_id'] = dept
        data['rotations'] = [{'id': _id('placement'), 'department_id': dept, 'rotation_type_id': rt, 'person_id': person,
                              'starts_on': data['workspace']['starts_on'], 'department_available': True}]
        data['rotation_type_service_grants'] = [{'id': _id('grant'), 'department_id': dept, 'rotation_type_id': rt,
                                                 'service_id': service, 'duty_mode': mode}]
    return data


def _credit(data, kind):
    first = data['shifts'][0]
    if kind == 'lead':
        [group] = leadership.counts(data, first, first['start'], first['end'])['_groups']
        return group['available'], group['scheduled']

    def attendees(duty):
        return ((p, presence_intervals(p)) for p in duty['participants'])

    focus = set(data['focus_ids'])
    [transfer] = handovers(data, data['shifts'], focus, focus, attendees)
    return transfer.observed(), transfer.problem


def _offer(data):
    data['policies'].append(_policy('offer', data['department']['id'], {'kind': 'allocation_overtime'},
                                    severity='advisory'))


@pytest.mark.parametrize('kind', ['lead', 'handover'])
@pytest.mark.parametrize('side', [0, 1])
@pytest.mark.parametrize('rotation', [False, True])
@pytest.mark.parametrize('mode,overtime,eligible', [
    ('overtime', True, True), ('regular', True, False), ('regular', False, True),
    ('overtime', False, False), ('any', True, True),
])
def test_booked_credit(kind, side, rotation, mode, overtime, eligible):
    data = _pair(kind, side, mode, overtime=overtime, rotation=rotation)
    before = deepcopy(data)
    expected = (int(eligible), 1) if kind == 'lead' else (timedelta(minutes=30 if eligible else 0), None)
    assert _credit(data, kind) == expected
    findings = validation.finding_observations(validation.evaluate(data))
    gap = 'LEAD_GAP' if kind == 'lead' else 'HANDOVER_OVERLAP'
    assert {f['code'] for f in findings if f['code'] in (gap, 'NOT_ELIGIBLE')} == (
        set() if eligible else {gap, 'NOT_ELIGIBLE'})
    assert data == before


@pytest.mark.parametrize('kind', ['lead', 'handover'])
@pytest.mark.parametrize('foreign', [False, True])
def test_booked_credit_requires_rotation_type_in_duty_department(kind, foreign):
    data = _pair(kind, 0, rotation=True)
    [rotation_type] = data['rotation_types'].values()
    assert _credit(data, kind) == ((1, 1) if kind == 'lead' else (timedelta(minutes=30), None))
    if foreign:
        rotation_type['department_id'] = _id('other-department')
    else:
        del rotation_type['department_id']
    assert _credit(data, kind) == ((0, 1) if kind == 'lead' else (timedelta(), None))
    assert {f['code'] for f in validation.finding_observations(validation.evaluate(data))} == {
        'NOT_ELIGIBLE', 'LEAD_GAP' if kind == 'lead' else 'HANDOVER_OVERLAP'}


@pytest.mark.parametrize('kind', ['lead', 'handover'])
@pytest.mark.parametrize('side', [0, 1])
@pytest.mark.parametrize('mode', ['regular', 'overtime'])
def test_fixed_assignment(kind, side, mode):
    data = _pair(kind, side, mode)
    # Anchor the shared obligation on the peer. An existing eligibility error on
    # the reporting duty itself would allow retention of its original gap.
    data['generation_session_ids'] = [data['shifts'][1 - side]['id']]
    result = cp_sat.generate(data, 5, workers=1, feasibility_only=True, deterministic=True)
    assert result['solver_status'] == ('FEASIBLE' if mode == 'overtime' else 'INFEASIBLE')


@pytest.mark.parametrize('kind', ['lead', 'handover'])
@pytest.mark.parametrize('side', [0, 1])
@pytest.mark.parametrize('mode', ['regular', 'overtime'])
def test_editable_assignment(kind, side, mode):
    data = _pair(kind, side, mode)
    duty = data['shifts'][side]
    original = duty['participants'].pop()
    _offer(data)
    result = cp_sat.generate(data, 5, workers=1, deterministic=True)
    assert result['solver_status'] == 'OPTIMAL'
    [added] = result['additions']
    assert added['shift_id'] == duty['id']
    assert added['participant']['person_id'] == original['person_id']
    assert added['participant']['overtime'] is (mode == 'overtime')
    assert validation.evaluate(apply(data, result))['valid']


def test_fixed_lead_retained_gap_is_reported():
    data = _pair('lead', 1, 'regular')
    data['generation_session_ids'] = [data['shifts'][1]['id']]
    result = cp_sat.generate(data, 5, workers=1, feasibility_only=True, deterministic=True)
    assert result['solver_status'] == 'FEASIBLE'
    assert result['status'] != 'translation_error'
    assert {'NOT_ELIGIBLE', 'LEAD_GAP'} <= {issue['code'] for issue in result['fixed_breaches']}

    def gap():
        return next(f for f in validation.finding_observations(validation.evaluate(data)) if f['code'] == 'LEAD_GAP')

    original = gap()
    data['shifts'].reverse()
    reordered = gap()
    assert generation.citation_finding_key(original) == generation.citation_finding_key(reordered)
    before = {'findings': [original]}
    assert feasibility.compare_findings(before, {'findings': [reordered]})['unchanged_existing_count'] == 1
    for changed in (
        {**original, 'shift_id': data['shifts'][1]['id']},
        {**original, 'detail': {**original['detail'], 'affected_shift_ids': [_id('different')]}},
        {**original, 'detail': {**original['detail'], 'required': 2}},
    ):
        assert generation.citation_finding_key(original) != generation.citation_finding_key(changed)
        assert feasibility.compare_findings(before, {'findings': [changed]})['new_or_worse_findings']


def test_leave_override_does_not_excuse_overlap_or_ineligibility_or_erase_maximum():
    data = _pair('lead', 0)
    duty, peer = data['shifts']
    [p] = duty['participants']
    data['availability'] = [{'id': _id('absence'), 'person_id': p['person_id'], 'kind': 'approved_leave',
                             'start': duty['start'], 'end': duty['end']}]
    assert _credit(data, 'lead') == (0, 1)
    p['override_reason'] = 'Synthetic approved leave cover'
    assert _credit(data, 'lead') == (1, 1)
    assert not leadership.available_lead(data, duty, p, aware(p['start']), aware(p['end']),
                                         overlap_pairs={(duty['id'], p['person_id'])})
    p['overtime'] = False
    peer['participants'][0]['team_lead'] = True
    assert _credit(data, 'lead') == (1, 2)
    assert any(f['code'] == 'LEAD_GAP' and f['detail']['scheduled'] == 2
               for f in validation.finding_observations(validation.evaluate(data)))


@pytest.mark.parametrize('kind', ['lead', 'handover'])
def test_mode_grant_must_cover_dates_and_all_booked_services(kind):
    data = _pair(kind, 0)
    duty = data['shifts'][0]
    [primary] = duty['service_ids']
    grant = next(r for r in data['eligibilities'] if r['person_id'] == duty['participants'][0]['person_id'])
    none = (0, 1) if kind == 'lead' else (timedelta(), None)
    full = (1, 1) if kind == 'lead' else (timedelta(minutes=30), None)
    grant['ends_on'] = data['workspace']['starts_on']
    assert _credit(data, kind) == none
    grant['ends_on'] = data['workspace']['ends_on']
    duty['service_ids'].append(next(s for s in data['services'] if s != primary))
    assert _credit(data, kind) == none
    grant['scope_service_ids'] = list(reversed(duty['service_ids']))
    assert _credit(data, kind) == full
    grant['duty_mode'] = 'regular'
    assert _credit(data, kind) == none


@pytest.mark.parametrize('kind', ['lead', 'handover'])
@pytest.mark.parametrize('offer', [False, True])
@pytest.mark.parametrize('mode', ['regular', 'overtime'])
def test_retained_or_changed_booking_uses_selected_mode(kind, offer, mode):
    data = _pair(kind, 0, mode)
    duty = data['shifts'][0]
    [p] = duty['participants']
    p.update(fixed=False, override_reason='Synthetic kept appointment')
    if offer:
        _offer(data)
    data['generation_options'] = {'mode': 'rebalance'}
    result = cp_sat.generate(data, 5, workers=1, deterministic=True)
    assert result['solver_status'] == 'OPTIMAL'
    draft = apply(data, result)
    [booked] = draft['shifts'][0]['participants']
    assert booked['person_id'] == p['person_id']
    assert booked['overtime'] is (mode == 'overtime')
    assert validation.evaluate(draft)['valid']


def _night_rotation(kind, rotation_mode):
    data = _pair(kind, 0, rotation_mode, rotation=True)
    first, second = data['shifts']
    [p] = first['participants']
    [q] = second['participants']
    first.update(start='2026-10-01T23:00:00+00:00', end='2026-10-02T00:30:00+00:00')
    second.update(start='2026-10-02T00:00:00+00:00', end=first['end'])
    p.update(fixed=False, start=first['start'], end=first['end'], override_reason='Synthetic kept appointment')
    q.update(start=second['start'], end=second['end'])
    data['workspace']['ends_on'] = '2026-10-03'
    data['rotations'][0]['ends_on'] = '2026-10-02'
    data['eligibilities'].append({**data['eligibilities'][0], 'id': _id('other-mode'), 'person_id': p['person_id'],
                                  'duty_mode': 'regular' if rotation_mode == 'overtime' else 'overtime'})
    return data


@pytest.mark.parametrize('kind', ['lead', 'handover'])
@pytest.mark.parametrize('rotation_mode', ['overtime', 'regular'])
@pytest.mark.parametrize('offer', [False, True])
def test_chosen_booking_must_qualify_after_rotation_change(kind, rotation_mode, offer):
    # Both forms qualify at the start of the night. Only the direct grant lasts
    # until the other duty starts. Without a new offer, only a kept seat may use OT.
    data = _night_rotation(kind, rotation_mode)
    first = data['shifts'][0]
    [p] = first['participants']
    if kind == 'handover':
        data['policies'][0]['definition']['rule'].update(from_start='23:00', to_start='00:00', from_days_before=1)
    if offer:
        _offer(data)
    options = GenerationOptions(mode='rebalance')
    prepared = cp_sat._prepare(data, 5, 1, SolverControl(), options, True, False, deterministic=True)
    key = first['id'], p['person_id']
    model = prepared['model']
    model.add(prepared['choices'][key] == 1)
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    for overtime in (False, True):
        pinned = model.clone()
        pinned.add(prepared['overtime_choices'][key] == int(overtime))
        expected = cp_model.INFEASIBLE if overtime == (rotation_mode == 'overtime') else cp_model.OPTIMAL
        assert solver.solve(pinned) == expected


@pytest.mark.parametrize('offer', [False, True])
def test_ordered_shared_lead_requires_an_authorized_overtime_choice(offer):
    data = _pair('lead', 0)
    first = data['shifts'][0]
    [p] = first['participants']
    first['participants'] = []
    data['policies'][0]['definition']['rule']['selection_order'] = [
        {'conditions': [{'field': 'person_ids', 'values': [p['person_id']]}]}]
    if offer:
        _offer(data)
    result = cp_sat.generate(data, 5, workers=1, deterministic=True)
    if not offer:
        assert result['solver_status'] == 'INFEASIBLE'
        assert result['additions'] == []
        return
    assert result['solver_status'] == 'OPTIMAL'
    [addition] = result['additions']
    assert addition['participant']['person_id'] == p['person_id']
    assert addition['participant']['overtime'] and addition['participant']['team_lead']
    assert validation.evaluate(apply(data, result))['valid']


@pytest.mark.parametrize('kind', ['lead', 'handover'])
@pytest.mark.parametrize('mode,overtime', [('regular', False), ('overtime', True), ('any', True)])
def test_valid_fixed_bookings_need_no_greedy_repair(kind, mode, overtime):
    data = _pair(kind, 0, mode, overtime=overtime)
    _offer(data)
    result = generation.generate(data, 5, deterministic=True)
    assert result['algorithm_version'] == generation.ALGORITHM_VERSION
    assert result['status'] == 'candidate_feasible'
    assert result['additions'] == result['removals'] == []
    assert result['validation']['valid']


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('mode', ['regular', 'overtime'])
@pytest.mark.parametrize('governed', [False, True])
def test_lead_marks_follow_each_booking_even_on_leave(mode, reverse, governed):
    data = _pair('lead', 0, mode)
    if not governed:
        data['policies'] = []
    first, peer = data['shifts']
    [extra] = first['participants']
    [regular] = peer['participants']
    regular['team_lead'] = True
    first['participants'].append(peer['participants'].pop())
    if reverse:
        first['participants'].reverse()
    data['availability'] = [{'id': _id('leave'), 'person_id': extra['person_id'], 'kind': 'approved_leave',
                             'start': first['start'], 'end': first['end']}]
    before = deepcopy(data)
    marked, _ = leadership.with_qualified_lead_marks(data, data['shifts'])
    assert {p['person_id']: p['team_lead'] for p in marked['participants']} == {
        extra['person_id']: mode == 'overtime', regular['person_id']: True}
    assert data == before


def _ordered_night(rotation_mode, end_time):
    data = _night_rotation('lead', rotation_mode)
    first, peer = data['shifts']
    [p], [q] = first['participants'], peer['participants']
    q.update(team_lead=True, start=first['start'])
    peer['start'] = first['start']
    policy = data['policies'][0]['definition']
    policy['scope'].update(start_time='00:00', end_time=end_time)
    policy['rule']['selection_order'] = [
        {'conditions': [{'field': 'person_ids', 'values': [seat['person_id']]}]} for seat in (p, q)]
    _offer(data)
    return data


def _pinned_status(data, overtime, retain):
    first = data['shifts'][0]
    p = first['participants'][0]
    prepared = cp_sat._prepare(data, 5, 1, SolverControl(), GenerationOptions(mode='rebalance'),
                               True, False, deterministic=True)
    key = first['id'], p['person_id']
    model = prepared['model']
    model.add(prepared['choices'][key] == 1)
    model.add(prepared['overtime_choices'][key] == int(overtime))
    model.add(prepared['lead_vars'][key] == int(p['team_lead']))
    [stay] = [model.get_bool_var_from_proto_index(i) for i, var in enumerate(model.proto.variables)
              if var.name == 'stays_as_booked']
    model.add(stay == int(retain))
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    return solver.solve(model)


@pytest.mark.parametrize('rotation_mode', ['regular', 'overtime'])
@pytest.mark.parametrize('overtime', [False, True])
@pytest.mark.parametrize('retain', [False, True])
@pytest.mark.parametrize('end_time', ['00:30', '23:30'])
def test_lead_order_uses_one_selected_booking_across_windows(rotation_mode, overtime, retain, end_time):
    data = _ordered_night(rotation_mode, end_time)
    first, peer = data['shifts']
    [p], [q] = first['participants'], peer['participants']
    data['shifts'] = [first]
    data['focus_ids'] = [first['id']]
    p.update(team_lead=False, overtime=overtime if retain else not overtime)
    first['participants'].append(q)
    typ = first['assignment_type_id']
    for definition in (data['types'][typ]['definition'], first['type_snapshot']['definition']):
        [row] = definition['requirements']
        definition['requirements'] = [{**row, 'to_minute': 60, 'minimum': 2, 'maximum': 2},
                                      {**row, 'from_minute': 60, 'minimum': 1, 'maximum': 2}]
    windows = leadership.requirements(data, first, first['start'], first['end'])
    assert len(windows) == (1 if end_time == '00:30' else 2)

    # The rotation expires at midnight. Only the other mode displaces the fixed lead.
    actual = deepcopy(data)
    booked = actual['shifts'][0]['participants'][0]
    booked['overtime'] = overtime
    if not retain:
        booked.pop('override_reason')
    allowed = overtime == (rotation_mode == 'overtime')
    checked = validation.evaluate(actual)
    assert checked['valid'] is allowed, validation.finding_observations(checked)
    if not allowed:
        assert {'LEAD_NOT_QUALIFIED', 'LEAD_GAP'} <= {
            row['code'] for row in validation.finding_observations(checked)}

    assert _pinned_status(data, overtime, retain) == (cp_model.OPTIMAL if allowed else cp_model.INFEASIBLE)


@pytest.mark.parametrize('rotation_mode', ['regular', 'overtime'])
@pytest.mark.parametrize('overtime', [False, True])
@pytest.mark.parametrize('retain', [False, True])
@pytest.mark.parametrize('end_time', ['00:30', '23:30'])
def test_ordered_lead_must_qualify_even_when_peer_already_covers_minimum(rotation_mode, overtime, retain, end_time):
    data = _ordered_night(rotation_mode, end_time)
    data['policies'][0]['definition']['rule']['maximum'] = 2
    data['shifts'][0]['participants'][0]['overtime'] = overtime if retain else not overtime
    actual = deepcopy(data)
    first = actual['shifts'][0]
    [booked] = first['participants']
    booked['overtime'] = overtime
    if not retain:
        booked.pop('override_reason')
    eligible = overtime != (rotation_mode == 'overtime')
    assert _pinned_status(data, overtime, retain) == (cp_model.OPTIMAL if eligible else cp_model.INFEASIBLE)
    checked = validation.evaluate(actual)
    marked, peer = leadership.with_qualified_lead_marks(actual, actual['shifts'])
    assert peer['participants'][0]['team_lead']
    boundaries = leadership.lead_order_boundaries(actual, first)
    failures = leadership.nomination_failures(actual, first, booked, boundaries=boundaries)
    assert (checked['valid'], marked['participants'][0]['team_lead'], not failures) == (eligible,) * 3
    assert {(f['code'], f['person_id']) for f in validation.finding_observations(checked)} == (
        set() if eligible else {('LEAD_NOT_QUALIFIED', booked['person_id'])})
    assert {f['code'] for f in failures} == (set() if eligible else {'LEAD_NOT_QUALIFIED'})


@pytest.mark.parametrize('flagged', [False, True])
@pytest.mark.parametrize('continuity', ['continuous', 'whole_duty'])
def test_ordered_duty_checks_expiry_at_window_start_in_staffing_trials(continuity, flagged):
    data = _ordered_night('regular', '00:30')
    first, peer = data['shifts']
    data['shifts'] = [first]
    data['focus_ids'] = [first['id']]
    data['policies'][0]['definition']['rule'].update(count_scope='duty', continuity=continuity, maximum=2)
    first['type_snapshot']['definition']['requirements'][0]['maximum'] = 2
    data['types'][first['assignment_type_id']]['definition']['requirements'][0]['maximum'] = 2
    [p], [q] = first['participants'], peer['participants']
    p.update(overtime=False, team_lead=flagged)
    first['participants'].append(q)
    assert _pinned_status(data, False, retain=True) == (cp_model.INFEASIBLE if flagged else cp_model.OPTIMAL)
    boundaries = leadership.lead_order_boundaries(data, first)
    assert set(leadership.proposed_order_failures(data, first, boundaries)) == {p['person_id']}
    for skip in (False, True):
        checked = validation.evaluate({**data, '_skip_lead_diagnostics': skip})
        assert checked['valid'] is not flagged, skip
        assert {(f['code'], f['person_id']) for f in validation.finding_observations(checked)} == (
            {('LEAD_NOT_QUALIFIED', p['person_id'])} if flagged else set())


@pytest.mark.parametrize('kind,override', [('approved_leave', False), ('actual_absence', False),
                                           ('approved_leave', True)])
def test_ordered_qualified_lead_keeps_mark_during_absence(kind, override):
    data = _ordered_night('regular', '00:30')
    first = data['shifts'][0]
    [p] = first['participants']
    if not override:
        p.pop('override_reason')
    start = '2026-10-02T00:00:00+00:00'
    data['availability'] = [{'id': _id('absence'), 'person_id': p['person_id'], 'kind': kind,
                             'start': start, 'end': first['end']}]
    [group] = leadership.counts(data, first, start, first['end'])['_groups']
    assert (group['available'], group['scheduled']) == (1 + int(override), 2)
    marked, _ = leadership.with_qualified_lead_marks(data, data['shifts'])
    assert marked['participants'][0]['team_lead']
    findings = list(validation.finding_observations(validation.evaluate(data)))
    assert {f['code'] for f in findings} == {'UNAVAILABLE', 'LEAD_GAP'}
    [gap] = [f for f in findings if f['code'] == 'LEAD_GAP']
    assert gap['detail']['scheduled'] == 2 and gap['detail']['maximum'] == 1


@pytest.mark.parametrize('mode', ['regular', 'overtime'])
@pytest.mark.parametrize('overtime', [False, True])
def test_nomination_checks_the_booked_service_mode(mode, overtime):
    data = _pair('lead', 0, mode, overtime=overtime)
    duty = data['shifts'][0]
    [p] = duty['participants']
    eligible = overtime == (mode == 'overtime')
    failures = leadership.nomination_failures(data, duty, p, boundaries=())
    assert [f['code'] for f in failures] == ([] if eligible else ['NOT_ELIGIBLE'])


@pytest.mark.parametrize('mode,overtime', [('regular', True), ('overtime', False)])
def test_lead_gap_explains_service_rejection_in_booked_mode(mode, overtime):
    data = _pair('lead', 0, mode, overtime=overtime)
    [gap] = [row for row in validation.finding_observations(validation.evaluate(data))
             if row['code'] == 'LEAD_GAP']
    assert gap['detail']['lead_rejection_dimensions'] == [{'code': 'service_eligibility', 'count': 1}]


@pytest.mark.parametrize('overtime', [False, True])
def test_prospective_nominee_uses_proposed_duty_mode(overtime):
    data = _pair('lead', 0)
    duty = data['shifts'][0]
    duty['overtime'] = overtime
    person = duty['participants'].pop()['person_id']
    candidate = {'person_id': person, 'start': duty['start'], 'end': duty['end']}
    failures = leadership.nomination_failures(data, duty, candidate, boundaries=())
    assert [f['code'] for f in failures] == ([] if overtime else ['NOT_ELIGIBLE'])
