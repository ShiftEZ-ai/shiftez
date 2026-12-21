"""Owner acceptance: trainees take distinct supervisors where feasible, in both schedulers and in the validator.

Each case runs the scheduler (basic and CP-SAT), applies its draft independently, and checks the validator on that
draft and on a hand-built matching. A headcount alone proves nothing: the validator must call the hand-built optimum
proven and a hand-built repeat avoidable, and every repeat the schedulers keep must have a reason.
"""
from copy import deepcopy
from uuid import uuid4

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain import cp_sat, generation
from packages.domain.solver_control import SolverControl
from packages.domain.validation import evaluate
from tests.golden_checks import feasible, place
from tests.golden_safety import policy
from tests.test_weekly_rounds import supervision, weekly  # noqa: F401  (module fixture shared with weekly rounds)


def first_places(lines):
    """The advisory per-session first trainee places instead of strict weekly rounds, on every line."""
    for line in lines:
        line['numbers']['session_priority']['level'] = 'medium'
        line['settings'] = {'allocation_preference': {'first_trainee_places': True}}


def trainee(duty, pid, supervisor, **fields):
    """A trainee linked to `supervisor` in `duty`, built by hand (not by a scheduler)."""
    return {**duty['participants'][0], 'id': str(uuid4()), 'person_id': pid, 'participation': 'trainee',
            'supervisor_person_id': supervisor, 'fixed': False, **fields}


def solve(data, mode):
    """Both schedulers on the same snapshot, which they never change. Strict weekly rounds always run the full solver:
    the basic scheduler hands them to CP-SAT, whose status is reported verbatim."""
    original = deepcopy(data)
    results = {'generation': generation.generate(data, 10, deterministic=True),
               'cp_sat': cp_sat.generate(data, 10, deterministic=True)}
    assert data == original
    for result in results.values():
        assert result['status'] == 'candidate_feasible', result
    assert results['cp_sat']['solver_status'] == 'OPTIMAL', results['cp_sat']
    if mode == 'strict_weekly':
        assert results['generation']['solver_status'] == 'OPTIMAL'
        assert links(results['generation']) == links(results['cp_sat'])
    return results


def links(result):
    """Proposed links: (session, trainee) -> supervisor."""
    return {(row['shift_id'], row['participant']['person_id']): row['participant'].get('supervisor_person_id')
            for row in result['additions']}


def allocation(report):
    """Weekly loads, zero loads and the reason for each repeat, read from the validator's weekly report.

    A repeat is explained by a protected link (a required attachment or a fixed link) on each of its places, or by
    having no spare first place left: no eligible supervisor with an opportunity is still at zero.
    """
    cells = {cell['supervisor_person_id']: cell for cell in report['supervisors']}
    loads = {pid: len(cell['links']) for pid, cell in cells.items()}
    spare = [pid for pid, load in loads.items() if not load and cells[pid]['opportunities']]
    repeats = {}
    for pid, load in loads.items():
        if load > 1:
            reasons = {link['reason'] for link in cells[pid]['links']}
            repeats[pid] = (reasons.pop() if len(reasons) == 1 and None not in reasons
                            else 'no_spare_first_place' if not spare else 'unexplained')
    excluded = {row['supervisor_person_id']: row['reasons'] for row in report['excluded']}
    return {'loads': loads, 'zero': sorted(spare) + sorted(excluded), 'repeats': repeats, 'excluded': excluded}


def credited(supervision, holders, start, mode):  # noqa: F811
    """Two trainees to place beside `holders` eligible supervisors, after one supervisor is already credited: by a
    fixed link in the same session, or by a link in a locked earlier session of the same week."""
    days, pool = (1, 2) if start == 'session' else (2, 3)
    data, supervisors, trainees = weekly(supervision, 2, holders, days=days, pool=pool)
    *earlier, duty = data['shifts']
    if earlier:
        [earlier] = earlier
        earlier['type_snapshot']['definition']['requirements'][0].update(minimum=holders + 1, maximum=holders + 1)
        earlier['participants'].append(trainee(earlier, trainees[0], supervisors[0]))
        earlier['locked'] = True
        data['generation_session_ids'] = [duty['id']]
    else:
        duty['participants'].append(trainee(duty, trainees[0], supervisors[0], fixed=True))
    if mode == 'first_places':
        first_places(data['policies'][0]['definition']['rule']['lines'])
    return data, supervisors, trainees[1:], duty['id']


def errors(check):
    return {f['code'] for f in check['findings'] if f['severity'] == 'error'}


def filled(check):
    return sum(row['filled'] for row in check['trainee_places'])


def with_links(data, sid, pairs):
    draft = deepcopy(data)
    duty = next(s for s in draft['shifts'] if s['id'] == sid)
    duty['participants'].extend(trainee(duty, pid, supervisor) for pid, supervisor in pairs)
    return draft


def session_supervisors(draft, sid):
    duty = next(s for s in draft['shifts'] if s['id'] == sid)
    return [p['supervisor_person_id'] for p in duty['participants'] if p['participation'] == 'trainee']


@pytest.mark.parametrize('mode', ['strict_weekly', 'first_places'])
@pytest.mark.parametrize('start', ['session', 'earlier_session'])
@pytest.mark.parametrize('holders', [4, 2], ids=['four_supervisors', 'two_supervisors'])
def test_two_trainees_take_distinct_supervisors_after_one_is_credited(supervision, holders, start, mode):  # noqa: F811
    data, supervisors, open_trainees, sid = credited(supervision, holders, start, mode)
    # Hand-built optimum: each open trainee with a supervisor not yet credited, the credited one only once none is left.
    spare = supervisors[1:] + supervisors[:1]
    optimum = with_links(data, sid, zip(open_trainees, spare))
    # Hand-built repeat: every open trainee on the credited supervisor while others are free.
    repeat = with_links(data, sid, [(pid, supervisors[0]) for pid in open_trainees])
    # Weekly loads after a credit in this session or earlier in the week, both legal and the first proven best.
    expected_loads = {('session', 4): [0, 0, 1, 1], ('session', 2): [1, 1],
                      ('earlier_session', 4): [0, 1, 1, 1], ('earlier_session', 2): [1, 2]}[start, holders]
    for draft, best in ((optimum, True), (repeat, False)):
        check = evaluate(draft)
        if mode == 'strict_weekly':
            assert check['weekly_rounds']['decision'] == ('proven' if best else 'avoidable'), check['weekly_rounds']
            # Mandatory strict rounds make the avoidable repeat the draft's only error.
            assert errors(check) == (set() if best else {'WEEKLY_TRAINEE_ROUNDS'}), errors(check)
        else:
            assert errors(check) == set() and not check.get('weekly_rounds'), errors(check)
    witness = evaluate(optimum)
    if mode == 'first_places':
        # The validator credits the optimum with one more filled first place than the repeat.
        assert filled(witness) == filled(evaluate(repeat)) + 1 == len(open_trainees) + 1
    for engine, result in solve(data, mode).items():
        proposed = links(result)
        if mode == 'strict_weekly' or start == 'session':
            # Strict rounds also reach distinct trainees across the week.
            assert {pid for _, pid in proposed} == set(open_trainees), (engine, proposed)
        draft = feasible(data, result)
        check = evaluate(draft)
        chosen = session_supervisors(draft, sid)
        # Two trainees in the session: two distinct supervisors, both of whom sit in it.
        assert len(chosen) == 2 and len(set(chosen)) == 2 and set(chosen) <= set(supervisors), (engine, chosen)
        if mode == 'first_places':
            assert check['trainee_places'] == witness['trainee_places'], engine
            continue
        report = check['weekly_rounds']
        assert report['decision'] == 'proven' and report['reason'] == 'OPTIMAL', (engine, report)
        found, hand_built = allocation(report), allocation(witness['weekly_rounds'])
        assert sorted(found['loads'].values()) == sorted(hand_built['loads'].values()) == expected_loads, engine
        # A supervisor who is not yet credited takes every new trainee while one is left.
        if holders == 4:
            assert supervisors[0] not in proposed.values(), (engine, proposed)
        # Zero loads only when the trainees run out; a repeat only when no first place is left.
        assert len(found['zero']) == expected_loads.count(0)
        assert found['repeats'] == ({supervisors[0]: 'no_spare_first_place'} if 2 in expected_loads else {}), engine
        credit = next(cell for cell in report['supervisors'] if cell['supervisor_person_id'] == supervisors[0])
        assert {link['reason'] for link in credit['links']} >= {'fixed'}


def clinic_week(supervision, mode):  # noqa: F811
    """Two days, each with a high-priority clinic A (supervisors 0 and 1) and a lower-priority clinic B (supervisors 2
    and 3) at the same time. Every session takes exactly two trainees, so all four trainees work both days. Trainee 0
    is forced to pair with supervisor 0 (a required attachment) and only works in clinic A; trainee 1 is restricted:
    supervisor 2 may supervise only another rank."""
    data, supervisors, trainees = weekly(supervision, 2, 4, days=2, pool=4)
    original, ids = supervision
    s0, s1, s2, s3 = supervisors
    t0, t1, t2, t3 = trainees
    [line] = data['policies'][0]['definition']['rule']['lines']
    first = data['shifts'][0]
    [clinic_a] = first['service_ids']
    clinic_b, room = str(uuid4()), str(uuid4())
    data['services'][clinic_b] = {**data['services'][clinic_a], 'id': clinic_b}
    data['locations'][room] = {**data['locations'][first['location_id']], 'id': room}
    data['eligibilities'].extend([{**row, 'id': str(uuid4()), 'service_id': clinic_b} for row in data['eligibilities']
                                  if row['service_id'] == clinic_a and row['person_id'] != t0])
    duties = []
    for day in data['shifts']:
        duties += [day, {**deepcopy(day), 'id': str(uuid4()), 'service_ids': [clinic_b], 'location_id': room}]
    data['shifts'] = duties
    data['focus_ids'] = [s['id'] for s in duties]
    for definition in [data['types'][first['assignment_type_id']]['definition'],
                       *(s['type_snapshot']['definition'] for s in duties)]:
        definition['requirements'][0].update(minimum=4, maximum=4)
    for duty, staff in zip(duties, [(s0, s1), (s2, s3)] * 2, strict=True):
        place(data, duty['id'], [{'person_id': pid, 'participation': 'supervisor', 'fixed': True} for pid in staff])
    lines = [{**deepcopy(line), 'id': str(uuid4()), 'where': {'conditions': [{'field': 'service_ids', 'values': [c]}]},
              'numbers': {'session_priority': {'value': priority, 'level': 'mandatory'}}}
             for c, priority in ((clinic_a, 30), (clinic_b, 10))]
    if mode == 'first_places':
        first_places(lines)
    data['policies'][0]['definition']['rule']['lines'] = lines
    data['mentorships'] = [{'id': str(uuid4()), 'person_id': t0, 'mentor_id': s0, 'strength': 'required',
                            'starts_on': '2027-01-01', 'active': True}]
    other_rank = str(uuid4())
    data['categories'][other_rank] = {**data['categories'][ids['trainee_rank']], 'id': other_rank}
    for pid in (t0, t2, t3):
        row = next(m for m in data['memberships'] if m['person_id'] == pid)
        data['memberships'].append({**row, 'id': str(uuid4()), 'category_id': other_rank})
    limit = PolicyDefinition.model_validate({'severity': 'mandatory', 'scope': {'person_id': s2}, 'rule': {
        'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [other_rank]}})
    data['policies'].append({**policy(original, ids['spread']), 'id': str(uuid4()), 'kind': 'supervision_limit',
                             'definition': limit.model_dump(mode='json')})
    return data, supervisors, trainees, [s['id'] for s in duties]


@pytest.mark.parametrize('mode', ['strict_weekly', 'first_places'])
def test_week_with_clinic_priorities_a_restricted_trainee_and_a_forced_pair(supervision, mode, monkeypatch):  # noqa: F811
    data, (s0, s1, s2, s3), (t0, t1, t2, t3), (a1, b1, a2, b2) = clinic_week(supervision, mode)

    def hand_built(plan):
        draft = deepcopy(data)
        for sid, pairs in plan.items():
            duty = next(s for s in draft['shifts'] if s['id'] == sid)
            duty['participants'].extend(trainee(duty, pid, supervisor) for pid, supervisor in pairs)
        return draft

    # Seven distinct links: the forced pair repeats; no other pair needs to.
    optimum = hand_built({a1: [(t0, s0), (t1, s1)], b1: [(t2, s2), (t3, s3)],
                          a2: [(t0, s0), (t2, s1)], b2: [(t3, s2), (t1, s3)]})
    # The same loads, but trainee 1 meets supervisor 1 twice although supervisor 3 was free for them.
    repeat = hand_built({a1: [(t0, s0), (t1, s1)], b1: [(t2, s2), (t3, s3)],
                         a2: [(t0, s0), (t1, s1)], b2: [(t3, s2), (t2, s3)]})
    witness = evaluate(optimum)
    assert errors(witness) == set(), errors(witness)
    if mode == 'strict_weekly':
        assert witness['weekly_rounds']['decision'] == 'proven', witness['weekly_rounds']
        check = evaluate(repeat)
        assert check['weekly_rounds']['decision'] == 'avoidable' and errors(check) == {'WEEKLY_TRAINEE_ROUNDS'}
    else:
        assert errors(evaluate(repeat)) == set()
    # Trainee 1 with supervisor 2 breaks the mandatory restriction.
    barred = hand_built({a1: [(t0, s0), (t2, s1)], b1: [(t1, s3), (t3, s2)],
                         a2: [(t0, s0), (t3, s1)], b2: [(t1, s2), (t2, s3)]})
    assert [(f['code'], f['severity'], f['shift_id']) for f in evaluate(barred)['findings']
            if f['person_id'] == t1 and f['code'] == 'SUPERVISION_RANK'] == [('SUPERVISION_RANK', 'error', b2)]

    names = {pid: name for name, pid in zip(('s0', 's1', 's2', 's3', 't0', 't1', 't2', 't3', 'a1', 'b1', 'a2', 'b2'),
                                            (s0, s1, s2, s3, t0, t1, t2, t3, a1, b1, a2, b2))}
    place_stages = ['fill:trainee_places:30', 'fill:trainee_places:10']
    native = {name: [] for name in ['feasibility', *place_stages]}
    original = SolverControl.solve

    def record_search(control, solver, model, tier):
        status = original(control, solver, model, tier)
        objectives = control.context.get('objective_names')
        if objectives == list(native) and isinstance(tier, int):
            native[objectives[tier]].append(solver.status_name(status))
        return status

    if mode == 'first_places':
        monkeypatch.setattr(SolverControl, 'solve', record_search)
    for engine, result in solve(data, mode).items():
        proposed = links(result)
        shown = sorted((names[sid], names[pid], names.get(sup)) for (sid, pid), sup in proposed.items())
        # Every engine keeps every hard limit: all eight places, the forced pair, the restriction.
        assert len(shown) == 8, (engine, shown)
        draft = feasible(data, result)
        check = evaluate(draft)
        assert {k: v for k, v in proposed.items() if k[1] == t0} == {(a1, t0): s0, (a2, t0): s0}, (engine, shown)
        assert all(v != s2 for k, v in proposed.items() if k[1] == t1), (engine, shown)
        if mode == 'first_places' and engine == 'generation':
            # The basic scheduler fills clinic A (priority 30) first and strands trainee 0, who may work only there, so
            # its CP-SAT required-cover repair completes the week. A separate search then fills trainee places by
            # rank, holding the repair's earlier objective at its value or better; it replaces the validated repair
            # only when it fills more places. Before, the repair's links were any legal ones.
            repair = result['required_cover_repair']
            assert repair['solver_status'] in ('OPTIMAL', 'FEASIBLE'), repair
            assert result['algorithm_version'] == generation.ALGORITHM_VERSION
            places = repair['trainee_places']
            assert [row['name'] for row in places['stages']] == place_stages, places
            assert native['feasibility'], native  # The observer saw the place search's own first stage.
            for row, sessions in zip(places['stages'], [(a1, a2), (b1, b2)], strict=True):
                assert row['proven_optimal'] is True, row
                searches = native[row['name']]
                if searches:
                    assert row['search_status'] == 'OPTIMAL' and set(searches) == {'OPTIMAL'}, (row, searches)
                else:
                    # Each clinic has two fixed supervisors per session, each worth at most one first place.
                    # The objective minimizes negative credits. Four distinct occupied cells attain its floor.
                    available = {(d['id'], p['person_id']) for d in data['shifts'] if d['id'] in sessions
                                 for p in d['participants'] if p['participation'] == 'supervisor' and p['fixed']}
                    occupied = {(sid, supervisor) for (sid, _), supervisor in proposed.items() if sid in sessions}
                    assert occupied == available and len(available) == 4, (row, occupied, available)
                    assert 'search_status' not in row and row['value'] == -len(available), row
            assert [(row['name'], row['filled']) for row in places['places']] == [
                ('fill:trainee_places:30', 4), ('fill:trainee_places:10', 4)], places
            assert places['applied'] or places['reason'] == 'not_improved', places
        assert None not in {sup for *_, sup in shown}, (engine, shown)
        for duty in draft['shifts']:
            staff = {p['person_id'] for p in duty['participants'] if p['participation'] == 'supervisor'}
            chosen = [p['supervisor_person_id'] for p in duty['participants'] if p['participation'] == 'trainee']
            # Each session's two trainees take its two distinct supervisors.
            assert sorted(chosen) == sorted(staff), (engine, duty['id'], chosen)
        if mode == 'first_places':
            assert check['trainee_places'] == witness['trainee_places'], engine
            assert sorted((row['rank'], row['filled']) for row in check['trainee_places']) == [(10, 4), (30, 4)]
            continue
        report = check['weekly_rounds']
        assert report['decision'] == 'proven' and report['reason'] == 'OPTIMAL', (engine, report)
        found = allocation(report)
        assert found['loads'] == allocation(witness['weekly_rounds'])['loads'] == dict.fromkeys(
            (s0, s1, s2, s3), 2), engine
        assert found['zero'] == [], engine
        # The forced pair explains supervisor 0's repeat; the others repeat because eight places share four people.
        assert found['repeats'] == {s0: 'required_attachment', s1: 'no_spare_first_place',
                                    s2: 'no_spare_first_place', s3: 'no_spare_first_place'}, engine
        assert len({(pid, supervisor) for (_, pid), supervisor in proposed.items()}) == 7, engine
        cells = {cell['supervisor_person_id']: cell for cell in report['supervisors']}
        # The restriction leaves supervisor 2 fewer opportunities than supervisor 3, never a link with trainee 1.
        assert cells[s2]['opportunities'] < cells[s3]['opportunities'], engine
