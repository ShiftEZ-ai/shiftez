"""A supervision continuity rule judges every window since the rotation began, so the snapshot of a later rota holds the
earlier pairings those windows count (#4839). Without such a rule nothing earlier is read. Synthetic data only."""
import copy
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from apps.api import models as m, snapshots
from apps.api.db import transaction
from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.input_manifest import manifest
from packages.domain.validation import evaluate
from tests.governance_support import identity
from tests.scheduler_departments import apply
from tests.test_later_month_submit_currency import input_revision
from tests.test_organisation_isolation import create_sibling_department
from tests.test_supervision_continuity import _continuity_data, _uid

RULE = {'kind': 'supervision_continuity', 'minimum_pairings': 1, 'period_days': 28, 'same_supervisor': True}
OCTOBER, NOVEMBER, DECEMBER = ('2026-10-01', '2026-11-01'), ('2026-11-01', '2026-12-01'), ('2026-12-01', '2027-01-01')


def paired_type(h):
    return h.configure('assignment_types', {'name': 'Synthetic supervised clinic', 'starts_on': '2020-01-01',
        'definition': {'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1,
            'require_pairing': True}}})['record']['id']


def rotation(h, starts_on='2026-10-01', ends_on='2027-01-01'):
    person = h.seed['people'][0]
    programme = h.configure('programmes', {'name': 'Synthetic programme', 'starts_on': '2026-01-01'})['record']['id']
    h.configure('programme_memberships', {'person_id': person, 'programme_id': programme,
        'starts_on': starts_on, 'ends_on': ends_on}, role='coordinator')
    cohort = h.configure('cohorts', {'name': 'Synthetic cohort', 'programme_id': programme,
        'starts_on': '2026-01-01', 'ends_on': '2027-12-31'})['record']['id']
    h.configure('rotations', {'person_id': person, 'cohort_id': cohort, 'service_id': h.seed['services'][0],
        'starts_on': starts_on, 'ends_on': ends_on}, role='coordinator')


def pairing(h, w, typ, day, supervisor):
    times = {'start': f'{day}T08:00:00+02:00', 'end': f'{day}T12:00:00+02:00'}
    return h.shift(w, typ=typ, **times, people=[
        {'person_id': h.seed['people'][0], **times, 'participation': 'trainee', 'supervisor_person_id': supervisor},
        {'person_id': supervisor, **times, 'participation': 'supervisor'}])


def published_months(h, typ, october, november):
    """October and November as published rotas, each with one pairing; returns October's session id."""
    first = pairing(h, h.workspace('October', *OCTOBER), typ, '2026-10-12', october)
    h.publish(first['workspace'])
    h.publish(pairing(h, h.workspace('November', *NOVEMBER), typ, '2026-11-09', november)['workspace'])
    return first['shift_id']


def december(h, typ, supervisor):
    return pairing(h, h.workspace('December', *DECEMBER), typ, '2026-12-14', supervisor)['workspace']


def shortfalls(data):
    return [f for f in evaluate(data)['findings'] if f['code'] == 'SUPERVISION_CONTINUITY']


def history_ids(data):
    return {row['id'] for row in data.get('continuity_history', ())}


@pytest.mark.parametrize('severity', ['mandatory', 'advisory'])
def test_the_third_month_counts_the_first_months_published_pairing(h, severity):
    typ, supervisor = paired_type(h), h.seed['people'][1]
    rotation(h)
    first = published_months(h, typ, supervisor, supervisor)
    h.policy(RULE, {'person_id': h.seed['people'][0]}, severity=severity)

    data = h.snapshot(december(h, typ, supervisor))

    assert shortfalls(data) == []
    assert history_ids(data) == {first}
    # Fair turns, quotas and place limits read `shifts`: the extra session stays out of their reach.
    assert first not in {row['id'] for row in data['shifts']}


def test_a_real_break_in_the_first_month_is_still_reported(h):
    typ, (_, one, two) = paired_type(h), h.seed['people']
    rotation(h)
    published_months(h, typ, two, one)
    h.policy(RULE, {'person_id': h.seed['people'][0]}, severity='advisory')

    [finding] = shortfalls(h.snapshot(december(h, typ, one)))

    assert finding['severity'] == 'warning'
    assert finding['detail']['missing_windows'] == 1
    # The first window names the other supervisor. An empty window would mean that October was not read.
    assert [window['pairings'] for window in finding['detail']['windows']] == [{two: 1}, {one: 1}, {one: 1}]


@pytest.mark.parametrize('case', ['no-rule', 'rule-retired', 'rotation-inside-the-window'])
def test_nothing_earlier_is_read_unless_a_rule_needs_it(h, monkeypatch, case):
    typ, supervisor = paired_type(h), h.seed['people'][1]
    rotation(h, **({'starts_on': '2026-12-01'} if case == 'rotation-inside-the-window' else {}))
    published_months(h, typ, supervisor, supervisor)
    if case != 'no-rule':
        policy = h.policy(RULE, {'person_id': h.seed['people'][0]})
        if case == 'rule-retired':
            with transaction(h.app.state.engine, write=True) as db:
                row = db.get(m.Policy, policy['id'])
                row.status, row.active = 'retired', False
    w = december(h, typ, supervisor)
    reads, read = [], snapshots.external_schedule

    def counted(db, workspace, departments, lo, hi, *args, **kwargs):
        reads.append(lo)
        return read(db, workspace, departments, lo, hi, *args, **kwargs)

    monkeypatch.setattr(snapshots, 'external_schedule', counted)
    data = h.snapshot(w)

    assert 'continuity_history' not in data
    rota = SimpleNamespace(starts_on=date(2026, 12, 1), ends_on=date(2027, 1, 1))
    assert reads == [snapshots.snapshot_window(rota, data['organisation']['timezone'])[0]]


def test_a_supervisors_overlapping_earlier_work_is_read_and_disqualifies_the_pairing(h):
    """The pairing would not have counted in October's own check either."""
    typ, supervisor = paired_type(h), h.seed['people'][1]
    rotation(h)
    paired = pairing(h, h.workspace('October', *OCTOBER), typ, '2026-10-12', supervisor)
    other = h.shift(paired['workspace'], start='2026-10-12T13:00:00+02:00', end='2026-10-12T17:00:00+02:00',
                    people=[supervisor], location=1)
    h.publish(other['workspace'])
    h.publish(pairing(h, h.workspace('November', *NOVEMBER), typ, '2026-11-09', supervisor)['workspace'])
    h.policy(RULE, {'person_id': h.seed['people'][0]})
    w = december(h, typ, supervisor)
    data = h.snapshot(w)
    assert history_ids(data) == {paired['shift_id']}, 'work at another time of the day is not needed'
    assert shortfalls(data) == []

    # No command publishes a double booking. Place an old one directly in this test's own database.
    with transaction(h.app.state.engine, write=True) as db:
        for name in db.scalars(text("SELECT name FROM sqlite_master WHERE type='trigger'"
                                    " AND tbl_name IN ('shifts', 'assignments')")).all():
            db.execute(text(f'DROP TRIGGER "{name}"'))
        for table, key in (('shifts', 'id'), ('assignments', 'shift_id')):
            db.execute(text(f'UPDATE {table} SET start = (SELECT start FROM shifts WHERE id = :paired) WHERE {key} = :other'),
                       {'paired': paired['shift_id'], 'other': other['shift_id']})
    data = h.snapshot(w)

    assert history_ids(data) == {paired['shift_id'], other['shift_id']}
    [finding] = shortfalls(data)
    assert finding['severity'] == 'error'
    assert finding['detail']['windows'][0]['pairings'] == {}


def test_the_earlier_pairings_are_part_of_the_check_fingerprint(h):
    typ, (_, one, two) = paired_type(h), h.seed['people']
    rotation(h)
    published_months(h, typ, one, one)
    h.policy(RULE, {'person_id': h.seed['people'][0]})
    data = h.snapshot(december(h, typ, one))
    before = copy.deepcopy(data['continuity_history'])

    changed = copy.deepcopy(before)
    next(p for p in changed[0]['participants'] if p['supervisor_person_id'])['supervisor_person_id'] = two

    assert manifest(data)['token'] == data['fingerprint']
    assert manifest({**data, 'continuity_history': changed})['token'] != data['fingerprint']
    evaluate(data)
    assert data['continuity_history'] == before, 'a check never changes its snapshot'


def test_the_solver_keeps_the_supervisor_of_the_earlier_months(h):
    supervisor = _uid('sup', 1)
    data, _, _, trainee, _ = _continuity_data(
        h, rotations=[{'rotation_type_id': _uid('rot-type', 'lookback'), 'starts_on': '2027-01-01', 'ends_on': '2027-04-01'}],
        shift_days=['2027-01-10', '2027-02-10', '2027-03-10'], workspace_start='2027-03-01', focus_from='2027-03-01',
        pre_pairs={'2027-01-10': supervisor, '2027-02-10': supervisor})
    january = [s for s in data['shifts'] if s['start'].startswith('2027-01')]
    data['shifts'] = [s for s in data['shifts'] if s not in january]
    without = cp_sat_generate(copy.deepcopy(data), 15, workers=1, deterministic=True)
    assert without['status'] == 'requirements_conflict', 'the mandatory rule needs the January pairing'

    data['continuity_history'] = january
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)

    assert result['status'] == 'candidate_feasible', result
    draft = apply(data, result)
    assert shortfalls(draft) == []
    [march] = [s for s in draft['shifts'] if s['start'].startswith('2027-03')]
    assert next(p for p in march['participants'] if p['person_id'] == trainee)['supervisor_person_id'] == supervisor


def test_the_solver_and_the_check_read_the_same_earlier_work_for_an_editable_pairing(h):
    """Built by hand: a stored snapshot's earlier sessions end before its rota starts. Both readers must still agree."""
    busy, free = _uid('sup', 1), _uid('sup', 2)
    data, _, _, trainee, _ = _continuity_data(
        h, rotations=[{'rotation_type_id': _uid('rot-type', 'conflict'), 'starts_on': '2027-01-01', 'ends_on': '2027-04-01'}],
        shift_days=['2027-01-10', '2027-02-10', '2027-03-10'], workspace_start='2027-03-01', focus_from='2027-03-01',
        pre_pairs={'2027-01-10': busy, '2027-02-10': busy}, same_supervisor=False)
    [january] = [s for s in data['shifts'] if s['start'].startswith('2027-01')]
    [march] = [s for s in data['shifts'] if s['start'].startswith('2027-03')]
    seat = next(p for p in march['participants'] if p['person_id'] == busy)
    conflict = {**copy.deepcopy(march), 'id': _uid('shift', 'conflict'),
                'participants': [{**seat, 'id': _uid('assign', 'conflict')}]}
    data['shifts'] = [s for s in data['shifts'] if s is not january]
    data['continuity_history'] = [january, conflict]
    # Pull the open place towards the busy supervisor, so only the earlier work can turn the solver away.
    data['policies'].append({
        'id': _uid('prefer-busy'), 'name': 'Prefer the busy supervisor', 'revision': 1,
        'department_id': data['workspace']['department_id'], 'status': 'active', 'active': True,
        'starts_on': '2020-01-01', 'ends_on': None,
        'definition': {'severity': 'advisory', 'strength': 'low',
                       'scope': {'conditions': {'conditions': [{'field': 'category_ids', 'values': [h.seed['trainee_category']]}]}},
                       'rule': {'kind': 'allocation_preference', 'priority': 10, 'supervisor_ids': [busy]}}})

    result = cp_sat_generate(data, 15, workers=1, deterministic=True)

    assert result['status'] == 'candidate_feasible', result
    draft = apply(data, result)
    assert shortfalls(draft) == []
    [planned] = [s for s in draft['shifts'] if s['id'] == march['id']]
    row = next(p for p in planned['participants'] if p['person_id'] == trainee)
    assert row['supervisor_person_id'] == free
    row['supervisor_person_id'] = busy
    assert shortfalls(draft), 'the check refuses the pairing that the solver avoided'


@pytest.mark.parametrize('period_days', [1, 28, 366])
def test_the_lookback_is_limited_and_every_judged_window_is_inside_it(period_days):
    from packages.domain.supervision_continuity import HISTORY_DAYS, checked_continuity_spans, history_needs

    first, last = date(2027, 3, 1), date(2027, 4, 1)
    policy = {'id': 'rule', 'status': 'active', 'active': True, 'department_id': 'department', 'starts_on': '2015-01-01',
              'ends_on': None, 'definition': {'severity': 'mandatory', 'scope': {},
                                              'rule': {**RULE, 'period_days': period_days, 'chain_rotations': True}}}
    for days in (31, 90, 365, 731, 732, 3000):
        data = {'workspace': {'starts_on': first.isoformat(), 'ends_on': last.isoformat(), 'department_id': 'department'},
                'policies': [policy], 'memberships': [{'person_id': 'trainee', 'department_id': 'department'}],
                'rotations': [{'person_id': 'trainee', 'rotation_type_id': 'core', 'ends_on': last.isoformat(),
                               'starts_on': (last - timedelta(days=days)).isoformat()}]}
        [(_, _, windows)] = checked_continuity_spans(data, policy, 'trainee', first, last)
        assert windows[-1][1] == last, 'the window that ends in this rota is always judged'
        assert windows[0][0] >= first - timedelta(days=HISTORY_DAYS)
        before = first - timedelta(days=32)
        assert history_needs(data, before) == ({'trainee': windows[0][0]} if windows[0][0] < before else {})
        assert history_needs({**data, 'policies': []}, before) == {}


@pytest.mark.parametrize('rule', [False, True], ids=['no-rule', 'rule'])
def test_a_publication_marks_a_much_later_sibling_check_out_of_date_only_with_a_rule(h, rule):
    sibling = create_sibling_department(h)
    identity(h, 'sibling_coordinator', ['coordinator'], department=sibling['id'])
    if rule:
        h.policy(RULE, {'person_id': h.seed['people'][0]}, severity='advisory')
    w = h.shift(h.workspace('October', *OCTOBER), start='2026-10-12T08:00:00+02:00', end='2026-10-12T12:00:00+02:00')['workspace']
    w = h.lifecycle(w, 'submit')['workspace']
    w = h.lifecycle(w, 'approve', 'approver')['workspace']
    # Beyond the reach of any quota period, but inside the continuity lookback.
    h.command('sibling_coordinator', 'workspace.create', {'name': 'Later sibling rota', 'starts_on': '2028-03-01',
        'ends_on': '2028-04-01'}, hydrate_validation=False)
    revision = input_revision(h)

    h.lifecycle(w, 'publish')

    assert input_revision(h) == revision + int(rule)
