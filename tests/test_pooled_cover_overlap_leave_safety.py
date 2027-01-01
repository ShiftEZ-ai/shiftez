"""A typed reason keeps somebody on a duty during leave, but not on two duties at the same time.

A minimum shared by several duties counts the same people as each duty's own staffing and as CP-SAT (#5128).
"""
import copy
import json
from datetime import timedelta

import pytest

from packages.domain import cp_sat, generation, input_manifest, validation
from packages.domain.rule_map import _reach_coverage
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations
from packages.domain.validation_scope import assignment_scope, bounded_assignment_scope
from tests.overlap_rotas import (REASON, book, drawn, drawn_edit, hours, reported, shared, shared_counts, short)
from tests.rota_strategies import CLINIC, participant, policy, snapshot, uid
from tests.test_validation_score_wave2_equivalence import _public, _stamp_previous

P0, P1 = uid('p0'), uid('p1')
D0, D1 = uid('d0'), uid('d1')
SAME_TIME, PARTLY, APART = ('day', 'day'), ('day', 'late'), ('day', 'night')

overlapping = pytest.mark.parametrize('kinds', [SAME_TIME, PARTLY], ids=['same-time', 'partly'])


def rota(kept, *, kinds=SAME_TIME, leave=True, own_minimum=0, rules=None):
    """Two duties on one day. `kept` is (duty, person, reason); P0 is on approved leave all day unless `leave` is off."""
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 2, 'duties': [[0, kind] for kind in kinds],
                     'rules': [], 'leave': [[0, 0], [0, 1]] if leave else [],
                     'cover': {kind: [own_minimum, 2] for kind in kinds}, 'placed': []})
    data['policies'] = [shared(1)] if rules is None else rules
    data['generation_options'] = {'mode': 'fill_gaps'}
    for sid, pid, reason in kept:
        duty = next(row for row in data['shifts'] if row['id'] == sid)
        duty['participants'].append({**participant(sid, pid, duty['start'], duty['end']), 'fixed': True,
                                     'override_reason': reason})
    return data


BOTH = [(D0, P0, REASON), (D1, P0, REASON)]


def errors(data, code, **options):
    return [f for f in finding_observations(evaluate(copy.deepcopy(data), **options))
            if f['code'] == code and f['severity'] == 'error']


def shared_gaps(data):
    return errors(data, 'SCOPED_COVERAGE_GAP')


def solve(data):
    """The people CP-SAT adds, and the finished rota."""
    result = cp_sat.generate(copy.deepcopy(data), 10, deterministic=True)
    assert result['removals'] == [], result
    after = copy.deepcopy(data)
    for duty in after['shifts']:
        duty['participants'] += [row['participant'] for row in result['additions'] if row['shift_id'] == duty['id']]
    return [row['participant']['person_id'] for row in result['additions']], after


def test_shared_minimum_does_not_count_two_bookings_at_the_same_time_during_leave():
    """The example of #5128: check, own staffing and CP-SAT all count nobody."""
    data = rota(BOTH)
    [gap] = shared_gaps(data)
    assert (gap['detail']['required'], gap['detail']['available']) == (1, 0)
    assert set(gap['detail']['affected_shift_ids']) == {D0, D1}

    own = errors(rota(BOTH, own_minimum=1, rules=[]), 'COVERAGE_GAP')
    assert {f['shift_id']: f['detail']['available'] for f in own} == {D0: 0, D1: 0}

    added, after = solve(data)
    assert added == [P1], 'CP-SAT fills the one shared place'
    assert shared_gaps(after) == []


def test_shared_minimum_does_not_count_any_part_of_two_bookings_that_partly_overlap():
    data = rota(BOTH, kinds=PARTLY)
    gaps = shared_gaps(data)
    assert {f['detail']['available'] for f in gaps} == {0}
    # 08:00-16:00 and 14:00-22:00: no part of either booking is counted.
    assert sum((aware(f['end']) - aware(f['start']) for f in gaps), timedelta()) == timedelta(hours=14)


@overlapping
def test_the_other_person_on_the_same_duty_still_counts(kinds):
    data = rota([*BOTH, (D0, P1, None), (D1, P1, None)], kinds=kinds, rules=[shared(2)])
    gaps = shared_gaps(data)
    assert gaps and {f['detail']['available'] for f in gaps} == {1}


@pytest.mark.parametrize('kept', [[(D0, P0, REASON)], [(D1, P0, REASON)]], ids=['first', 'second'])
def test_one_booking_with_a_reason_still_counts_for_the_shared_minimum(kept):
    assert shared_gaps(rota(kept)) == []


def test_two_bookings_with_a_reason_that_do_not_overlap_still_count():
    data = rota(BOTH, kinds=APART)
    assert errors(data, 'TIME_OVERLAP') == []
    assert shared_gaps(data) == []


@overlapping
@pytest.mark.parametrize('reason', [None, REASON], ids=['no-reason', 'reason'])
def test_overlap_without_leave_counts_as_before(kinds, reason):
    """Only the typed reason stops counting. Somebody who is not away needs none; the overlap itself is the must-fix."""
    data = rota([(D0, P0, reason), (D1, P0, reason)], kinds=kinds, leave=False)
    assert len(errors(data, 'TIME_OVERLAP')) == 1
    assert shared_gaps(data) == []


def test_leave_without_a_reason_never_counts():
    [gap] = shared_gaps(rota([(D0, P0, None)]))
    assert gap['detail']['available'] == 0


def test_a_shared_maximum_still_counts_everybody_scheduled():
    """Too many people is never hidden: leave and an overlap take nobody out of a maximum."""
    limit = policy('limit', {'kind': 'maximum_participants', 'maximum': 1, 'aggregation': 'service'},
                   {'service_ids': [CLINIC]})
    found = errors(rota([*BOTH, (D0, P1, None)], rules=[limit]), 'SCOPED_PARTICIPANT_LIMIT')
    assert found and {f['detail']['scheduled'] for f in found} == {2}


def test_the_rule_map_shows_the_number_the_check_uses():
    data = rota(BOTH)
    duty = data['shifts'][0]
    rows = _reach_coverage({**data, 'policies': [shared(1)]}, shared(1), aware(duty['start']), aware(duty['end']))
    assert {row['shift_id']: row['actual'] for row in rows} == {D0: 0, D1: 0}


@pytest.mark.parametrize('edited, watched', [(D0, D1), (D1, D0)], ids=['first', 'second'])
def test_a_reused_duty_check_sees_an_overlap_start_and_end(edited, watched):
    """Trials reuse a duty that did not change. The other duty's edit still decides whether its reason counts."""
    data, cache = rota(BOTH, own_minimum=1, rules=[]), {}
    duty = next(row for row in data['shifts'] if row['id'] == edited)
    both = duty['participants']

    def watched_gap():
        found = list(finding_observations(evaluate(data, session_cache=cache)))
        assert found == list(finding_observations(evaluate(data)))
        return any(f['code'] == 'COVERAGE_GAP' and f['shift_id'] == watched for f in found)

    for booked, gap in ((both, True), ([], False), (both, True)):
        duty['participants'] = booked
        assert watched_gap() is gap


def test_nobody_else_can_cover_and_auto_schedule_names_both_duties():
    """The shortage Auto-schedule proves before it starts reads both sides of the overlap too."""
    data = rota(BOTH, own_minimum=1, rules=[])
    data['people'] = {P0: data['people'][P0]}
    result = cp_sat.generate(data, 10, deterministic=True)
    assert {row['shift_id'] for row in result['diagnostics']
            if row['code'] == 'INSUFFICIENT_WHOLE_DUTY_CANDIDATES'} == {D0, D1}, result


# Check == CP-SAT == rule map, on drawn rotas

def disagreements(data):
    """Who counts differently from the hour-by-hour count, among the check, the rule map and CP-SAT."""
    wrong = []
    if reported(finding_observations(evaluate(copy.deepcopy(data)))) != short(data):
        wrong.append('check')
    expected = shared_counts(data)
    first, last = min(expected), max(expected) + timedelta(hours=1)
    rows = _reach_coverage(copy.deepcopy(data), data['policies'][0], first, last)
    if any(expected[hour] != row['actual'] for row in rows for hour in hours(row['starts_on'], row['ends_on'])):
        wrong.append('rule map')
    # CP-SAT closes every gap, and adds nobody a gap does not need: it counts the kept people alike.
    result = cp_sat.generate(copy.deepcopy(data), 10, deterministic=True)
    after = copy.deepcopy(data)
    seats = {duty['id']: duty['participants'] for duty in after['shifts']}
    for row in result['additions']:
        seats[row['shift_id']].append(row['participant'])
    agrees = not result['removals'] and not result.get('diagnostics') and short(after) == ({}, {})
    for row in result['additions']:
        seats[row['shift_id']].remove(row['participant'])
        agrees = agrees and short(after) != ({}, {})
        seats[row['shift_id']].append(row['participant'])
    if not agrees:
        wrong.append('CP-SAT')
    return wrong


def test_check_cp_sat_and_rule_map_count_the_same_people_on_drawn_rotas():
    found = {seed: wrong for seed in range(40) if (wrong := disagreements(drawn(seed)))}
    assert not found


# Partial check == full check, on drawn edits

COVER = {'COVERAGE_GAP', 'SCOPED_COVERAGE_GAP'}


def stamped(data):
    data['input_manifest'] = input_manifest.manifest(data)
    data['fingerprint'] = data['input_manifest']['token']
    return data


def rows(findings, keep=lambda f: True):
    return sorted(json.dumps(f, sort_keys=True, default=str) for f in findings if keep(f))


def partial_differences(before, after, sid, pid):
    """The partial checks that say something else than the full check after one duty's edit."""
    before, after = stamped(copy.deepcopy(before)), stamped(copy.deepcopy(after))
    old, new = (next(s for s in data['shifts'] if s['id'] == sid) for data in (before, after))
    was, full = evaluate(before, session_parts=True), evaluate(after, session_parts=True)
    wrong = []
    # A saved edit reuses the complete check before it.
    scope = validation.incremental_edit_scope(after, {'workspace': before['workspace'], 'shifts': copy.deepcopy(before['shifts'])},
                                              _stamp_previous(json.loads(json.dumps(was)), before), {})
    assert scope is not None
    if _public(evaluate({**after, '_partial': scope}, session_parts=True)) != _public(full):
        wrong.append('saved edit')
    # A preview checks the scope alone: exact there, and no other duty's cover may have changed.
    for name, close in (('admission', assignment_scope), ('preview', bounded_assignment_scope)):
        scope = close(after, [old], [new])
        parts = evaluate({**after, '_partial': scope}, session_parts=True)
        found = [*parts['session_findings'], *parts['person_findings']]

        def inside(f):
            return f['shift_id'] in scope['shifts'] and (f['person_id'] is None or f['code'] == 'UNAVAILABLE')
        if rows(found, inside) != rows(full['findings'], inside):
            wrong.append(name)

        def outside(f):
            return f['code'] in COVER and f['shift_id'] not in scope['shifts']
        if rows(was['findings'], outside) != rows(full['findings'], outside):
            wrong.append(name + ' scope')
    # The basic scheduler rechecks one trial.
    live = generation.Recheck(copy.deepcopy(before))
    duty = live.active[sid]
    duty['participants'] = copy.deepcopy(new['participants'])

    def covers(findings):
        return sorted((f['code'], f['shift_id'], str(aware(f['start'])), str(aware(f['end'])), f['detail']['available'])
                      for f in findings if f['code'] in COVER)
    if covers(live.trial([duty], {pid})['findings']) != covers(finding_observations(full)):
        wrong.append('scheduler trial')
    return wrong


@pytest.mark.parametrize('starts', [True, False], ids=['overlap-starts', 'overlap-ends'])
@pytest.mark.parametrize('anchor', ['middle', 'last'])
def test_an_edit_reaches_the_gaps_of_a_duty_it_never_meets(starts, anchor):
    """Duties 06-12, 10-16 and 14-20. Editing the first changes who counts on the second, and so the minimum the second
    shares with the third, which may be the duty that reports it."""
    data = drawn(0)
    data['shifts'] = data['shifts'][:3]
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    # A shared gap is reported on the lowest id among its duties.
    low, high = sorted(s['id'] for s in data['shifts'][1:])
    names = [data['shifts'][0]['id'], *((low, high) if anchor == 'middle' else (high, low))]
    for duty, name, start in zip(data['shifts'], names, (6, 10, 14)):
        duty.update(id=name, start=f'2027-06-14T{start:02}:00:00+00:00', end=f'2027-06-14T{start + 6:02}:00:00+00:00',
                    participants=[])
        duty['type_snapshot']['definition']['requirements'][0]['minimum'] = 1
    data['types'][data['shifts'][0]['assignment_type_id']]['definition']['requirements'][0]['minimum'] = 1
    data['availability'] = [{'id': uid('away'), 'person_id': P0, 'kind': 'protected_time',
                             'start': '2027-06-14T00:00:00+00:00', 'end': '2027-06-15T00:00:00+00:00'}]
    data['policies'] = [shared(1)]
    first, middle, _ = data['shifts']
    book(middle, P0, REASON)
    joined = copy.deepcopy(data)
    book(joined['shifts'][0], P0, REASON)
    before, after = (data, joined) if starts else (joined, data)
    gaps = [f for f in evaluate(copy.deepcopy(joined))['findings'] if f['code'] == 'SCOPED_COVERAGE_GAP'
            and aware(f['start']).hour == 14]
    assert [f['shift_id'] for f in gaps] == [low]
    assert partial_differences(before, after, first['id'], P0) == []


def test_partial_checks_match_the_full_check_on_drawn_edits():
    found = {}
    for seed in range(60):
        before = drawn(seed, spare=1)
        after, sid, pid = drawn_edit(before, seed)
        if wrong := partial_differences(before, after, sid, pid):
            found[seed] = wrong
    assert not found


# Speed

def test_a_trial_reads_only_the_moved_bookings_of_people_with_a_reason(monkeypatch):
    """Many typed reasons never make each trial read the whole rota again."""
    data = rota([], kinds=('day',) * 60)
    for n, duty in enumerate(data['shifts']):
        duty['start'], duty['end'] = (f'2027-06-{14 + n // 20}T{at:02}:00:00+00:00' for at in (8, 16))
        book(duty, P0, REASON)
    index = validation.DoubleBooked._reasoned
    calls = []
    monkeypatch.setattr(validation.DoubleBooked, '_reasoned', lambda self, pid: calls.append(pid) or index(self, pid))
    live = generation.Recheck(data)
    duty = live.active[data['shifts'][0]['id']]
    for _ in range(5):
        book(duty, P1, None)
        assert any(f['code'] == 'SCOPED_COVERAGE_GAP' for f in live.trial([duty], {P1})['findings'])
        duty['participants'].pop()
    evaluate(copy.deepcopy(data), session_cache={})
    assert calls == []


ABC_A = '00000000-0000-4000-8000-000000000001'
ABC_B = '00000000-0000-4000-8000-000000000003'
ABC_C = '00000000-0000-4000-8000-000000000002'


def abc_chain(*, person_on_a=False):
    """A 08-10, B 09-13 and C 12-14, with the shared B/C gap anchored on C."""
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 2, 'duties': [[0, 'day']] * 3,
                     'rules': [], 'leave': [[0, 0]], 'cover': {'day': [0, 2]}, 'placed': []})
    for duty, sid, start, end in zip(data['shifts'], (ABC_A, ABC_B, ABC_C), (8, 9, 12), (10, 13, 14)):
        old = duty['id']
        duty.update(id=sid, start=f'2027-06-14T{start:02}:00:00+00:00',
                    end=f'2027-06-14T{end:02}:00:00+00:00', participants=[])
        data['focus_ids'] = [sid if current == old else current for current in data['focus_ids']]
    for absence in data['availability']:
        absence.update(start='2027-06-14T00:00:00+00:00', end='2027-06-15T00:00:00+00:00')
    data['policies'] = [shared(1)]
    book(next(duty for duty in data['shifts'] if duty['id'] == ABC_B), P0, REASON)
    if person_on_a:
        book(next(duty for duty in data['shifts'] if duty['id'] == ABC_A), P0, REASON)
    data['workspace']['revision'] = 1
    return data


def shared_c_finding(findings):
    return [finding for finding in finding_observations(findings)
            if finding['code'] == 'SCOPED_COVERAGE_GAP' and finding['shift_id'] == ABC_C
            and finding['start'] == '2027-06-14T12:00:00+00:00']


def test_published_change_scope_isolates_typed_reason_peer_closure(monkeypatch):
    """Isolate `published_changes.validation_scope`'s closure through the typed reason (A -> B -> C).

    Setting `coverage_eligible` to True by hand bypasses the ordinary unavailable-participant path (already
    covered by the unpatched tests in this file) so B and C enter `_published_session_checks` strictly via
    `reason_peers`.
    """
    from types import SimpleNamespace
    from unittest.mock import Mock

    from apps.api.services import published_changes
    from packages.domain import validation as domain_validation

    before = abc_chain()
    after = abc_chain(person_on_a=True)
    workspace = SimpleNamespace(id=after['workspace']['id'], base_publication_id='publication',
                               department_id=after['department']['id'], status='draft', archived_at=None)
    publication = SimpleNamespace(id='publication', department_id=workspace.department_id,
                                  validation={'findings': []})
    db = SimpleNamespace(get=Mock(return_value=publication), scalar=Mock(return_value=None))
    monkeypatch.setattr(published_changes, 'change_list', lambda *args: SimpleNamespace(workspace_id=workspace.id, changes=[]))
    monkeypatch.setattr(published_changes.schedule, 'in_force_snapshot', lambda *args: {'shifts': before['shifts']})

    # Isolate the typed-reason peer closure: without patching `coverage_eligible`, the ordinary leave path
    # (covered by the other tests) would add B via its own unavailable-participant dependency first.
    with monkeypatch.context() as patch:
        patch.setattr(domain_validation, 'coverage_eligible', lambda *args, **kwargs: True)
        assert published_changes.validation_scope(db, workspace, after)
    assert {ABC_A, ABC_B, ABC_C} <= after['_published_session_checks']

    scoped = evaluate(copy.deepcopy(after))
    full_data = copy.deepcopy(after)
    for key in ('_published_session_checks', 'person_rule_subjects', 'quota_subjects', 'quota_dates'):
        full_data.pop(key, None)
    full = evaluate(full_data)
    assert shared_c_finding(scoped) == shared_c_finding(full)
    assert len(shared_c_finding(scoped)) == 1


def test_why_rechecks_reason_peer_chain(monkeypatch):
    from apps.api.services import staffing
    from packages.contracts.schemas import WhyInput
    from packages.domain import validation as domain_validation

    source = abc_chain(person_on_a=True)
    current = evaluate(copy.deepcopy(source))
    assert len(shared_c_finding(current)) == 1
    original_evaluate = domain_validation.evaluate
    trials = []

    def watched_evaluate(data, **kwargs):
        result = original_evaluate(data, **kwargs)
        if data.get('_partial') is not None:
            trials.append((copy.deepcopy(data), copy.deepcopy(result)))
        return result

    monkeypatch.setattr(domain_validation, 'evaluate', watched_evaluate)
    result = staffing.why(source, {}, WhyInput(workspace_id=source['workspace']['id'], expected_revision=1,
                                                shift_ids=[ABC_A], person_id=P0))
    assert result['sessions'][0]['score_status'] == 'complete'
    assert trials
    trial_source, trial = trials[-1]
    assert ABC_C in trial_source['_partial']['shifts']
    assert not next(row for row in trial_source['shifts'] if row['id'] == ABC_A)['participants']

    full_source = copy.deepcopy({key: value for key, value in trial_source.items() if key != '_partial'})
    full_trial = original_evaluate(full_source, explain_findings=False)
    assert shared_c_finding(trial) == shared_c_finding(full_trial) == []
