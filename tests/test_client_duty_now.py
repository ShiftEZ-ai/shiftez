"""Another planner saves a session in the same rota while one is being edited, moved, locked, closed or a person is taken off.

Every save of any session gives the rota a new version. A form goes on while its own sessions are as they were: what is
typed stays, the check runs again on the new version, and only a new finding waits for a press. A session that changed is
never overwritten unseen. The server compares the version it is sent in every case."""
import json
import re

import pytest

from packages.contracts import schemas as s
from tests.test_client_draft_move import run_node
from tests.test_client_read_recovery import run
from tests.test_client_supervisor_options import ACCOUNT, MOVE

# A rota other people can change: `rota` is what the server has now. `heard()` is the page reading it again by itself.
SERVED = r"""
let rota={status:'draft',revision:4,shifts:structuredClone(shifts)},reads=[],refuse=[],findings=()=>[],lost=false,onRead=()=>{};
const refusal=(code,status=409)=>new Response(JSON.stringify({error:{code,message:'Reload',details:{current_revision:rota.revision}}}),
  {status,headers:{'content-type':'application/json'}});
const elsewhere=globalThis.fetch;
globalThis.fetch=async(path,opts)=>{
  path=String(path);
  if(path.startsWith('/api/workspaces/w1')){
    reads.push(path);onRead(path);
    if(rota.status==='gone')return refusal('FORBIDDEN',403);
    const head={...workspace,revision:rota.revision,status:rota.status};
    if(path.includes('/parts?part=shifts')){
      const q=new URLSearchParams(path.split('?')[1]),items=rota.shifts.filter(s=>s.start.slice(0,10)>=q.get('start')&&s.start.slice(0,10)<q.get('end'));
      return json({revision:rota.revision,items,has_more:false,limit:100});
    }
    return json(path.includes('view=compact')?{workspace:head}:{workspace:head,shifts:rota.shifts});
  }
  if(path.endsWith('/api/planner/preview')){
    const q=JSON.parse(opts.body);previews.push(q);
    if(rota.status!=='draft')return refusal('WORKFLOW_STATE');
    if(q.expected_revision!==rota.revision)return refusal('STALE_REVISION');
    const found=findings();
    return json({...preview,source_fingerprint:'at-'+rota.revision,validation:{valid:!found.length,error_count:found.length,findings:found}});
  }
  if(path==='/api/commands'){
    const q=JSON.parse(opts.body);writes.push(q);issued.send();
    if(refuse.length)return refusal(refuse.shift());
    if(q.expected_revision!==rota.revision)return refusal('STALE_REVISION');
    if(lost)throw new TypeError('Failed to fetch');
    rota.revision++;
    return json({workspace:{...workspace,revision:rota.revision},shifts:[],removed_shift_ids:[]});
  }
  return elsewhere(path,opts);
};
const comes=[],come=()=>comes.forEach(run=>run()),listens=document.addEventListener;
document.addEventListener=(type,run,...how)=>{if(type==='visibilitychange')comes.push(run);listens?.call(document,type,run,...how);};
const elsewhereSaved=(change=()=>{})=>{change(rota.shifts);rota.revision++;};
const heard=async()=>{await api.request('/api/workspaces/w1?view=compact');await settle();};
const quiet=async()=>{await tick(50);await tick(900);await settle();};
// Live news of this rota as the page announces it, whatever the page does with it. It names no version.
const news=async(changes=[{scope:'workspace',id:'w1'}])=>{window.dispatchEvent(new CustomEvent('live-changes',{detail:changes}));await settle();};
"""

# One form of each kind with one value typed. `typed()` is that value, `duty` the session the form rests on.
FORM = MOVE + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
const moving=kind==='draft.move',adding=kind==='shift.create';
optionsAnswer=q=>moving?answer(q,{eligible_ids:['s1'],decisions:[decision('s1',true)]}):answer(q,{is_trainee:false,eligible_ids:[],decisions:[]});
if(!supervised)ctx.catalogues.assignment_types[0].definition={};
""" + SERVED + r"""
if(moving)moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');
else shiftForm(ctx,{workspace,shifts},adding?undefined:shifts[0],{shift:shifts[0]});
await settle();
const form=document.querySelectorAll('form').at(-1);
const field=moving?form.querySelector('textarea'):named(form,'Session end');
if(moving){if(supervised)change(named(form,'Named supervisor'),'s1');change(field,'Keep this reason');}
else{picker.setDateValue(field,'2026-10-05T11:30');field.dispatchEvent(new Event('change',{bubbles:true}));}
await settle();
const typed=()=>moving?field.value:picker.dateValue(field),before=typed(),duty=()=>rota.shifts.find(s=>s.id===shifts[0].id);
assert.ok(before);
const said=()=>form.textContent,shows=async words=>{await until(()=>words.test(said()));assert.match(said(),words);};
const sent=()=>writes.map(w=>w.expected_revision);
"""

KINDS = [('shift.update', True), ('shift.update', False), ('draft.move', True), ('draft.move', False), ('shift.create', False)]


def form(client_modules, kind, body, supervised=False):
    return run(client_modules, f"const kind='{kind}',supervised={json.dumps(supervised)};" + FORM + body)


@pytest.mark.parametrize('kind,supervised', KINDS)
def test_a_form_goes_on_when_another_session_was_saved(client_modules, kind, supervised):
    form(client_modules, kind, r"""
await quiet();assert.equal(previews.at(-1).expected_revision,4);
field.focus();
elsewhereSaved();await heard();
assert.equal(typed(),before);assert.equal(document.activeElement,field,'the focus stays');
assert.doesNotMatch(said(),/reopen/i);
await tick(30000);await quiet();
assert.equal(previews.at(-1).expected_revision,4,'news alone asks for no check');
assert.match(said(),/The rota changed\. This is checked again when you save/,'the check they had seen is gone, and why');
submit(form);await until(()=>!form.isConnected);
assert.deepEqual(previews.slice(-1).map(q=>q.expected_revision),[5],'checked at the new version before the save');
assert.deepEqual(sent(),[5]);assert.equal(writes[0].expected_fingerprint,'at-5');
assert.equal(form.isConnected,false);
""", supervised)


@pytest.mark.parametrize('kind,supervised', KINDS)
def test_a_plain_edit_still_saves_on_one_press_without_a_check_first(client_modules, kind, supervised):
    form(client_modules, kind, r"""
reads.length=0;  // opening the form asks who may lead
submit(form);await until(()=>!form.isConnected);
assert.deepEqual(sent(),[4]);assert.deepEqual(previews,[]);assert.deepEqual(reads,[],'the press asks nothing else');
assert.equal(form.isConnected,false);
""", supervised)


@pytest.mark.parametrize('kind,supervised', KINDS)
@pytest.mark.parametrize('checked', [True, False])
def test_a_press_the_rota_overtook_is_checked_and_sent_once_more(client_modules, kind, supervised, checked):
    form(client_modules, kind, f"const checked={json.dumps(checked)};" + r"""
if(checked)await quiet();
elsewhereSaved();submit(form);await until(()=>writes.length===2&&!form.isConnected);
assert.deepEqual(sent(),[4,5],'refused for certain, then once more');
assert.equal(previews.at(-1).expected_revision,5,'never saved at the new version without its check');
assert.equal(writes[1].expected_fingerprint,'at-5');
assert.deepEqual(writes[1].payload,writes[0].payload);
assert.equal(form.isConnected,false);
""", supervised)


@pytest.mark.parametrize('kind,supervised', KINDS)
@pytest.mark.parametrize('heard_first', [True, False])
def test_a_new_finding_is_shown_and_waits_for_a_press(client_modules, kind, supervised, heard_first):
    form(client_modules, kind, f"const heardFirst={json.dumps(heard_first)};" + r"""
if(adding)preview.impact={counts,changes:[{kind:'added',fields:[],before_id:null,after_id:'added',before:null,after:{...shifts[0],id:'added',participants:[]}}]};
await quiet();
elsewhereSaved();findings=()=>[{code:'REST',severity:'error',message:'Too little rest now.',shift_id:adding?'added':shifts[0].id,person_id:'p1'}];
// Heard: the press comes while the rota is being compared, before its new check could be seen.
if(heardFirst)void api.request('/api/workspaces/w1?view=compact');
submit(form);await shows(/Too little rest now/);
assert.equal(form.isConnected,true);assert.equal(typed(),before);
const refused=writes.length;assert.ok(refused<=1&&!sent().includes(5),'nothing is saved past an unseen finding');
submit(form);await until(()=>writes.length>refused);
assert.deepEqual(sent().slice(refused),[5]);assert.equal(writes.at(-1).expected_fingerprint,'at-5');
""", supervised)


STAFFING = ['COVERAGE_GAP', 'COVERAGE_TARGET', 'OPEN_EXTRA_COVER', 'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP', 'LEAD_GAP', 'MAXIMUM_PARTICIPANTS',
            'SURPLUS_COVER']


@pytest.mark.parametrize('kind,supervised', KINDS)
@pytest.mark.parametrize('checked', [True, False])
def test_what_others_did_to_the_staffing_of_their_sessions_asks_for_no_second_press(client_modules, kind, supervised, checked):
    """The check lists the findings of the whole rota. In a busy one that list differs at every save."""
    form(client_modules, kind, f"const checked={json.dumps(checked)},codes={json.dumps(STAFFING)};" + r"""
const theirs=(code,n)=>({code,severity:'error',message:'Another clinic, '+n,shift_id:'theirs-'+n,person_id:null,rule_id:null,detail:{required:2,available:n}});
findings=()=>codes.map(code=>theirs(code,0));if(checked)await quiet();
elsewhereSaved();findings=()=>codes.map(code=>theirs(code,1));
submit(form);await until(()=>!form.isConnected);assert.deepEqual(sent(),[4,5]);
""", supervised)


# p1 is on the session (and is the one who moves), s2 supervises. `after` lists who is on it with the change.
WAITS = {
    'the session itself': {'code': 'COVERAGE_GAP', 'shift_id': 'from'},
    'a person on it, elsewhere': {'code': 'MIN_REST', 'shift_id': 'theirs', 'person_id': 'p1'},
    'a person who joins it, elsewhere': {'code': 'MAX_HOURS', 'shift_id': 'theirs', 'person_id': 'joins'},
    'a person who is taken off, elsewhere': {'code': 'MAX_DUTIES', 'shift_id': 'theirs', 'person_id': 'leaves'},
    'a person, with no session': {'code': 'QUOTA', 'person_id': 'p1'},
    'the supervisor, elsewhere': {'code': 'SUPERVISOR_CAPACITY', 'shift_id': 'theirs', 'person_id': 's2'},
    'somebody the supervisor supervises elsewhere': {'code': 'SUPERVISION_PAIRING', 'shift_id': 'theirs', 'person_id': 'trainee-elsewhere'},
    'an overlap told on the other session': {'code': 'COVERAGE_GAP', 'shift_id': 'theirs', 'detail': {'overlap': {'other_shift_id': 'from'}}},
    'the rota as a whole': {'code': 'FAIR_SHARE'},
    'a rule without a person': {'code': 'COVERAGE_GAP', 'shift_id': 'theirs', 'rule_id': 'minimum-cover'},
    'cover shared between sessions': {'code': 'COVERAGE_GAP', 'shift_id': 'theirs', 'detail': {'affected_shift_ids': ['theirs', 'from']}},
    'a kind nobody knows yet': {'code': 'NEW_KIND', 'shift_id': 'theirs'},
}


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move'])
@pytest.mark.parametrize('severity', ['error', 'warning'])
@pytest.mark.parametrize('what', WAITS)
def test_a_new_finding_waits_for_a_press_unless_it_certainly_belongs_to_others(client_modules, kind, severity, what):
    """Whatever is in doubt is shown first, a must-fix as well as an advisory one."""
    finding = {'severity': severity, 'message': 'Newly found.', 'shift_id': None, 'person_id': None, 'rule_id': None, 'detail': {}, **WAITS[what]}
    form(client_modules, kind, f"const finding={json.dumps(finding)};" + r"""
const seats=(...ids)=>ids.map(id=>({...seat(id),id:'seat-'+id,person_id:id}));
preview.impact={counts,changes:[{kind:'changed',fields:['participants'],before_id:'from',after_id:'from',
  before:{...shifts[0],participants:seats('p1','s2','leaves')},after:{...shifts[0],participants:seats('p1','s2','joins')}}]};
await quiet();elsewhereSaved();findings=()=>[finding];
submit(form);await shows(/Newly found|Fewer people than the minimum/);await settle();assert.deepEqual(sent(),[4]);
submit(form);await until(()=>!form.isConnected);assert.deepEqual(sent(),[4,5]);
""")


def test_the_findings_that_may_pass_are_the_servers_own_staffing_kinds():
    """Each is worked out for one session (packages/domain/validation.py); a renamed one would silently wait or pass."""
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    listed = re.search(r"const OWN_STAFFING=new Set\(\[([^\]]*)\]\)", (root / 'apps/web/src/draft_impact.ts').read_text(encoding='utf-8'))
    assert sorted(re.findall(r"'([A-Z_]+)'", listed[1])) == sorted(STAFFING)
    server = (root / 'packages/domain/validation.py').read_text(encoding='utf-8')
    assert [code for code in STAFFING if not re.search(rf"['\"]{code}['\"]", server)] == []


CHANGES = {
    'start': "s.start='2026-10-05T07:00:00Z'", 'end': "s.end='2026-10-05T13:00:00Z'", 'assignment_type_id': "s.assignment_type_id='other'",
    'location_id': "s.location_id='elsewhere'", 'service_ids': "s.service_ids=['another']", 'cancelled': 's.cancelled=true',
    'locked': 's.locked=true', 'attributes': "s.attributes={room:'2'}", 'participants': 's.participants.pop()',
}


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move'])
@pytest.mark.parametrize('field', CHANGES)
@pytest.mark.parametrize('heard_first', [True, False])
def test_a_session_that_changed_stops_the_form_and_keeps_what_was_typed(client_modules, kind, field, heard_first):
    form(client_modules, kind, f"const heardFirst={json.dumps(heard_first)};" + r"""
const {DUTY_FIELDS}=await mod('duty_now.js');
elsewhereSaved(()=>{const s=duty();CHANGE;});
if(heardFirst)await heard();
submit(form);await shows(/Nothing of yours is saved yet/);
const stopped=()=>{
  assert.equal(form.isConnected,true);assert.equal(typed(),before);
  // Its own form asks line by line (test_client_duty_choice.py). Move, and a session closed or locked meanwhile, only stop.
  if(kind==='shift.update'&&!['cancelled','locked'].includes('WHICH'))assert.match(said(),/This session changed\. Nothing of yours is saved yet\..*Continue/);
  else assert.ok(said().includes('changed: '+DUTY_FIELDS['WHICH'].said),said());
  assert.match(said(),/Nothing of yours is saved yet/);
  assert.deepEqual(sent(),heardFirst?[]:[4]);
};
stopped();submit(form);calculate(form);await quiet();stopped();
""".replace('CHANGE;', CHANGES[field] + ';').replace('WHICH', field))


def test_the_target_of_a_move_counts_like_its_source(client_modules):
    form(client_modules, 'draft.move', r"""
elsewhereSaved(all=>{all.find(s=>s.id==='new').start='2026-10-05T07:00:00Z';});
await heard();submit(form);await shows(/changed: the start/);assert.deepEqual(writes,[]);assert.equal(typed(),before);
""")


def test_a_target_picked_after_the_rota_moved_on_is_compared_too(client_modules):
    """The list still shows the sessions as they were when Move opened."""
    form(client_modules, 'draft.move', r"""
elsewhereSaved(all=>{all.find(s=>s.id==='old').start='2026-10-05T07:00:00Z';});
await heard();await quiet();assert.doesNotMatch(said(),/reopen/i);
change(named(form,'Move to session'),'old');await settle();submit(form);await shows(/changed: the start/);assert.deepEqual(writes,[]);
""")


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move'])
def test_a_session_moved_far_away_is_found_and_a_removed_one_is_said_to_be_gone(client_modules, kind):
    form(client_modules, kind, r"""
elsewhereSaved(()=>{Object.assign(duty(),{start:'2026-10-20T08:00:00Z',end:'2026-10-20T12:00:00Z'});});
submit(form);await shows(moving?/changed: the start and the end/:/This session changed\..*Start.*End.*Continue/);assert.doesNotMatch(said(),/no longer in the rota/);
""")
    form(client_modules, kind, r"""
elsewhereSaved(all=>{all.splice(all.indexOf(duty()),1);});
await heard();await shows(moving?/no longer in the rota.*What you typed stays here to copy/:/no longer in the rota.*Copy what you typed/);assert.equal(typed(),before);
submit(form);await settle();assert.deepEqual(writes,[]);
""")


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move', 'shift.create'])
@pytest.mark.parametrize('why', ['submitted', 'gone'])
def test_a_rota_that_can_no_longer_be_edited_says_so_and_keeps_the_text(client_modules, kind, why):
    form(client_modules, kind, f"const why='{why}';" + r"""
rota.status=why;rota.revision++;
submit(form);await shows(why==='gone'?/Your access to this rota has changed/:/no longer a draft/);
assert.equal(typed(),before);assert.equal(form.isConnected,true);
const once=writes.length;assert.equal(once,1);
submit(form);calculate(form);await quiet();assert.equal(writes.length,once);
""")


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move', 'shift.create'])
def test_a_form_turned_away_after_a_refusal_has_sent_twice_and_no_more(client_modules, kind):
    form(client_modules, kind, r"""
await quiet();const serve=globalThis.fetch;
globalThis.fetch=async(path,opts)=>{const reply=await serve(path,opts);
  return path==='/api/commands'&&writes.length===2?new Response(JSON.stringify({error:{code:'CATALOGUE_BUSY',message:'The catalogue is busy. Try again.'}}),
    {status:503,headers:{'content-type':'application/json'}}):reply;};
elsewhereSaved();submit(form);await shows(/catalogue is busy/);await quiet();
assert.deepEqual(sent(),[4,5]);assert.equal(form.isConnected,true);assert.equal(typed(),before);
""")


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move', 'shift.create'])
def test_a_rota_that_keeps_changing_is_followed_three_times_then_waits_for_a_press(client_modules, kind):
    form(client_modules, kind, r"""
if(adding)await quiet();
let busy=true;
// Every reading finds one more change: the version read is out of date as soon as it is known.
onRead=path=>{if(busy&&path.includes('/parts?'))queueMicrotask(()=>{rota.revision++;api.knowRevision('w1',rota.revision);});};
elsewhereSaved();api.knowRevision('w1',rota.revision);await shows(/keeps changing/);
const asked=()=>reads.filter(p=>p.includes('/parts?')).length,tried=asked();
assert.equal(tried,3);
assert.match(said(),/keeps changing/);assert.doesNotMatch(said(),/Checking again/);
await quiet();await quiet();assert.equal(asked(),tried,'nothing more by itself');assert.deepEqual(writes,[]);
busy=false;form.querySelectorAll('button').find(b=>b.textContent==='Check again').click();
await settle();await quiet();
assert.doesNotMatch(said(),/keeps changing/);assert.equal(typed(),before);
submit(form);await issued.promise;await settle();assert.deepEqual(sent(),[rota.revision-1]);
""")


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move', 'shift.create'])
def test_a_rota_that_cannot_be_read_offers_another_try(client_modules, kind):
    form(client_modules, kind, r"""
if(adding)await quiet();
let down=true;const serve=globalThis.fetch;
globalThis.fetch=async(path,opts)=>down&&String(path).startsWith('/api/workspaces/w1')?fail():serve(path,opts);
elsewhereSaved();api.knowRevision('w1',rota.revision);
await until(()=>form.querySelectorAll('button').some(b=>b.textContent==='Check again'));
assert.doesNotMatch(said(),/Checking again|reopen/i);assert.equal(typed(),before);
down=false;form.querySelectorAll('button').find(b=>b.textContent==='Check again').click();
await settle();await quiet();submit(form);await issued.promise;await settle();
assert.deepEqual(sent(),[5]);
""")


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move', 'shift.create'])
def test_two_presses_while_the_rota_is_compared_send_one_save(client_modules, kind):
    form(client_modules, kind, r"""
await quiet();const slow=hold(),serve=globalThis.fetch;
globalThis.fetch=async(path,opts)=>{if(/view=compact|\/parts\?/.test(String(path)))await slow.promise;return serve(path,opts);};
elsewhereSaved();api.knowRevision('w1',5);await settle();
submit(form);submit(form);await settle();assert.deepEqual(writes,[],'the save waits for the answer');
slow.send();await until(()=>!form.isConnected);
assert.deepEqual(sent(),[5]);
""")


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move', 'shift.create'])
def test_values_edited_while_a_refused_save_is_followed_wait_for_their_own_press(client_modules, kind):
    form(client_modules, kind, r"""
await quiet();const slow=hold(),serve=globalThis.fetch;
globalThis.fetch=async(path,opts)=>{if(String(path).startsWith('/api/workspaces/w1'))await slow.promise;return serve(path,opts);};
elsewhereSaved();submit(form);await issued.promise;await settle();
if(moving)change(field,'Another reason');
else{picker.setDateValue(field,'2026-10-05T11:45');field.dispatchEvent(new Event('change',{bubbles:true}));}
const edited=typed();slow.send();await shows(/you edited this meanwhile/);
assert.deepEqual(sent(),[4]);assert.equal(typed(),edited);
submit(form);await until(()=>writes.length===2);assert.deepEqual(sent(),[4,5]);
""")


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move', 'shift.create'])
@pytest.mark.parametrize('pressed', [False, True])
def test_a_role_lost_while_the_rota_is_compared_sends_nothing_and_keeps_the_text(client_modules, kind, pressed):
    form(client_modules, kind, f"const pressed={json.dumps(pressed)};" + r"""
await quiet();const slow=hold(),serve=globalThis.fetch;
globalThis.fetch=async(path,opts)=>{if(String(path).startsWith('/api/workspaces/w1'))await slow.promise;return serve(path,opts);};
elsewhereSaved();api.knowRevision('w1',5);await settle();if(pressed)submit(form);await settle();
const checked=previews.length;ctx.me.roles=['staff'];slow.send();await until(()=>reads.length>0);await settle();await quiet();
submit(form);calculate(form);await quiet();
assert.deepEqual(writes,[]);assert.equal(previews.length,checked,'nothing is asked for an account without the role');
assert.equal(form.isConnected,true);assert.equal(typed(),before);
""")


def test_the_same_session_added_meanwhile_waits_for_a_press(client_modules):
    form(client_modules, 'shift.create', r"""
await quiet();
elsewhereSaved(all=>{all.push({...structuredClone(shifts[0]),id:'theirs',participants:[],end:'2026-10-05T11:30:00Z'});});
submit(form);await shows(/same session was added to the rota meanwhile/);assert.deepEqual(sent(),[4]);
submit(form);await until(()=>writes.length===2);assert.deepEqual(sent(),[4,5]);
""")


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move', 'shift.create'])
def test_every_value_a_form_sends_is_compared_or_named(client_modules, kind):
    """A value the form can change and the comparison does not know would let another planner's change be lost unseen."""
    form(client_modules, kind, r"""
const {DUTY_FIELDS,keep}=await mod('duty_now.js');
submit(form);await issued.promise;await settle();
const own={'shift.update':['workspace_id','shift_id'],'shift.create':['workspace_id'],
  'draft.move':['workspace_id','assignment_id','target_shift_id','supervisor_person_id','reason']}[kind];
const values=Object.keys(writes[0].payload).filter(k=>!own.includes(k));
if(moving)assert.deepEqual(values,[]);
else{
  assert.deepEqual(values.filter(k=>!DUTY_FIELDS[k]),[]);assert.ok(values.length>=7);
  for(const p of writes[0].payload.participants)assert.deepEqual(Object.keys(p).filter(k=>!(k in keep({}))),[]);
}
""")


def test_the_comparison_knows_every_field_of_the_contract(client_modules):
    """The forms are one sender. What a session save may carry at all is the contract's list."""
    got = run_node(client_modules, r"""
globalThis.window=Object.assign(globalThis.window||new EventTarget(),{setTimeout,clearTimeout});
const {DUTY_FIELDS,keep}=await import(PLANNER_WEEK.replace('planner_week','duty_now'));
console.log(JSON.stringify({session:Object.keys(DUTY_FIELDS),person:Object.keys(keep({}))}));process.exit(0);
""")
    # The reason of an override belongs to one press of Assign, not to the session that another planner may have changed.
    asked = set(s.ShiftEdit.model_fields) - {'workspace_id', 'shift_id', 'override_reason', 'override_assignment_id'}
    assert asked == set(s.ShiftInput.model_fields)
    assert asked <= set(got['session']) and set(s.ParticipantInput.model_fields) == set(got['person'])
    assert set(got['session']) - asked == {'cancelled', 'locked'}


ONE_PRESS = r"""
globalThis.window=Object.assign(globalThis.window||new EventTarget(),{setTimeout,clearTimeout});
const {removeAssignment}=await import(PLANNER_WEEK);const api=await import(PLANNER_WEEK.replace('planner_week','api'));
const s1={id:'s1',start:'2026-10-05T08:00:00Z',end:'2026-10-05T12:00:00Z',assignment_type_id:'t1',location_id:'l1',service_ids:['c1'],
  locked:false,attributes:{},type_snapshot:{name:'Duty'},participants:['p1','p2'].map(person_id=>({id:'a-'+person_id,person_id,
    start:'2026-10-05T08:00:00Z',end:'2026-10-05T12:00:00Z'}))};
const w={id:'w1',revision:4,status:'draft'};let rota={...w,shifts:[structuredClone(s1)]};const writes=[];let busy=false,always=false;
const answer=(v,status=200)=>new Response(JSON.stringify(v),{status,headers:{'content-type':'application/json'}});
globalThis.fetch=async(path,opts)=>{
  path=String(path);
  if(path==='/api/commands'){
    const q=JSON.parse(opts.body);writes.push(q);
    if(always||q.expected_revision!==rota.revision)return answer({error:{code:'STALE_REVISION',message:'Reload'}},409);
    if(busy)return answer({error:{code:'CATALOGUE_BUSY',message:'The catalogue is busy. Try again.'}},503);
    return answer({workspace:{...w,revision:q.expected_revision+1,validation:{error_count:0}},validation:{error_count:0},shifts:[]});
  }
  if(path.includes('/parts?'))return answer({revision:rota.revision,items:rota.shifts,has_more:false,limit:100});
  return answer({workspace:{...w,revision:rota.revision,status:rota.status},shifts:rota.shifts});
};
const press=async change=>{rota={...w,revision:5,shifts:[structuredClone(s1)]};writes.length=0;change?.(rota.shifts[0],rota);
  return removeAssignment(w,s1,'a-p1').then(()=>'saved',e=>e.message);};
const out={};
const go=async(name,change)=>{const said=await press(change);out[name]={said,sent:writes.map(q=>[q.expected_revision,q.payload.participants.map(p=>p.person_id)])};};
"""


def test_taking_a_person_off_is_sent_once_more_only_while_the_session_is_as_it_was(client_modules):
    got = run_node(client_modules, ONE_PRESS + r"""
await go('same');
await go('moved',s=>{s.start='2026-10-05T07:00:00Z';});
await go('already',s=>{s.participants.shift();});
await go('joined',s=>{s.participants.push({...s.participants[0],id:'a-p3',person_id:'p3'});});
await go('removed',(s,r)=>{r.shifts=[];});
await go('submitted',(s,r)=>{r.status='submitted';});
always=true;await go('busy');always=false;busy=true;await go('away');busy=false;
console.log(JSON.stringify(out));process.exit(0);
""")
    assert got['same'] == {'said': 'saved', 'sent': [[4, ['p2']], [5, ['p2']]]}
    refused = [[4, ['p2']]]
    assert got['moved']['sent'] == got['already']['sent'] == got['joined']['sent'] == got['removed']['sent'] == got['submitted']['sent'] == refused
    assert got['moved']['said'] == 'This session changed meanwhile: the start. Nobody was taken off. Look at it first, then try again.'
    assert got['already']['said'] == 'Already taken off by somebody else.'
    assert 'the people on it' in got['joined']['said']
    assert 'was removed from the rota meanwhile' in got['removed']['said']
    assert 'no longer a draft' in got['submitted']['said']
    # Refused for certain, then turned away: api.ts repeats only a sending whose own answer is still open.
    assert got['away']['sent'] == [[4, ['p2']], [5, ['p2']]] and 'busy' in got['away']['said']
    assert got['busy'] == {'said': 'The rota keeps changing. Nobody was taken off. Try again.', 'sent': [[4, ['p2']], [5, ['p2']]]}


def test_several_sessions_are_locked_together_or_not_at_all(client_modules):
    got = run_node(client_modules, ONE_PRESS + r"""
const {sendOnceMore}=await import(PLANNER_WEEK.replace('planner_week','duty_now'));
const two=[s1,{...structuredClone(s1),id:'s2'}];
const lock=async change=>{rota={...w,revision:5,shifts:structuredClone(two)};change?.(rota.shifts);const sent=[];
  const said=await sendOnceMore(w,two,'Nothing was locked',async at=>{sent.push(at.revision);
    if(at.revision!==rota.revision)throw new api.ApiError('STALE_REVISION','x',409);return 'locked';},
    changed=>changed.every(c=>c.fields.join()==='locked')?'Already locked by somebody else.':'').catch(e=>e.message);
  return {said,sent};};
console.log(JSON.stringify({same:await lock(),one:await lock(s=>{s[1].locked=true;}),both:await lock(s=>s.forEach(x=>{x.locked=true;})),
  unknown:await sendOnceMore(w,two,'Nothing was locked',async()=>{throw new api.UnconfirmedSave('shift.action',async()=>undefined);}).catch(e=>e.code)}));process.exit(0);
""")
    assert got['same'] == {'said': 'locked', 'sent': [4, 5]}
    assert got['one'] == {'said': 'One of these sessions changed meanwhile: its lock. Nothing was locked. Look at it first, then try again.', 'sent': [4]}
    assert got['both']['said'].startswith('Already locked') and got['both']['sent'] == [4]
    assert got['unknown'] == 'SAVE_UNCONFIRMED'


CLOSE = MOVE + ACCOUNT + SERVED + r"""
const {bulkImpactDialog}=await mod('planner_tools.js');
let after=0;bulkImpactDialog(ctx,{workspace,shifts},['from','new'],'cancel',()=>{after++;});await settle();
const form=document.querySelectorAll('form').at(-1),field=form.querySelector('textarea');change(field,'Room is flooded');await settle();
const look=()=>form.querySelectorAll('button').find(b=>b.textContent==='Calculate impact').click();
const sent=()=>writes.map(w=>w.expected_revision);
"""


def test_closing_sessions_keeps_the_reason_and_saves_the_impact_that_was_shown(client_modules):
    run(client_modules, CLOSE + r"""
submit(form);await settle();assert.deepEqual(writes,[]);assert.match(form.textContent,/Look at what this changes, then press again/);
preview.impact={counts:{added:0,removed:0,changed:1},changes:[{kind:'changed',fields:['cancelled'],before_id:'from',after_id:'from',before:shifts[0],
  after:{...shifts[0],cancelled:true,cancellation_reason:'Room is flooded'}}]};
look();await settle();
// Each session once, with only what differs; the reason stands in its own field.
await until(()=>form.querySelectorAll('.fx-what').length);assert.deepEqual(form.querySelectorAll('.fx-what').map(n=>n.textContent),['Closed']);
elsewhereSaved();submit(form);await until(()=>after===1);
assert.deepEqual(sent(),[4,5]);assert.equal(writes[1].payload.reason,'Room is flooded');assert.equal(after,1);
""")


def test_closing_sessions_whose_impact_changed_waits_for_a_press(client_modules):
    run(client_modules, CLOSE + r"""
look();await settle();elsewhereSaved();findings=()=>[{code:'GAP',severity:'error',message:'Nobody covers the ward now.',shift_id:'from'}];
submit(form);await until(()=>/Nobody covers the ward now/.test(form.textContent));
assert.match(form.textContent,/Nobody covers the ward now/);assert.equal(field.value,'Room is flooded');assert.deepEqual(sent(),[4]);
submit(form);await until(()=>after===1);assert.deepEqual(sent(),[4,5]);assert.equal(after,1);
""")


def test_every_way_the_server_sends_a_session_compares_as_the_same(h, client_modules):
    """The form opens on the schedule's reading or on a save's reply, and compares with the reading of a few days. A
    difference between them in form only would stop every form at every save."""
    people = h.seed['people']
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    participants = [{'person_id': people[0], 'start': start, 'end': end, 'fixed': True, 'participation': 'supervisor'},
                    {'person_id': people[1], 'start': start, 'end': end, 'overtime': True}]
    made = h.shift(h.workspace(), start, end, people=participants)
    sid, wid = made['shift_id'], made['workspace']['id']

    def readings(reply=None):
        found = [h.get('coordinator', f'/api/workspaces/{wid}?view=schedule')['shifts'], h.get('coordinator', f'/api/workspaces/{wid}')['shifts'],
                 h.get('coordinator', f'/api/workspaces/{wid}/parts?part=shifts&start=2026-10-03&end=2026-10-06&offset=0')['items']]
        rows = [next(s for s in shifts if s['id'] == sid) for shifts in found]
        return rows + [s for s in (reply or {}).get('shifts') or [] if s['id'] == sid]

    before = readings(made)
    other = h.shift(made['workspace'], '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
    assert other['workspace']['revision'] > made['workspace']['revision']
    after = readings()
    got = run_node(client_modules, f"""
globalThis.window=Object.assign(globalThis.window||new EventTarget(),{{setTimeout,clearTimeout}});
const {{changedFields,DUTY_FIELDS}}=await import(PLANNER_WEEK.replace('planner_week','duty_now'));
const before={json.dumps(before)},after={json.dumps(after)};
console.log(JSON.stringify({{changed:before.flatMap(was=>after.map(now=>changedFields(was,now))),people:DUTY_FIELDS.participants.read(before[0])}}));process.exit(0);
""")
    assert got['changed'] == [[]] * (len(before) * len(after))
    assert sorted((p['fixed'], p['overtime'], p['participation']) for p in got['people']) == [(False, True, 'staff'), (True, False, 'supervisor')]


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move', 'shift.create'])
def test_a_save_without_an_answer_is_never_followed_by_another_by_itself(client_modules, kind):
    """It may be stored, also once the person has typed on: its receipt decides, not a second sending."""
    form(client_modules, kind, r"""
await quiet();window.addEventListener('rota-save-checking',()=>{const end=Date.now()+api.CONFIRM_WINDOW_MS;Date.now=()=>end;},{once:true});
lost=true;submit(form);await shows(/confirm whether it saved/i);
if(moving)change(field,'Another reason');
else{picker.setDateValue(field,'2026-10-05T11:45');field.dispatchEvent(new Event('change',{bubbles:true}));}
const once=writes.length,edited=typed();lost=false;
elsewhereSaved();await heard();await shows(/The rota changed/);
submit(form);await settle();calculate(form);await quiet();
assert.equal(writes.length,once);assert.equal(typed(),edited);assert.equal(form.isConnected,true);
""")


ORDERS = {
    # The colleague's save lands while the form's own check is on its way: the check answers for the version before it.
    'while a check runs': r"""
const slow=hold(),serve=globalThis.fetch;let first=true;
globalThis.fetch=async(path,opts)=>{const reply=await serve(path,opts);if(String(path).endsWith('/preview')&&first){first=false;await slow.promise;}return reply;};
await tick(50);await tick(900);assert.equal(previews.length,1);
save();await news();slow.send();await settle();""",
    'before the form asks anything': r"""
save();await news();""",
    'during its first reading': r"""
const slow=hold(),serve=globalThis.fetch;let first=true;
globalThis.fetch=async(path,opts)=>{const reply=await serve(path,opts);if(String(path).includes('/parts?')&&first){first=false;await slow.promise;}return reply;};
await quiet();other();void news();await settle();save();await news();slow.send();await settle();""",
    'two pieces of news at once': r"""
await quiet();other();save();await Promise.all([news(),news()]);""",
    'named by a check that has ended': r"""
await quiet();save();await news([{scope:'workspace',id:'w1',job_id:'job'}]);""",
    'with nothing named': r"""
await quiet();save();await news(null);""",
    'after the connection was lost': r"""
await quiet();save();window.dispatchEvent(new Event('online'));await settle();""",
    'in a hidden tab, which comes back': r"""
await quiet();document.visibilityState='hidden';const asked=reads.length;save();await news();await tick(10000);
assert.equal(reads.length,asked,'a hidden tab asks nothing');
document.visibilityState='visible';come();await settle();""",
}


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move'])
@pytest.mark.parametrize('order', ORDERS)
def test_a_colleagues_save_of_the_same_session_is_never_missed(client_modules, kind, order):
    """While somebody types, the page puts live news aside, so nothing but the form itself will ask."""
    form(client_modules, kind, r"""
const save=()=>elsewhereSaved(()=>{duty().location_id='elsewhere';}),other=()=>elsewhereSaved();
field.focus();""" + ORDERS[order] + r"""
await shows(moving?/A session of this move changed: the location/:/This session changed\. Nothing of yours is saved yet\..*Location/);
assert.equal(typed(),before);assert.equal(document.activeElement,field,'the focus stays where the person types');
submit(form);await settle();assert.deepEqual(writes,[]);
""")


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move'])
def test_an_edit_under_way_when_the_news_comes_still_gets_its_check(client_modules, kind):
    form(client_modules, kind, r"""
await quiet();
if(moving)change(field,'Another reason');
else{picker.setDateValue(field,'2026-10-05T11:45');field.dispatchEvent(new Event('change',{bubbles:true}));}
elsewhereSaved();await news();await quiet();
assert.equal(previews.at(-1).expected_revision,5,'asked for by the edit, at the new version');assert.match(said(),/Not saved yet/);
""")


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move'])
def test_news_that_never_comes_is_caught_by_the_save(client_modules, kind):
    form(client_modules, kind, r"""
await quiet();elsewhereSaved(()=>{duty().location_id='elsewhere';});
submit(form);await shows(moving?/A session of this move changed: the location/:/This session changed\..*Location/);
assert.deepEqual(sent(),[4],'refused by the server, and not sent again');assert.equal(typed(),before);
""")


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move'])
def test_any_answer_that_names_a_newer_version_counts(client_modules, kind):
    """No news at all, but the answer to who may lead was given at the next version."""
    form(client_modules, kind, r"""
await quiet();elsewhereSaved(()=>{duty().location_id='elsewhere';});
const serve=globalThis.fetch;
globalThis.fetch=async(path,opts)=>String(path).endsWith('/lead-context')?json({workspace_revision:rota.revision,input_revision:1,context_hash:'x',segments:[],people:[]}):serve(path,opts);
await api.request('/api/workspaces/w1/lead-context',{method:'POST',question:true,body:'{}'});
await shows(moving?/A session of this move changed: the location/:/This session changed\..*Location/);assert.deepEqual(writes,[]);
""")


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move', 'shift.create'])
def test_news_costs_a_small_reading_and_changes_nothing_on_screen(client_modules, kind):
    form(client_modules, kind, r"""
await quiet();const screen=said(),asked=reads.length,checks=previews.length;field.focus();
await news();
// The sessions of its days carry the version. A new session has none of its own, so it asks for the rota's stage as well.
const small=reads.slice(asked).map(p=>p.includes('/parts?')?'days':'stage');
assert.deepEqual(small,adding?['stage','days']:['days']);
assert.equal(said(),screen,'the rota had not moved');assert.equal(previews.length,checks);assert.equal(document.activeElement,field);
await news([{scope:'workspace',id:'another'}]);await news([{scope:'people',id:null}]);
assert.equal(reads.length,asked+small.length,'news of anything else asks nothing');
""")


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move'])
def test_ten_saves_of_others_are_folded_into_few_requests(client_modules, kind):
    """One small reading at once, then every ten seconds at most. The check, by far the costliest answer, waits for the save."""
    form(client_modules, kind, r"""
await quiet();const asked=reads.length,checks=previews.length;let now=Date.now();Date.now=()=>now;
for(let i=0;i<10;i++){
  elsewhereSaved();await news();await news([{scope:'workspace',id:'w1',job_id:'check-'+i}]);
  now+=6000;if(i%2)await tick(10000);await tick(30000);await tick(900);await settle();
}
await tick(10000);now+=30000;await tick(30000);await tick(900);await settle();
const count=part=>reads.slice(asked).filter(p=>p.includes(part)).length,costly=previews.length-checks;
const counted=JSON.stringify({days:count('/parts?'),stage:count('view=compact'),lead:count('/lead-context'),supervisors:options.length,checks:costly});
assert.ok(count('/parts?')<=6,counted);assert.deepEqual([count('view=compact'),count('/lead-context'),costly],[0,0,0],counted);
submit(form);await until(()=>!form.isConnected);assert.deepEqual(sent(),[14]);
assert.deepEqual(previews.slice(checks).map(q=>q.expected_revision),[14],'one check, of the newest version, before the save');
""")


@pytest.mark.parametrize('typing', [True, False])
def test_the_question_never_takes_the_focus_from_somebody_who_types(client_modules, typing):
    form(client_modules, 'shift.update', f"const typing={json.dumps(typing)};" + r"""
await quiet();if(typing)field.focus();else document.activeElement=document.body;
elsewhereSaved(()=>{duty().location_id='elsewhere';});await news();await shows(/This session changed\..*Location/);
const title=form.children[0].querySelector('h3');
assert.equal(document.activeElement,typing?field:title);assert.equal(typed(),before);
""")


@pytest.mark.parametrize('kind,supervised', KINDS)
def test_following_the_rota_adds_no_listener(client_modules, kind, supervised):
    """A form is open for a long time and hears many saves."""
    form(client_modules, kind, r"""
const {getEventListeners}=await import('node:events');
const names=['supervisors-stale','credentials-changed','supervisors-ready','participants-changed','rota-moved','rota-followed','session-stopped','input','change'];
const heard_=['rota-revision','reads-forgotten','session-expired','rota-saved'];
const count=()=>[...names.map(n=>getEventListeners(form,n).length),...heard_.map(n=>getEventListeners(window,n).length)];
await quiet();const first=count();
let now=Date.now();Date.now=()=>now;
for(let i=0;i<12;i++){elsewhereSaved();await heard();now+=31000;await tick(30000);await quiet();}
assert.equal(reads.filter(p=>p.includes('/parts?')).length,12,'each of them was followed');
assert.deepEqual(count(),first);
""", supervised)
