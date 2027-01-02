"""Changes to a published rota, from the real compiled published_changes.ts in Node (logic only): the send button's name
for the change-list rule (D12: urgent alone, routine all together)."""
import json
import subprocess


def run(client_modules, body):
    script = f"const m=await import({json.dumps((client_modules/'published_changes.js').as_uri())});console.log(JSON.stringify({body}));"
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def test_the_send_button_is_named_after_its_step(client_modules):
    assert run(client_modules, "[m.sendLabel('urgent',3),m.sendLabel('routine',1),m.sendLabel('routine',3)]") == \
        ['Send for urgent approval', 'Send for approval', 'Send 3 changes for approval']


def test_replacement_summary_distinguishes_hidden_reasons_from_handovers(client_modules):
    assert run(client_modules, """[{}, {records_absence:false}, {records_absence:true},
        {records_absence:true, absence_reason:'leave'}].map(c=>m.replacementSummary(c,'en'))""") == [
        '', 'No new absence will be recorded', 'Absence will be recorded', 'Absence will be recorded · leave']
    assert run(client_modules, "m.replacementSummary({records_absence:true, absence_reason:'leave'},'ar-SA')") == (
        'سيُسجّل الغياب · إجازة')


def test_a_change_names_the_new_persons_role_unless_they_are_staff(client_modules):
    assert run(client_modules, "['trainee','supervisor','staff',null].map(role=>m.roleWords({role},id=>id)).concat(m.roleWords(undefined,id=>id))") == \
        [' · Trainee', ' · Supervisor', '', '', '']
    assert run(client_modules, "m.roleWords({role:'trainee',supervisor_person_id:'s1'},id=>id.toUpperCase())") == ' · Trainee · supervised by S1'
    assert run(client_modules, "m.roleWords({role:'trainee',supervisor_person_id:null,supervisor_open:true},id=>id)") == ' · Trainee · supervisor not chosen yet'
    assert run(client_modules, "m.roleWords({role:'staff',overtime_left:true},id=>id)") == ' · as ordinary work, it was overtime before'


def test_only_a_refusal_that_asks_who_supervises_is_a_question(client_modules):
    """A swap or a move that nobody saved because several people may supervise: the client asks for each trainee who comes."""
    asked = [{'shift_id': 'd', 'person_id': 't', 'supervisor_person_ids': ['s1', 's2']}]
    script = f"""const api=await import({json.dumps((client_modules/'api.js').as_uri())});
const m=await import({json.dumps((client_modules/'published_changes_api.js').as_uri())});
const said=(code,details)=>m.supervisorQuestions(new api.ApiError(code,'',409,details));
console.log(JSON.stringify([said('SUPERVISOR_CHOICE_REQUIRED',{{choices:{json.dumps(asked)}}}),said('SUPERVISOR_CHOICE_REQUIRED'),
  said('STALE_REVISION',{{choices:{json.dumps(asked)}}}),m.supervisorQuestions(new Error('no answer'))]));process.exit(0);"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(out.stdout) == [asked, [], [], []]


def test_a_chosen_supervisor_goes_with_the_trainee_and_the_question_is_gone(client_modules):
    trainee = {'status': 'warn', 'findings': [{'code': 'SUPERVISOR_CHOICE_REQUIRED'}], 'supervision': {'choice_required': True,
        'proposal': None, 'choices': [{'supervisor_person_id': s, 'proposal': {'supervisor_person_id': s}} for s in ('s1', 's2')]}}
    body = f"(()=>{{const c={json.dumps(trainee)};m.withSupervisor(c,'s2');return [c.status,c.findings,c.supervision.proposal.supervisor_person_id];}})()"
    assert run(client_modules, body) == ['ok', [], 's2']
    trainee['findings'].append({'code': 'MAX_HOURS'})
    body = f"(()=>{{const c={json.dumps(trainee)};m.withSupervisor(c,'nobody');const was=c.status;m.withSupervisor(c,'s1');return [was,c.status,c.findings.length];}})()"
    assert run(client_modules, body) == ['warn', 'warn', 1]


def test_no_gap_is_claimed_before_the_chosen_supervisor_was_checked(client_modules):
    """The list judged the place while nobody was named, so its answer says nothing about the choice. Where the server does know
    that a gap stays, it is still said."""
    waiting = {'status': 'warn', 'fills': False, 'findings': [{'code': 'SUPERVISOR_CHOICE_REQUIRED'}], 'supervision': {
        'choice_required': True, 'proposal': None, 'choices': [{'supervisor_person_id': 's', 'display_name': 'Sue', 'proposal': {'supervisor_person_id': 's'}}]}}
    body = f"""(async()=>{{const t=await import({json.dumps((client_modules/'planner_teams.js').as_uri())}),c={json.dumps(waiting)};
      const before=t.leavesGap(c);m.withSupervisor(c,'s');return [before,c.status,t.leavesGap(c),t.leavesGap({{fills:false}}),t.leavesGap({{fills:true}})];}})()"""
    assert run(client_modules, 'await ' + body) == [False, 'ok', False, True, False]


def staged(client_modules, row, d):
    return run(client_modules, f'm.stagedRow({json.dumps(row)},{d})')


FULL = {'shift_id': 's', 'status': 'covered', 'required': 1, 'scheduled': 1, 'available_eligible': 1,
        'places_needed': 1, 'places_filled': 1, 'places_open': 0}


def test_a_staged_absence_opens_the_place_the_grid_reads(client_modules):
    """SX-04: the check's rows carry their own places (packages/domain/coverage.py) and the grid reads those first
    (planner_week.ts coverOf), so a staged absence opens one there too; putting someone on fills it again."""
    got = staged(client_modules, FULL, -1)
    assert (got['available_eligible'], got['scheduled'], got['places_filled'], got['places_open']) == (0, 0, 0, 1)
    back = staged(client_modules, got, 1)
    assert (back['places_filled'], back['places_open']) == (1, 0)


def test_a_spare_person_leaving_opens_nothing_and_other_shortfalls_stay(client_modules):
    got = staged(client_modules, {**FULL, 'scheduled': 2, 'available_eligible': 2}, -1)
    assert (got['available_eligible'], got['places_filled'], got['places_open']) == (1, 1, 0)
    # A supervision shortfall the server counted (headcount met) is not filled by one more person.
    got = staged(client_modules, {**FULL, 'status': 'gap', 'places_needed': 2, 'places_open': 1}, 1)
    assert (got['places_filled'], got['places_open']) == (1, 1)
    # An older check without its own places keeps the headcount alone.
    old = staged(client_modules, {k: v for k, v in FULL.items() if not k.startswith('places_')}, -1)
    assert old['available_eligible'] == 0 and 'places_open' not in old


def test_reading_an_empty_change_list_redraws_nothing_and_a_live_change_still_draws(client_modules):
    """Restore e425f0912: only a live change draws anything (chip, marks), so reading a published rota's EMPTY change list
    never redraws the Schedule under a warning or menu just opened. The read that finds a change still draws."""
    script = f"""const set=changes=>({{workspace:null,changes,urgent_route:{{active:false,approver_count:0}}}});
globalThis.fetch=async path=>new Response(JSON.stringify(set(String(path).includes('pub-live')?[{{id:'c1',status:'draft'}}]:[])),
  {{status:200,headers:{{'Content-Type':'application/json'}}}});
const m=await import({json.dumps((client_modules/'published_changes.js').as_uri())});
let empty=0;m.loadChanges(['pub-empty'],()=>{{empty++;}});
// The second read is answered after the first: once its change is drawn, the empty list's read has settled too.
await new Promise(drawn=>m.loadChanges(['pub-live'],drawn));
console.log(JSON.stringify({{empty,live:'drawn'}}));process.exit(0);"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {'empty': 0, 'live': 'drawn'}


def test_who_decides_reads_the_supervisor_of_whoever_comes_or_gets_another(client_modules):
    from tests.test_client_set_password import SET_PASSWORD_DOM

    script = SET_PASSWORD_DOM + r"""
const pc = await import(__PC_URI__);
const seat = (person_id, supervisor_person_id = null) => ({person_id, supervisor_person_id});
const session = (...participants) => ({start: '2026-10-07T06:00:00Z', end: '2026-10-07T10:00:00Z', participants});
const said = (before, after) => pc.changedSessions({sessions: [{before, after, changes: []}]},
  {zone: 'UTC', name: id => id.toUpperCase(), place: () => 'Clinic'}).textContent;
console.log(JSON.stringify([
  said(session(seat('p'), seat('s')), session(seat('t', 's'), seat('s'))),
  said(session(seat('t', 's'), seat('s'), seat('r')), session(seat('t', 'r'), seat('s'), seat('r'))),
  said(session(seat('t', 's'), seat('s'), seat('p')), session(seat('t', 's'), seat('s'), seat('q'))),
]));
""".replace('__PC_URI__', json.dumps((client_modules / 'published_changes.js').as_uri()))
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    came, another, same = json.loads(out.stdout)
    assert 'P → T · T: supervised by S' in came
    assert 'Supervision changed · T: supervised by R, was S' in another
    assert 'P → Q' in same and 'supervised' not in same


def test_published_change_and_diff_chips_use_aria_describedby_not_aria_description(client_modules):
    """DESIGN.md forbids draft aria-description: leaving and amendment-changed chips reference shared visually hidden
    text via aria-describedby, preserve unrelated descriptions (tooltips), and keep chip textContent untouched."""
    from tests.test_client_set_password import SET_PASSWORD_DOM

    script = SET_PASSWORD_DOM + r"""
globalThis.HTMLAnchorElement = class extends N { constructor() { super('a'); } };
let currentChanges = [
  {id: 'chg-1', shift_id: 'sh-1', assignment_id: 'asg-1', kind: 'replace', person_id: 'p-3', status: 'draft'},
  {id: 'chg-2', shift_id: 'sh-2', assignment_id: 'asg-2', kind: 'absence', status: 'draft'},
];
globalThis.fetch = async () => new Response(JSON.stringify({
  workspace: null, changes: currentChanges, urgent_route: {active: false, approver_count: 0},
}), {status: 200, headers: {'Content-Type': 'application/json'}});

const pc = await import(__PC_URI__);

const root = document.createElement('div');
const makeChip = (shift, person, label) => {
  const b = document.createElement('button');
  b.setAttribute('type', 'button');
  b.className = 'pchip';
  b.setAttribute('data-shift', shift);
  if (person) b.setAttribute('data-person', person);
  b.setAttribute('aria-label', label);
  b.append(label);
  return b;
};
const chip1 = makeChip('sh-1', 'p-1', 'Staff 01');
chip1.setAttribute('aria-describedby', 'hover-help-9');
const chip2 = makeChip('sh-2', 'p-2', 'Staff 02');
const chipStay = makeChip('sh-3', 'p-4', 'Staff 04');
const chipAdded = makeChip('sh-3', 'p-5', 'Staff 05');
const chipGap = makeChip('sh-3', '', '1 open');
root.append(chip1, chip2, chipStay, chipAdded, chipGap);
document.body.append(root);

const hooks = {
  zone: 'UTC',
  name: id => ({'p-1': 'Staff 01', 'p-2': 'Staff 02', 'p-3': 'Staff 03', 'p-4': 'Staff 04', 'p-5': 'Staff 05'}[id] || id),
  place: () => 'Clinic A',
  sessions: () => [
    {id: 'sh-1', participants: [{id: 'asg-1', person_id: 'p-1'}]},
    {id: 'sh-2', participants: [{id: 'asg-2', person_id: 'p-2'}]},
  ],
  sources: () => [],
  redraw: () => {},
  open: () => {},
};

const describedText = node => (node.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean)
  .map(id => document.getElementById(id)?.textContent ?? `[ext:${id}]`);

await new Promise(done => pc.loadChanges(['pub-1'], done));
pc.markChanges(root, hooks);
// Idempotent second call must not duplicate description nodes or IDs.
pc.markChanges(root, hooks);

const draftSnapshot = {
  leaving1: chip1.classList.contains('pc-leaving'),
  leaving2: chip2.classList.contains('pc-leaving'),
  chip1Text: chip1.textContent,
  chip1Ids: (chip1.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean),
  chip1Desc: describedText(chip1),
  chip2Desc: describedText(chip2),
  sharedDraftNodes: root.querySelectorAll('[data-pc-desc="leaving-draft"]').length,
  draftNodeAttrs: (() => {
    const n = root.querySelector('[data-pc-desc="leaving-draft"]');
    return n ? {sr: n.classList.contains('sr-only'), hidden: n.getAttribute('aria-hidden'), text: n.textContent} : null;
  })(),
  joiningPresent: Boolean(root.querySelector('.pc-joining[data-change="chg-1"]')),
  anyAriaDescription: root.querySelectorAll('[aria-description]').length,
};

// Transition to submitted: stale leaving-draft ID is replaced cleanly while hover-help-9 stays intact.
currentChanges = [
  {id: 'chg-1', shift_id: 'sh-1', assignment_id: 'asg-1', kind: 'replace', person_id: 'p-3', status: 'submitted'},
];
pc.forgetChanges('pub-1');
await new Promise(done => pc.loadChanges(['pub-1'], done));
pc.markChanges(root, hooks);

const submittedSnapshot = {
  chip1Ids: (chip1.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean),
  chip1Desc: describedText(chip1),
  anyAriaDescription: root.querySelectorAll('[aria-description]').length,
};

// Empty diff adds no changed description node; real diff marks only added person and open-place chips.
pc.markDiff(root, {sessions: []});
const emptyDiffNodes = root.querySelectorAll('[data-pc-desc="changed"]').length;
pc.markDiff(root, {
  sessions: [{
    before: {id: 'sh-3', participants: [{person_id: 'p-4'}]},
    after: {id: 'sh-3', participants: [{person_id: 'p-4'}, {person_id: 'p-5'}]},
  }],
});
pc.markDiff(root, {
  sessions: [{
    before: {id: 'sh-3', participants: [{person_id: 'p-4'}]},
    after: {id: 'sh-3', participants: [{person_id: 'p-4'}, {person_id: 'p-5'}]},
  }],
});

const diffSnapshot = {
  emptyDiffNodes,
  stayChanged: chipStay.classList.contains('pc-changed'),
  stayDesc: describedText(chipStay),
  addedChanged: chipAdded.classList.contains('pc-changed'),
  addedText: chipAdded.textContent,
  addedDesc: describedText(chipAdded),
  gapChanged: chipGap.classList.contains('pc-changed'),
  gapDesc: describedText(chipGap),
  sharedChangedNodes: root.querySelectorAll('[data-pc-desc="changed"]').length,
  changedNodeAttrs: (() => {
    const n = root.querySelector('[data-pc-desc="changed"]');
    return n ? {sr: n.classList.contains('sr-only'), hidden: n.getAttribute('aria-hidden'), text: n.textContent} : null;
  })(),
  anyAriaDescription: root.querySelectorAll('[aria-description]').length,
};

console.log(JSON.stringify({draftSnapshot, submittedSnapshot, diffSnapshot}));
process.exit(0);
""".replace('__PC_URI__', json.dumps((client_modules / 'published_changes.js').as_uri()))

    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)

    draft = got['draftSnapshot']
    assert draft['leaving1'] is True and draft['leaving2'] is True
    assert draft['chip1Text'] == 'Staff 01'
    assert len(draft['chip1Ids']) == 2 and draft['chip1Ids'][0] == 'hover-help-9'
    assert draft['chip1Desc'] == ['[ext:hover-help-9]', 'leaving · change not sent']
    assert draft['chip2Desc'] == ['leaving · change not sent']
    assert draft['sharedDraftNodes'] == 1
    assert draft['draftNodeAttrs'] == {'sr': True, 'hidden': 'true', 'text': 'leaving · change not sent'}
    assert draft['joiningPresent'] is True
    assert draft['anyAriaDescription'] == 0

    sub = got['submittedSnapshot']
    assert len(sub['chip1Ids']) == 2 and sub['chip1Ids'][0] == 'hover-help-9'
    assert sub['chip1Desc'] == ['[ext:hover-help-9]', 'leaving · waiting for approval']
    assert sub['anyAriaDescription'] == 0

    diff = got['diffSnapshot']
    assert diff['emptyDiffNodes'] == 0
    assert diff['stayChanged'] is False and diff['stayDesc'] == []
    assert diff['addedChanged'] is True and diff['addedText'] == 'Staff 05'
    assert diff['addedDesc'] == ['changed in this amendment']
    assert diff['gapChanged'] is True and diff['gapDesc'] == ['changed in this amendment']
    assert diff['sharedChangedNodes'] == 1
    assert diff['changedNodeAttrs'] == {'sr': True, 'hidden': 'true', 'text': 'changed in this amendment'}
    assert diff['anyAriaDescription'] == 0


def test_a_problem_that_does_not_stop_the_change_is_shown_and_leaves_send_open(client_modules):
    """The server says how many problems stop it; without that number every mandatory problem does."""
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, r"""
Object.defineProperty(navigator,'onLine',{value:true,configurable:true});
const m=await mod('published_changes.js');
const seat=id=>({id:'as-'+id,person_id:id,participation:'staff',supervisor_person_id:null,team_lead:false,start:'2026-10-12T08:00:00Z',end:'2026-10-12T12:00:00Z'});
const duty={id:'sh-1',publication_id:'pub-1',start:'2026-10-12T08:00:00Z',end:'2026-10-12T12:00:00Z',location_id:'lo',service_ids:[],
  type_snapshot:{name:'Clinic',definition:{requirements:[]}},participants:[seat('A'),seat('B')]};
const hooks={zone:'UTC',name:id=>'Staff '+id,place:()=>'Room',sessions:()=>[duty],sources:()=>[],redraw:()=>{},open:()=>{}};
const problem={code:'MIN_REST',severity:'error',person_id:'A',message:'Rest is too short'};
const said=body=>new Response(JSON.stringify(body),{status:200,headers:{'content-type':'application/json'}});
let validation,made;
globalThis.fetch=async(url,init)=>{const to=String(url),route={active:false,approver_count:0};
  if(to.includes('fill-options'))return said({candidates:[{person_id:'C',display_name:'Staff C',status:'ok',findings:[],week_hours:0,rota_hours:0,fills:true,override_allowed:true}]});
  if(to.includes('/api/commands')){const {kind}=JSON.parse(init.body);
    return said(kind==='publication.changes.prepare'?{workspace:{id:'hidden',revision:2},changes:[],shifts:[duty],urgent_route:route}
      :{workspace:{id:'hidden',revision:3},change:made,changes:[made],validation,urgent_route:route});}
  return said({workspace:{id:'hidden',revision:3,validation},changes:[made],urgent_route:route});};
const sends=root=>root.querySelectorAll('button').find(b=>/^Send/.test(b.textContent));
for(const [count,must,stops] of [[0,[],false],[1,[problem],true],[undefined,[problem],true]]){
  validation={error_count:1,warning_count:0,...(count===undefined?{}:{stopping_count:count})};
  made={id:'c1',kind:'replace',status:'draft',shift_id:'sh-1',assignment_id:'as-A',person_id:'C',must_fix:must,findings:[{...problem,level:stops?'must':'could'}]};
  m.forgetChanges('pub-1');m.openChanges('pub-1',hooks);await settle();
  assert.equal(sends(document.querySelector('.pc-panel')).disabled,stops,`the list with ${count}`);
  m.forgetChanges('pub-1');
  const panel=document.createElement('section'),root=document.createElement('div');panel.append(root);main.replaceChildren(panel);
  made={...made,status:'withdrawn'};m.loadChanges(['pub-1'],()=>{});await settle();made={...made,status:'draft'};
  m.publishedSession({panel,body:root,close(){},tryClose(){},setHead(){},clean(){}},duty,'pub-1',hooks,person=>{
    const list=document.createElement('div');for(const p of duty.participants){const b=person?.(p);if(b)list.append(b);}return list;});await settle();
  root.querySelectorAll('button').find(b=>b.getAttribute('aria-label')==='Change Staff A on this session').click();await settle();
  document.body.querySelectorAll('[role="menuitem"]').find(n=>n.textContent==='Replace…').click();
  await until(()=>root.querySelectorAll('button').find(b=>b.getAttribute('aria-label')==='Assign Staff C'));
  assert.equal(root.querySelectorAll('button').find(b=>b.getAttribute('aria-label')==='Assign Staff C').disabled,true);
  root.querySelectorAll('button').find(b=>b.getAttribute('role')==='radio'&&b.textContent==='Not absent').click();
  root.querySelectorAll('button').find(b=>b.getAttribute('aria-label')==='Assign Staff C').click();await until(()=>sends(root));
  assert.match(root.textContent,/Rest is too short/);
  assert.equal(sends(root).disabled,stops,`the dialog with ${count}`);
  assert.equal(/fix these findings before sending/.test(root.textContent),stops);
}
""")


def test_what_stops_the_list_is_named_and_linked_also_when_it_is_nobody_of_the_change(client_modules):
    """Somebody else's leave stops the list: the page says who, when and by which rule, and opens their session (#4570)."""
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, r"""
Object.defineProperty(navigator,'onLine',{value:true,configurable:true});
const m=await mod('published_changes.js'),marks=await mod('issue_marker.js');
const duty=(id,person)=>({id,publication_id:'pub-1',start:'2026-10-12T08:00:00Z',end:'2026-10-12T12:00:00Z',location_id:'lo',service_ids:[],
  type_snapshot:{name:'Clinic',definition:{requirements:[]}},participants:[{id:'as-'+person,person_id:person,participation:'staff',start:'2026-10-12T08:00:00Z',end:'2026-10-12T12:00:00Z'}]});
const opened=[],hooks={zone:'UTC',name:id=>'Staff '+id,place:()=>'Room',sessions:()=>[duty('sh-1','A'),duty('sh-2','B')],sources:()=>[],redraw:()=>{},open:()=>{}};
marks.setIssueNav({go:i=>opened.push(i.shift),fixList:()=>{},canFix:()=>false});
const away={code:'UNAVAILABLE',severity:'error',level:'must',person_id:'B',person_name:'Staff B',message:'Away on this day',rule_id:'r1',rule_name:'Recorded leave',shift_id:'sh-2',starts_on:'2026-10-12'};
const staged={id:'c1',kind:'replace',status:'draft',shift_id:'sh-1',assignment_id:'as-A',person_id:'C',must_fix:[],findings:[]};
let stopping=[away];
globalThis.fetch=async()=>new Response(JSON.stringify({workspace:{id:'hidden',revision:3,validation:{error_count:1,stopping_count:stopping.length}},changes:[staged],
  stopping,urgent_route:{active:false,approver_count:0}}),{status:200,headers:{'content-type':'application/json'}});
m.openChanges('pub-1',hooks);await settle();
const panel=document.querySelector('.pc-panel'),box=panel.querySelector('[aria-label="What must be fixed before sending"]');
for(const words of [/Recorded leave or unavailability at this time/,/Staff B/,/Recorded leave/,/12 Oct/])assert.match(box.textContent,words);
assert.equal(panel.querySelectorAll('button').find(b=>/^Send/.test(b.textContent)).disabled,true);
box.querySelector('button.iss-go').click();assert.deepEqual(opened,['sh-2']);
stopping=[];m.forgetChanges('pub-1');m.openChanges('pub-1',hooks);await settle();
assert.equal(document.querySelector('[aria-label="What must be fixed before sending"]'),null);
""")


def test_the_approver_reads_each_replacement_outcome_by_issued_assignment(client_modules):
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, r"""
const m=await mod('published_changes.js');
const at={start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z'};
const before={...at,id:'issued',participants:[{id:'one',person_id:'b'},{id:'two',person_id:'a'}]};
const after={...at,id:'candidate',participants:[{id:'three',person_id:'c'},{id:'four',person_id:'d'}]};
const sick={kind:'replace',assignment_id:'two',records_absence:true,absence_reason:'sick'};
const handover={kind:'replace',assignment_id:'one',records_absence:false};
const words=(changes,name=id=>id.toUpperCase())=>m.changedSessions({sessions:[{before,after,changes}]},
  {zone:'UTC',name,place:()=>'Room'}).querySelector('li').textContent;
const mixed=words([sick,handover]);
assert.match(mixed,/A: Absence will be recorded · sick/);
assert.match(mixed,/B: No new absence will be recorded/);
const same=words([{...sick,assignment_id:'one'},sick]);
assert.match(same,/A: Absence will be recorded · sick/);
assert.match(same,/B: Absence will be recorded · sick/);
const hidden=words([{...sick,absence_reason:undefined},handover]);
assert.match(hidden,/A: Absence will be recorded/);
assert.doesNotMatch(hidden,/sick|other/);
const legacy=words([{...sick,assignment_id:undefined},{...handover,assignment_id:'stale'}]);
assert.match(legacy,/Absence will be recorded · sick/);
assert.doesNotMatch(legacy,/[AB]: /);
document.documentElement.lang='ar';
const tied=words([sick,handover],id=>id==='d'?'د':'نور');
assert.match(tied,/نور · 1: سيُسجّل الغياب · مرض/);
assert.match(tied,/نور · 2: لن يُسجّل غياب جديد/);
assert.match(tied,/نور · 2, نور · 1 → نور · 3, د/);
""")


def test_the_approver_reads_who_supervises_somebody_who_joins(client_modules):
    """Somebody takes a trainee's duty: whom they are named to there is part of what the approver decides."""
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, r"""
const m=await mod('published_changes.js');
const at={id:'sh-1',start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',location_id:'lo',type_snapshot:{name:'Clinic'}};
const seat=(person_id,supervisor_person_id=null)=>({person_id,supervisor_person_id});
const words=(was,now)=>m.changedSessions({sessions:[{before:{...at,participants:was},after:{...at,participants:now}}]},
  {zone:'UTC',name:id=>'Staff '+id,place:()=>'Room'}).querySelector('li').textContent;
const taken=words([seat('A'),seat('T','A')],[seat('A'),seat('X','A')]);
assert.match(taken,/Staff T → Staff X/);
assert.match(taken,/Staff X: supervised by Staff A/);
assert.doesNotMatch(words([seat('A')],[seat('B')]),/supervised/);
""")


def test_the_approver_reads_who_supervises_somebody_who_stays(client_modules):
    """A duty that goes to another supervisor changes two things: who has it, and whom the trainee is named to."""
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, r"""
const m=await mod('published_changes.js');
const at={id:'sh-1',start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',location_id:'lo',type_snapshot:{name:'Clinic'}};
const seat=(person_id,supervisor_person_id=null)=>({person_id,supervisor_person_id});
const words=(was,now)=>m.changedSessions({sessions:[{before:{...at,participants:was},after:{...at,participants:now}}]},
  {zone:'UTC',name:id=>'Staff '+id,place:()=>'Room'}).querySelector('li').textContent;
const both=words([seat('A'),seat('T','A')],[seat('B'),seat('T','B')]);
assert.match(both,/Staff A → Staff B/);
assert.match(both,/Staff T: supervised by Staff B, was Staff A/);
const link=words([seat('A'),seat('B'),seat('T','A')],[seat('A'),seat('B'),seat('T','B')]);
assert.match(link,/Supervision changed/);
assert.match(link,/Staff T: supervised by Staff B, was Staff A/);
assert.match(words([seat('A'),seat('T','A')],[seat('A'),seat('T')]),/Staff T: no named supervisor, was Staff A/);
assert.doesNotMatch(words([seat('A'),seat('T','A')],[seat('B'),seat('T','A')]),/supervis/);
// Who leads is part of it too.
const lead=(id,team_lead)=>({person_id:id,supervisor_person_id:null,team_lead});
assert.match(words([lead('A',true),lead('B',false)],[lead('C',false),lead('B',true)]),/Team lead: Staff B, was Staff A/);
assert.match(words([lead('A',true),lead('B',false)],[lead('A',false),lead('B',true)]),/Team lead changed/);
assert.match(words([lead('A',true),lead('B',false)],[lead('C',false),lead('B',false)]),/Team lead: nobody, was Staff A/);
assert.doesNotMatch(words([lead('A',true)],[lead('A',true),lead('B',false)]),/lead/i);
""")


SOMEBODY_STAYS = r"""
const m=await mod('published_changes.js');
const seat=(id,more={})=>({id:'as-'+id,person_id:id,participation:'staff',supervisor_person_id:null,team_lead:false,start:'2026-10-12T08:00:00Z',end:'2026-10-12T12:00:00Z',...more});
const duty={id:'sh-1',publication_id:'pub-1',start:'2026-10-12T08:00:00Z',end:'2026-10-12T12:00:00Z',location_id:'lo',service_ids:[],
  type_snapshot:{name:'Clinic',definition:{requirements:[]}},participants:[seat('A'),seat('B'),seat('T',{participation:'trainee',supervisor_person_id:'A'})]};
const hooks={zone:'UTC',name:id=>'Staff '+id,place:()=>'Room',sessions:()=>[duty],sources:()=>[],redraw:()=>{},open:()=>{}};
"""


def test_published_replacement_isolates_each_name_without_marking_the_command(client_modules):
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, SOMEBODY_STAYS + r"""
const names={A:'سلمى ١',B:'سالم ٢',C:'ليلى ٣',T:'علي ٤'};
hooks.name=id=>names[id];
duty.absence_reports=[{assignment_id:'as-A',person_id:'A',status:'approved'}];
const candidate={person_id:'C',display_name:names.C,status:'ok',findings:[],week_hours:0,rota_hours:0,fills:true,
  supervision:{proposal:{supervisor_person_id:'B'},choices:[]},
  handover:{supervision:[{person_id:'T',display_name:names.T,supervisor_person_id:'B',choices:[{person_id:'B',display_name:names.B}]}]}};
const reply=body=>new Response(JSON.stringify(body),{status:200,headers:{'content-type':'application/json'}});
let sent;
globalThis.fetch=async(url,init)=>{
  if(String(url).includes('fill-options'))return reply({candidates:[candidate]});
  const {kind,payload}=JSON.parse(init.body),urgent_route={active:false,approver_count:0};
  if(kind==='publication.changes.prepare')return reply({workspace:{id:'hidden',revision:2},changes:[],shifts:[duty],urgent_route});
  sent=payload;
  const change={...payload,id:'c1',status:'draft',role:'trainee',overtime_left:true,records_absence:false};
  return reply({change,changes:[change],workspace:{id:'hidden',revision:3},validation:{},urgent_route});};
const panel=document.createElement('section'),root=document.createElement('div');panel.append(root);main.replaceChildren(panel);
const open=()=>m.publishedSession({panel,body:root,setHead(){},clean(){}},duty,'pub-1',hooks,()=>document.createElement('div'));
const runs=selector=>root.querySelector(selector).querySelectorAll('bdi').map(n=>n.textContent).filter(text=>Object.values(names).includes(text));
open();
assert.deepEqual(runs('.notice'),[names.A]);
assert.equal(root.querySelector('.notice').getAttribute('role'),'note');
assert.equal(root.querySelector('.notice').textContent,names.A+' reported absent · needs cover');
root.querySelectorAll('button').find(b=>b.textContent==='Replace '+names.A+'…').click();
const assign=()=>root.querySelectorAll('button').find(b=>b.getAttribute('aria-label')==='Assign '+names.C);
await until(assign);assign().click();await until(()=>root.querySelector('.pc-told'));
assert.equal(sent.reason,names.C+' replaces '+names.A);
assert.equal(sent.absence_reason,undefined);
const was=()=>root.querySelector('.change-summary').querySelector('p').textContent;
assert.equal(was(),'Was'+names.A+' · No new absence will be recorded');
assert.deepEqual(runs('.change-summary'),[names.A,names.C,names.B,names.T,names.B]);
assert.ok(root.textContent.includes(names.C+' · Trainee · supervised by '+names.B+' · as ordinary work, it was overtime before'));
assert.deepEqual(runs('.pc-told'),[names.C,names.A,names.B,names.T]);
assert.equal(root.querySelector('.pc-told').textContent,names.C+', '+names.A+', '+names.B+' and '+names.T+' are told once it is approved.');
open();
assert.equal(was(),'Was'+names.A+' · No new absence will be recorded');
assert.deepEqual(runs('.change-summary'),[names.A,names.C]);
""")


def test_a_change_says_who_supervises_somebody_who_stays(client_modules):
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, SOMEBODY_STAYS + r"""
const flat=nodes=>nodes.map(n=>typeof n==='string'?n:n.textContent).join('');
const words=c=>{const {shown,said}=m.changeWhat({id:'c1',shift_id:'sh-1',status:'draft',...c},hooks,new Map([['sh-1',duty]]));
  assert.equal(flat(shown),said);  // drawn as said, and each name in its own <bdi>
  assert.deepEqual(shown.filter(n=>typeof n!=='string').map(n=>[n.tagName,n.textContent]),said.match(/Staff [A-Z]/g).map(name=>['BDI',name]));
  return said;};
const handed=id=>({team_lead_person_id:null,supervisors:[{trainee_person_id:'T',supervisor_person_id:id}]});
assert.equal(words({kind:'supervise',person_id:'T',supervisor_person_id:'B'}),'Staff T · supervised by Staff B');
assert.match(words({kind:'absence',assignment_id:'as-A',handover:handed('B')}),/^Staff A · absent.* · Staff T: supervised by Staff B$/);
assert.match(words({kind:'absence',assignment_id:'as-A',handover:handed(null)}),/Staff T: no named supervisor$/);
assert.doesNotMatch(words({kind:'absence',assignment_id:'as-B'}),/supervis|lead/i);
""")


def test_the_choice_of_a_supervisor_stands_at_the_trainee_and_beside_the_open_point(client_modules):
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, SOMEBODY_STAYS + r"""
let changes=[];const sent=[];
globalThis.fetch=async(url,init)=>{
  if(String(url).includes('/api/commands')){const asked=JSON.parse(init.body);sent.push(asked.payload);
    changes=[...changes,{id:'c2',status:'draft',...asked.payload,supervisor_person_id:'B'}];
    return new Response(JSON.stringify({change:changes.at(-1),changes,workspace:{id:'hidden',revision:3},validation:{},issues:{}}),{status:200,headers:{'content-type':'application/json'}});}
  return new Response(JSON.stringify({workspace:{id:'hidden',revision:2},changes,urgent_route:{active:false,approver_count:0}}),{status:200,headers:{'content-type':'application/json'}});};
const open=async()=>{m.forgetChanges('pub-1');m.loadChanges(['pub-1'],()=>{});await settle();
  const panel=document.createElement('section'),root=document.createElement('div');panel.append(root);main.replaceChildren(panel);
  m.publishedSession({panel,body:root,close(){},tryClose(){},setHead(){},clean(){}},duty,'pub-1',hooks,person=>{
    const list=document.createElement('div');for(const p of duty.participants){const b=person?.(p);if(b)list.append(b);}return list;});
  await settle();return root;};
const names=root=>root.querySelectorAll('button').map(b=>b.getAttribute('aria-label')||b.textContent);
const items=async(root,who)=>{root.querySelectorAll('button').find(b=>b.getAttribute('aria-label')===`Change Staff ${who} on this session`).click();await settle();
  const found=document.body.querySelectorAll('[role="menuitem"]').map(n=>n.textContent);dom.closeMenu?.();document.body.querySelectorAll('[role="menu"]').forEach(n=>n.remove());return found;};
let root=await open();
assert.ok(!names(root).some(n=>/Choose who supervises/.test(n)),'nothing is open: '+names(root));
assert.ok((await items(root,'T')).some(n=>n.includes('Change supervisor…')));
assert.ok(!(await items(root,'B')).some(n=>n.includes('Change supervisor…')),'only a trainee has a supervisor');
changes=[{id:'c1',kind:'absence',status:'draft',shift_id:'sh-1',assignment_id:'as-A',
  must_fix:[{code:'SUPERVISION_PAIRING',severity:'error',shift_id:'sh-1',person_id:'T',message:'A supervisor is needed'}]}];
root=await open();
const choose=root.querySelectorAll('button').find(b=>b.textContent.includes('Choose who supervises Staff T…'));
assert.ok(choose,names(root).join(' | '));
choose.click();await until(()=>sent.length);
assert.deepEqual([sent[0].kind,sent[0].person_id,sent[0].shift_id],['supervise','T','sh-1']);
""")


def test_the_names_stay_on_offer_until_the_absence_is_made(client_modules):
    """Two trainees, one place each: a choice fills in the other one, and both lists keep every name (#5095)."""
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, SOMEBODY_STAYS + r"""
const both=['B','C'].map(id=>({person_id:id,display_name:'Staff '+id})),sent=[];
const trainee=id=>seat(id,{participation:'trainee',supervisor_person_id:'A'});
const two={...duty,participants:[seat('A'),seat('B'),seat('C'),trainee('T'),trainee('U')]};
const handover={supervision:['T','U'].map(id=>({person_id:id,display_name:'Staff '+id,choices:both,supervisor_person_id:null})),pairs:[['B','C'],['C','B']]};
const reply=body=>new Response(JSON.stringify(body),{status:200,headers:{'content-type':'application/json'}});
globalThis.fetch=async(url,init)=>{
  if(String(url).includes('/api/commands')){const asked=JSON.parse(init.body);
    if(asked.kind==='publication.changes.prepare')return reply({workspace:{id:'hidden',revision:2},changes:[],shifts:[two]});
    sent.push(asked.payload);return reply({change:{id:'c1',status:'draft',...asked.payload,sessions:[]},changes:[],workspace:{id:'hidden',revision:3},validation:{},issues:{}});}
  if(String(url).includes('fill-options'))return reply({handover,candidates:[],slot:{}});
  return reply({workspace:null,changes:[],urgent_route:{active:false,approver_count:0}});};
const panel=document.createElement('section'),root=document.createElement('div');panel.append(root);main.replaceChildren(panel);
m.publishedSession({panel,body:root,close(){},tryClose(){},setHead(){},clean(){}},two,'pub-1',hooks,person=>{
  const list=document.createElement('div');for(const p of two.participants){const b=person?.(p);if(b)list.append(b);}return list;});
await settle();
root.querySelectorAll('button').find(b=>b.getAttribute('aria-label')==='Change Staff A on this session').click();await settle();
document.body.querySelectorAll('[role="menuitem"]').find(n=>n.textContent.includes('Mark absent · Sick')).click();
await until(()=>root.querySelectorAll('select').length===2);
const offered=()=>root.querySelectorAll('select').map(s=>s.querySelectorAll('option').map(o=>o.value).filter(Boolean));
const chosen=()=>root.querySelectorAll('select').map(s=>s.value);
const choose=(at,id)=>{const s=root.querySelectorAll('select')[at];s.value=id;s.dispatchEvent(new Event('change',{bubbles:true}));};
assert.deepEqual(offered(),[['B','C'],['B','C']]);
choose(0,'B');assert.deepEqual([offered(),chosen()],[[['B','C'],['B','C']],['B','C']]);
choose(1,'B');assert.deepEqual([offered(),chosen()],[[['B','C'],['B','C']],['C','B']]);
assert.ok(root.querySelectorAll('.wk-pick').length===2&&root.querySelectorAll('.wk-pick').every(n=>n.dataset.lookup===''),'choosing is no edit');
assert.equal(sent.length,0);
root.querySelectorAll('button').find(b=>b.textContent==='Mark absent').click();await until(()=>sent.length);
assert.deepEqual(sent[0].handover,{team_lead_person_id:null,supervisors:[{trainee_person_id:'T',supervisor_person_id:'C'},{trainee_person_id:'U',supervisor_person_id:'B'}]});
""")


def test_the_question_who_supervises_opens_also_when_the_page_is_drawn_again_meanwhile(client_modules):
    """The page replaces an open session panel at each redraw, but never one with a step in it. The question is no news of the list,
    so nothing is read again for it; refused for another reason, the panel is back with its button."""
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, SOMEBODY_STAYS + r"""
let answer,reads=0,draws=0,root;const sent=[];
const list={workspace:{id:'hidden',revision:2},changes:[{id:'c1',kind:'absence',status:'draft',shift_id:'sh-1',assignment_id:'as-A',
  must_fix:[{code:'SUPERVISION_PAIRING',severity:'error',shift_id:'sh-1',person_id:'T',message:'A supervisor is needed'}]}],urgent_route:{active:false,approver_count:0}};
const reply=(status,body)=>new Response(JSON.stringify(body),{status,headers:{'content-type':'application/json'}});
globalThis.fetch=async(url,init)=>{if(!String(url).includes('/api/commands')){reads++;return reply(200,list);}
  sent.push(JSON.parse(init.body).payload);answer=hold();return answer.promise;};
const draw=()=>{const panel=document.createElement('section');root=document.createElement('div');panel.append(root);main.replaceChildren(panel);
  m.publishedSession({panel,body:root,close(){},tryClose(){},setHead(){},clean(){}},duty,'pub-1',{...hooks,redraw},person=>{
    const list=document.createElement('div');for(const p of duty.participants){const b=person?.(p);if(b)list.append(b);}return list;});};
const redraw=()=>{draws++;if(!root.querySelector('.pc-step'))draw();};
const open=async()=>{draw();await settle();};
const word=b=>b.getAttribute('aria-label')||b.textContent,find=words=>root.querySelectorAll('button').find(b=>word(b)===words);
m.loadChanges(['pub-1'],()=>{});await settle();
const question=()=>reply(409,{error:{code:'SUPERVISOR_CHOICE_REQUIRED',message:'Several people may supervise here.',
  details:{choices:[{shift_id:'copy',person_id:'T',supervisor_person_ids:['B','C']}]}}});
const ways={'Choose who supervises Staff T…':async()=>find('Choose who supervises Staff T…').click(),
  'Change Staff T on this session':async()=>{find('Change Staff T on this session').click();await settle();
    document.body.querySelectorAll('[role="menuitem"]').find(n=>n.textContent.includes('Change supervisor…')).click();}};
for(const [from,press] of Object.entries(ways)){
  await open();let asked=sent.length;await press();await until(()=>sent.length>asked);
  redraw();const before=[reads,draws];answer.send(question());
  await until(()=>root.querySelector('select'));
  assert.deepEqual(root.querySelectorAll('option').map(o=>o.value).filter(Boolean),['B','C']);
  assert.deepEqual([reads,draws],before,from+': the list did not move on');
  // Refused because of a rule: the session is back, and the button to press again has the focus.
  await open();asked=sent.length;await press();await until(()=>sent.length>asked);
  answer.send(reply(422,{error:{code:'SUPERVISOR_SELECTION_INVALID',message:'Nobody else on this duty may supervise this person'}}));
  await until(()=>find(from));
  assert.equal(word(document.activeElement),from);
  assert.match(document.body.textContent,/Nobody else on this duty may supervise this person/);
  // Any other conflict is news: the list is read again.
  await open();asked=sent.length;const held=reads;await press();await until(()=>sent.length>asked);
  answer.send(reply(409,{error:{code:'CHANGE_IN_REVIEW',message:'Withdraw the submitted change before editing its sessions'}}));
  await until(()=>reads>held);await until(()=>find(from));
}
// Right after Undo the page is still reading: its answer comes between the press and the question.
const first=list.changes;list.changes=[...first,{id:'c2',kind:'supervise',status:'draft',shift_id:'sh-1',person_id:'T',supervisor_person_id:'B'}];
m.forgetChanges('pub-1');m.loadChanges(['pub-1'],()=>{});await settle();await open();
let asked=sent.length;find('Undo: Staff T · supervised by Staff B').click();await until(()=>sent.length>asked);
list.changes=first;answer.send(reply(200,{...list,validation:{},issues:{}}));
await until(()=>find('Choose who supervises Staff T…')&&!find('Undo: Staff T · supervised by Staff B'));
asked=sent.length;await ways['Choose who supervises Staff T…']();await until(()=>sent.length>asked);
redraw();answer.send(question());await until(()=>root.querySelector('select'));
""")


def test_an_ended_change_of_the_supervisor_says_what_it_was_for(client_modules):
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, SOMEBODY_STAYS + r"""
const box=m.endedChanges([{id:'c1',kind:'supervise',status:'withdrawn',shift_id:'sh-1',person_id:'T',supervisor_person_id:'B',
  sessions:[{id:'sh-1',start:duty.start,end:duty.end,before_person_ids:['A','B','T'],after_person_ids:['A','B','T']}],
  ended:{code:'supervisor_left',message:'Who was to supervise the trainee is no longer on this session',sessions:[]}}],hooks,()=>{});
assert.match(box.textContent,/Yours *Staff T · supervised by Staff B/);
assert.equal(box.querySelector('button').getAttribute('aria-label'),'Take this ended change off the list: Staff T · supervised by Staff B');
""")


def test_the_list_says_when_only_a_supervisor_is_missing(client_modules):
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, SOMEBODY_STAYS + r"""
Object.defineProperty(navigator,'onLine',{value:true,configurable:true});
let changes=[];const opened=[];
globalThis.fetch=async()=>new Response(JSON.stringify({workspace:{id:'hidden',revision:2},changes,urgent_route:{active:false,approver_count:0}}),{status:200,headers:{'content-type':'application/json'}});
const problem=code=>({code,severity:'error',shift_id:'sh-1',person_id:'T',message:'Something is missing'});
const absence=(...codes)=>({id:'c1',kind:'absence',status:'draft',shift_id:'sh-1',assignment_id:'as-A',must_fix:codes.map(problem)});
const list=async(...now)=>{changes=now;m.forgetChanges('pub-1');m.openChanges('pub-1',{...hooks,open:s=>opened.push(s.id)});await settle();
  return document.querySelector('.pc-panel');};
const button=(root,word)=>root.querySelectorAll('button').find(b=>b.textContent.includes(word));
let shown=await list(absence('SUPERVISION_PAIRING'));
assert.match(shown.textContent,/Choose a supervisor to send/);
assert.ok(!button(shown,'Find someone'));
button(shown,'Choose supervisor').click();assert.deepEqual(opened,['sh-1']);
shown=await list(absence('SUPERVISION_PAIRING','COVERAGE_GAP'));
assert.match(shown.textContent,/Fill the open place to send/);assert.ok(button(shown,'Find someone'));
shown=await list({id:'c2',kind:'supervise',status:'draft',shift_id:'sh-1',person_id:'T',supervisor_person_id:'B'});
assert.match(shown.textContent,/Supervisor.*Staff T · supervised by Staff B/);
""")


def test_the_approver_of_an_outdated_swap_reads_that_it_is_being_prepared_again(client_modules):
    """The same words beside the review and as the server's answer: never the advice to decline what comes back by itself."""
    from apps.api.services.swaps import BEING_PREPARED
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, r"""
const m=await mod('governance.js');
assert.equal(m.SWAP_BEING_PREPARED,%s);
""" % __import__('json').dumps(BEING_PREPARED))


def test_move_destinations_share_one_fresh_schedule_context(client_modules):
    """Exercise Schedule's actual hooks and Move action up to picker handoff and command arguments."""
    from tests.test_client_app_fragments import cut, node

    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    pc = (client_modules / 'published_changes.js').read_text(encoding='utf-8')
    api = (client_modules / 'published_changes_api.js').read_text(encoding='utf-8')
    hooks = '\n'.join([
        cut(app, r'\n(const merged = .*?\n\};)\n'),
        cut(app, r'\n\s*(const sctx = [^\n]+;)\n'),
        cut(app, r'\n\s*((?:const publishedName = [^\n]+;\s*)?const pubHooks = .*? : null;)\n'),
    ])
    action = '\n'.join([
        cut(pc, r'\n\s*(const others = \(\) => hooks.sessions\(\)[^\n]+;)\n'),
        cut(pc, r'\n\s*(function move\(p, anchor\).*?)(?=\n\s*const undo = async)'),
        cut(api, r'\n(const revisionOf = [^\n]+;)\n'),
        cut(api, r'\nexport (const makeChange = [^\n]+;)\n'),
    ])
    assert node(f"const base={json.dumps(client_modules.as_uri() + '/')};" + r"""
import assert from 'node:assert/strict';
const {formatDay,formatTime}=await import(base+'dom.js'),{shiftPlace}=await import(base+'schedule_item.js');
const {fullNameOf}=await import(base+'person_label.js'),{changeable}=await import(base+'change_sets.js');
Date.now=()=>Date.parse('2026-01-01T00:00Z');
const pub='issued',changing=true,s={id:'source',publication_id:pub},p={id:'assignment',person_id:'a'};
const duty=(id,extra={})=>({id,publication_id:pub,type_snapshot:{name:'Duty'},location_id:'l',service_ids:['v','v'],
  start:'2026-03-08T06:30Z',end:'2026-03-08T07:30Z',...extra});
const catalogues={people:[{id:'a',display_name:'First'},{id:'a',name:'Second'}],
  services:[{id:'v',name:'Earlier'},{id:'v',name:'Clinic'}],locations:[{id:'l',name:'Earlier'},{id:'l',name:'Room · Clinic'}]};
const layer={people:{a:{id:'a',name:'Layer'}},services:{v:{id:'v',name:'Layer clinic'}},
  locations:{l:{id:'l',name:'Layer room'}},shifts:[]};
let contexts,reads,opened,notice,sent,workspace=null;
const ctx=()=>{contexts++;return {};},rows=k=>{reads.push(k);return catalogues[k];};
function panel(source=null){
  const zoneNow='America/New_York';
""" + hooks + r"""
  const hooks=pubHooks,zone=hooks.zone,openPicker=(a,b,opts)=>{opened=opts;},notify=(...args)=>{notice=args;};
  const command=(...args)=>{sent=args;},press=cmd=>makeChange(pub,cmd,{workspace});
""" + action + r"""
  return ()=>{contexts=0;reads=[];opened=notice=sent=undefined;move(p,{parentElement:{}});};
}
const open=panel();
const spring={label:'Duty · Clinic · Room',group:'Sun 8 Mar',hint:'01:30–03:30'};
const foreign=duty('away',{publication_id:'other'});
for(const shifts of [[],[duty('source'),foreign,duty('gone',{cancelled:true}),duty('old',{rota_archived:true}),
  duty('ended',{end:'2026-01-01T00:00Z'})]]){
  layer.shifts=shifts;open();
  assert.equal(opened,undefined);assert.deepEqual(notice,['No other session in view to move to.','warning']);
}
panel({publication:{id:pub}})();
assert.deepEqual(opened.choices,[{value:'away',...spring}]);
layer.shifts=[duty('z'),duty('a',{publication_id:null,service_ids:['unknown'],location_id:'unknown',
  start:'2026-11-01T05:30Z',end:'2026-11-01T06:30Z'}),duty('b')];
open();
assert.equal(opened.label,'Move First to');
assert.deepEqual(opened.choices,[{value:'z',...spring},
  {value:'a',label:'Duty · Unavailable record',group:'Sun 1 Nov',hint:'01:30–01:30'},{value:'b',...spring}]);
for(workspace of [null,{revision:17}]){
  opened.onPick('a');
  assert.deepEqual(sent,['publication.change',{kind:'move',shift_id:'source',assignment_id:'assignment',
    target_shift_id:'a',reason:'First moved'},pub,workspace?.revision]);
}
catalogues.people=[];catalogues.services=[];catalogues.locations=[];
layer.shifts=[duty('night',{start:'2027-01-01T04:00Z',end:'2027-01-01T06:00Z'})];open();
assert.equal(opened.label,'Move Layer to');
assert.deepEqual(opened.choices,[{value:'night',label:'Duty · Layer clinic · Layer room',group:'Thu 31 Dec',hint:'23:00–01:00'}]);
layer.people={};catalogues.services=[{id:'v',name:'Updated'}];catalogues.locations=[{id:'l',name:'Updated'}];
layer.shifts=Array.from({length:201},(_,i)=>duty(String(i)));
for(let i=0;i<2;i++){
  open();
  assert.equal(opened.label,'Move Unavailable record to');
  assert.deepEqual(opened.choices,layer.shifts.map(({id})=>({value:id,...spring,label:'Duty · Updated'})));
  assert.equal(contexts,1);
  assert.deepEqual(reads.sort(),['locations','people','services']);
}
console.log(true);
""") is True


def test_an_ended_swap_shows_the_reason_it_was_recorded_with(client_modules):
    """Also one that ended because its first duty began: why nobody could approve it, if there is a reason."""
    from apps.api.services.swaps import NOT_READY, PERSON_UNAVAILABLE
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, r"""
const m=await mod('governance.js');
const next=(effective_status,action,reason)=>m.swapNext({kind:'exchange',confirmed_at:'2026-10-01T08:00:00Z',effective_status},undefined,
  [{action:'swap.offered',actor:'Staff A'},{action,reason}]);
assert.equal(next('expired','swap.expired',%s),%s);
assert.equal(next('withdrawn','swap.ended',%s),%s);
assert.match(m.swapNext({kind:'exchange',confirmed_at:'2026-10-01T08:00:00Z',effective_status:'expired'}),/Not approved before the first duty began/);
""" % tuple(__import__('json').dumps(words) for words in (NOT_READY, NOT_READY, PERSON_UNAVAILABLE, PERSON_UNAVAILABLE)))


def test_a_change_that_ended_shows_why_and_yours_beside_now(client_modules):
    """Another change was published first: the reason, what was prepared and who is on the session now."""
    from tests.test_client_set_password import SET_PASSWORD_DOM

    script = SET_PASSWORD_DOM + r"""
globalThis.HTMLAnchorElement = class extends N { constructor() { super('a'); } };
const at = {start: '2026-10-05T08:00:00Z', end: '2026-10-05T12:00:00Z'};
const over = {id: 'c1', kind: 'replace', status: 'withdrawn', shift_id: 's', person_id: 'p-3',
  sessions: [{id: 's', ...at, before_person_ids: ['p-1'], after_person_ids: ['p-3']}],
  ended: {code: 'person_left', message: 'The person it changes is no longer on this session', at: at.start,
    sessions: [{id: 's', ...at, person_ids: ['p-2']}]}};
const gone = {...over, id: 'c2', kind: 'cancel', ended: {...over.ended, code: 'removed', message: 'This session is no longer on the rota', sessions: []}};
const pc = await import(__PC_URI__);
const hooks = {zone: 'UTC', name: id => 'Staff ' + id.slice(-1), redraw() {}, sessions: () => [], sources: () => [], place: () => '', open() {}};
const dismissed = [];
const hours = {...over, id: 'c4', sessions: [over.sessions[0], {id: 't', ...at, before_person_ids: ['p-2'], after_person_ids: ['p-2']}]};
const box = pc.endedChanges([over, gone, hours], hooks, c => { dismissed.push(c.id); });
const rows = box.querySelectorAll('li').map ? box.querySelectorAll('li') : [...box.querySelectorAll('li')];
const drawn = n => [...n.querySelectorAll('bdi')].map(x => x.textContent);
console.log(JSON.stringify({rows: rows.map(r => r.textContent), names: rows.map(drawn),
  labels: rows.map(r => r.querySelector('button').getAttribute('aria-label')), none: pc.endedChanges([], hooks, () => {})}));
process.exit(0);
""".replace('__PC_URI__', json.dumps((client_modules / 'published_changes.js').as_uri()))
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    first, second, third = got['rows']
    assert 'The person it changes is no longer on this session' in first
    assert 'YoursStaff 1 → Staff 3' in first and 'NowStaff 2' in first
    assert 'This session is no longer on the rota' in second and 'NowRemoved' in second
    assert 'YoursStaff 1 → Staff 3 · Hours or other details' in third
    # Each name stands on its own, whatever letters it is written in; a label says the order in a word (#5122).
    assert got['names'] == [['Staff 1', 'Staff 3', 'Staff 2'], ['Staff 1', 'Staff 3'], ['Staff 1', 'Staff 3', 'Staff 2']]
    assert got['labels'][0] == 'Take this ended change off the list: Staff 1 to Staff 3'
    assert got['none'] == ''


def test_the_top_bar_counts_changes_that_ended_until_their_line_is_taken_away(client_modules):
    from tests.test_client_set_password import SET_PASSWORD_DOM

    script = SET_PASSWORD_DOM + r"""
globalThis.HTMLAnchorElement = class extends N { constructor() { super('a'); } };
const over = {id: 'c1', kind: 'replace', status: 'withdrawn', shift_id: 's', ended: {code: 'person_left', message: 'Gone', sessions: []}};
const lists = {'pub-both': [over, {id: 'c2', kind: 'add', shift_id: 's', status: 'draft'}], 'pub-over': [over],
  'pub-seen': [{...over, ended: {...over.ended, dismissed: true}}]};
globalThis.fetch = async path => new Response(JSON.stringify({workspace: null, urgent_route: {active: false, approver_count: 0},
  changes: lists[Object.keys(lists).find(pub => String(path).includes(pub))]}), {status: 200, headers: {'Content-Type': 'application/json'}});
const pc = await import(__PC_URI__);
const hooks = {zone: 'UTC', name: id => id, redraw() {}, sessions: () => [], sources: () => [], place: () => '', open() {}};
for (const pub of Object.keys(lists)) pc.loadChanges([pub], () => {});
await new Promise(done => setTimeout(done, 50));
console.log(JSON.stringify(Object.keys(lists).map(pub => pc.changesChip([pub], hooks)?.textContent ?? null)));
process.exit(0);
""".replace('__PC_URI__', json.dumps((client_modules / 'published_changes.js').as_uri()))
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == ['1 change · not sent · 1 ended', '1 ended', None]


def test_the_approver_sees_that_a_session_changed_after_its_change_was_prepared(client_modules):
    from tests.test_client_set_password import SET_PASSWORD_DOM

    script = SET_PASSWORD_DOM + r"""
globalThis.HTMLAnchorElement = class extends N { constructor() { super('a'); } };
const pc = await import(__PC_URI__);
const row = (id, changed) => ({before: {id, participants: [{person_id: 'p-2'}]}, after: {id, start: '2026-10-05T08:00:00Z',
  end: '2026-10-05T12:00:00Z', type_snapshot: {name: 'Clinic'}, participants: [{person_id: 'p-2'}, {person_id: 'p-3'}]},
  changes: [{kind: 'add', ...(changed ? {session_changed: true} : {})}]});
const box = pc.changedSessions({sessions: [row('s', true), row('t', false)]}, {zone: 'UTC', name: id => 'Staff ' + id.slice(-1), place: () => 'Room'});
console.log(JSON.stringify([...box.querySelectorAll('li')].map(r => r.textContent)));
process.exit(0);
""".replace('__PC_URI__', json.dumps((client_modules / 'published_changes.js').as_uri()))
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    changed, same = json.loads(out.stdout)
    assert 'Staff 3' in changed and 'Session changed since' in changed and 'Session changed since' not in same


FOLLOWS = r"""
const {ApiError}=await import(__API_URI__),pc=await import(__PC_URI__);
const at=(revision,...changes)=>({workspace:{id:'copy',revision},changes,urgent_route:{active:false,approver_count:0}});
const change=(id,kind='cancel',more={})=>({id,kind,shift_id:'s1',status:'draft',workspace_id:'copy',...more});
const live=changes=>window.dispatchEvent(Object.assign(new Event('live-changes'),{detail:changes}));
const count=()=>pc.stagedCoverage({coverage:[{shift_id:'s1',status:'covered'}]}).coverage[0].status;
const session={id:'s1',start:'2099-01-05T08:00:00Z',end:'2099-01-05T12:00:00Z',type_snapshot:{name:'Clinic'},participants:[{id:'a1',person_id:'Staff 01'}]};
const second={...session,id:'s2',participants:[{id:'a2',person_id:'Staff 02'}]};
const hooks={zone:'UTC',name:id=>id,place:()=>'Clinic A',sessions:()=>[session,second],sources:()=>[],redraw:()=>{},open:()=>{}};
/** The published session's panel on "Close the session", its reason typed; the answer presses its button. */
function closing(){
  const panel=document.createElement('div'),dock=document.createElement('div');panel.append(dock);document.body.append(panel);
  pc.publishedSession({body:dock,panel,setHead(){},clean(){}},session,'pub',hooks,()=>document.createElement('div'));
  dock.querySelectorAll('button').find(b=>b.textContent==='Close the session…').click();
  const form=dock.querySelector('form');dock.querySelector('input').value='Clinic moved';form.reportValidity=()=>true;
  const confirm=dock.querySelectorAll('button').find(b=>b.textContent==='Close session');
  return async()=>{form.dispatchEvent(new Event('submit',{cancelable:true}));
    while(confirm.disabled&&dock.querySelector('form'))await new Promise(r=>setTimeout(r,5));
    return {reason:dock.querySelector('input')?.value??null,said:dock.querySelector('.pc-failed')?.textContent??null};};
}
"""


def follows(client_modules, body):
    from tests.test_client_set_password import SET_PASSWORD_DOM
    script = (SET_PASSWORD_DOM + FOLLOWS + body + '\nprocess.exit(0);') \
        .replace('__PC_URI__', json.dumps((client_modules / 'published_changes.js').as_uri())) \
        .replace('__API_URI__', json.dumps((client_modules / 'api.js').as_uri()))
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_a_colleagues_change_is_read_and_drawn(client_modules):
    """A list read once is read again after somebody else's change names its publication or its working copy, also while
    it is being read; a change to another rota, or no change at all, reads nothing."""
    got = follows(client_modules, r"""
let answer=()=>({workspace:null,changes:[],urgent_route:{active:false,approver_count:0}}),reads=0,drawn=0;
globalThis.fetch=async()=>{reads++;return json(answer());};
const page=async()=>{pc.loadChanges(['pub'],()=>drawn++);await settle();return [reads,drawn,count()];};
const first=await page(),again=await page();
live([{scope:'publication',id:'other'},{scope:'workspace',id:'other'},{scope:'people',id:'pub'}]);const other=await page();
answer=()=>at(3,change('c1'));live([{scope:'publication',id:'pub'}]);const named=await page();
answer=()=>at(4);live([{scope:'workspace',id:'copy'}]);const copy=await page();
// Changed once more while the list is on its way.
answer=()=>{answer=()=>at(6,change('c2'));live([{scope:'publication',id:'pub'}]);return at(5);};live(null);const during=await page();
console.log(JSON.stringify({first,again,other,named,copy,during}));""")
    assert got == {'first': [1, 0, 'covered'], 'again': [1, 0, 'covered'], 'other': [1, 0, 'covered'],
                   'named': [2, 1, 'cancelled'], 'copy': [3, 2, 'covered'], 'during': [5, 3, 'cancelled']}


def test_a_late_read_never_replaces_a_newer_answer(client_modules):
    got = follows(client_modules, r"""
let late;globalThis.fetch=(path,o)=>o?.method==='POST'?Promise.resolve(json({...at(5,change('c1')),change:change('c1')})):new Promise(ok=>{late=data=>ok(json(data));});
pc.loadChanges(['pub'],()=>{});await settle();
await closing()();const newer=count();
late(at(4));await settle();
console.log(JSON.stringify([newer,count()]));""")
    assert got == ['cancelled', 'cancelled']


def test_a_refused_change_keeps_what_was_typed_and_shows_the_colleagues_change(client_modules):
    """Refused because the list moved on (409, or 428 when it was read empty): the list is read again, the reason stays,
    the colleague's change is named, and only the next press sends, with the revision now held."""
    got = follows(client_modules, r"""
const theirs=change('c2','absence',{shift_id:'s2',assignment_id:'a2'}),sent=[];
let answer={workspace:null,changes:[],urgent_route:{active:false,approver_count:0}},refuse=[428,'REVISION_REQUIRED'];
globalThis.fetch=async(path,o)=>{
  if(o?.method!=='POST')return json(answer);
  const c=JSON.parse(o.body);sent.push([c.payload.kind,c.payload.reason,c.expected_revision??null]);
  if(refuse)return new Response(JSON.stringify({error:{code:refuse[1],message:'refused'}}),{status:refuse[0],headers:{'Content-Type':'application/json'}});
  return json({...at(9,theirs,change('c3')),change:change('c3')});};
pc.loadChanges(['pub'],()=>{});await settle();
const press=closing();
answer=at(7,theirs);const first=await press(),once=sent.length;
refuse=[409,'STALE_REVISION'];answer=at(8,theirs);const next=await press();
refuse=null;const last=await press();
console.log(JSON.stringify({first,once,next,last,sent}));""")
    said = 'The session was not closed. The rota changed meanwhile. Check the changes, then try again.'
    assert got['first']['reason'] == 'Clinic moved' and got['once'] == 1
    assert got['first']['said'].startswith(said) and 'Staff 02 · absent' in got['first']['said']
    assert got['next'] == {'reason': 'Clinic moved', 'said': said}
    assert got['last']['reason'] is None
    assert got['sent'] == [['cancel', 'Clinic moved', None], ['cancel', 'Clinic moved', 7], ['cancel', 'Clinic moved', 8]]


def test_a_change_that_went_on_stays_marked_when_a_colleagues_change_arrives(client_modules):
    """The open list shows what went on, what ended and the colleague's change; a reason typed meanwhile is kept, also when
    the rota was published again before it was sent."""
    got = follows(client_modules, r"""
const base=N.prototype.matches;N.prototype.matches=function(s){return s==='h2'?this.tagName==='H2':base.call(this,s);};  // the small page reads a tag as letters only
const went=change('c1','absence',{assignment_id:'a1',session_changed:true,send_again:true});
const over=change('c2','add',{shift_id:'s2',status:'withdrawn',ended:{code:'person_joined',message:'Already on this session',sessions:[]}});
const theirs=change('c3','absence',{shift_id:'s2',assignment_id:'a2'});
let answer=at(3,went),drawn=0;
globalThis.fetch=async(path,o)=>o?.method==='POST'
  ?new Response(JSON.stringify({error:{code:'SUPERSEDED_BASE',message:'Open the current published rota'}}),{status:409,headers:{'Content-Type':'application/json'}}):json(answer);
const page=async()=>{pc.loadChanges(['pub'],()=>drawn++);await settle();return drawn;};
const chip=()=>pc.changesChip(['pub'],hooks)?.textContent;
await page();pc.openChanges('pub',hooks);await settle();
const list=()=>document.querySelector('.pc-panel').textContent,has=()=>['Session changed since','Send again','Staff 01 · absent','Staff 02 · absent','Already on this session'].map(words=>list().includes(words));
const press=closing(),before=[has(),chip()];
answer=at(4,went,over);live([{scope:'publication',id:'pub'}]);const only=[await page(),has(),chip()];
answer=at(5,went,over,theirs);live([{scope:'workspace',id:'copy'}]);const both=[await page(),has(),chip()];
const refused=await press();
console.log(JSON.stringify({before,only,both,refused}));""")
    assert got['before'] == [[True, True, True, False, False], '1 change · not sent']
    assert got['only'] == [2, [True, True, True, False, True], '1 change · not sent · 1 ended']  # an end alone is drawn too
    assert got['both'] == [3, [True, True, True, True, True], '2 changes · not sent · 1 ended']
    assert got['refused'] == {'reason': 'Clinic moved', 'said': 'The session was not closed. Open the current published rota'}
