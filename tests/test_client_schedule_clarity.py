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


def lanes(client_modules, items, span=1000, room=''):
    return day_axis(client_modules, f'm.dayLanes({items},{span}{room and "," + str(room)})')


def test_a_short_session_gets_room_for_its_caption_and_never_meets_the_next(client_modules):
    # A tenth of the axis long, it still takes a fifth of it; the next one starts inside that room, so in another lane.
    assert lanes(client_modules, [[100, 200], [250, 700]]) == [{'lane': 0, 'from': 100, 'to': 1000}, {'lane': 1, 'from': 250, 'to': 1000}]
    # Clear of it, they share a lane, and the first one's caption may run up to the second.
    assert lanes(client_modules, [[100, 200], [400, 700]]) == [{'lane': 0, 'from': 100, 'to': 400}, {'lane': 0, 'from': 400, 'to': 1000}]


def test_a_session_late_on_the_axis_takes_its_room_before_it(client_modules):
    assert lanes(client_modules, [[950, 1000]]) == [{'lane': 0, 'from': 800, 'to': 1000}]
    assert lanes(client_modules, [[700, 850], [950, 1000]]) == [{'lane': 0, 'from': 700, 'to': 1000}, {'lane': 1, 'from': 800, 'to': 1000}]


def test_on_paper_sessions_only_keep_clear_of_each_other(client_modules):
    assert lanes(client_modules, [[100, 200], [200, 300]], room='0') == [{'lane': 0, 'from': 100, 'to': 200}, {'lane': 0, 'from': 200, 'to': 1000}]


@pytest.mark.parametrize('anchor,start', [
    ('2026-12-22', '2026-12-01'), ('2027-11-30', '2026-12-01'), ('2027-01-04', '2026-12-01'),  # this month and the eleven after it
    ('2027-12-01', '2027-12-01'), ('2026-11-30', '2025-12-01'), ('2026-10-04', '2025-12-01'),  # the twelve after, the twelve before
])
def test_a_year_is_twelve_months_from_this_one(client_modules, anchor, start):
    assert day_axis(client_modules, f"m.yearStart('{anchor}','2026-12-22')") == start


def test_a_session_nobody_is_on_has_one_marker_for_all_its_issues(client_modules):
    from tests.test_client_draft_move import run_node
    got = run_node(client_modules, r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
const pw=await import(PLANNER_WEEK);
const grid={me:{organisation:{timezone:'UTC',week_start:6},person_id:null},catalogues:{people:[{id:'p1',display_name:'Person A'}],
  locations:[{id:'l1',name:'Unit 1'}],services:[{id:'sv1',name:'Clinic'}],assignment_types:[],memberships:[],categories:[]}};
const shift=(id,day,participants)=>({id,workspace_id:'w1',assignment_type_id:'t1',location_id:'l1',service_ids:['sv1'],start:`${day}T08:00:00Z`,end:`${day}T12:00:00Z`,
  locked:false,cancelled:false,closed:false,attributes:{},type_snapshot:{name:'Clinic duty',definition:{fields:[],requirements:[{minimum:2}]}},participants});
const shifts=[shift('empty','2026-10-05',[]),shift('some','2026-10-06',[{id:'a1',person_id:'p1'}])];
const found=id=>['COVERAGE_GAP','LEAD_GAP'].map(code=>({code,severity:'error',shift_id:id,message:code+' words',start:shifts[0].start,end:shifts[0].end}));
const cover=(shift_id,n)=>({shift_id,required:2,scheduled:n,available_eligible:n,places_needed:2,places_filled:n,places_open:2-n,status:'gap'});
const data={workspace:{id:'w1',revision:2,status:'draft',starts_on:'2026-10-04',ends_on:'2026-10-11',validation_current:true,
  validation:{findings:[...found('empty'),...found('some')],coverage:[cover('empty',0),cover('some',1)]}},shifts,wishes:[]};
const root=pw.weekGrid(grid,data,shifts,{days:['2026-10-05','2026-10-06'],page:0,has_previous:false,has_next:false,unit:'week'},()=>{},
  {name:p=>p?.display_name||'',code:()=>'PA',details:()=>{},dnd:n=>n,proposal:null,editable:true,fresh:true,selected:new Set(),onSelect:()=>{},refresh:async()=>{},tallies:true,live:()=>data,exchange:()=>{},move:()=>{}});
body.append(root);
const cells=root.querySelectorAll('div').filter(n=>n.classList.contains('wk-cell'));
const marks=id=>cells.filter(c=>c.dataset.session===id).flatMap(c=>c.querySelectorAll('button').filter(b=>b.classList.contains('iss-mark')).map(b=>b.getAttribute('aria-label')));
console.log(JSON.stringify({empty:marks('empty'),some:marks('some'),failures}));process.exit(0);""")
    assert got['failures'] == [], got
    assert len(got['empty']) == 1 and 'Fewer people than the minimum' in got['empty'][0] and 'LEAD_GAP words' in got['empty'][0], got
    assert len(got['some']) == 2, got  # someone is on it: the open place's marker, and the cell's own
