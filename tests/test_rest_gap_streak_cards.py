"""API and unit tests for adjacent rest-hour gaps and consecutive-duty streaks on phone agenda and swap cards."""
from datetime import timedelta

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import person_workload
from packages.domain.time import aware
from packages.domain.validation import check_contracts
from .governance_support import identity, transition
from .test_open_swaps import audience_ready
from .test_staff_swaps import fixed_clock, freeze_clock  # noqa: F401 (autouse clock)


def _add_min_rest_rule(h, hours=11):
    policy = h.command('coordinator', 'policy.create', {
        'name': f'Minimum rest {hours}h',
        'owner': 'Rota coordinator',
        'source': 'Department rest standard',
        'starts_on': '2026-10-01',
        'definition': {'rule': {'kind': 'min_rest', 'hours': hours}},
    })['record']
    h.command('approver', 'policy.activate', {'reason': 'Activate rest rule'}, policy['id'], policy['revision'])
    return policy


def _publish_duties(h, specs, start='2026-10-01', end='2026-10-20'):
    w = h.workspace('Turnaround rota', start=start, end=end)
    for start_iso, end_iso, people in specs:
        w = h.shift(w, start_iso, end_iso, people=people)['workspace']
    pub = h.publish(w)
    snap = h.get('coordinator', '/api/publications/' + pub['publication_id'])['snapshot']
    by_key = {}
    for shift in snap['shifts']:
        for p in shift['participants']:
            by_key[(p['person_id'], shift['start'])] = p['id']
    return pub['publication_id'], by_key


def test_duty_turnarounds_normal_tight_streak_overnight_and_non_mutating():
    duties = [
        {'id': 'd1', 'start': '2026-10-05T08:00:00+02:00', 'end': '2026-10-05T16:00:00+02:00'},
        {'id': 'd2', 'start': '2026-10-06T08:00:00+02:00', 'end': '2026-10-06T20:00:00+02:00'},
        {'id': 'd3', 'start': '2026-10-07T07:30:00+02:00', 'end': '2026-10-07T15:30:00+02:00'},
        {'id': 'd4', 'start': '2026-10-09T20:00:00+02:00', 'end': '2026-10-10T08:00:00+02:00'},
    ]
    snapshot = [dict(row) for row in duties]
    result = person_workload.duty_turnarounds(duties, 'Europe/Berlin', tight_threshold_hours=13.0)
    assert duties == snapshot

    # d1 -> d2 is 16 h (normal); d1..d3 is a 3-day consecutive streak.
    assert result['d1'] == {
        'rest_before_hours': None,
        'rest_after_hours': 16.0,
        'consecutive_duty_days': 3,
        'tight_turnaround': False,
    }
    # d2 -> d3 is 11.5 h (tight-but-legal under 11h min rest / 13h tight threshold).
    assert result['d2'] == {
        'rest_before_hours': 16.0,
        'rest_after_hours': 11.5,
        'consecutive_duty_days': 3,
        'tight_turnaround': True,
    }
    # d3 -> d4 is 52.5 h (normal after, tight 11.5 h before).
    assert result['d3'] == {
        'rest_before_hours': 11.5,
        'rest_after_hours': 52.5,
        'consecutive_duty_days': 3,
        'tight_turnaround': True,
    }
    # d4 is overnight across Oct 9 and Oct 10 (2 touched local days).
    assert result['d4'] == {
        'rest_before_hours': 52.5,
        'rest_after_hours': None,
        'consecutive_duty_days': 2,
        'tight_turnaround': False,
    }

    # Bridging candidate duty on Oct 8 connects Oct 5-7 (3 days) and Oct 9-10 (2 days) into a 6-day streak.
    bridged = person_workload.turnaround_for_candidate(
        duties,
        'Europe/Berlin',
        '2026-10-08T08:00:00+02:00',
        '2026-10-08T16:00:00+02:00',
        tight_threshold_hours=13.0,
    )
    assert bridged == {
        'rest_before_hours': 16.5,
        'rest_after_hours': 28.0,
        'consecutive_duty_days': 6,
        'tight_turnaround': False,
    }
    assert duties == snapshot


def test_calendar_api_surfaces_own_rest_gap_and_streak_across_window_boundary_without_colleague_leak(h):
    _add_min_rest_rule(h, hours=11)
    staff_one, staff_two = h.seed['people'][0], h.seed['people'][1]
    identity(h, 'staff_two', ['staff'], staff_two)
    _publish_duties(h, [
        # Preceding day BEFORE the calendar read window starts (Oct 5) so lookback is verified.
        ('2026-10-05T08:00:00+02:00', '2026-10-05T20:00:00+02:00', [staff_one]),
        # Tight-but-legal 11.5 h turnaround on Oct 6, followed by 16.5 h gap to Oct 7 (3-day streak).
        ('2026-10-06T07:30:00+02:00', '2026-10-06T15:30:00+02:00', [staff_one]),
        ('2026-10-07T08:00:00+02:00', '2026-10-07T16:00:00+02:00', [staff_one]),
        # Isolated duty for staff_two with a long normal gap.
        ('2026-10-06T09:00:00+02:00', '2026-10-06T17:00:00+02:00', [staff_two]),
        ('2026-10-09T09:00:00+02:00', '2026-10-09T17:00:00+02:00', [staff_two]),
    ])

    cal = h.get('staff', '/api/calendar?start=2026-10-06&end=2026-10-10&person_id=' + staff_one)
    duties = [e for e in cal['events'] if e['kind'] == 'duty']
    assert len(duties) == 2
    assert duties[0]['turnaround'] == {
        'rest_before_hours': 11.5,
        'rest_after_hours': 16.5,
        'consecutive_duty_days': 3,
        'tight_turnaround': True,
    }
    assert duties[1]['turnaround'] == {
        'rest_before_hours': 16.5,
        'rest_after_hours': None,
        'consecutive_duty_days': 3,
        'tight_turnaround': False,
    }

    # Team calendar view must never expose turnaround on colleagues' duties.
    team_cal = h.get('coordinator', '/api/calendar?start=2026-10-06&end=2026-10-10')
    team_duties = [e for e in team_cal['events'] if e['kind'] == 'duty']
    assert len(team_duties) >= 4
    assert all(e.get('turnaround') is None for e in team_duties)


def test_swap_cards_surface_viewer_only_rest_gap_and_streak_for_direct_and_open_offers(h):
    _add_min_rest_rule(h, hours=11)
    staff_one, staff_two, staff_three = h.seed['people'][0], h.seed['people'][1], h.seed['people'][2]
    identity(h, 'staff_two', ['staff'], staff_two)
    identity(h, 'staff_three', ['staff'], staff_three)

    pub_id, by_key = _publish_duties(h, [
        # Staff 01 offers Tue Oct 6 07:30-15:30 and also works Sat Oct 10 08:00-16:00.
        ('2026-10-06T07:30:00+02:00', '2026-10-06T15:30:00+02:00', [staff_one]),
        ('2026-10-10T08:00:00+02:00', '2026-10-10T16:00:00+02:00', [staff_one]),
        # Staff 02 works Mon Oct 5 08:00-20:00 and Wed Oct 7 08:00-16:00 -> taking Tue creates 11.5 h tight gap + 3-day streak!
        ('2026-10-05T08:00:00+02:00', '2026-10-05T20:00:00+02:00', [staff_two]),
        ('2026-10-07T08:00:00+02:00', '2026-10-07T16:00:00+02:00', [staff_two]),
        # Staff 02 also has a return duty Fri Oct 9 08:00-16:00 (24 h before Staff 01's Oct 10 duty).
        ('2026-10-09T08:00:00+02:00', '2026-10-09T16:00:00+02:00', [staff_two]),
        # Staff 03 works only Thu Oct 8 08:00-16:00 -> taking Tue gives 40.5 h normal gap + 1-day streak!
        ('2026-10-08T08:00:00+02:00', '2026-10-08T16:00:00+02:00', [staff_three]),
    ])

    offered_id = by_key[(staff_one, aware('2026-10-06T07:30:00+02:00').isoformat())]
    return_id = by_key[(staff_two, aware('2026-10-09T08:00:00+02:00').isoformat())]

    # Open give-away offer: both Staff 02 and Staff 03 see ONLY their own resulting turnaround.
    open_row = h.command('staff', 'swap.offer', {
        'kind': 'give',
        'publication_id': pub_id,
        'assignment_id': offered_id,
        'expires_at': (m.now() + timedelta(days=1)).isoformat(),
        'reason': 'Open cover offer',
    })['swap']
    audience_ready(h)

    s2_list = {i['id']: i for i in h.get('staff_two', '/api/requests/all?type=swap')['items']}
    s2_detail = h.get('staff_two', '/api/requests/all?id=' + open_row['id'])['item']
    s2_swap = h.get('staff_two', '/api/swaps/' + open_row['id'])['swap']
    expected_s2 = {
        'rest_before_hours': 11.5,
        'rest_after_hours': 16.5,
        'consecutive_duty_days': 3,
        'tight_turnaround': True,
    }
    assert s2_list[open_row['id']]['viewer_turnaround'] == expected_s2
    assert s2_detail['viewer_turnaround'] == expected_s2
    assert s2_swap['viewer_turnaround'] == expected_s2

    s3_list = {i['id']: i for i in h.get('staff_three', '/api/requests/all?type=swap')['items']}
    expected_s3 = {
        'rest_before_hours': None,
        'rest_after_hours': 40.5,
        'consecutive_duty_days': 1,
        'tight_turnaround': False,
    }
    assert s3_list[open_row['id']]['viewer_turnaround'] == expected_s3

    # Privacy checks: proposer (unanswered offer) and coordinator/approver never receive colleague turnaround.
    proposer_list = {i['id']: i for i in h.get('staff', '/api/requests/all?type=swap')['items']}
    assert proposer_list[open_row['id']].get('viewer_turnaround') is None
    for reviewer in ('coordinator', 'approver'):
        rev_list = {i['id']: i for i in h.get(reviewer, '/api/requests/all?type=swap')['items']}
        assert rev_list[open_row['id']].get('viewer_turnaround') is None
        assert h.get(reviewer, '/api/swaps/' + open_row['id'])['swap'].get('viewer_turnaround') is None

    # Withdraw open offer and test direct exchange + counteroffer turnaround for both parties (each sees only their own).
    transition(h, open_row, 'withdraw', 'staff', {'reason': 'Switch to direct exchange'})
    direct = h.command('staff', 'swap.offer', {
        'kind': 'exchange',
        'publication_id': pub_id,
        'assignment_id': offered_id,
        'recipient_person_id': staff_two,
        'expires_at': (m.now() + timedelta(days=1)).isoformat(),
        'reason': 'Direct exchange offer',
    })['swap']

    # Swap options for Staff 02 include exact turnaround per candidate return duty (excluding the given-away duty).
    opts = h.get('staff_two', '/api/swaps/options?swap_id=' + direct['id'])
    opt_by_id = {a['assignment_id']: a for a in opts['assignments']}
    assert opt_by_id[return_id]['viewer_turnaround'] == expected_s2
    # Giving up Wed Oct 7 duty removes the 16.5 h gap after Tue and leaves 56.5 h gap to Fri Oct 9 + 2-day streak (Mon-Tue).
    wed_id = by_key[(staff_two, aware('2026-10-07T08:00:00+02:00').isoformat())]
    assert opt_by_id[wed_id]['viewer_turnaround'] == {
        'rest_before_hours': 11.5,
        'rest_after_hours': 64.5,
        'consecutive_duty_days': 2,
        'tight_turnaround': True,
    }

    # Staff 02 counteroffers Fri Oct 9; Staff 01 now sees THEIR OWN turnaround for taking Fri Oct 9 (giving up Tue Oct 6).
    countered = transition(h, direct, 'counteroffer', 'staff_two', {
        'assignment_id': return_id,
        'reason': 'Offer Friday in return',
    })['swap']
    s1_after = {i['id']: i for i in h.get('staff', '/api/requests/all?type=swap')['items']}
    assert s1_after[countered['id']]['viewer_turnaround'] == {
        'rest_before_hours': None,
        'rest_after_hours': 16.0,
        'consecutive_duty_days': 2,
        'tight_turnaround': False,
    }
    # Coordinator still sees no viewer_turnaround.
    coord_after = {i['id']: i for i in h.get('coordinator', '/api/requests/all?type=swap')['items']}
    assert coord_after[countered['id']].get('viewer_turnaround') is None


def test_turnaround_respects_department_and_organisation_isolation(h):
    """Duties in another department/organisation never bleed into a viewer's turnaround calculation."""
    staff_one = h.seed['people'][0]
    pub_id, _ = _publish_duties(h, [
        ('2026-10-06T08:00:00+02:00', '2026-10-06T16:00:00+02:00', [staff_one]),
    ])
    # Insert a published duty for the same person in a second organisation/department.
    with transaction(h.app.state.engine, write=True) as db:
        other_org = m.Organisation(name='Other Synthetic Org', timezone='Europe/Berlin', week_start=0)
        db.add(other_org)
        db.flush()
        other_dept = m.Department(organisation_id=other_org.id, name='Other Synthetic Dept')
        db.add(other_dept)
        db.flush()
        other_ws = m.Workspace(
            department_id=other_dept.id,
            name='Other Org Rota',
            starts_on=aware('2026-10-01T00:00:00+02:00').date(),
            ends_on=aware('2026-10-20T00:00:00+02:00').date(),
            status='draft',
            created_by=h.seed['identities']['coordinator'],
            last_edited_by=h.seed['identities']['coordinator'],
        )
        db.add(other_ws)
        db.flush()
        other_shift = m.Shift(
            workspace_id=other_ws.id,
            assignment_type_id=h.seed['type'],
            type_revision=1,
            type_snapshot={'name': 'Other duty'},
            location_id=h.seed['locations'][0],
            start=aware('2026-10-05T08:00:00+02:00'),
            end=aware('2026-10-05T20:00:00+02:00'),
        )
        db.add(other_shift)
        db.flush()
        db.add(m.Assignment(
            shift_id=other_shift.id,
            person_id=staff_one,
            start=aware('2026-10-05T08:00:00+02:00'),
            end=aware('2026-10-05T20:00:00+02:00'),
        ))
        db.flush()
        other_ws.status = 'published'
        db.add(m.Publication(
            workspace_id=other_ws.id,
            department_id=other_dept.id,
            sequence=1,
            starts_on=other_ws.starts_on,
            ends_on=other_ws.ends_on,
            current=True,
            published_by=h.seed['identities']['coordinator'],
            snapshot={'shifts': [], 'people': {}, 'services': {}, 'locations': {}},
            fingerprint='other-org-fp',
            validation={'contracts': check_contracts()},
        ))
        assert pub_id

    cal = h.get('staff', '/api/calendar?start=2026-10-06&end=2026-10-08&person_id=' + staff_one)
    duties = [e for e in cal['events'] if e['kind'] == 'duty']
    assert len(duties) == 1
    assert duties[0]['turnaround'] == {
        'rest_before_hours': None,
        'rest_after_hours': None,
        'consecutive_duty_days': 1,
        'tight_turnaround': False,
    }


def test_the_schedule_reads_name_the_same_tight_rest_as_the_calendar(h):
    """A 12.5 h gap is tight only once the department asks for 11 h: the schedule window and a publication say so too."""
    own = h.seed['people'][0]
    publication_id, _ = _publish_duties(h, [
        ('2026-10-05T08:00:00+02:00', '2026-10-05T19:30:00+02:00', [own]),
        ('2026-10-06T08:00:00+02:00', '2026-10-06T16:00:00+02:00', [own])])
    window, publication = '/api/schedule/sessions?start=2026-10-04&end=2026-10-11', f'/api/publications/{publication_id}'

    def tight():
        cal = h.get('staff', '/api/calendar?start=2026-10-04&end=2026-10-11&person_id=' + own)
        assert all(e['turnaround']['rest_before_hours'] in (None, 12.5) for e in cal['events'] if e['kind'] == 'duty')
        return ([e['turnaround']['tight_turnaround'] for e in cal['events'] if e['kind'] == 'duty'],
                [h.get('staff', path).get('tight_turnaround_hours') for path in (window, publication)])

    client = h.client('staff')
    assert tight() == ([False, False], [12, 12])
    tags = {path: client.get(path).headers['etag'] for path in (window, publication)}
    assert {client.get(path, headers={'If-None-Match': tag}).status_code for path, tag in tags.items()} == {304}
    _add_min_rest_rule(h, hours=11)
    assert {client.get(path, headers={'If-None-Match': tag}).status_code for path, tag in tags.items()} == {200}
    assert tight() == ([True, True], [13, 13])
