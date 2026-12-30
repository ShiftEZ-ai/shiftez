"""Overtime table cap wording for dated and undated per-person quota rows (#4936), from the real compiled client."""
import copy
import json
import subprocess


def _cap_for(client_modules, *calls):
    script = (
        f"const m=await import({json.dumps((client_modules / 'rule_view.js').as_uri())});"
        "const calls=JSON.parse(process.argv[1]);"
        "const before=JSON.stringify(calls);"
        "const out=calls.map(([caps,pid])=>m.overtimeCapFor(caps,pid));"
        "if(JSON.stringify(calls)!==before)throw new Error('overtimeCapFor mutated caller input');"
        "console.log(JSON.stringify(out));"
    )
    res = subprocess.run(
        ['node', '--input-type=module', '-e', script, json.dumps(calls)],
        capture_output=True, text=True, check=True, timeout=15,
    )
    return json.loads(res.stdout)


def _cap(
    *,
    amount=4,
    comparison='maximum',
    maximum_amount=None,
    starts_on='2026-10-01',
    ends_on='2026-11-01',
    policy_starts_on='2026-10-01',
    policy_ends_on=None,
    listed_only=False,
    per_person=(),
    repeat=False,
    window_alignment='rolling',
    window_days=None,
):
    rule = {
        'kind': 'block_quota',
        'metric': 'duties',
        'comparison': comparison,
        'amount': amount,
        'overtime': 'only',
        'starts_on': starts_on,
        'ends_on': ends_on,
        'repeat': repeat,
        'window_alignment': window_alignment,
    }
    if maximum_amount is not None:
        rule['maximum_amount'] = maximum_amount
    if window_days is not None:
        rule['window_days'] = window_days
    return {
        'id': 'cap-1',
        'status': 'active',
        'active': True,
        'starts_on': policy_starts_on,
        'ends_on': policy_ends_on,
        'definition': {
            'severity': 'mandatory',
            'listed_only': listed_only,
            'rule': rule,
            'per_person': list(per_person),
        },
    }


def test_dated_personal_row_shows_both_dated_cap_and_everyones_cap_on_other_days(client_modules):
    """Exact #4936 example: Everyone max 4; Person A max 6 from 1 to 7 Oct (end-exclusive 2026-10-08)."""
    cap = _cap(
        amount=4,
        starts_on='2026-10-01',
        ends_on='2026-11-01',
        per_person=[{'person_id': 'a', 'amount': 6, 'starts_on': '2026-10-01', 'ends_on': '2026-10-08'}],
    )
    a_cap, b_cap = _cap_for(client_modules, ([cap], 'a'), ([cap], 'b'))
    assert a_cap == '6 duties over the whole period (1–7 Oct 2026) · 4 duties over the whole period (other days)'
    assert b_cap == '4 duties over the whole period'


def test_open_ended_personal_rows_starts_on_only_and_ends_on_only(client_modules):
    cap_from = _cap(
        amount=4,
        starts_on='2026-10-01',
        ends_on='2026-11-01',
        per_person=[
            {'person_id': 'mid', 'amount': 6, 'starts_on': '2026-10-08'},
            {'person_id': 'whole', 'amount': 6, 'starts_on': '2026-10-01'},
        ],
    )
    cap_until = _cap(
        amount=4,
        starts_on='2026-10-01',
        ends_on='2026-11-01',
        per_person=[
            {'person_id': 'early', 'amount': 6, 'ends_on': '2026-10-08'},
            {'person_id': 'whole', 'amount': 6, 'ends_on': '2026-11-01'},
        ],
    )
    mid, whole_from, early, whole_until = _cap_for(
        client_modules,
        ([cap_from], 'mid'),
        ([cap_from], 'whole'),
        ([cap_until], 'early'),
        ([cap_until], 'whole'),
    )
    assert mid == '6 duties over the whole period (from 8 Oct 2026) · 4 duties over the whole period (other days)'
    assert whole_from == '6 duties over the whole period (from 1 Oct 2026)'
    assert early == '6 duties over the whole period (until 7 Oct 2026) · 4 duties over the whole period (other days)'
    assert whole_until == '6 duties over the whole period (until 31 Oct 2026)'


def test_multiple_dated_rows_for_one_person_gap_vs_full_coverage(client_modules):
    with_gap = _cap(
        amount=4,
        starts_on='2026-10-01',
        ends_on='2026-11-01',
        per_person=[
            {'person_id': 'a', 'amount': 6, 'starts_on': '2026-10-01', 'ends_on': '2026-10-08'},
            {'person_id': 'a', 'amount': 2, 'starts_on': '2026-10-15', 'ends_on': '2026-10-22'},
        ],
    )
    full_cover_unsorted = _cap(
        amount=4,
        starts_on='2026-10-01',
        ends_on='2026-11-01',
        per_person=[
            {'person_id': 'a', 'amount': 2, 'starts_on': '2026-10-16', 'ends_on': '2026-11-01'},
            {'person_id': 'a', 'amount': 6, 'starts_on': '2026-10-01', 'ends_on': '2026-10-16'},
        ],
    )
    one_day_gap = _cap(
        amount=4,
        starts_on='2026-10-01',
        ends_on='2026-11-01',
        per_person=[
            {'person_id': 'a', 'amount': 6, 'starts_on': '2026-10-01', 'ends_on': '2026-10-15'},
            {'person_id': 'a', 'amount': 2, 'starts_on': '2026-10-16', 'ends_on': '2026-11-01'},
        ],
    )
    gap_out, full_out, day_gap_out = _cap_for(
        client_modules,
        ([with_gap], 'a'),
        ([full_cover_unsorted], 'a'),
        ([one_day_gap], 'a'),
    )
    assert gap_out == (
        '6 duties over the whole period (1–7 Oct 2026)'
        ' · 2 duties over the whole period (15–21 Oct 2026)'
        ' · 4 duties over the whole period (other days)'
    )
    assert full_out == (
        '2 duties over the whole period (16–31 Oct 2026)'
        ' · 6 duties over the whole period (1–15 Oct 2026)'
    )
    assert day_gap_out == (
        '6 duties over the whole period (1–14 Oct 2026)'
        ' · 2 duties over the whole period (16–31 Oct 2026)'
        ' · 4 duties over the whole period (other days)'
    )


def test_undated_personal_row_listed_only_and_date_range_formatting(client_modules):
    shared_undated = _cap(
        amount=4,
        per_person=[{'person_id': 'a', 'amount': 3}],
    )
    listed_dated = _cap(
        amount=4,
        listed_only=True,
        per_person=[{'person_id': 'a', 'amount': 6, 'starts_on': '2026-10-01', 'ends_on': '2026-10-08'}],
    )
    single_day = _cap(
        amount=4,
        per_person=[{'person_id': 'a', 'amount': 1, 'starts_on': '2026-10-05', 'ends_on': '2026-10-06'}],
    )
    cross_month = _cap(
        amount=4,
        starts_on='2026-09-01',
        ends_on='2026-11-01',
        policy_starts_on='2026-09-01',
        per_person=[{'person_id': 'a', 'amount': 6, 'starts_on': '2026-09-28', 'ends_on': '2026-10-08'}],
    )
    undated, listed_a, listed_b, one_day, cross = _cap_for(
        client_modules,
        ([shared_undated], 'a'),
        ([listed_dated], 'a'),
        ([listed_dated], 'b'),
        ([single_day], 'a'),
        ([cross_month], 'a'),
    )
    assert undated == '3 duties over the whole period'
    assert listed_a == '6 duties over the whole period (1–7 Oct 2026)'
    assert listed_b == 'No cap'
    assert one_day == '1 duty over the whole period (5 Oct 2026) · 4 duties over the whole period (other days)'
    assert cross == '6 duties over the whole period (28 Sep 2026 – 7 Oct 2026) · 4 duties over the whole period (other days)'


def test_range_quota_uses_maximum_amount_and_repeating_open_ended_caps(client_modules):
    range_cap = _cap(
        comparison='range',
        amount=1,
        maximum_amount=4,
        per_person=[{
            'person_id': 'a',
            'amount': 2,
            'settings': {'maximum_amount': 6},
            'starts_on': '2026-10-01',
            'ends_on': '2026-10-08',
        }],
    )
    repeating_weekly = _cap(
        amount=2,
        starts_on='2026-01-01',
        ends_on=None,
        policy_starts_on='2026-01-01',
        repeat=True,
        window_alignment='calendar_week',
        per_person=[
            {'person_id': 'a', 'amount': 3, 'starts_on': '2026-10-01', 'ends_on': '2026-10-08'},
            {'person_id': 'b', 'amount': 3, 'starts_on': '2026-10-01'},
            {'person_id': 'c', 'amount': 3, 'ends_on': '2026-10-08'},
        ],
    )
    second_cap = copy.deepcopy(repeating_weekly)
    second_cap['id'] = 'cap-2'
    second_cap['definition']['rule']['window_alignment'] = 'calendar_month'
    second_cap['definition']['rule']['amount'] = 8
    second_cap['definition']['per_person'] = []

    range_out, rep_a, rep_b, rep_c, multi_cap = _cap_for(
        client_modules,
        ([range_cap], 'a'),
        ([repeating_weekly], 'a'),
        ([repeating_weekly], 'b'),
        ([repeating_weekly], 'c'),
        ([repeating_weekly, second_cap], 'a'),
    )
    assert range_out == '6 duties over the whole period (1–7 Oct 2026) · 4 duties over the whole period (other days)'
    assert rep_a == '3 duties each week (1–7 Oct 2026) · 2 duties each week (other days)'
    assert rep_b == '3 duties each week (from 1 Oct 2026) · 2 duties each week (other days)'
    assert rep_c == '3 duties each week (until 7 Oct 2026) · 2 duties each week (other days)'
    assert multi_cap == '3 duties each week (1–7 Oct 2026) · 2 duties each week (other days) · 8 duties each month'
