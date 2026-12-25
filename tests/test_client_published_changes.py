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


def test_a_change_names_the_new_persons_role_unless_they_are_staff(client_modules):
    assert run(client_modules, "['trainee','supervisor','staff',null].map(role=>m.roleWords({role},id=>id)).concat(m.roleWords(undefined,id=>id))") == \
        [' · Trainee', ' · Supervisor', '', '', '']
    assert run(client_modules, "m.roleWords({role:'trainee',supervisor_person_id:'s1'},id=>id.toUpperCase())") == ' · Trainee · supervised by S1'
    assert run(client_modules, "m.roleWords({role:'staff',overtime_left:true},id=>id)") == ' · as ordinary work, it was overtime before'


def test_a_chosen_supervisor_goes_with_the_trainee_and_the_question_is_gone(client_modules):
    trainee = {'status': 'warn', 'findings': [{'code': 'SUPERVISOR_CHOICE_REQUIRED'}], 'supervision': {'choice_required': True,
        'proposal': None, 'choices': [{'supervisor_person_id': s, 'proposal': {'supervisor_person_id': s}} for s in ('s1', 's2')]}}
    body = f"(()=>{{const c={json.dumps(trainee)};m.withSupervisor(c,'s2');return [c.status,c.findings,c.supervision.proposal.supervisor_person_id];}})()"
    assert run(client_modules, body) == ['ok', [], 's2']
    trainee['findings'].append({'code': 'MAX_HOURS'})
    body = f"(()=>{{const c={json.dumps(trainee)};m.withSupervisor(c,'nobody');const was=c.status;m.withSupervisor(c,'s1');return [was,c.status,c.findings.length];}})()"
    assert run(client_modules, body) == ['warn', 'warn', 1]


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
