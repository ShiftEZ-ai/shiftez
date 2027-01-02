"""The Schedule's other layouts (apps/web/src/schedule_month.ts, _year.ts, _hours.ts, _coverage.ts, _compare.ts): what
stays on a day card, what a day of the year says, where hours fall, what a coverage cell adds up to, and what differs
between two drafts."""
import json

import pytest

from .test_client_autoschedule_live import CLICKS, FAKE_DOM, node
from .test_client_impact_and_drag import run_with_listeners
from .test_client_schedule_facts import gap, session, workspace


def test_a_full_day_keeps_its_trouble_and_says_how_much_is_left_out(client_modules):
    kept = run_with_listeners(client_modules, 'schedule_month.js',
                              "(()=>{const k=m.keepLines(input,4,l=>l.startsWith('!'));return [k.shown,k.hidden];})()",
                              ['a', 'b', 'c', '!d', 'e', '!f'])
    assert kept == [['a', '!d', '!f'], ['b', 'c', 'e']]
    assert run_with_listeners(client_modules, 'schedule_month.js',
                              "m.keepLines(input,4,()=>false).hidden", ['a', 'b', 'c', 'd']) == []


def test_a_month_starts_on_the_chosen_weekday_and_steps_over_hidden_ones(client_modules):
    # 1 March 2027 is a Monday; a week that starts on Sunday (6) leaves one blank before it.
    week = [f'2027-03-{d:02}' for d in range(1, 8)]
    got = run_with_listeners(client_modules, 'schedule_month.js', 'm.monthCells(input,6)', week)
    assert got['heads'][0] == '2027-03-07' and got['cells'][:2] == [None, '2027-03-01'] and len(got['cells']) == 14
    working = run_with_listeners(client_modules, 'schedule_month.js', 'm.monthCells(input,0)', week[:5])
    assert working['cells'] == week[:5]


def test_own_published_duty_notice_words_are_shared_by_week_month_and_day(client_modules):
    # Week, Month and Day all call the same client helper, so an approved leave and a weekly conflict cannot drift.
    got = run_with_listeners(client_modules, 'planner_week.js',
                             "input.map(x=>m.ownDutyNotice(x.s,'p1',true))",
                             [{'s': {'participants': [{'person_id': 'p1'}], 'double_booking_conflicts': [
                                 {'code': 'UNAVAILABLE', 'person_id': 'p1'}], 'approvedLeaveFor': 'p1'}},
                              {'s': {'participants': [{'person_id': 'p1'}], 'double_booking_conflicts': [
                                 {'code': 'UNAVAILABLE', 'person_id': 'p1'}]}},
                              {'s': {'participants': [{'person_id': 'p2'}], 'double_booking_conflicts': [
                                 {'code': 'UNAVAILABLE', 'person_id': 'p2'}]}}])
    assert got == ['Leave approved', 'Your duty overlaps unavailability', '']


def test_schedule_layouts_keep_own_notice_private_and_planner_counts(client_modules):
    # Exercise the Month and matrix renderers, including the person-row privacy guard and planner count.
    data = {
        'workspace': {'id': 'rota', 'status': 'published', 'validation': {'findings': [], 'coverage': [
            {'shift_id': 'own', 'status': 'covered', 'required': 1, 'places_needed': 1,
             'places_filled': 1, 'places_open': 0, 'scheduled': 1, 'available_eligible': 1},
        ]}},
        'shifts': [
            session('own', ['p1', 'p2'], approvedLeaveFor='p1', double_booking_conflicts=[{'code': 'UNAVAILABLE', 'person_id': 'p1'}]),
            session('peer', ['p2'], double_booking_conflicts=[{'code': 'UNAVAILABLE', 'person_id': 'p2'}]),
        ],
    }
    payload = json.dumps(data)
    body = FAKE_DOM + CLICKS + f"""
      Object.defineProperty(N.prototype,'childNodes',{{get(){{return [...this.kids];}},configurable:true}});document.createTextNode=t=>{{const n=new N('#text');n._t=String(t);return n;}};  // as a page has them: a control is named by what is written on it (dom.ts nameByShown)
      N.prototype.style={{setProperty(){{}},removeProperty(){{}}}};document.createElementNS=(_,t)=>new N(t);globalThis.requestAnimationFrame=f=>f();globalThis.MutationObserver=class{{observe(){{}}}};
      const matrix=await import({json.dumps((client_modules/'schedule_matrix.js').as_uri())});
      const input={payload}, people=[{{id:'p1',person_id:'p1'}},{{id:'p2',person_id:'p2'}}];
      const legend={{mark:n=>n,tag:()=>null}};
      const base={{ctx:{{me:{{person_id:'p1'}},catalogues:{{people}}}},data:input,sessions:input.shifts,days:['2027-03-01'],today:'2027-03-01',zone:'UTC',weekStart:0,legend,
        name:id=>id==='p1'?'P1':'P2',fullName:id=>id==='p1'?'Person one':'Person two',groups:ss=>[{{shown:{{key:'g',name:'Duties',hue:'teal',icon:()=>null}},sessions:[...ss]}}],groupLabel:'Duties',
        duty:()=>({{name:'Clinic',hue:'teal',icon:()=>null,key:'early'}}),tint:()=> 'teal',open(){{}},go(){{}},heads:{{count:true,trouble:true,away:true,wish:true}},density:'cosy',shadeWeekends:false,shows:()=>true}};
      const monthHost=document.createElement('div');m.monthLayout(monthHost,base,{{show:'names',cells:'names'}});
      const monthLabels=monthHost.querySelectorAll('.wl-line').map(x=>x.getAttribute('aria-label'));
      const dims={{keys:(dim,s,p)=>dim==='person'?[String(p?.person_id||'')]:[],groups:(list)=>people.map(p=>({{key:p.person_id,name:p.person_id,icon:null,hue:'slate',sessions:list.filter(s=>s.participants.some(x=>x.person_id===p.person_id))}})).filter(g=>g.sessions.length),icon:()=>null,hue:()=> 'slate',openOf:()=>0}};
      const matrixHost=document.createElement('div');matrix.matrixLayout(matrixHost,{{...base,ctx:{{...base.ctx,me:{{person_id:'p1'}}}}}},{{view:{{rows:'person',then:'none',group:'none',columns:'day',cells:'names',teamRows:3,rowHead:{{icon:false,load:false}}}},dims,columns:[{{key:'2027-03-01',head:'Mon',label:'Mon',day:'2027-03-01'}}],columnsOf:()=>[],toggle(){{}}}});
      const matrixLabels=matrixHost.querySelectorAll('button').map(x=>x.getAttribute('aria-label'));
      const plannerHost=document.createElement('div');m.monthLayout(plannerHost,{{...base,hooks:{{editable:true,selected:new Set(),open:undefined}}}},{{show:'names',cells:'names'}});
      const plannerLabel=plannerHost.querySelector('.wl-line')?.getAttribute('aria-label')||'';
      console.log(JSON.stringify({{monthLabels,matrixLabels,plannerLabel}}));
    """
    got = node(client_modules, 'schedule_month.js', body)
    assert any('Leave approved' in x for x in got['monthLabels'])
    assert not any('unavailability' in x for x in got['matrixLabels'] if x and 'P2' in x)
    assert 'Leave approved' in got['plannerLabel'] and '1 of 1 places filled' in got['plannerLabel']


@pytest.mark.parametrize(('entry', 'show', 'unchecked', 'said'), [
    ({'errors': 5, 'sessions_to_fix': 2}, 'fix', False, ['bad', 2, '2 to fix']),
    ({'errors': 5}, 'fix', False, ['bad', 3, '3 to fix']),  # an older server counts findings, never more than sessions
    ({'errors': 1, 'sessions_to_fix': 0}, 'fix', False, ['bad', 0, '1 must fix']),  # of the day, on no session
    ({'errors': 0}, 'fix', False, ['ok', 0, 'nothing to fix']),
    ({'errors': 0}, 'fix', True, ['unchecked', 0, 'not checked yet']),
    # Its last check does not hold (a rule changed since): what that found stays, and nothing is green.
    ({'errors': 0}, 'fix', 'stale', ['unchecked', 0, 'nothing to fix, from the last check']),
    ({'errors': 1, 'sessions_to_fix': 1}, 'fix', 'stale', ['bad', 1, '1 to fix, from the last check']),
    ({'errors': 0, 'places_open': 1}, 'fix', 'stale', ['better', 0, '1 open place, from the last check']),
    ({'errors': 0, 'sessions_waiting': 1}, 'fix', 'stale', ['unchecked', 0, '1 being checked']),
    ({'errors': 0, 'places_needed': 4, 'places_filled': 4}, 'fill', 'stale', ['unchecked', 0, '4 of 4 places filled, from the last check']),
    ({'errors': 0}, 'fill', 'stale', ['unchecked', 0, '3 sessions, from the last check']),
    ({'errors': 0, 'places_needed': 4, 'places_filled': 3}, 'fill', False, ['short', 1, '3 of 4 places filled']),
    ({'errors': 0, 'places_needed': 4, 'places_filled': 4}, 'fill', False, ['ok', 0, '4 of 4 places filled']),
])
def test_a_day_of_the_year_answers_one_question(client_modules, entry, show, unchecked, said):
    got = run_with_listeners(client_modules, 'schedule_year.js',
                             '(()=>{const d=m.yearDay([input.entry],input.show,0,input.unchecked);return [d.tone,d.count,d.words];})()',
                             {'entry': {'source': 'r', 'sessions': 3, 'warnings': 0, **entry}, 'show': show, 'unchecked': unchecked})
    assert got == said


def test_only_a_checked_draft_whose_check_no_longer_holds_is_marked(client_modules):
    """A rule changed since the check: the draft on screen loses its green days in both looks of Year; what is published
    keeps its own, and a rota that was never checked still says so."""
    data = {'sources': [{'id': 'd', 'name': 'Draft', 'kind': 'draft', 'checked': True}, {'id': 'n', 'name': 'New', 'kind': 'draft', 'checked': False},
                        {'id': 'p', 'name': 'Out', 'kind': 'published', 'checked': True}]}
    said = """(()=>{const day=(id,holds)=>{const s=m.withStale(input,id,holds).sources.find(x=>x.id===id),e={source:id,sessions:1,errors:0,warnings:0};
        return [m.dayTone([e],new Map([[id,s]])),m.describeDayEntry(e,s)];};
        return [day('d',true),day('d',false),day('n',false),day('p',false)];})()"""
    assert run_with_listeners(client_modules, 'schedule.js', said, data) == [
        ['', 'Draft, draft, 1 session'], ['unchecked', 'Draft, draft, 1 session, from the last check'],
        ['unchecked', 'New, draft, 1 session, not checked yet'], ['issued', 'Out, published, 1 session']]


AWAY = {'errors': 0, 'sessions_to_fix': 0, 'places_needed': 3, 'places_filled': 3, 'people_on': 4,
        'away': {'people': 1, 'sessions': 2, 'to_fix': 2, 'places_filled': 2, 'people_on': 2}}


@pytest.mark.parametrize(('entry', 'show', 'said'), [
    # The numbers of a published day are those of the check it was published with: they never say that all is well.
    ({'errors': 0}, 'fix', ['published', 0, '']),
    ({'errors': 0, 'places_needed': 4, 'places_filled': 4}, 'fill', ['published', 0, '4 of 4 places filled when published']),
    ({'errors': 0}, 'fill', ['published', 0, '3 sessions']),
    ({'errors': 2, 'sessions_to_fix': 1}, 'fix', ['bad', 1, '1 to fix']),
    ({'errors': 0, 'places_needed': 4, 'places_filled': 3}, 'fill', ['short', 1, '3 of 4 places filled']),
    # Who is away since adds what is wrong, and never takes anything off.
    (AWAY, 'fix', ['bad', 2, '1 away, 2 to fix']),
    (AWAY, 'fill', ['short', 1, '1 away, 2 of 3 places filled']),
    ({**AWAY, 'sessions_to_fix': 1, 'away': {**AWAY['away'], 'to_fix': 0}}, 'fix', ['bad', 1, '1 away, 1 to fix']),
    # Somebody spare was on: every place is still filled, and still nobody says that it is fine.
    ({**AWAY, 'away': {**AWAY['away'], 'places_filled': 3}}, 'fill', ['published', 0, '1 away, 3 of 3 places filled']),
])
def test_a_published_day_says_what_is_wrong_and_never_that_all_is_well(client_modules, entry, show, said):
    got = run_with_listeners(client_modules, 'schedule_year.js',
                             '(()=>{const d=m.yearDay([input.entry],input.show,0,false,true);return [d.tone,d.count,d.words];})()',
                             {'entry': {'source': 'r', 'sessions': 3, 'warnings': 0, **entry}, 'show': show})
    assert got == said


def test_every_view_of_the_day_numbers_says_who_is_away(client_modules):
    """The day's words and tone (both looks), the day's panel, and what the page counts as needing attention."""
    entry = {'source': 'p', 'sessions': 3, 'warnings': 0, 'issue': None, **AWAY}
    data = {'sources': [{'id': 'p', 'kind': 'published', 'name': 'October rota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}],
            'days': {'2026-10-05': [entry]}}
    got = node(client_modules, 'schedule_year.js', FAKE_DOM + CLICKS + 'const input=' + json.dumps({'data': data, 'schedule': (client_modules / 'schedule.js').as_uri()}) + """;
      const s=await import(input.schedule);
      const e=input.data.days['2026-10-05'][0],source=input.data.sources[0],text=checks=>{const l=m.daySummary(input.data,'2026-10-05',{drafts:[],zone:'UTC',checks,open(){}});
        return l.map(n=>n.textContent).join(' | ');};
      console.log(JSON.stringify([s.describeDayEntry(e,source),s.dayTone([e],new Map([['p',source]])),s.openPlacesOf(e),
        text(true).includes('3 sessions · 1 away · 1 open place'),text(false).includes('away')]));""")
    assert got == ['October rota, published, 3 sessions, 1 away, 1 open place', 'err', 1, True, False]


def test_a_draft_day_never_adds_what_it_replaces(client_modules):
    data = {'sources': [{'id': 'p', 'kind': 'published', 'starts_on': '2027-03-01', 'ends_on': '2027-04-01'},
                        {'id': 'd', 'kind': 'draft', 'starts_on': '2027-03-08', 'ends_on': '2027-03-15'}]}
    said = "['2027-03-07','2027-03-08','2027-03-15'].map(d=>m.counted(input,d,[{source:'p'},{source:'d'}],'d').length)"
    assert run_with_listeners(client_modules, 'schedule_year.js', said, data) == [2, 1, 2]


def test_the_next_rota_starts_in_the_first_month_nobody_has_planned(client_modules):
    months = [f'2027-{n:02}' for n in range(1, 13)]
    assert run_with_listeners(client_modules, 'schedule_year.js',
                              "m.nextToPlan(input,x=>x==='2027-03'||x==='2027-04','2027-03-10')", months) == '2027-05'
    assert run_with_listeners(client_modules, 'schedule_year.js', "m.nextToPlan(input,()=>true,'2027-03-10')", months) == ''


def test_hours_fit_the_day_and_night_work_keeps_its_scale(client_modules):
    axis = '(()=>{const a=m.hourAxis(input);return [a.from,a.to,a.at(a.from),a.at(a.to)];})()'
    assert run_with_listeners(client_modules, 'schedule_hours.js', axis, [[540, 780]]) == [480, 840, 0, 100]
    # Mostly night work: an hour at night is as wide as an hour by day.
    wide = '(()=>{const a=m.hourAxis(input),w=t=>+(a.at(t+60)-a.at(t)).toFixed(3);return [w(600),w(1500)];})()'
    day, night = run_with_listeners(client_modules, 'schedule_hours.js', wide, [[480, 960], [1320, 1920], [0, 360]])
    assert day == night
    # The view's own hours are kept as they are.
    assert run_with_listeners(client_modules, 'schedule_hours.js', 'input.map(w=>{const a=m.hourAxis([[540,780]],w);return [a.from,a.to];})',
                              [{'start': '07:00', 'end': '10:00'}, {'start': '20:00', 'end': '08:00'}]) == [[420, 600], [1200, 1920]]
    # One night beside the day's work, or a long evening: the empty night is drawn shorter so the day keeps its room.
    for spans in ([[480, 960], [1020, 1560]], [[0, 360], [480, 960], [540, 780], [1200, 1800]]):
        day, night = run_with_listeners(client_modules, 'schedule_hours.js', wide, spans)
        assert night < day


def test_a_value_without_its_own_icon_is_told_apart_by_its_initials(client_modules):
    words = ['Heart failure', 'Room 12', 'Kidney', 'Early day clinic north', '']
    assert run_with_listeners(client_modules, 'schedule_layouts.js', 'input.map(m.shortMark)', words) == ['HF', 'R12', 'Ki', 'EDC', '']


def test_people_away_are_counted_once_a_day_and_only_when_leave_stops_duties(client_modules):
    leave = [{'person_id': 'a', 'start': '2027-03-08T00:00:00Z', 'end': '2027-03-10T00:00:00Z', 'counts_as_unavailable': True},
             {'person_id': 'a', 'start': '2027-03-09T08:00:00Z', 'end': '2027-03-09T12:00:00Z'},
             {'person_id': 'b', 'start': '2027-03-09T00:00:00Z', 'end': '2027-03-10T00:00:00Z'},
             {'person_id': 'c', 'start': '2027-03-09T00:00:00Z', 'end': '2027-03-10T00:00:00Z', 'counts_as_unavailable': False},
             {'person_id': 'd', 'start': '2027-03-09T00:00:00Z', 'end': '2027-03-10T00:00:00Z', 'retracted': True}]
    assert run_with_listeners(client_modules, 'schedule_layouts.js', "[...m.awayByDay(input,'UTC')]", leave) == [['2027-03-08', 1], ['2027-03-09', 2]]


def test_sessions_at_the_same_time_never_cover_each_other(client_modules):
    items = [{'from': 480, 'to': 720}, {'from': 540, 'to': 780}, {'from': 720, 'to': 900}]
    assert run_with_listeners(client_modules, 'schedule_hours.js', 'm.packLanes(input).map(l=>l.map(x=>x.from))', items) == [[480, 720], [540]]


def test_a_coverage_cell_never_hides_a_gap(client_modules):
    data = workspace([session('extra', ['p1', 'p2']), session('open'), session('lead', ['p3']), session('fine', ['p4']), session('rest', ['p5'])],
                     [{'code': 'LEAD_GAP', 'message': 'No lead', 'severity': 'error', 'shift_id': 'lead'},
                      {'code': 'REST_SHORT', 'message': 'Rest is 3 h short', 'severity': 'error', 'shift_id': 'rest', 'person_id': 'p5'}],
                     [gap('extra', 1, 1) | {'available_eligible': 2, 'scheduled': 2}, gap('open', 1, 0), gap('lead', 1, 1), gap('fine', 1, 1), gap('rest', 1, 1)])

    def cell(*which):
        got = run_with_listeners(client_modules, 'schedule_coverage.js',
                                 "(()=>{const s=input.data.shifts.filter(x=>input.which.includes(x.id)),c=m.coverSum({data:input.data,zone:'UTC'},s);return [c.tone,c.open,c.words.join(' · ')];})()",
                                 {'data': data, 'which': which})
        return got
    # One session's extra person does not fill the other's open place.
    assert cell('extra', 'open') == ['short', 1, '1 open']
    assert cell('lead') == ['bad', 0, 'Role gap']
    assert cell('fine') == ['ok', 0, '']
    assert cell('rest') == ['bad', 0, 'To fix']
    # More than one problem in a cell: all of them, in the order every layout names them.
    assert cell('lead', 'open') == ['bad', 1, 'Role gap · 1 open']
    assert cell('rest', 'open', 'lead') == ['bad', 1, 'Role gap · 1 open · To fix']
    assert cell('extra')[0] == 'over'


def test_each_draft_marks_only_the_people_it_alone_has(client_modules):
    mine = [session('a', ['p1', 'p2']), session('b', ['p3'])]
    other = [session('a', ['p1', 'p9']), session('b', ['p3']), session('new', ['p4'], start='2027-03-02T08:00:00Z', end='2027-03-02T12:00:00Z')]
    got = run_with_listeners(client_modules, 'schedule_compare.js',
                             "(()=>{const c=m.compareDrafts(input[0],input[1],s=>s.start.slice(0,10)),l=x=>[...x].map(([k,v])=>[k,[...v.people],v.only]);"
                             "return [l(c.mine),l(c.other),c.count(),c.count(d=>d==='2027-03-01')];})()", [mine, other])
    assert got == [[['a', ['p2'], False]], [['a', ['p9'], False], ['new', ['p4'], True]], 2, 1]


def test_one_draft_over_the_other_adds_the_other_ones_people_and_sessions(client_modules):
    tuesday = {'start': '2027-03-02T08:00:00Z', 'end': '2027-03-02T12:00:00Z'}
    mine = [session('a', ['p1', 'p2']), session('b', ['p3']), session('late', ['p5'], **tuesday)]
    other = [session('a', ['p1', 'p9']), session('b', ['p3']), session('new', ['p4'], **tuesday),
             session('late', ['p5'], start='2027-03-02T13:00:00Z', end='2027-03-02T17:00:00Z')]
    got = run_with_listeners(client_modules, 'schedule_compare.js',
                             "(()=>{const [a,b]=input,o=m.overlaid(a,b,m.compareDrafts(a,b,s=>s.start.slice(0,10)));"
                             "return [o.sessions.map(s=>[s.id,s.start.slice(11,13),s.participants.map(p=>p.person_id)]),"
                             "Object.fromEntries([...o.marks].map(([k,v])=>[k,[[...v.people],[...(v.joined||[])],v.only]])),"
                             "a[0].participants.length];})()", [mine, other])
    # A session at another time is drawn at both; the drafts themselves are left as they were.
    assert sorted(got[0]) == sorted([['a', '08', ['p1', 'p2', 'p9']], ['b', '08', ['p3']], ['late', '08', ['p5']],
                                     ['other:late', '13', ['p5']], ['new', '08', ['p4']]])
    assert got[1] == {'a': [['p2'], ['p9'], False], 'late': [[], [], False], 'other:late': [[], ['p5'], False],
                      'new': [[], ['p4'], True]}
    assert got[2] == 2


def test_a_day_names_a_double_booking_the_check_has_no_finding_for(client_modules):
    twice = [{'code': 'TIME_OVERLAP', 'person_id': 'p1', 'person_name': 'Person One'}]
    data = workspace([session('a', ['p1'], double_booking_conflicts=twice), session('b', ['p2'])], [], [gap('a', 1, 1), gap('b', 1, 1)])
    said = run_with_listeners(client_modules, 'schedule_dress.js', """(()=>{
      const b={data:input,zone:'UTC',hooks:{},name:p=>p,fullName:p=>p,duty:()=>({name:'Early'})};
      return [m.dayIssues(b,input.shifts).map(x=>[x.severity,x.words,x.shift]),m.dayIssues(b,input.shifts.slice(1)).length];})()""", data)
    assert said == [[['error', 'p1 in two places', 'a']], 0]


def test_draft_board_toggle(client_modules):
    """Pair copied sessions once, but read both the rows and the check again on every click."""
    body = FAKE_DOM + CLICKS + f"const load=name=>import({json.dumps(client_modules.as_uri())}+'/'+name+'.js');" + r"""
      Object.defineProperty(N.prototype,'childNodes',{get(){return this.kids;}});
      document.createTextNode=t=>{const n=new N('#text');n._t=String(t);return n;};
      N.prototype.style={setProperty(){},removeProperty(){}};document.createElementNS=(_,t)=>new N(t);
      globalThis.requestAnimationFrame=f=>f();globalThis.MutationObserver=class{observe(){}};
      globalThis.HTMLElement=N;globalThis.HTMLButtonElement=N;globalThis.HTMLAnchorElement=class{};
      N.prototype.hasAttribute=function(k){return this.getAttribute(k)!=null;};
      N.prototype.prepend=function(...kids){this.kids.unshift(...kids);for(const n of kids)n.parentElement=this;};
      const cl=Object.getOwnPropertyDescriptor(N.prototype,'classList');
      Object.defineProperty(N.prototype,'classList',{get(){const c=cl.get.call(this);c.toggle=(k,on)=>on?c.add(k):c.remove(k);return c;}});
      const {dimensions}=await load('wb_dims'),{scheduleDefaults}=await load('wb_view');
      const host=new N('div'),days=['2027-03-01'],name=p=>p.name;
      const catalogues={people:['a','b','c'].map(id=>({id,name:'Person '+id})),locations:[],assignment_types:[{id:'t',name:'Early'}]};
      let coverageReads=0;
      const side=(id,n)=>{
        const shifts=Array.from({length:n},(_,j)=>({id:id+j,assignment_type_id:'t',type_snapshot:{name:'Early',definition:{}},
          location_id:'r'+j,service_ids:['s'],start:days[0]+'T08:00:00Z',end:days[0]+'T12:00:00Z',participants:[{person_id:'a'}]}));
        const validation={findings:[],coverage:shifts.map(s=>({shift_id:s.id,required:1,places_filled:1,places_open:0}))};
        Object.defineProperty(validation.coverage[0],'required',{get(){coverageReads++;return 1;}});
        return {name:id,data:{workspace:{id,status:'draft',revision:1,validation},shifts},shown:[...shifts],health:{must:0,could:0}};
      };
      const view={...scheduleDefaults(),layout:'board',group:'none',columns:'status',rows:'none'};view.layers.onlyDiff=true;
      const opened=[],button=t=>host.all().find(n=>n.tag==='button'&&n.textContent===t);
      const draw=n=>{
        const mine=side('Mine',n),other=side('Copy',n);other.shown[0].participants[0].person_id='b';
        const i={ctx:{me:{department:{}},catalogues},view,mine,other,state:{mode:'side'},days,zone:'UTC',weekStart:0,today:days[0],
          name,said:'today',change(){},close(){},person(){},session:(s,d)=>opened.push([s.id,d.workspace.id,s.participants.map(p=>p.person_id)]),
          dimsOf:data=>dimensions({catalogues,data,zone:i.zone,times:[],name},view)};
        m.drawTwo(host,i);return i;
      };
      const status=()=>host.all().find(n=>n.attrs.role==='status').textContent;
      const cards=()=>host.querySelectorAll('.wl-card-open');
      const sample=n=>{
        coverageReads=0;draw(n);const initial=coverageReads,parse=Date.parse;let parses=0;
        Date.parse=s=>{parses++;return parse(s);};
        button('Overlay').click();const overlay=coverageReads-initial;button('Both').click();Date.parse=parse;
        return [status(),parses,initial,overlay,coverageReads-initial-overlay,cards().map(n=>n.dataset.details)];
      };
      const sizes=[sample(4),sample(1497)];
      const i=draw(3),{mine,other}=i,events=[];
      const record=label=>{
        button(label).click();
        for(const c of cards())c.click();
        events.push([status(),cards().map(n=>n.dataset.details),host.querySelectorAll('.pchip').map(n=>n.attrs['aria-label'])]);
      };
      record('Overlay');
      other.shown[0].participants[0].person_id='a';
      record('Both');
      other.shown[1].service_ids[0]='different';
      record('Overlay');
      other.shown[1].service_ids[0]='s';
      other.shown[1].id='Mine1';other.shown[1].start=days[0]+'T09:00:00Z';
      record('Both');record('Overlay');
      other.shown[1].start=mine.shown[1].start;other.shown[1].cancelled=true;
      record('Both');
      other.shown[1].cancelled=false;
      other.shown[0].location_id=other.shown[2].location_id=mine.shown[0].location_id=mine.shown[2].location_id='r';
      other.shown[2].participants[0].person_id='c';
      other.data.workspace.revision++;
      record('Overlay');
      other.shown.reverse();record('Both');
      other.shown=other.shown.slice(1);record('Overlay');
      i.zone='Pacific/Honolulu';record('Both');
      const old=button('Overlay'),oldSwitch=host.querySelector('.switch');
      const fresh=draw(2);
      old.click();oldSwitch.on.change[0]();
      const mode=[i.state.mode, fresh.state.mode, status()];
      const toggle=checked=>{const n=host.querySelector('.switch');n.checked=checked;n.on.change[0]();};
      toggle(false);const all=cards().length;toggle(true);const filtered=cards().length;
      const check=fresh.mine.data.workspace.validation;
      check.stale_shift_ids=['Mine0','Mine1'];
      fresh.mine.shown[1].cancelled=true;
      fresh.mine.health={must:2,could:3};
      button('Overlay').click();
      const health=()=>host.querySelector('.wl-side').textContent;
      const stale=health();
      check.stale_shift_ids.length=0;
      fresh.mine.shown[1].cancelled=false;
      fresh.mine.health=null;
      check.findings.push({shift_id:'Mine0',code:'REST',severity:'warning',message:'Short rest'});
      button('Both').click();
      const warning=health();
      check.coverage[0].places_open=1;
      button('Overlay').click();
      const gap=[health(),cards()[0].attrs['aria-label']];
      fresh.mine.data.workspace.validation=null;
      button('Both').click();
      const unchecked=health();
      console.log(JSON.stringify({sizes,events,opened,mode,all,filtered,stale,warning,gap,unchecked}));
    """
    got = node(client_modules, 'schedule_two.js', body)
    # Date parses across both clicks, then coverage passes on initial draw, Overlay and Both.
    assert got['sizes'] == [['1 session differs', 0, 2, 1, 2, ['session:Mine0', 'session:Copy0']]] * 2

    one = '1 session differs'
    assert got['events'] == [
        [one, ['session:Mine0'], ['Person a, only in mine', 'Person b, only in copy']],
        ['0 sessions differ', [], []],
        ['2 sessions differ', ['session:Mine1', 'session:Copy1'], ['Person a, only in mine', 'Person a, only in copy']],
        [one, ['session:Mine1', 'session:Mine1'], ['Person a', 'Person a']],
        [one, ['session:Mine1', 'session:other:Mine1'], ['Person a', 'Person a, only in copy']],
        [one, ['session:Mine1', 'session:Mine1'], ['Person a, only in this draft']],
        [one, ['session:Mine2'], ['Person a, only in mine', 'Person c, only in copy']],
        [one, ['session:Mine0', 'session:Copy2'], ['Person a, only in this draft', 'Person c, only in this draft']],
        [one, ['session:Mine2'], ['Person a, only in mine']],
        ['0 sessions differ today, 1 in all', [], []],
    ]
    # Overlay opens the original draft, including when both cards have the same underlying id.
    assert got['opened'][0] == ['Mine0', 'Mine', ['a']]
    assert got['opened'][5:7] == [['Mine1', 'Mine', ['a']], ['Mine1', 'Copy', ['a']]]
    assert got['mode'] == ['side', 'side', one]
    assert [got['all'], got['filtered']] == [4, 2]
    assert got['stale'] == 'Mine2 must fix Checking3 could improve'
    assert got['warning'] == 'Mine0 must fix1 could improve'
    assert got['gap'][0] == 'Mine0 must fix' and got['gap'][1].endswith(', 1 open')
    assert got['unchecked'] == 'MineNot checked yet'
