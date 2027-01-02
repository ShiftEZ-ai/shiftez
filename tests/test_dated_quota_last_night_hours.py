"""Post-midnight hours on the last night of a dated line in a period commitment (#4669).

A line that does not count somebody's hours never takes the broader line's limit away:
post-midnight hours past a dated or membership-scoped line's end are still counted by
the broader line across evaluate(), CP-SAT, bounded-greedy, and rule_map.reach().
"""
import copy
from datetime import datetime

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as basic
from packages.domain.rule_map import reach, reach_details
from packages.domain.validation import (
    EvaluationSnapshot,
    evaluate,
    finding_observations,
    index_person_rows,
)
from tests.rota_strategies import (
    CLINIC,
    DEPARTMENT,
    RANK,
    policy as make_policy,
    snapshot,
    uid,
)

pytestmark = pytest.mark.unit

P0 = uid('p0')
P1 = uid('p1')
GROUP = uid('last-night-group')
OTHER_RANK = uid('last-night-rank')
SKILL = uid('last-night-skill')
WHO = {
    'person': {
        'match': 'all',
        'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [P0]}],
    },
    'other_person': {
        'match': 'all',
        'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [P1]}],
    },
    'rank': {
        'match': 'all',
        'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [RANK]}],
    },
    'dated_rank': {
        'match': 'all',
        'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [OTHER_RANK]}],
    },
    'group': {
        'match': 'all',
        'conditions': [{'field': 'programme_ids', 'op': 'any', 'values': [GROUP]}],
    },
}


def _rota(
    policies,
    *,
    placed=True,
    duties=None,
    zone='Etc/UTC',
    starts_on='2026-10-05',
    ends_on='2026-10-12',
    ctx_start=None,
    ctx_end=None,
    group_dates=('2020-01-01', '2029-01-01'),
    people=1,
    rank_dates=None,
):
    if duties is None:
        # Fri 2026-10-09 20:00 -> Sat 2026-10-10 08:00 (4h Fri + 8h Sat).
        duties = [[4, 'night']]
    data = snapshot({
        'zone': zone,
        'first': starts_on,
        'people': people,
        'duties': duties,
        'rules': [],
        'leave': [],
        'cover': {'day': [0, None], 'night': [0, None]},
        'placed': [[i, 0] for i in range(len(duties))] if placed else [],
    })
    if people > 1:
        # Keep P1 out of Friday night placement so engines test P0's own limit.
        data['eligibilities'] = [
            row for row in data['eligibilities'] if row['person_id'] == P0
        ]
    data['workspace']['ends_on'] = ends_on
    data['quota_context'] = {
        'complete': True,
        'start': f'{ctx_start or starts_on}T00:00:00+00:00',
        'end': f'{ctx_end or ends_on}T00:00:00+00:00',
        'publications': [],
    }
    data['programmes'] = {
        GROUP: {
            'id': GROUP,
            'name': 'Synthetic group',
            'starts_on': '2020-01-01',
            'ends_on': None,
            'active': True,
        },
    }
    data['programme_memberships'] = [{
        'id': uid('last-night-pm'),
        'person_id': P0,
        'programme_id': GROUP,
        'department_id': DEPARTMENT,
        'active': True,
        'starts_on': group_dates[0],
        'ends_on': group_dates[1],
    }]
    if rank_dates is not None:
        data['categories'][OTHER_RANK] = {
            **data['categories'][RANK],
            'id': OTHER_RANK,
            'name': 'Synthetic dated rank',
        }
        data['memberships'].append({
            'id': uid('last-night-dated-rank'),
            'person_id': P0,
            'department_id': DEPARTMENT,
            'category_id': OTHER_RANK,
            'starts_on': rank_dates[0],
            'ends_on': rank_dates[1],
            'active': True,
        })
    snapshots = [shift['type_snapshot'] for shift in data['shifts']]
    for kind in (*data['types'].values(), *snapshots):
        kind['definition']['requirements'][0]['target'] = 1
    data['policies'] = policies
    return data


def _catalogue_quota(base_settings, lines):
    rows = []
    for idx, spec in enumerate(lines):
        level = spec.get('level', 'mandatory')
        row = {
            'id': uid(f'last-night-line-{idx}'),
            'numbers': {'max': {'value': spec['max'], 'level': level}},
            'settings': {'block_quota': {**base_settings, **spec.get('bq', {})}},
        }
        for key in ('who', 'starts_on', 'ends_on'):
            if spec.get(key) is not None:
                row[key] = spec[key]
        rows.append(row)
    definition = PolicyDefinition.model_validate(
        {
            'rule': {
                'kind': 'catalogue',
                'id': 'workload_limit',
                'catalogue_version': 2,
                'on': True,
                'settings': {},
                'lines': rows,
            },
        },
        context={'historical': True},
    ).model_dump(mode='json')
    return [{
        'id': uid('last-night-rule'),
        'name': 'Synthetic period commitment',
        'kind': 'catalogue',
        'department_id': DEPARTMENT,
        'status': 'active',
        'active': True,
        'revision': 1,
        'starts_on': '2020-01-01',
        'ends_on': None,
        'definition': definition,
    }]


def _reach_counts(data, policies, start='2026-10-05', end='2026-10-12'):
    snap = EvaluationSnapshot({**data, '_person_rows': index_person_rows(data)})
    result = reach(
        snap,
        policies,
        datetime.fromisoformat(f'{start}T00:00:00+00:00'),
        datetime.fromisoformat(f'{end}T00:00:00+00:00'),
        details=True,
    )
    out = {}
    for detail in result['details'].values():
        for row in detail['lines']:
            counts = [
                (count['actual'], count['amount'], count['status'])
                for person in row['people']
                if person['person_id'] == P0
                for count in person['counts']
            ]
            out[row['line']] = counts
    return out


def _errors(data, policy_ids):
    return [
        (
            row['code'],
            row['detail'].get('line'),
            row['detail'].get('actual'),
            row['detail'].get('amount'),
        )
        for row in finding_observations(evaluate(data))
        if row['rule_id'] in policy_ids and row['severity'] == 'error'
    ]


def _placed_count(engine, empty):
    result = engine(copy.deepcopy(empty), 5, deterministic=True)
    return len(result.get('additions') or ())


@pytest.mark.parametrize('who', ['person', 'rank', 'group'])
@pytest.mark.parametrize(
    ('mode', 'base', 'broad_dates', 'ctx'),
    [
        (
            'single_week',
            {
                'comparison': 'maximum',
                'metric': 'scheduled_hours',
                'window_alignment': 'calendar_week',
                'starts_on': '2026-10-05',
                'ends_on': '2026-10-12',
            },
            {},
            ('2026-10-05', '2026-10-12'),
        ),
        (
            'repeating_week',
            {
                'comparison': 'maximum',
                'metric': 'scheduled_hours',
                'window_alignment': 'calendar_week',
                'repeat': True,
            },
            {'starts_on': '2026-10-05'},
            ('2026-10-05', '2026-10-12'),
        ),
        (
            'repeating_month',
            {
                'comparison': 'maximum',
                'metric': 'scheduled_hours',
                'window_alignment': 'calendar_month',
                'repeat': True,
            },
            {'starts_on': '2026-10-01'},
            ('2026-10-01', '2026-11-01'),
        ),
        (
            'whole_block',
            {
                'comparison': 'maximum',
                'metric': 'scheduled_hours',
                'starts_on': '2026-10-05',
                'ends_on': '2026-10-12',
            },
            {},
            ('2026-10-05', '2026-10-12'),
        ),
    ],
    ids=['single-week', 'repeating-week', 'repeating-month', 'whole-block'],
)
def test_dated_line_last_night_hours_never_dropped_across_all_readers(
    mode, base, broad_dates, ctx, who,
):
    """Broad 6h + narrower 6h (2026-10-07..2026-10-10), Fri 20:00-Sat 08:00.

    evaluate(), CP-SAT, bounded-greedy, and rule_map.reach(details=True) all see
    the broad line's breach instead of dropping the 8h after midnight.
    """
    policies = _catalogue_quota(base, [
        {'max': 6, **broad_dates},
        {
            'max': 6,
            'who': WHO[who],
            'starts_on': '2026-10-07',
            'ends_on': '2026-10-10',
        },
    ])
    data = _rota(policies, placed=True, ctx_start=ctx[0], ctx_end=ctx[1])
    before = copy.deepcopy(data)

    assert _errors(data, {policies[0]['id']}) == [('QUOTA_ABOVE_MAXIMUM', 0, 12.0, 6.0)]
    rm = _reach_counts(data, policies)
    assert rm[0] == [(12.0, 6.0, 'above_maximum')], (mode, who, rm)
    assert rm[1] == [(4.0, 6.0, 'met')], (mode, who, rm)

    empty = _rota(policies, placed=False, ctx_start=ctx[0], ctx_end=ctx[1])
    for engine in (cp_sat, basic):
        assert _placed_count(engine, empty) == 0, (mode, who, engine.__module__)
    assert data == before


@pytest.mark.parametrize('metric', ['scheduled_hours', 'reserved_hours'])
@pytest.mark.parametrize(
    ('mode', 'base', 'broad_dates', 'ctx'),
    [
        (
            'single_week',
            {
                'comparison': 'maximum',
                'window_alignment': 'calendar_week',
                'starts_on': '2026-10-05',
                'ends_on': '2026-10-12',
            },
            {},
            ('2026-10-05', '2026-10-12'),
        ),
        (
            'repeating_week',
            {
                'comparison': 'maximum',
                'window_alignment': 'calendar_week',
                'repeat': True,
            },
            {'starts_on': '2026-10-05'},
            ('2026-10-05', '2026-10-12'),
        ),
        (
            'repeating_month',
            {
                'comparison': 'maximum',
                'window_alignment': 'calendar_month',
                'repeat': True,
            },
            {'starts_on': '2026-10-01'},
            ('2026-10-01', '2026-11-01'),
        ),
    ],
    ids=['single-week', 'repeating-week', 'repeating-month'],
)
def test_no_limit_dated_line_last_night_post_midnight_hours_counted_by_broad_line(
    mode, base, broad_dates, ctx, metric,
):
    """A dated 'No limit' line ending Sat midnight frees Fri's 4h, never Sat's 8h."""
    settings = {**base, 'metric': metric}
    narrow = {
        'max': None,
        'who': WHO['person'],
        'starts_on': '2026-10-07',
        'ends_on': '2026-10-10',
    }
    policies = _catalogue_quota(settings, [{'max': 6, **broad_dates}, narrow])
    data = _rota(policies, placed=True, ctx_start=ctx[0], ctx_end=ctx[1])
    assert _errors(data, {policies[0]['id']}) == [('QUOTA_ABOVE_MAXIMUM', 0, 8.0, 6.0)]
    assert _reach_counts(data, policies)[0] == [(8.0, 6.0, 'above_maximum')]

    empty = _rota(policies, placed=False, ctx_start=ctx[0], ctx_end=ctx[1])
    for engine in (cp_sat, basic):
        assert _placed_count(engine, empty) == 0, (mode, metric, engine.__module__)

    # Broad limit of 8h allows Saturday's 8h; Friday's 4h stay under "No limit".
    ok_policies = _catalogue_quota(settings, [{'max': 8, **broad_dates}, narrow])
    ok_data = _rota(ok_policies, placed=True, ctx_start=ctx[0], ctx_end=ctx[1])
    assert _errors(ok_data, {ok_policies[0]['id']}) == []
    assert _reach_counts(ok_data, ok_policies)[0] == [(8.0, 8.0, 'met')]
    ok_empty = _rota(ok_policies, placed=False, ctx_start=ctx[0], ctx_end=ctx[1])
    for engine in (cp_sat, basic):
        assert _placed_count(engine, ok_empty) == 1


def test_group_membership_ending_at_midnight_under_no_limit_returns_hours_to_broad():
    """Group 'No limit' ending at midnight frees only hours held in the group."""
    base = {
        'comparison': 'maximum',
        'metric': 'scheduled_hours',
        'window_alignment': 'calendar_week',
        'starts_on': '2026-10-05',
        'ends_on': '2026-10-12',
    }
    policies = _catalogue_quota(base, [
        {'max': 6},
        {'max': None, 'who': WHO['group']},
    ])
    data = _rota(policies, placed=True, group_dates=('2026-10-07', '2026-10-10'))
    assert _errors(data, {policies[0]['id']}) == [('QUOTA_ABOVE_MAXIMUM', 0, 8.0, 6.0)]
    assert _reach_counts(data, policies)[0] == [(8.0, 6.0, 'above_maximum')]
    empty = _rota(policies, placed=False, group_dates=('2026-10-07', '2026-10-10'))
    for engine in (cp_sat, basic):
        assert _placed_count(engine, empty) == 0, engine.__module__


def test_no_limit_starting_at_midnight_charges_only_pre_midnight_hours_to_broad():
    """When 'No limit' starts at Sat midnight, only Fri's 4h count on the broad line."""
    base = {
        'comparison': 'maximum',
        'metric': 'scheduled_hours',
        'window_alignment': 'calendar_week',
        'starts_on': '2026-10-05',
        'ends_on': '2026-10-12',
    }
    policies = _catalogue_quota(base, [
        {'max': 6},
        {'max': None, 'who': WHO['person'], 'starts_on': '2026-10-10'},
    ])
    data = _rota(policies, placed=True, duties=[[4, 'night']])
    assert _errors(data, {policies[0]['id']}) == []
    assert _reach_counts(data, policies)[0] == [(4.0, 6.0, 'met')]

    # Adding Monday (8h) + Friday evening (4h) = 12h > 6h breaches the broad line.
    more = _rota(policies, placed=True, duties=[[0, 'day'], [4, 'night']])
    assert _errors(more, {policies[0]['id']}) == [('QUOTA_ABOVE_MAXIMUM', 0, 12.0, 6.0)]
    empty = _rota(policies, placed=False, duties=[[0, 'day'], [4, 'night']])
    for engine in (cp_sat, basic):
        assert _placed_count(engine, empty) == 1


@pytest.mark.parametrize('bounds', ['maximum', 'both'])
@pytest.mark.parametrize(
    ('alignment', 'extra', 'broad_dates'),
    [
        (
            'calendar_week',
            {
                'window_alignment': 'calendar_week',
                'starts_on': '2026-10-05',
                'ends_on': '2026-10-12',
            },
            {},
        ),
        (
            'repeating_week',
            {'window_alignment': 'calendar_week', 'repeat': True},
            {'starts_on': '2026-10-05'},
        ),
        (
            'whole_block',
            {'starts_on': '2026-10-05', 'ends_on': '2026-10-12'},
            {},
        ),
    ],
    ids=['calendar-week', 'repeating-week', 'whole-block'],
)
def test_prorated_maximum_last_night_post_midnight_hours_counted_by_broad_line(
    bounds, alignment, extra, broad_dates,
):
    """Prorated max: narrow clips at ends_on (4h <= 5.6h); broad counts Sat 8h > 6h."""
    base = {
        'comparison': 'maximum',
        'metric': 'scheduled_hours',
        'proration_bounds': bounds,
        'proration_basis': 'department_days',
        'rounding': 'nearest',
        **extra,
    }
    policies = _catalogue_quota(base, [
        {'max': 10, **broad_dates},
        {
            'max': 14,
            'who': WHO['person'],
            'starts_on': '2026-10-07',
            'ends_on': '2026-10-10',
        },
    ])
    data = _rota(policies, placed=True)
    assert _errors(data, {policies[0]['id']}) == [('QUOTA_ABOVE_MAXIMUM', 0, 8.0, 6.0)]
    rm = _reach_counts(data, policies)
    assert rm[0] == [(8.0, 6.0, 'above_maximum')], (bounds, alignment, rm)
    assert rm[1] == [(4.0, 5.6, 'met')], (bounds, alignment, rm)

    empty = _rota(policies, placed=False)
    for engine in (cp_sat, basic):
        assert _placed_count(engine, empty) == 0, (bounds, alignment, engine.__module__)


def test_prorated_maximum_countable_session_days_counts_post_midnight_hours():
    """Mon 8h + Fri night (4h Fri + 8h Sat) yields 16h on broad line (not 8h)."""
    base = {
        'comparison': 'maximum',
        'metric': 'scheduled_hours',
        'window_alignment': 'calendar_week',
        'starts_on': '2026-10-05',
        'ends_on': '2026-10-12',
        'proration_bounds': 'maximum',
        'proration_basis': 'countable_session_days',
        'rounding': 'nearest',
    }
    policies = _catalogue_quota(base, [
        {'max': 6},
        {
            'max': 6,
            'who': WHO['person'],
            'starts_on': '2026-10-07',
            'ends_on': '2026-10-10',
        },
    ])
    data = _rota(policies, placed=True, duties=[[0, 'day'], [4, 'night']])
    assert _errors(data, {policies[0]['id']}) == [('QUOTA_ABOVE_MAXIMUM', 0, 16.0, 3.0)]
    assert _reach_counts(data, policies)[0] == [(16.0, 3.0, 'above_maximum')]
    empty = _rota(policies, placed=False, duties=[[0, 'day'], [4, 'night']])
    for engine in (cp_sat, basic):
        assert _placed_count(engine, empty) == 0, engine.__module__


def test_two_override_rules_prorated_maximum_counts_post_midnight_hours():
    """Overriding rule ending at midnight never drops post-midnight hours from base."""
    bq = {
        'kind': 'block_quota',
        'comparison': 'maximum',
        'metric': 'scheduled_hours',
        'window_alignment': 'calendar_week',
        'starts_on': '2026-10-05',
        'ends_on': '2026-10-12',
        'proration_bounds': 'maximum',
        'proration_basis': 'department_days',
        'rounding': 'nearest',
    }
    general = make_policy('general', {**bq, 'amount': 10})
    own = {
        **make_policy(
            'own',
            {**bq, 'amount': 14},
            {'conditions': WHO['person']},
            overrides=[general['id']],
        ),
        'starts_on': '2026-10-07',
        'ends_on': '2026-10-10',
    }
    policies = [general, own]
    data = _rota(policies, placed=True)
    found = _errors(data, {general['id'], own['id']})
    assert found == [('QUOTA_ABOVE_MAXIMUM', None, 8.0, 6.0)]
    empty = _rota(policies, placed=False)
    for engine in (cp_sat, basic):
        assert _placed_count(engine, empty) == 0, engine.__module__


def test_weekend_maximum_after_no_limit_ending_friday_night_counts_saturday():
    """Friday night crossing into Saturday after 'No limit' ends counts 1 weekend."""
    base = {
        'comparison': 'maximum',
        'metric': 'weekends',
        'window_alignment': 'calendar_week',
        'starts_on': '2026-10-05',
        'ends_on': '2026-10-12',
    }
    policies = _catalogue_quota(base, [
        {'max': 0},
        {
            'max': None,
            'who': WHO['person'],
            'starts_on': '2026-10-07',
            'ends_on': '2026-10-10',
        },
    ])
    data = _rota(policies, placed=True)
    assert _errors(data, {policies[0]['id']}) == [('QUOTA_ABOVE_MAXIMUM', 0, 1, 0)]
    assert _reach_counts(data, policies)[0] == [(1, 0, 'above_maximum')]
    empty = _rota(policies, placed=False)
    for engine in (cp_sat, basic):
        assert _placed_count(engine, empty) == 0, engine.__module__


def test_non_utc_timezone_splits_at_local_midnight():
    """In Asia/Riyadh (+03:00), Fri 20:00..Sat 08:00 splits at local midnight."""
    base = {
        'comparison': 'maximum',
        'metric': 'scheduled_hours',
        'window_alignment': 'calendar_week',
        'starts_on': '2026-10-05',
        'ends_on': '2026-10-12',
    }
    policies = _catalogue_quota(base, [
        {'max': 6},
        {
            'max': None,
            'who': WHO['person'],
            'starts_on': '2026-10-07',
            'ends_on': '2026-10-10',
        },
    ])
    tz_kw = {'zone': 'Asia/Riyadh', 'ctx_start': '2026-10-04', 'ctx_end': '2026-10-13'}
    data = _rota(policies, placed=True, **tz_kw)
    assert _errors(data, {policies[0]['id']}) == [('QUOTA_ABOVE_MAXIMUM', 0, 8.0, 6.0)]
    empty = _rota(policies, placed=False, **tz_kw)
    for engine in (cp_sat, basic):
        assert _placed_count(engine, empty) == 0, engine.__module__


def test_advisory_no_limit_never_weakens_mandatory_broad_line_on_last_night():
    """Hard safety invariant: an advisory 'No limit' line never removes a must limit."""
    base = {
        'comparison': 'maximum',
        'metric': 'scheduled_hours',
        'window_alignment': 'calendar_week',
        'starts_on': '2026-10-05',
        'ends_on': '2026-10-12',
    }
    policies = _catalogue_quota(base, [
        {'max': 6, 'level': 'mandatory'},
        {
            'max': None,
            'level': 'high',
            'who': WHO['person'],
            'starts_on': '2026-10-07',
            'ends_on': '2026-10-10',
        },
    ])
    data = _rota(policies, placed=True)
    assert _errors(data, {policies[0]['id']}) == [('QUOTA_ABOVE_MAXIMUM', 0, 12.0, 6.0)]
    assert _reach_counts(data, policies)[0] == [(12.0, 6.0, 'above_maximum')]
    empty = _rota(policies, placed=False)
    for engine in (cp_sat, basic):
        assert _placed_count(engine, empty) == 0, engine.__module__


@pytest.mark.parametrize('attr', ['group', 'dated_rank'])
@pytest.mark.parametrize('other_kind', ['no_limit', 'prorated', 'override'])
def test_unrelated_person_line_never_drops_midnight_attribute_hours(attr, other_kind):
    """P1's Mon-only line must never alter P0's 12h Fri night when P0's attr ends Sat."""
    base = {
        'comparison': 'maximum',
        'metric': 'scheduled_hours',
        'window_alignment': 'calendar_week',
        'starts_on': '2026-10-05',
        'ends_on': '2026-10-12',
    }
    if other_kind == 'override':
        bq = {'kind': 'block_quota', **base}
        general = make_policy(
            'general-attr',
            {**bq, 'amount': 8},
            {'conditions': WHO[attr]},
        )
        own = {
            **make_policy(
                'p1-mon-override',
                {
                    **bq,
                    'amount': 14,
                    'proration_bounds': 'maximum',
                    'proration_basis': 'department_days',
                    'rounding': 'nearest',
                },
                {'conditions': WHO['other_person']},
                overrides=[general['id']],
            ),
            'starts_on': '2026-10-05',
            'ends_on': '2026-10-06',
        }
        policies = [general, own]
        expected = [('QUOTA_ABOVE_MAXIMUM', None, 12.0, 8.0)]
    else:
        proration = (
            {
                'proration_bounds': 'maximum',
                'proration_basis': 'department_days',
                'rounding': 'nearest',
            }
            if other_kind == 'prorated'
            else {}
        )
        policies = _catalogue_quota(
            {**base, **proration},
            [
                {'max': 10 if other_kind == 'prorated' else 8, 'who': WHO[attr]},
                {
                    'max': None if other_kind == 'no_limit' else 14,
                    'who': WHO['other_person'],
                    'starts_on': '2026-10-05',
                    'ends_on': '2026-10-06',
                },
            ],
        )
        expected = [('QUOTA_ABOVE_MAXIMUM', 0, 12.0, 8.0)]

    kw = {
        'people': 2,
        'group_dates': ('2026-10-05', '2026-10-10') if attr == 'group' else ('2020-01-01', '2029-01-01'),
        'rank_dates': ('2026-10-05', '2026-10-10') if attr == 'dated_rank' else None,
    }
    data = _rota(policies, placed=True, **kw)
    ids = {policy['id'] for policy in policies}
    assert _errors(data, ids) == expected, (attr, other_kind)
    if other_kind != 'override':
        assert _reach_counts(data, policies)[0] == [(12.0, 8.0, 'above_maximum')]

    empty = _rota(policies, placed=False, **kw)
    for engine in (cp_sat, basic):
        assert _placed_count(engine, empty) == 0, (attr, other_kind, engine.__module__)


@pytest.mark.parametrize('attr', ['group', 'dated_rank'])
def test_unrelated_date_no_limit_never_drops_midnight_attribute_hours(attr):
    """P0's Mon-only 'No limit' must never alter P0's 12h Fri night when attr ends Sat."""
    base = {
        'comparison': 'maximum',
        'metric': 'scheduled_hours',
        'window_alignment': 'calendar_week',
        'starts_on': '2026-10-05',
        'ends_on': '2026-10-12',
    }
    policies = _catalogue_quota(base, [
        {'max': 8, 'who': WHO[attr]},
        {
            'max': None,
            'who': WHO['person'],
            'starts_on': '2026-10-05',
            'ends_on': '2026-10-06',
        },
    ])
    kw = {
        'group_dates': ('2026-10-05', '2026-10-10') if attr == 'group' else ('2020-01-01', '2029-01-01'),
        'rank_dates': ('2026-10-05', '2026-10-10') if attr == 'dated_rank' else None,
    }
    data = _rota(policies, placed=True, **kw)
    assert _errors(data, {policies[0]['id']}) == [('QUOTA_ABOVE_MAXIMUM', 0, 12.0, 8.0)]
    assert _reach_counts(data, policies)[0] == [(12.0, 8.0, 'above_maximum')]

    empty = _rota(policies, placed=False, **kw)
    for engine in (cp_sat, basic):
        assert _placed_count(engine, empty) == 0, (attr, engine.__module__)


@pytest.mark.parametrize('attr', ['group', 'dated_rank'])
def test_replacement_on_sat_only_with_midnight_attribute_end_keeps_fri_hours(attr):
    """When Sat-only 'No limit' fires and attr ends Sat midnight, Fri's 4h still count."""
    base = {
        'comparison': 'maximum',
        'metric': 'scheduled_hours',
        'window_alignment': 'calendar_week',
        'starts_on': '2026-10-05',
        'ends_on': '2026-10-12',
    }
    kw = {
        'group_dates': ('2026-10-05', '2026-10-10') if attr == 'group' else ('2020-01-01', '2029-01-01'),
        'rank_dates': ('2026-10-05', '2026-10-10') if attr == 'dated_rank' else None,
    }
    # Max 2h catches Fri's 4h across evaluate(), reach(), CP-SAT, and basic.
    tight = _catalogue_quota(base, [
        {'max': 2, 'who': WHO[attr]},
        {'max': None, 'who': WHO['person'], 'starts_on': '2026-10-10'},
    ])
    data = _rota(tight, placed=True, **kw)
    assert _errors(data, {tight[0]['id']}) == [('QUOTA_ABOVE_MAXIMUM', 0, 4.0, 2.0)]
    assert _reach_counts(data, tight)[0] == [(4.0, 2.0, 'above_maximum')]
    empty = _rota(tight, placed=False, **kw)
    for engine in (cp_sat, basic):
        assert _placed_count(engine, empty) == 0, (attr, engine.__module__)

    # Max 6h allows Fri's 4h because Sat's 8h are under 'No limit'.
    roomy = _catalogue_quota(base, [
        {'max': 6, 'who': WHO[attr]},
        {'max': None, 'who': WHO['person'], 'starts_on': '2026-10-10'},
    ])
    ok_data = _rota(roomy, placed=True, **kw)
    assert _errors(ok_data, {roomy[0]['id']}) == []
    assert _reach_counts(ok_data, roomy)[0] == [(4.0, 6.0, 'met')]
    ok_empty = _rota(roomy, placed=False, **kw)
    for engine in (cp_sat, basic):
        assert _placed_count(engine, ok_empty) == 1, (attr, engine.__module__)


@pytest.mark.parametrize('attr', ['group', 'dated_rank'])
def test_replacement_on_fri_only_with_midnight_attribute_end_hands_sat_to_everyone(attr):
    """Fri-only 'No limit' + attr ending Sat midnight: attr takes 0h, everyone takes Sat 8h."""
    base = {
        'comparison': 'maximum',
        'metric': 'scheduled_hours',
        'window_alignment': 'calendar_week',
        'starts_on': '2026-10-05',
        'ends_on': '2026-10-12',
    }
    kw = {
        'group_dates': ('2026-10-05', '2026-10-10') if attr == 'group' else ('2020-01-01', '2029-01-01'),
        'rank_dates': ('2026-10-05', '2026-10-10') if attr == 'dated_rank' else None,
    }
    policies = _catalogue_quota(base, [
        {'max': 6},
        {'max': 6, 'who': WHO[attr]},
        {
            'max': None,
            'who': WHO['person'],
            'starts_on': '2026-10-07',
            'ends_on': '2026-10-10',
        },
    ])
    data = _rota(policies, placed=True, **kw)
    assert _errors(data, {policies[0]['id']}) == [('QUOTA_ABOVE_MAXIMUM', 0, 8.0, 6.0)]
    rm = _reach_counts(data, policies)
    assert rm[0] == [(8.0, 6.0, 'above_maximum')], (attr, rm)
    assert rm[1] == [(0.0, 6.0, 'met')], (attr, rm)
    empty = _rota(policies, placed=False, **kw)
    for engine in (cp_sat, basic):
        assert _placed_count(engine, empty) == 0, (attr, engine.__module__)


def test_expired_clinic_grant_reach_details_matches_reach_summary():
    """Expired clinic grant puts P0 in clinic_people; details=True must match details=False."""
    base = {
        'comparison': 'maximum',
        'metric': 'scheduled_hours',
        'window_alignment': 'calendar_week',
        'starts_on': '2026-10-05',
        'ends_on': '2026-10-12',
    }
    no_skill = {
        'match': 'all',
        'conditions': [{'field': 'capability_ids', 'op': 'none', 'values': [SKILL]}],
    }
    policies = _catalogue_quota(base, [
        {'max': 6, 'who': no_skill},
        {
            'max': None,
            'who': WHO['person'],
            'starts_on': '2026-10-07',
            'ends_on': '2026-10-10',
        },
    ])
    data = _rota(policies, placed=True)
    data['capabilities'] = {
        SKILL: {
            'id': SKILL,
            'name': 'Synthetic clinic skill',
            'service_ids': [CLINIC],
            'expiry_required': False,
            'starts_on': '2020-01-01',
            'ends_on': None,
            'active': True,
        },
    }
    data['grants'] = [{
        'id': uid('expired-clinic-grant'),
        'person_id': P0,
        'capability_id': SKILL,
        'department_id': DEPARTMENT,
        'service_id': CLINIC,
        'revoked': False,
        'starts_on': '2025-01-01',
        'ends_on': '2025-06-01',
    }]
    a = datetime.fromisoformat('2026-10-05T00:00:00+00:00')
    b = datetime.fromisoformat('2026-10-12T00:00:00+00:00')
    pid = policies[0]['id']

    # Check both loaded-rota and unloaded (rule-editor preview) modes.
    unloaded = {k: v for k, v in data.items() if k not in {'workspace', 'shifts'}}
    for variant_name, variant in (('loaded', data), ('unloaded', unloaded)):
        snap = EvaluationSnapshot({**variant, '_person_rows': index_person_rows(variant)})
        summary = reach(snap, policies, a, b, details=False)
        detailed = reach(snap, policies, a, b, details=True)
        assert detailed['reach'][pid] == summary[pid] == 1, (variant_name, summary, detailed)
        line0 = next(
            row for row in detailed['details'][pid]['lines'] if row['line'] == 0
        )
        assert [p['person_id'] for p in line0['people']] == [P0], (variant_name, line0)
        if variant_name == 'loaded':
            assert [
                (c['actual'], c['amount'], c['status'])
                for c in line0['people'][0]['counts']
            ] == [(8.0, 6.0, 'above_maximum')]


def test_reach_details_direct_call_initializes_private_line_index_cache():
    """Direct reach_details() works without _line_index_cache and never mutates caller caches."""
    base = {
        'comparison': 'maximum',
        'metric': 'scheduled_hours',
        'window_alignment': 'calendar_week',
        'starts_on': '2026-10-05',
        'ends_on': '2026-10-12',
    }
    policies = _catalogue_quota(base, [
        {'max': 6},
        {
            'max': None,
            'who': WHO['person'],
            'starts_on': '2026-10-07',
            'ends_on': '2026-10-10',
        },
    ])
    a = datetime.fromisoformat('2026-10-05T00:00:00+00:00')
    b = datetime.fromisoformat('2026-10-12T00:00:00+00:00')
    pid = policies[0]['id']

    # 1. Direct caller without '_line_index_cache' on the snapshot.
    plain = _rota(policies, placed=True)
    assert '_line_index_cache' not in plain
    plain_before = copy.deepcopy(plain)
    copies = active_rules(policies, context=plain, counting=False)
    details_plain = reach_details(plain, copies, a, b)
    line0_plain = next(row for row in details_plain[pid]['lines'] if row['line'] == 0)
    assert [
        (c['actual'], c['amount'], c['status'])
        for p in line0_plain['people']
        if p['person_id'] == P0
        for c in p['counts']
    ] == [(8.0, 6.0, 'above_maximum')]
    assert '_line_index_cache' not in plain
    assert plain == plain_before

    # 2. Direct caller with an existing '_line_index_cache' dict on the snapshot.
    existing_cache = {'sentinel': 'untouched'}
    with_cache = {**copy.deepcopy(plain), '_line_index_cache': existing_cache}
    with_cache_before = copy.deepcopy(with_cache)
    copies_cached = active_rules(policies, context=with_cache, counting=False)
    details_cached = reach_details(with_cache, copies_cached, a, b)
    line0_cached = next(row for row in details_cached[pid]['lines'] if row['line'] == 0)
    assert [
        (c['actual'], c['amount'], c['status'])
        for p in line0_cached['people']
        if p['person_id'] == P0
        for c in p['counts']
    ] == [(8.0, 6.0, 'above_maximum')]
    assert existing_cache == {'sentinel': 'untouched'}
    assert with_cache == with_cache_before
