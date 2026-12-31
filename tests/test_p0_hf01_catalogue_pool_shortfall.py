"""Regression coverage for period catalogue staffing-pool tag materialization."""
import copy
from datetime import UTC, datetime
from uuid import uuid4

from apps.api.services import rule_catalogue
from apps.api.services import people as people_service
from packages.contracts.rule_catalogue import CATALOGUE_BY_ID
from packages.domain import leadership


A = datetime(2027, 1, 1, 0, tzinfo=UTC)
B = datetime(2027, 1, 2, 0, tzinfo=UTC)


def _data():
    return {
        'organisation': {'timezone': 'UTC'},
        'department': {'id': 'dept-1'},
        'categories': {
            'senior': {'id': 'senior', 'starts_on': '2020-01-01'},
            'junior': {'id': 'junior', 'starts_on': '2020-01-01'},
        },
        'people': {
            'p1': {'id': 'p1', 'active': True, 'tags': [], 'tag_ids': []},
            'p2': {'id': 'p2', 'active': True, 'tags': [], 'tag_ids': []},
            'p3': {'id': 'p3', 'active': True, 'tags': [], 'tag_ids': []},
        },
        'memberships': [
            {'person_id': 'p1', 'department_id': 'dept-1', 'category_id': 'senior', 'starts_on': '2020-01-01'},
            {'person_id': 'p2', 'department_id': 'dept-1', 'category_id': 'senior', 'starts_on': '2020-01-01'},
            {'person_id': 'p3', 'department_id': 'dept-1', 'category_id': 'junior', 'starts_on': '2020-01-01'},
        ],
        'eligibilities': [],
        'services': {},
        'locations': {},
        'types': {},
        'tags': {
            'tag-primary': {'id': 'tag-primary', 'name': 'Lead Primary', 'members': {'people': ['p1']}},
            'tag-backup': {'id': 'tag-backup', 'name': 'Lead Backup', 'members': {'people': ['p2']}},
        },
    }


def _line(line_id='lead-line'):
    return {
        'id': line_id,
        'where': {'conditions': []},
        'numbers': {'min': {'value': 2, 'level': 'mandatory'}},
        'settings': {},
    }


def _rule(order, line):
    return {
        'id': 'team_leads',
        'catalogue_version': 2,
        'settings': {'team_lead_requirement': {'selection_order': order}},
        'lines': [line],
    }


def test_pool_warning_materializes_raw_period_tags_without_mutating_snapshot():
    data = _data()
    line = _line()
    rule = _rule([
        {'conditions': [{'field': 'tags', 'values': ['tag-primary']}]},
        {'conditions': [{'field': 'tags', 'values': ['Lead Backup']}]},
    ], line)
    before = copy.deepcopy(data)

    # This is the observed pre-fix failure mode. The tag table has membership,
    # but raw person rows have not yet received the canonical tag facts.
    assert leadership.catalogue_staffing_pool(
        data, {'p1', 'p2', 'p3'}, line['where'], A, B, rule=rule, line=line) == set()

    assert rule_catalogue._pool_shortfall_warnings(
        CATALOGUE_BY_ID['team_leads'], rule, [line], {'lead-line': {'p1', 'p2', 'p3'}},
        data=data, a=A, b=B) == []
    assert data == before

    nobody = _rule([{'conditions': [{'field': 'tags', 'values': ['missing-tag']}]}], _line('empty-line'))
    warnings = rule_catalogue._pool_shortfall_warnings(
        CATALOGUE_BY_ID['team_leads'], nobody, nobody['lines'], {'empty-line': {'p1', 'p2', 'p3'}},
        data=data, a=A, b=B)
    assert warnings[0]['kind'] == 'pool_shortfall'
    assert warnings[0]['eligible_people'] == 0


def test_period_records_carries_rotation_service_grants_into_people_period(monkeypatch):
    grant = {'id': 'grant-1', 'department_id': 'dept-1', 'rotation_type_id': 'rotation-1',
             'service_id': 'service-1', 'duty_type_ids': ['type-1'], 'duty_mode': 'any'}

    def records_many(_db, sources):
        assert 'rotation_type_service_grants' in sources
        return {name: ([grant] if name == 'rotation_type_service_grants' else []) for name in sources}

    monkeypatch.setattr(people_service, 'records_many', records_many)
    period = people_service.period_records(None, 'dept-1', A.date(), B.date())
    assert period['rotation_type_service_grants'] == [grant]


def test_catalogue_get_period_pool_uses_materialized_uuid_and_name_tiers(h):
    primary = h.configure('tags', {'name': 'Period Lead Primary', 'labels': ['people']})['record']
    backup = h.configure('tags', {'name': 'Period Lead Backup', 'labels': ['people']})['record']
    for pid, name in zip(h.seed['people'][:2], (primary['name'], backup['name']), strict=True):
        person = next(row for row in h.get('admin', '/api/catalogues')['people'] if row['id'] == pid)
        h.configure('people', {'display_name': person['display_name'], 'tags': [name]}, pid, person['revision'])

    line_id = str(uuid4())
    line = {
        'id': line_id,
        'starts_on': '2026-12-31',
        'ends_on': '2027-01-02',
        'numbers': {'min': {'value': 2, 'level': 'mandatory'}},
    }
    proposal = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'team_leads',
        'catalogue_version': 2,
        'settings': {'team_lead_requirement': {'selection_order': [
            {'conditions': [{'field': 'tags', 'values': [primary['id']]}]},
            {'conditions': [{'field': 'tags', 'values': [backup['name']]}]},
        ]}},
        'lines': [line],
        'reason': 'Synthetic P0 HF-01 period tag-pool regression',
    })['record']
    h.command('approver', 'policy.activate', {'reason': 'Independent synthetic regression review'},
              proposal['id'], proposal['revision'])

    body = h.get('coordinator', '/api/rules/catalogue?day=2027-01-01')
    shown = next(entry for entry in body['entries'] if entry['id'] == 'team_leads')
    assert shown['reach'][line_id] == 2
    assert not [warning for warning in shown['warnings'] if warning['kind'] == 'pool_shortfall']


def test_catalogue_get_period_pool_keeps_rotation_grants_and_setup_where(h):
    service = h.configure('services', {
        'name': 'Synthetic rotation-authorized clinic', 'short_code': 'RACL',
        'starts_on': '2020-01-01',
    })['record']['id']
    rotation_type = h.configure('rotation_types', {
        'name': 'Synthetic rotation-authorized placement', 'starts_on': '2020-01-01',
    })['record']['id']
    programme = h.configure('programmes', {
        'name': 'Synthetic rotation-authorized programme', 'starts_on': '2020-01-01',
    })['record']['id']
    cohort = h.configure('cohorts', {
        'name': 'Synthetic rotation-authorized cohort', 'programme_id': programme,
        'starts_on': '2020-01-01', 'ends_on': '2030-01-01',
    })['record']['id']
    for pid in h.seed['people'][:2]:
        h.configure('programme_memberships', {
            'person_id': pid, 'programme_id': programme, 'starts_on': '2026-12-01',
            'ends_on': '2027-02-01',
        })
        h.configure('rotations', {
            'person_id': pid, 'cohort_id': cohort, 'rotation_type_id': rotation_type,
            'service_id': service,
            'starts_on': '2026-12-01',
            'ends_on': '2027-02-01',
        })
    h.configure('rotation_type_service_grants', {
        'rotation_type_id': rotation_type, 'service_id': service,
        'duty_type_ids': [h.seed['type']], 'duty_mode': 'any',
    })
    primary = h.configure('tags', {'name': 'Period Grant Primary', 'labels': ['people']})['record']
    backup = h.configure('tags', {'name': 'Period Grant Backup', 'labels': ['people']})['record']
    for pid, name in zip(h.seed['people'][:2], (primary['name'], backup['name']), strict=True):
        person = next(row for row in h.get('admin', '/api/catalogues')['people'] if row['id'] == pid)
        h.configure('people', {'display_name': person['display_name'], 'tags': [name]}, pid, person['revision'])

    line_id = str(uuid4())
    line = {
        'id': line_id,
        'starts_on': '2026-12-31',
        'ends_on': '2027-01-02',
        'where': {'conditions': [
            {'field': 'assignment_type_ids', 'values': [h.seed['type']]},
            {'field': 'service_ids', 'values': [service]},
            {'field': 'location_ids', 'values': [h.seed['locations'][0]]},
        ]},
        'numbers': {'min': {'value': 2, 'level': 'mandatory'}},
    }
    proposal = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'team_leads', 'catalogue_version': 2,
        'settings': {'team_lead_requirement': {'selection_order': [
            {'conditions': [{'field': 'tags', 'values': [primary['id']]}]},
            {'conditions': [{'field': 'tags', 'values': [backup['name']]}]},
        ]}},
        'lines': [line],
        'reason': 'Synthetic P0 HF-01 rotation grant period regression',
    })['record']
    h.command('approver', 'policy.activate', {'reason': 'Independent synthetic regression review'},
              proposal['id'], proposal['revision'])

    body = h.get('coordinator', '/api/rules/catalogue?day=2027-01-01')
    shown = next(entry for entry in body['entries'] if entry['id'] == 'team_leads')
    assert shown['reach'][line_id] == 2
    assert not [warning for warning in shown['warnings'] if warning['kind'] == 'pool_shortfall']
