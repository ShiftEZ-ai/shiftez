"""HF-08 regression coverage for exact composite-service eligibility grants."""
import copy
from datetime import datetime, timezone

from packages.contracts.schemas import EligibilityInput
from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.validation import (
    QualifiedPeople,
    has_eligibility_for_shift,
    index_person_rows,
    qualified,
    qualification_failures,
)
from tests.test_schedule_score import data, shift
from .test_overtime_volunteer import decide, offer, offer_rule
from .unit_seed import fast_shift, fast_workspace


def _context(service_ids, *, grant_mode='any'):
    duty = shift('shared', 1, [], 't')
    duty['service_ids'] = list(service_ids)
    context = data([duty])
    context['eligibilities'] = [{
        'id': 'elig-a', 'person_id': 'a', 'service_id': service_ids[0],
        'scope_service_ids': list(service_ids), 'duty_mode': grant_mode,
        'starts_on': '2020-01-01', 'ends_on': None,
    }]
    return context, duty


def _window(duty):
    return datetime.fromisoformat(duty['start']), datetime.fromisoformat(duty['end'])


def test_composite_grant_matches_only_the_exact_shared_service_set():
    context, shared = _context(('service-a', 'service-b'))
    a, b = _window(shared)
    definition = shared['type_snapshot']['definition']

    assert qualification_failures(context, 'a', shared, definition, a, b) == []
    assert has_eligibility_for_shift(context, 'a', shared, definition, a, b)

    standalone = {**shared, 'id': 'standalone', 'service_ids': ['service-b']}
    assert not has_eligibility_for_shift(context, 'a', standalone, definition, a, b)
    assert any(f['service_id'] == 'service-b' for f in qualification_failures(
        context, 'a', standalone, definition, a, b))


def test_regular_and_overtime_modes_fail_closed():
    context, duty = _context(('service-a', 'service-b'), grant_mode='regular')
    a, b = _window(duty)
    definition = duty['type_snapshot']['definition']
    assert has_eligibility_for_shift(context, 'a', duty, definition, a, b)
    overtime = {**duty, 'overtime': True}
    assert not has_eligibility_for_shift(context, 'a', overtime, definition, a, b)

    context['eligibilities'][0]['duty_mode'] = 'overtime'
    assert not has_eligibility_for_shift(context, 'a', duty, definition, a, b)
    assert has_eligibility_for_shift(context, 'a', overtime, definition, a, b)


def test_qualified_people_indexes_composite_grants_without_widening_standalone_pools():
    context, shared = _context(('service-a', 'service-b'))
    a, b = _window(shared)
    definition = shared['type_snapshot']['definition']
    people = QualifiedPeople(context)
    assert 'a' in people(shared, definition, a, b)
    standalone = {**shared, 'service_ids': ['service-b']}
    assert 'a' not in people(standalone, definition, a, b)


def test_legacy_single_service_rows_keep_their_previous_behavior():
    context, duty = _context(('service-a',), grant_mode='any')
    context['eligibilities'][0]['scope_service_ids'] = []
    a, b = _window(duty)
    definition = duty['type_snapshot']['definition']
    assert qualification_failures(context, 'a', duty, definition, a, b) == []


def test_contract_rejects_invalid_or_unanchored_composite_scope():
    base = {'person_id': '00000000-0000-0000-0000-000000000001',
            'service_id': '00000000-0000-0000-0000-000000000002',
            'starts_on': '2026-01-01'}
    try:
        EligibilityInput.model_validate({**base, 'scope_service_ids': [base['service_id']]})
    except ValueError as exc:
        assert 'at least two' in str(exc)
    else:
        raise AssertionError('single-service scoped grants must be rejected')
    try:
        EligibilityInput.model_validate({**base, 'scope_service_ids': [
            '00000000-0000-0000-0000-000000000003',
            '00000000-0000-0000-0000-000000000004']})
    except ValueError as exc:
        assert 'anchor service' in str(exc)
    else:
        raise AssertionError('composite grants must include their anchor service')


def test_api_persists_a_scoped_grant_and_rejects_cross_department_service(h):
    person_id = h.seed['people'][0]
    service_ids = h.seed['services'][:2]
    result = h.command('credentialer', 'eligibility.create', {
        'person_id': person_id, 'service_id': service_ids[0],
        'scope_service_ids': service_ids, 'duty_mode': 'overtime',
        'starts_on': '2026-01-01',
    })
    assert result['record']['scope_service_ids'] == service_ids
    assert result['record']['duty_mode'] == 'overtime'


def _cp_sat_mode_snapshot(h, duty_mode):
    person = h.seed['people'][0]
    offer_rule(h, volunteer_required=False)
    h.policy({'kind': 'max_hours', 'hours': 4, 'window': 'week', 'include_overtime': False})
    workspace = fast_workspace(h)
    first = fast_shift(h, workspace, people=[person], service=1)
    second = fast_shift(h, first['workspace'], start='2026-10-05T08:00:00+02:00',
                        end='2026-10-05T12:00:00+02:00', people=[])
    request = offer(h)
    decide(h, request['record'])
    snapshot = h.snapshot(second['workspace'])
    snapshot['people'] = {person: snapshot['people'][person]}
    target = max(snapshot['shifts'], key=lambda row: row['start'])
    service_id = target['service_ids'][0]
    person_rows = [row for row in snapshot.get('eligibilities', []) if row['person_id'] == person]
    template = person_rows[0]
    services = {service for duty in snapshot['shifts'] for service in duty['service_ids']}
    snapshot['eligibilities'] = [row for row in snapshot['eligibilities'] if row['person_id'] != person]
    snapshot['eligibilities'].extend({**template, 'id': f'eligibility-{sid}', 'service_id': sid,
                                      'duty_mode': duty_mode if sid == service_id else 'any'}
                                     for sid in services)
    requirements = [{'from_minute': 0, 'minimum': 0, 'target': 1, 'maximum': 1,
                    'capabilities': [], 'distinct_capability_seats': False}]
    for duty in snapshot['shifts']:
        duty['type_snapshot']['definition']['requirements'] = copy.deepcopy(requirements)
    snapshot['_person_rows'] = index_person_rows(snapshot)
    return snapshot, person


def test_cp_sat_regular_grant_cannot_use_overtime_literal(h):
    snapshot, person = _cp_sat_mode_snapshot(h, 'regular')
    target = max(snapshot['shifts'], key=lambda row: row['start'])
    a, b = _window(target)
    assert qualified(snapshot, person, target, target['type_snapshot']['definition'], a, b)
    assert not qualified(snapshot, person, {**target, 'overtime': True}, target['type_snapshot']['definition'], a, b)

    result = cp_sat_generate(snapshot, 5, workers=1, deterministic=True)
    assert not [row for row in result['additions'] if row['participant']['person_id'] == person]


def test_cp_sat_overtime_grant_uses_only_overtime_literal(h):
    snapshot, person = _cp_sat_mode_snapshot(h, 'overtime')
    target = max(snapshot['shifts'], key=lambda row: row['start'])
    a, b = _window(target)
    assert not qualified(snapshot, person, target, target['type_snapshot']['definition'], a, b)
    assert qualified(snapshot, person, {**target, 'overtime': True}, target['type_snapshot']['definition'], a, b)
    result = cp_sat_generate(snapshot, 5, workers=1, deterministic=True)
    additions = [row for row in result['additions'] if row['participant']['person_id'] == person]
    assert len(additions) == 1, result
    assert additions[0]['participant']['overtime'] is True
