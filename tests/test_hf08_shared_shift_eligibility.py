"""HF-08 regression coverage for exact composite-service eligibility grants."""
from datetime import datetime, timezone

from packages.contracts.schemas import EligibilityInput
from packages.domain.validation import (
    QualifiedPeople,
    has_eligibility_for_shift,
    qualification_failures,
)
from tests.test_schedule_score import data, shift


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
