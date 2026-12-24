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

from packages.contracts.schemas import JobResult, PolicyDefinition, SupervisionSpreadBlocker
from packages.domain import generation
from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.reports import assignments_csv, schedule_print
from packages.domain.rota_summary import rota_summary
from packages.domain.schedule_export import presence_rows, schedule_csv
from packages.domain.score import schedule_score
from packages.domain.score_normalization import rule_opportunities
from packages.domain.solver_rules import COMPILER_VERSION
from packages.domain.supervision_teams import session_supervision_summary
from packages.domain.validation import evaluate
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


def _add_policy(data, name, rule, severity='mandatory', scope=None, **settings):
    definition = PolicyDefinition.model_validate({'severity': severity, 'scope': scope or {}, 'rule': rule, **settings})
    data['policies'].append({
        'id': _uid('policy', name), 'name': name, 'revision': 1, 'status': 'active', 'active': True,
        'department_id': data['workspace']['department_id'], 'starts_on': '2020-01-01', 'ends_on': None,
        'definition': definition.model_dump(mode='json'),
    })


def test_uneven_supervision_diagnostics_report_truthful_reasons_across_constraints(h):
    # 1. Eligible supervisor/trainee pool mismatch (supervisor B restricted to another rank).
    data, (sup_a, sup_b), trainees, trn_cat = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=2, sessions=1, trainees_per_supervisor=4,
    )
    other_rank = _uid('other-trainee-rank')
    data['categories'][other_rank] = {**data['categories'][trn_cat], 'id': other_rank, 'name': 'Synthetic other rank'}
    _add_policy(data, 'Supervisor B allowed ranks', {
        'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [other_rank],
    }, scope={'person_id': sup_b})
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    assert result['optimality_proven'] is True
    [exp] = result['supervision_spread_explanations']
    assert exp['status'] == 'unavailable' and exp['proven'] is True
    assert exp['reason_code'] == 'eligibility_mismatch'
    assert exp['session_mode'] == 'multi_supervisor'
    assert exp['actual'] == {sup_a: 2, sup_b: 0}
    assert any(b['code'] == 'SUPERVISION_RANK_LIMIT' and b['person_id'] == sup_b for b in exp['blockers'])
    assert not any(r.get('code') == 'SUPERVISION_SPREAD_EXPLANATION' for r in result.get('allocation_diagnostics', []))
    assert exp['message'] not in result.get('warnings', [])
    assert result['supervision_spread_explanations_omitted'] == 0
    assert result['supervision_spread_explanations_unavailable'] is False
    assert JobResult.model_validate(result).supervision_spread_explanations

    # 1b. Supervisor capacity limit (supervisor B capped at 0 trainees -> capacity_limit, not eligibility_mismatch).
    cap_data, (ca, cb), _, cap_cat = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=2, sessions=1, trainees_per_supervisor=4,
    )
    _add_policy(cap_data, 'Supervisor B cap zero', {
        'kind': 'supervision_limit', 'mode': 'capacity', 'trainee_category_ids': [cap_cat], 'maximum': 0,
    }, scope={'person_id': cb})
    cap_res = cp_sat_generate(cap_data, 15, workers=1, deterministic=True)
    assert cap_res['status'] == 'candidate_feasible', cap_res
    [cap_exp] = cap_res['supervision_spread_explanations']
    assert cap_exp['status'] == 'unavailable' and cap_exp['proven'] is True
    assert cap_exp['reason_code'] == 'capacity_limit'
    assert cap_exp['actual'] == {ca: 2, cb: 0}
    assert any(b['code'] == 'SUPERVISOR_SCOPED_CAPACITY_LIMIT' and b['person_id'] == cb for b in cap_exp['blockers'])

    # 2. Fixed assignments keep trainees paired to supervisor A.
    fixed_data, (fa, fb), f_trainees, _ = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=2, sessions=1, trainees_per_supervisor=4,
    )
    shift = fixed_data['shifts'][0]
    for tid in f_trainees:
        shift['participants'].append({
            'id': _uid('fixed-trainee', tid), 'person_id': tid,
            'start': shift['start'], 'end': shift['end'],
            'participation': 'trainee', 'supervisor_person_id': fa,
            'overtime': False, 'fixed': True,
        })
    fixed_res = cp_sat_generate(fixed_data, 15, workers=1, deterministic=True)
    assert fixed_res['status'] == 'candidate_feasible', fixed_res
    [fixed_exp] = fixed_res['supervision_spread_explanations']
    assert fixed_exp['status'] == 'unavailable' and fixed_exp['proven'] is True
    assert fixed_exp['reason_code'] == 'fixed_or_locked'
    assert any(b['code'] == 'FIXED_ASSIGNMENT' for b in fixed_exp['blockers'])

    # 3. Higher-priority preference outranks 8th-tier tie-breaker (zero solver behavior change!).
    pref_data, (pa, pb), _, p_cat = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=2, sessions=1, trainees_per_supervisor=4,
    )
    _add_policy(pref_data, 'Allowed rank', {
        'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [p_cat],
    })
    _add_policy(pref_data, 'Prefer first supervisor', {
        'kind': 'allocation_preference', 'priority': 10, 'supervisor_ids': [pa],
    }, severity='advisory', strength='high')
    pref_res = cp_sat_generate(pref_data, 15, workers=1, deterministic=True)
    assert pref_res['status'] == 'candidate_feasible', pref_res
    assert pref_res['optimality_proven'] is True
    [pref_exp] = pref_res['supervision_spread_explanations']
    assert pref_exp['status'] == 'unavailable' and pref_exp['proven'] is True
    assert pref_exp['reason_code'] == 'higher_priority_constraints'
    assert pref_exp['actual'] == {pa: 2, pb: 0}

    # 4. Tie-break explicitly disabled -> truthfully marked not_configured.
    off_data = copy.deepcopy(pref_data)
    off_data['generation_options']['supervision_spread_tiebreak'] = False
    off_res = cp_sat_generate(off_data, 15, workers=1, deterministic=True)
    assert off_res['status'] == 'candidate_feasible', off_res
    [off_exp] = off_res['supervision_spread_explanations']
    assert off_exp['status'] == 'not_configured' and off_exp['proven'] is False
    assert off_exp['reason_code'] == 'tiebreak_not_configured'


def test_uneven_supervision_diagnostic_never_claims_proof_when_tiebreak_stopped_early(h, monkeypatch):
    from ortools.sat.python import cp_model
    from packages.domain.solver_control import SolverControl

    data, (sup_a, sup_b), _, trn_cat = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=2, sessions=1, trainees_per_supervisor=4,
    )
    _add_policy(data, 'Allowed rank', {
        'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [trn_cat],
    })
    _add_policy(data, 'Prefer first supervisor', {
        'kind': 'allocation_preference', 'priority': 10, 'supervisor_ids': [sup_a],
    }, severity='advisory', strength='high')

    original_solve = SolverControl.solve

    def stop_tiebreak(control, solver, model, tier):
        names = control.context.get('objective_names', ())
        if isinstance(tier, int) and tier < len(names) and names[tier] == 'supervision_spread_tiebreak':
            return cp_model.UNKNOWN
        return original_solve(control, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', stop_tiebreak)
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    assert result['optimality_proven'] is False
    [exp] = result['supervision_spread_explanations']
    assert exp['status'] == 'search_ended_early'
    assert exp['proven'] is False
    assert exp['reason_code'] in {'search_time_limit', 'search_ended_early'}
    assert 'unavailable' not in exp['message'].lower()
    assert 'proven optimal' not in exp['message'].lower()


def test_minimum_repair_drops_supervision_explanations_of_the_earlier_rota(h):
    data, _, trainees, _ = _multi_session_supervision_data(h, n_supervisors=2, n_trainees=1, sessions=1)
    _add_policy(data, 'At least 1 duty', {
        'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1,
        'starts_on': '2026-10-04', 'ends_on': '2026-10-18',
    }, scope={'person_id': trainees[0]})
    data['quota_context'] = {'complete': True, 'start': '2026-10-01T00:00:00+02:00', 'end': '2026-11-01T00:00:00+01:00'}
    validation = evaluate(data)
    assert any(f['code'] == 'QUOTA_BELOW_MINIMUM' for f in validation['findings'])
    stale = {'code': 'SUPERVISION_SPREAD_EXPLANATION', 'message': 'About the earlier rota'}
    partial = {
        'status': 'candidate_with_gaps', 'input_fingerprint': data['fingerprint'],
        'additions': [], 'removals': [], 'summary': {}, 'validation': validation, 'objectives': [],
        'allocation_diagnostics': [stale], 'supervision_spread_explanations': [stale],
        'supervision_spread_explanations_omitted': 4,
        'supervision_spread_explanations_unavailable': True,
    }
    repaired = generation.repair_minima(data, partial, 10, deterministic=True)
    assert repaired['minimum_repair']['added'] == 1
    assert not {
        'objectives', 'allocation_diagnostics', 'supervision_spread_explanations',
        'supervision_spread_explanations_omitted', 'supervision_spread_explanations_unavailable',
    } & set(repaired)


def test_supervision_spread_blocker_rejects_leave_and_enforces_schema_bounds():
    from pydantic import ValidationError
    from packages.contracts import schemas
    from packages.contracts.schemas import (
        MAX_SUPERVISION_SPREAD_AFFECTED_SHIFTS,
        MAX_SUPERVISION_SPREAD_MESSAGE_LENGTH,
        MAX_SUPERVISION_SPREAD_NAME_LENGTH,
        MAX_SUPERVISION_SPREAD_PEOPLE,
        SupervisionSpreadDetail,
        SupervisionSpreadExplanation,
    )

    assert not hasattr(schemas, 'SupervisionSpreadLeave')
    valid_blocker = SupervisionSpreadBlocker.model_validate({
        'code': 'UNAVAILABLE', 'category': 'unavailable',
        'message': 'Unavailable during this session',
    })
    assert valid_blocker.code == 'UNAVAILABLE'
    assert not hasattr(valid_blocker, 'leave')

    with pytest.raises(ValidationError):
        SupervisionSpreadBlocker.model_validate({
            'code': 'UNAVAILABLE', 'category': 'unavailable',
            'message': 'Unavailable during this session',
            'leave': {'kind': 'approved', 'starts_on': '2026-10-04', 'ends_on': '2026-10-05'},
        })

    with pytest.raises(ValidationError):
        SupervisionSpreadBlocker.model_validate({
            'code': 'UNAVAILABLE', 'message': 'Unavailable', 'unknown_field': 1,
        })

    with pytest.raises(ValidationError):
        SupervisionSpreadBlocker.model_validate({
            'code': 'X' * (MAX_SUPERVISION_SPREAD_NAME_LENGTH + 1), 'message': 'ok',
        })

    with pytest.raises(ValidationError):
        SupervisionSpreadBlocker.model_validate({
            'code': 'UNAVAILABLE', 'message': 'M' * (MAX_SUPERVISION_SPREAD_MESSAGE_LENGTH + 1),
        })

    with pytest.raises(ValidationError):
        SupervisionSpreadDetail.model_validate({'note': 'PRIVATE NOTE'})

    with pytest.raises(ValidationError):
        SupervisionSpreadDetail.model_validate({
            'actual': {f'00000000-0000-0000-0001-{i:012d}': 1 for i in range(MAX_SUPERVISION_SPREAD_PEOPLE + 1)},
        })

    with pytest.raises(ValidationError):
        SupervisionSpreadDetail.model_validate({
            'affected_shift_ids': [
                f'00000000-0000-0000-0002-{i:012d}' for i in range(MAX_SUPERVISION_SPREAD_AFFECTED_SHIFTS + 1)
            ],
        })

    with pytest.raises(ValidationError):
        SupervisionSpreadExplanation.model_validate({
            'status': 'unavailable', 'proven': True,
            'actual': {f'00000000-0000-0000-0003-{i:012d}': 1 for i in range(MAX_SUPERVISION_SPREAD_PEOPLE + 1)},
            'message': 'ok',
        })


def test_supervision_diagnostics_preserve_solver_version_and_exact_8th_tier_schedule(h):
    assert COMPILER_VERSION == 'cp-sat-75'
    data, supervisors, trainees, trn_cat = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=2, sessions=1, trainees_per_supervisor=4,
    )
    _add_policy(data, 'Allowed rank', {
        'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [trn_cat],
    })
    _add_policy(data, 'Low preference for first supervisor', {
        'kind': 'allocation_preference', 'priority': 10, 'supervisor_ids': [supervisors[0]],
    }, severity='advisory', strength='low')
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible'
    assert result['algorithm_version'] == 'cp-sat-75'
    # On main, the 8th-tier tie-breaker stays below weighted preferences (zero solver search change):
    assert [row['name'] for row in result['objectives'][-2:]] == ['weighted', 'supervision_spread_tiebreak']
    draft = apply(data, result)
    loads = Counter(p['supervisor_person_id'] for p in draft['shifts'][0]['participants'] if p['person_id'] in trainees)
    assert [loads.get(sid, 0) for sid in supervisors] == [2, 0]
    [exp] = result['supervision_spread_explanations']
    assert exp['status'] == 'unavailable' and exp['proven'] is True
    assert exp['reason_code'] == 'higher_priority_constraints'


def test_supervision_spread_explanation_failure_is_isolated_and_logs_only_exception_type(h, monkeypatch, caplog):
    import logging
    import packages.domain.solver_diagnostics as solver_diagnostics

    data, (sup_a, sup_b), _, trn_cat = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=2, sessions=1, trainees_per_supervisor=4,
    )
    other_rank = _uid('other-rank-fault')
    data['categories'][other_rank] = {**data['categories'][trn_cat], 'id': other_rank, 'name': 'Other synthetic rank'}
    _add_policy(data, 'Supervisor B allowed ranks', {
        'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [other_rank],
    }, scope={'person_id': sup_b})

    baseline = cp_sat_generate(copy.deepcopy(data), 15, workers=1, deterministic=True)
    assert baseline['status'] == 'candidate_feasible'
    assert len(baseline['supervision_spread_explanations']) == 1

    def boom(*_args, **_kwargs):
        raise RuntimeError('secret patient name')

    monkeypatch.setattr(solver_diagnostics, 'explain_supervision_spread', boom)
    with caplog.at_level(logging.WARNING, logger='packages.domain.cp_sat'):
        result = cp_sat_generate(copy.deepcopy(data), 15, workers=1, deterministic=True)

    assert result['status'] == baseline['status'] == 'candidate_feasible'
    assert result['additions'] == baseline['additions']
    assert result['removals'] == baseline['removals']
    assert result['optimality_proven'] == baseline['optimality_proven']
    assert result['allocation_diagnostics'] == baseline['allocation_diagnostics']
    assert result.get('warnings') == baseline.get('warnings')
    assert result['supervision_spread_explanations'] == []
    assert result['supervision_spread_explanations_omitted'] == 0
    assert result['supervision_spread_explanations_unavailable'] is True
    parsed = JobResult.model_validate(result)
    assert parsed.supervision_spread_explanations == []
    assert parsed.supervision_spread_explanations_unavailable is True

    records = [r for r in caplog.records if r.name == 'packages.domain.cp_sat']
    assert len(records) == 1
    log_text = records[0].getMessage()
    assert 'RuntimeError' in log_text
    assert 'secret patient name' not in log_text


@pytest.mark.parametrize('exc_cls,expected_status', [
    ('Cancelled', 'cancelled'),
    ('TimeLimit', 'needs_more_time'),
    ('StopGraceExpired', 'candidate_feasible'),
])
def test_supervision_spread_explanation_propagates_control_exceptions(h, monkeypatch, caplog, exc_cls, expected_status):
    import logging
    import packages.domain.cp_sat as cp_sat_mod
    import packages.domain.solver_control as solver_control
    import packages.domain.solver_diagnostics as solver_diagnostics

    exc_type = getattr(solver_control, exc_cls)
    data, (_, sup_b), _, trn_cat = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=2, sessions=1, trainees_per_supervisor=4,
    )
    other_rank = _uid('other-rank-ctrl', exc_cls)
    data['categories'][other_rank] = {**data['categories'][trn_cat], 'id': other_rank, 'name': 'Other ctrl rank'}
    _add_policy(data, 'Supervisor B allowed ranks', {
        'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [other_rank],
    }, scope={'person_id': sup_b})

    def raise_control(*_args, **_kwargs):
        raise exc_type()

    propagated = []
    real_inner_generate = cp_sat_mod._generate

    def spy_generate(*args, **kwargs):
        try:
            return real_inner_generate(*args, **kwargs)
        except exc_type as err:
            propagated.append(type(err))
            raise

    monkeypatch.setattr(solver_diagnostics, 'explain_supervision_spread', raise_control)
    monkeypatch.setattr(cp_sat_mod, '_generate', spy_generate)

    with caplog.at_level(logging.WARNING, logger='packages.domain.cp_sat'):
        result = cp_sat_generate(copy.deepcopy(data), 15, workers=1, deterministic=True)

    # Control exception MUST propagate out of _search/_generate (never swallowed by except Exception).
    assert propagated == [exc_type]
    assert result['status'] == expected_status
    assert result.get('supervision_spread_explanations_unavailable') is not True
    assert not [r for r in caplog.records if r.name == 'packages.domain.cp_sat']
    if exc_cls == 'StopGraceExpired':
        assert result['score_completed'] is False
        assert 'Stopped; final score not completed.' in (result.get('message') or '')


@pytest.mark.parametrize('exc_cls,expected_status', [
    ('Cancelled', 'cancelled'),
    ('StopGraceExpired', 'candidate_feasible'),
])
def test_supervision_spread_explanation_control_check_interrupts_between_sessions(
    h, monkeypatch, caplog, exc_cls, expected_status,
):
    import logging
    import packages.domain.cp_sat as cp_sat_mod
    import packages.domain.solver_control as solver_control
    import packages.domain.solver_diagnostics as solver_diagnostics

    exc_type = getattr(solver_control, exc_cls)
    data, (_, sup_b), _, trn_cat = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=2, sessions=3, trainees_per_supervisor=4,
    )
    other_rank = _uid('other-rank-between', exc_cls)
    data['categories'][other_rank] = {**data['categories'][trn_cat], 'id': other_rank, 'name': 'Other between rank'}
    _add_policy(data, 'Supervisor B allowed ranks', {
        'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [other_rank],
    }, scope={'person_id': sup_b})

    real_explain_one = solver_diagnostics._supervision_spread_explanation
    processed_sessions = []

    def counting_explain_one(*args, **kwargs):
        processed_sessions.append(kwargs.get('shift_id'))
        return real_explain_one(*args, **kwargs)

    # Let the solver finish normally and process 1 session in explain_supervision_spread,
    # then raise Cancelled / StopGraceExpired from control.check() before the 2nd session!
    real_explain = solver_diagnostics.explain_supervision_spread

    def wrapped_explain(d, val, objs, *, deadline_seconds=1.5, check_stop=None):
        assert check_stop is not None, 'cp_sat.py must wire check_stop=control.check'
        calls = [0]

        def check_between():
            check_stop()
            calls[0] += 1
            if calls[0] == 2:
                raise exc_type()

        return real_explain(d, val, objs, deadline_seconds=deadline_seconds, check_stop=check_between)

    propagated = []
    real_inner_generate = cp_sat_mod._generate

    def spy_generate(*args, **kwargs):
        try:
            return real_inner_generate(*args, **kwargs)
        except exc_type as err:
            propagated.append(type(err))
            raise

    monkeypatch.setattr(solver_diagnostics, '_supervision_spread_explanation', counting_explain_one)
    monkeypatch.setattr(solver_diagnostics, 'explain_supervision_spread', wrapped_explain)
    monkeypatch.setattr(cp_sat_mod, '_generate', spy_generate)

    with caplog.at_level(logging.WARNING, logger='packages.domain.cp_sat'):
        result = cp_sat_generate(copy.deepcopy(data), 15, workers=1, deterministic=True)

    # Stopped cleanly right after session 1 (never ran session 2 or 3).
    assert len(processed_sessions) == 1
    assert propagated == [exc_type]
    assert result['status'] == expected_status
    assert result.get('supervision_spread_explanations_unavailable') is not True
    assert not [r for r in caplog.records if r.name == 'packages.domain.cp_sat']
