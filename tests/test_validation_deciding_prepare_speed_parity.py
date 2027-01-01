"""Byte-identical parity, immutability, safety, and regression tests for validation/conditions/provenance speedups."""
from copy import deepcopy
import hashlib
import json

import pytest

from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS, GenerationOptions
from packages.domain import conditions as cond, cp_sat, solver_provenance, validation as val
from packages.domain.conditions import (
    EvaluationSnapshot,
    OUTRANKED,
    OVERRIDDEN,
    PERSON_FACTS,
    asked_of_people,
    asks_only,
    own_hours,
    resolved_rule_context,
)
from packages.domain.generation_scope import population_allows
from packages.domain.recurrence import inactive
from packages.domain.solver_control import SolverControl
from packages.domain.time import aware
from packages.domain.validation import (
    _cached_qualification_failures,
    deciding,
    department_memberships,
    evaluate,
    finding_observations,
    policy_applies,
    qualification_failures,
    qualified,
    record_completeness_issues,
    scope_intervals,
    session_matches,
)
from tests.scheduler_departments import department
from tests.synthetic_departments import seed_synthetic


def _proto_sha256(model):
    return hashlib.sha256(str(model.proto).encode('utf-8')).hexdigest()


def _strip_private_caches(data):
    return {k: v for k, v in data.items() if not k.startswith('_')}


def _deciding_signature(res):
    if res is None:
        return None
    def norm_rows(rows):
        return [(r[0]['id'], r[1].get('person_id'), r[1].get('overtime', False), r[2], r[3], *r[4:]) for r in rows]
    return (
        norm_rows(res),
        None if res.others is None else norm_rows(res.others),
        frozenset(res.alone),
        norm_rows(res.through),
    )


def test_golden_s_deciding_policy_applies_qualified_completeness_and_prepare_parity(h):
    """Golden S: cached fast paths match uncached canonical paths identically without mutating caller snapshots."""
    dept = seed_synthetic(h, 's', 'clinic', seed=0)
    snap = dept.snapshot()
    original = deepcopy(snap)

    # 1. Build EvaluationSnapshot exactly as _prepare does and compare deciding / policy_applies / qualified
    #    against a completely uncached plain-dict snapshot.
    prepared = cp_sat.canonical_order({
        **deepcopy(snap),
        'people': {pid: dict(p) for pid, p in snap['people'].items()},
        'shifts': [{**s, 'participants': [dict(p) for p in s.get('participants', [])]} for s in snap['shifts']],
        'policies': list(snap['policies']),
    })
    prepared['_line_index_cache'] = {}
    prepared['_person_dates_cache'] = {}
    prepared['_qualification_failures_cache'] = {}
    prepared['_qualification_cache'] = {}
    prepared['_scope_interval_cache'] = {}
    prepared['_policy_applies_cache'] = {}
    prepared['_policy_applies_kinds'] = True
    snap_view = EvaluationSnapshot(resolved_rule_context(prepared))
    uncached = _strip_private_caches(dict(snap_view))
    plain_cached = {**uncached, '_line_index_cache': {}, '_policy_applies_cache': {}, '_person_dates_cache': {}}

    active_shifts = [s for s in snap_view['shifts'] if not inactive(s)]
    entries_all = [
        (s, {'person_id': None, 'overtime': False, 'start': s['start']}, aware(s['start']), aware(s['end']), 1)
        for s in active_shifts
    ]
    counted_policies = [p for p in snap_view['policies'] if '_counted_scope' in p]
    assert counted_policies, 'Golden S clinic fixture must exercise _counted_scope deciding policies'

    people_ids = sorted(snap_view['people'])
    for policy in counted_policies:
        for pid in people_ids:
            p_entries = [(s, {**part, 'person_id': pid}, a, b, w) for s, part, a, b, w in entries_all]
            fast_res = deciding(snap_view, policy, pid, p_entries, 1)
            ref_res = deciding(uncached, policy, pid, p_entries, 1)
            assert _deciding_signature(fast_res) == _deciding_signature(ref_res)

    # 2. policy_applies parity across EvaluationSnapshot, plain_cached dict, and uncached dict.
    sample_shifts = active_shifts[:12]
    sample_people = people_ids[:8]
    for policy in snap_view['policies'][:40]:
        for s in sample_shifts:
            a, b = aware(s['start']), aware(s['end'])
            for pid in sample_people:
                ref = policy_applies(uncached, policy, pid, s, a, b)
                assert policy_applies(snap_view, policy, pid, s, a, b) == ref
                assert policy_applies(plain_cached, policy, pid, s, a, b) == ref
            assert session_matches(snap_view, policy['definition']['scope'], s) == session_matches(
                uncached, policy['definition']['scope'], s
            )
            assert session_matches(plain_cached, policy['definition']['scope'], s) == session_matches(
                uncached, policy['definition']['scope'], s
            )
            assert scope_intervals(snap_view, policy['definition']['scope'], sample_people[0], a, b) == scope_intervals(
                uncached, policy['definition']['scope'], sample_people[0], a, b
            )

    # 3. qualified / _cached_qualification_failures / department_memberships parity (regular + overtime).
    for s in sample_shifts:
        a, b = aware(s['start']), aware(s['end'])
        defn = val._effective_type_definition_view(snap_view, s)
        dept_id = val.type_department(snap_view, s)
        ot_shift = {**s, 'overtime': True}
        for pid in people_ids:
            assert list(_cached_qualification_failures(snap_view, pid, s, defn, a, b)) == qualification_failures(
                uncached, pid, s, defn, a, b
            )
            assert qualified(snap_view, pid, s, defn, a, b) == (not qualification_failures(uncached, pid, s, defn, a, b))
            assert qualified(snap_view, pid, ot_shift, defn, a, b) == (
                not qualification_failures(uncached, pid, ot_shift, defn, a, b)
            )
            assert department_memberships(snap_view, pid, dept_id, a, b) == department_memberships(
                uncached, pid, dept_id, a, b
            )

    # 4. record_completeness_issues parity: cold dict vs EvaluationSnapshot, with & without population_filter.
    selected = set(snap.get('generation_session_ids') or snap['focus_ids'])
    sel_shifts = [s for s in snap['shifts'] if not inactive(s) and s['id'] in selected]
    rc_cold = record_completeness_issues(snap, sel_shifts)
    rc_snap = record_completeness_issues(EvaluationSnapshot(deepcopy(snap)), sel_shifts)
    assert rc_cold == rc_snap
    rc_pop_cold = record_completeness_issues(
        snap, sel_shifts, population_filter=lambda sh, pid: population_allows(snap, sh, pid)
    )
    rc_pop_snap = record_completeness_issues(
        EvaluationSnapshot(deepcopy(snap)), sel_shifts,
        population_filter=lambda sh, pid: population_allows(snap, sh, pid),
    )
    assert rc_pop_cold == rc_pop_snap

    # 5. Deterministic byte-identical _prepare CpModelProto and mandatory safety invariants.
    options = GenerationOptions.model_validate(snap.get('generation_options') or {})
    prep_a = cp_sat._prepare(deepcopy(snap), 30, 1, SolverControl(), options, False, False)
    prep_b = cp_sat._prepare(deepcopy(snap), 30, 1, SolverControl(), options, False, False)
    assert _proto_sha256(prep_a['model']) == _proto_sha256(prep_b['model'])
    assert prep_a['evidence'] == prep_b['evidence']
    assert prep_a['score_program'] == prep_b['score_program']

    # Caller snapshot was never mutated by any operation above.
    assert snap == original


@pytest.mark.unit
def test_asked_of_people_and_person_facts_mid_period_change_and_outranked_by_person():
    """Verify PERSON_FACTS, asks_only, asked_of_people, and deciding across dated changes and OUTRANKED winners."""
    zone = 'UTC'
    t1_a, t1_b = aware('2027-03-02T08:00:00+00:00'), aware('2027-03-02T12:00:00+00:00')
    t2_a, t2_b = aware('2027-03-16T08:00:00+00:00'), aware('2027-03-16T12:00:00+00:00')

    # Person p1 has a dated category that ends on 2027-03-10 AND is named in an OUTRANKED winner
    # that ALSO checks category_ids! Ensure p1 does not reuse the pre-March-10 cached answer on March 16.
    winner_scope = {
        'person_ids': ['p1'],
        'category_ids': ['cat_trainee'],
        'service_ids': ['svc1'],
    }
    winner_src = {
        'id': 'pol_base', 'policy_id': 'pol_base', 'key': 'pol_base:w1', 'status': 'active', 'active': True,
        'department_id': 'd1', 'starts_on': '2027-03-01', 'ends_on': '2027-04-01', 'tier': 2,
        'definition': {'scope': winner_scope, 'rule': {'kind': 'max_duties', 'maximum': 2, 'window': 'week'}, 'severity': 'mandatory'},
    }
    base_scope = {
        'service_ids': ['svc1'],
        'conditions': {'match': 'all', 'conditions': [{'field': OUTRANKED, 'op': 'none', 'values': ['pol_base:w1']}]},
    }
    base_policy = {
        'id': 'pol_base', 'revision': 1, 'name': 'Weekly cap', 'status': 'active', 'active': True,
        'department_id': 'd1', 'starts_on': '2027-03-01', 'ends_on': '2027-04-01',
        '_counted_scope': {'service_ids': ['svc1']},
        '_catalogue_sources': {'pol_base:w1': winner_src},
        'definition': {'scope': base_scope, 'rule': {'kind': 'max_duties', 'maximum': 4, 'window': 'week'}, 'severity': 'mandatory'},
    }
    # Rotation-type / cohort scoped policy + programme_id scoped policy.
    rot_policy = {
        'id': 'pol_rot', 'revision': 1, 'name': 'Rot cap', 'status': 'active', 'active': True,
        'department_id': 'd1', 'starts_on': '2027-03-01', 'ends_on': '2027-04-01',
        '_counted_scope': {'service_ids': ['svc1']},
        'definition': {
            'scope': {'service_ids': ['svc1'], 'rotation_type_id': 'rt1',
                      'conditions': {'match': 'all', 'conditions': [{'field': 'cohort_ids', 'op': 'any', 'values': ['coh1']}]}},
            'rule': {'kind': 'max_duties', 'maximum': 3, 'window': 'week'}, 'severity': 'mandatory',
        },
    }
    # Winner with exclude_fixed_schedule must NOT collapse into shared asked_of_people equivalence classes.
    fixed_winner_src = {
        **winner_src, 'key': 'pol_fixed:w1', 'exclude_fixed_schedule': True,
    }
    fixed_policy = {
        **base_policy, 'id': 'pol_fixed', '_catalogue_sources': {'pol_fixed:w1': fixed_winner_src},
        'definition': {
            'scope': {'service_ids': ['svc1'], 'conditions': {'match': 'all', 'conditions': [{'field': OUTRANKED, 'op': 'none', 'values': ['pol_fixed:w1']}]}},
            'rule': {'kind': 'max_duties', 'maximum': 4, 'window': 'week'}, 'severity': 'mandatory',
        },
    }

    s1 = {'id': 's1', 'assignment_type_id': 't1', 'service_ids': ['svc1'], 'location_id': 'l1',
          'start': t1_a.isoformat(), 'end': t1_b.isoformat()}
    s2 = {'id': 's2', 'assignment_type_id': 't1', 'service_ids': ['svc1'], 'location_id': 'l1',
          'start': t2_a.isoformat(), 'end': t2_b.isoformat()}
    s_other_svc = {'id': 's3', 'assignment_type_id': 't1', 'service_ids': ['svc2'], 'location_id': 'l1',
                   'start': t1_a.isoformat(), 'end': t1_b.isoformat()}

    raw = {
        'organisation': {'id': 'org1', 'timezone': zone},
        'people': {'p1': {'id': 'p1', 'active': True}, 'p2': {'id': 'p2', 'active': True}, 'p3': {'id': 'p3', 'active': True}},
        'categories': {'cat_trainee': {'id': 'cat_trainee', 'active': True, 'starts_on': '2020-01-01'}},
        'programmes': {'prog1': {'id': 'prog1', 'active': True, 'starts_on': '2020-01-01'}},
        'rotation_types': {'rt1': {'id': 'rt1', 'active': True, 'starts_on': '2020-01-01'}},
        'cohorts': {'coh1': {'id': 'coh1', 'active': True, 'programme_id': 'prog1', 'starts_on': '2027-03-01', 'ends_on': '2027-03-10'}},
        'memberships': [
            {'id': 'm1', 'person_id': 'p1', 'department_id': 'd1', 'category_id': 'cat_trainee', 'starts_on': '2027-03-01', 'ends_on': '2027-03-10'},
            {'id': 'm2', 'person_id': 'p2', 'department_id': 'd1', 'category_id': 'cat_trainee', 'starts_on': '2027-03-01', 'ends_on': '2027-04-01'},
        ],
        'programme_memberships': [],
        'rotations': [
            {'id': 'r1', 'person_id': 'p1', 'rotation_type_id': 'rt1', 'cohort_id': 'coh1', 'starts_on': '2027-03-01', 'ends_on': '2027-04-01'},
            {'id': 'r2', 'person_id': 'p2', 'rotation_type_id': 'rt1', 'cohort_id': 'coh1', 'starts_on': '2027-03-01', 'ends_on': '2027-04-01'},
        ],
        'eligibilities': [],
        'grants': [],
        'availability': [],
        'locations': {'l1': {'id': 'l1', 'parent_id': None}},
        'types': {'t1': {'id': 't1', 'department_id': 'd1'}},
        'policies': [base_policy, rot_policy, fixed_policy],
        'shifts': [s1, s2, s_other_svc],
    }

    cached = EvaluationSnapshot({
        **deepcopy(raw),
        '_line_index_cache': {},
        '_person_dates_cache': {},
        '_policy_applies_cache': {},
        '_policy_applies_kinds': True,
    })

    # Verify asks_only & asked_of_people classification
    assert asks_only(cached, base_scope) == (True, True)
    assert asked_of_people(cached, base_policy) is not None
    assert asks_only(cached, rot_policy['definition']['scope']) == (True, True)
    assert asked_of_people(cached, rot_policy) is not None
    assert asks_only(cached, fixed_policy['definition']['scope']) is None
    assert asked_of_people(cached, fixed_policy) is None

    # Verify deciding exact parity across p1 (mid-period change), p2 (shared cohort ending Mar 10), p3 (unmatched)
    for pol in (base_policy, rot_policy, fixed_policy):
        for pid in ('p1', 'p2', 'p3'):
            entries = [
                (s1, {'person_id': pid, 'overtime': False, 'start': s1['start']}, t1_a, t1_b, 1),
                (s2, {'person_id': pid, 'overtime': False, 'start': s2['start']}, t2_a, t2_b, 1),
                (s_other_svc, {'person_id': pid, 'overtime': False, 'start': s_other_svc['start']}, t1_a, t1_b, 1),
            ]
            fast = deciding(cached, pol, pid, entries, 1)
            ref = deciding(raw, pol, pid, entries, 1)
            assert _deciding_signature(fast) == _deciding_signature(ref)
            # p1 on base_policy is outranked on Mar 2 (s1) but NOT on Mar 16 (s2, after trainee membership ends)!
            if pol is base_policy and pid == 'p1':
                assert [r[0]['id'] for r in fast] == ['s2']
            if pol is rot_policy and pid in ('p1', 'p2'):
                assert [r[0]['id'] for r in fast] == ['s1']  # coh1 ends on Mar 10
            if pol is rot_policy and pid == 'p3':
                assert [r[0]['id'] for r in fast] == []


@pytest.mark.unit
def test_overnight_week_parts_outranked_mid_duty_change_order_parity():
    """Overnight week_parts + OUTRANKED + mid-duty dated change must match uncached reference in both person orders."""
    zone = 'UTC'
    # 2027-03-07 is Sunday, 2027-03-08 is Monday (week boundary at 00:00 UTC).
    ov_a, ov_b = aware('2027-03-07T20:00:00+00:00'), aware('2027-03-08T08:00:00+00:00')
    day_a, day_b = aware('2027-03-08T09:00:00+00:00'), aware('2027-03-08T17:00:00+00:00')

    # Both of_duty=False (no service filter) and of_duty=True (service_ids filter) variants.
    def make_policy(pid, scope_extra):
        winner_key = f'{pid}:w1'
        winner_src = {
            'id': pid, 'policy_id': pid, 'key': winner_key, 'status': 'active', 'active': True,
            'department_id': 'd1', 'starts_on': '2027-03-01', 'ends_on': '2027-04-01', 'tier': 2,
            'definition': {
                'scope': {'category_ids': ['cat_trainee'], **scope_extra},
                'rule': {'kind': 'max_hours', 'maximum': 40, 'window': 'week'},
                'severity': 'mandatory',
            },
        }
        return {
            'id': pid, 'revision': 1, 'name': 'Weekly hours cap', 'status': 'active', 'active': True,
            'department_id': 'd1', 'starts_on': '2027-03-01', 'ends_on': '2027-04-01',
            '_counted_scope': dict(scope_extra),
            '_catalogue_sources': {winner_key: winner_src},
            'definition': {
                'scope': {
                    **scope_extra,
                    'conditions': {'match': 'all', 'conditions': [{'field': OUTRANKED, 'op': 'none', 'values': [winner_key]}]},
                },
                'rule': {'kind': 'max_hours', 'maximum': 48, 'window': 'week'},
                'severity': 'mandatory',
            },
        }

    pol_no_duty = make_policy('pol_no_duty', {})
    pol_with_duty = make_policy('pol_with_duty', {'service_ids': ['svc1']})

    s_ov = {'id': 's_ov', 'assignment_type_id': 't1', 'service_ids': ['svc1'], 'location_id': 'l1',
            'start': ov_a.isoformat(), 'end': ov_b.isoformat()}
    s_day = {'id': 's_day', 'assignment_type_id': 't1', 'service_ids': ['svc1'], 'location_id': 'l1',
             'start': day_a.isoformat(), 'end': day_b.isoformat()}

    raw = {
        'organisation': {'id': 'org1', 'timezone': zone},
        'people': {'p1': {'id': 'p1', 'active': True}, 'p2': {'id': 'p2', 'active': True}},
        'categories': {'cat_trainee': {'id': 'cat_trainee', 'active': True, 'starts_on': '2020-01-01'}},
        'memberships': [
            # p1 acquires cat_trainee mid-duty at Monday 00:00 (2027-03-08); p2 holds it throughout.
            {'id': 'm1', 'person_id': 'p1', 'department_id': 'd1', 'category_id': 'cat_trainee', 'starts_on': '2027-03-08', 'ends_on': '2027-04-01'},
            {'id': 'm2', 'person_id': 'p2', 'department_id': 'd1', 'category_id': 'cat_trainee', 'starts_on': '2027-03-01', 'ends_on': '2027-04-01'},
        ],
        'programme_memberships': [],
        'rotations': [],
        'eligibilities': [
            {'id': 'e1', 'person_id': 'p1', 'service_id': None, 'starts_on': '2027-03-01', 'ends_on': '2027-04-01'},
        ],
        'grants': [],
        'availability': [],
        'locations': {'l1': {'id': 'l1', 'parent_id': None}},
        'types': {'t1': {'id': 't1', 'department_id': 'd1'}},
        'policies': [pol_no_duty, pol_with_duty],
        'shifts': [s_ov, s_day],
    }

    for pol in (pol_no_duty, pol_with_duty):
        # Test both evaluation orders (p2 -> p1 and p1 -> p2) on overnight-only AND overnight+Monday-daytime shifts.
        for order in (('p2', 'p1'), ('p1', 'p2')):
            for shift_batches in (([s_ov],), ([s_ov, s_day],), ([s_day], [s_ov]), ([s_ov], [s_day])):
                cached = EvaluationSnapshot({
                    **deepcopy(raw),
                    '_line_index_cache': {},
                    '_person_dates_cache': {},
                    '_policy_applies_cache': {},
                    '_policy_applies_kinds': True,
                })
                for pid in order:
                    for batch in shift_batches:
                        entries = [
                            (s, {'person_id': pid, 'overtime': False, 'start': s['start']}, aware(s['start']), aware(s['end']), 1)
                            for s in batch
                        ]
                        fast = deciding(cached, pol, pid, entries, 1)
                        ref = deciding(raw, pol, pid, entries, 1)
                        assert _deciding_signature(fast) == _deciding_signature(ref)
                        if batch == [s_ov]:
                            if pid == 'p1':
                                # p1 has a mid-duty category start, so both split parts stay under the base rule.
                                assert [(r[2], r[3]) for r in fast] == [
                                    (ov_a, aware('2027-03-08T00:00:00+00:00')),
                                    (aware('2027-03-08T00:00:00+00:00'), ov_b),
                                ]
                            else:
                                # p2 is outranked for the entire overnight duty.
                                assert list(fast) == []
                        elif batch == [s_day]:
                            # Both p1 and p2 hold cat_trainee throughout Monday daytime, so both are outranked.
                            assert list(fast) == []

    # Preserve None service_id eligibility row parity in PERSON_FACTS['eligible_service_ids'].
    line_non_enum = {'field': 'eligible_service_ids', 'op': 'not_empty', 'values': []}
    assert PERSON_FACTS['eligible_service_ids'](raw, 'p1', line_non_enum, day_a, day_b) == frozenset({'None'})
    assert PERSON_FACTS['eligible_service_ids'](raw, 'p2', line_non_enum, day_a, day_b) == frozenset()


@pytest.mark.unit
@pytest.mark.parametrize('what', ['rank', 'programme', 'skill'])
@pytest.mark.parametrize('acquired', [False, True], ids=['ends', 'begins'])
def test_weekly_numbers_change_at_midnight_inside_a_split_duty(what, acquired):
    """When numbers count together, the narrower and general lines own opposite parts of the night."""
    from tests.rota_strategies import uid
    from tests.test_changes_inside_a_duty import world
    from tests.test_lines_inside_a_week import HELD, catalogue, held
    from tests.test_replaced_limits import all_of

    limits = catalogue({'kind': 'max_hours', 'window': 'week'}, 'hours',
                       ('general', 24, None, {}), ('group', 60, all_of(HELD[what]), {}))
    work = [(day, 'night' if day == 6 else 'day', 'elsewhere', ('p0',)) for day in (5, 6, 8)]
    data = held(world(work, limits), what, acquired, '2027-06-21')
    raw = resolved_rule_context(data)
    [general] = [p for p in raw['policies'] if '_others' in p and p['definition']['rule']['hours'] == 24]
    before, night, after = [(s, s['participants'][0], aware(s['start']), aware(s['end'])) for s in data['shifts']]
    midnight = aware('2027-06-21T00:00:00+00:00')
    early, late = (night[2], midnight), (midnight, night[3])
    expected, other = (early, late) if acquired else (late, early)
    reference = deciding(raw, general, uid('p0'), [night])
    for warm in ([], [before], [after]):
        cached = EvaluationSnapshot({**raw, '_line_index_cache': {}, '_person_dates_cache': {},
                                     '_policy_applies_cache': {}, '_policy_applies_kinds': True})
        if warm:
            deciding(cached, general, uid('p0'), warm)
        actual = deciding(cached, general, uid('p0'), [night])
        assert _deciding_signature(actual) == _deciding_signature(reference)
        assert [row[2:4] for row in actual] == [expected]
        assert [row[2:4] for row in actual.others] == [other]


@pytest.mark.unit
def test_solver_provenance_policy_name_byte_identical_with_unicode_and_special_chars():
    """Fast pre-encoded policy_name path is byte-identical to canonical sort_keys=True JSON serialization."""
    policy = {
        'id': 'pol-1',
        'revision': 3,
        'name': 'Clinician "A\\B" — Ümlaut',
        'starts_on': '2027-03-01',
        'ends_on': '2027-04-01',
        'count_bucket': 'bucket:1',
        'template_line': {'id': 'line-1', 'line': 2, 'slot': 'maximum'},
        'definition': {
            'severity': 'mandatory',
            'scope': {'service_ids': ['svc-1']},
            'rule': {'kind': 'max_duties', 'maximum': 5, 'window': 'week'},
        },
    }
    cases = [
        ([], [], None, None, None),
        (['p-ascii-1'], ['s-2', 's-1', 's-1'], None, None, None),
        (['p-"quote"\\slash'], ['s-1'], '2027-03-01T08:00:00+00:00', '2027-03-01T12:00:00+00:00', None),
        (['p-üñîçødé'], ['s-ü', 's-a'], None, None, None),
        (['p-1', 'p-2'], ['s-1'], None, None, {'line_id': 'override-line', 'amount': 7}),
    ]
    data_fast = {'_policy_name_static': {}}
    for person_ids, session_ids, start, end, row in cases:
        # Compare uncached (no data) and cached (with data) against canonical reference encoding.
        raw_fast = solver_provenance.policy_name(
            policy, data=None, row=row, person_ids=person_ids, session_ids=session_ids, start=start, end=end,
        )
        assert raw_fast.startswith('policy:')
        parsed_ref = json.loads(raw_fast.split(':', 1)[1])
        canonical = 'policy:' + json.dumps(parsed_ref, sort_keys=True, separators=(',', ':'), default=str)
        assert raw_fast == canonical

        tok_fast = solver_provenance.policy_name(
            policy, data=data_fast, row=row, person_ids=person_ids, session_ids=session_ids, start=start, end=end,
        )
        assert tok_fast.startswith('policy:')
        parsed_hdr = json.loads(tok_fast.split(':', 1)[1])
        canonical_hdr = 'policy:' + json.dumps(parsed_hdr, sort_keys=True, separators=(',', ':'))
        assert tok_fast == canonical_hdr
        expected_token = hashlib.sha256(canonical.split(':', 1)[1].encode()).hexdigest()
        assert parsed_hdr['ref'] == expected_token
        assert data_fast['_solver_provenance'][expected_token] == parsed_ref


def test_mandatory_safety_rules_and_prepare_parity_on_full_department(h):
    """Full synthetic department: mandatory safety kinds remain enforced and caller snapshot stays immutable."""
    snap, _ = department(h, seed=41, people=20, days=7, rules='full', leave_rate=0.1, clinics=2)
    original = deepcopy(snap)
    present_kinds = {p['definition']['rule']['kind'] for p in snap['policies']}
    assert {'min_rest', 'forbidden_transition', 'restriction', 'supervision_limit', 'maximum_participants'} <= present_kinds
    assert {'min_rest', 'forbidden_transition', 'restriction', 'supervision_limit', 'maximum_participants'} <= ALWAYS_MANDATORY_KINDS

    solved = cp_sat.generate(deepcopy(snap), 10, workers=1, deterministic=True)
    assert solved['status'] in {'candidate_feasible', 'candidate_with_gaps', 'requirements_conflict'}
    if solved['status'] in {'candidate_feasible', 'candidate_with_gaps'}:
        assert not any(
            f['severity'] == 'error' and f['code'] in {'MIN_REST', 'FORBIDDEN_TRANSITION', 'RESTRICTION'}
            for f in finding_observations(solved['validation'])
        )
    assert snap == original
