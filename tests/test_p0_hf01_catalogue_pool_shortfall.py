"""Regression coverage for period catalogue staffing-pool tag materialization."""
import copy
from datetime import UTC, date, datetime, timedelta
from itertools import combinations
from random import Random
from uuid import uuid4

import pytest

from apps.api.services import rule_catalogue
from apps.api.services import people as people_service
from packages.contracts.rule_catalogue import CATALOGUE_BY_ID
from packages.domain import leadership
from packages.domain.conditions import tag_scope
from packages.domain.rule_lines import scope_of
from packages.domain.validation import qualified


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


def test_pool_warning_expands_setup_tags_before_duty_witnessing():
    """Raw warning lines must resolve service tags just like the reach projection."""
    data = _data()
    data['services'] = {'clinic': {'id': 'clinic', 'starts_on': '2020-01-01'}}
    data['eligibilities'] = [{'person_id': 'p1', 'service_id': 'clinic', 'starts_on': '2020-01-01'}]
    data['tags']['tag-clinic'] = {
        'id': 'tag-clinic', 'name': 'Tagged clinic', 'members': {'services': ['clinic']},
    }
    line = {
        'id': 'tagged-service-line',
        'where': {'conditions': [{'field': 'service_ids', 'values': ['tag-clinic']}]},
        'numbers': {'min': {'value': 1, 'level': 'mandatory'}},
        'settings': {},
    }
    rule = {'id': 'team_leads', 'catalogue_version': 2, 'settings': {}, 'lines': [line]}

    # Before this fix the raw ``scope_of(line)`` contained the tag ID, so the
    # synthetic setup had no matching service and returned an empty pool even
    # though the person-side reach contained p1.  The shared pool boundary now
    # resolves the same tag expansion as the catalogue reach path.
    assert tag_scope(data, scope_of(line))['service_ids'] == ['tag-clinic', 'clinic']
    assert leadership.catalogue_staffing_pool(
        data, {'p1'}, scope_of(line), A, B, rule=rule, line=line) == {'p1'}
    assert leadership.catalogue_staffing_pool(
        data, {'p1'}, {'service_id': 'tag-clinic', 'service_ids': []}, A, B) == {'p1'}
    assert rule_catalogue._pool_shortfall_warnings(
        CATALOGUE_BY_ID['team_leads'], rule, [line], {'tagged-service-line': {'p1'}},
        data=data, a=A, b=B) == []


@pytest.mark.parametrize('selector', [
    {'location_id': 'empty'},
    {'location_ids': ['empty']},
    {'conditions': [{'field': 'location_ids', 'op': 'all', 'values': ['empty']}]},
    {'conditions': [{'field': 'location_ids', 'count': 'each', 'values': ['empty']}]},
])
def test_empty_setup_tag_cannot_admit_a_reachable_candidate(selector):
    data = _data()
    data['locations']['room'] = {'id': 'room', 'starts_on': '2020-01-01'}
    data['tags']['empty'] = {'name': 'Empty', 'members': {}}
    assert leadership.catalogue_staffing_pool(data, {'p1'}, {'location_id': 'room'}, A, B) == {'p1'}
    assert leadership.catalogue_staffing_pool(data, {'p1'}, selector, A, B) == set()


def test_period_records_carries_rotation_service_grants_into_people_period(monkeypatch):
    grant = {'id': 'grant-1', 'department_id': 'dept-1', 'rotation_type_id': 'rotation-1',
             'service_id': 'service-1', 'duty_type_ids': ['type-1'], 'duty_mode': 'any'}

    def records_many(_db, sources):
        assert 'rotation_type_service_grants' in sources
        return {name: ([grant] if name == 'rotation_type_service_grants' else []) for name in sources}

    monkeypatch.setattr(people_service, 'records_many', records_many)
    period = people_service.period_records(None, 'dept-1', A.date(), B.date())
    assert period['rotation_type_service_grants'] == [grant]


@pytest.mark.parametrize(('spans', 'first', 'last'), [
    ([], '2027-01-01', '2027-01-02'),
    ([('2026-01-01', None)], '2027-01-01', '2027-01-02'),
    ([('2027-03-01', None)], '2027-03-01', '2027-03-02'),
    ([('2026-01-01', '2027-02-01')], '2026-01-01', '2027-02-01'),
    ([('2026-01-01', '2027-01-01')], '2026-01-01', '2027-01-01'),
    ([(None, '2026-09-01')], '2026-08-31', '2026-09-01'),
    ([('2026-01-01', None), ('2026-06-01', '2026-09-01')], '2026-06-01', '2027-01-02'),
    ([('2026-01-01', None), ('2027-03-01', None)], '2027-01-01', '2027-03-02'),
    ([(None, None), ('2026-06-01', '2026-09-01')], '2026-06-01', '2027-01-02'),
])
def test_check_window_covers_each_line(spans, first, last):
    lines = [{**_line(str(i)), 'starts_on': start, 'ends_on': end} for i, (start, end) in enumerate(spans)]
    rule = {'id': 'team_leads', 'catalogue_version': 2, 'lines': lines}
    assert rule_catalogue._check_window(rule, A.date()) == (date.fromisoformat(first), date.fromisoformat(last))


def test_check_window_stays_nonempty_when_the_quota_block_ends_before_the_line():
    rule = {'id': 'duties_per_period', 'settings': {
        'block_quota': {'starts_on': '2026-01-01', 'ends_on': '2026-02-01'},
    }, 'lines': [{**_line(), 'starts_on': '2026-03-01'}]}
    assert rule_catalogue._check_window(rule, A.date()) == (A.date(), B.date())


@pytest.mark.parametrize(('eligibility', 'eligible'), [
    ({'starts_on': '2027-01-01'}, 2),
    ({'starts_on': '2026-01-01', 'ends_on': '2027-01-01'}, 0),
], ids=['newly-eligible', 'expired'])
def test_open_ended_team_leads_use_eligibility_on_the_requested_day(h, eligibility, eligible):
    service = h.configure('services', {
        'name': 'Synthetic dated clinic', 'short_code': 'DTC', 'starts_on': '2020-01-01',
    })['record']['id']
    for pid in h.seed['people'][:2]:
        h.command('credentialer', 'eligibility.create', {'person_id': pid, 'service_id': service, **eligibility})
    line = {**_line(str(uuid4())), 'starts_on': '2026-01-01', 'ends_on': None, 'where': _where([service])}
    draft = {'catalogue_version': 2, 'lines': [line]}
    proposal = h.command('coordinator', 'rule.propose', {
        **draft, 'catalogue_id': 'team_leads', 'reason': 'Synthetic open-ended lead coverage',
    })['record']
    h.command('approver', 'policy.activate', {'reason': 'Independent synthetic review'},
              proposal['id'], proposal['revision'])

    root = '/api/rules/catalogue'
    body = h.get('coordinator', root + '?day=2027-01-01')
    shown = next(entry for entry in body['entries'] if entry['id'] == 'team_leads')
    assert shown['reach'][line['id']] == eligible
    detail = h.get('coordinator', root + '/team_leads/detail?version=2&day=2027-01-01')
    response = h.client('coordinator').post(root + '/team_leads/check', json={**draft, 'day': '2027-01-01'})
    assert response.status_code == 200, response.text
    checked = response.json()
    assert not checked['issues'] and not detail['check']['issues']
    for result in (shown, detail['entry'], detail['check'], checked):
        shortfalls = [(w['line_id'], w['required'], w['eligible_people'])
                      for w in result['warnings'] if w['kind'] == 'pool_shortfall']
        assert shortfalls == ([] if eligible else [(line['id'], 2, 0)])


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


@pytest.mark.parametrize(('kind', 'field', 'empty'), [
    (None, None, False),
    ('locations', 'location_ids', False),
    ('assignment_types', 'assignment_type_ids', False),
    ('locations', 'location_ids', True),
], ids=['service', 'service-location', 'service-duty-type', 'empty-location'])
def test_catalogue_get_future_day_keeps_setup_tag_witnesses(h, kind, field, empty):
    service = h.configure('services', {
        'name': 'Synthetic tagged clinic', 'short_code': 'TGC', 'starts_on': '2020-01-01',
    })['record']['id']
    tag = h.configure('tags', {
        'name': 'Tagged clinic group', 'labels': ['services'],
    })['record']
    h.command('admin', 'tag.members', {
        'add': [{'kind': 'services', 'id': service}], 'remove': [],
        'reason': 'Synthetic tagged clinic setup',
    }, tag['id'], tag['revision'])
    conditions = [{'field': 'service_ids', 'values': [tag['id']]}]
    if kind:
        setup_tag = h.configure('tags', {'name': 'Duty scope', 'labels': [kind]})['record']
        if not empty:
            member = h.seed['locations'][0] if kind == 'locations' else h.seed['type']
            h.command('admin', 'tag.members', {
                'add': [{'kind': kind, 'id': member}], 'remove': [],
                'reason': 'Synthetic tagged duty scope',
            }, setup_tag['id'], setup_tag['revision'])
        conditions.append({'field': field, 'values': [setup_tag['id']]})
    lead_tags = [
        h.configure('tags', {'name': 'Future lead tier one', 'labels': ['people']})['record'],
        h.configure('tags', {'name': 'Future lead tier two', 'labels': ['people']})['record'],
    ]
    for pid, lead_tag in zip(h.seed['people'][:2], lead_tags, strict=True):
        person = next(row for row in h.get('admin', '/api/catalogues')['people'] if row['id'] == pid)
        h.configure('people', {
            'display_name': person['display_name'], 'tags': [lead_tag['name']],
        }, pid, person['revision'])
    for pid in h.seed['people'][:2]:
        h.command('credentialer', 'eligibility.create', {
            'person_id': pid, 'service_id': service, 'starts_on': '2027-01-01',
        })

    line_id = str(uuid4())
    line = {
        'id': line_id,
        'starts_on': '2027-01-01', 'ends_on': '2027-01-02',
        'where': {'conditions': conditions},
        'numbers': {'min': {'value': 2, 'level': 'mandatory'}},
    }
    proposal = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'team_leads', 'catalogue_version': 2,
        'settings': {'team_lead_requirement': {'selection_order': [
            {'conditions': [{'field': 'tags', 'values': [lead_tags[0]['id']]}]},
            {'conditions': [{'field': 'tags', 'values': [lead_tags[1]['id']]}]},
        ]}},
        'lines': [line],
        'reason': 'Synthetic future setup-tag HF-01 regression',
    })['record']
    h.command('approver', 'policy.activate', {'reason': 'Independent synthetic regression review'},
              proposal['id'], proposal['revision'])

    body = h.get('coordinator', '/api/rules/catalogue?day=2027-01-01')
    shown = next(entry for entry in body['entries'] if entry['id'] == 'team_leads')
    shortfalls = [warning for warning in shown['warnings'] if warning['kind'] == 'pool_shortfall']
    if empty:
        assert shown['reach'][line_id] == 0
        [warning] = shortfalls
        assert (warning['line_id'], warning['required'], warning['eligible_people']) == (line_id, 2, 0)
    else:
        assert shown['reach'][line_id] == 2
        assert shortfalls == []


CLINICS = ('a', 'b', 'c', 'x')


def _clinic_data(*, types=('duty',), eligibilities=(), grants=(), rotations=()):
    data = _data()
    data.update(
        services={sid: {'id': sid, 'department_id': 'dept-1', 'starts_on': '2020-01-01'} for sid in CLINICS},
        types={tid: {'id': tid, 'department_id': 'dept-1', 'starts_on': '2020-01-01', 'definition': {
            'allowed_category_ids': [], 'allow_shared_services': True}} for tid in types},
        eligibilities=list(eligibilities), rotation_type_service_grants=list(grants), rotations=list(rotations),
        programme_memberships=[], grants=[], policies=[], tags={})
    return data


def _permission(pid, clinics, **more):
    return {'id': f'{pid}-{"".join(clinics)}', 'person_id': pid, 'service_id': clinics[0], 'starts_on': '2020-01-01',
            'scope_service_ids': list(clinics) if len(clinics) > 1 else [], **more}


def _rotation(pid, kind='placement', **more):
    return {'id': f'{pid}-{kind}', 'person_id': pid, 'department_id': 'dept-1', 'rotation_type_id': kind,
            'starts_on': '2020-01-01', 'department_available': True, **more}


def _grant(clinic, *types, kind='placement', **more):
    return {'id': f'{kind}-{clinic}', 'department_id': 'dept-1', 'rotation_type_id': kind, 'service_id': clinic,
            'duty_type_ids': list(types), 'duty_mode': 'any', **more}


def _where(clinics=(), types=(), *, op='any'):
    return {'conditions': [
        *([{'field': 'service_ids', 'op': op, 'values': list(clinics)}] if clinics else []),
        *([{'field': 'assignment_type_ids', 'op': 'any', 'values': list(types)}] if types else [])]}


def _pool(data, where, people=('p1', 'p2', 'p3'), a=A, b=B):
    before = copy.deepcopy(data)
    pool = leadership.catalogue_staffing_pool(data, set(people), where, a, b)
    assert data == before  # the caller's snapshot is read, never written
    return pool


SHARED = {'eligibilities': [_permission('p1', 'ab')]}
SHARED_AND_X = {'eligibilities': [_permission('p1', 'ab'), _permission('p1', 'x')]}
SHARED_AND_A = {'eligibilities': [_permission('p1', 'bc'), _permission('p1', 'a')]}
GRANTED = {'grants': [_grant('a', 'duty')], 'rotations': [_rotation('p1')]}


@pytest.mark.parametrize(('clinics', 'types', 'held'), [
    ('a', (), SHARED),
    ('bx', ('duty',), SHARED_AND_X),
    ('ab', ('duty',), SHARED_AND_A),  # the clinic that passes alone sorts before the shared-only one here
    ('a', (), GRANTED),
    ('a', ('duty',), SHARED),
    ('a', ('duty',), GRANTED),
], ids=['shared', 'shared-or-x-typed', 'shared-or-a-typed', 'granted', 'shared-typed', 'granted-typed'])
def test_pool_counts_every_way_a_person_may_work_a_clinic(clinics, types, held):
    data = _clinic_data(**held)
    assert _pool(data, _where(clinics, types)) == {'p1'}
    line = {**_line(), 'where': _where(clinics, types), 'numbers': {'min': {'value': 1, 'level': 'mandatory'}}}
    rule = {'id': 'team_leads', 'catalogue_version': 2, 'settings': {}, 'lines': [line]}

    def warnings(snapshot):
        return rule_catalogue._pool_shortfall_warnings(
            CATALOGUE_BY_ID['team_leads'], rule, [line], {'lead-line': {'p1', 'p2', 'p3'}}, data=snapshot, a=A, b=B)
    assert warnings(data) == []
    [nobody] = warnings(_clinic_data())
    assert (nobody['kind'], nobody['required'], nobody['eligible_people']) == ('pool_shortfall', 1, 0)


def test_pool_refuses_a_person_when_every_duty_in_the_line_refuses_them():
    # A shared permission holds for its exact clinics: never for more of them, nor beside a clinic the line leaves out.
    shared = _clinic_data(**SHARED)
    assert _pool(shared, _where('abc', op='all')) == set()
    assert _pool(shared, {'conditions': [*_where('a')['conditions'], *_where('b', op='none')['conditions']]}) == set()
    # A grant for another duty type does not reach the line's own.
    granted = _clinic_data(types=('duty', 'other'), grants=[_grant('a', 'other')], rotations=[_rotation('p1')])
    assert _pool(granted, _where('a', ('duty',))) == set()
    assert _pool(granted, _where('a')) == {'p1'}
    # Without a duty type on the line, some valid duty type must still accept the person's rank.
    ranked = _clinic_data(eligibilities=[_permission('p1', 'a'), _permission('p3', 'a')])
    ranked['types']['duty']['definition']['allowed_category_ids'] = ['senior']
    assert _pool(ranked, _where('a')) == {'p1'}
    ranked['types']['closed'] = {**ranked['types']['duty'], 'id': 'closed', 'ends_on': '2026-01-01',
                                 'definition': {'allowed_category_ids': []}}
    assert _pool(ranked, _where('a')) == {'p1'}


def _random_case(rng):
    """A small department over three days, with every kind of permission and dates that change inside the days."""
    def dates():
        return rng.choice(({}, {}, {'ends_on': '2027-01-02'}, {'starts_on': '2027-01-02'},
                           {'starts_on': '2027-01-03'}, {'starts_on': '2027-01-02', 'ends_on': '2027-01-03'}))

    def some(values, low=1, high=2):
        return rng.sample(values, rng.randint(low, high))

    def mode():
        return rng.choice(('any', 'any', 'regular', 'overtime'))
    types = ('t1', 't2', 't3')[:rng.randint(1, 3)]
    data = _clinic_data(types=types)
    for typ in data['types'].values():
        typ.update(dates())
        typ['definition'].update(allowed_category_ids=rng.choice(([], [], ['senior'], ['junior'])),
                                 extra_cover=rng.random() < .2, programme_required=rng.random() < .15)
    for service in data['services'].values():
        if rng.random() < .2:
            service.update(dates())
    data['programme_memberships'] = [{'id': f'pm-{pid}', 'person_id': pid, 'department_id': 'dept-1',
                                      'programme_id': 'prog', 'starts_on': '2020-01-01'}
                                     for pid in data['people'] if rng.random() < .5]
    for pid in data['people']:
        data['eligibilities'] += [
            _permission(pid, tuple(some(CLINICS, 1, 3)), duty_mode=mode(), **dates()) for _ in range(rng.randint(0, 2))]
        if rng.random() < .6:
            data['rotations'].append(_rotation(pid, rng.choice(('placement', 'elective')), **{
                **dates(), **rng.choice(({}, {}, {'exclude_service_ids': some(CLINICS, 1, 1)},
                                         {'include_service_ids': some(CLINICS, 2, 3)}))}))
    data['rotation_type_service_grants'] = [
        _grant(rng.choice(CLINICS), *some(types, 0, 1), kind=rng.choice(('placement', 'elective')), duty_mode=mode())
        for _ in range(rng.randint(0, 3))]
    leaves = [(rng.choice(('any', 'any', 'any', 'all', 'none')), frozenset(some(CLINICS)))
              for _ in range(rng.choice((1, 1, 2)))]
    named = tuple(some(types, 1, 1)) if rng.random() < .5 else ()
    return data, leaves, named


def _brute_force(data, leaves, named):
    """Ask `qualified` about every duty type, every set of clinics and every day: no shortcut to share with the pool."""
    holds = {'any': lambda clinics, values: clinics & values, 'all': lambda clinics, values: values <= clinics,
             'none': lambda clinics, values: not clinics & values}
    sets = [clinics for size in range(len(CLINICS) + 1) for clinics in map(frozenset, combinations(CLINICS, size))
            if all(holds[op](clinics, values) for op, values in leaves)]
    found = set()

    def valid(row, today):
        return row.get('starts_on', '') <= today and today < row.get('ends_on', '9999')
    for day in range(3):
        lo = A + timedelta(days=day)
        hi, today = lo + timedelta(days=1), lo.date().isoformat()
        for tid in named or data['types']:
            typ = data['types'][tid]
            for clinics in sets if valid(typ, today) else ():
                if all(valid(data['services'][sid], today) for sid in clinics):
                    shift = {'assignment_type_id': tid, 'service_ids': sorted(clinics), 'location_id': None,
                             'start': lo, 'end': hi}
                    found.update(pid for pid in data['people'] if pid not in found
                                 and qualified(data, pid, shift, typ['definition'], lo, hi))
    return found


def test_pool_equals_the_canonical_check_over_every_duty_in_the_line():
    rng = Random(5955)
    seen = {(typed, admitted): 0 for typed in (True, False) for admitted in (True, False)}
    for number in range(600):
        data, leaves, named = _random_case(rng)
        where = {'conditions': [
            *({'field': 'service_ids', 'op': op, 'values': sorted(values)} for op, values in leaves),
            *_where(types=named)['conditions']]}
        pool, expected = _pool(data, where, b=A + timedelta(days=3)), _brute_force(data, leaves, named)
        assert pool == expected, (number, where, {'dropped': expected - pool, 'admitted': pool - expected}, data)
        for pid in data['people']:
            seen[bool(named), pid in expected] += 1
    assert min(seen.values()) >= 100, seen  # both answers are really asked, with and without a duty type


def test_catalogue_get_warns_only_when_nobody_may_work_the_line(h):
    def clinic(name, code):
        return h.configure('services', {'name': f'Synthetic {name}', 'short_code': code,
                                        'starts_on': '2020-01-01'})['record']['id']
    first, second, alone, granted, empty = (
        clinic(name, code) for name, code in (('shared one', 'SHA'), ('shared two', 'SHB'), ('single', 'SGX'),
                                              ('granted', 'GRG'), ('nobody', 'NOB')))
    duty, other = (h.configure('assignment_types', {'name': f'Synthetic {name}', 'starts_on': '2020-01-01',
                                                    'definition': {'allow_shared_services': True,
                                                                   'shared_duty_reason': 'Synthetic joint clinic'}})[
                                                                       'record']['id'] for name in ('joint', 'other'))
    kind = h.configure('rotation_types', {'name': 'Synthetic placement', 'starts_on': '2020-01-01'})['record']['id']
    programme = h.configure('programmes', {'name': 'Synthetic programme', 'starts_on': '2020-01-01'})['record']['id']
    cohort = h.configure('cohorts', {'name': 'Synthetic cohort', 'programme_id': programme,
                                     'starts_on': '2020-01-01', 'ends_on': '2030-01-01'})['record']['id']
    h.configure('rotation_type_service_grants', {
        'rotation_type_id': kind, 'service_id': granted, 'duty_type_ids': [duty], 'duty_mode': 'any'})
    for pid in h.seed['people'][:2]:
        for clinics in ([first, second], [alone]):
            h.command('credentialer', 'eligibility.create', {
                'person_id': pid, 'service_id': clinics[0], 'starts_on': '2020-01-01',
                'scope_service_ids': clinics if len(clinics) > 1 else []})
        h.configure('programme_memberships', {'person_id': pid, 'programme_id': programme,
                                              'starts_on': '2026-12-01', 'ends_on': '2027-02-01'})
        h.configure('rotations', {'person_id': pid, 'cohort_id': cohort, 'rotation_type_id': kind,
                                  'service_id': alone, 'starts_on': '2026-12-01', 'ends_on': '2027-02-01'})

    staffed = [_where([first]), _where([second, alone], [duty]), _where([granted]),
               _where([first], [duty]), _where([granted], [duty])]
    nobody = [_where([empty]), _where([empty], [duty]), _where([granted], [other])]
    lines = [{'id': str(uuid4()), 'where': where, 'numbers': {'min': {'value': 2, 'level': 'mandatory'}}}
             for where in (*staffed, *nobody)]
    proposal = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'team_leads', 'catalogue_version': 2, 'lines': lines,
        'reason': 'Synthetic P0 HF-01 shared and granted clinics'})['record']
    h.command('approver', 'policy.activate', {'reason': 'Independent synthetic regression review'},
              proposal['id'], proposal['revision'])

    body = h.get('coordinator', '/api/rules/catalogue?day=2027-01-01')
    shown = next(entry for entry in body['entries'] if entry['id'] == 'team_leads')
    assert [shown['reach'][line['id']] for line in lines] == [2] * len(staffed) + [0] * len(nobody)
    assert {warning['line_id']: warning['eligible_people'] for warning in shown['warnings']
            if warning['kind'] == 'pool_shortfall'} == {line['id']: 0 for line in lines[len(staffed):]}
