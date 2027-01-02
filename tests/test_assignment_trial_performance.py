"""Immutable request preparation and exact, bounded placement-score trials."""
from collections import Counter
import copy
from datetime import timedelta

from packages.domain import score, validation
from tests.test_schedule_score_scale import department


def test_department_placement_trials_prepare_once_and_skip_duplicate_people(monkeypatch):
    data = department()
    original = copy.deepcopy(data)
    target = data['shifts'][0]
    people = list(data['people'])[:3]
    checked = validation.evaluate(data, explain_findings=False)
    expected = {}
    base = score.schedule_score(data, checked, limit=0)
    for pid in people:
        on = any(p['person_id'] == pid for p in target['participants'])
        participants = ([p for p in target['participants'] if p['person_id'] != pid] if on else
                        target['participants'] + [{'id': 'why-' + pid, 'shift_id': target['id'], 'person_id': pid,
                            'start': target['start'], 'end': target['end'], 'participation': 'staff', 'overtime': False}])
        trial = {**data, 'shifts': [dict(s, participants=participants) if s is target else s for s in data['shifts']]}
        after = score.schedule_score(trial, validation.evaluate(trial, explain_findings=False), limit=0)
        expected[pid] = {**(score.score_effect(base, after) if on else score.score_effect(after, base)), 'wishes': []}

    calls = Counter()
    for module, name in ((validation, 'active_rules'), (score, 'active_rules'),
                         (validation, 'evaluate'), (validation, 'validate_session_setup')):
        real = getattr(module, name)
        def counted(*args, _real=real, _key=(module.__name__, name), **kwargs):
            calls[_key] += 1
            return _real(*args, **kwargs)
        monkeypatch.setattr(module, name, counted)
    actual = score.placement_effects(data, checked, target['id'], people * 2, base_score=base)
    assert actual == expected
    assert data == original
    assert calls[validation.__name__, 'evaluate'] == len(people)
    assert calls[validation.__name__, 'active_rules'] == 1
    assert calls[score.__name__, 'active_rules'] == 0
    assert calls[validation.__name__, 'validate_session_setup'] <= len(data['shifts']) + len(people) - 1


def test_prepared_trials_match_full_checks_and_rebuild_after_fact_edits():
    data = department()
    prepared = validation.prepare_assignment_trials(data)
    target = data['shifts'][0]
    # A removal changes cover, workload and fairness. Dated inputs retain their exact meaning.
    shifts = [dict(s, participants=[]) if s is target else s for s in data['shifts']]
    trial = {**prepared, 'shifts': shifts}
    raw = {**data, 'shifts': shifts}
    checked = validation.evaluate(raw, explain_findings=False)
    assert validation.evaluate(trial, explain_findings=False) == checked
    assert score.schedule_score(trial, checked) == score.schedule_score(raw, checked)
    changed = copy.deepcopy(data)
    changed['policies'][0]['active'] = False
    updated = validation.prepare_assignment_trials(changed)
    assert validation.evaluate(updated) == validation.evaluate(changed)


def test_staffing_keeps_full_policy_view_when_original_rules_have_overrides():
    from apps.api.services.staffing import people_index
    data = department()
    data['policies'][0]['definition']['overrides'] = [data['policies'][1]['id']]
    assert people_index(data)['personal'] is None


def test_prepared_trials_recompute_weekly_staffing_selection_for_reduced_shift_views(h):
    from packages.domain.time import aware
    from tests.test_source_parity_selection import world
    data = world(h, period='week')
    first, second, _ = h.seed['people']
    shift = data['shifts'][0]
    peer = copy.deepcopy(shift)
    peer.update(id=shift['id'] + '-next-day', start=(aware(shift['start']) + timedelta(days=1)).isoformat(),
                end=(aware(shift['end']) + timedelta(days=1)).isoformat())
    for row, person_id in ((shift, first), (peer, second)):
        row['participants'] = [{'id': 'selection-' + person_id, 'shift_id': row['id'], 'person_id': person_id,
                                'start': row['start'], 'end': row['end'], 'participation': 'staff', 'overtime': False}]
    data['shifts'].append(peer)
    data['focus_ids'].append(peer['id'])
    data['availability'].append({'id': 'selection-absence', 'person_id': first, 'kind': 'recorded_leave',
                                  'start': peer['start'], 'end': peer['end']})
    reduced = {**data, 'shifts': [peer], 'focus_ids': [peer['id']]}
    expected = validation.evaluate(reduced)
    assert not [f for f in expected['findings'] if f['code'] == 'SCOPED_COVERAGE_GAP']
    prepared = validation.prepare_assignment_trials(data)
    full = validation.evaluate(prepared)
    assert [f for f in full['findings'] if f['code'] == 'SCOPED_COVERAGE_GAP' and f['shift_id'] == peer['id']]
    assert validation.evaluate({**prepared, 'shifts': [peer], 'focus_ids': [peer['id']]}) == expected


def person_limits(data):
    """Limits on what one person works, tight enough that people other than the moved one already break them."""
    return [{**copy.deepcopy(data['policies'][0]), 'id': f'00000000-0000-4000-9000-00000000000{number}', 'name': rule['kind'],
             'definition': {'severity': severity, 'scope': {}, 'rule': rule}} for number, (severity, rule) in enumerate((
                 ('mandatory', {'kind': 'min_rest', 'hours': 40}),
                 ('advisory', {'kind': 'max_hours', 'hours': 8, 'window': 'week'}),
                 ('advisory', {'kind': 'max_duties', 'maximum': 1, 'window': 'week'})))]


def test_score_trials_on_an_indexed_check_recheck_only_the_moved_person(monkeypatch):
    """Why scores a person on several sessions: each trial keeps everyone else's findings and scores the same."""
    data = department()
    data['policies'] += person_limits(data)
    prepared = validation.prepare_assignment_trials(data)
    checked = validation.evaluate(prepared, explain_findings=False, session_parts=True)
    assert checked['_person_parts']
    before = copy.deepcopy(checked)
    base = score.schedule_score(prepared, checked, limit=0)
    moves = [(data['shifts'][index], pid) for index, pid in zip((0, 40, 80), list(data['people'])[:3])]
    full = [score.placement_effects(prepared, checked, shift['id'], [pid], base_score=base) for shift, pid in moves]
    calls, real = [], validation.workload_selected
    monkeypatch.setattr(validation, 'workload_selected', lambda data, policy, pid, entries: (
        calls.append(pid), real(data, policy, pid, entries))[1])
    partial = {'complete': True, 'assignment_only': True, 'previous': checked}
    trial_cache = {}
    actual = [score.placement_effects({**prepared, '_partial': partial}, checked, shift['id'], [pid],
                                      base_score=base, trial_cache=trial_cache) for shift, pid in moves]
    assert actual == full
    assert checked == before
    assert calls and set(calls) <= {pid for _, pid in moves}


def test_placement_trials_share_fixed_inputs_and_keep_each_supervision_and_wish_result(monkeypatch):
    from packages.domain import date_sets, generation, score_normalization
    from tests.test_domain_validation_large_scale_speed import _multi_clinic_department, _policy

    data, clinics, staff = _multi_clinic_department(n_clinics=3, people_per_clinic=5, n_days=3)
    target = data['shifts'][1]
    supervisor, _, trainee, candidate, _ = staff[clinics[1]]
    target['participants'][1]['supervisor_person_id'] = supervisor
    data['policies'].append(_policy('Extra hours', data['department']['id'], {'kind': 'allocation_overtime'},
                                    scope={'person_id': candidate}, severity='advisory'))
    data['policies'].append(_policy('Clinic spread', data['department']['id'], {'kind': 'spread_evenly'},
                                    scope={'service_ids': [clinics[1]]}, severity='advisory'))
    data['wishes'] = [{'id': pid, 'person_id': pid, 'kind': kind, 'first_day': '2026-03-25',
                       'last_day': '2026-03-25', 'weight': 1}
                      for pid, kind in ((supervisor, 'prefer_on'), (candidate, 'prefer_off'))]
    proposal = {'participation': 'trainee', 'supervisor_person_id': supervisor, 'overtime': True}
    added = {'id': 'why-' + candidate, 'shift_id': target['id'], 'person_id': candidate,
             'start': target['start'], 'end': target['end'], **proposal}
    original = copy.deepcopy(data)
    checked = validation.evaluate(data, session_parts=True, explain_findings=False)
    base = score.schedule_score(data, checked, limit=0)
    expected, full_results = {}, {}
    for pid, wishes in ((supervisor, [{'text': 'on duty Wed 25 Mar', 'granted': True}]),
                        (candidate, [{'text': 'off Wed 25 Mar', 'granted': False}]), (trainee, [])):
        seats = [p for p in target['participants'] if p['person_id'] != pid]
        if pid == candidate:
            seats.append(added)
        fresh = {**data, 'shifts': [dict(s, participants=seats) if s is target else s for s in data['shifts']]}
        check = validation.evaluate(fresh, explain_findings=False)
        after = score.schedule_score(fresh, check, limit=0)
        full_results[pid] = check, after
        effect = score.score_effect(after, base) if pid == candidate else score.score_effect(base, after)
        expected[pid] = {**effect, 'wishes': wishes}

    calls, trial_results = Counter(), []
    for module, name in ((generation, 'overtime_authority'), (date_sets, 'prepare_date_sets'),
                         (score_normalization, 'rule_opportunities'),
                         (validation, 'evaluate'), (validation, 'qualification_failures'), (score, 'schedule_score')):
        real = getattr(module, name)

        def counted(*args, _real=real, _name=name, **kwargs):
            calls[_name] += 1
            result = _real(*args, **kwargs)
            if _name == 'schedule_score':
                trial_results.append((args[1], result))
            return result

        monkeypatch.setattr(module, name, counted)
    prepared = validation.prepare_assignment_trials(data)
    prepared['_partial'] = {'complete': True, 'assignment_only': True, 'previous': checked}
    prepared['_supervision_commitments'] = validation.supervision_commitments(prepared)
    commitments = copy.deepcopy(prepared['_supervision_commitments'])
    trial_cache = {}
    for repeat, order in enumerate((list(expected), list(reversed(expected)))):
        calls.clear()
        trial_results.clear()
        actual = score.placement_effects(prepared, checked, target['id'], order, base_score=base,
                                         proposals={candidate: proposal}, trial_cache=trial_cache)
        assert actual == expected
        assert trial_results == [full_results[pid] for pid in order]
        # Reversing the same trials can reuse the dated qualifications from the first pass.
        qualifications = calls.pop('qualification_failures', 0)
        assert qualifications == 0 if repeat else qualifications > 0
        assert calls == {'overtime_authority': 1, 'prepare_date_sets': 1, 'rule_opportunities': 1,
                         'evaluate': 3, 'schedule_score': 3}
        assert prepared['_supervision_commitments'] == commitments
        assert '_allocation_index' not in prepared
    assert data == original


def test_why_keeps_each_quota_result_and_the_full_ordered_answer(monkeypatch):
    from apps.api.services import staffing
    from packages.contracts.schemas import WhyInput
    from packages.domain import score_normalization
    from tests.clock_support import freeze_clock
    from tests.test_validation_score_wave2_equivalence import _rich_department

    freeze_clock(monkeypatch)
    data = _rich_department(n_people=6, n_days=2, shifts_per_day=1, include_rot_leave=False, include_shapes=False)
    data['workspace']['revision'] = 1
    data['policies'] = [p for p in data['policies'] if p['name'] in {'quota-target', 'min-rest'}]
    value = WhyInput(workspace_id=data['workspace']['id'], expected_revision=1, shift_ids=[data['focus_ids'][0]])
    original = copy.deepcopy(data)
    with monkeypatch.context() as fresh:
        def independent(source, strengths, quotas, **kwargs):
            return score_normalization.rule_normalization(source, strengths, quotas)

        fresh.setattr(score, 'rule_normalization', independent)
        expected = staffing.why(data, {}, value)

    calls = []
    real = score_normalization.rule_opportunities

    def counted(source):
        calls.append(real(source))
        return calls[-1]

    monkeypatch.setattr(score_normalization, 'rule_opportunities', counted)
    actual = staffing.why(data, {}, value)
    assert actual == expected
    rows = actual['sessions'][0]['rows']
    assert Counter(r['group'] for r in rows) == {'assigned': 2, 'free': 4}
    assert any(r['effect']['rules'] for r in rows)
    assert calls == [{}, {}]  # One base and one batch, even when only quotas contribute.
    assert data == original
