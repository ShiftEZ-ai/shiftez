"""Explicit quota exports append nominal dates without changing historical rows or visibility."""
import copy
import csv
import io
import json

import pytest

from packages.domain.quotas import METRIC_VERSION, project_report, quota_csv
from packages.domain.validation import evaluate
from tests.rota_strategies import uid
from tests.test_freed_days import SATURDAY, away, minimum, world

BASE = ('publication_id publication_sequence metric_version timezone basis complete policy_id policy_revision '
        'policy_name person_id display_name starts_on ends_on metric comparison amount actual difference status '
        'severity overtime assignment_type_ids participation scope exception_id').split()
CALCULATION = 'default_amount reference_days department_days calculated_amount rounding override_amount override_reason'.split()
EXPLICIT = ['proration_' + name for name in (
    'status workload_mode bounds basis weekdays calendar_id configured_amount working_days full_working_days '
    'kept_days counted_days numerator denominator unrounded_amount rounding amount effective_minimum effective_maximum commitments '
    'remaining eligible_dates excluded_dates starts_on ends_on').split()]


def export(report):
    text = quota_csv(report, 'synthetic-publication', 1)
    header, *rows = csv.reader(io.StringIO(text.lstrip('\ufeff')))
    assert all(len(row) == len(header) for row in rows)
    return header, [dict(zip(header, row, strict=True)) for row in rows]


def report(*rows):
    return {'metric_version': METRIC_VERSION, 'timezone': 'UTC', 'basis': 'Synthetic', 'complete': True,
            'rows': list(rows), 'source_publications': [{'workspace_id': 'unrelated-workspace'}]}


def test_legacy_dates_alone_never_enable_explicit_columns():
    legacy = {'starts_on': '2026-10-01', 'ends_on': '2026-10-26',
              'proration': {'starts_on': '2026-09-28', 'ends_on': '2026-10-26', 'basis': 'eligible_duty_days'}}
    for data in (report(), report(legacy), report({}, legacy)):
        assert export(data)[0] == BASE + CALCULATION


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('missing', [(), ('starts_on',), ('ends_on',), ('starts_on', 'ends_on')])
def test_mixed_export_preserves_each_available_nominal_boundary_and_effective_dates(reverse, missing):
    effective = {'starts_on': '2026-10-01', 'ends_on': '2026-10-25'}
    nominal = {'starts_on': '2026-09-28', 'ends_on': '2026-10-26'}
    calculation = {'status': 'prorated', 'basis': 'rotation_weekdays',
                   **{key: value for key, value in nominal.items() if key not in missing}}
    rows = [{'policy_id': 'explicit', 'proration': calculation, **effective},
            {'policy_id': 'legacy', 'proration': nominal, 'count_bucket': 'one', **effective},
            {'policy_id': 'plain', **effective}]
    data = report(*(reversed(rows) if reverse else rows))
    frozen = copy.deepcopy(data)
    header, saved = export(data)
    assert header == BASE + ['count_bucket'] + CALCULATION + EXPLICIT
    assert [r['policy_id'] for r in saved] == [r['policy_id'] for r in data['rows']]
    for row in saved:
        for key, value in effective.items():
            assert row[key] == value
            assert row['proration_' + key] == (calculation.get(key, '') if row['policy_id'] == 'explicit' else '')
        if row['policy_id'] != 'explicit':
            assert all(row[key] == '' for key in EXPLICIT)
    assert data == frozen


def test_only_a_line_whose_days_another_took_over_names_the_days_it_kept():
    def alone(name, **settings):
        policy = minimum(3, (SATURDAY, None), only=(7, 14), **settings)
        policy['id'], policy['definition']['rule']['lines'] = uid(name), policy['definition']['rule']['lines'][:1]
        return policy

    shared = minimum(10, (SATURDAY, None), only=(7, 14), proration_bounds='minimum')
    leave, plain = alone('leave-only', proration_bounds='minimum'), alone('no-calculation')
    # Away on Monday: a working day, but none of the three days these lines count.
    checked = evaluate({**away(world([SATURDAY]), [7]), 'policies': [shared, leave, plain]})
    header, rows = export(checked['quota_report'])
    assert header[-len(EXPLICIT):] == EXPLICIT
    kept = {(row['policy_id'], row['proration_status'], row['proration_kept_days'], row['proration_counted_days']) for row in rows}
    assert kept == {(shared['id'], 'prorated', '2', '3'), (leave['id'], 'prorated', '', ''), (plain['id'], '', '', '')}


def test_project_before_selecting_columns_or_exporting_any_personal_dates():
    other = {'person_id': 'other', 'display_name': 'Unrelated person',
             'proration': {'status': 'full', 'starts_on': '2026-09-28', 'ends_on': '2026-10-26'}}
    own = {'person_id': 'self', 'scope': {'person_ids': ['other']},
           'target_calculation': {'override_reason': 'Private adjustment'}}
    source = report(other, own)
    frozen = copy.deepcopy(source)
    personal = project_report(source, 'self')
    assert 'source_publications' not in personal
    header, [row] = export(personal)
    assert header == BASE + CALCULATION
    assert row['person_id'] == 'self' and row['scope'] == row['override_reason'] == ''
    assert not {'2026-09-28', '2026-10-26', 'Unrelated person', 'Private adjustment'} & set(row.values())
    header, [row] = export(project_report(source, 'other'))
    assert header == BASE + CALCULATION + EXPLICIT
    assert (row['proration_starts_on'], row['proration_ends_on']) == ('2026-09-28', '2026-10-26')
    assert source == frozen


@pytest.mark.parametrize('mixed', [False, True])
@pytest.mark.parametrize('field', ['usual_assignee_ids', 'person_ids'])
def test_personal_counting_buckets_hide_people_but_keep_clinics(field, mixed):
    person = {'field': field, 'op': 'any', 'values': ['other-person'], 'count': 'each'}
    clinic = {'field': 'service_ids', 'op': 'any', 'values': ['clinic'], 'count': 'each'}
    conditions = [{'match': 'all', 'conditions': [person]}]
    bucket = [['0.0:' + field, 'other-person']]
    if mixed:
        conditions.append(clinic)
        bucket.append(['1:service_ids', 'clinic'])
    source = report({'person_id': 'self', 'scope': {'conditions': {'match': 'all', 'conditions': conditions}},
                     'count_bucket': bucket})
    frozen = copy.deepcopy(source)
    personal = project_report(source, 'self')
    assert 'other-person' not in json.dumps(personal)
    header, [row] = export(personal)
    assert 'other-person' not in quota_csv(personal, 'synthetic', 1)
    assert ('count_bucket' in header) is mixed
    if mixed:
        assert personal['rows'][0]['count_bucket'] == bucket[1:]
        assert 'clinic' in row['count_bucket']
    operator = project_report(source)
    assert operator == source == frozen
    assert 'other-person' in export(operator)[1][0]['count_bucket']


def test_personal_clinic_and_group_buckets_survive_projection():
    bucket = ((':group', '0'), ('0:service_ids', 'clinic'))
    scope = {'person_id': 'self', 'conditions': {'match': 'any', 'count': 'each', 'conditions': [
        {'field': 'service_ids', 'op': 'any', 'values': ['clinic'], 'count': 'each'}]}}
    source = report({'person_id': 'self', 'scope': scope, 'count_bucket': bucket})
    personal = project_report(source, 'self')
    assert personal['rows'] == source['rows']
    assert export(personal) == export(source)
