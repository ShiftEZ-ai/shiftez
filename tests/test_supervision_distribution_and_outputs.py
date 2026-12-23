"""Tests for advisory spread_evenly CP-SAT compilation, supervisor-distribution tie-breaker,
score_normalization parity, and per-session supervision output across all surfaces (Area 3).

Synthetic data only.
"""
import copy
import csv
import io
from collections import Counter, defaultdict
from datetime import date, timedelta
from uuid import NAMESPACE_URL, uuid5

import pytest
from ortools.sat.python import cp_model

from packages.domain import generation
from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.reports import assignments_csv, schedule_print
from packages.domain.rota_summary import rota_summary
from packages.domain.schedule_export import presence_rows, schedule_csv
from packages.domain.score import schedule_score
from packages.domain.score_normalization import rule_opportunities
from packages.domain.supervision_balance import STAGES, balance_supervision, rate_spread
from packages.domain.supervision_teams import session_supervision_summary
from packages.domain.validation import evaluate
from packages.contracts.schemas import GENERATION_STAGE_LABELS, PolicyDefinition, SupervisionSpreadBlocker
from tests.scheduler_departments import apply
from tests.test_ranked_turns_solver import ranked_rule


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


def _policy(data, name, rule, severity='mandatory', scope=None, **settings):
    definition = PolicyDefinition.model_validate({'severity': severity, 'scope': scope or {}, 'rule': rule, **settings})
    data['policies'].append({
        'id': _uid('policy', name), 'name': name, 'revision': 1, 'status': 'active', 'active': True,
        'department_id': data['workspace']['department_id'], 'starts_on': '2020-01-01', 'ends_on': None,
        'definition': definition.model_dump(mode='json')})


def _explicit_pairs(data, category):
    """A rank limit distinguishes the supervisors, so each trainee-supervisor pair has its own variable."""
    _policy(data, 'Allowed ranks', {'kind': 'supervision_limit', 'mode': 'allowed_ranks',
                                    'trainee_category_ids': [category]})


def _minimum(data, person, amount, severity='mandatory', **settings):
    _policy(data, f'At least {amount} for {person}', {
        'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': amount,
        'starts_on': '2026-10-04', 'ends_on': '2026-10-18'}, severity, {'person_id': person}, **settings)
    data['quota_context'] = {'complete': True, 'start': '2026-10-01T00:00:00+02:00', 'end': '2026-11-01T00:00:00+01:00'}


def _definitions(data):
    """The session type's definition and the copy each session keeps of it."""
    return [data['types'][data['shifts'][0]['assignment_type_id']]['definition'],
            *(shift['type_snapshot']['definition'] for shift in data['shifts'])]


def _staffing(data, minimum, maximum):
    for definition in _definitions(data):
        definition['requirements'][0].update(minimum=minimum, maximum=maximum)


def _alone(data, indexes, absent):
    """Leave the other supervisor alone on these sessions."""
    for index in indexes:
        shift = data['shifts'][index]
        shift['participants'] = [p for p in shift['participants'] if p['person_id'] != absent]
        data['availability'].append({'id': _uid('away', index), 'person_id': absent, 'start': shift['start'],
                                     'end': shift['end'], 'kind': 'unavailable', 'status': 'approved'})


def _loads(data, result, supervisors, trainees):
    """Trainees named with each supervisor, session by session."""
    assert result['status'] == 'candidate_feasible', result
    draft = apply(data, result)
    assert evaluate(draft)['valid']
    rows = []
    for shift in draft['shifts']:
        count = Counter(p.get('supervisor_person_id') for p in shift['participants'] if p['person_id'] in trainees)
        rows.append([count.get(pid, 0) for pid in supervisors])
    return rows


def _stage(result, name):
    return next(row for row in result['objectives'] if row['name'] == name)


def test_first_trainee_stage_never_swaps_wanted_trainees_for_one_who_covers_another_supervisor(h):
    # Y1 and Y2 are wanted but only A may take them. X could cover B, and there is room for only two trainees.
    data, (a, b), (y1, y2, x), category = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=3, sessions=1)
    other = _uid('rank-x')
    data['categories'][other] = {**data['categories'][category], 'id': other, 'name': 'Synthetic rank X'}
    for definition in _definitions(data):
        definition['supervision']['trainee_category_ids'] = [category, other]
    for row in data['memberships']:
        if row['person_id'] == x:
            row['category_id'] = other
    _policy(data, 'B takes rank X only', {'kind': 'supervision_limit', 'mode': 'allowed_ranks',
                                          'trainee_category_ids': [other]}, scope={'person_id': b})
    _staffing(data, 3, 4)
    for person in (y1, y2):
        _minimum(data, person, 1, 'advisory', strength='high')
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert _loads(data, result, [a, b], [y1, y2]) == [[2, 0]]
    assert _loads(data, result, [a, b], [x]) == [[0, 0]]
    without = cp_sat_generate({**data, 'generation_options': {**data['generation_options'],
                                                              'supervision_spread_tiebreak': False}},
                              15, workers=1, deterministic=True)
    assert _stage(result, 'weighted')['value'] == _stage(without, 'weighted')['value']


@pytest.mark.parametrize('explicit', [False, True])
def test_supervision_spread_keeps_all_three_wanted_trainees(h, explicit):
    data, supervisors, trainees, category = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=3, sessions=1)
    _staffing(data, 4, 5)
    if explicit:
        _explicit_pairs(data, category)
    for person in trainees:
        _minimum(data, person, 1, 'advisory', strength='high')
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    [loads] = _loads(data, result, supervisors, trainees)
    assert sorted(loads) == [1, 2]
    names = [row['name'] for row in result['objectives']]
    assert names.index('weighted') < names.index('supervision_spread_tiebreak')


def test_first_trainee_stage_keeps_stronger_supervisor_preferences(h):
    data, supervisors, trainees, _ = _multi_session_supervision_data(h, n_supervisors=2, n_trainees=2, sessions=1)
    _policy(data, 'Strong preference for the first supervisor', {
        'kind': 'allocation_preference', 'priority': 10, 'supervisor_ids': [supervisors[0]]}, 'advisory', strength='high')
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert _loads(data, result, supervisors, trainees) == [[2, 0]]
    assert _stage(result, 'supervision_first_trainee')['value'] == 1


def test_unrelated_preferences_do_not_switch_weekly_supervision_balance_off(h):
    data, supervisors, trainees, category = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=1, sessions=4)
    _explicit_pairs(data, category)
    for person in (trainees[0], supervisors[0]):
        _policy(data, f'Unrelated {person}', {'kind': 'allocation_preference', 'priority': 10}, 'advisory',
                {'person_id': person}, strength='low')
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert [sum(column) for column in zip(*_loads(data, result, supervisors, trainees))] == [2, 2]


@pytest.mark.parametrize('explicit', [False, True])
@pytest.mark.parametrize(('shared', 'expected'), [(2, [4, 1]), (4, [4, 3])])
def test_weekly_supervision_balance_is_proportional_to_supervisable_sessions(h, explicit, shared, expected):
    # The first supervisor also has three sessions alone, which count towards their share.
    data, supervisors, trainees, category = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=1, sessions=shared + 3)
    if explicit:
        _explicit_pairs(data, category)
    _staffing(data, 2, 3)
    _alone(data, range(shared, shared + 3), supervisors[1])
    _minimum(data, trainees[0], shared + 3)
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert [sum(column) for column in zip(*_loads(data, result, supervisors, trainees))] == expected
    assert _stage(result, 'weekly_supervision_spread_tiebreak')['value'] > 0  # an unequal share is never called even
    assert result['optimality_proven']


@pytest.mark.parametrize('explicit', [False, True])
def test_shared_session_stays_level_when_one_supervisor_has_more_sessions(h, explicit):
    data, supervisors, trainees, category = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=4, sessions=4)
    if explicit:
        _explicit_pairs(data, category)
    _staffing(data, 5, 6)
    _alone(data, range(1, 4), supervisors[1])
    for person in trainees:
        _minimum(data, person, 4)
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert _loads(data, result, supervisors, trainees) == [[2, 2], [4, 0], [4, 0], [4, 0]]


@pytest.mark.parametrize(('people', 'sessions', 'explicit', 'low_preference', 'expected'), [
    ((4, 4), 1, False, False, [1, 1, 1, 1]),
    ((2, 1), 4, True, False, [2, 2]),
    ((2, 1), 4, False, False, [2, 2]),
    ((2, 2), 1, False, True, [1, 1]),
], ids=['one each', 'explicit pairs over a week', 'counted pairs over a week', 'low preference'])
def test_supervision_stays_balanced_with_ranked_fair_turns(h, people, sessions, explicit, low_preference, expected):
    """The ranked order holds each duty's links, so they must be balanced before it starts, not only after it."""
    n_supervisors, n_trainees = people
    data, supervisors, trainees, category = _multi_session_supervision_data(
        h, n_supervisors=n_supervisors, n_trainees=n_trainees, sessions=sessions)
    if explicit:
        _explicit_pairs(data, category)
    if low_preference:
        _policy(data, 'Weak preference for the first supervisor', {
            'kind': 'allocation_preference', 'priority': 10, 'supervisor_ids': [supervisors[0]]}, 'advisory', strength='low')
    data['policies'].append(ranked_rule(data, supervisors[0], [trainees]))
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert [sum(column) for column in zip(*_loads(data, result, supervisors, trainees))] == expected
    assert result['validation']['ranked_turns']['decision'] == 'proven'
    assert result['optimality_proven']


@pytest.mark.cpu_budget
@pytest.mark.parametrize(('n_supervisors', 'size'), [(8, (187, 56)), (4, (107, 56))])
def test_counted_supervision_solves_the_plain_model_to_proven_even_loads(h, n_supervisors, size):
    """Balancing must not add a variable or constraint to the rota's own search when pairs are only counted."""
    data, supervisors, trainees, _ = _multi_session_supervision_data(
        h, n_supervisors=n_supervisors, n_trainees=2 * n_supervisors, sessions=10)
    result = cp_sat_generate(data, 3, workers=1, deterministic=True)
    assert _loads(data, result, supervisors, trainees) == [[2] * n_supervisors] * 10
    assert (result['model_size']['variables'], result['model_size']['constraints']) == size
    assert result['weighted_status'] == 'OPTIMAL' and result['optimality_proven']
    assert [row['value'] for row in result['objectives'][-3:]] == [0, 0, 0]
    without = cp_sat_generate({**data, 'generation_options': {**data['generation_options'],
                                                              'supervision_spread_tiebreak': False}},
                              3, workers=1, deterministic=True)
    assert result['model_size'] == without['model_size']


def test_supervisor_without_a_supervisable_session_is_left_out_of_the_shares(h):
    data, supervisors, trainees, _ = _multi_session_supervision_data(h, n_supervisors=2, n_trainees=1, sessions=2)
    _staffing(data, 2, 2)
    _alone(data, range(2), supervisors[1])
    result = cp_sat_generate(data, 5, workers=1, deterministic=True)
    assert _loads(data, result, supervisors, trainees) == [[1, 0], [1, 0]]
    assert result['optimality_proven']


def _balance(sessions, attending, counted):
    """Balance counted sessions alone; return their loads, the stage rows and how many solves were needed."""
    solves = []

    def solve(model, stage):
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        solver.parameters.max_deterministic_time = 5
        status = solver.solve(model)
        solves.append(stage)
        assert status in (cp_model.OPTIMAL, cp_model.FEASIBLE), solver.status_name(status)
        return status == cp_model.OPTIMAL, list(solver.response_proto.solution)

    data = {'policies': [], 'shifts': [{'id': sid, 'participants': []} for sid in sessions]}
    loads, _, rows = balance_supervision(data, sessions, attending, counted, {}, {}, model=None, solution=[],
                                         released=[], release_flags=[], protected=[], solve=solve)
    return loads, rows, solves


@pytest.mark.cpu_budget
def test_supervision_shares_stay_bounded_for_many_supervisors_with_prime_session_counts():
    primes = [2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47, 53, 59, 61]
    supervisors = [f'supervisor-{index:02}' for index in range(32)]
    target = {pid: primes[index % len(primes)] for index, pid in enumerate(supervisors)}
    target['supervisor-00'] = 0  # on the books, never on duty
    trainees = [f'trainee-{index:02}' for index in range(40)]
    sessions, attending, counted = {}, {}, {}
    for index in range(max(primes)):
        on_duty = [pid for pid in supervisors if index < target[pid]]
        sid, placed = f'session-{index:02}', len(on_duty) + index % 3
        week = (date(2026, 10, 4) + timedelta(days=index // 2 // 7 * 7)).isoformat()
        sessions[sid] = {'week': week, 'eligible': dict.fromkeys(supervisors, trainees)}
        attending[sid] = {*on_duty, *trainees[:placed]}
        counted[sid] = (trainees, dict.fromkeys(supervisors, 4), None)
    loads, rows, _ = _balance(sessions, attending, counted)
    totals = Counter()
    for sid, by_supervisor in loads.items():
        assert set(by_supervisor) == attending[sid] & set(supervisors)
        assert sum(by_supervisor.values()) == len(attending[sid] & set(trainees))
        assert max(by_supervisor.values()) - min(by_supervisor.values()) <= (3 if len(by_supervisor) == 1 else 1)
        totals.update(by_supervisor)
    assert 'supervisor-00' not in totals
    assert all(isinstance(row['value'], int) and 0 <= row['value'] < 2**62 for row in rows)
    assert [row['name'] for row in rows] == list(STAGES[2:])
    counts = {pid: count for pid, count in target.items() if count}
    assert _stage({'objectives': rows}, STAGES[-1])['value'] == rate_spread(totals, counts, 10**6)


def test_supervision_balance_follows_session_then_week_then_rota():
    # Two supervisors, a spare trainee in every session: level each session, then the week, then the whole rota.
    sessions, attending, counted = {}, {}, {}
    trainees = ['t1', 't2', 't3']
    for week in range(2):
        for index in range(3):
            sid = f's{week}{index}'
            sessions[sid] = {'week': f'week-{week}', 'eligible': dict.fromkeys(['a', 'b'], trainees)}
            attending[sid], counted[sid] = {'a', 'b', *trainees}, (trainees, {'a': 3, 'b': 3}, None)
    loads, rows, solves = _balance(sessions, attending, counted)
    by_week, total = defaultdict(Counter), Counter()
    for sid, by_supervisor in loads.items():
        assert sorted(by_supervisor.values()) == [1, 2]
        by_week[sessions[sid]['week']].update(by_supervisor)
        total.update(by_supervisor)
    assert all(sorted(week.values()) == [4, 5] for week in by_week.values())
    assert total == {'a': 9, 'b': 9}
    assert all(row['proven_optimal'] for row in rows) and not solves


def test_every_supervision_stage_has_a_label():
    assert set(STAGES) <= set(GENERATION_STAGE_LABELS)
    assert not any('_' in GENERATION_STAGE_LABELS[name] for name in STAGES)


def test_minimum_repair_drops_supervision_explanations_of_the_earlier_rota(h):
    data, _, trainees, _ = _multi_session_supervision_data(h, n_supervisors=2, n_trainees=1, sessions=1)
    _minimum(data, trainees[0], 1)
    validation = evaluate(data)
    assert any(f['code'] == 'QUOTA_BELOW_MINIMUM' for f in validation['findings'])
    stale = {'code': 'SUPERVISION_SPREAD_EXPLANATION', 'message': 'About the earlier rota'}
    partial = {'status': 'candidate_with_gaps', 'input_fingerprint': data['fingerprint'], 'additions': [],
               'removals': [], 'summary': {}, 'validation': validation, 'objectives': [],
               'allocation_diagnostics': [stale], 'supervision_spread_explanations': [stale]}
    repaired = generation.repair_minima(data, partial, 10, deterministic=True)
    assert repaired['minimum_repair']['added'] == 1
    assert not {'objectives', 'allocation_diagnostics', 'supervision_spread_explanations'} & set(repaired)


def test_supervision_spread_blocker_accepts_leave_metadata():
    leave = {'kind': 'approved', 'starts_on': '2026-10-04', 'extra': {'half_day': True}}
    blocker = SupervisionSpreadBlocker.model_validate({
        'code': 'LEAVE', 'message': 'Synthetic leave blocker', 'leave': leave, 'unknown_field': 1})
    assert blocker.leave == leave


@pytest.mark.parametrize('explicit', [False, True])
def test_supervision_balance_without_time_keeps_the_rota_and_claims_no_proof(h, monkeypatch, explicit):
    """Counted sessions stay level without a search; explicit pairs keep the rota's own, reported as not run."""
    from packages.domain.solver_control import SolverControl
    data, supervisors, trainees, category = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=4, sessions=2)
    if explicit:
        _explicit_pairs(data, category)
        _policy(data, 'Low preference for the first supervisor', {
            'kind': 'allocation_preference', 'priority': 10, 'supervisor_ids': [supervisors[0]]}, 'advisory',
                strength='low')
    solve = SolverControl.solve

    monkeypatch.setattr(SolverControl, 'solve', lambda control, solver, model, tier:
                        cp_model.UNKNOWN if tier == 'pairing' else solve(control, solver, model, tier))
    result = cp_sat_generate(data, 10, workers=1)
    loads = _loads(data, result, supervisors, trainees)
    assert loads == ([[4, 0], [4, 0]] if explicit else [[2, 2], [2, 2]])
    assert result['optimality_proven'] is not explicit
    assert result['stop_reason'] == ('time_limit' if explicit else 'optimal')
    assert _stage(result, 'supervision_spread_tiebreak')['proven_optimal'] is not explicit


def _strained(h):
    """Explicit pairs that a weak preference piles onto the first supervisor until they are balanced."""
    data, supervisors, trainees, category = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=4, sessions=2)
    _explicit_pairs(data, category)
    _policy(data, 'Low preference for the first supervisor', {
        'kind': 'allocation_preference', 'priority': 10, 'supervisor_ids': [supervisors[0]]}, 'advisory', strength='low')
    return data, supervisors, trainees


def test_supervision_balance_takes_no_search_time_from_the_priorities(h, monkeypatch):
    from packages.domain.solver_control import SolverControl
    data, *_ = _strained(h)
    given, solve = [], SolverControl.solve

    def record(control, solver, model, tier):
        given[-1].append((tier, solver.parameters.max_deterministic_time))
        return solve(control, solver, model, tier)
    monkeypatch.setattr(SolverControl, 'solve', record)
    for tiebreak in (False, True):
        given.append([])
        data['generation_options']['supervision_spread_tiebreak'] = tiebreak
        result = cp_sat_generate(data, 15, workers=1, deterministic=True)
        assert result['status'] == 'candidate_feasible'
    without, with_balance = ([row for row in rows if isinstance(row[0], int)] for rows in given)
    assert with_balance == without and without
    assert any(tier == 'pairing' for tier, _ in given[1])


def test_supervision_balance_has_a_short_time_of_its_own_after_a_search_that_used_everything(h, monkeypatch):
    from packages.domain.cp_sat import PAIRING_GRACE_SECONDS
    from packages.domain.solver_control import SolverControl
    data, supervisors, trainees = _strained(h)
    given, solve = [], SolverControl.solve

    def use_everything(control, solver, model, tier):
        if tier == 'pairing':
            given.append(solver.parameters.max_deterministic_time)
        status = solve(control, solver, model, tier)
        if isinstance(tier, int) and control.context['objective_names'][tier] == 'weighted':
            control.last_solve_deterministic_time = 1000
        return status
    monkeypatch.setattr(SolverControl, 'solve', use_everything)
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert _loads(data, result, supervisors, trainees) == [[3, 1], [3, 1]]  # [4, 0] each without it
    assert given and max(given) <= min(PAIRING_GRACE_SECONDS, 15 / 10)


def test_supervision_balance_survives_an_incumbent_without_complete_score_values(h, monkeypatch):
    from packages.domain.solver_control import SolverControl
    data, supervisors, trainees, category = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=4, sessions=1)
    _explicit_pairs(data, category)
    solve = SolverControl.solve
    monkeypatch.setattr(SolverControl, 'solve', lambda control, solver, model, tier:
                        cp_model.UNKNOWN if tier is None else solve(control, solver, model, tier))
    result = cp_sat_generate(data, 10, workers=1)
    [loads] = _loads(data, result, supervisors, trainees)
    assert sum(loads) == 4
    assert not result['optimality_proven']


@pytest.mark.parametrize(('holders', 'before', 'after'), [
    ('ab', (1, 0), None),  # one of two duties: a second would even the shares, but it is an extra duty
    ('aab', (1, 1, 0), 2),  # both duties under one supervisor: one may move to the other
])
def test_supervision_balance_moves_single_supervisor_duties_without_adding_any(holders, before, after):
    """No score objective is passed, as when the weighted stage stopped before proving that extra work costs score."""
    model, sessions, attending, choices, pairings, solution = cp_model.CpModel(), {}, {}, {}, {}, []
    for index, (supervisor, booked) in enumerate(zip(holders, before, strict=True)):
        sid = f's{index}'
        sessions[sid] = {'week': 'week', 'eligible': {supervisor: ['trainee']}}
        attending[sid] = {supervisor, *(['trainee'] if booked else [])}
        choices[sid, supervisor] = model.new_bool_var('')
        choices[sid, 'trainee'] = model.new_bool_var('')
        pairings[sid, 'trainee', supervisor] = model.new_bool_var('')
        model.add(choices[sid, supervisor] == 1)
        model.add(pairings[sid, 'trainee', supervisor] == choices[sid, 'trainee'])
        solution += [1, booked, booked]
    solves = []

    def solve(candidate, stage):
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        assert solver.solve(candidate) == cp_model.OPTIMAL
        solves.append(stage)
        return True, list(solver.response_proto.solution)

    data = {'policies': [], 'shifts': [{'id': sid, 'participants': []} for sid in sessions]}
    _, balanced, _ = balance_supervision(data, sessions, attending, {}, pairings, choices, model=model,
                                         solution=solution, released=[], release_flags=[], protected=[], solve=solve)
    assert solves == ['weekly_supervision_spread_tiebreak']
    duties = [balanced[choices[sid, 'trainee'].index] for sid in sessions]
    pairs = [balanced[pair.index] for pair in pairings.values()]
    assert sum(duties) == sum(before) and pairs == duties
    if after is not None:
        assert duties[after] == 1  # the only split closer to the supervisors' two sessions and one
