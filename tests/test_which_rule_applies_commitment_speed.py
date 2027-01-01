"""Regression tests for Issue #5142: 'Which rule applies?' shares per-request commitment work
across bounds/lines while preserving exact #5064 rank-change-during-duty min-vs-max semantics
and zero snapshot mutation."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain import quotas
from packages.domain.conditions import EvaluationSnapshot, active_rules
from packages.domain.person_day import holds_on_day, night_duties, night_duty
from packages.domain.time import local_midnight
from packages.domain.validation import index_person_rows
from tests.fact_guard import facts_stay_fixed
from .test_one_reach_answer import among, tree
from .test_person_day import bounds, facts, resolved, rule  # noqa: F401
from .test_person_day_commitment import FRIDAY, THURSDAY, WHOLE, commitment, counted
from .test_rule_catalogue_api import approve, propose


def _forty_commitment_lines(rank):
    lines = []
    for i in range(40):
        extra = {}
        if i % 2 == 0:
            extra['who'] = tree(among('category_ids', rank))
        if i % 3 == 0:
            extra['measure'] = 'scheduled_hours'
        if i < 20:
            p_start = FRIDAY
            p_end = date(2026, 10, 20) + timedelta(days=i)
        else:
            p_start = date(2026, 10, 1)
            p_end = date(2026, 10, 20) + timedelta(days=i - 20)
            if i % 2 == 1:
                extra['weekdays'] = [4]
        extra['period'] = {'kind': 'block', 'starts_on': p_start.isoformat(), 'ends_on': p_end.isoformat()}
        lines.append(commitment(most=4 + (i % 6), **extra))
    return lines


def _seed_forty_lines_and_six_nights(h):
    rank = h.seed['category']
    lines = _forty_commitment_lines(rank)
    approve(h, propose(h, 'workload_limit', lines, catalogue_version=2,
                       acknowledged=[x['id'] for x in lines])['record'])
    ws = h.workspace()
    for k in range(6):
        start_h = 20 + (k % 4)
        ws = h.shift(ws, f'2026-10-08T{start_h:02d}:00:00+02:00',
                     f'2026-10-09T0{2 + (k % 4)}:00:00+02:00', people=[])['workspace']
    return ws


def _cached_snapshot(snap):
    return EvaluationSnapshot({
        **snap,
        '_line_index_cache': {},
        '_person_dates_cache': {},
        '_categories_cache': {},
        '_capabilities_cache': {},
        '_scope_matches_cache': {},
        '_quota_witness_cache': {},
        '_bucket_keys_cache': {},
        '_person_day_cache': {},
        '_quota_subject_context_budget': [quotas.MAX_SUBJECT_CONTEXTS],
    })


def test_forty_commitment_lines_cached_parity_immutability_and_call_reduction(h, monkeypatch):
    person = h.seed['people'][0]
    ws = _seed_forty_lines_and_six_nights(h)
    snap = h.snapshot(ws)
    zone = snap['organisation']['timezone']
    a, b = local_midnight(THURSDAY, zone), local_midnight(THURSDAY + timedelta(days=1), zone)
    policies = [p for p in snap['policies'] if p['status'] == 'active']
    snap['policies'] = active_rules(policies, context=snap)
    snap['_person_rows'] = index_person_rows(snap)
    duties = night_duties(snap, snap['shifts'], THURSDAY, a, b)
    assert len(duties) >= 6

    counts = {'applicable_policies': 0, 'quota_opportunity': 0}
    orig_applicable = quotas.applicable_policies
    orig_opportunity = quotas.quota_opportunity

    def wrapped_applicable(*args, **kwargs):
        counts['applicable_policies'] += 1
        return orig_applicable(*args, **kwargs)

    def wrapped_opportunity(*args, **kwargs):
        counts['quota_opportunity'] += 1
        return orig_opportunity(*args, **kwargs)

    monkeypatch.setattr(quotas, 'applicable_policies', wrapped_applicable)
    monkeypatch.setattr(quotas, 'quota_opportunity', wrapped_opportunity)

    def evaluate_all(data):
        out = []
        for copy in data['policies']:
            day_ok = holds_on_day(data, copy, person, a, b)
            night = None if day_ok else night_duty(data, copy, person, duties)
            out.append((day_ok, None if night is None else (night['start'], night['end'], night['assignment_type_id'])))
        return out

    # Uncached baseline (no _person_day_cache / _scope_matches_cache)
    plain_data = {**snap, '_line_index_cache': {}, '_person_dates_cache': {},
                  '_quota_subject_context_budget': [quotas.MAX_SUBJECT_CONTEXTS]}
    plain_answers = evaluate_all(plain_data)
    plain_counts = dict(counts)

    # Cached per-request path (matches rules_for_person) under immutability guard
    counts['applicable_policies'] = 0
    counts['quota_opportunity'] = 0
    cached_data = _cached_snapshot(snap)
    with facts_stay_fixed() as guarded:
        cached_answers = evaluate_all(cached_data)
    assert guarded
    cached_counts = dict(counts)

    assert cached_answers == plain_answers
    assert cached_counts['applicable_policies'] <= plain_counts['applicable_policies'] // 2, (cached_counts, plain_counts)
    assert cached_counts['quota_opportunity'] < plain_counts['quota_opportunity'], (cached_counts, plain_counts)
    assert cached_counts['quota_opportunity'] <= 60, cached_counts


def test_rank_change_during_night_duty_keeps_min_and_max_distinct_with_cache(h, facts):  # noqa: F811
    """#5064: when a person changes rank at midnight during an overnight duty, maximum counts by
    their rank at duty start while minimum requires the rank throughout — even with cache enabled
    and regardless of whether min or max is evaluated first."""
    stays = h.seed['people'][0]
    changes = 'synthetic-rank-changer'
    rank, other = h.seed['category'], h.seed['trainee_category']
    zone = ZoneInfo(facts['organisation']['timezone'])
    row = next(r for r in facts['memberships'] if r['person_id'] == stays)
    modified = {
        **facts,
        'people': {**facts['people'], changes: {**facts['people'][stays], 'id': changes}},
        'memberships': [
            {**row, 'id': 'membership-before', 'person_id': changes, 'category_id': rank,
             'starts_on': '2026-01-01', 'ends_on': str(FRIDAY)},
            {**row, 'id': 'membership-after', 'person_id': changes, 'category_id': other,
             'starts_on': str(FRIDAY), 'ends_on': None},
        ],
    }
    source = commitment(most=4, period=WHOLE, measure='duties', who=tree(among('category_ids', rank)), weekdays=[4])
    data = resolved(modified, rule(h, 'workload_limit', source))
    copies = [c for c in data['policies'] if c['definition']['rule']['kind'] == 'block_quota']
    by_slot = {c['template_line']['slot']: c for c in copies}
    assert set(by_slot) == {'min', 'max'}

    start = datetime(2026, 10, 8, 23, tzinfo=zone)
    end = start + timedelta(hours=3)
    duty = {
        **facts['shifts'][0],
        'id': 'synthetic-midnight-rank-change',
        'start': start.isoformat(),
        'end': end.isoformat(),
        'participants': [{
            'id': 'synthetic', 'person_id': changes,
            'start': start.isoformat(), 'end': end.isoformat(),
            'participation': 'staff', 'overtime': False,
        }],
    }
    assert counted(data, changes, duty) == {'max'}

    day_a, day_b = bounds(data, THURSDAY)
    nights = night_duties(data, [duty], THURSDAY, day_a, day_b)
    for order in (('min', 'max'), ('max', 'min')):
        cached = _cached_snapshot({**data, '_person_rows': index_person_rows(data)})
        results = {}
        for slot in order:
            copy = by_slot[slot]
            assert not holds_on_day(cached, copy, changes, day_a, day_b)
            results[slot] = night_duty(cached, copy, changes, nights) is not None
        assert results == {'min': False, 'max': True}, order


def test_applies_endpoint_rank_change_keeps_min_and_max_distinct(h):
    """End-to-end /api/policies/applies preserves #5064 min-vs-max distinction on midnight rank change."""
    person = h.seed['people'][0]
    rank, other, department = h.seed['category'], h.seed['trainee_category'], h.seed['department_id']
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.scalars(select(m.Membership).where(
                m.Membership.person_id == person, m.Membership.department_id == department)):
            db.delete(row)
        db.flush()
        db.add(m.Membership(person_id=person, department_id=department, category_id=rank,
                            starts_on=date(2026, 1, 1), ends_on=FRIDAY))
        db.add(m.Membership(person_id=person, department_id=department, category_id=other,
                            starts_on=FRIDAY, ends_on=None))
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    # One Friday-weekday commitment for old rank: max applies on Thursday via overnight duty, min does not.
    special = commitment(most=4, period=WHOLE, measure='duties', who=tree(among('category_ids', rank)), weekdays=[4])
    approve(h, propose(h, 'workload_limit', [special], catalogue_version=2,
                       acknowledged=[special['id']])['record'])
    ws = h.workspace()
    h.shift(ws, '2026-10-08T23:00:00+02:00', '2026-10-09T02:00:00+02:00', people=[])
    slots = {row['own_line']['slot']
             for row in h.get('coordinator', f'/api/policies/applies?person_id={person}&day={THURSDAY}')['rules']
             if row['own_line'] and row['own_line']['id'] == special['id']}
    assert slots == {'max'}


def test_applies_endpoint_forty_commitments_six_night_duties_db_reads(h, monkeypatch):
    """End-to-end /api/policies/applies keeps DB reads and quota_opportunity calls bounded on
    40 commitment lines with 6 night duties."""
    steady = h.seed['people'][0]
    _seed_forty_lines_and_six_nights(h)

    opp_calls = 0
    orig_opp = quotas.quota_opportunity

    def counted_opp(*args, **kwargs):
        nonlocal opp_calls
        opp_calls += 1
        return orig_opp(*args, **kwargs)

    monkeypatch.setattr(quotas, 'quota_opportunity', counted_opp)
    selects = []

    def count_sql(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith('SELECT'):
            selects.append(statement)

    event.listen(h.app.state.engine, 'before_cursor_execute', count_sql)
    try:
        selects.clear()
        day_reply = h.get('coordinator', f'/api/policies/applies?person_id={steady}&day={THURSDAY}')
        day_reads = len(selects)
        selects.clear()
        h.get('coordinator', f'/api/policies/applies?person_id={steady}&day={THURSDAY}&days=7')
        week_reads = len(selects)
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', count_sql)

    assert day_reply['rules']
    assert day_reads <= 23, day_reads
    assert week_reads <= 70, week_reads
    # 1 day + 7 days = 8 applies evaluations; shared work keeps total quota_opportunity calls well below naive counts.
    assert opp_calls < 600, opp_calls


def test_adjacent_limits_keep_their_whole_repeating_period_in_either_order():
    from .test_rule_lines import line, rule as catalogue

    source = catalogue('duties_per_month', line(numbers={'max': {'value': 3}}), starts_on='2026-10-01')
    [monthly] = active_rules([source])
    # The line ends on Friday. Beside a later maximum it still counts the whole month.
    single = {**monthly, 'ends_on': str(FRIDAY)}
    joined = {**single, '_counted_scope': single['definition']['scope']}
    facts = {'organisation': {'timezone': 'UTC'},
             'memberships': [{'person_id': 'p', 'department_id': 'd', 'starts_on': '2026-01-01'}]}
    for order in ((single, joined), (joined, single)):
        data = _cached_snapshot(facts)
        for copy in order:
            [period] = quotas.counted_periods(data, copy, 'p', *bounds(data, THURSDAY))
            assert period['definition']['rule']['ends_on'] == ('2026-11-01' if copy is joined else str(FRIDAY))


def test_undated_block_expires_and_membership_cannot_leak_between_snapshots():
    from .test_rule_lines import line, rule as catalogue

    source = catalogue('duties_per_period', line(numbers={'min': {'value': 1}}), starts_on='2026-10-01')
    [copy] = active_rules([source])
    data = _cached_snapshot({'organisation': {'id': 'first', 'timezone': 'UTC'},
                             'memberships': [{'person_id': 'p', 'department_id': 'd', 'starts_on': '2026-01-01'}]})
    last = bounds(data, date(2027, 9, 30))
    assert quotas.counted_periods(data, copy, 'p', *last) == [copy]
    assert not quotas.counted_periods(data, copy, 'p', *bounds(data, date(2027, 10, 1)))
    # Even a shallow copy carrying the same cache and local identifiers must read its own facts.
    other = {**data, 'organisation': {'id': 'second', 'timezone': 'UTC'},
             'memberships': [{'person_id': 'p', 'department_id': 'elsewhere', 'starts_on': '2026-01-01'}]}
    assert not quotas.counted_periods(other, copy, 'p', *last)


def test_weekend_commitment_uses_the_numeric_weekend_length(h, facts):  # noqa: F811
    person = h.seed['people'][0]
    data = resolved(facts, rule(h, 'workload_limit', commitment(measure='weekends')))
    cached = _cached_snapshot(data)
    for copy in data['policies']:
        assert not holds_on_day(cached, copy, person, *bounds(data, THURSDAY))
        assert holds_on_day(cached, copy, person, *bounds(data, FRIDAY))


def test_each_clinic_keeps_post_midnight_hours_only_while_group_membership_holds():
    from packages.domain.conditions import bucket_atoms
    from .test_dated_quota_last_night_hours import CLINIC, P0, WHO, _catalogue_quota, _rota, uid

    other = uid('other-clinic')
    policies = _catalogue_quota({
        'comparison': 'maximum', 'metric': 'scheduled_hours',
        'starts_on': '2026-10-05', 'ends_on': '2026-10-12',
    }, [
        {'max': 6, 'who': WHO['group']},
        {'max': None, 'who': WHO['person'], 'starts_on': '2026-10-07', 'ends_on': '2026-10-10'},
    ])
    for line in policies[0]['definition']['rule']['lines']:
        line['where'] = tree({**among('service_ids', CLINIC, other), 'count': 'each'})

    # Friday's hours are exempt. Only the clinic worked can take Saturday's hours.
    for until, counts in (('2026-10-10', False), ('2026-10-11', True)):
        data = _rota(policies, group_dates=('2026-10-05', until))
        data['policies'] = active_rules(policies, context=data)
        data['_person_rows'] = index_person_rows(data)
        [copy] = data['policies']
        a, b = bounds(data, FRIDAY)
        nights = night_duties(data, data['shifts'], FRIDAY, a, b)
        [duty] = nights
        start, end = duty['start'], duty['end']
        for snap in (data, _cached_snapshot(data)):
            assert not holds_on_day(snap, copy, P0, a, b)
            assert night_duty(snap, copy, P0, nights) is (duty if counts else None)
            periods = quotas.counted_periods(snap, copy, P0, start, end)
            assert {
                bucket_atoms(period['count_bucket'], 'service_ids'): quotas.session_contributes(
                    snap, [period], P0, duty, start, end,
                ) for period in periods
            } == {(CLINIC,): counts, (other,): False}
