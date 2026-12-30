from packages.domain.fairness import contribution
from packages.contracts.schemas import PolicyDefinition
from packages.domain.conditions import active_rules, conditions_match, scope_tree
from packages.domain.reports import workload
from packages.domain.recurrence import fixed_schedule_people
from packages.domain.rule_map import rule_map
from packages.domain.rule_lines import source_lines
from packages.domain.session_units import (participant_session_units,
                                           participant_session_units_exact)
from datetime import datetime
from tests.rota_strategies import snapshot, uid
import uuid


def _shift():
    return {
        'id': 'synthetic-proportional', 'start': '2026-10-05T08:00:00+00:00',
        'end': '2026-10-05T12:00:00+00:00',
        'type_snapshot': {'name': 'Synthetic virtual clinic',
                          'definition': {'session_units': 2, 'session_unit_basis': 'proportional'}},
        'participants': [], 'service_ids': [], 'location_id': None,
    }


def _participant(segments):
    return {'id': '00000000-0000-4000-8000-000000000001', 'person_id': '00000000-0000-4000-8000-000000000002',
            'start': '2026-10-05T08:00:00+00:00', 'end': '2026-10-05T12:00:00+00:00',
            'segments': segments, 'participation': 'staff', 'overtime': False}


def test_proportional_session_units_are_one_canonical_value_for_full_and_partial_presence():
    shift = _shift()
    full = _participant([])
    partial = _participant([{'start': '2026-10-05T08:00:00+00:00', 'end': '2026-10-05T09:00:00+00:00'},
                            {'start': '2026-10-05T11:00:00+00:00', 'end': '2026-10-05T12:00:00+00:00'}])
    assert participant_session_units(shift, full) == 2
    assert participant_session_units(shift, partial) == 1
    assert contribution('session_units', shift, partial) == 1

    snapshot = {
        'metric_version': 'scheduled-v2', 'timezone': 'UTC', 'week_start': 0,
        'input_revision': 1, 'availability_revision': 1,
        'workspace': {'starts_on': '2026-10-05', 'ends_on': '2026-10-12', 'status': 'draft'},
        'people': {'00000000-0000-4000-8000-000000000002': {'display_name': 'Synthetic Person'}},
        'shifts': [{**shift, 'participants': [full, partial]}],
    }
    rows = {r['person_id']: r['session_units'] for r in workload(snapshot)['rows']}
    assert rows == {'00000000-0000-4000-8000-000000000002': 3}


def test_proportional_session_units_keep_exact_microsecond_precision():
    shift = _shift()
    shift['end'] = '2026-10-05T11:00:00+00:00'
    participant = _participant([])
    participant['end'] = '2026-10-05T09:00:00+00:00'
    exact = participant_session_units_exact(shift, participant)
    assert exact.numerator == 2 and exact.denominator == 3
    assert participant_session_units(shift, participant) == 2 / 3


def test_exclude_fixed_schedule_only_survives_on_active_block_quota_source_lines():
    policy = {'id': 'synthetic-source', 'starts_on': '2026-10-01',
              'ends_on': '2026-11-01',
              'definition': {'rule': {
        'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2,
        'settings': {'block_quota': {'exclude_fixed_schedule': True}},
        'lines': [{'id': 'hours-line', 'numbers': {'max': {'value': 8}},
                   'settings': {'max_hours': {'window': 'week'}}},
                  {'id': 'quota-line', 'numbers': {'max': {'value': 16}},
                   'settings': {'block_quota': {
                       'metric': 'scheduled_hours',
                       'window_alignment': 'calendar_week'}}}]}}}
    sources = source_lines(policy)
    assert sources['synthetic-source:hours-line']['exclude_fixed_schedule'] is False
    assert sources['synthetic-source:quota-line']['exclude_fixed_schedule'] is True


def test_rule_map_places_fixed_people_on_broader_line_only():
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-15', 'people': 2,
                     'duties': [(0, 'day')], 'cover': {'day': [0, None]},
                     'rules': [], 'leave': [], 'placed': [[0, 0], [0, 1]]})
    fixed, other = data['people']
    data['shifts'][0]['series_snapshot'] = {
        'definition': {'usual_assignees_fixed': True, 'default_person_ids': [fixed]}}
    who = {'conditions': [{'field': 'person_ids', 'values': [fixed, other]}]}
    block = {'exclude_fixed_schedule': True, 'metric': 'scheduled_hours',
             'window_alignment': 'calendar_week', 'starts_on': '2027-06-15',
             'ends_on': '2027-06-22'}
    def line(name, scope=None, settings=None):
        return {'id': uid(name),
                'numbers': {'max': {'value': 16, 'level': 'mandatory'}},
                **({'who': scope} if scope else {}),
                **({'settings': settings} if settings else {})}
    data['policies'] = [{
        'id': uid('weekly-workload'), 'name': 'Synthetic weekly workload',
        'kind': 'catalogue', 'department_id': data['workspace']['department_id'],
        'status': 'active', 'active': True, 'revision': 1,
        'starts_on': '2020-01-01', 'ends_on': None,
        'definition': PolicyDefinition.model_validate({'rule': {
            'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2,
                'settings': {},
                'lines': [line('broad', settings={'block_quota': {
                              'metric': 'scheduled_hours',
                              'window_alignment': 'calendar_week',
                              'starts_on': '2027-06-15', 'ends_on': '2027-06-22'}}),
                          line('narrow', who, {'block_quota': block})]
        }}).model_dump(mode='json')
    }]
    mapped = rule_map(data)
    rule = next(item for item in mapped['rules']
                if item['id'] == uid('weekly-workload'))
    line_people = rule['line_people']
    assert {span[2] for span in line_people[fixed]} == {0}
    assert {span[2] for span in line_people[other]} == {1}
    marker = next(item for item in mapped['markers'] if item['kind'] == 'narrower_line')
    assert marker['people'] == [other]


def test_rule_map_excludes_fixed_people_from_standalone_block_quota():
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-15', 'people': 2,
                     'duties': [(0, 'day')], 'cover': {'day': [0, None]},
                     'rules': [], 'leave': [], 'placed': [[0, 0], [0, 1]]})
    fixed, other = data['people']
    data['shifts'][0]['series_snapshot'] = {
        'definition': {'usual_assignees_fixed': True, 'default_person_ids': [fixed]}}
    data['policies'] = [{
        'id': uid('standalone-block-quota'), 'name': 'Synthetic standalone quota',
        'kind': 'block_quota', 'department_id': data['workspace']['department_id'],
        'status': 'active', 'active': True, 'revision': 1,
        'starts_on': '2027-06-15', 'ends_on': '2027-06-22',
        'definition': PolicyDefinition.model_validate({
            'scope': {'person_ids': [fixed, other]},
            'rule': {'kind': 'block_quota', 'starts_on': '2027-06-15',
                     'ends_on': '2027-06-22',
                     'metric': 'scheduled_hours', 'comparison': 'maximum', 'amount': 16,
                     'window_alignment': 'calendar_week',
                     'exclude_fixed_schedule': True}
        }).model_dump(mode='json')
    }]
    mapped = rule_map(data)
    assert set(mapped['rules'][0]['people']) == {other}


def test_fixed_session_units_ignore_presence_segments():
    shift = _shift()
    shift['type_snapshot']['definition'] = {'session_units': 2, 'session_unit_basis': 'fixed'}
    partial = _participant([{'start': '2026-10-05T08:00:00+00:00', 'end': '2026-10-05T09:00:00+00:00'},
                            {'start': '2026-10-05T11:00:00+00:00', 'end': '2026-10-05T12:00:00+00:00'}])
    assert participant_session_units(shift, partial) == 2


def test_excluded_narrow_weekly_line_keeps_broader_limit_for_fixed_staff():
    person_id = '00000000-0000-4000-8000-000000000001'
    def line(who=None, excluded=False):
        settings = {'starts_on': '2026-10-04', 'ends_on': '2026-11-01',
                    'window_alignment': 'calendar_week', 'metric': 'scheduled_hours'}
        if excluded:
            settings['exclude_fixed_schedule'] = True
        return {'id': str(uuid.uuid4()), 'numbers': {'max': {'value': 8, 'level': 'mandatory'}},
                **({'who': who} if who else {}), 'settings': {'block_quota': settings}}
    narrow_who = {'conditions': [{'field': 'person_ids', 'values': [person_id]}]}
    policy = {'id': str(uuid.uuid4()), 'name': 'Synthetic weekly limit', 'kind': 'catalogue',
              'status': 'active', 'active': True, 'department_id': 'synthetic-department',
              'revision': 1, 'starts_on': '2026-01-01',
              'definition': {'rule': {'kind': 'catalogue', 'catalogue_version': 2,
                                      'id': 'workload_limit', 'settings': {},
                                      'lines': [line(), line(narrow_who, True)]}}}
    policies = active_rules([policy])
    shift = {'id': 'synthetic-fixed-shift', 'start': '2026-10-05T08:00:00+00:00',
             'end': '2026-10-05T12:00:00+00:00',
             'series_snapshot': {'definition': {'usual_assignees_fixed': True,
                                                'default_person_ids': [person_id]}}}
    data = {'organisation': {'timezone': 'UTC'}, 'people': {person_id: {}},
            'policies': policies, 'shifts': [shift]}
    assert fixed_schedule_people(data) == {person_id}
    assert conditions_match(data, scope_tree(policies[0]['definition']['scope']), person_id, shift,
                            datetime.fromisoformat('2026-10-05T00:00:00+00:00'),
                            datetime.fromisoformat('2026-10-06T00:00:00+00:00'))
