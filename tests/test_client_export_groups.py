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


def test_export_group_members_and_duty_decisions_use_visible_rows_once_per_static_view(client_modules):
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
let writes=0;
class Set extends globalThis.Set {{add(value){{writes++;return super.add(value);}}}}
""" + model + r"""
import assert from 'node:assert/strict';
import {queryObjects} from 'node:v8';
let checks=0;
const holdsForSomeone=(...args)=>{checks++;return evaluate(...args);};
const zone=()=>'UTC',rows=kind=>catalogues[kind]||[];
const days=['2026-10-04','2026-10-05'];
const person=(id,tag='Red',active=true)=>({id,tags:[tag],active});
const catalogues={
  people:[person('idle'),person('a','Blue'),person('hidden'),person('b','Blue',false),
          person('c'),person('expired','Red',false),person('b','RED',false)],
  memberships:[{person_id:'b',category_id:'rank',starts_on:days[1]},
               {person_id:'idle',category_id:'rank',starts_on:days[1]},
               {person_id:'c',category_id:'rank',ends_on:days[1]}]
};
for(const p of catalogues.people)Object.defineProperty(p,'display_name',{get(){assert.fail('read a restricted name');}});
const duty=(id,day,...ids)=>({id,start:day+'T08:00:00Z',service_ids:[id],participants:ids.map(person_id=>({person_id}))});
const sessions=[duty('first',days[0],'b','a','hidden','b','unknown'),duty('second',days[1],'c','b','a'),
  {...duty('off',days[1],'expired','idle','c'),cancelled:true}];
const visible=new globalThis.Set(['a','b','c','unknown','idle','expired']);
const view=(id,filters,conditions)=>({id,definition:{planner:{filters},conditions}});
const red={tags:['red']};
const views=[view('tag',red),view('nested',{}, {match:'any',conditions:[
    {field:'person_ids',values:['unknown']},{match:'all',conditions:[
      {field:'tags',values:['rEd']},{field:'person_ids',op:'none',values:['c']}]}]}),
  {id:'one',definition:{planner:{person_id:'a'}}},view('all',{}),
  view('dated',{...red,category_ids:['rank']}),view('service',{...red,service_ids:['first']})];
const inputs={catalogues,views,sessions,days,visible},before=structuredClone(inputs);
let plannerMemo={views};
const g=exportGroups(sessions,days,visible);
plannerMemo=null; // Saving a preset can clear the live views before the picker asks for sizes.
assert.deepEqual([...g.everyone],['idle','a','c','b','unknown']);
assert.deepEqual([...g.of('all').members],[...g.everyone]);
assert.deepEqual([...g.of('missing').members],[]);
assert.equal(checks,0);

// Probe every pair, including hidden rows, cancelled duties and non-participants.
const people=[...visible,'hidden'],duties=['first','second','off','missing'];
function expect(group,id,members,kept){
  const result=group.of(id);
  assert.deepEqual([...result.members],members,id);
  assert.equal(result.members.size,members.length);
  assert.deepEqual(duties.flatMap(s=>people.filter(p=>result.keeps(s,p)).map(p=>[s,p])),kept,id);
}
expect(g,'tag',['b','c','idle'],[['first','b'],['second','b'],['second','c']]);
expect(g,'nested',['b','unknown','idle'],[['first','b'],['first','unknown'],['second','b']]);
expect(g,'one',['a'],[['first','a'],['second','a']]);
const groupPage=(_src,_name,members)=>[...members];
assert.deepEqual(groupSources([{group:g}],EVERYONE,'rest',['tag','tag']),[['a','unknown']]);
assert.deepEqual(groupSources([{group:g}],EVERYONE,'rest',['tag','nested','one']),null);
const staticChecks=checks;
expect(g,'dated',['b','idle','c'],[['second','b']]);
expect(g,'service',['b'],[['first','b']]);

plannerMemo={views};
expect(exportGroups(sessions,[],visible),'tag',['b','c'],[['first','b'],['second','b'],['second','c']]);
for(const empty of [exportGroups([],days,visible),exportGroups(sessions.slice(2),days,visible),exportGroups(sessions,days,new Set())]){
  assert.deepEqual([...empty.everyone],[]);
  expect(empty,'tag',[],[]);
}
assert.deepEqual(inputs,before);
// Same view and session IDs, fresh rows and participants. Earlier results must remain independent.
plannerMemo={views:[view('tag',{person_ids:['a','hidden']})]};
expect(exportGroups([duty('first',days[0],'hidden','a')],days,new Set(['a'])),'tag',['a'],[['first','a']]);
expect(g,'tag',['b','c','idle'],[['first','b'],['second','b'],['second','c']]);

// After indexing one view, overlapping static views should store members only, regardless of duty count.
class SavedTags extends Array {}
function extraWrites(n){
  const sessions=Array.from({length:n},(_,i)=>duty('shift'+i,days[i%2],'a','b','hidden','a'));
  plannerMemo={views:[view('prime',{person_ids:['a','b']}),view('second',{tags:['blue']})]};
  const groups=exportGroups(sessions,days,visible);
  groups.of('prime');
  catalogues.people[1].tags=new SavedTags('Blue');
  const before=writes,second=groups.of('second'),added=writes-before;
  catalogues.people[1].tags=['Blue'];
  assert.equal(queryObjects(SavedTags),0,'cached group retained the old tag catalogue');
  assert.deepEqual([...second.members],['a']);
  for(const s of sessions){
    assert(second.keeps(s.id,'a'));
    assert(!second.keeps(s.id,'b'));
    assert(!second.keeps(s.id,'hidden'));
    assert(!second.keeps('absent','a'));
  }
  return added;
}
assert.equal(extraWrites(28),extraWrites(1));
console.log(JSON.stringify({staticChecks}));
""")
    assert result == {'staticChecks': 15}  # Five visible candidates × three static views, including picker re-reads.
