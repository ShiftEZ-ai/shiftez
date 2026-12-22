"""What the Schedule says at a glance (fast): a Coverage cell leads with its gap and is quiet when covered, and the Day
axis places the Now line and gives a short bar's words the free time after it."""
import json

import pytest

from .test_client_autoschedule_live import node

COVERED, UNKNOWN = 'Covered', 'Unknown'
HEADCOUNT, ROLE, ADVISORY = 'Mandatory headcount gap', 'Mandatory qualification gap', 'Advisory gap'


def cell(client_modules, *, labels, slots, gaps=0, checked=True):
    payload = json.dumps({'labels': labels, 'slots': slots, 'gaps': gaps, 'checked': checked})
    return node(client_modules, 'planner_logic.js',
                f"const x={payload};console.log(JSON.stringify(m.coverageCell(m.staffingTally(x.slots),x.labels,x.gaps,x.checked)));")


def slot(required, available, **more):
    return {'required': required, 'available': available, **more}


@pytest.mark.parametrize('case,expected', [
    # Quiet: nothing beyond the count. Only a current check that proves it says covered.
    (dict(labels=[COVERED], slots=[slot(2, 2)]), ('covered', '', '')),
    (dict(labels=[UNKNOWN], slots=[slot(2, 2)]), ('unchecked', '', '')),
    (dict(labels=[COVERED, UNKNOWN], slots=[slot(2, 2), slot(2, 2)]), ('unchecked', '', '')),
    (dict(labels=[UNKNOWN], slots=[], checked=False), ('unchecked', '', '')),
    # A gap leads with its words, and never loses a second one.
    (dict(labels=[HEADCOUNT], slots=[slot(2, 1)], gaps=1), ('short', '1 open', '')),
    (dict(labels=[HEADCOUNT, ROLE, ADVISORY], slots=[slot(3, 1)], gaps=1), ('short', '2 open', 'Role gap · Advisory gap')),
    (dict(labels=[ROLE], slots=[slot(2, 2)], gaps=1), ('role', 'Role gap', '')),
    (dict(labels=[ADVISORY], slots=[slot(2, 2)]), ('advisory', 'Advisory gap', '')),
    # An out-of-date check still shows the places it can count as open; before any check, the short sessions.
    (dict(labels=[UNKNOWN], slots=[slot(2, 0)], gaps=1), ('short', '2 open', '')),
    (dict(labels=[UNKNOWN], slots=[], gaps=1, checked=False), ('short', '1 open', '')),
    # Overfilled is said; an empty session beside an overfilled one still leads with its open places.
    (dict(labels=[COVERED], slots=[slot(2, 7)]), ('over', 'Overfilled', '')),
    (dict(labels=[ADVISORY], slots=[slot(2, 7)]), ('advisory', 'Advisory gap', 'Overfilled')),
    (dict(labels=[COVERED, HEADCOUNT], slots=[slot(2, 7), slot(2, 0)], gaps=1), ('short', '2 open', '')),
])
def test_a_coverage_cell_leads_with_its_gap_and_is_quiet_when_covered(client_modules, case, expected):
    out = cell(client_modules, **case)
    assert (out['kind'], out['lead'], out['note']) == expected


def day_axis(client_modules, expression):
    return node(client_modules, 'schedule.js', f"console.log(JSON.stringify({expression}));")


@pytest.mark.parametrize('local,expected', [
    ('2026-10-04T12:00', 50.0),            # 06:00–18:00 axis
    ('2026-10-04T06:00', 0.0),
    ('2026-10-04T18:00', 100.0),
    ('2026-10-04T05:59', None),            # before the axis
    ('2026-10-04T18:01', None),            # after it
    ('2026-10-03T12:00', None),            # another day
    ('2026-10-05T12:00', None),            # the next day, past this axis
])
def test_now_is_placed_only_where_the_axis_shows_it(client_modules, local, expected):
    assert day_axis(client_modules, f"m.nowOnAxis('{local}','2026-10-04',360,720)") == expected


def test_now_follows_a_night_duty_into_the_next_morning(client_modules):
    # Axis 18:00 → 06:00 next day: 03:00 is three quarters along, and two days later is not on it.
    assert day_axis(client_modules, "m.nowOnAxis('2026-10-05T03:00','2026-10-04',1080,720)") == 75
    assert day_axis(client_modules, "m.nowOnAxis('2026-10-06T03:00','2026-10-04',1080,720)") is None


def test_a_short_bars_words_take_only_the_free_time_before_the_next_bar(client_modules):
    assert day_axis(client_modules, 'm.roomAfter(60,120,250)') == 3        # an hour's bar, 130 min free, 10 min of air
    assert day_axis(client_modules, 'm.roomAfter(60,120,140)') == 1        # 20 min is no useful room
    assert day_axis(client_modules, 'm.roomAfter(60,120,120)') == 1        # the next bar starts at once
