"""Compact frozen reason-only storage for `_candidate_evidence_cache` (#4257)."""
import gc
import tracemalloc
from copy import deepcopy

import pytest

from packages.domain import candidate_evidence as candidates
from packages.domain.time import aware
from tests.test_finding_causes import policy as make_policy
from tests.test_schedule_score import data as make_data, shift as make_shift


def _snapshot_with_case(case):
    session = make_shift(f'shift-{case}', 5, [])
    snapshot = make_data([session])
    snapshot['policies'] = []
    if case == 'eligible':
        pass
    elif case == 'single':
        snapshot['availability'] = [{
            'id': 'leave-1',
            'person_id': 'a',
            'start': session['start'],
            'end': session['end'],
        }]
    elif case == 'multi':
        session['service_ids'] = ['clinic-a', 'clinic-b']
        session['type_snapshot']['definition']['allowed_category_ids'] = ['other-rank']
        snapshot['availability'] = [{
            'id': 'leave-1',
            'person_id': 'a',
            'start': session['start'],
            'end': session['end'],
        }]
        snapshot['rotations'] = [{
            'id': 'rot-1',
            'person_id': 'a',
            'department_available': False,
            'starts_on': '2026-10-01',
            'ends_on': '2026-11-01',
        }]
        make_policy(snapshot, {
            'kind': 'restriction',
            'weekdays': list(range(7)),
            'start_time': '00:00',
            'end_time': '24:00',
        })
    return snapshot, session


@pytest.mark.parametrize('case', ['eligible', 'single', 'multi'])
def test_cached_evidence_and_eligibility_match_uncached(case, monkeypatch):
    snapshot, session = _snapshot_with_case(case)
    uncached = candidates.candidate_evidence(snapshot, 'a', session)
    uncached_eligible = candidates.candidate_eligible(snapshot, 'a', session)

    cache = {}
    cached_snapshot = {
        **snapshot,
        '_candidate_evidence_cache': cache,
        '_candidate_evidence_policy_source': snapshot['policies'],
    }
    first = candidates.candidate_evidence(cached_snapshot, 'a', session)
    second = candidates.candidate_evidence(cached_snapshot, 'a', session)

    assert first == uncached
    assert second == uncached
    assert tuple(second.keys()) == tuple(uncached.keys())
    assert second['boundary'] == uncached['boundary']

    # Eligible entries store the singleton empty tuple ().
    bucket = cache[id(snapshot['policies'])]
    assert bucket[0] is snapshot['policies']
    stored = next(iter(bucket[1].values()))
    empty_tuple = ()
    if case == 'eligible':
        assert stored is empty_tuple
    else:
        assert isinstance(stored, tuple) and len(stored) == len(uncached['exclusions'])

    # candidate_eligible() cache hit must not thaw reason dicts.
    def _fail_thaw(_frozen):
        raise AssertionError('candidate_eligible() should not thaw cached reasons')

    monkeypatch.setattr(candidates, '_thaw_reasons', _fail_thaw)
    assert (
        candidates.candidate_eligible(cached_snapshot, 'a', session)
        is uncached_eligible
    )


def test_prepare_reuses_only_the_repeated_qualification_prefix(monkeypatch):
    snapshot, session = _snapshot_with_case('multi')
    shifts = [make_shift(str(day), day, []) for day in (3, 4, 5, 6)]
    for shift in shifts:
        shift.update(service_ids=session['service_ids'], type_snapshot=session['type_snapshot'])
    snapshot.update(shifts=shifts, focus_ids=[s['id'] for s in shifts])
    expected = [candidates.candidate_evidence(snapshot, 'a', s) for s in shifts]
    data = {**snapshot, '_candidate_evidence_cache': {}, '_candidate_evidence_policy_source': snapshot['policies'],
            '_person_dates_cache': {}, '_qualification_failures_cache': {}}
    reader = candidates.PrepareCandidateEvidence(data)
    frozen_codes = []
    freeze = candidates._freeze_reasons

    def counted(reasons):
        frozen_codes.extend(reason['code'] for reason in reasons)
        return freeze(reasons)

    monkeypatch.setattr(candidates, '_freeze_reasons', counted)
    for shift, report in zip(shifts, expected, strict=True):
        read = reader.shift_reader(shift, shift['type_snapshot']['definition'],
                                   aware(shift['start']), aware(shift['end']))
        assert read(data, 'a') == report
        public = candidates.candidate_evidence(data, 'a', shift)
        assert public == report
        public['exclusions'][0]['allowed_category_ids'].clear()
        public['exclusions'][1]['existing_record_ids'].append('changed')

    assert [candidates.candidate_evidence(data, 'a', s) for s in shifts] == expected
    # The first duty populates the interval. Only its first repeat needs to freeze that prefix again.
    assert frozen_codes.count('RANK_NOT_ALLOWED') == 2
    assert frozen_codes.count('ELIGIBILITY_MISSING') == 4
    assert frozen_codes.count('EXTERNAL_ROTATION') == frozen_codes.count('RESTRICTION') == 4
    assert frozen_codes.count('UNAVAILABLE') == 1


def test_nested_qualification_payload_round_trips_and_isolates_mutations(monkeypatch):
    nested_reason = {
        'code': 'QUALIFICATION_CUSTOM',
        'existing_record_ids': ['rec-1', 'rec-2'],
        'details': {
            'nested_list': [1, 2, {'flag': True}],
            'empty_list': [],
            'empty_dict': {},
        },
        'pair': ('x', 'y'),
    }
    monkeypatch.setattr(
        candidates,
        'qualification_failures',
        lambda *args, **kwargs: [deepcopy(nested_reason)],
    )
    snapshot, session = _snapshot_with_case('eligible')
    cached_snapshot = {
        **snapshot,
        '_candidate_evidence_cache': {},
        '_candidate_evidence_policy_source': snapshot['policies'],
    }

    # Mutate the result returned on cache miss.
    miss_result = candidates.candidate_evidence(cached_snapshot, 'a', session)
    assert miss_result['eligible_and_available'] is False
    assert miss_result['exclusions'] == [nested_reason]
    miss_result['exclusions'][0]['code'] = 'MUTATED_ON_MISS'
    miss_result['exclusions'][0]['existing_record_ids'].append('rec-mutated')
    miss_result['exclusions'][0]['details']['nested_list'][2]['flag'] = False
    miss_result['exclusions'].append({'code': 'EXTRA'})

    # Cache hit must return an untouched, freshly thawed payload.
    hit_one = candidates.candidate_evidence(cached_snapshot, 'a', session)
    assert hit_one['exclusions'] == [nested_reason]
    assert hit_one['eligible_and_available'] is False

    # Mutate the result returned on cache hit as well.
    hit_one['exclusions'][0]['code'] = 'MUTATED_ON_HIT'
    hit_one['exclusions'][0]['existing_record_ids'].clear()
    hit_one['exclusions'][0]['details']['empty_list'].append('dirty')
    hit_one['exclusions'][0]['details']['empty_dict']['k'] = 'v'

    hit_two = candidates.candidate_evidence(cached_snapshot, 'a', session)
    assert hit_two['exclusions'] == [nested_reason]


def test_distinct_policy_sources_and_same_address_guard(monkeypatch):
    snapshot, session = _snapshot_with_case('eligible')
    cache = {}

    policies_a = []
    policies_b = []
    make_policy({'policies': policies_b, 'workspace': snapshot['workspace']}, {
        'kind': 'restriction',
        'weekdays': list(range(7)),
        'start_time': '00:00',
        'end_time': '24:00',
    })

    snap_a = {
        **snapshot,
        'policies': policies_a,
        '_candidate_evidence_cache': cache,
        '_candidate_evidence_policy_source': policies_a,
    }
    snap_b = {
        **snapshot,
        'policies': policies_b,
        '_candidate_evidence_cache': cache,
        '_candidate_evidence_policy_source': policies_b,
    }

    assert (
        candidates.candidate_evidence(snap_a, 'a', session)['eligible_and_available']
        is True
    )
    assert candidates.candidate_eligible(snap_a, 'a', session) is True
    assert (
        candidates.candidate_evidence(snap_b, 'a', session)['eligible_and_available']
        is False
    )
    assert candidates.candidate_eligible(snap_b, 'a', session) is False

    # Same-address guard: even if id() collides for a new policy_source object,
    # stale cached entries from a different object identity are never returned.
    fixed_address = 999_999_001
    monkeypatch.setattr(candidates, 'id', lambda _obj: fixed_address, raising=False)
    collision_cache = {}
    snap_first = {
        **snapshot,
        'policies': policies_a,
        '_candidate_evidence_cache': collision_cache,
        '_candidate_evidence_policy_source': policies_a,
    }
    snap_second = {
        **snapshot,
        'policies': policies_b,
        '_candidate_evidence_cache': collision_cache,
        '_candidate_evidence_policy_source': policies_b,
    }
    assert (
        candidates.candidate_evidence(snap_first, 'a', session)[
            'eligible_and_available'
        ]
        is True
    )
    assert candidates.candidate_eligible(snap_second, 'a', session) is False
    assert (
        candidates.candidate_evidence(snap_second, 'a', session)[
            'eligible_and_available'
        ]
        is False
    )


def test_compact_cache_uses_substantially_less_memory_than_full_result_dicts():
    """Tracemalloc proof comparing compact frozen tuples vs legacy 7-key dicts."""
    from datetime import UTC, datetime

    n_shifts = 200
    n_people = 30  # 6,000 entries: 3,000 eligible + 3,000 with exclusions
    policy_source = []
    shift_ids = [f's-{i}' for i in range(n_shifts)]
    person_ids = [f'p-{j}' for j in range(n_people)]
    start_str = '2026-10-05T08:00:00+00:00'
    end_str = '2026-10-05T16:00:00+00:00'
    a = datetime(2026, 10, 5, 8, 0, tzinfo=UTC)
    b = datetime(2026, 10, 5, 16, 0, tzinfo=UTC)

    def _build_legacy():
        cache = {}
        pid_addr = id(policy_source)
        for i, sid in enumerate(shift_ids):
            for j, pid in enumerate(person_ids):
                reasons = (
                    [{'code': 'RESTRICTION', 'rule_id': f'r-{j % 5}',
                      'rule_revision': 1}]
                    if (i + j) % 2
                    else []
                )
                result = {
                    'person_id': pid,
                    'shift_id': sid,
                    'start': start_str,
                    'end': end_str,
                    'eligible_and_available': not reasons,
                    'exclusions': reasons,
                    'boundary': candidates._CANDIDATE_EVIDENCE_BOUNDARY,
                }
                cache[(pid_addr, sid, pid, a, b)] = (
                    policy_source,
                    {**result, 'exclusions': tuple(reasons)},
                )
        return cache

    def _build_compact():
        cache = {}
        source_id = id(policy_source)
        bucket = (policy_source, {})
        cache[source_id] = bucket
        inner = bucket[1]
        for i, sid in enumerate(shift_ids):
            for j, pid in enumerate(person_ids):
                reasons = (
                    [{'code': 'RESTRICTION', 'rule_id': f'r-{j % 5}',
                      'rule_revision': 1}]
                    if (i + j) % 2
                    else []
                )
                inner[(sid, pid, a, b)] = candidates._freeze_reasons(reasons)
        return cache

    gc.collect()
    tracemalloc.start()
    legacy_cache = _build_legacy()
    legacy_current, legacy_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    del legacy_cache
    gc.collect()

    tracemalloc.start()
    compact_cache = _build_compact()
    compact_current, compact_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    # Verify eligible entries share the singleton empty tuple.
    inner = compact_cache[id(policy_source)][1]
    assert len(inner) == n_shifts * n_people
    empty_tuple = ()
    assert inner[(shift_ids[0], person_ids[0], a, b)] is empty_tuple

    # Compact representation must cut retained memory by >50%.
    assert compact_current < legacy_current * 0.5, (
        f'Expected >50% current reduction: '
        f'compact={compact_current:,}B vs legacy={legacy_current:,}B'
    )
    assert compact_peak < legacy_peak * 0.5, (
        f'Expected >50% peak reduction: '
        f'compact={compact_peak:,}B vs legacy={legacy_peak:,}B'
    )
