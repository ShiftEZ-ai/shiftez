"""Refusals expose only the clash fields the planner consumes."""
import json
from apps.api.services.planning import refusal_details


def test_refusal_projection_drops_large_diagnostics_and_advisory_findings():
    clash = {'code': 'OVERLAP', 'severity': 'error', 'person_id': 'person', 'shift_id': 'session',
             'start': '2027-06-01T08:00:00+02:00', 'message': 'Person is already on duty on 1 June',
             'detail': {'private_evidence': 'x' * 1_700_000}, 'candidates': list(range(10000))}
    result = refusal_details([clash, {**clash, 'severity': 'warning'}])
    assert result['findings'] == [{k: v for k, v in clash.items() if k not in {'detail', 'candidates'}}]
    assert len(json.dumps(result)) < 1000


def test_a_refused_change_names_both_duties_that_overlap_and_the_list_of_people_only_says_so():
    from apps.api.services import staffing
    from packages.domain.validation import evaluate
    from tests.test_schedule_score_scale import department

    data = department()
    early, late = data['shifts'][0], data['shifts'][3]  # the same hours
    data['shifts'] = [early, late]
    data['focus_ids'] = [early['id'], late['id']]
    early['type_snapshot']['name'], late['type_snapshot']['name'] = 'Ward round', 'Theatre list'
    person = early['participants'][0]['person_id']
    [row], slot = staffing.check_people(data, late, None, {person})
    assert [f['message'] for f in row['findings'] if f['code'] == 'TIME_OVERLAP'] == ['Already working another duty at this time.']

    late['participants'].append({**slot, 'id': 'late-seat', 'shift_id': late['id'], 'person_id': person})
    refused = refusal_details(evaluate(data)['findings'])['findings']
    [overlap] = {f['message'] for f in refused if f['code'] == 'TIME_OVERLAP'}
    assert 'Ward round' in overlap and 'Theatre list' in overlap and ' and ' in overlap and ' overlap' in overlap
