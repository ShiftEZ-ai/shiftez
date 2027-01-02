"""Fair-share expectations prorate across eligible sub-spans instead of forcing catch-up (FR-01, #4821)."""
from copy import deepcopy
from datetime import date
from uuid import UUID

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain import fairness as f


def _uid(n):
    return str(UUID(int=9000 + n))


A, B, C, DEPT = _uid(1), _uid(2), _uid(3), _uid(4)
CAT_JR, CAT_SR = _uid(5), _uid(6)
SVC, SVC_OTHER = _uid(7), _uid(8)
LOC, LTYPE, TYPE = _uid(9), _uid(10), _uid(11)
CAP, PROG, POL, RESTR = _uid(12), _uid(13), _uid(14), _uid(15)


def _world(
    *,
    mode='clinic',
    b_start='2026-10-15',
    b_end=None,
    b_extra_spans=(),
    first='2026-10-01',
    last='2026-10-29',
    days=(2, 5, 9, 16, 19, 23),
    tz='UTC',
    rule_overrides=None,
    goal_scope=None,
    share_adjustment=None,
    leave_rows=(),
    b_inactive_from=None,
    include_c_full=False,
):
    """Build a synthetic department where A is eligible all period and B changes eligibility mid-period."""
    people_ids = [A, B, C] if include_c_full else [A, B]
    tdef = {
        'session_units': 1,
        'requirements': [{
            'from_minute': 0, 'to_minute': None, 'minimum': 1, 'target': 1, 'maximum': 1,
            'capabilities': [], 'distinct_capability_seats': False,
        }],
    }
    if mode == 'rank':
        tdef['allowed_category_ids'] = [CAT_SR]
    elif mode == 'skill':
        tdef['requirements'][0]['capabilities'] = [{'capability_id': CAP, 'minimum': 1}]
    elif mode == 'programme':
        tdef['programme_required'] = True
        tdef['required_programme_ids'] = [PROG]
    elif mode == 'lead':
        tdef['lead'] = {'minimum': 1, 'maximum': 1, 'category_ids': [CAT_SR], 'capability_ids': []}
        tdef['requirements'][0].update(minimum=1, target=1, maximum=2)
    elif mode == 'supervision':
        tdef['supervision'] = {
            'trainee_category_ids': [CAT_JR],
            'capability_id': CAP,
            'trainees_per_supervisor': 1,
            'require_pairing': True,
        }

    shifts = []
    for idx, day in enumerate(days, 1):
        day_str = day if isinstance(day, str) else f'{first[:8]}{day:02d}'
        s = f'{day_str}T08:00:00+00:00'
        e = f'{day_str}T12:00:00+00:00'
        shifts.append({
            'id': _uid(100 + idx), 'start': s, 'end': e, 'cancelled': False, 'closed': False, 'locked': False,
            'assignment_type_id': TYPE, 'type_revision': 1, 'service_ids': [SVC], 'location_id': LOC,
            'series_id': None, 'attributes': {},
            'type_snapshot': {'name': 'Synthetic Duty', 'definition': deepcopy(tdef)},
            'participants': [],
        })

    def _spans(default_start='2020-01-01'):
        if b_extra_spans:
            return list(b_extra_spans)
        return [(b_start, b_end)]

    memberships = [
        {'id': _uid(201), 'person_id': A, 'department_id': DEPT, 'category_id': CAT_SR, 'starts_on': '2020-01-01', 'ends_on': None},
    ]
    if include_c_full:
        memberships.append(
            {'id': _uid(299), 'person_id': C, 'department_id': DEPT, 'category_id': CAT_SR, 'starts_on': '2020-01-01', 'ends_on': None},
        )
    if mode in ('rank', 'restriction', 'lead'):
        # B is a department member throughout the period, changing rank mid-period.
        if b_extra_spans:
            memberships.append({'id': _uid(202), 'person_id': B, 'department_id': DEPT, 'category_id': CAT_JR, 'starts_on': '2020-01-01', 'ends_on': b_extra_spans[0][0]})
            for i, (lo, hi) in enumerate(b_extra_spans):
                memberships.append({'id': _uid(210 + i), 'person_id': B, 'department_id': DEPT, 'category_id': CAT_SR, 'starts_on': lo, 'ends_on': hi})
                if hi is not None:
                    nxt = b_extra_spans[i + 1][0] if i + 1 < len(b_extra_spans) else None
                    memberships.append({'id': _uid(220 + i), 'person_id': B, 'department_id': DEPT, 'category_id': CAT_JR, 'starts_on': hi, 'ends_on': nxt})
        else:
            if b_start and b_start > '2020-01-01':
                memberships.append({'id': _uid(202), 'person_id': B, 'department_id': DEPT, 'category_id': CAT_JR, 'starts_on': '2020-01-01', 'ends_on': b_start})
            memberships.append({'id': _uid(203), 'person_id': B, 'department_id': DEPT, 'category_id': CAT_SR, 'starts_on': b_start or '2020-01-01', 'ends_on': b_end})
            if b_end:
                memberships.append({'id': _uid(204), 'person_id': B, 'department_id': DEPT, 'category_id': CAT_JR, 'starts_on': b_end, 'ends_on': None})
    else:
        memberships.append({'id': _uid(202), 'person_id': B, 'department_id': DEPT, 'category_id': CAT_SR, 'starts_on': '2020-01-01', 'ends_on': None})

    eligibilities = [
        {'id': _uid(301), 'person_id': A, 'service_id': SVC, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
    ]
    if include_c_full:
        eligibilities.append({'id': _uid(399), 'person_id': C, 'service_id': SVC, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None})
    if mode == 'clinic':
        for i, (lo, hi) in enumerate(_spans()):
            eligibilities.append({'id': _uid(310 + i), 'person_id': B, 'service_id': SVC, 'active': True, 'starts_on': lo, 'ends_on': hi})
    else:
        eligibilities.append({'id': _uid(302), 'person_id': B, 'service_id': SVC, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None})

    grants = []
    if mode in ('skill', 'supervision'):
        grants.append({'id': _uid(401), 'person_id': A, 'department_id': DEPT, 'capability_id': CAP, 'service_id': None, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None})
        if include_c_full:
            grants.append({'id': _uid(499), 'person_id': C, 'department_id': DEPT, 'capability_id': CAP, 'service_id': None, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None})
        for i, (lo, hi) in enumerate(_spans()):
            grants.append({'id': _uid(410 + i), 'person_id': B, 'department_id': DEPT, 'capability_id': CAP, 'service_id': None, 'active': True, 'starts_on': lo, 'ends_on': hi})

    programme_memberships = []
    if mode == 'programme':
        programme_memberships.append({'id': _uid(501), 'person_id': A, 'department_id': DEPT, 'programme_id': PROG, 'starts_on': '2020-01-01', 'ends_on': None})
        if include_c_full:
            programme_memberships.append({'id': _uid(599), 'person_id': C, 'department_id': DEPT, 'programme_id': PROG, 'starts_on': '2020-01-01', 'ends_on': None})
        for i, (lo, hi) in enumerate(_spans()):
            programme_memberships.append({'id': _uid(510 + i), 'person_id': B, 'department_id': DEPT, 'programme_id': PROG, 'starts_on': lo, 'ends_on': hi})

    rule = {
        'kind': 'balance_goal', 'metric': 'duties', 'period': 'rota', 'aim': 'equal_share',
        'share_by': 'available_days', 'tolerance_percent': 0, 'tolerance_units': 0, 'optimize_greedy': True,
    }
    if rule_overrides:
        rule.update(rule_overrides)

    policies = []
    if share_adjustment is not None:
        # Catalogue fair_share with a per-person FTE adjustment on B.
        lines = [
            {'id': _uid(601), 'numbers': {'apply': {'value': None, 'level': 'high'}}, 'settings': {'balance_goal': {}}},
            {'id': _uid(602), 'who': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [B]}]},
             'numbers': {'apply': {'value': None, 'level': 'high'}},
             'settings': {'balance_goal': {'share_adjustment': share_adjustment}}},
        ]
        settings = {k: v for k, v in rule.items() if k != 'kind'}
        policies.append({
            'id': POL, 'name': 'Fair share duties', 'kind': 'catalogue', 'department_id': DEPT,
            'status': 'active', 'revision': 1, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None,
            'definition': {'rule': {'kind': 'catalogue', 'id': 'fair_share', 'catalogue_version': 2,
                                    'settings': {'balance_goal': settings}, 'lines': lines}},
        })
    else:
        goal_def = PolicyDefinition.model_validate({
            'severity': 'advisory', 'strength': 'high', 'scope': goal_scope or {}, 'rule': rule,
        }, context={'historical': True}).model_dump(mode='json')
        policies.append({
            'id': POL, 'name': 'Fair share duties', 'department_id': DEPT, 'status': 'active',
            'revision': 1, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': goal_def,
        })

    if mode == 'restriction':
        restr_def = PolicyDefinition.model_validate({
            'severity': 'mandatory',
            'scope': {'category_ids': [CAT_JR]},
            'rule': {'kind': 'restriction'},
        }, context={'historical': True}).model_dump(mode='json')
        policies.append({
            'id': RESTR, 'name': 'No junior on senior duty', 'department_id': DEPT, 'status': 'active',
            'revision': 1, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': restr_def,
        })

    people = {
        pid: {
            'id': pid, 'display_name': f'Staff {idx}', 'active': not (pid == B and b_inactive_from),
            'inactive_from': b_inactive_from if pid == B else None, 'tags': [],
        }
        for idx, pid in enumerate(people_ids, 1)
    }

    return {
        'organisation': {'id': _uid(90), 'timezone': tz, 'week_start': 0},
        'department': {'id': DEPT, 'weekend_days': [5, 6]},
        'workspace': {'id': _uid(91), 'department_id': DEPT, 'starts_on': first, 'ends_on': last},
        'people': people,
        'memberships': memberships, 'eligibilities': eligibilities, 'grants': grants,
        'programme_memberships': programme_memberships, 'rotations': [],
        'availability': [{'id': _uid(700 + i), **row} if 'id' not in row else row for i, row in enumerate(leave_rows)],
        'closures': [], 'operating_calendars': {}, 'resources': {}, 'resource_types': {},
        'resource_bookings': [], 'resource_closures': [], 'wishes': [], 'mentorships': [],
        'categories': {
            CAT_JR: {'id': CAT_JR, 'name': 'Junior', 'department_id': DEPT, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
            CAT_SR: {'id': CAT_SR, 'name': 'Senior', 'department_id': DEPT, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
        },
        'services': {
            SVC: {'id': SVC, 'name': 'Clinic A', 'department_id': DEPT, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
            SVC_OTHER: {'id': SVC_OTHER, 'name': 'Clinic B', 'department_id': DEPT, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
        },
        'location_types': {LTYPE: {'id': LTYPE, 'name': 'Room', 'department_id': DEPT, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}},
        'locations': {LOC: {'id': LOC, 'name': 'Room 1', 'department_id': DEPT, 'location_type_id': LTYPE, 'active': True, 'parent_id': None, 'capacity': 10, 'starts_on': '2020-01-01', 'ends_on': None}},
        'capabilities': {CAP: {'id': CAP, 'name': 'Skill X', 'department_id': DEPT, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}},
        'programmes': {PROG: {'id': PROG, 'name': 'Prog Y', 'department_id': DEPT, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}},
        'types': {TYPE: {'id': TYPE, 'name': 'Synthetic Duty', 'department_id': DEPT, 'active': True, 'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': tdef}},
        'policies': policies, 'exceptions': [], 'lead_balance': 'off',
        'shifts': shifts, 'focus_ids': [s['id'] for s in shifts], 'fingerprint': 'fr01-repro',
        'generation_options': {'shortlist_width': 0},
    }


def test_supervision_proration_ignores_nonsupervised_duties_in_mixed_rota_and_static_fallback():
    """Mixed rota (supervised + non-supervised duties) must require supervision authority on supervised profiles."""
    type_unsup = _uid(41)
    data = _world(mode='supervision', b_start='2026-10-15',
                  rule_overrides={'metric': 'supervision', 'share_by': 'available_days'})
    unsup_def = {
        'session_units': 1,
        'requirements': [{
            'from_minute': 0, 'to_minute': None, 'minimum': 1, 'target': 1, 'maximum': 1,
            'capabilities': [], 'distinct_capability_seats': False,
        }],
    }
    data['types'][type_unsup] = {
        'id': type_unsup, 'name': 'Unsupervised Duty', 'department_id': DEPT, 'active': True,
        'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': unsup_def,
    }
    unsup_shift = {
        'id': _uid(190), 'start': '2026-10-03T08:00:00+00:00', 'end': '2026-10-03T12:00:00+00:00',
        'cancelled': False, 'closed': False, 'locked': False,
        'assignment_type_id': type_unsup, 'type_revision': 1, 'service_ids': [SVC], 'location_id': LOC,
        'series_id': None, 'attributes': {},
        'type_snapshot': {'name': 'Unsupervised Duty', 'definition': deepcopy(unsup_def)},
        'participants': [],
    }
    data['shifts'].append(unsup_shift)
    data['focus_ids'].append(unsup_shift['id'])
    first, last = f.rota_dates(data)
    assert f.eligibility_intervals(data, data['policies'][0], B, first, last) == [(date(2026, 10, 15), last)]

    # Static fallback (no matching shifts) with mixed static types + service-scoped supervisor grant on SVC.
    for g in data['grants']:
        g['service_id'] = SVC
    static_policy = deepcopy(data['policies'][0])
    static_policy['definition']['rule'].update(assignment_type_ids=[type_unsup, TYPE], service_ids=[SVC])
    assert f.eligibility_intervals(data, static_policy, A, date(2026, 10, 1), date(2026, 10, 29), shifts=()) == [
        (date(2026, 10, 1), date(2026, 10, 29))]
    assert f.eligibility_intervals(data, static_policy, B, date(2026, 10, 1), date(2026, 10, 29), shifts=()) == [
        (date(2026, 10, 15), date(2026, 10, 29))]


def test_person_dates_cache_isolates_narrowed_focus_views():
    """Sharing `_person_dates_cache` across narrowed `focus_ids` views must never collide."""
    type_open = _uid(42)
    data = _world(mode='skill', b_start='2026-10-15')
    open_def = {
        'session_units': 1,
        'requirements': [{
            'from_minute': 0, 'to_minute': None, 'minimum': 1, 'target': 1, 'maximum': 1,
            'capabilities': [], 'distinct_capability_seats': False,
        }],
    }
    data['types'][type_open] = {
        'id': type_open, 'name': 'Open Duty', 'department_id': DEPT, 'active': True,
        'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': open_def,
    }
    open_shift = {
        'id': _uid(191), 'start': '2026-10-03T08:00:00+00:00', 'end': '2026-10-03T12:00:00+00:00',
        'cancelled': False, 'closed': False, 'locked': False,
        'assignment_type_id': type_open, 'type_revision': 1, 'service_ids': [SVC], 'location_id': LOC,
        'series_id': None, 'attributes': {},
        'type_snapshot': {'name': 'Open Duty', 'definition': deepcopy(open_def)},
        'participants': [],
    }
    data['shifts'].append(open_shift)
    shared_cache = {}
    pol = data['policies'][0]
    open_view = {**data, 'focus_ids': [open_shift['id']], '_person_dates_cache': shared_cache}
    skill_view = {**data, 'focus_ids': [data['shifts'][0]['id']], '_person_dates_cache': shared_cache}

    assert f.eligibility_intervals(open_view, pol, B, date(2026, 10, 1), date(2026, 10, 29)) == [
        (date(2026, 10, 1), date(2026, 10, 29))]
    assert f.eligibility_intervals(skill_view, pol, B, date(2026, 10, 1), date(2026, 10, 29)) == [
        (date(2026, 10, 15), date(2026, 10, 29))]


def test_weekday_and_leave_buffer_restrictions_do_not_collapse_standing_eligibility():
    """Single-weekday and leave-buffer restrictions preserve eligibility when other duty profiles remain open."""
    # Days: Oct 5 (Mon=0), Oct 7 (Wed=2), Oct 8 (Thu=3).
    data = _world(mode='clinic', b_start='2020-01-01', days=(5, 7, 8))
    data['policies'].extend([
        {
            'id': _uid(71), 'name': 'No Thursdays for B', 'department_id': DEPT, 'status': 'active',
            'revision': 1, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None,
            'definition': PolicyDefinition.model_validate({
                'severity': 'mandatory',
                'scope': {'person_id': B},
                'rule': {'kind': 'restriction', 'weekdays': [3], 'start_time': '00:00', 'end_time': '24:00'},
            }, context={'historical': True}).model_dump(mode='json'),
        },
        {
            'id': _uid(72), 'name': 'Leave buffer', 'department_id': DEPT, 'status': 'active',
            'revision': 1, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None,
            'definition': PolicyDefinition.model_validate({
                'severity': 'mandatory',
                'scope': {},
                'rule': {'kind': 'restriction', 'weekdays': list(range(7)),
                         'start_time': '00:00', 'end_time': '24:00', 'leave_buffer_days': 1},
            }, context={'historical': True}).model_dump(mode='json'),
        },
    ])
    pol = data['policies'][0]
    assert f.eligibility_intervals(data, pol, A, date(2026, 10, 1), date(2026, 10, 29)) == [
        (date(2026, 10, 1), date(2026, 10, 29))]
    assert f.eligibility_intervals(data, pol, B, date(2026, 10, 1), date(2026, 10, 29)) == [
        (date(2026, 10, 1), date(2026, 10, 29))]


def test_lead_turns_eligibility_evaluates_intervals_outside_shift_timestamps():
    """Lead-turn eligibility spans evaluate cleanly before or after representative shift dates."""
    data = _world(mode='lead', b_start='2026-10-15', days=(2, 5, 9),
                  rule_overrides={'metric': 'lead_turns', 'period': 'rolling', 'period_days': 60})
    pol = data['policies'][0]
    # Prior gap before all shifts: A is eligible all September; B is not yet Senior.
    assert f.eligibility_intervals(data, pol, A, date(2026, 9, 1), date(2026, 10, 1)) == [
        (date(2026, 9, 1), date(2026, 10, 1))]
    assert f.eligibility_intervals(data, pol, B, date(2026, 9, 1), date(2026, 10, 1)) == []
    # Mid-period promotion after all shifts (shifts only on Oct 2, 5, 9): B is still eligible Oct 15..29.
    assert f.eligibility_intervals(data, pol, B, date(2026, 10, 1), date(2026, 10, 29)) == [
        (date(2026, 10, 15), date(2026, 10, 29))]


def test_multiline_team_leads_policy_profiles_are_shift_order_invariant():
    """Multi-line `team_leads` catalogue policies sharing policy id/revision/dates must not collide across shift order."""
    # Days: Oct 5 (Mon=0), Oct 7 (Wed=2). A is Senior all period; B is Junior all period.
    data = _world(mode='clinic', b_start='2020-01-01', days=(5, 7),
                  rule_overrides={'metric': 'lead_turns'})
    data['memberships'][1]['category_id'] = CAT_JR
    team_leads = {
        'id': _uid(80), 'name': 'Multi-line team leads', 'kind': 'catalogue', 'department_id': DEPT,
        'status': 'active', 'revision': 1, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None,
        'definition': PolicyDefinition.model_validate({
            'severity': 'mandatory',
            'scope': {},
            'rule': {
                'kind': 'catalogue', 'id': 'team_leads', 'catalogue_version': 2,
                'lines': [
                    {
                        'id': _uid(81),
                        'who': {'match': 'all', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [CAT_SR]}]},
                        'weekdays': [0],
                        'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 1, 'level': 'mandatory'}},
                    },
                    {
                        'id': _uid(82),
                        'who': {'match': 'all', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [CAT_JR, CAT_SR]}]},
                        'weekdays': [2],
                        'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 1, 'level': 'mandatory'}},
                    },
                ],
            },
        }, context={'historical': True}).model_dump(mode='json'),
    }
    data['policies'].append(team_leads)
    reversed_data = deepcopy(data)
    reversed_data['shifts'] = list(reversed(reversed_data['shifts']))
    reversed_data['focus_ids'] = [s['id'] for s in reversed_data['shifts']]

    pol_fwd = data['policies'][0]
    pol_rev = reversed_data['policies'][0]
    expected_span = [(date(2026, 10, 1), date(2026, 10, 29))]
    assert f.eligibility_intervals(data, pol_fwd, A, date(2026, 10, 1), date(2026, 10, 29)) == expected_span
    assert f.eligibility_intervals(data, pol_fwd, B, date(2026, 10, 1), date(2026, 10, 29)) == expected_span
    assert f.eligibility_intervals(reversed_data, pol_rev, A, date(2026, 10, 1), date(2026, 10, 29)) == expected_span
    assert f.eligibility_intervals(reversed_data, pol_rev, B, date(2026, 10, 1), date(2026, 10, 29)) == expected_span


def test_lead_turns_legacy_type_snapshot_without_definition_does_not_raise():
    """Legacy shifts whose `type_snapshot` lacks `'definition'` must not raise `KeyError: 'definition'` for `lead_turns`."""
    data = _world(mode='lead', b_start='2026-10-15', rule_overrides={'metric': 'lead_turns'})
    # Strip 'definition' from the first shift (legacy snapshot mixed with modern shifts).
    mixed = deepcopy(data)
    mixed['shifts'][0]['type_snapshot'] = {'name': 'Legacy Duty'}
    pol_mixed = mixed['policies'][0]
    assert f.eligibility_intervals(mixed, pol_mixed, A, date(2026, 10, 1), date(2026, 10, 29)) == [
        (date(2026, 10, 1), date(2026, 10, 29))]
    assert f.eligibility_intervals(mixed, pol_mixed, B, date(2026, 10, 1), date(2026, 10, 29)) == [
        (date(2026, 10, 15), date(2026, 10, 29))]

    # Also verify when EVERY matching shift has a legacy `type_snapshot` without `'definition'` (or None).
    all_legacy = deepcopy(data)
    for idx, shift in enumerate(all_legacy['shifts']):
        shift['type_snapshot'] = None if idx == 0 else {'name': 'Legacy Duty'}
    pol_legacy = all_legacy['policies'][0]
    assert f.eligibility_intervals(all_legacy, pol_legacy, A, date(2026, 10, 1), date(2026, 10, 29)) == []
    assert f.eligibility_intervals(all_legacy, pol_legacy, B, date(2026, 10, 1), date(2026, 10, 29)) == []


@pytest.mark.parametrize('mode', ['clinic', 'rank', 'skill', 'programme', 'restriction'])
def test_eligibility_intervals_preserve_gaps_and_clip_to_the_requested_window(mode):
    spans = [('2026-10-01', '2026-10-08'), ('2026-10-22', '2026-10-29')]
    data = _world(mode=mode, b_extra_spans=spans)
    before = deepcopy(data)
    policy = data['policies'][0]
    first, last = date(2026, 10, 3), date(2026, 10, 27)
    assert f.eligibility_intervals(data, policy, A, first, last) == [(first, last)]
    assert f.eligibility_intervals(data, policy, B, first, last) == [
        (first, date(2026, 10, 8)), (date(2026, 10, 22), last)]
    assert f.eligibility_intervals(data, policy, B, first, first) == []
    assert data == before


@pytest.mark.parametrize('first,transition,last', [
    ('2026-03-22', '2026-03-29', '2026-04-05'),
    ('2026-10-18', '2026-10-25', '2026-11-01'),
])
def test_eligibility_boundaries_use_local_dates_across_dst(first, transition, last):
    data = _world(first=first, last=last, b_start=transition, days=(transition,), tz='Europe/London')
    policy = data['policies'][0]
    start, cut, end = map(date.fromisoformat, (first, transition, last))
    assert f.eligibility_intervals(data, policy, A, start, end) == [(start, end)]
    assert f.eligibility_intervals(data, policy, B, start, end) == [(cut, end)]


def test_deactivation_cuts_off_eligibility_even_with_no_shift_on_the_boundary():
    data = _world(b_start='2026-10-03', b_inactive_from='2026-10-15')
    assert f.eligibility_intervals(data, data['policies'][0], B, *f.rota_dates(data)) == [
        (date(2026, 10, 3), date(2026, 10, 15))]


def test_reduced_snapshot_falls_back_to_scoped_membership():
    data = _world(mode='rank', goal_scope={'category_ids': [CAT_JR]})
    del data['people'][B]['active']
    first, last = f.rota_dates(data)
    assert f.eligibility_intervals(data, data['policies'][0], B, first, last) == [(first, date(2026, 10, 15))]
    assert f.eligibility_intervals(data, data['policies'][0], A, first, last) == []


def test_combined_goal_joins_only_applicable_sources_and_merges_adjacent_intervals():
    data = _world(mode='restriction')
    data['policies'] = data['policies'][:1]
    policy = data['policies'][0]
    junior, senior = deepcopy(policy), deepcopy(policy)
    junior['definition']['scope'] = {'category_ids': [CAT_JR]}
    senior['definition']['scope'] = {'category_ids': [CAT_SR], 'person_id': B}
    first, last = f.rota_dates(data)
    combined = f.comparison_goal([junior, senior])
    assert f.eligibility_intervals(data, junior, B, first, last) == [(first, date(2026, 10, 15))]
    assert f.eligibility_intervals(data, senior, B, first, last) == [(date(2026, 10, 15), last)]
    assert f.eligibility_intervals(data, combined, B, first, last) == [(first, last)]
    assert f.eligibility_intervals(data, combined, A, first, last) == []


def test_regular_and_overtime_service_eligibility_are_distinct_profiles():
    data = _world(days=(5, 7))
    regular, overtime = data['shifts']
    overtime['overtime'] = True
    data['eligibilities'][1]['duty_mode'] = 'overtime'
    data['_person_dates_cache'] = {}
    first, last = f.rota_dates(data)
    policy = data['policies'][0]
    expected = [(date(2026, 10, 15), last)]
    assert f.eligibility_intervals(data, policy, B, first, last, shifts=[regular]) == []
    assert f.eligibility_intervals(data, policy, B, first, last, shifts=[overtime]) == expected
    assert f.eligibility_intervals(data, policy, B, first, last) == expected
    assert f.eligibility_intervals(data, policy, B, first, last, shifts=reversed(data['shifts'])) == expected


def test_only_capabilities_required_for_every_seat_limit_intervals():
    data = _world(mode='skill')
    first, last = f.rota_dates(data)
    policy = data['policies'][0]
    for shift in data['shifts']:
        requirement = shift['type_snapshot']['definition']['requirements'][0]
        requirement.update(maximum=2, minimum=2, target=2, distinct_capability_seats=True)
        requirement['capabilities'].append({'capability_id': _uid(55), 'minimum': 1})
    assert f.eligibility_intervals(data, policy, B, first, last) == [(date(2026, 10, 15), last)]
    for shift in data['shifts']:
        shift['type_snapshot']['definition']['requirements'][0]['maximum'] = None
    assert f.eligibility_intervals(data, policy, B, first, last) == [(first, last)]


def test_dated_restriction_splits_eligibility_at_its_own_boundaries():
    data = _world(mode='restriction', b_start='2026-11-01')
    data['policies'][1].update(starts_on='2026-10-05', ends_on='2026-10-16')
    first, last = f.rota_dates(data)
    assert f.eligibility_intervals(data, data['policies'][0], B, first, last) == [
        (first, date(2026, 10, 5)), (date(2026, 10, 16), last)]


@pytest.mark.parametrize('scope_start,blocked', [('10:00', False), ('09:00', False), ('08:30', True)])
def test_restriction_needs_a_shared_clock_window_on_the_representative_weekday(scope_start, blocked):
    # Friday's duty is after B's promotion. Its clock applies even to a short earlier span without a Friday.
    data = _world(mode='restriction', days=(16,))
    restriction = data['policies'][1]['definition']
    restriction['scope'].update(weekdays=[4], start_time=scope_start, end_time='11:00')
    restriction['rule'].update(weekdays=[4], start_time='08:00', end_time='09:00')
    first, last = f.rota_dates(data)
    for start in (first, date(2026, 10, 13)):
        expected = [(date(2026, 10, 15) if blocked else start, last)]
        assert f.eligibility_intervals(data, data['policies'][0], B, start, last) == expected


@pytest.mark.parametrize('exception', ['fixed_snapshot', 'participant'])
def test_series_placement_exceptions_survive_profile_deduplication_in_either_order(exception):
    data = _world(days=(16, 19))
    first, last = f.rota_dates(data)
    fixed, allowed = data['shifts']
    for shift in data['shifts']:
        shift['series_id'] = _uid(87)
        shift['series_snapshot'] = {'definition': {'usual_assignees_fixed': True, 'default_person_ids': [A]}}
    if exception == 'fixed_snapshot':
        allowed['series_snapshot']['definition']['default_person_ids'] = [B]
    else:
        allowed['participants'] = [{'person_id': B, 'start': allowed['start'], 'end': allowed['end']}]
    policy = data['policies'][0]
    assert f.eligibility_intervals(data, policy, B, first, last, shifts=[fixed]) == []
    for pair in ([fixed, allowed], [allowed, fixed]):
        assert f.eligibility_intervals(data, policy, B, first, last, shifts=pair) == [(date(2026, 10, 15), last)]


@pytest.mark.parametrize('mode,metric', [('lead', 'lead_turns'), ('restriction', 'duties')])
def test_static_duty_respects_dated_lead_authority_and_standing_restrictions(mode, metric):
    data = _world(mode=mode, rule_overrides={'metric': metric, 'assignment_type_ids': [TYPE]})
    policy = data['policies'][0]
    first, last = f.rota_dates(data)
    assert f.eligibility_intervals(data, policy, A, first, last, shifts=()) == [(first, last)]
    assert f.eligibility_intervals(data, policy, B, first, last, shifts=()) == [(date(2026, 10, 15), last)]


@pytest.mark.parametrize('clock_on', ['scope', 'rule'])
def test_static_duty_does_not_assume_a_clock_for_a_partial_restriction(clock_on):
    data = _world(mode='restriction', rule_overrides={'assignment_type_ids': [TYPE]})
    data['policies'][1]['definition'][clock_on].update(start_time='08:00', end_time='09:00')
    first, last = f.rota_dates(data)
    assert f.eligibility_intervals(data, data['policies'][0], B, first, last, shifts=()) == [(first, last)]


def test_static_service_scope_applies_only_its_own_standing_restrictions():
    data = _world(mode='restriction', rule_overrides={'service_ids': [SVC]})
    policy = data['policies'][0]
    first, last = f.rota_dates(data)
    scope = data['policies'][1]['definition']['scope']
    scope['service_ids'] = [SVC_OTHER]
    assert f.eligibility_intervals(data, policy, B, first, last, shifts=()) == [(first, last)]
    scope['service_ids'] = [SVC]
    assert f.eligibility_intervals(data, policy, B, first, last, shifts=()) == [(date(2026, 10, 15), last)]


def test_static_lead_type_uses_standing_lead_policy_dates_when_no_type_lead_is_stored():
    data = _world(mode='restriction', rule_overrides={'metric': 'lead_turns', 'assignment_type_ids': [TYPE]})
    data['policies'][1].update(starts_on='2026-10-08', definition=PolicyDefinition.model_validate({
        'severity': 'mandatory', 'scope': {'category_ids': [CAT_SR], 'assignment_type_id': TYPE},
        'rule': {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 1},
    }, context={'historical': True}).model_dump(mode='json'))
    first, last = f.rota_dates(data)
    for person, day in ((A, 8), (B, 15)):
        assert f.eligibility_intervals(data, data['policies'][0], person, first, last, shifts=()) == [
            (date(2026, 10, day), last)]


def test_clock_intersection_uses_the_actual_spring_forward_duty():
    data = _world(mode='restriction', first='2026-03-01', last='2026-04-01', days=(29,), tz='Europe/London')
    data['shifts'][0].update(start='2026-03-29T00:30:00+00:00', end='2026-03-29T02:00:00+00:00')
    # The missing hour cannot restrict the duty, even if an ordinary Sunday also falls in this interval.
    restriction = data['policies'][1]['definition']
    restriction['rule'].update(weekdays=[6], start_time='00:30', end_time='02:30')
    restriction['scope'].update(weekdays=[6], start_time='01:00', end_time='02:00')
    first, last = f.rota_dates(data)
    assert f.eligibility_intervals(data, data['policies'][0], B, first, last) == [(first, last)]
    restriction['scope']['end_time'] = '02:15'
    assert f.eligibility_intervals(data, data['policies'][0], B, first, last) == []


@pytest.mark.parametrize('operational', [False, True])
def test_static_lead_qualification_needs_no_shift_times_for_segmented_staffing(operational):
    data = _world(mode='lead', rule_overrides={'metric': 'lead_turns', 'assignment_type_ids': [TYPE]})
    data['operational'] = operational
    data['workspace']['status'] = 'published' if operational else 'draft'
    rows = data['types'][TYPE]['definition']['requirements']
    rows[:] = [{**rows[0], 'to_minute': 60}, {**rows[0], 'from_minute': 60}]
    first, last = f.rota_dates(data)
    assert f.eligibility_intervals(data, data['policies'][0], B, first, last, shifts=()) == [
        (date(2026, 10, 15), last)]
