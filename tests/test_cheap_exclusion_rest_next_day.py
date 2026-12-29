"""Equivalence oracle, mutation sensitivity, boundary exactness, and call-count tests for Issue #4940
(`cheap_exclusion` skipping irrelevant next-day limits and already-met rest limits)."""
from copy import deepcopy
from datetime import datetime, timedelta
from random import Random
from zoneinfo import ZoneInfo

import pytest

from apps.api.services import issues, staffing
from packages.contracts import schemas as s
from packages.domain import validation
from packages.domain.time import aware, duration_hours
from tests.test_replace_ranking import reference_replacements
from tests.unit_seed import fast_publish, fast_shift, fast_workspace


DEPT_ID = 'dept-4940'
RANK_ID = 'rank-4940'
LOC_ROOT = 'loc-root'
LOC_A = 'loc-a'
LOC_B = 'loc-b'
LOC_C = 'loc-c'
SVC_0 = 'svc-0'
SVC_1 = 'svc-1'
TYPES = ('type-day', 'type-night', 'type-evening', 'type-oncall', 'type-clinic')
_TYPE_DEF = s.TypeDefinition.model_validate({'requirements': [{'minimum': 1, 'maximum': 4}]}).model_dump(mode='json')


def _shift_row(sid, ws_id, type_id, loc_id, service_ids, start_dt, end_dt, participants=()):
    start_iso, end_iso = start_dt.isoformat(), end_dt.isoformat()
    return {
        'id': sid,
        'workspace_id': ws_id,
        'assignment_type_id': type_id,
        'type_revision': 1,
        'location_id': loc_id,
        'service_ids': list(service_ids),
        'start': start_iso,
        'end': end_iso,
        'attributes': {},
        'locked': False,
        'cancelled': False,
        'closed': False,
        'series_id': None,
        'series_state_frozen': True,
        'type_snapshot': {
            'id': type_id,
            'department_id': DEPT_ID,
            'name': type_id,
            'revision': 1,
            'active': True,
            'starts_on': '2020-01-01',
            'ends_on': None,
            'definition': _TYPE_DEF,
        },
        'participants': [
            {
                'id': f'seat-{sid}-{idx}',
                'shift_id': sid,
                'person_id': pid,
                'start': (p_start or start_dt).isoformat(),
                'end': (p_end or end_dt).isoformat(),
                'participation': 'staff',
                'overtime': overtime,
                'segments': [],
                'fixed': False,
                'supervisor_person_id': None,
                'team_lead': False,
            }
            for idx, (pid, overtime, p_start, p_end) in enumerate(participants)
        ],
    }


def _policy_row(pid, rule, scope=None, *, severity='mandatory'):
    return {
        'id': pid,
        'name': pid,
        'kind': rule['kind'],
        'status': 'active',
        'active': True,
        'revision': 1,
        'department_id': DEPT_ID,
        'starts_on': '2020-01-01',
        'ends_on': None,
        'definition': {
            'severity': severity,
            'strength': 'medium',
            'scope': scope or {},
            'rule': rule,
        },
    }


def _random_multi_rota_snapshot(seed, *, zone_name='Etc/GMT-2', include_counting=False):
    """Build a synthetic 3-rota snapshot (prev published + current draft + next published) with:
    - border duties on both sides (last night ending on draft day 1, next-rota morning after draft last night),
    - night shifts crossing midnight, split duties same day, nested/overlapping earlier duties,
    - a candidate with no other duties at all, and another with only an external commitment,
    - multiple min_rest, travel_buffer, and forbidden_transition rules (named, unnamed, person-scoped, overtime-only),
    - approved exceptions on select rules."""
    rng = Random(seed)
    tz = ZoneInfo(zone_name)
    people_ids = [f'p-{i:02d}' for i in range(10)]
    open_owner = people_ids[0]
    empty_candidate = people_ids[1]        # guaranteed zero duties and zero external commitments
    ext_only_candidate = people_ids[2]     # zero duties, one external commitment near an open shift
    other_candidates = people_ids[3:]

    # Draft period: 2026-10-11 .. 2026-10-16 (5 days); prev rota ends 2026-10-11; next rota starts 2026-10-16.
    # For DST seeds, place the period across the Europe/Berlin autumn clock change (2026-10-25).
    base_day = datetime(2026, 10, 23, 0, 0, tzinfo=tz) if zone_name == 'Europe/Berlin' else datetime(2026, 10, 11, 0, 0, tzinfo=tz)

    def at(day_offset, hour, minute=0):
        day = (base_day + timedelta(days=day_offset)).date()
        return datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)

    shifts = []
    focus_ids = []
    shift_seq = 0

    def add_shift(ws_id, type_id, loc_id, svcs, s_dt, e_dt, parts, *, in_focus):
        nonlocal shift_seq
        shift_seq += 1
        sid = f'sh-{seed}-{shift_seq:03d}'
        row = _shift_row(sid, ws_id, type_id, loc_id, svcs, s_dt, e_dt, parts)
        shifts.append(row)
        if in_focus:
            focus_ids.append(sid)
        return row

    locs = (LOC_A, LOC_B, LOC_C)
    svcs_choices = ([SVC_0], [SVC_1], [SVC_0, SVC_1])

    # 1. Previous published rota (day_offset -2, -1) including a last night ending at 08:00 on day 0.
    for p_idx, pid in enumerate(other_candidates[:4]):
        t = rng.choice(TYPES)
        if p_idx % 2 == 0:
            # Last night of prev rota: 20:00 on day -1 -> 08:00 on day 0 (cross-midnight border duty!)
            add_shift('ws-prev', 'type-night', rng.choice(locs), rng.choice(svcs_choices),
                      at(-1, 20), at(0, 8), [(pid, rng.choice((False, True)), None, None)], in_focus=False)
        else:
            # Evening on day -1: 14:00 -> 22:00
            add_shift('ws-prev', t, rng.choice(locs), rng.choice(svcs_choices),
                      at(-1, 14), at(-1, 22), [(pid, rng.choice((False, True)), None, None)], in_focus=False)

    # 2. Current draft rota (day_offset 0..4): open target duties + surrounding split, night, nested duties.
    # Open shift A: day 0 morning (12:00-16:00) — tests rest after prev-rota last night (4h gap) & next-day transitions!
    open_a = add_shift('ws-draft', rng.choice(('type-day', 'type-clinic')), LOC_B, [SVC_0],
                       at(0, 12), at(0, 16), [(open_owner, False, None, None)], in_focus=True)
    # Open shift B: day 2 afternoon (14:00-18:00) — surrounded by split duties, nested duties, and night shifts.
    open_b = add_shift('ws-draft', rng.choice(TYPES), LOC_A, [SVC_1],
                       at(2, 14), at(2, 18), [(open_owner, rng.choice((False, True)), None, None)], in_focus=True)
    # Open shift C: day 4 last night (20:00 -> day 5 08:00) — tests rest & next-day against next published rota!
    open_c = add_shift('ws-draft', 'type-night', LOC_A, [SVC_0],
                       at(4, 20), at(5, 8), [(open_owner, False, None, None)], in_focus=True)

    # Populate varied duties for `other_candidates` across days 0..4:
    # - Split duties on day 2 (morning 08:00-11:00 and late evening 20:00-23:00)
    # - Nested/overlapping earlier duties on day 2 for one candidate (06:00-13:00 AND 09:00-11:00 -> latest end is 13:00!)
    # - Hidden-rest-gap configuration on day 2 (named duty 08:00-10:00 + unnamed short duty 11:00-12:00 before open 14:00)
    nested_pid = other_candidates[0]
    add_shift('ws-draft', 'type-day', LOC_A, [SVC_0], at(2, 6), at(2, 13),
              [(nested_pid, False, None, None)], in_focus=True)
    add_shift('ws-draft', 'type-clinic', LOC_B, [SVC_1], at(2, 9), at(2, 11),
              [(nested_pid, False, None, None)], in_focus=True)

    hidden_pid = other_candidates[1]
    add_shift('ws-draft', 'type-oncall', LOC_A, [SVC_0], at(2, 6), at(2, 10),
              [(hidden_pid, False, None, None)], in_focus=True)
    add_shift('ws-draft', 'type-clinic', LOC_C, [SVC_1], at(2, 11), at(2, 12),
              [(hidden_pid, False, None, None)], in_focus=True)

    # Random additional duties (including split duties, nights, and adjacent days) for remaining candidates
    slots = [
        (0, 8, 0, 11, 30),
        (0, 17, 0, 21, 0),
        (1, 8, 1, 12, 0),
        (1, 13, 1, 17, 0),
        (1, 20, 2, 7, 0),    # night shift ending day 2 morning
        (2, 8, 2, 12, 0),    # split morning before open_b (2h gap)
        (2, 19, 2, 22, 0),   # split evening after open_b (1h gap)
        (2, 23, 3, 6, 0),    # night starting 5h after open_b
        (3, 8, 3, 12, 0),
        (3, 18, 4, 6, 0),
        (4, 8, 4, 14, 0),
        (4, 15, 4, 19, 0),   # 1h before open_c
    ]
    for d1, h1, d2, h2, m2 in slots:
        chosen = rng.sample(other_candidates[2:], k=rng.randint(1, 3))
        add_shift(
            'ws-draft', rng.choice(TYPES), rng.choice(locs), rng.choice(svcs_choices),
            at(d1, h1), at(d2, h2, m2),
            [(pid, rng.choice((False, True)), None, None) for pid in chosen],
            in_focus=True,
        )

    # 3. Next published rota (day_offset 5): morning duties after draft's last night!
    for pid in rng.sample(other_candidates, k=4):
        start_h = rng.choice((9, 10, 12, 16, 20))
        add_shift('ws-next', rng.choice(('type-day', 'type-clinic', 'type-evening')), rng.choice(locs),
                  rng.choice(svcs_choices), at(5, start_h), at(5, min(23, start_h + 4)),
                  [(pid, rng.choice((False, True)), None, None)], in_focus=False)

    # External commitments:
    # - `ext_only_candidate` has NO institutional duties, only an external commitment near open_b (either before or after)
    availability = []
    if seed % 2 == 0:
        ext_s, ext_e = at(2, 6), at(2, 11)   # 3h before open_b (14:00)
    else:
        ext_s, ext_e = at(2, 20), at(2, 23)  # 2h after open_b (18:00)
    availability.append({
        'id': f'ext-{seed}-0', 'person_id': ext_only_candidate, 'kind': 'external_commitment',
        'start': ext_s.isoformat(), 'end': ext_e.isoformat(),
    })
    # Also give one other candidate an external commitment near open_a or open_c
    ext_other = rng.choice(other_candidates)
    availability.append({
        'id': f'ext-{seed}-1', 'person_id': ext_other, 'kind': 'external_commitment',
        'start': at(0, 7).isoformat(), 'end': at(0, 10).isoformat(),
    })

    # Policies: several rest limits per person/department with varied thresholds & scopes,
    # travel buffers, and next-day limits covering all combinations of from_type_ids / to_type_ids.
    policies = [
        # Unscoped rest limits at multiple thresholds
        _policy_row(f'mr-unscoped-4-{seed}', {'kind': 'min_rest', 'hours': 4}),
        _policy_row(f'mr-unscoped-11-{seed}', {'kind': 'min_rest', 'hours': 11}),
        # Scoped to a specific duty type (may name ONLY the other duty of a pair!)
        _policy_row(f'mr-night-14-{seed}', {'kind': 'min_rest', 'hours': 14}, {'assignment_type_id': 'type-night'}),
        _policy_row(f'mr-oncall-8-{seed}', {'kind': 'min_rest', 'hours': 8}, {'assignment_type_id': 'type-oncall'}),
        _policy_row(f'mr-day-6-{seed}', {'kind': 'min_rest', 'hours': 6}, {'assignment_type_id': 'type-day'}),
        # Scoped to specific people (different thresholds per person)
        _policy_row(f'mr-person-a-{seed}', {'kind': 'min_rest', 'hours': 16}, {'person_id': other_candidates[0]}),
        _policy_row(f'mr-person-b-{seed}', {'kind': 'min_rest', 'hours': 3}, {'person_ids': [other_candidates[1], ext_only_candidate]}),
        _policy_row(f'mr-person-empty-{seed}', {'kind': 'min_rest', 'hours': 24}, {'person_id': empty_candidate}),
        # Scoped by service / location
        _policy_row(f'mr-svc-{seed}', {'kind': 'min_rest', 'hours': 10}, {'service_id': SVC_0}),
        # Travel buffers (both leaf-to-leaf and parent-ancestor-to-leaf)
        _policy_row(f'tb-ab-90-{seed}', {'kind': 'travel_buffer', 'from_location_id': LOC_A, 'to_location_id': LOC_B, 'minutes': 90}),
        _policy_row(f'tb-root-c-180-{seed}', {'kind': 'travel_buffer', 'from_location_id': LOC_ROOT, 'to_location_id': LOC_C, 'minutes': 180}),
        # Next-day limits covering: from-only, to-only, both, neither, overtime-only, scope naming other duty, person-scoped
        _policy_row(f'ft-night-day-{seed}', {'kind': 'forbidden_transition', 'from_type_ids': ['type-night'], 'to_type_ids': ['type-day', 'type-clinic']}),
        _policy_row(f'ft-day-evening-{seed}', {'kind': 'forbidden_transition', 'from_type_ids': ['type-day'], 'to_type_ids': ['type-evening']}),
        _policy_row(f'ft-both-clinic-{seed}', {'kind': 'forbidden_transition', 'from_type_ids': ['type-clinic'], 'to_type_ids': ['type-clinic']}),
        _policy_row(f'ft-unrelated-{seed}', {'kind': 'forbidden_transition', 'from_type_ids': ['type-oncall'], 'to_type_ids': ['type-evening']}),
        _policy_row(f'ft-ot-only-{seed}', {'kind': 'forbidden_transition', 'from_type_ids': ['type-night', 'type-day'], 'to_type_ids': ['type-day', 'type-night'], 'overtime_only': True}),
        _policy_row(f'ft-other-scope-{seed}', {'kind': 'forbidden_transition', 'from_type_ids': ['type-night'], 'to_type_ids': ['type-day']},
                    {'assignment_type_id': 'type-night'}),
        _policy_row(f'ft-person-{seed}', {'kind': 'forbidden_transition', 'from_type_ids': ['type-evening', 'type-day'], 'to_type_ids': ['type-day', 'type-clinic']},
                    {'person_id': rng.choice(other_candidates)}),
    ]
    if include_counting:
        policies.append(_policy_row(f'md-week-{seed}', {'kind': 'max_duties', 'maximum': 6, 'window': 'week'}))
    rng.shuffle(policies)

    # Approved exception on one rest rule for one candidate so fallback to subsequent rules is exercised
    exceptions = [{
        'id': f'exc-{seed}',
        'policy_id': f'mr-unscoped-11-{seed}',
        'person_id': other_candidates[2],
        'status': 'approved',
        'start': at(-2, 0).isoformat(),
        'end': at(6, 0).isoformat(),
    }]

    source = {
        'organisation': {'timezone': zone_name, 'week_start': 0},
        'department': {'id': DEPT_ID, 'generation_defaults': {}},
        'workspace': {
            'id': 'ws-draft',
            'department_id': DEPT_ID,
            'starts_on': (base_day).date().isoformat(),
            'ends_on': (base_day + timedelta(days=5)).date().isoformat(),
        },
        'fingerprint': f'fp-4940-{seed}',
        'people': {pid: {'id': pid, 'display_name': f'Staff {pid}', 'active': True} for pid in people_ids},
        'types': {
            tid: {'id': tid, 'department_id': DEPT_ID, 'name': tid, 'revision': 1,
                  'active': True, 'starts_on': '2020-01-01', 'ends_on': None,
                  'definition': _TYPE_DEF}
            for tid in TYPES
        },
        'location_types': {
            'lt-room': {'id': 'lt-room', 'name': 'Room', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
        },
        'locations': {
            LOC_ROOT: {'id': LOC_ROOT, 'parent_id': None, 'location_type_id': 'lt-room', 'capacity': 10, 'name': 'Campus', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
            LOC_A: {'id': LOC_A, 'parent_id': LOC_ROOT, 'location_type_id': 'lt-room', 'capacity': 10, 'name': 'Site A', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
            LOC_B: {'id': LOC_B, 'parent_id': LOC_ROOT, 'location_type_id': 'lt-room', 'capacity': 10, 'name': 'Site B', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
            LOC_C: {'id': LOC_C, 'parent_id': None, 'location_type_id': 'lt-room', 'capacity': 10, 'name': 'Site C', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
        },
        'closures': [],
        'bookings': [],
        'services': {
            SVC_0: {'id': SVC_0, 'name': 'Clinic 0', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
            SVC_1: {'id': SVC_1, 'name': 'Clinic 1', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
        },
        'categories': {
            RANK_ID: {'id': RANK_ID, 'name': 'Staff', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
        },
        'capabilities': {},
        'programmes': {},
        'cohorts': {},
        'rotation_types': {},
        'memberships': [
            {'person_id': pid, 'department_id': DEPT_ID, 'category_id': RANK_ID, 'starts_on': '2020-01-01', 'ends_on': None}
            for pid in people_ids
        ],
        'eligibilities': [
            {'person_id': pid, 'service_id': svc, 'department_id': DEPT_ID, 'starts_on': '2020-01-01', 'ends_on': None, 'withdrawn': False}
            for pid in people_ids for svc in (SVC_0, SVC_1)
        ],
        'grants': [],
        'availability': availability,
        'rotations': [],
        'exceptions': exceptions,
        'policies': policies,
        'scheduling_facts': [],
        'wishes': [],
        'events': [],
        'shifts': shifts,
        'focus_ids': focus_ids,
    }
    return source, [open_a, open_b, open_c], set(people_ids), empty_candidate, ext_only_candidate


def _disable_shortcuts(monkeypatch):
    """Turn off the #4940 precheck shortcuts to obtain the exact unoptimized reference behaviour."""
    monkeypatch.setattr(validation, 'forbidden_transition_concerns', lambda rule, assignment_type_id: True)
    monkeypatch.setattr(validation, 'shortest_rest_hours', lambda data, pid, mine, start, end: -1e9)
    monkeypatch.setattr(validation, 'named_people', lambda scope: None)


def _check_all_open_shifts(monkeypatch, source, open_shifts, people, *, best):
    """Evaluate every open shift with a fresh index and return deterministic normalized results plus the
    exact `(shift_id, person_ids)` pairs that bypassed `cheap_exclusion` and ran a full validator trial."""
    full_trials = []
    orig_eval = staffing.evaluate

    def track_eval(data, *args, **kwargs):
        if ('_staffing_baseline' not in data and '_partial' not in data
                and not kwargs.get('quota_only') and not data.get('_skip_staffing_quota')
                and data.get('person_rule_subjects') and data.get('focus_ids')):
            full_trials.append((data['focus_ids'][0], tuple(sorted(data['person_rule_subjects']))))
        return orig_eval(data, *args, **kwargs)

    monkeypatch.setattr(staffing, 'evaluate', track_eval)
    out = []
    for shift in open_shifts:
        replaced = shift['participants'][0]
        rows, slot = staffing.check_people(source, shift, replaced, people, best=best)
        out.append((shift['id'], slot, rows))
    return out, full_trials


def _assert_equivalence_on_corpus(monkeypatch, seeds=range(16), *, mutate_actual=None):
    """Compare optimized vs unoptimized ranking across randomized multi-rota scenarios.
    Returns counts of observed exclusion reasons and offered outcomes to prove non-vacuous coverage."""
    seen_codes = set()
    seen_statuses = set()
    empty_offered = 0
    for seed in seeds:
        zone_name = 'Europe/Berlin' if seed % 5 == 0 else 'Etc/GMT-2'
        include_counting = (seed % 4 == 3)
        source, open_shifts, people, empty_pid, _ = _random_multi_rota_snapshot(
            seed, zone_name=zone_name, include_counting=include_counting,
        )
        for best in (True, False):
            with monkeypatch.context() as mp:
                if mutate_actual is not None:
                    mutate_actual(mp)
                actual, actual_trials = _check_all_open_shifts(mp, source, open_shifts, people, best=best)
            with monkeypatch.context() as mp:
                _disable_shortcuts(mp)
                expected, expected_trials = _check_all_open_shifts(mp, source, open_shifts, people, best=best)
            assert actual == expected, f'Divergence on seed={seed} best={best} zone={zone_name}'
            assert actual_trials == expected_trials, f'Full-trial set divergence on seed={seed} best={best} zone={zone_name}'
            if not best:
                for _, _, rows in actual:
                    for row in rows:
                        seen_statuses.add(row['status'])
                        for f in row['findings']:
                            seen_codes.add(f['code'])
                        if row['person_id'] == empty_pid and row['status'] == 'ok':
                            empty_offered += 1
        # Also verify batch best_replacements across all 3 border & mid-rota open duties together.
        targets = {(s['id'], s['participants'][0]['person_id']): [f'k-{i}'] for i, s in enumerate(open_shifts)}
        with monkeypatch.context() as mp:
            if mutate_actual is not None:
                mutate_actual(mp)
            actual_batch = issues.best_replacements(source, targets, people)
        with monkeypatch.context() as mp:
            _disable_shortcuts(mp)
            expected_batch = issues.best_replacements(source, targets, people)
        assert actual_batch == expected_batch, f'Batch divergence on seed={seed}'
    return seen_codes, seen_statuses, empty_offered


def test_randomized_equivalence_oracle_matches_unoptimized_for_all_candidates_and_reasons(monkeypatch):
    """Across randomized 3-rota scenarios (borders on both sides, nights, split & nested duties,
    external commitments, DST, multiple rest/travel/next-day rules, and candidates with no other duties),
    ranking produces identical offered candidates, excluded candidates, and exclusion reasons."""
    seen_codes, seen_statuses, empty_offered = _assert_equivalence_on_corpus(monkeypatch, seeds=range(16))
    assert {'MIN_REST', 'TRAVEL_BUFFER', 'FORBIDDEN_TRANSITION'} <= seen_codes
    assert {'ok', 'blocked'} <= seen_statuses
    assert empty_offered > 0


_ORIG_SHORTEST = validation.shortest_rest_hours
_ORIG_PAIR_SCOPE = validation.pair_scope


@pytest.mark.parametrize('mutation_name,patch', [
    ('next_day_skips_to_list',
     lambda mp: mp.setattr(validation, 'forbidden_transition_concerns',
                           lambda rule, tid: tid in rule['from_type_ids'])),
    ('next_day_skips_from_list',
     lambda mp: mp.setattr(validation, 'forbidden_transition_concerns',
                           lambda rule, tid: tid in rule['to_type_ids'])),
    ('shortest_rest_ignores_duties_after',
     lambda mp: mp.setattr(validation, 'shortest_rest_hours',
                           lambda data, pid, mine, start, end: (
                               duration_hours(max(b for _, _, a, b in mine if a < start), start)
                               if any(a < start for _, _, a, _ in mine) else None))),
    ('shortest_rest_ignores_external_commitments',
     lambda mp: mp.setattr(validation, 'shortest_rest_hours',
                           lambda data, pid, mine, start, end: _ORIG_SHORTEST(
                               {**data, 'availability': []}, pid, mine, start, end))),
    ('shortest_rest_uses_last_starting_not_latest_end',
     lambda mp: mp.setattr(validation, 'shortest_rest_hours',
                           lambda data, pid, mine, start, end: (
                               duration_hours(
                                   max(((a, b) for _, _, a, b in mine if a < start), key=lambda ab: ab[0])[1],
                                   start)
                               if any(a < start for _, _, a, _ in mine) else None))),
    ('shortest_rest_adds_rounding_slack',
     lambda mp: mp.setattr(validation, 'shortest_rest_hours',
                           lambda data, pid, mine, start, end: (
                               None if (v := _ORIG_SHORTEST(data, pid, mine, start, end)) is None else v + 2.5))),
    ('rest_limit_skips_when_open_duty_not_in_scope',
     lambda mp: mp.setattr(validation, 'pair_scope',
                           lambda data, policy, pid: (
                               lambda row: (
                                   False if policy['definition']['rule']['kind'] == 'min_rest'
                                   and policy['definition']['scope'].get('assignment_type_id') is not None
                                   and row[0].get('assignment_type_id') == policy['definition']['scope']['assignment_type_id']
                                   and row[0]['id'] not in data.get('focus_ids', ())
                                   else _ORIG_PAIR_SCOPE(data, policy, pid)(row))))),
])
def test_equivalence_oracle_catches_deliberately_wrong_shortcuts(monkeypatch, mutation_name, patch):
    """A deliberately wrong shortcut must make the equivalence oracle FAIL."""
    with pytest.raises(AssertionError):
        _assert_equivalence_on_corpus(monkeypatch, seeds=range(6), mutate_actual=patch)


@pytest.mark.parametrize('kind,rule,gap_seconds,should_block', [
    # min_rest integer & fractional hour boundaries: exact threshold passes, 1s short blocks
    ('min_rest', {'kind': 'min_rest', 'hours': 11}, 11 * 3600, False),
    ('min_rest', {'kind': 'min_rest', 'hours': 11}, 11 * 3600 - 1, True),
    ('min_rest', {'kind': 'min_rest', 'hours': 11.5}, 11 * 3600 + 1800, False),
    ('min_rest', {'kind': 'min_rest', 'hours': 11.5}, 11 * 3600 + 1799, True),
    ('min_rest', {'kind': 'min_rest', 'hours': 0.5}, 1800, False),
    ('min_rest', {'kind': 'min_rest', 'hours': 0.5}, 1799, True),
    # travel_buffer exact minute boundaries (including repeating binary fraction 20/60)
    ('travel_buffer', {'kind': 'travel_buffer', 'from_location_id': LOC_A, 'to_location_id': LOC_B, 'minutes': 20}, 20 * 60, False),
    ('travel_buffer', {'kind': 'travel_buffer', 'from_location_id': LOC_A, 'to_location_id': LOC_B, 'minutes': 20}, 20 * 60 - 1, True),
    ('travel_buffer', {'kind': 'travel_buffer', 'from_location_id': LOC_A, 'to_location_id': LOC_B, 'minutes': 45}, 45 * 60, False),
    ('travel_buffer', {'kind': 'travel_buffer', 'from_location_id': LOC_A, 'to_location_id': LOC_B, 'minutes': 45}, 45 * 60 - 1, True),
])
@pytest.mark.parametrize('side', ['before', 'after', 'external_before', 'external_after'])
def test_shortest_rest_hours_matches_workload_gaps_at_exact_boundaries(kind, rule, gap_seconds, should_block, side):
    """shortest_rest_hours measures exact UTC elapsed rest identically to workload_gaps for every
    min_rest and travel_buffer threshold, on both sides of the open duty and with external commitments."""
    tz = ZoneInfo('Europe/Berlin')
    # Place open duty across the Europe/Berlin DST fall-back night (2026-10-25 03:00 CEST -> 02:00 CET)
    open_start = aware(datetime(2026, 10, 25, 10, 0, tzinfo=tz))
    open_end = aware(datetime(2026, 10, 25, 14, 0, tzinfo=tz))
    open_loc = LOC_B if side in {'before', 'external_before'} else LOC_A
    other_loc = LOC_A if side in {'before', 'external_before'} else LOC_B

    if side in {'before', 'external_before'}:
        other_end = open_start - timedelta(seconds=gap_seconds)
        other_start = other_end - timedelta(hours=4)
    else:
        other_start = open_end + timedelta(seconds=gap_seconds)
        other_end = other_start + timedelta(hours=4)

    mine = []
    availability = []
    if side.startswith('external_'):
        availability.append({'id': 'ext-1', 'person_id': 'p1', 'kind': 'external_commitment',
                             'start': other_start.isoformat(), 'end': other_end.isoformat()})
    else:
        other_shift = {'id': 'other', 'location_id': other_loc, 'assignment_type_id': 'type-day', 'service_ids': [SVC_0]}
        mine.append((other_shift, {'person_id': 'p1', 'overtime': False}, other_start, other_end))

    open_shift = {'id': 'open', 'location_id': open_loc, 'assignment_type_id': 'type-day', 'service_ids': [SVC_0]}
    open_cand = {'person_id': 'p1', 'overtime': False}
    data = {
        'organisation': {'timezone': 'Europe/Berlin', 'week_start': 0},
        'locations': {
            LOC_A: {'id': LOC_A, 'parent_id': None},
            LOC_B: {'id': LOC_B, 'parent_id': None},
        },
        'types': {'type-day': {'id': 'type-day', 'department_id': DEPT_ID}},
        'availability': availability,
        '_person_rows': {'availability': {'p1': availability}},
    }
    policy = _policy_row('pol', rule)
    entries = sorted([*mine, (open_shift, open_cand, open_start, open_end)], key=lambda r: (r[2], r[3], r[0]['id']))
    selected, _ = validation.workload_selected(data, policy, 'p1', entries)
    gaps = list(validation.workload_gaps(data, rule, selected, {'open'}, names=(lambda _: True) if kind == 'min_rest' else None))
    shortest = validation.shortest_rest_hours(data, 'p1', mine, open_start, open_end)
    required = validation.rest_required_hours(rule)

    assert len(gaps) == 1
    assert shortest == gaps[0]['actual_hours']
    assert (shortest < required) is should_block
    assert (gaps[0]['actual_hours'] < gaps[0]['required_hours']) is should_block


def test_shortest_rest_hours_handles_empty_nested_and_hidden_gaps():
    """Confirm shortest_rest_hours returns None with no other duties, takes max end across nested
    earlier duties, and stays <= every hidden_rest_gaps pair."""
    tz = ZoneInfo('UTC')
    open_start = datetime(2026, 10, 12, 16, 0, tzinfo=tz)
    open_end = datetime(2026, 10, 12, 20, 0, tzinfo=tz)
    data = {'availability': [], '_person_rows': {'availability': {}}}

    # No duties beside this one
    assert validation.shortest_rest_hours(data, 'p1', [], open_start, open_end) is None

    # Nested earlier duties: earlier-starting (06:00-15:00) ends AFTER later-starting (10:00-12:00)
    s_long = {'id': 'long', 'location_id': LOC_A, 'assignment_type_id': 'type-night', 'service_ids': []}
    s_short = {'id': 'short', 'location_id': LOC_A, 'assignment_type_id': 'type-day', 'service_ids': []}
    mine = [
        (s_long, {'person_id': 'p1', 'overtime': False}, datetime(2026, 10, 12, 6, 0, tzinfo=tz), datetime(2026, 10, 12, 15, 0, tzinfo=tz)),
        (s_short, {'person_id': 'p1', 'overtime': False}, datetime(2026, 10, 12, 10, 0, tzinfo=tz), datetime(2026, 10, 12, 12, 0, tzinfo=tz)),
    ]
    assert validation.shortest_rest_hours(data, 'p1', mine, open_start, open_end) == 1.0

    # Hidden rest gap: named duty 08:00-11:00 (gap 5h) behind unnamed duty 13:00-14:00 (gap 2h) -> shortest is 2h <= 5h
    s_named = {'id': 'named', 'location_id': LOC_A, 'assignment_type_id': 'type-night', 'service_ids': []}
    s_unnamed = {'id': 'unnamed', 'location_id': LOC_A, 'assignment_type_id': 'type-day', 'service_ids': []}
    mine_hidden = [
        (s_named, {'person_id': 'p1', 'overtime': False}, datetime(2026, 10, 12, 8, 0, tzinfo=tz), datetime(2026, 10, 12, 11, 0, tzinfo=tz)),
        (s_unnamed, {'person_id': 'p1', 'overtime': False}, datetime(2026, 10, 12, 13, 0, tzinfo=tz), datetime(2026, 10, 12, 14, 0, tzinfo=tz)),
    ]
    shortest = validation.shortest_rest_hours(data, 'p1', mine_hidden, open_start, open_end)
    assert shortest == 2.0
    entries = [*mine_hidden, ({'id': 'open', 'location_id': LOC_A, 'assignment_type_id': 'type-day', 'service_ids': []},
                              {'person_id': 'p1', 'overtime': False}, open_start, open_end)]
    gaps = list(validation.workload_gaps(
        {'organisation': {'timezone': 'UTC'}}, {'kind': 'min_rest', 'hours': 6}, entries, {'open'},
        names=lambda row: row[0]['id'] == 'named'))
    assert len(gaps) == 1 and gaps[0]['previous']['id'] == 'named' and gaps[0]['actual_hours'] == 5.0
    assert shortest <= gaps[0]['actual_hours']


def test_cheap_exclusion_skips_irrelevant_next_day_and_satisfied_rest_limits_call_counts(monkeypatch):
    """Deterministic work check: irrelevant next-day rules never call forbidden_transition_pairs,
    and candidates whose shortest rest already satisfies a rest rule never call workload_gaps for it."""
    source, open_shifts, people, empty_pid, _ = _random_multi_rota_snapshot(0)
    # Build a focused snapshot with:
    # - 5 irrelevant forbidden_transition rules (neither list contains open duty type)
    # - 1 relevant forbidden_transition rule
    # - 3 min_rest rules (2h, 6h, 12h) + 2 person-scoped min_rest rules naming someone else
    open_shift = deepcopy(open_shifts[1])  # day 2, 14:00-18:00
    open_shift['assignment_type_id'] = 'type-day'
    open_type = 'type-day'
    source = deepcopy(source)
    source['shifts'] = [s for s in source['shifts'] if s['id'] != open_shift['id']] + [open_shift]
    source['policies'] = [
        *(_policy_row(f'ft-irrel-{i}', {'kind': 'forbidden_transition', 'from_type_ids': ['type-oncall'], 'to_type_ids': ['type-evening']})
          for i in range(5)),
        _policy_row('ft-rel', {'kind': 'forbidden_transition', 'from_type_ids': ['type-night'], 'to_type_ids': [open_type]}),
        _policy_row('mr-2', {'kind': 'min_rest', 'hours': 2}),
        _policy_row('mr-6', {'kind': 'min_rest', 'hours': 6}),
        _policy_row('mr-12', {'kind': 'min_rest', 'hours': 12}),
        _policy_row('mr-other-1', {'kind': 'min_rest', 'hours': 24}, {'person_id': 'nonexistent-person-1'}),
        _policy_row('mr-other-2', {'kind': 'min_rest', 'hours': 24}, {'person_id': 'nonexistent-person-2'}),
    ]
    replaced = open_shift['participants'][0]

    ft_calls = []
    gap_calls = []
    in_evaluate = [0]
    orig_ft = validation.forbidden_transition_pairs
    orig_wg = validation.workload_gaps
    orig_eval = staffing.evaluate

    def track_eval(*a, **kw):
        in_evaluate[0] += 1
        try:
            return orig_eval(*a, **kw)
        finally:
            in_evaluate[0] -= 1

    def track_ft(rule, *a, **kw):
        if in_evaluate[0] == 0:
            ft_calls.append((tuple(rule['from_type_ids']), tuple(rule['to_type_ids'])))
        return orig_ft(rule, *a, **kw)

    def track_wg(data, rule, *a, **kw):
        if in_evaluate[0] == 0:
            gap_calls.append(rule['hours'])
        return orig_wg(data, rule, *a, **kw)

    monkeypatch.setattr(staffing, 'evaluate', track_eval)
    monkeypatch.setattr(validation, 'forbidden_transition_pairs', track_ft)
    monkeypatch.setattr(validation, 'workload_gaps', track_wg)

    # 1. Candidate with NO duties beside the open shift: 0 forbidden_transition_pairs and 0 workload_gaps!
    rows_empty, _ = staffing.check_people(source, open_shift, replaced, {empty_pid}, best=False)
    assert len(rows_empty) == 1 and rows_empty[0]['status'] == 'ok'
    assert ft_calls == []
    assert gap_calls == []

    # 2. All candidates: irrelevant forbidden_transition rules are NEVER searched;
    # person-scoped 24h rules for non-candidates are NEVER searched!
    rows_all, _ = staffing.check_people(source, open_shift, replaced, people, best=False)
    assert all(('type-oncall',) != fr for fr, _ in ft_calls)
    assert 24 not in gap_calls
    assert len(ft_calls) <= len(people) - 2  # at most 1 relevant ft rule per candidate with duties

    # And exact equivalence with unoptimized baseline holds!
    with monkeypatch.context() as mp:
        _disable_shortcuts(mp)
        expected_all, _ = staffing.check_people(source, open_shift, replaced, people, best=False)
    assert rows_all == expected_all


def test_cross_rota_real_db_replacement_ranking_equivalence_across_both_borders(h, monkeypatch):
    """Real migrated DB test: published Rota A (last night) + draft Rota B (open border duties)
    + published Rota C (first morning), with cross-border rest and next-day rules naming only the
    other rota's duty type."""
    owner, cand_prev, cand_next, *rest_people = h.seed['people']
    night, day, clinic = (
        h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01',
                                         'definition': {'requirements': [{'minimum': 1}]}})['record']['id']
        for name in ('Border Night', 'Border Day', 'Border Clinic')
    )
    # Rest limit naming ONLY Night (other duty on prev rota), rest limit naming ONLY Day (other duty on next rota),
    # next-day limit Night -> Day, and unrelated next-day limit Clinic -> Clinic.
    h.policy({'kind': 'min_rest', 'hours': 11}, {'assignment_type_id': night})
    h.policy({'kind': 'min_rest', 'hours': 11}, {'assignment_type_id': day})
    h.policy({'kind': 'forbidden_transition', 'from_type_ids': [night], 'to_type_ids': [day]})
    h.policy({'kind': 'forbidden_transition', 'from_type_ids': [clinic], 'to_type_ids': [clinic]})

    # Published Rota A: 2026-10-04 .. 2026-10-11 with cand_prev on its last night (ending 11 Oct 08:00)
    wa = fast_workspace(h, start='2026-10-04', end='2026-10-11')
    wa = fast_shift(h, wa, start='2026-10-10T20:00:00+02:00', end='2026-10-11T08:00:00+02:00',
                    people=[cand_prev], typ=night)['workspace']
    fast_publish(h, wa)

    # Published Rota C: 2026-10-18 .. 2026-10-25 with cand_next on its first morning (starting 18 Oct 12:00)
    wc = fast_workspace(h, start='2026-10-18', end='2026-10-25')
    wc = fast_shift(h, wc, start='2026-10-18T12:00:00+02:00', end='2026-10-18T16:00:00+02:00',
                    people=[cand_next], typ=day)['workspace']
    fast_publish(h, wc)

    # Draft Rota B: 2026-10-11 .. 2026-10-18 with open Day on 11 Oct 12:00 and open Night on 17 Oct 20:00
    wb = fast_workspace(h, start='2026-10-11', end='2026-10-18')
    first_day = fast_shift(h, wb, start='2026-10-11T12:00:00+02:00', end='2026-10-11T16:00:00+02:00',
                           people=[owner], typ=day)
    last_night = fast_shift(h, first_day['workspace'], start='2026-10-17T20:00:00+02:00', end='2026-10-18T08:00:00+02:00',
                            people=[owner], typ=night)
    source = h.snapshot(last_night['workspace'])
    people = set(source['people'])
    targets = {
        (first_day['shift_id'], owner): ['border-prev'],
        (last_night['shift_id'], owner): ['border-next'],
    }

    actual_batch = issues.best_replacements(source, targets, people)
    expected_ref = reference_replacements(source, targets, people)
    with monkeypatch.context() as mp:
        _disable_shortcuts(mp)
        expected_unopt = issues.best_replacements(source, targets, people)
    assert actual_batch == expected_unopt == expected_ref

    # Confirm cand_prev is blocked on first_day (by prev rota's last night) and cand_next is blocked on last_night (by next rota's first morning)
    by_id = {s['id']: s for s in source['shifts']}
    rows_first, _ = staffing.check_people(source, by_id[first_day['shift_id']], by_id[first_day['shift_id']]['participants'][0], people, best=False)
    rows_last, _ = staffing.check_people(source, by_id[last_night['shift_id']], by_id[last_night['shift_id']]['participants'][0], people, best=False)
    prev_row = next(r for r in rows_first if r['person_id'] == cand_prev)
    next_row = next(r for r in rows_last if r['person_id'] == cand_next)
    assert prev_row['status'] == 'blocked' and any(f['code'] in {'MIN_REST', 'FORBIDDEN_TRANSITION'} for f in prev_row['findings'])
    assert next_row['status'] == 'blocked' and any(f['code'] in {'MIN_REST', 'FORBIDDEN_TRANSITION'} for f in next_row['findings'])
    # And exact match with unoptimized for full rows too
    with monkeypatch.context() as mp:
        _disable_shortcuts(mp)
        assert rows_first == staffing.check_people(source, by_id[first_day['shift_id']], by_id[first_day['shift_id']]['participants'][0], people, best=False)[0]
        assert rows_last == staffing.check_people(source, by_id[last_night['shift_id']], by_id[last_night['shift_id']]['participants'][0], people, best=False)[0]
