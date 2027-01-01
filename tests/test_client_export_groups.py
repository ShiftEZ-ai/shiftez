"""Print or export › Images for › Each group, from the compiled client in Node with the server's real answers: which roles
are offered it, for which roles leave is drawn, and that a group's leave is days alone, whatever the department shows
planners of leave. What the pages draw is in tests/test_browser_schedule_export.py."""
import json

import pytest

from packages.contracts.schemas import ROLE_NAMES
from tests.governance_support import identity

from .test_client_app_fragments import cut, node
from .test_leave_disclosure import setting

DAY, NEXT = '2026-10-04', '2026-10-05'
REASON = 'Synthetic leave note'


def record_leave(h):
    """One recorded day of leave of the first person; the leave type it has."""
    kind = next(t for t in h.get('admin', '/api/catalogues')['leave_types'] if t.get('counts_as_unavailable', True))
    h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][0], 'kind': 'recorded_leave',
              'leave_type_id': kind['id'], 'start': f'{DAY}T14:00:00+02:00', 'end': f'{DAY}T20:00:00+02:00',
              'private_reason': REASON})
    return kind


def export_rules(client_modules):
    """The app's own role tests for the export, and the reading of a group's leave, as compiled."""
    source = (client_modules/'app.js').read_text(encoding='utf-8')
    names = {'dom.js': 'hasAccess,grants,CAPABILITY,toLocal', 'planner_logic.js': 'addDays', 'schedule_export.js': 'awayMap'}
    return ('\n'.join(f"const {{{name}}}=await import({json.dumps((client_modules/file).as_uri())});" for file, name in names.items())
            + '\nlet me=null,plannerMemo={views:[]},before={definition:{planner:{}}};\n'
            + '\n'.join(cut(source, pattern) for pattern in (
                r'\n(const permits = [^\n]*;)\n', r'\n(const may = [^\n]*;)\n', r'\n(const readsTeamLeave = [^\n]*;)\n'))
            + '\nconst offered=()=>({' + cut(source, r"\n +(groups: may\('schedule\.read_team'\) \?.*? : undefined),\n") + '}).groups;\n'
            + "const drawn=()=>" + cut(source, r'const leave = ([^\n]*?) \? await exportAway\(') + ';\n')


@pytest.mark.parametrize('extra', [[], ['staff']], ids=['alone', 'with_staff'])
def test_each_group_is_offered_to_team_readers_with_leave_for_those_the_server_gives_it(h, client_modules, extra):
    record_leave(h)
    colleague, own = h.seed['people'][:2]
    readers, served = {}, {}
    for role in ROLE_NAMES:
        name = 'export_' + role
        identity(h, name, sorted({role, *extra}), own)
        readers[role] = {'roles': h.get(name, '/api/me')['roles']}
        answer = h.client(name).get(f'/api/availability?start={DAY}&end={NEXT}')
        served[role] = answer.status_code == 200 and colleague in {a['person_id'] for a in answer.json()['availability']}
    rows = node(export_rules(client_modules) + f"const readers={json.dumps(readers)};" + r"""
console.log(JSON.stringify(Object.fromEntries(Object.entries(readers).map(([name,reader])=>{me=reader;const g=offered();
  return [name,{offered:!!g,says:!!g?.leave,drawn:drawn()}];}))));""")
    assert sorted(role for role, row in rows.items() if row['offered']) == ['admin', 'approver', 'auditor', 'coordinator', 'programme_lead']
    # The images draw leave, and the dialog does not say "without leave", exactly where the server gives colleagues' leave.
    assert {role: (row['says'], row['drawn']) for role, row in rows.items()} == {role: (given, given) for role, given in served.items()}
    assert sorted(role for role, given in served.items() if given) == ['admin', 'approver', 'coordinator']


def test_a_groups_leave_is_days_alone_whatever_the_leave_display(h, client_modules):
    kind = record_leave(h)
    person = h.seed['people'][0]
    zone = h.get('coordinator', '/api/me')['organisation']['timezone']
    source = (client_modules/'app.js').read_text(encoding='utf-8')
    for mode in ('none', 'type', 'details'):
        setting(h, mode)
        answer = h.get('coordinator', f'/api/availability?start={DAY}&end=2026-10-11')
        # The setting reached the answer: only a wider one than none names the type.
        assert answer['availability'][0]['leave_type_name'] == ('' if mode == 'none' else kind['name']), mode
        for partial in (False, True):
            got = node(export_rules(client_modules)
                       + f"const zone=()=>{json.dumps(zone)},asked=[];"
                       + f"const answer={json.dumps({**answer, 'availability_partial': partial})};"
                       + "const scheduleLeave=(_me,start,end)=>{asked.push([start,end]);return {p:Promise.resolve(answer)};};\n"
                       + cut(source, r'\n(async function exportAway\(.*?\n\})\n')
                       + "\nconst r=await exportAway(['2026-10-04','2026-10-05','2026-10-06'],{});"
                       + "console.log(JSON.stringify({asked,away:[...r.away].map(([p,d])=>[p,[...d]]),rest:Object.keys(r).sort(),partial:r.leavePartial}));")
            assert got == {'asked': [['2026-10-04', '2026-10-07']], 'away': [[person, [DAY]]],
                           'rest': ['away', 'leavePartial'], 'partial': partial}, mode


def test_dated_groups_keep_visible_duties_and_check_each_membership_period_once(client_modules):
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    export = (client_modules / 'schedule_export.js').read_text(encoding='utf-8')
    model = '\n'.join((
        cut(app, r'\n(function filtersOf\(.*?\n\})\n'),
        cut(app, r'\n(function sessionTest\(tree\) \{.*?\nfunction exportGroups\(.*?\n\})\n'),
        cut(export, r'\n(const EVERYONE = [^\n]*;)\n'),
        cut(export, r'\n(function groupSources\(.*?\n\})\n'),
    ))
    result = node(f"""
const {{joinFilter,holdsForSomeone:evaluate}}=await import({json.dumps((client_modules/'table_view.js').as_uri())});
const {{activeOn}}=await import({json.dumps((client_modules/'dated_facts.js').as_uri())});
const {{toLocal}}=await import({json.dumps((client_modules/'dom.js').as_uri())});
""" + model + r"""
import assert from 'node:assert/strict';
import {queryObjects} from 'node:v8';
let checks=0,tz='Europe/London';
const holdsForSomeone=(...args)=>{checks++;return evaluate(...args);};
const zone=()=>tz,rows=kind=>catalogues[kind]||[];
const [A,B,C,D]=['2026-03-29','2026-03-30','2026-03-31','2026-04-01'];
const rank=(person_id,starts_on,ends_on)=>({person_id,starts_on,ends_on,category_id:'R'});
const ids=['idle','a','b','hidden','off','out','other'];
let catalogues={
  people:ids.map(id=>({id,tags:['Red'],active:!['off','out'].includes(id)})),
  memberships:[rank('a',B,C),rank('b',null,B),rank('idle',C,D),rank('hidden'),rank('off',D),rank('out'),
    {...rank('other'),revoked:true},{...rank('other'),active:false}],
  programme_memberships:[{person_id:'a',programme_id:'W',ends_on:B},{person_id:'a',programme_id:'W',starts_on:C}]
};
const duty=(id,start,...people)=>({id,start,end:new Date(Date.parse(start)+36000000).toISOString(),
  service_ids:[id],participants:people.map(person_id=>({person_id}))});
const live=[duty('early',A+'T00:30Z','a','b','hidden','a','other'),duty('night',A+'T22:45Z','a','b'),
  duty('late',A+'T23:30Z','a','b'),duty('repeat',B+'T08:00Z','a'),duty('outside',D+'T09:00Z','off','a'),
  duty('gap',C+'T09:00Z','a','unknown')];
const sessions=[...live,{...duty('cancel',C+'T09:00Z','idle','out'),cancelled:true}];
const visible=new Set([...ids,'unknown'].filter(p=>p!=='hidden')),days=[C,A,C,B];
const view=(id,filters,conditions)=>({id,definition:{planner:{filters},conditions}});
const r={category_ids:['R']},w={programme_ids:['W']};
const views=[view('rank',r),view('programme',w),view('mixed',{...r,service_ids:['late']}),
  view('both',{tags:['red']},{match:'any',conditions:[{field:'category_ids',values:['R']},
    {field:'programme_ids',values:['W']}]}),view('prime',r),view('zone',r),view('edit',r),view('swap',r),view('revoke',r)];
const plannerMemo={views},groupPage=(_z,_name,members)=>[...members];
let starts=0;
const g=exportGroups(sessions.map(s=>({...s,get start(){starts++;return s.start;}})),days,visible);
function expect(group,id,members,kept){
  const t=group.of(id);
  assert.deepEqual([...t.members],members,id);
  assert.deepEqual(sessions.flatMap(s=>[...ids,'unknown'].filter(p=>t.keeps(s.id,p)).map(p=>s.id+'|'+p)),kept,id);
}
const kept=['early|b','night|b','late|a','repeat|a','outside|off'];
expect(g,'rank',['b','a','off','idle'],kept);
assert.deepEqual(groupSources([{group:g}],EVERYONE,'rest',['rank','rank']),[['other','unknown']]);
const rankChecks=checks;
expect(g,'programme',['a'],['early|a','night|a','outside|a','gap|a']);
const programmeChecks=checks-rankChecks;
expect(g,'both',['a','b','off','idle'],['early|a','early|b','night|a','night|b',...kept.slice(2,4),'outside|a','outside|off','gap|a']);
expect(g,'mixed',['a'],['late|a']);
expect(exportGroups(sessions,[],visible),'rank',['b','a','off'],kept);
// All visible people already matched a duty. A long requested range must stay unread.
const unused=Object.defineProperty([...days],0,{get(){assert.fail('scanned days despite matching duties');}});
expect(exportGroups(sessions,unused,new Set(['a','b','off'])),'rank',['b','a','off'],kept);
for(const empty of [exportGroups([sessions.at(-1)],days,visible),exportGroups(sessions,days,new Set())])expect(empty,'rank',[],[]);

// A new view must observe time zone, in-place date, catalogue and revocation changes.
expect(g,'prime',['b','a','off','idle'],kept);
tz='UTC';
expect(g,'zone',['b','a','off','idle'],['early|b','night|b','late|b','repeat|a','outside|off']);
Object.assign(catalogues.memberships[0],{starts_on:C,ends_on:D});
expect(g,'edit',['b','off','a','idle'],['early|b','night|b','late|b','outside|off','gap|a']);
// A distinct boundary lets us check retention without timing GC or depending on a heap-size threshold.
class Boundary extends String {}
function replaceRank(){catalogues={...catalogues,memberships:[rank('a',new Boundary(B),C)]};}
replaceRank();
g.of('missing'); // A missing id fills a memo slot, but one saved view will still need the index after swap.
expect(g,'swap',['a'],['repeat|a']);
const afterSwap=starts;
catalogues.memberships[0].revoked=true;
expect(g,'revoke',[],[]);
assert.equal(starts,afterSwap,'rebuilt periods while a saved view still needed them');
catalogues.memberships=[];
assert.equal(queryObjects(Boundary),0,'kept the period index after reading every saved view');
expect(g,'rank',['b','a','off','idle'],kept);

// A download needs only the selected groups. Everyone else can name a removed view or repeat an id.
plannerMemo.views=[view('selected',r),view('later',w)];
replaceRank();
const selected=['selected','missing','selected'];
const part=exportGroups(sessions,days,visible,selected);
assert.deepEqual(groupSources([{group:part}],EVERYONE,'rest',selected),[['idle','b','other','off','unknown']]);
catalogues.memberships=[];
assert.equal(queryObjects(Boundary),0,'kept the period index while preparing the selected pages');
expect(part,'selected',['a'],['repeat|a']);
expect(part,'later',['a'],['early|a','night|a','late|a','outside|a','gap|a']);

// A lone group with daily changes can short-circuit the rank predicate on tags alone.
plannerMemo.views=[view('daily',{}, {match:'any',conditions:[
  {field:'tags',values:['red']},{field:'category_ids',values:['R']}]})];
const firstTwo=[A,B],visibleA=new Set(['a']);
let endReads=0;
catalogues.memberships=firstTwo.map((day,i)=>({...rank('a',day),get ends_on(){endReads++;return firstTwo[i+1];}}));
expect(exportGroups(live.slice(0,4),firstTwo,visibleA),'daily',['a'],['early|a','night|a','late|a','repeat|a']);
assert.equal(endReads,0);
// Old records and hidden people must not disable reuse for a stable visible row.
catalogues.memberships=[rank('a',null,A),rank('a',null,A),rank('hidden',A),rank('hidden',B)];
plannerMemo.views=[view('rank',r)];
checks=0;
expect(exportGroups(live.slice(0,4),firstTwo,visibleA),'rank',[],[]);
const historyChecks=checks;
console.log(JSON.stringify({rankChecks,programmeChecks,historyChecks}));
""")
    # Only intervals touched by duties or needed to find an active row. Unrelated memberships cannot split them.
    assert result == {'rankChecks': 9, 'programmeChecks': 8, 'historyChecks': 1}


def test_each_group_is_for_views_of_people_by_days(client_modules):
    views = {'person': {'mode': 'person'}, 'timeline': {'mode': 'timeline'},
             'timeline_people_days': {'mode': 'timeline', 'rows': 'person', 'columns': 'day', 'cells': 'counts'},
             'timeline_duties': {'mode': 'timeline', 'rows': 'duty'}, 'timeline_hours': {'mode': 'timeline', 'columns': 'hour'},
             'week': {'mode': 'week'}}
    shown = node(export_rules(client_modules) + f"const views={json.dumps(views)};me={{roles:['coordinator']}};" + r"""
const people=offered().people,out={};
for(const [id,planner] of Object.entries(views)){plannerMemo={views:[{id,definition:{planner}}]};before={definition:{planner}};
  out[id]=[people(id),people('')];}
console.log(JSON.stringify(out));""")
    # A saved view by its id, and the open one ('').
    assert shown == {'person': [True, True], 'timeline': [True, True], 'timeline_people_days': [True, True],
                     'timeline_duties': [False, False], 'timeline_hours': [False, False], 'week': [False, False]}
