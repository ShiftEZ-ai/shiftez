"""The approved request chooses the off occurrence, never a split count of duties."""
import json
from datetime import date, timedelta

import pytest
from ortools.sat.python import cp_model
from pydantic import ValidationError

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import PolicyDefinition
from packages.domain.cp_sat import generate
from packages.domain.cp_sat_quotas import add_quotas
from packages.domain.person_day import holds_on_day
from packages.domain.quotas import counted_periods
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations
from .test_exact_workload_proration import duty
from .test_finding_causes import cause_data, cause_snapshot, policy, uid
from .test_leave_types import request_leave, selected
from .test_person_day import bounds, resolved
from .test_which_rule_applies_commitment_speed import _cached_snapshot

DATE_SET_ID = uid('dates')
LEAVE_TYPE_ID = uid('leave')


def entries():
    return [{'id': uid(name), 'name': name, 'first_day': f'2026-10-{first}', 'last_day': f'2026-10-{last}'}
            for name, first, last in [('Earlier', '03', '05'), ('Later', '17', '19')]]


def rule(dates=DATE_SET_ID, leave=LEAVE_TYPE_ID):
    return {'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'metric': 'duties',
            'comparison': 'range', 'amount': 3, 'maximum_amount': 3,
            'paired_windows': {'date_set_id': dates, 'leave_type_id': leave}}


def approved(data, pid, first='03', stop='06'):
    return {'id': uid('approval-' + first), 'person_id': pid, 'department_id': data['workspace']['department_id'],
            'start': f'2026-10-{first}T00:00:00+02:00', 'end': f'2026-10-{stop}T00:00:00+02:00',
            'request_id': uid('request-' + first), 'leave_type_id': LEAVE_TYPE_ID, 'kind': 'approved_leave',
            'verified_leave_request': True, 'status': 'approved', 'counts_as_unavailable': True, 'retracted': False}


@pytest.fixture
def paired(cause_data):
    data, pid = cause_data
    data['workspace'].update(starts_on='2026-10-01', ends_on='2026-11-01')
    data['date_sets'] = {DATE_SET_ID: {'id': DATE_SET_ID, 'name': 'Shared days', 'active': True,
        'department_id': data['workspace']['department_id'], 'entries': entries()}}
    policy(data, rule(), {'person_id': pid})
    data['availability'] = [approved(data, pid)]
    return data, pid


def unresolved(data):
    result = evaluate(data)
    assert not result['quota_report']['complete']
    errors = [f for f in finding_observations(result) if f['code'] == 'QUOTA_PAIR_UNRESOLVED']
    assert errors and all(f['severity'] == 'error' for f in errors)
    model = cp_model.CpModel()
    assert any(i['code'] == 'QUOTA_PAIR_UNRESOLVED' for i in add_quotas(model, data, {}, lambda *_: None))


@pytest.mark.parametrize('changes', [{'maximum_amount': 4}, {'amount': 0, 'maximum_amount': 0}, {'metric': 'scheduled_hours'},
                                     {'window_alignment': 'calendar_week'}, {'window_days': 5}, {'proration_bounds': 'both'},
                                     {'window_alignment': 'date_set_occurrence', 'date_set_id': DATE_SET_ID},
                                     {'relief_date_set_id': DATE_SET_ID},
                                     {'target_amount': 3}, {'paired_windows': {'date_set_id': DATE_SET_ID}}])
def test_only_positive_exact_whole_block_duties(changes):
    with pytest.raises(ValidationError):
        PolicyDefinition.model_validate({'rule': {**rule(), **changes}})


@pytest.mark.parametrize('changes', [{'severity': 'advisory'}, {'exception_allowed': True}])
def test_no_softening_or_waiver(changes):
    with pytest.raises(ValidationError, match='Paired windows'):
        PolicyDefinition.model_validate({'rule': rule(), **changes})


@pytest.mark.parametrize('changes', [
    {'request_id': None}, {'status': 'submitted'}, {'retracted': True}, {'unresolved': True}, {'status': 'retired'},
    {'verified_leave_request': False}, {'leave_type_id': uid('ordinary')}, {'kind': 'recorded_leave'},
    {'counts_as_unavailable': False}, {'department_id': uid('other')}, {'person_id': uid('other')},
    {'effective_from': '2026-10-03T00:01:00+02:00'}, {'effective_until': '2026-10-05T23:59:59+02:00'},
    {'end': '2026-10-05T23:59:59+02:00'}, {'start': '2026-10-03T00:01:00+02:00'}])
def test_incomplete_or_unproven_request_blocks_check_and_solver(paired, changes):
    data, _ = paired
    data['availability'][0].update(changes)
    unresolved(data)


def test_partial_requests_do_not_add_up_and_two_windows_off_do_not_qualify(paired):
    data, pid = paired
    data['availability'] = [approved(data, pid, '03', '04'), approved(data, pid, '04', '06')]
    unresolved(data)
    data['availability'] = [approved(data, pid), approved(data, pid, '17', '20')]
    unresolved(data)


def test_both_bounds_move_with_work_and_reject_cancelled_or_ambiguous_pairs(paired):
    data, pid = paired
    for day in (17, 18, 19):
        duty(data, pid, f'2026-10-{day}')
    result = evaluate(data)
    assert result['quota_report']['complete']
    rows = result['quota_report']['rows']
    assert {(r['comparison'], r['starts_on'], r['ends_on'], r['actual'], r['status']) for r in rows} == {
        (side, '2026-10-17', '2026-10-20', 3, 'met') for side in ('minimum', 'maximum')}
    for private in ('request_id', 'leave_type_id', 'verified_leave_request', uid('request-03'), LEAVE_TYPE_ID):
        assert private not in json.dumps(result['quota_report'])
    dates = data['date_sets'][DATE_SET_ID]
    dates['entries'][1].update(first_day='2026-10-18', last_day='2026-10-20')
    assert {r['actual'] for r in evaluate(data)['quota_report']['rows']} == {2}
    dates['entries'][0].update(first_day='2026-10-04', last_day='2026-10-06')
    unresolved(data)
    dates['entries'][0].update(first_day='2026-10-18', last_day='2026-10-20')
    unresolved(data)
    dates['entries'].pop()
    unresolved(data)


def test_cp_sat_requires_all_three_in_the_other_window_and_forbids_off_duty(paired):
    data, pid = paired
    model = cp_model.CpModel()
    choices = []
    for day in ('03', '04', '05', '17', '18', '19'):
        shift = duty(data, pid, '2026-10-' + day)
        person = shift['participants'][0]
        choices.append((shift, person, aware(person['start']), aware(person['end']), model.new_bool_var(day)))
    assert not add_quotas(model, data, {pid: choices}, lambda *_: None)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    assert solver.solve(model) == cp_model.OPTIMAL
    assert [solver.value(x) for *_, x in choices] == [0, 0, 0, 1, 1, 1]
    model.add(choices[0][-1] == 1)
    assert solver.solve(model) == cp_model.INFEASIBLE
    for i in (1, 2, 5):
        choices[i][0]['participants'] = []
    assert not evaluate(data)['quota_report']['complete']


def test_linked_credits_require_current_availability_and_eligibility(paired):
    data, pid = paired
    data['workspace']['starts_on'] = '2026-10-19'
    data['context_draft'] = {'id': uid('linked'), 'content_revision': 1}
    for day in (17, 18, 19):
        duty(data, pid, f'2026-10-{day}', workspace_id=uid('linked') if day < 19 else None)

    def minimum():
        rows = evaluate(data)['quota_report']['rows']
        return next((r['amount'], r['actual']) for r in rows if r['comparison'] == 'minimum')

    assert minimum() == (3, 3)
    data['availability'].append({**approved(data, pid, '17', '18'), 'leave_type_id': uid('ordinary')})
    assert minimum() == (3, 2)
    data['availability'].pop()
    for member in data['memberships']:
        if member['person_id'] == pid:
            member['ends_on'] = '2026-10-19'
    assert minimum() == (3, 2)


def test_different_people_take_opposite_windows_without_cross_credit(paired):
    data, pid = paired
    other = next(m['person_id'] for m in data['memberships'] if m['person_id'] != pid
                 and m['department_id'] == data['workspace']['department_id'])
    source = data['policies'][0]
    source['definition'] = PolicyDefinition.model_validate({
        'rule': rule(), 'scope': {'person_ids': [pid, other]}}).model_dump(mode='json')
    data['availability'].append(approved(data, other, '17', '20'))
    for person, days in ((other, ('03', '04', '05')), (pid, ('17', '18', '19'))):
        for day in days:
            duty(data, person, '2026-10-' + day)
    report = evaluate(data)['quota_report']
    assert report['complete'] and len(report['rows']) == 4
    assert {(r['person_id'], r['starts_on'], r['status']) for r in report['rows']} == {
        (other, '2026-10-03', 'met'), (pid, '2026-10-17', 'met')}
    start, end = aware('2026-10-03T10:00:00+02:00'), aware('2026-10-03T11:00:00+02:00')
    assert not counted_periods(data, source, pid, start, end)
    assert counted_periods(data, source, other, start, end)


@pytest.mark.parametrize('reverse', [False, True])
def test_day_answers_keep_paired_windows_separate_from_same_dated_blocks(paired, reverse):
    data, pid = paired
    other = next(m['person_id'] for m in data['memberships'] if m['person_id'] != pid
                 and m['department_id'] == data['workspace']['department_id'])
    data['availability'].append(approved(data, other, '17', '20'))
    ordinary = rule()
    del ordinary['paired_windows']
    policies = [policy(data, definition, name=name) for name, definition in (
        ('ordinary', ordinary), ('paired', rule()), ('unapproved', rule(leave=uid('different'))))]
    snap = resolved(data, *policies)
    copies = snap['policies'][::-1] if reverse else snap['policies']
    assert len(copies) == 6
    for facts in (snap, _cached_snapshot(snap)):
        for person, working in ((pid, 17), (other, 3)):
            for day in (3, 10, 17):
                interval = bounds(facts, date(2026, 10, day))
                for copy in copies:
                    expected = copy['id'] == uid('ordinary') or (copy['id'] == uid('paired') and working == day)
                    assert holds_on_day(facts, copy, person, *interval) is expected


def test_cached_membership_must_overlap_the_selected_window_in_its_department(paired):
    data, pid = paired
    source = data['policies'][0]
    member = next(m for m in data['memberships'] if m['person_id'] == pid
                  and m['department_id'] == source['department_id'])
    data['memberships'] = [{**member, 'ends_on': '2026-10-17'}, {**member, 'department_id': uid('other')}]
    ordinary = rule()
    del ordinary['paired_windows']
    snap = _cached_snapshot(resolved(data, policy(data, ordinary, name='ordinary'), source))
    interval = bounds(snap, date(2026, 10, 17))
    assert {copy['id'] for copy in snap['policies'] if counted_periods(snap, copy, pid, *interval)} == {uid('ordinary')}


def test_an_overnight_duty_in_another_department_breaks_the_full_window_until_cancelled(paired):
    data, pid = paired
    shift = duty(data, pid, '2026-10-02', start='23:00', workspace_id=uid('other-draft'))
    shift['end'] = shift['participants'][0]['end'] = '2026-10-03T01:00:00+02:00'
    other = uid('other-type')
    data['types'][other] = {**data['types'][shift['assignment_type_id']], 'id': other, 'department_id': uid('other')}
    shift['assignment_type_id'] = other
    assert not evaluate(data, quota_only=True)['quota_report']['complete']
    shift['cancelled'] = True
    assert evaluate(data, quota_only=True)['quota_report']['complete']


def test_policy_creation_requires_authority_and_local_references(h):
    dates = h.configure('date_sets', {'name': 'Paired dates', 'entries': entries()})['record']
    leave = selected(h)
    with transaction(h.app.state.engine, write=True) as db:
        department = m.Department(organisation_id=h.seed['organisation_id'], name='Other department')
        db.add(department)
        db.flush()
        foreign_set = m.DateSet(department_id=department.id, name='Foreign dates', entries=entries())
        foreign_type = m.LeaveType(department_id=department.id, name='Foreign leave', short_code='OTHER')
        db.add_all([foreign_set, foreign_type])
        db.flush()
        foreign_dates, foreign_leave = foreign_set.id, foreign_type.id
    for role, set_id, type_id, status in [
            ('staff', dates['id'], leave['id'], 403), ('coordinator', foreign_dates, leave['id'], 404),
            ('coordinator', dates['id'], foreign_leave, 404)]:
        result = h.command(role, 'policy.create', {'name': 'Scoped pair', 'owner': 'Synthetic owner',
            'source': 'Synthetic reference validation', 'starts_on': '2020-01-01',
            'definition': {'rule': rule(set_id, type_id)}}, status=status)
        if status == 404:
            assert result['error']['code'] == 'NOT_FOUND'


@pytest.fixture
def staffed_pair(h):
    dates = h.configure('date_sets', {'name': 'Paired dates', 'entries': entries()})['record']
    leave = selected(h)
    pid = h.seed['people'][0]
    h.policy(rule(dates['id'], leave['id']), {'person_id': pid})
    workspace = h.workspace('Saved pair', '2026-10-01', '2026-11-01')
    pending = request_leave(h, leave, start='2026-10-03T00:00:00+02:00', end='2026-10-06T00:00:00+02:00')['record']
    h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Synthetic approval'},
              pending['id'], pending['revision'])
    for day in (17, 18, 19):
        workspace = h.shift(workspace, f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T12:00:00+02:00',
                            people=[pid])['workspace']
    return workspace, dates, leave, pending


def test_published_pair_keeps_both_bounds_without_request_details(h, staffed_pair):
    from .test_publication_rules import kept
    workspace, dates, leave, pending = staffed_pair
    publication_id = h.publish(workspace)['publication_id']
    stored = kept(h)[publication_id][2]
    quota = next(p['definition']['rule'] for p in stored['policies'] if p['definition']['rule']['kind'] == 'block_quota')
    assert quota.get('paired_windows') == {'date_set_id': dates['id'], 'leave_type_id': leave['id']}
    assert 'incomplete' not in stored
    encoded = json.dumps(stored)
    for private in (pending['id'], 'request_id', 'verified_leave_request', 'private_reason', 'Synthetic private request note',
                    'Synthetic approval', dates['name'], leave['name']):
        assert private not in encoded

    issued = h.snapshot(workspace)
    assert not issued.get('_rules_note')
    report = evaluate(issued)['quota_report']
    assert report['complete']
    assert {(r['comparison'], r['starts_on'], r['ends_on'], r['amount'], r['actual'], r['status']) for r in report['rows']} == {
        (side, '2026-10-17', '2026-10-20', 3, 3, 'met') for side in ('minimum', 'maximum')}


@pytest.mark.parametrize('change', ['move', 'withdraw'])
def test_saved_draft_rechecks_paired_dates_after_catalogue_change(h, staffed_pair, change):
    workspace, dates, _, _ = staffed_pair
    before = h.snapshot(workspace)
    report = evaluate(before)['quota_report']
    assert report['complete'] and [row['actual'] for row in report['rows']] == [3, 3]
    assert generate(before, 5, feasibility_only=True)['status'] == 'candidate_feasible'

    updated = entries()
    if change == 'move':
        updated[0].update(first_day='2026-10-04', last_day='2026-10-06')
    else:
        updated.pop(0)
    h.configure('date_sets', {'name': dates['name'], 'entries': updated}, dates['id'], dates['revision'])
    after = h.snapshot(workspace)
    assert after['fingerprint'] != before['fingerprint']
    assert after['input_manifest']['components']['mandatory_inputs'] != before['input_manifest']['components']['mandatory_inputs']
    unresolved(after)
    refused = generate(after, 5, feasibility_only=True)
    assert refused['status'] == 'invalid_inputs'
    assert {issue['code'] for issue in refused['issues']} == {'QUOTA_PAIR_UNRESOLVED'}


def test_live_snapshot_requires_matching_decision_and_undo_removes_it(h):
    dates = h.configure('date_sets', {'name': 'Paired dates', 'entries': entries()})['record']
    leave = selected(h)
    pid = h.seed['people'][0]
    h.policy(rule(dates['id'], leave['id']), {'person_id': pid})
    workspace = h.workspace('Two occurrences')
    pending = request_leave(h, leave, start='2026-10-03T00:00:00+02:00', end='2026-10-06T00:00:00+02:00')['record']
    unresolved(h.snapshot(workspace))
    decision = h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Synthetic approval'},
                         pending['id'], pending['revision'])['record']
    data = h.snapshot(workspace)
    assert evaluate(data)['quota_report']['complete']
    row = next(r for r in data['availability'] if r.get('request_id') == pending['id'])
    assert row['verified_leave_request'] and 'private_reason' not in row
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Availability, row['id']).start -= timedelta(hours=1)
    unresolved(h.snapshot(workspace))  # Still a whole window but no longer what the approver saw.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Availability, row['id']).start += timedelta(hours=1)
        db.get(m.RequestRecord, pending['id']).status = 'submitted'
    unresolved(h.snapshot(workspace))
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.RequestRecord, pending['id']).status = 'approved'
    h.command('approver', 'request.undo', {'reason': 'Synthetic undo'}, decision['id'], decision['revision'])
    undone = h.snapshot(workspace)
    assert undone['fingerprint'] != data['fingerprint']
    unresolved(undone)
