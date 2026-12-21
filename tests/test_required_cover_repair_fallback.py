"""The basic scheduler's required-cover repair keeps its complete, validated rota while trainee places are filled.

In the clinic week the basic scheduler's proposal leaves trainee 0 out (made certain here by dropping their places
from its real proposal), so it repairs required cover with CP-SAT. Filling trainee places by rank is optional work
after that repair. A third supervisor in the first clinic A session leaves one of its first
places unfillable, so the clinic A place stage cannot stop at its bound without a native solve. Each case stops or starves that work at a different point, with a fake
generation clock or a scripted solve, and compares the result with the first repair: assignments, gaps, validation
and receipts. Before the fallback, expiry during a place stage discarded the repair and kept the partial greedy rota.
"""
import threading
from copy import deepcopy
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import pytest
from ortools.sat.python import cp_model

from packages.domain import cp_sat, generation
from packages.domain.candidate_evidence import candidate_eligible
from packages.domain.solver_control import SolverControl
from packages.domain.validation import evaluate
from tests.golden_checks import place, shift
from tests.scheduler_departments import apply
from tests.test_distinct_supervisor_acceptance import clinic_week
from tests.test_weekly_rounds import supervision  # noqa: F401  (module fixture shared with weekly rounds)
from tests.golden_atlas import trainee_place_repair_trial
from tests.test_golden_scenarios import golden_case  # noqa: F401  (session fixture: compiled golden scenarios)

UNFINISHED = 'Search time expired. The complete validated rota is retained; score optimization is unfinished.'
PLACE_STAGES = ['fill:trainee_places:30', 'fill:trainee_places:10']


def week_with_extra_supervisor(supervision):  # noqa: F811
    data, supervisors, trainees, duties = clinic_week(supervision, 'first_places')
    extra = str(uuid5(NAMESPACE_URL, 'issue-3665:third-supervisor'))
    data['people'][extra] = {**data['people'][supervisors[0]], 'id': extra, 'display_name': 'Synthetic supervisor 5'}
    for key in ('memberships', 'grants', 'eligibilities'):
        rows = [row for row in data[key] if row['person_id'] == supervisors[0]]
        data[key].extend({**row, 'id': str(uuid5(NAMESPACE_URL, f'{extra}:{key}:{index}')), 'person_id': extra}
                         for index, row in enumerate(rows))
    first = duties[0]
    shift(data, first)['type_snapshot']['definition']['requirements'][0].update(minimum=5, maximum=5)
    place(data, first, [{'person_id': pid, 'participation': 'supervisor', 'fixed': True}
                        for pid in (*supervisors[:2], extra)])
    assert {p['person_id'] for p in shift(data, first)['participants']
            if p['fixed'] and p['participation'] == 'supervisor'} == {*supervisors[:2], extra}
    return data, supervisors, trainees, duties, extra


@pytest.fixture
def week(supervision, monkeypatch):  # noqa: F811
    data, _, trainees, duties, extra = week_with_extra_supervisor(supervision)
    # The extra supervisor is needed only on day one. On day two they could take a trainee's seat in clinic B,
    # which the earlier objective would then keep, leaving only three first places across the two B sessions.
    day_two = shift(data, duties[2])
    data['availability'].append({'id': str(uuid5(NAMESPACE_URL, f'{extra}:day-two')), 'person_id': extra,
                                 'kind': 'recorded_leave', 'start': day_two['start'], 'end': day_two['end']})
    assert candidate_eligible(data, extra, shift(data, duties[0]))
    assert all(not candidate_eligible(data, extra, shift(data, sid)) for sid in duties[2:])
    # Trainee 0 may work only in clinic A, beside supervisor 0. Whether the basic scheduler places them depends on the
    # order of random ids, so its proposal always leaves them out, and required places stay open for the repair.
    proposal = generation._generate_with_redistribution(data, 10)
    kept = [row for row in proposal['additions'] if row['participant']['person_id'] != trainees[0]]
    stranded = {**proposal, 'additions': kept, 'status': 'candidate_with_gaps',
                'validation': evaluate(apply(data, {**proposal, 'additions': kept}))}
    assert 0 < generation.deficit_score(stranded['validation'])[0] <= 4  # within the repair's reach
    monkeypatch.setattr(generation, '_generate_with_redistribution', lambda *_, **__: deepcopy(stranded))
    return data


@pytest.fixture
def repair_calls(monkeypatch):
    """Every required-cover repair solve, in order, with whether it fills trainee places."""
    calls = []
    original = cp_sat.generate

    def spy(snapshot, *args, **kwargs):
        row = {'places': '_repair_first_stage_bound' in snapshot}
        calls.append(row)
        result = original(snapshot, *args, **kwargs)
        row['result'] = deepcopy(result)  # the caller keeps and edits its own copy
        return result

    monkeypatch.setattr(cp_sat, 'generate', spy)
    return calls


def solve_hook(monkeypatch, *, before=None, after=None):
    """Run `before(tier)` ahead of each native solve and `after(tier, status)` behind it; either may return a status
    that replaces the solve. Returns the tiers solved, in order."""
    original = SolverControl.solve
    tiers = []

    def solve(control, solver, model, tier):
        tiers.append(tier)
        if before is not None and (status := before(tier)) is not None:
            # As a native solve would, record no search time and no stop reason for this attempt.
            control.last_solve_deterministic_time, control.last_search_stop_reason = 0.0, None
            return status
        status = original(control, solver, model, tier)
        if after is not None and (replaced := after(tier, status)) is not None:
            return replaced
        return status

    monkeypatch.setattr(SolverControl, 'solve', solve)
    return tiers


def fake_clock(monkeypatch):
    """The generation clock, which jumps past every deadline once `expire()` is called."""
    import time

    state = {'offset': 0.0}
    monkeypatch.setattr(generation, 'time', SimpleNamespace(monotonic=lambda: time.monotonic() + state['offset']))
    return lambda: state.update(offset=10_000.0)


def links(result):
    return sorted((row['shift_id'], row['participant']['person_id'], row['participant'].get('supervisor_person_id'))
                  for row in result['additions'])


def first_repair(calls):
    """The validated required-cover repair, before any trainee place was filled."""
    first = calls[0]
    assert not first['places'] and first['result']['status'] == 'candidate_feasible', first['result'].get('status')
    assert first['result']['validation']['valid']
    return first['result']


def assert_first_kept(result, first, reason, status='candidate_feasible'):
    """The result is the first repair: the same assignments, no gaps, the same validation and its own receipts."""
    assert result['status'] == status
    assert links(result) == links(first) and len(links(first)) == 8
    assert [row['assignment_id'] for row in result['removals']] == [row['assignment_id'] for row in first['removals']]
    assert result['unmet_requirements'] == []
    assert result['validation'] == first['validation']
    repair = result['required_cover_repair']
    for key in ('stop_reason', 'search_stop', 'first_solution_seconds'):
        assert repair.get(key) == first.get(key), key
    places = repair['trainee_places']
    assert places['applied'] is False and places['reason'] == reason, places
    return places


@pytest.mark.parametrize('when', ['entering', 'after'])
def test_expiry_in_a_place_stage_keeps_the_first_repair(week, repair_calls, monkeypatch, when):
    """The deadline passes as the first trainee-place solve starts, or just after it returns OPTIMAL."""
    expire = fake_clock(monkeypatch)
    tiers = solve_hook(monkeypatch, before=lambda tier: expire() if when == 'entering' and tier == 1 else None,
                       after=lambda tier, status: expire() if when == 'after' and tier == 1 else None)
    result = generation.generate(week, 10, deterministic=True)
    assert 1 in tiers
    first = first_repair(repair_calls)
    places = assert_first_kept(result, first, 'time_limit')
    assert result['solver_status'] == 'FEASIBLE' and result['message'] == UNFINISHED
    # The interrupted search returns no proposal; nothing from it reaches the result.
    assert places['status'] == 'cancelled' and places['solver_status'] == 'UNKNOWN'
    assert places['stages'] == [{'name': name, 'search_status': 'UNFINISHED'} for name in PLACE_STAGES]
    assert 'places' not in places and 'ranked_trainee_places' not in result


def test_no_time_left_for_places_keeps_the_first_repair_without_searching(week, repair_calls, monkeypatch):
    """The first repair's own checks used the time to the deadline: the place search never starts."""
    expire = fake_clock(monkeypatch)
    original = cp_sat.generate

    def first_then_expire(snapshot, *args, **kwargs):
        result = original(snapshot, *args, **kwargs)
        expire()
        return result

    monkeypatch.setattr(cp_sat, 'generate', first_then_expire)
    result = generation.generate(week, 10, deterministic=True)
    first = first_repair(repair_calls)
    assert len(repair_calls) == 1
    places = assert_first_kept(result, first, 'no_time')
    assert places['status'] == 'not_run' and places['stages'] == []
    assert result['message'] == UNFINISHED


@pytest.mark.parametrize('unranked', ['no_place_rule', 'zero_preference_weight'])
def test_no_ranked_places_cannot_expire_after_required_cover(week, repair_calls, monkeypatch, unranked):
    """The last check of the required repair uses the remaining budget. There is no place stage to time out."""
    if unranked == 'no_place_rule':
        for line in week['policies'][0]['definition']['rule']['lines']:
            line.pop('settings')  # Ordinary clinic priorities, without first places.
    else:
        week['generation_options'] = {'allocation_order': 'weighted', 'scoring': {'weights': {'preferences': 0}}}

    def clock():
        return 11 if repair_calls and 'result' in repair_calls[0] else 0

    monkeypatch.setattr(generation, 'time', SimpleNamespace(monotonic=clock))
    result = generation.generate(week, 10, deterministic=True)
    first = first_repair(repair_calls)
    assert len(repair_calls) == 1
    assert result['status'] == 'candidate_feasible' and result['unmet_requirements'] == []
    assert links(result) == links(first) and result['validation'] == first['validation']
    repair = result['required_cover_repair']
    assert repair['solver_status'] == first['solver_status'] and repair['search_stop'] == first['search_stop']
    assert 'trainee_places' not in repair, repair
    assert result.get('message') == first.get('message') and 'expired' not in result.get('message', '')


@pytest.mark.parametrize('ordinal', [5, 3], ids=['undersized', 'eligible_but_unfilled'])
def test_only_an_actual_place_stage_can_run_out_of_time(week, repair_calls, monkeypatch, ordinal):
    """Four trainees can supply a third but never a fifth candidate for one supervisor. Neither place is filled."""
    for line in week['policies'][0]['definition']['rule']['lines']:
        line['settings']['allocation_preference'] = {'trainee_place': ordinal}

    def clock():
        return 10 if repair_calls and 'result' in repair_calls[0] else 0

    monkeypatch.setattr(generation, 'time', SimpleNamespace(monotonic=clock))
    result = generation.generate(week, 10, deterministic=True)
    first = first_repair(repair_calls)
    assert len(repair_calls) == 1
    assert result['status'] == 'candidate_feasible' and result['unmet_requirements'] == []
    assert links(result) == links(first) and result['validation'] == first['validation']
    repair = result['required_cover_repair']
    assert repair['solver_status'] == first['solver_status'] and repair['search_stop'] == first['search_stop']
    assert sorted((r['rank'], r['trainee_place'], r['filled']) for r in first['validation']['trainee_places']) == [
        (10, ordinal, 0), (30, ordinal, 0)]
    if ordinal == 5:
        assert 'trainee_places' not in repair, repair.get('trainee_places')
        assert result.get('message') == first.get('message') and 'expired' not in result.get('message', '')
    else:
        assert repair['trainee_places']['reason'] == 'no_time'
        assert result['message'] == UNFINISHED


def test_zero_fill_share_still_skips_places_when_the_first_repair_uses_the_budget(week, repair_calls, monkeypatch):
    """The repair finishes at the deadline. A disabled place search cannot run out of time."""
    week['generation_options'] = {**week.get('generation_options', {}), 'fill_tier_time_share': 0}

    def clock():
        return 10 if repair_calls and 'result' in repair_calls[0] else 0

    monkeypatch.setattr(generation, 'time', SimpleNamespace(monotonic=clock))
    result = generation.generate(week, 10, deterministic=True)
    first = first_repair(repair_calls)
    assert len(repair_calls) == 1
    places = assert_first_kept(result, first, 'no_fill_time')
    assert places == {'applied': False, 'reason': 'no_fill_time'}
    assert result['required_cover_repair']['solver_status'] == first['solver_status']
    assert result.get('message') == first.get('message') and 'expired' not in result.get('message', '')


def test_zero_fill_share_skips_places_by_configuration(week, repair_calls):
    """No fill time is configured: a setting, not an expiry, so no time-expired message."""
    week['generation_options'] = {**week.get('generation_options', {}), 'fill_tier_time_share': 0}
    result = generation.generate(week, 10, deterministic=True)
    first = first_repair(repair_calls)
    assert [call['places'] for call in repair_calls] == [False]
    assert result['solver_status'] == result['required_cover_repair']['solver_status'] == first['solver_status']
    places = assert_first_kept(result, first, 'no_fill_time')
    assert places == {'applied': False, 'reason': 'no_fill_time'}
    assert 'message' not in result or 'expired' not in result['message']


def test_direct_place_search_with_zero_fill_share_returns_model_ready(week):
    week['generation_options'] = {**week.get('generation_options', {}), 'fill_tier_time_share': 0}
    result = cp_sat.generate({**week, '_greedy_required_cover': True, '_repair_first_stage_bound': 0},
                             10, workers=1, feasibility_only=True, deterministic=True)
    assert result['status'] == 'model_ready'
    assert result['ranked_trainee_places'] is None
    assert result['optimality_proven'] is False


def test_zero_fill_share_cannot_expire_on_entry_to_a_second_solve(week, repair_calls, monkeypatch):
    """The budget is positive until the spy records entry to a second solve, before its first deadline check."""
    week['generation_options'] = {**week.get('generation_options', {}), 'fill_tier_time_share': 0}

    def clock():
        return 10 if len(repair_calls) > 1 else 0

    monkeypatch.setattr(generation, 'time', SimpleNamespace(monotonic=clock))
    result = generation.generate(week, 10, deterministic=True)
    first = first_repair(repair_calls)
    assert result.get('message') == first.get('message') and 'expired' not in result.get('message', '')
    places = assert_first_kept(result, first, 'no_fill_time')
    assert places == {'applied': False, 'reason': 'no_fill_time'}
    assert [call['places'] for call in repair_calls] == [False]
    assert result['solver_status'] == result['required_cover_repair']['solver_status'] == first['solver_status']


def test_caller_cancellation_after_required_cover_takes_precedence_over_zero_fill_share(week, repair_calls):
    week['generation_options'] = {**week.get('generation_options', {}), 'fill_tier_time_share': 0}

    def cancelled():
        return bool(repair_calls and 'result' in repair_calls[0])

    result = generation.generate(week, 10, cancelled=cancelled, deterministic=True)
    first = first_repair(repair_calls)
    places = assert_first_kept(result, first, 'cancelled', status='cancelled')
    assert [call['places'] for call in repair_calls] == [False]
    assert places['status'] == 'not_run' and places['stages'] == []
    assert result['solver_status'] == result['required_cover_repair']['solver_status'] == first['solver_status']
    assert result['message'] == 'Search cancelled. The complete validated rota is retained; score optimization is unfinished.'


def test_a_place_search_without_a_witness_keeps_the_first_repair(week, repair_calls, monkeypatch):
    """The place search's first stage ends UNKNOWN, with no schedule: the first repair stays."""
    solve_hook(monkeypatch, before=lambda tier: cp_model.UNKNOWN if repair_calls[-1]['places'] and tier == 0 else None)
    result = generation.generate(week, 10, deterministic=True)
    first = first_repair(repair_calls)
    places = assert_first_kept(result, first, 'time_limit')
    assert places['status'] == 'unknown_time_limit' and places['solver_status'] == 'UNKNOWN'
    assert places['stages'] == [{'name': name, 'search_status': 'UNFINISHED'} for name in PLACE_STAGES]


@pytest.mark.parametrize('starved', ['later_unknown', 'exhausted'])
def test_unfinished_place_stages_report_their_own_status(week, repair_calls, monkeypatch, starved):
    """After the place search's first stage, each place solve ends UNKNOWN, or the native search allowance is used up
    with wall time still left. The stages keep
    those statuses, none is called optimal, and the first repair stays unless the place search's own validated proposal
    fills more places with the first stage no worse."""
    def before(tier):
        if not repair_calls[-1]['places'] or tier == 0:
            return None
        if starved == 'later_unknown':
            return cp_model.UNKNOWN
        raise AssertionError('a place stage ran with no search time left')

    def after(tier, status):
        if starved == 'exhausted' and repair_calls[-1]['places'] and tier == 0:
            exhaust.append(True)

    exhaust = []
    original_remaining = SolverControl.remaining
    monkeypatch.setattr(SolverControl, 'remaining',
                        lambda control, reserve=0: 0 if exhaust else original_remaining(control, reserve))
    tiers = solve_hook(monkeypatch, before=before, after=after)
    # Search time is wall-clock seconds here: a deterministic search counts work units, not the remaining allowance.
    result = generation.generate(week, 10, deterministic=starved == 'later_unknown')
    first = first_repair(repair_calls)
    trial = repair_calls[1]['result']
    assert trial['status'] == 'candidate_feasible' and trial['validation']['valid']
    assert (1 in tiers) is (starved == 'later_unknown')
    rows = {row['name']: row for row in trial['objectives']}
    assert [row['name'] for row in trial['objectives']] == ['feasibility', *PLACE_STAGES]
    assert rows['feasibility']['value'] <= next(r['value'] for r in first['objectives'] if r['name'] == 'feasibility')
    expected = 'UNKNOWN' if starved == 'later_unknown' else 'NOT_RUN'
    # Clinic A's stage cannot reach its bound; clinic B's may, proven there without a solve.
    clinic_a, clinic_b = (rows[name] for name in PLACE_STAGES)
    assert clinic_a['search_status'] == expected and not clinic_a['proven_optimal']
    assert clinic_b.get('search_status', 'at_bound') in (expected, 'at_bound')
    assert clinic_b['proven_optimal'] is ('search_status' not in clinic_b)
    assert trial['search_stop']['reason'] == 'time_limit' and trial['stop_reason'] == 'time_limit'
    places = result['required_cover_repair']['trainee_places']
    assert places['stages'] == [{key: row[key] for key in ('name', 'value', 'proven_optimal', 'search_status')
                                 if key in row} for row in (clinic_a, clinic_b)]
    if places['applied']:
        assert links(result) == links(trial)
        first_change = next(row for row in places['places'] if row['filled'] != row['before'])
        assert first_change['filled'] > first_change['before']
    else:
        assert_first_kept(result, first, 'not_improved')
    assert result['status'] == 'candidate_feasible' and result['validation']['valid']


def test_cancel_during_a_place_stage_keeps_the_first_repair_and_reports_cancelled(week, repair_calls, monkeypatch):
    """Cancelling during the optional search is the caller's word: the run is cancelled, with the first repair."""
    stop = threading.Event()
    tiers = solve_hook(monkeypatch, after=lambda tier, status: stop.set() if tier == 1 else None)
    result = generation.generate(week, 10, cancelled=stop.is_set, deterministic=True)
    assert 1 in tiers
    first = first_repair(repair_calls)
    places = assert_first_kept(result, first, 'cancelled', status='cancelled')
    assert result['message'] == 'Search cancelled. The complete validated rota is retained; score optimization is unfinished.'
    assert places['status'] == 'cancelled'


def test_an_uninterrupted_place_search_reports_every_stage(week, repair_calls):
    """With time to finish, both place stages are proven and the receipt names the filled places in rank order."""
    result = generation.generate(week, 10, deterministic=True)
    first = first_repair(repair_calls)
    places = result['required_cover_repair']['trainee_places']
    assert [row['name'] for row in places['stages']] == PLACE_STAGES
    assert places['stages'][0]['search_status'] == 'OPTIMAL'
    assert all(row['proven_optimal'] and row.get('search_status', 'OPTIMAL') == 'OPTIMAL' for row in places['stages'])
    assert [(row['name'], row['filled']) for row in places['places']] == [(name, 4) for name in PLACE_STAGES]
    if not places['applied']:
        assert_first_kept(result, first, 'not_improved')
    assert result['status'] == 'candidate_feasible' and result['validation']['valid']


def test_keeping_an_extra_supervisor_in_clinic_b_leaves_three_first_places(supervision, repair_calls, monkeypatch):  # noqa: F811
    """Keep the earlier objective's seven suggestions, including the extra supervisor in B on day two."""
    data, (s0, s1, s2, s3), (t0, t1, t2, t3), (a1, b1, a2, b2), extra = week_with_extra_supervisor(supervision)
    assert candidate_eligible(data, extra, shift(data, b2))
    # Pin the stranded proposal independently of candidate order. Only T0's place in A on day one is missing.
    scratch = deepcopy(data)
    additions = []
    for sid, pairs in ((a1, [(t1, extra)]), (b1, [(t2, s2), (t3, s3)]),
                       (a2, [(t2, s0), (t3, s1)]), (b2, [(t1, s3)])):
        people = [{'person_id': pid, 'participation': 'trainee', 'supervisor_person_id': supervisor}
                  for pid, supervisor in pairs]
        if sid == b2:
            people.append({'person_id': extra, 'participation': 'supervisor'})
        place(scratch, sid, people)
        additions.extend({'shift_id': sid, 'participant': p} for p in shift(scratch, sid)['participants'])
    stranded = {'status': 'candidate_with_gaps', 'additions': additions, 'removals': []}
    stranded['validation'] = evaluate(apply(data, stranded))
    assert generation.deficit_score(stranded['validation'])[0] == 1
    monkeypatch.setattr(generation, '_generate_with_redistribution', lambda *_, **__: deepcopy(stranded))

    result = generation.generate(data, 10, deterministic=True)
    first = first_repair(repair_calls)
    assert [call['places'] for call in repair_calls] == [False, True]
    search = repair_calls[1]['result']
    assert feasibility_value(first) == feasibility_value(search) == 1
    assert result['status'] == 'candidate_feasible' and result['unmet_requirements'] == []
    draft = apply(data, result)
    checked = evaluate(draft)
    assert checked['valid'] and result['validation']['valid']
    assert generation._proposal_placements(data, result) == generation._proposal_placements(data, stranded) | {(a1, t0)}
    assert any(p['person_id'] == extra and p['participation'] == 'supervisor'
               for p in shift(draft, b2)['participants'])
    # Count distinct occupied supervisor places from the applied assignments, independently of both reports.
    counts = [len({p['supervisor_person_id'] for p in shift(draft, sid)['participants']
                   if p['participation'] == 'trainee' and p.get('supervisor_person_id')}) for sid in (a1, a2, b1, b2)]
    assert counts == [2, 2, 2, 1]
    assert {row['rank']: row['filled'] for row in checked['trainee_places']} == {30: 4, 10: 3}
    repair = result['required_cover_repair']
    places = repair['trainee_places']
    selected = search if places['applied'] else first
    assert repair['moved'] == 0 and repair['solver_status'] == selected['solver_status']
    assert places['solver_status'] == search['solver_status'] in SOLVER_STATUSES
    assert [(row['name'], row['filled']) for row in places['places']] == [(PLACE_STAGES[0], 4), (PLACE_STAGES[1], 3)]
    assert [(row['name'], row['value'], row['search_status']) for row in places['stages']] == [
        (PLACE_STAGES[0], -4, 'OPTIMAL'), (PLACE_STAGES[1], -3, 'OPTIMAL')]
    assert all(row['proven_optimal'] is True for row in places['stages'])


# The golden repair case (A-SPREAD-01): session one has supervisors A (p0) and B (p1), with trainee 4 fixed beside B;
# session two, in another clinic, has B. Each trainee works once a week. Trainee 2 beside A fills a rank-30 first
# place; beside B, a rank-10 first place and B's rank-5 second place. Rank order prefers A; a count prefers B.
RANKED_STAGES = ['fill:trainee_places:40', 'fill:trainee_places:30', 'fill:trainee_places:20',
                 'fill:trainee_places:10', 'fill:trainee_places:5:2']
SOLVER_STATUSES = {'OPTIMAL', 'FEASIBLE'}  # a complete, validated proposal; reported verbatim, never relabelled


def golden_inputs(data, ids, spec):
    """The A-SPREAD-01 snapshot, its ids and expectations, read once from the compiled scenario."""
    return data, ids, spec


@pytest.fixture
def ranked_repair(golden_case, monkeypatch):  # noqa: F811
    """The golden repair case, run by the basic scheduler from a proposal that fills trainee 3's rank-40 place in
    session one first and so strands session two: the required-cover repair moves trainee 3 and adds trainee 2."""
    data, ids, spec = deepcopy(golden_case('A-SPREAD-01', golden_inputs))
    trial, names = trainee_place_repair_trial(data, ids)
    assert generation.effective_engine(trial, 'legacy') == 'legacy'
    one, two, a, b, t2, t3, t4 = (ids[key] for key in ('one', 'two', 'p0', 'p1', 'p2', 'p3', 'p4'))
    scratch = deepcopy(trial)
    place(scratch, one, [{'person_id': t3, 'participation': 'trainee', 'supervisor_person_id': a}])
    stranded, = shift(scratch, one)['participants']
    proposal = {'status': 'candidate_with_gaps', 'additions': [{'shift_id': one, 'participant': stranded}],
                'removals': []}
    proposal['validation'] = evaluate(apply(trial, proposal))
    assert generation._proposal_placements(trial, proposal) == {(one, a), (one, b), (one, t4), (one, t3), (two, b)}
    assert 0 < generation.deficit_score(proposal['validation'])[0] <= 4  # within the repair's reach
    monkeypatch.setattr(generation, '_generate_with_redistribution', lambda *_, **__: deepcopy(proposal))
    return SimpleNamespace(trial=trial, names=names, added=(one, t2), a=a, b=b,
                           expected=spec['expect']['trainee_place_repair']['repair'])


def pinned_first_repair(monkeypatch, case, supervisor):
    """Every repair solve, in order. The first is the real required-cover repair with trainee 2 linked to `supervisor`:
    its placements and first stage stay as solved, and the rota is validated again. Trainee 2 can work only in
    session one, beside A or B, so this fixes which valid repair comes first whatever the solver's own order. The
    place search after it runs unchanged."""
    calls = []
    original = cp_sat.generate

    def spy(snapshot, *args, **kwargs):
        result = original(snapshot, *args, **kwargs)
        places = '_repair_first_stage_bound' in snapshot
        if not places:
            assert not calls and result['status'] == 'candidate_feasible', result.get('status')
            row, = (row for row in result['additions']
                    if (row['shift_id'], row['participant']['person_id']) == case.added)
            row['participant']['supervisor_person_id'] = supervisor
            result['validation'] = evaluate(apply(case.trial, result))
            assert result['validation']['valid']
        calls.append({'places': places, 'result': deepcopy(result)})  # the caller keeps and edits its own copy
        return result

    monkeypatch.setattr(cp_sat, 'generate', spy)
    return calls


def named(names, result):
    """Each proposed link as (session, trainee, supervisor) names."""
    return sorted((names[row['shift_id']], names[row['participant']['person_id']],
                   names.get(row['participant'].get('supervisor_person_id'))) for row in result['additions'])


def ranked_counts(trial, result):
    """Filled ranked places by rank, from validation of the applied proposal."""
    return {str(row['rank']): row['filled'] for row in evaluate(apply(trial, result))['trainee_places']}


def feasibility_value(result):
    return next(row['value'] for row in result['objectives'] if row['name'] == 'feasibility')


def assert_place_search(case, calls):
    """Two real solves, in order: the first repair, then a complete, valid place search held to its first stage and
    proven at every ranked stage. Returns both results."""
    assert [call['places'] for call in calls] == [False, True]
    first, search = (call['result'] for call in calls)
    assert search['status'] == 'candidate_feasible' and search['validation']['valid'], search.get('status')
    assert evaluate(apply(case.trial, search))['valid']
    assert feasibility_value(search) <= feasibility_value(first)
    assert first['solver_status'] in SOLVER_STATUSES and search['solver_status'] in SOLVER_STATUSES
    assert named(case.names, search) == [tuple(row) for row in case.expected['links']]
    assert ranked_counts(case.trial, search) == case.expected['ranked_places']
    return first, search


def assert_place_receipt(result, search, *, applied, places):
    """The repair receipt: one greedy suggestion moved, the place search's own statuses, every ranked stage proven
    in rank order, and the filled places compared in that order."""
    repair = result['required_cover_repair']
    assert repair['moved'] == 1
    assert any('The repair moved 1 greedy suggestion.' in warning for warning in result['warnings'])
    receipt = repair['trainee_places']
    assert receipt['applied'] is applied
    assert receipt['status'] == 'candidate_feasible' and receipt['solver_status'] == search['solver_status']
    assert [row['name'] for row in receipt['stages']] == RANKED_STAGES
    assert all(row['proven_optimal'] and row.get('search_status', 'OPTIMAL') == 'OPTIMAL'
               for row in receipt['stages']), receipt['stages']
    assert receipt['places'] == [{'name': name, 'filled': filled, 'before': before}
                                 for name, filled, before in places]
    assert result['status'] == 'candidate_feasible' and result['validation']['valid']
    assert result['unmet_requirements'] == []
    assert 'ranked_trainee_places' not in result and 'expired' not in result.get('message', '')
    return repair, receipt


def test_a_valid_repair_filling_lower_ranks_is_replaced_in_rank_order(ranked_repair, monkeypatch):
    """The first repair links trainee 2 to B: three places, at ranks 20, 10 and 5. The basic scheduler's place search
    links them to A: two places, at ranks 30 and 20. The first difference in rank order is rank 30, so the search's
    proposal replaces the first repair, though it fills fewer places."""
    case = ranked_repair
    calls = pinned_first_repair(monkeypatch, case, case.b)
    result = generation.generate(case.trial, 30, deterministic=True)
    first, search = assert_place_search(case, calls)
    assert named(case.names, first) == [('one', 'p2', 'p1'), ('two', 'p3', 'p1')]
    assert ranked_counts(case.trial, first) == {'40': 0, '30': 0, '20': 1, '10': 1, '5': 1}
    assert sum(ranked_counts(case.trial, first).values()) == case.expected['places_filled']['p1']
    assert sum(ranked_counts(case.trial, result).values()) == case.expected['places_filled']['p0']

    repair, receipt = assert_place_receipt(result, search, applied=True, places=[
        ('fill:trainee_places:30', 1, 0), ('fill:trainee_places:20', 1, 1),
        ('fill:trainee_places:10', 0, 1), ('fill:trainee_places:5:2', 0, 1)])
    assert 'reason' not in receipt
    assert links(result) == links(search) != links(first)
    assert named(case.names, result) == [tuple(row) for row in case.expected['links']]
    assert ranked_counts(case.trial, result) == case.expected['ranked_places']
    assert result['validation'] == search['validation']
    assert feasibility_value(result) == feasibility_value(search) <= feasibility_value(first)
    assert result['solver_status'] == repair['solver_status'] == search['solver_status']


def test_a_valid_repair_already_in_rank_order_is_kept_as_not_improved(ranked_repair, monkeypatch):
    """The first repair links trainee 2 to A. The place search finds the same places, so it fills none more at any
    rank and the first repair stays, with its own validation and statuses."""
    case = ranked_repair
    calls = pinned_first_repair(monkeypatch, case, case.a)
    result = generation.generate(case.trial, 30, deterministic=True)
    first, search = assert_place_search(case, calls)
    assert named(case.names, first) == [tuple(row) for row in case.expected['links']]
    assert ranked_counts(case.trial, first) == case.expected['ranked_places']

    repair, receipt = assert_place_receipt(result, search, applied=False, places=[
        ('fill:trainee_places:30', 1, 1), ('fill:trainee_places:20', 1, 1)])
    assert receipt['reason'] == 'not_improved'
    assert links(result) == links(first)
    assert [row['assignment_id'] for row in result['removals']] == [row['assignment_id'] for row in first['removals']]
    assert result['validation'] == first['validation']
    assert feasibility_value(result) == feasibility_value(first)
    assert result['solver_status'] == repair['solver_status'] == first['solver_status']
