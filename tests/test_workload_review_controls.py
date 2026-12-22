"""Review controls for workload proration: long session windows in person workload, shortage equality and rotation days."""
import copy

from packages.contracts.schemas import FINDING_MESSAGES, OperatingCalendarInput
from packages.domain.cp_sat import generate
from packages.domain.finding_causes import quota_shortfalls
from packages.domain.rota_summary import fix_list, fix_list_context
from packages.domain.validation import evaluate
from .test_finding_causes import cause_data, cause_snapshot, type_definition, uid  # noqa: F401 - pytest fixtures
from .test_quota_working_day_proration import add_quota, checked_row, working_data  # noqa: F401 - pytest fixture

# Columns that a person workload row shares with the issued publication report.
WORKLOAD_COLUMNS = ('starts_on', 'ends_on', 'actual', 'amount', 'comparison', 'metric', 'status', 'proration', 'display')


def _clinic(data, name, weekdays=None, *, active=True):
    department = data['workspace']['department_id']
    calendar_id = None
    if weekdays is not None:
        calendar_id = uid(name + '-calendar')
        body = OperatingCalendarInput.model_validate({'name': name + ' calendar', 'starts_on': '2020-01-01',
            'definition': {'timezone': 'Etc/GMT-2', 'week': [
                {'weekday': day, 'windows': [{'start_time': '00:00', 'end_time': '24:00'}]} for day in weekdays]}}
        ).model_dump(mode='json')
        data['operating_calendars'][calendar_id] = {**body, 'id': calendar_id, 'department_id': department,
                                                    'revision': 1, 'active': active}
    base = data['services'][data['shifts'][0]['service_ids'][0]]
    clinic = {**copy.deepcopy(base), 'id': uid(name), 'name': name, 'calendar_id': calendar_id}
    data['services'][clinic['id']] = clinic
    return clinic['id']


def _rotation(data, pid, clinic, first, last):
    data['rotations'].append({'id': uid(f'rotation-{clinic}-{first}'), 'person_id': pid,
        'department_id': data['workspace']['department_id'], 'cohort_id': uid('cohort'),
        'rotation_type_id': uid('rotation-type'), 'service_id': clinic, 'starts_on': first, 'ends_on': last})


def test_person_workload_reads_a_long_session_window_like_the_issued_report(h):
    person = h.seed['people'][0]
    # The window reaches beyond the workload read's own +-32-day padded range on both sides (May to January).
    quota = h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'target', 'amount': 24,
        'starts_on': '2026-05-01', 'ends_on': '2027-01-01', 'proration_basis': 'countable_session_days'},
        {'person_id': person}, severity='advisory')
    published = {}
    # Publish the later rota first so the October report already sees both published session days.
    for first, last, day in (('2026-11-01', '2026-12-01', '2026-11-03'), ('2026-10-01', '2026-11-01', '2026-10-06')):
        rota = h.workspace('Published long workload window', first, last)
        rota = h.shift(rota, f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00', people=[person])['workspace']
        published[first] = h.publish(rota)['publication_id']

    workload = h.get('coordinator', f'/api/people/{person}/workload?on=2026-10-06')
    periods = {period['key']: period for period in workload['periods']}
    assert all(period['complete'] for period in workload['periods']), workload['periods']

    issued = h.get('coordinator', f"/api/reports/{published['2026-10-01']}")['quotas']
    assert issued['complete'] is True
    [reference] = [row for row in issued['rows'] if row['policy_id'] == quota['id']]
    assert (reference['amount'], reference['actual'], reference['status']) == (3, 1, 'below_target')
    assert reference['proration'] == {
        'configured_amount': 24.0, 'amount': 3, 'working_days': 1, 'full_working_days': 2,
        'starts_on': '2026-05-01', 'ends_on': '2027-01-01', 'calendar_id': None, 'rounding': 'up',
        'basis': 'countable_session_days', 'planned_days': 61, 'window_days': 245,
    }
    assert reference['display'] == '1 of 3 (prorated: 1 of 2 matching session days, 61 of 245 planned days)'

    for key in ('this_rota', 'this_month'):
        [row] = [r for r in periods[key]['quotas'] if r['policy_id'] == quota['id']]
        assert {col: row[col] for col in WORKLOAD_COLUMNS} == {col: reference[col] for col in WORKLOAD_COLUMNS}
    for key in ('this_week', 'rolling_12_weeks'):
        assert any(r['policy_id'] == quota['id'] for r in periods[key]['quotas'])


def test_structural_shortfall_stays_silent_at_equality_and_reports_wording_when_short(working_data):
    data, pid = working_data
    type_definition(data, requirements=[])
    first = data['shifts'][0]
    second = {**copy.deepcopy(first), 'id': uid('second-shortfall-duty'),
              'start': '2026-09-29T08:00:00+02:00', 'end': '2026-09-29T12:00:00+02:00'}
    data['shifts'].append(second)
    data['focus_ids'].append(second['id'])

    # Equality: 2 possible duties meet a mandatory minimum of 2 -> shortage stays silent.
    add_quota(data, pid, amount=2, proration_basis='countable_session_days')
    equal_progress = []
    equal_result = generate(data, 5, workers=1, feasibility_only=True, progress=equal_progress.append)
    assert equal_result['status'] == 'candidate_feasible', equal_result
    assert not any(item['code'] == 'QUOTA_STRUCTURAL_SHORTFALL' for item in equal_result.get('diagnostics', ()))
    assert not any(item['code'] == 'QUOTA_STRUCTURAL_SHORTFALL'
                   for update in equal_progress for item in update.get('precheck_issues', ()))
    assert quota_shortfalls(data) == []

    # Strict shortfall: 2 possible duties < mandatory minimum of 3 -> shortage reports exact wording.
    short = copy.deepcopy(data)
    quota = add_quota(short, pid, amount=3, proration_basis='countable_session_days')
    short_progress = []
    short_result = generate(short, 5, workers=1, feasibility_only=True, progress=short_progress.append)
    assert short_result['status'] == 'requirements_conflict', short_result
    [shortfall] = [item for item in short_result['diagnostics'] if item['code'] == 'QUOTA_STRUCTURAL_SHORTFALL']
    assert (shortfall['rule_id'], shortfall['person_id']) == (quota['id'], pid)
    assert (shortfall['required'], shortfall['available_upper_bound'], shortfall['proven'], shortfall['proof_kind']) == (
        3.0, 2.0, True, 'necessary_condition')
    assert shortfall['message'] == f"{quota['name']} needs 3; known assignments can supply at most 2."
    assert FINDING_MESSAGES['QUOTA_STRUCTURAL_SHORTFALL'] == 'Workload minimum exceeds available work'
    assert any(update['stage'] == 'preparing' and any(
        item['code'] == 'QUOTA_STRUCTURAL_SHORTFALL' and (quota['id'], pid) in [
            (sample.get('rule_id'), sample.get('person_id')) for sample in item['samples']]
        for item in update['precheck_issues'])
        for update in short_progress if update.get('precheck_issues')), short_progress
    [precheck] = quota_shortfalls(short)
    assert (precheck['code'], precheck['required'], precheck['possible']) == ('PERSON_MINIMUM_SHORTFALL', 3, 2)


def test_rotation_basis_mid_block_change_prorates_by_each_clinics_open_days_and_wording(working_data):
    data, pid = working_data
    # Week is Sun 2026-09-27 .. Sun 2026-10-04 (5 department working days: Sun..Thu).
    # Clinic A open Sun..Thu for Sun 27, Mon 28, Tue 29 (3 days); Clinic B open Wed only for Wed 30, Thu 1 (1 day).
    clinic_a = _clinic(data, 'rotation-clinic-a', (6, 0, 1, 2, 3))
    clinic_b = _clinic(data, 'rotation-clinic-b', (2,))
    _rotation(data, pid, clinic_a, '2026-09-01', '2026-09-30')
    _rotation(data, pid, clinic_b, '2026-09-30', '2026-11-01')
    add_quota(data, pid, proration_basis='rotation_weekdays')

    before = copy.deepcopy(data)
    checked, row = checked_row(data)
    assert data == before
    assert row['amount'] == 5
    assert row['proration'] == {
        'configured_amount': 6.0, 'amount': 5, 'working_days': 4, 'full_working_days': 5,
        'starts_on': '2026-09-27', 'ends_on': '2026-10-04',
        'calendar_id': data['department']['operating_calendar_id'],
        'rounding': 'up', 'basis': 'rotation_weekdays',
    }
    assert row['display'] == '0 of 5 (prorated: 4 of 5 days)'
    assert 'rotation weekdays' in checked['quota_report']['basis']
    causes = fix_list(checked, {'places_filled': 0, 'places_needed': 1, 'places_open': 1},
                      context=fix_list_context(data))['causes']
    quota_evidence = [item['explanation'] for cause in causes for item in cause['evidence'] if item.get('explanation')]
    assert any('6 × 4 rotation days / 5 department days, rounded up to 5.' in text for text in quota_evidence), quota_evidence


def test_rotation_basis_clinic_without_calendar_falls_back_to_department_days(working_data):
    data, pid = working_data
    clinic = _clinic(data, 'rotation-clinic-no-calendar')
    _rotation(data, pid, clinic, '2026-09-01', '2026-11-01')
    add_quota(data, pid, proration_basis='rotation_weekdays')

    _, full_row = checked_row(data)
    assert full_row['amount'] == 6 and 'proration' not in full_row
    assert full_row['display'] == '0 of 6'

    # With 1 day of approved leave on a department working day, fallback counts 4 of 5 department days.
    with_leave = copy.deepcopy(data)
    with_leave['availability'] = [{'id': uid('no-calendar-leave'), 'person_id': pid, 'kind': 'approved_leave',
        'start': '2026-09-28T00:00:00+02:00', 'end': '2026-09-29T00:00:00+02:00'}]
    _, partial_row = checked_row(with_leave)
    assert (partial_row['amount'], partial_row['proration']['working_days'],
            partial_row['proration']['full_working_days'], partial_row['proration']['basis']) == (
        5, 4, 5, 'rotation_weekdays')


def test_rotation_basis_inactive_clinic_calendar_fails_closed(working_data):
    data, pid = working_data
    clinic = _clinic(data, 'rotation-clinic-inactive-calendar', (6, 0, 1, 2, 3), active=False)
    _rotation(data, pid, clinic, '2026-09-01', '2026-11-01')
    quota = add_quota(data, pid, proration_basis='rotation_weekdays')

    checked = evaluate(data)
    assert checked['valid'] is False
    assert checked['quota_report']['complete'] is False
    assert checked['quota_report']['rows'] == []
    [finding] = [f for f in checked['findings'] if f['code'] == 'QUOTA_PRORATION_UNRESOLVED']
    assert (finding['rule_id'], finding['person_id']) == (quota['id'], pid)
    assert finding['message'] == 'A rotation clinic needs an active operating calendar in this department'
    assert finding['detail']['proration_basis'] == 'rotation_weekdays'


def test_rotation_basis_leave_inside_rotation_reduces_only_open_rotation_days(working_data):
    data, pid = working_data
    # Clinic open Sun (6), Mon (0), Wed (2) -> 3 open days; Tue (1) is closed.
    clinic = _clinic(data, 'rotation-clinic-leave', (6, 0, 2))
    _rotation(data, pid, clinic, '2026-09-01', '2026-11-01')
    add_quota(data, pid, proration_basis='rotation_weekdays')

    _, baseline = checked_row(data)
    assert (baseline['amount'], baseline['proration']['working_days'], baseline['proration']['full_working_days']) == (4, 3, 5)

    # Leave on Mon 2026-09-28 (open) and Tue 2026-09-29 (closed) removes only Mon -> 2 of 5 days -> ceil(6 * 2/5) = 3.
    data['availability'] = [{'id': uid('rotation-leave'), 'person_id': pid, 'kind': 'approved_leave',
        'start': '2026-09-28T00:00:00+02:00', 'end': '2026-09-30T00:00:00+02:00'}]
    checked, row = checked_row(data)
    assert (row['amount'], row['proration']['working_days'], row['proration']['full_working_days'],
            row['proration']['basis']) == (3, 2, 5, 'rotation_weekdays')
    assert row['display'] == '0 of 3 (prorated: 2 of 5 days)'
    finding = next(f for f in checked['findings'] if f['code'] == 'QUOTA_BELOW_MINIMUM')
    assert finding['detail']['display'] == row['display']
    assert finding['detail']['proration'] == row['proration']
