"""Mandatory placement order from Auto-schedule to publication, and the warning when it is split across rules."""
import uuid

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.worker.main import process_one
from packages.contracts.schemas import JobResult
from packages.domain.validation import finding_observations
from .test_rule_catalogue_api import approve, propose

HIGH_DAYS, LOW_DAYS = ('05', '06', '07', '08'), ('09', '10')


def order_line(service, rank, **more):
    return {'id': str(uuid.uuid4()), 'where': {'conditions': [{'field': 'service_ids', 'values': [service]}]},
            'numbers': {'session_priority': {'value': rank, 'level': 'mandatory'}},
            'settings': {'allocation_preference': {'order_scope': 'department'}}, **more}


def activate_order(h):
    high, low = h.seed['services'][:2]
    return approve(h, propose(h, 'allocation_order', [order_line(high, 20), order_line(low, 10)], catalogue_version=2)['record'])


def optional_places(h):
    """An empty rota with four higher-priority places and two lower ones: (rota, session -> its clinic's position)."""
    clinic = h.configure('assignment_types', {'name': 'Synthetic optional clinic ' + str(uuid.uuid4())[:8], 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'target': 1, 'maximum': 1}]}})['record']
    draft, places = h.workspace(), {}
    for service, days in ((0, HIGH_DAYS), (1, LOW_DAYS)):
        for day in days:
            made = h.shift(draft, start=f'2026-10-{day}T08:00:00+02:00', end=f'2026-10-{day}T12:00:00+02:00',
                           people=[], service=service, location=service, typ=clinic['id'])
            draft, places[made['shift_id']] = made['workspace'], service
    return draft, places


@pytest.fixture(params=['legacy', 'cp_sat'])
def rota(request, h):
    """Three people with one duty each, for four higher and two lower places: every duty must go high."""
    if request.param == 'cp_sat':
        h = request.getfixturevalue('cp_sat_engine')
    order = activate_order(h)
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'})
    return h, *optional_places(h), order


def generated(h, draft):
    job = h.command('coordinator', 'job.create', {'workspace_id': draft['id'], 'kind': 'generation'},
                    revision=draft['revision'])['job']
    assert process_one(h.app.state.engine, settings=h.settings)
    return h.get('coordinator', '/api/jobs/' + job['id'])['job']


def filled(shifts, places):
    return {service: sum(bool(row['participants']) for row in shifts if places[row['id']] == service) for service in (0, 1)}


def test_order_holds_from_generation_to_publication(rota):
    h, draft, places, order = rota
    first, again = generated(h, draft), generated(h, draft)
    for job in (first, again):
        assert job['status'] == 'succeeded', job
        assert [places[row['shift_id']] for row in job['result']['additions']] == [0, 0, 0]
        summary = JobResult.model_validate(job['result']).summary
        if h.settings.generation_engine == 'cp_sat':  # the greedy engine explains only extra-cover rotas
            [skipped] = summary.skipped_priority_services
            assert (skipped.rule_id, skipped.open, places[skipped.shift_id]) == (order['id'], 1, 0)
    applied = h.command('coordinator', 'generation.apply', {'workspace_id': draft['id'], 'job_id': again['id'],
        'reason': 'Apply reviewed placements'}, revision=draft['revision'])['workspace']
    detail = h.detail(applied)
    assert filled(detail['shifts'], places) == {0: 3, 1: 0}
    before = {row['id']: [p['person_id'] for p in row['participants']] for row in detail['shifts']}
    submitted = h.lifecycle(detail['workspace'], 'submit')['workspace']
    assert not [f for f in finding_observations(h.detail(submitted)['workspace']['validation']) if f['code'] == 'ALLOCATION_ORDER']
    approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
    publication = h.lifecycle(approved, 'publish')['publication_id']
    with transaction(h.app.state.engine) as db:
        issued = db.get(m.Publication, publication).snapshot['shifts']
    assert {row['id']: [p['person_id'] for p in row['participants']] for row in issued} == before


def fill_later_place(h, draft, places, status=200):
    low = next(sid for sid, service in places.items() if service == 1)
    row = next(s for s in h.detail(draft)['shifts'] if s['id'] == low)
    return h.command('coordinator', 'shift.update', {
        'workspace_id': draft['id'], 'shift_id': low, 'assignment_type_id': row['assignment_type_id'],
        'location_id': row['location_id'], 'service_ids': row['service_ids'], 'start': row['start'], 'end': row['end'],
        'participants': [{'person_id': h.seed['people'][0], 'start': row['start'], 'end': row['end']}]},
        revision=draft['revision'], status=status)


def test_a_breach_blocks_submission_until_acknowledged_and_publication_until_reviewed(h):
    draft, places = optional_places(h)
    filled_early = fill_later_place(h, draft, places)['workspace']  # before any order was in force
    order = activate_order(h)
    # Once it is in force, an edit cannot create a breach at all.
    later, later_places = optional_places(h)
    refused = fill_later_place(h, later, later_places, status=422)['error']
    assert refused['code'] == 'EDIT_INVALID'
    assert [(f['code'], f['rule_id']) for f in refused['details']['findings']] == [('ALLOCATION_ORDER', order['id'])]
    draft = h.refresh_draft_baseline(filled_early)
    refused = h.lifecycle(draft, 'submit', status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED'
    [cause] = [c for c in refused['details']['fix_list']['causes'] if c['level'] == 'must']
    assert {row['rule_id'] for row in cause['evidence']} == {order['id']} and cause['acknowledgeable']
    assert h.detail(draft)['workspace']['status'] == 'draft'
    submitted = h.command('coordinator', 'workspace.submit', {'reason': 'Submit with the reviewed exception',
        'acknowledgements': [{'cause_id': cause['id'], 'reason': 'The later place is needed this week'}]},
        draft['id'], draft['revision'])['workspace']
    # The approver must decide the exception itself; a plain approval is not enough.
    h.lifecycle(submitted, 'approve', 'approver', status=409)
    h.lifecycle(submitted, 'publish', status=409)
    [item] = h.detail(submitted)['review_items']
    approved = h.command('approver', 'workspace.approve', {'reason': 'Independent review', 'decisions': [
        {'item_id': item['id'], 'kind': 'gap', 'accept': True}]}, submitted['id'], submitted['revision'])['workspace']
    assert h.lifecycle(approved, 'publish')['publication_id']


def split_warnings(h, lines, **more):
    response = h.client('coordinator').post('/api/rules/catalogue/allocation_order/check',
                                            json={'catalogue_version': 2, 'lines': lines, **more})
    assert response.status_code == 200, response.text
    found = response.json()
    assert not found['issues'], found['issues']
    return [w for w in found['warnings'] if w['kind'] == 'split_order']


def ranks_places(h, scope=None, name='Clinic preference'):
    """Another active rule that also ranks places. Only the Allocation order rule can make its order mandatory."""
    made = h.policy({'kind': 'allocation_preference', 'priority': 0, 'session_priority': 10}, scope or {}, severity='advisory')
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Policy, made['id']).name = name
    return made['id']


def test_an_order_split_across_rules_is_warned_about_and_never_merged(h):
    high, low = h.seed['services'][:2]
    a, b, _ = h.seed['people']
    mine = order_line(high, 20)
    current = approve(h, propose(h, 'allocation_order', [mine], catalogue_version=2)['record'])
    assert split_warnings(h, [mine]) == []  # its own stored version is not another rule
    other = ranks_places(h, {'service_id': low, 'person_ids': [a]}, 'Clinic {preference}')
    [warning] = split_warnings(h, [mine])
    assert (warning['line_id'], warning['other_rule_id'], warning['people']) == (mine['id'], other, 1)
    assert 'only compared within one rule' in warning['message']
    assert '“Clinic {preference}”, also ranks places for 1 of the same person' in warning['message']
    # An advisory line promises no order, and other people or other dates are not the same order.
    assert split_warnings(h, [{**mine, 'numbers': {'session_priority': {'value': 20, 'level': 'medium'}}}]) == []
    assert split_warnings(h, [{**mine, 'who': {'conditions': [{'field': 'person_ids', 'values': [b]}]}}]) == []
    assert split_warnings(h, [{**mine, 'starts_on': '2019-01-01', 'ends_on': '2019-02-01'}]) == []
    # The stored rule shows it too, the proposer may still go ahead, and both rules stay as they were.
    found = h.get('coordinator', '/api/rules/catalogue/allocation_order/detail?version=2')['check']
    assert [w['other_rule_id'] for w in found['warnings'] if w['kind'] == 'split_order'] == [other]
    propose(h, 'allocation_order', [mine, order_line(low, 10)], catalogue_version=2, policy_id=current['id'],
            revision=current['revision'])
    with transaction(h.app.state.engine) as db:
        rows = {row.id: row for row in db.query(m.Policy).filter(m.Policy.id.in_([current['id'], other]))}
        assert {row.status for row in rows.values()} == {'active'}
        assert rows[current['id']].definition == current['definition']


def test_mandatory_lines_with_different_order_scopes_are_warned_about(h):
    high, low = h.seed['services'][:2]
    north, south = h.seed['locations'][:2]

    def at(service, rank, place):
        line = order_line(service, rank, settings={'allocation_preference': {'order_scope': 'location'}})
        line['where']['conditions'].append({'field': 'location_ids', 'values': [place]})
        return line
    across, inside = order_line(high, 20), at(low, 10, north)
    warnings = split_warnings(h, [across, inside])
    assert [(w['line_id'], w['other_id'], w['people']) for w in warnings] == [
        (across['id'], inside['id'], 3), (inside['id'], across['id'], 3)]
    assert 'only compared within one order scope' in warnings[0]['message']
    # One scope is one order, whether or not the places are the same.
    assert split_warnings(h, [across, order_line(low, 10)]) == []
    assert split_warnings(h, [at(high, 20, north), at(low, 10, south)]) == []


def test_a_location_order_ignores_a_rule_for_another_place(h):
    north, south = h.seed['locations'][:2]
    ranks_places(h, {'location_id': south})

    def at(place):
        line = order_line(h.seed['services'][0], 20, settings={'allocation_preference': {'order_scope': 'location'}})
        line['where']['conditions'].append({'field': 'location_ids', 'values': [place]})
        return line
    assert split_warnings(h, [at(north)]) == []
    assert len(split_warnings(h, [at(south)])) == 1
