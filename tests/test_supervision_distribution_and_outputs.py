"""Tests for advisory spread_evenly CP-SAT compilation, supervisor-distribution tie-breaker,
score_normalization parity, and per-session supervision output across all surfaces (Area 3).

Synthetic data only.
"""
import copy
import csv
import io
from collections import Counter
from uuid import NAMESPACE_URL, uuid5

import pytest

from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.reports import assignments_csv, schedule_print
from packages.domain.rota_summary import rota_summary
from packages.domain.schedule_export import presence_rows, schedule_csv
from packages.domain.score import schedule_score
from packages.domain.score_normalization import rule_opportunities
from packages.domain.supervision_teams import session_supervision_summary
from packages.domain.validation import evaluate
from packages.contracts.schemas import SupervisionSpreadBlocker
from tests.scheduler_departments import apply


def _uid(*parts):
    return str(uuid5(NAMESPACE_URL, 'supervision-dist-outputs:' + ':'.join(map(str, parts))))


def _multi_session_supervision_data(h, *, n_supervisors=3, n_trainees=4, sessions=1,
                                    trainees_per_supervisor=4, fixed_supervisors=True):
    sup_cat = h.seed['category']
    trn_cat = h.seed['trainee_category']
    sup_cap = h.seed['supervisor_capability']
    total = n_supervisors + n_trainees
    typ = h.configure('assignment_types', {
        'name': 'Synthetic spread clinic ' + _uid(n_supervisors, n_trainees, sessions)[:8],
        'starts_on': '2020-01-01',
        'definition': {
            'requirements': [{'minimum': total, 'maximum': total}],
            'supervision': {
                'trainee_category_ids': [trn_cat],
                'capability_id': sup_cap,
                'trainees_per_supervisor': trainees_per_supervisor,
                'require_pairing': True,
            },
        },
    })['record']
    w = h.workspace(start='2026-10-04', end='2026-10-18')
    w = h.shift(w, typ=typ['id'], start='2026-10-04T08:00:00+02:00',
                end='2026-10-04T12:00:00+02:00', people=[])['workspace']
    data = h.snapshot(w)
    template = copy.deepcopy(data['shifts'][0])
    source = h.seed['people'][0]
    source_person = data['people'][source]
    base = {key: [r for r in data[key] if r['person_id'] == source]
            for key in ('memberships', 'eligibilities', 'grants')}
    data.pop('_person_rows', None)
    data.update(people={}, memberships=[], eligibilities=[], grants=[], availability=[], rotations=[], policies=[])

    supervisors, trainees = [], []
    for i in range(n_supervisors):
        pid = _uid('sup', i)
        supervisors.append(pid)
        data['people'][pid] = {**source_person, 'id': pid, 'display_name': f'Supervisor {i + 1}'}
        for key, rows in base.items():
            for j, row in enumerate(rows):
                entry = {**row, 'id': _uid(key, pid, j), 'person_id': pid}
                if key == 'memberships':
                    entry['category_id'] = sup_cat
                data[key].append(entry)
    for i in range(n_trainees):
        pid = _uid('trn', i)
        trainees.append(pid)
        data['people'][pid] = {**source_person, 'id': pid, 'display_name': f'Trainee {i + 1}'}
        for key, rows in base.items():
            if key == 'grants':
                continue
            for j, row in enumerate(rows):
                entry = {**row, 'id': _uid(key, pid, j), 'person_id': pid}
                if key == 'memberships':
                    entry['category_id'] = trn_cat
                data[key].append(entry)

    data['shifts'] = []
    for idx in range(sessions):
        day = 4 + idx
        start, end = f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00'
        participants = [
            {'id': _uid('assign', idx, pid), 'person_id': pid, 'start': start, 'end': end,
             'participation': 'supervisor', 'overtime': False, 'fixed': fixed_supervisors}
            for pid in supervisors
        ]
        data['shifts'].append({**copy.deepcopy(template), 'id': _uid('shift', idx),
                               'start': start, 'end': end, 'participants': participants})
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    for ident, loc in data['locations'].items():
        loc['capacity'] = total + 2
        data['place_capacity']['limits'][ident] = total + 2
    data['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0}
    return data, supervisors, trainees, trn_cat


def test_advisory_session_spread_evenly_compiles_scores_and_levels_cp_sat(h):
    data, supervisors, trainees, trn_cat = _multi_session_supervision_data(
        h, n_supervisors=3, n_trainees=5, sessions=1, trainees_per_supervisor=5,
    )
    spread_policy = {
        'id': _uid('advisory-session-spread'),
        'name': 'Advisory session spread',
        'revision': 1,
        'department_id': data['workspace']['department_id'],
        'status': 'active',
        'active': True,
        'starts_on': '2020-01-01',
        'ends_on': None,
        'definition': {
            'severity': 'advisory',
            'strength': 'high',
            'scope': {'conditions': {'conditions': [{'field': 'category_ids', 'values': [trn_cat]}]}},
            'rule': {'kind': 'spread_evenly', 'holder': 'supervisors', 'within': 'session',
                     'mode': 'levelled', 'maximum_gap': 1},
        },
    }
    # Add an opposing low-strength supervisor preference piling onto supervisors[0]
    # so the advisory spread_evenly (high strength) must actively overcome it!
    prefer_first = {
        'id': _uid('prefer-first-sup'),
        'name': 'Prefer first supervisor',
        'revision': 1,
        'department_id': data['workspace']['department_id'],
        'status': 'active',
        'active': True,
        'starts_on': '2020-01-01',
        'ends_on': None,
        'definition': {
            'severity': 'advisory',
            'strength': 'low',
            'scope': {'conditions': {'conditions': [{'field': 'category_ids', 'values': [trn_cat]}]}},
            'rule': {'kind': 'allocation_preference', 'priority': 10, 'supervisor_ids': [supervisors[0]]},
        },
    }
    data['policies'] = [spread_policy, prefer_first]
    # Disable the tie-breaker to prove advisory spread_evenly itself drives the levelling.
    data['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0, 'supervision_spread_tiebreak': False}

    # Verify rule_opportunities counts spread_evenly per session (1 session), NOT per person (8 people).
    opps = rule_opportunities(data)
    spread_opps = [k for k, p in opps.items() if p['id'] == spread_policy['id']]
    assert len(spread_opps) == 1
    assert spread_opps[0][1] == data['shifts'][0]['id']

    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    draft = apply(data, result)
    check = evaluate(draft)
    assert check['valid']
    assert not any(f['code'] == 'SUPERVISION_LEVEL' for f in check['findings'])
    loads = Counter(p['supervisor_person_id'] for p in draft['shifts'][0]['participants'] if p['person_id'] in trainees)
    assert sorted(loads.get(s, 0) for s in supervisors) == [1, 2, 2]
    # Compiled rules component must match canonical schedule_score!
    scored = schedule_score(draft, check, data['generation_options'])
    assert result['compiled_component_values']['rules'] == pytest.approx(scored['components']['rules']['value'], abs=1e-4)


def test_advisory_weekly_spread_evenly_compiles_and_levels_across_week(h):
    # 3 sessions in one calendar week, 1 trainee per session (so session spread is always 1-0=1),
    # 3 fixed supervisors on every session. Advisory calendar_week spread_evenly (high strength)
    # must overcome a low-strength preference for supervisors[0] and give 1 trainee to each supervisor.
    data, supervisors, trainees, trn_cat = _multi_session_supervision_data(
        h, n_supervisors=3, n_trainees=1, sessions=3, trainees_per_supervisor=3,
    )
    weekly_spread = {
        'id': _uid('advisory-weekly-spread'),
        'name': 'Advisory weekly spread',
        'revision': 1,
        'department_id': data['workspace']['department_id'],
        'status': 'active',
        'active': True,
        'starts_on': '2020-01-01',
        'ends_on': None,
        'definition': {
            'severity': 'advisory',
            'strength': 'critical',
            'scope': {'conditions': {'conditions': [{'field': 'category_ids', 'values': [trn_cat]}]}},
            'rule': {'kind': 'spread_evenly', 'holder': 'supervisors', 'within': 'calendar_week',
                     'mode': 'levelled', 'maximum_gap': 1},
        },
    }
    prefer_first = {
        'id': _uid('prefer-first-weekly'),
        'name': 'Prefer first supervisor weekly',
        'revision': 1,
        'department_id': data['workspace']['department_id'],
        'status': 'active',
        'active': True,
        'starts_on': '2020-01-01',
        'ends_on': None,
        'definition': {
            'severity': 'advisory',
            'strength': 'low',
            'scope': {'conditions': {'conditions': [{'field': 'category_ids', 'values': [trn_cat]}]}},
            'rule': {'kind': 'allocation_preference', 'priority': 10, 'supervisor_ids': [supervisors[0]]},
        },
    }
    data['policies'] = [weekly_spread, prefer_first]
    data['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0, 'supervision_spread_tiebreak': False}

    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    draft = apply(data, result)
    check = evaluate(draft)
    assert check['valid']
    assert not any(f['code'] == 'SUPERVISION_LEVEL' for f in check['findings'])
    totals = Counter(p['supervisor_person_id'] for s in draft['shifts'] for p in s['participants']
                     if p['person_id'] in trainees)
    assert max(totals.get(s, 0) for s in supervisors) - min(totals.get(s, 0) for s in supervisors) <= 1
    assert sum(totals.values()) == 3
    scored = schedule_score(draft, check, data['generation_options'])
    assert result['compiled_component_values']['rules'] == pytest.approx(scored['components']['rules']['value'], abs=1e-4)


def test_cp_sat_default_supervision_spread_tiebreaker_prevents_piling_on_ties(h):
    # 1. Explicit-pairing model (supervision_limit allowed_ranks prevents counted_pairing shortcut):
    # 4 fixed supervisors + 4 trainees on 1 session, trainees_per_supervisor=4 (so piling all 4 on one
    # supervisor is feasible and ties on weighted score). Default supervision_spread_tiebreak=True must
    # spread 1 trainee per supervisor via the secondary lexicographic tier.
    data, supervisors, trainees, trn_cat = _multi_session_supervision_data(
        h, n_supervisors=4, n_trainees=4, sessions=1, trainees_per_supervisor=4,
    )
    data['policies'] = [{
        'id': _uid('allowed-ranks-force-explicit-pairs'),
        'name': 'Allowed trainee rank',
        'revision': 1,
        'department_id': data['workspace']['department_id'],
        'status': 'active',
        'active': True,
        'starts_on': '2020-01-01',
        'ends_on': None,
        'definition': {
            'severity': 'mandatory',
            'scope': {},
            'rule': {'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [trn_cat]},
        },
    }]
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    assert any(row['name'] == 'supervision_spread_tiebreak' for row in result['objectives'])
    draft = apply(data, result)
    check = evaluate(draft)
    assert check['valid']
    loads = Counter(p['supervisor_person_id'] for p in draft['shifts'][0]['participants'] if p['person_id'] in trainees)
    assert loads == dict.fromkeys(supervisors, 1)

    # 2. Counted-pairing shortcut model (no policies): _translate_participants also distributes evenly.
    plain = copy.deepcopy(data)
    plain['policies'] = []
    plain_result = cp_sat_generate(plain, 15, workers=1, deterministic=True)
    assert plain_result['status'] == 'candidate_feasible', plain_result
    plain_draft = apply(plain, plain_result)
    assert evaluate(plain_draft)['valid']
    plain_loads = Counter(p['supervisor_person_id'] for p in plain_draft['shifts'][0]['participants']
                          if p['person_id'] in trainees)
    assert plain_loads == dict.fromkeys(supervisors, 1)


def test_supervisor_pairing_covers_each_supervisor_before_repeating(h):
    data, supervisors, trainees, _ = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=2, sessions=1, trainees_per_supervisor=4,
    )
    data['policies'] = [{
        'id': _uid('prefer-first-low'), 'name': 'Low preference for first supervisor', 'revision': 1,
        'department_id': data['workspace']['department_id'], 'status': 'active', 'active': True,
        'starts_on': '2020-01-01', 'ends_on': None,
        'definition': {'severity': 'advisory', 'strength': 'low', 'scope': {},
                       'rule': {'kind': 'allocation_preference', 'priority': 10, 'supervisor_ids': [supervisors[0]]}},
    }]
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    draft = apply(data, result)
    loads = Counter(p['supervisor_person_id'] for p in draft['shifts'][0]['participants']
                    if p['person_id'] in trainees)
    assert [loads.get(sid, 0) for sid in supervisors] == [1, 1]
    assert any(row['name'] == 'supervision_first_trainee' for row in result['objectives'])


def test_weekly_supervision_spread_balances_one_trainee_sessions(h):
    data, supervisors, trainees, _ = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=1, sessions=4, trainees_per_supervisor=4,
    )
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    draft = apply(data, result)
    check = evaluate(draft)
    assert check['valid']
    loads = Counter(p['supervisor_person_id'] for shift in draft['shifts']
                    for p in shift['participants'] if p['person_id'] in trainees)
    assert [loads.get(sid, 0) for sid in supervisors] == [2, 2]


def test_per_session_supervision_output_across_all_surfaces(h):
    trainee, supervisor, colleague = h.seed['people']
    h.command('coordinator', 'membership.create', {
        'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01',
    })
    typ = h.configure('assignment_types', {
        'name': 'Supervision output clinic',
        'starts_on': '2020-01-01',
        'definition': {
            'supervision': {
                'trainee_category_ids': [h.seed['trainee_category']],
                'capability_id': h.seed['supervisor_capability'],
                'trainees_per_supervisor': 2,
                'require_pairing': True,
            },
        },
    })['record']
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    participants = [
        {'person_id': supervisor, 'start': start, 'end': end, 'participation': 'supervisor'},
        {'person_id': colleague, 'start': start, 'end': end, 'participation': 'supervisor'},
        {'person_id': trainee, 'start': start, 'end': end, 'participation': 'trainee',
         'supervisor_person_id': supervisor},
    ]
    created = h.shift(h.workspace(), typ=typ['id'], start=start, end=end, people=participants)
    w, shift_id = created['workspace'], created['shift_id']
    data = h.snapshot(w)

    # 1. Pure helper
    direct = session_supervision_summary(data['shifts'][0]['participants'])
    assert direct['supervisor_count'] == 2
    assert direct['trainee_count'] == 1
    assert direct['pairing_credit'] == 1
    by_sup = {row['supervisor_person_id']: row for row in direct['supervisors']}
    assert by_sup[supervisor] == {'supervisor_person_id': supervisor, 'trainee_ids': [trainee], 'pairing_credit': 1}
    assert by_sup[colleague] == {'supervisor_person_id': colleague, 'trainee_ids': [], 'pairing_credit': 0}

    # 2. Diagnostics / coverage rows
    check = evaluate(data)
    assert check['valid']
    [cov_row] = [r for r in check['coverage'] if r['shift_id'] == shift_id]
    assert (cov_row['supervisor_count'], cov_row['trainee_count'], cov_row['pairing_credit']) == (2, 1, 1)
    assert len(cov_row['supervisors']) == 2

    # 3. Rota summary sessions
    summary = rota_summary(check, data['shifts'])
    [sess] = [s for s in summary['sessions'] if s['shift_id'] == shift_id]
    assert (sess['supervisor_count'], sess['trainee_count'], sess['pairing_credit']) == (2, 1, 1)

    # 4. Calendar API (draft)
    cal = h.get('coordinator', f'/api/calendar?start=2026-10-04&end=2026-10-11&workspace_id={w["id"]}')
    [cal_sess] = [s for s in cal['sessions'] if s['shift_id'] == shift_id]
    assert (cal_sess['supervisor_count'], cal_sess['trainee_count'], cal_sess['pairing_credit']) == (2, 1, 1)

    # 5. Published schedule_view API (planner + staff privacy boundary)
    pub = h.publish(w)
    planner_view = h.get('coordinator', '/api/schedule/sessions?start=2026-10-04&end=2026-10-11')
    [pl_shift] = [s for s in planner_view['shifts'] if s['id'] == shift_id]
    assert (pl_shift['supervisor_count'], pl_shift['trainee_count'], pl_shift['pairing_credit']) == (2, 1, 1)
    assert pl_shift['staffing'] == {'on_duty': 3, 'places_open': 0}

    staff_view = h.get('staff', '/api/schedule/sessions?start=2026-10-04&end=2026-10-11')
    [st_shift] = [s for s in staff_view['shifts'] if s['id'] == shift_id]
    # Staff (trainee) only sees their own pair (1 supervisor, 1 trainee, 1 pairing credit — never unrelated colleague).
    assert (st_shift['supervisor_count'], st_shift['trainee_count'], st_shift['pairing_credit']) == (1, 1, 1)

    # 6. schedule_export CSV (team + personal)
    people_names = {pid: p['display_name'] for pid, p in data['people'].items()}
    loc_names = {lid: loc['name'] for lid, loc in data['locations'].items()}
    svc_names = {sid: svc['name'] for sid, svc in data['services'].items()}
    team_csv = schedule_csv(
        presence_rows(data['shifts'], people_names, loc_names, svc_names, data['organisation']['timezone']),
        'day',
    ).decode('utf-8-sig')
    team_rows = list(csv.DictReader(io.StringIO(team_csv)))
    assert len(team_rows) == 3
    assert all((r['Supervisor count'], r['Trainee count'], r['Pairing credit']) == ('2', '1', '1') for r in team_rows)
    assert next(r for r in team_rows if r['Person'] == people_names[trainee])['Supervisor'] == people_names[supervisor]

    personal_csv = schedule_csv(
        presence_rows(data['shifts'], people_names, loc_names, svc_names, data['organisation']['timezone'],
                      person_id=trainee),
        'day',
    ).decode('utf-8-sig')
    [personal_row] = list(csv.DictReader(io.StringIO(personal_csv)))
    assert 'Coverage' not in personal_row
    assert (personal_row['Supervisor count'], personal_row['Trainee count'], personal_row['Pairing credit']) == ('1', '1', '1')
    assert personal_row['Supervisor'] == people_names[supervisor]

    # 7. reports.assignments_csv & reports.schedule_print
    pub_snapshot = h.get('coordinator', f'/api/publications/{pub["publication_id"]}')['snapshot']
    assign_rows = list(csv.DictReader(io.StringIO(assignments_csv(pub_snapshot, pub['publication_id'], 1))))
    assert all((r['supervisor_count'], r['trainee_count'], r['pairing_credit']) == ('2', '1', '1') for r in assign_rows)
    printed = schedule_print(pub_snapshot, 1, True, stylesheet_url='/print.css')
    assert 'Supervisors: 2 · Trainees: 1 · Pairings: 1' in printed

@pytest.mark.cpu_budget
def test_supervision_spread_large_counted_model_stays_small_and_optimal(h):
    """The default counted-pairing path must stay linear in supervisors, not supervisors x trainees."""
    data, _, _, _ = _multi_session_supervision_data(
        h, n_supervisors=8, n_trainees=16, sessions=10, trainees_per_supervisor=16,
    )
    result = cp_sat_generate(data, 3, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    assert result.get('weighted_status') in {'OPTIMAL', 'FEASIBLE'}
    assert result['model_size']['variables'] < 1500
    assert result['model_size']['constraints'] < 2000
    assert result['phase_timings']['preparation_seconds'] < 3


@pytest.mark.cpu_budget
def test_supervision_spread_zero_supervisable_peer_does_not_divide_by_zero(h):
    data, supervisors, _, _ = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=1, sessions=1, trainees_per_supervisor=2,
    )
    shift = data['shifts'][0]
    shift['participants'] = [p for p in shift['participants'] if p['person_id'] != supervisors[1]]
    requirements = data['types'][shift['assignment_type_id']]['definition']['requirements']
    requirements[0]['minimum'] -= 1
    requirements[0]['maximum'] -= 1
    result = cp_sat_generate(data, 3, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result


@pytest.mark.cpu_budget
def test_supervision_spread_prime_session_counts_do_not_overflow(h):
    data, _, _, _ = _multi_session_supervision_data(
        h, n_supervisors=3, n_trainees=1, sessions=5, trainees_per_supervisor=3,
    )
    result = cp_sat_generate(data, 3, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    assert result['phase_timings']['preparation_seconds'] < 3


def test_supervision_spread_blocker_accepts_leave_metadata():
    blocker = SupervisionSpreadBlocker.model_validate({
        'code': 'LEAVE', 'message': 'Synthetic leave blocker',
        'leave': {'kind': 'approved', 'starts_on': '2026-10-04'},
    })
    assert blocker.leave == {'kind': 'approved', 'starts_on': '2026-10-04'}
