"""Every answer that explains a finding opens, whatever the check stored behind it, and says nothing about leave."""
import ast
import copy
from pathlib import Path
from typing import get_args
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.domain import finding_causes
from packages.domain.rota_summary import cause_summary, rota_summary
from packages.domain.validation import evaluate, finding_observations
from .test_finding_causes import away, cause_data, cause_snapshot, finding, policy, quota, type_definition, uid  # noqa: F401
from .test_hotfix_placement_seniority import _four_tier_cross_location_world, _id
from .test_residency import setup_residency
from .test_rule_catalogue_api import propose
from .test_timeline_layers import stored_publication

PERIOD = 'start=2026-10-01&end=2026-10-31'
LEAVE_KEYS = ('leave_shift_ids', 'duties_during_approved_leave')
REASON = 'Synthetic reason'


def approve_leave(h, person):
    row = h.command('staff', 'request.create', {'person_id': person, 'kind': 'leave', 'start': '2026-10-04T08:00:00+02:00',
                    'end': '2026-10-04T12:00:00+02:00', 'private_reason': 'Synthetic private reason'})['record']
    h.command('approver', 'request.decide', {'decision': 'approve', 'reason': REASON}, row['id'], row['revision'])


def minimum(h, scope, starts_on, ends_on, severity='advisory'):
    return h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 5, 'starts_on': starts_on,
                     'ends_on': ends_on, 'assignment_type_ids': [h.seed['type']]}, scope, severity=severity)


@pytest.fixture
def duty_in_leave(h):
    """A published duty, leave approved over it afterwards, and the next rota published with a minimum not reached."""
    _, _, cohort, types, people, _ = setup_residency(h)
    person = people[0]
    minimum(h, {'person_id': person}, '2026-10-11', '2026-10-18')
    minimum(h, {'rotation_type_id': types[0]['id']}, '2026-10-04', '2026-10-18')
    h.publish(h.shift(h.workspace(), people=[person])['workspace'])
    approve_leave(h, person)
    following = h.shift(h.workspace('Next rota', '2026-10-11', '2026-10-18'), '2026-10-12T08:00:00+02:00',
                        '2026-10-12T12:00:00+02:00', people=[person])['workspace']
    h.publish(h.detail(following)['workspace'])
    with transaction(h.app.state.engine) as db:
        check = db.scalar(select(m.Publication.validation).where(m.Publication.workspace_id == following['id']))
    [stored] = [f for f in finding_observations(check) if f['code'] == 'QUOTA_BELOW_MINIMUM']
    assert stored['cause']['leave_shift_ids'], 'the stored check keeps the leave fact its Fix list groups by'
    rotation = {'action': 'create', 'person_id': person, 'cohort_id': cohort['id'], 'rotation_type_id': types[0]['id'],
                'starts_on': '2026-10-05', 'ends_on': '2026-10-12', 'reason': REASON}
    return person, following, rotation


def test_timeline_opens_for_people_with_duties_during_approved_leave(h, duty_in_leave):
    person, _, _ = duty_in_leave
    for role in ('coordinator', 'approver', 'programme_lead', 'auditor', 'staff'):
        for path in ('/api/timeline?' + PERIOD, f'/api/people/{person}/timeline?{PERIOD}'):
            response = h.client(role).get(path)
            assert response.status_code == 200, (role, path, response.text)
            [row] = [p for p in response.json()['people'] if p['id'] == person]
            assert [c['cause']['required'] for c in row['conflicts'] if c['code'] == 'QUOTA_BELOW_MINIMUM'] == [5], (role, path)
            assert not any(key in response.text for key in LEAVE_KEYS), (role, path)


def test_rota_summary_opens_for_people_with_duties_during_approved_leave(h, duty_in_leave):
    _, following, _ = duty_in_leave
    for role in ('coordinator', 'approver', 'programme_lead', 'auditor'):
        response = h.client(role).get(f"/api/workspaces/{following['id']}/summary")
        assert response.status_code == 200, (role, response.text)
        body = response.json()
        assert any(f['cause'] for f in body['findings'] if f['code'] == 'QUOTA_BELOW_MINIMUM') and body['cause_groups'], role
        # The Fix list inside already named the duties to cover; the explanations add nothing about the leave.
        assert not any(key in str([body['findings'], body['cause_groups']]) for key in LEAVE_KEYS), role


def test_rotation_saves_beside_a_duty_during_approved_leave_and_real_refusals_stay(h, duty_in_leave):
    _, _, rotation = duty_in_leave
    over_leave = {**rotation, 'starts_on': '2026-10-01', 'ends_on': '2026-10-08'}
    refused = h.command('programme_lead', 'timeline.rotation', over_leave, status=409)
    assert refused['error']['code'] == 'ROTATION_LEAVE_NOT_ALLOWED'
    for role in ('programme_lead', 'coordinator'):
        preview = h.client(role).post('/api/timeline/preview', json=rotation)
        assert preview.status_code == 200, (role, preview.text)
        [conflict] = [c for c in preview.json()['conflicts'] if c['code'] == 'QUOTA_BELOW_MINIMUM']
        assert conflict['cause']['required'] and not any(key in preview.text for key in LEAVE_KEYS), role
    saved = h.command('programme_lead', 'timeline.rotation', rotation)
    assert saved['status'] == 'applied' and not any(key in str(saved['conflicts']) for key in LEAVE_KEYS)


def test_rota_summary_opens_when_a_later_place_is_filled_first(h):
    duty = h.configure('assignment_types', {'name': 'Requested place', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'target': 1, 'maximum': 1}]}})['record']['id']
    rota = h.workspace(start='2027-01-04', end='2027-01-08')
    for day, people in (('04', []), ('05', h.seed['people'][:1])):
        rota = h.shift(rota, f'2027-01-{day}T08:00:00+02:00', f'2027-01-{day}T12:00:00+02:00', people=people, typ=duty)['workspace']
    order = propose(h, 'allocation_order', [
        {'id': str(uuid4()), 'weekdays': [weekday], 'starts_on': '2027-01-01',
         'numbers': {'session_priority': {'value': rank, 'level': 'mandatory'}}} for weekday, rank in ((0, 20), (1, 10))],
        catalogue_version=2)['record']
    h.command('approver', 'policy.activate', {'reason': REASON, 'acknowledge_unresolved': True}, order['id'], order['revision'])
    h.command('coordinator', 'workspace.validate', {'reason': REASON}, rota['id'], h.detail(rota)['workspace']['revision'])
    for view in ('', '?view=causes'):
        body = h.get('coordinator', f"/api/workspaces/{rota['id']}/summary{view}")
        assert 'allocation_order_skipped' in {group['code'] for group in body['cause_groups']}


def test_timeline_keeps_every_finding_when_one_explanation_does_not_fit(h, dropped_explanations):
    first, second = h.seed['people'][:2]
    cause = {'code': 'unfilled', 'sessions_found': 1, 'eligible_people': 1, 'days_in_window': 7, 'required': 2}
    hint = {'action': 'open_rota', 'prefill': {'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}}
    base = {'message': 'Synthetic', 'severity': 'warning', 'detail': {}, 'code': 'QUOTA_BELOW_MINIMUM',
            'supervision_population': 'synthetic-population'}  # a comparison field of the check, not of the answer
    stored_publication(h, findings=[
        {**base, 'person_id': first, 'cause': {**cause, first: 1}, 'fix_hints': [hint, {**hint, 'action': first}]},
        {**base, 'person_id': second, 'cause': cause, 'fix_hints': [hint]},
        {**base, 'person_id': second, 'fix_hints': 'not a list'}])
    people = {row['id']: row['conflicts'] for row in h.get('coordinator', '/api/timeline?' + PERIOD)['people']}
    [odd], [good, bare] = people[first], people[second]
    assert odd['message'] == 'Synthetic' and odd['cause'] is None and [r['action'] for r in odd['fix_hints']] == ['open_rota']
    assert good['cause']['required'] == 2 and bare['fix_hints'] == []
    assert [(r.getMessage(), r.part, r.cause_code, r.fields) for r in dropped_explanations] == [
        ('finding_explanation_dropped', 'cause', 'unfilled', ['unknown']),  # an unknown key could itself be a name
        ('finding_explanation_dropped', 'fix_hints', 'unknown', ['action']),
        ('finding_explanation_dropped', 'fix_hints', 'unknown', [''])]
    assert first not in str([vars(r) for r in dropped_explanations])
    dropped_explanations.clear()


def test_a_check_stored_before_the_order_counts_opens_and_is_logged_once(h, dropped_explanations):
    """The first allocation-order explanations had no counts. Their page opens without them, however often it is read."""
    old = {'code': 'allocation_order_skipped', 'earlier_shift_id': 'a', 'later_shift_id': 'b', 'earlier_priority_tier': 20,
           'priority_tier': 10, 'order_scope': 'location', 'rule_id': 'r', 'rule_version': 1, 'skip_reasons': [], 'candidates': [],
           'basis': 'known_records_not_solver_proof'}
    person = h.seed['people'][0]
    stored = stored_publication(h, findings=[{'code': 'ALLOCATION_ORDER', 'message': f'Synthetic {n}', 'severity': 'error',
                                              'person_id': person, 'detail': {}, 'cause': old, 'fix_hints': []} for n in range(3)])
    before = copy.deepcopy(stored)
    for _ in range(2):
        [row] = [p for p in h.get('coordinator', '/api/timeline?' + PERIOD)['people'] if p['id'] == person]
        assert [(c['message'], c['cause']) for c in row['conflicts']] == [(f'Synthetic {n}', None) for n in range(3)]
    assert [(r.part, r.cause_code) for r in dropped_explanations] == [('cause', 'allocation_order_skipped')]
    assert stored == before
    dropped_explanations.clear()


def test_timeline_names_no_duties_in_leave_in_a_findings_detail(h):
    person, fact = h.seed['people'][0], {'classification': 'duties_during_approved_leave', 'leave_shift_ids': ['synthetic-duty']}
    base = {'message': 'Synthetic', 'severity': 'warning', 'person_id': person}
    stored = stored_publication(h, findings=[{**base, **fact, 'code': 'UNAVAILABLE', 'detail': {
        **fact, 'rule_severity': 'advisory', 'derived_findings': [{**base, **fact, 'code': 'UNAVAILABLE', 'detail': fact}]}}])
    before = copy.deepcopy(stored)
    for role in ('coordinator', 'approver', 'auditor', 'staff'):
        response = h.client(role).get(f'/api/people/{person}/timeline?{PERIOD}')
        assert response.status_code == 200, (role, response.text)
        if role != 'staff':  # the staff view leaves the detail out
            [conflict] = response.json()['people'][0]['conflicts']
            assert conflict['detail']['rule_severity'] == 'advisory' and len(conflict['detail']['derived_findings']) == 1
        assert not any(key in response.text for key in LEAVE_KEYS), role
    assert stored == before


def _no_sessions(data, pid):
    quota(data, pid)
    data['shifts'], data['focus_ids'] = [], []
    return finding(data)


def _not_eligible(data, pid):
    quota(data, pid)
    data['eligibilities'] = [r for r in data['eligibilities'] if r['person_id'] != pid]
    return finding(data)


def _capacity_short(data, pid):
    quota(data, pid, amount=2)
    type_definition(data, requirements=[{'minimum': 0, 'maximum': 10}])
    return finding(data)


def _assigned(data, pid):
    shift = data['shifts'][0]
    shift['participants'] = [{'id': uid('assigned'), 'person_id': pid, 'start': shift['start'], 'end': shift['end'],
                              'participation': 'staff', 'overtime': False, 'team_lead': False}]


def _on_leave(data, pid):
    quota(data, pid, amount=2)
    _assigned(data, pid)
    data['availability'] = [{'id': uid('leave'), 'person_id': pid, 'kind': 'approved_leave',
                             'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-05T00:00:00+02:00'}]
    [found] = [f for f in finding_observations(evaluate(data)) if f['code'] == 'QUOTA_BELOW_MINIMUM']
    assert found['cause']['leave_shift_ids'] == [data['shifts'][0]['id']]
    return found


def _nobody_in_scope(data, pid):
    policy(data, {'kind': 'minimum_cover', 'minimum': 1}, {'programme_id': uid('nobody')}, 'cover')
    return finding(data, 'SCOPED_COVERAGE_GAP')


def _part_of_period(data, pid):
    away(data, pid, '2026-10-05', '2026-10-11')
    quota(data, pid, amount=2)
    data['shifts'], data['focus_ids'] = [], []
    return finding(data)


def _unfilled(data, pid):
    quota(data, pid)
    return finding(data)


def _above_limit(data, pid):
    quota(data, pid, comparison='maximum', amount=0)
    _assigned(data, pid)
    return finding(data, 'QUOTA_ABOVE_MAXIMUM')


def _minimum_above_maximum(data, pid):
    quota(data, pid, amount=2)
    quota(data, pid, comparison='maximum', amount=0)['id'] = uid('maximum')
    return finding(data)


def _later_place_first(data, pid):
    """The earlier place asks for two and has one; the later place is filled already."""
    people = [{'id': _id(f'res-{n}'), 'name': f'Resident {n}'} for n in (1, 2, 3)]
    world = copy.deepcopy(_four_tier_cross_location_world(people=people))
    earlier, later = world['shifts'][0], world['shifts'][2]
    for definition in (earlier['type_snapshot']['definition'], world['types'][earlier['assignment_type_id']]['definition']):
        definition['requirements'][0].update(target=2, maximum=2)
    for shift, person in ((earlier, people[0]), (later, people[1])):
        shift['participants'] = [{'id': _id('a-' + person['id']), 'shift_id': shift['id'], 'person_id': person['id'],
            'start': shift['start'], 'end': shift['end'], 'participation': 'staff', 'overtime': False, 'revision': 1}]
    [found] = [f for f in finding_observations(evaluate(world)) if f['code'] == 'ALLOCATION_ORDER'
               and f['detail']['earlier_shift_id'] == earlier['id']]
    assert {key: found['cause'][key] for key in ('required', 'actual', 'places_available', 'eligible_people')} == {
        'required': 2, 'actual': 1, 'places_available': 1, 'eligible_people': 3}
    return found


def _fill(shift, number):
    shift['participants'] = [{'id': _id('a-' + shift['id']), 'shift_id': shift['id'], 'person_id': _id(f'res-{number}'),
        'start': shift['start'], 'end': shift['end'], 'participation': 'staff', 'overtime': False, 'revision': 1}]


def test_each_open_earlier_place_has_one_card_whatever_later_places_are_used():
    """Services 1 to 4 fill in that order, a week at a time. A card names the open place, never the ones used too early."""
    world = copy.deepcopy(_four_tier_cross_location_world(people=[{'id': _id(f'res-{n}'), 'name': f'Resident {n}'} for n in (1, 2, 3)]))
    first = world['shifts']
    second = [{**copy.deepcopy(s), 'id': _id('second-' + s['id']), 'start': s['start'].replace('2027-01-0', '2027-01-1'),
               'end': s['end'].replace('2027-01-0', '2027-01-1')} for s in first]
    for number, shift in enumerate(first[1:], 1):  # Service 1 is open in the first week, Service 2 in the second
        _fill(shift, number)
    _fill(second[0], 1)
    _fill(second[2], 2)
    world['shifts'] = first + second
    world['focus_ids'] = [s['id'] for s in world['shifts']]
    check = evaluate(world)
    cards = [g for g in cause_summary(check)['cause_groups'] if g['code'] == 'allocation_order_skipped']
    prefills = [[hint['prefill'] for hint in card['fix_hints']] for card in cards]
    assert [(card['count'], [(p['service_ids'], p['shift_ids'], p['starts_on']) for p in shown]) for card, shown in zip(cards, prefills)] == [
        (3, [([_id('svc-1')], [first[0]['id']], '2027-01-04')]),
        (1, [([_id('svc-2')], [second[1]['id']], '2027-01-15')])]
    # Every later place keeps its own finding, and the Fix list leads to all of them and to the open ones.
    used = [*first[1:], second[2]]
    assert {f['shift_id'] for f in check['findings'] if f['code'] == 'ALLOCATION_ORDER'} == {s['id'] for s in used}
    [entry] = [c for c in rota_summary(check, world['shifts'])['fix_list']['causes'] if set(c['shift_ids']) & {s['id'] for s in used}]
    assert set(entry['shift_ids']) == {first[0]['id'], second[1]['id'], *(s['id'] for s in used)}
    assert entry['meta'] == '4–16 Jan 2027'


CASES = {'no_candidate_sessions': _no_sessions, 'no_eligible_people': _not_eligible, 'capacity_short': _capacity_short,
         'person_unavailable': _on_leave, 'empty_population': _nobody_in_scope, 'partial_window': _part_of_period,
         'unfilled': _unfilled, 'above_limit': _above_limit, 'maximum_below_minimum': _minimum_above_maximum,
         'allocation_order_skipped': _later_place_first}


@pytest.mark.parametrize('code', get_args(s.FindingCauseCode))
def test_every_cause_code_and_its_fixes_fit_the_contract(cause_data, code):
    found = CASES[code](*cause_data)  # a new code needs a case here
    assert found['cause']['code'] == code and found['fix_hints']
    s.FindingCause.model_validate({k: v for k, v in found['cause'].items() if k not in s.INTERNAL_CAUSE_FIELDS})
    for hint in found['fix_hints']:
        s.FindingFixHint.model_validate(hint)


def test_every_field_and_code_a_cause_is_written_with_is_known_to_the_contract():
    """Reads the writer, so a field added on a path no case above takes is found too."""
    tree = ast.parse(Path(finding_causes.__file__).read_text(encoding='utf-8'))
    names = lambda node: {k.value for k in node.keys if isinstance(k, ast.Constant)}
    is_cause = lambda node: isinstance(node, ast.Name) and node.id == 'cause' or (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == 'cause')
    written, codes = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict) and {'code', 'basis'} <= names(node):
            written |= names(node)
            codes |= {v.value for k, v in zip(node.keys, node.values) if k.value == 'code' and isinstance(v, ast.Constant)}
        elif isinstance(node, ast.Dict) and 'no_candidate_sessions' in names(node):  # the fixes of each code
            codes |= names(node)
        elif isinstance(node, ast.FunctionDef) and node.name == 'leave_classification':
            written |= set().union(*(names(d) for d in ast.walk(node) if isinstance(d, ast.Dict)))
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) and is_cause(node.value):
            written.add(node.slice.value)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'update' and is_cause(node.func.value):
            assert all(ast.unparse(a).startswith('self.leave_classification(') for a in node.args), ast.unparse(node)
            written |= {k.arg for k in node.keywords}
    known = s.FindingCause.model_fields.keys()
    assert {'code', 'actual', 'proration', 'qualified_people', 'leave_shift_ids', 'later_shift_id'} <= written
    assert not written - known - s.INTERNAL_CAUSE_FIELDS and not s.INTERNAL_CAUSE_FIELDS & known
    assert codes == set(get_args(s.FindingCauseCode))
