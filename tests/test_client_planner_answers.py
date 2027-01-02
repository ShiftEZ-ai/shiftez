"""Session explanations share only the answers for the rota and inputs on screen."""
from tests.test_client_kept_lists import run

SETUP = r"""
const api=await at('api.js'),{whyTab,whyOne}=await at('planner_why.js'),{plannerPanels}=await at('planner_week.js');
globalThis.requestAnimationFrame=fn=>queueMicrotask(fn);
const shift={id:'s',start:'2099-01-05T08:00:00Z',end:'2099-01-05T12:00:00Z',
    type_snapshot:{name:'Morning'},participants:[{person_id:'p'}]};
const rota=(id='a',revision=1,inputs=1,availability=1)=>({workspace:{id,revision},shifts:[shift],
    current_input_revision:inputs,current_availability_revision:availability});
const ctx={me:{organisation:{timezone:'UTC'}},catalogues:{people:[{id:'p',display_name:'Pat'}]}};
const asks=[];
globalThis.fetch=(url,o)=>{
  const q=o.body?JSON.parse(o.body):null;
  return new Promise((resolve,reject)=>asks.push({q,reject,signal:o.signal,answer(name){
    resolve(json(q?{workspace_id:q.workspace_id,workspace_revision:q.expected_revision,
        sessions:q.shift_ids.map(shift_id=>({shift_id,rows:[{group:'assigned',person_id:'p',display_name:name,findings:[]}]}))}
      :{people:[],name}));
  }}));
};
const tab=(data,state={},redraw=()=>{})=>{
  const node=whyTab(ctx,data,data.shifts[0],data.shifts,state,{redraw,editable:()=>false,code:()=>''});
  document.body.append(node);return node;
};
const rules=data=>plannerPanels(ctx,data,{days:[]},{open(){}},new N('div'),new N('div')).rulesFor(shift);
const result=p=>p.then(r=>r.display_name??r.name,e=>e.code);
"""


def test_same_panel_switches_and_hover_share_only_identical_questions(client_modules):
    got = run(client_modules, SETUP + r"""
const data=rota(),state={};let panel;
const redraw=()=>{panel?.remove();panel=tab(data,state,redraw);};
redraw();
const choose=label=>panel.querySelectorAll('button').find(b=>b.textContent===label).click();
choose('A person');choose('This session');
const hover=result(whyOne(data,'s','p'));
asks.forEach((a,i)=>a.answer('Person'+i));await settle();
console.log(JSON.stringify([asks.map(a=>a.q),panel.textContent.includes('Person0'),await hover]));""")
    session = dict(workspace_id='a', expected_revision=1, shift_ids=['s'])
    assert got == [[session, dict(session, person_id='p', runner_up=True), dict(session, person_id='p')], True, 'Person2']


def test_forty_slow_sessions_share_across_redraws_and_their_own_revision_event(client_modules):
    got = run(client_modules, SETUP + r"""
const data=rota(),draw=()=>Array.from({length:40},(_,i)=>tab({...data,shifts:[{...shift,id:'s'+i}]}));
const first=draw(),second=draw();
asks.forEach((a,i)=>a.answer('P'+i));await settle();
const third=draw();await settle();
const names=panels=>panels.map(t=>t.querySelector('.why-row')?.querySelector('strong')?.textContent);
console.log(JSON.stringify([asks.length,...[first,second,third].map(names)]));""")
    assert got == [40, *[[f'P{i}' for i in range(40)]] * 3]


def test_new_revision_retires_answers_before_another_read_and_leaves_other_rotas_alone(client_modules):
    got = run(client_modules, SETUP + r"""
const a=rota(),b=rota('b'),old=tab(a),other=tab(b);
asks[1].answer('Other');await settle();
api.knowRevision('a',2);
asks[0].answer('Obsolete');await settle();
const current=tab(rota('a',2));asks.at(-1).answer('New');await settle();
const behind=tab(a),again=tab(rota('a',2)),unchanged=tab(b);await settle();
console.log(JSON.stringify([asks.length,old.textContent.includes('Obsolete'),behind.textContent.includes('Obsolete'),
    current.textContent.includes('New'),again.textContent.includes('New'),unchanged.textContent.includes('Other')]));""")
    assert got == [3, False, False, True, True, True]


def test_both_input_revisions_replace_why_and_pending_rules_for_the_same_url(client_modules):
    got = run(client_modules, SETUP + r"""
const ask=d=>[tab(d),result(rules(d))],a=ask(rota()),b=ask(rota('a',1,2)),c=ask(rota('a',1,2,2));
asks.slice().reverse().forEach((a,i)=>a.answer('Answer'+i));await settle();
const again=ask(rota('a',1,2,2));await settle();
console.log(JSON.stringify([asks.length,await Promise.all([a[1],b[1],c[1],again[1]]),
    [a,b,c,again].map(([t])=>t.textContent.includes('Answer1'))]));""")
    assert got == [6, ['STALE_INPUTS', 'STALE_INPUTS', 'Answer0', 'Answer0'], [False, False, True, True]]


def test_old_failure_and_retry_button_cannot_drop_a_replacement(client_modules):
    got = run(client_modules, SETUP + r"""
const data=rota(),failed=tab(data);asks[0].reject(new Error());await settle();
const retry=failed.querySelectorAll('button').find(b=>b.textContent==='Try again');
tab(data);api.clearSessionState();
const current=tab(data);asks[1].reject(new Error());asks[2].answer('Fresh');await settle();
retry.click();const again=tab(data);await settle();
console.log(JSON.stringify([asks.length,failed.textContent,current.textContent.includes('Fresh'),again.textContent.includes('Fresh')]));""")
    assert got[0] == 3 and got[2:] == [True, True]
    assert 'Connection lost' in got[1] and 'save' not in got[1].lower()


def test_dropped_why_is_a_timed_read_and_retry_is_shared(client_modules):
    got = run(client_modules, SETUP + r"""
const {readTimeout}=await at('loading.js'),limit=readTimeout('/api/planner/why');
let expire;const timer=globalThis.setTimeout;
globalThis.setTimeout=(fn,ms,...args)=>ms===limit?(expire=fn,0):timer(fn,ms,...args);
const data=rota(),ask=()=>result(whyOne(data,'s','p')),first=ask();
asks[0].signal?.addEventListener('abort',()=>asks[0].reject(new Error()));
if(expire)expire();else asks[0].reject(new Error());
const error=await first,a=ask(),b=ask();asks[1].answer('New');
console.log(JSON.stringify([error,asks.length,await a,await b]));""")
    assert got == ['READ_TIMEOUT', 2, 'New', 'New']


def test_rules_and_why_notice_each_others_newer_inputs_and_reset_together(client_modules):
    got = run(client_modules, SETUP + r"""
const old=tab(rota()),newer=rota('a',1,2),pending=result(rules(newer));
asks[0].answer('Old');await settle();
const newest=rota('a',1,2,2);tab(newest);asks[2]?.answer('Current');asks[1].answer('Old rules');await settle();
const behind=tab(newer),before=result(rules(newest));asks.at(-1).answer('Before');await settle();
api.clearSessionState();
const start=asks.length,fresh=tab(newest),after=result(rules(newest));asks.slice(start).forEach(a=>a.answer('After'));await settle();
console.log(JSON.stringify([asks.length,old.textContent.includes('Old'),await pending,behind.textContent.includes('Current'),
    await before,await after,fresh.textContent.includes('After')]));""")
    assert got == [6, False, 'STALE_INPUTS', False, 'Before', 'After', True]


def test_reopening_an_assignment_replaces_only_the_aborted_rules_read(client_modules):
    got = run(client_modules, SETUP + r"""
ResizeObserver.prototype.unobserve=()=>{};
ctx.permits=()=>true;ctx.catalogues.locations=[];shift.participants[0].id='assignment';
const data=rota(),mount=()=>{
  const p=plannerPanels(ctx,data,{days:['2099-01-05']},{code:()=>''},new N('div'),new N('div'));
  document.body.append(p.root);return p;
};
const first=mount();await settle();
first.openPanel({kind:'person',assignment:'assignment',shift:shift.id});await settle();
const hover=result(whyOne(data,'s','p'));
api.leavePage();first.root.remove();await settle();
api.leavePage();const reopened=mount(),shared=result(reopened.rulesFor(shift)),again=result(whyOne(data,'s','p'));
const sent=asks.length;
asks.slice(1).forEach(a=>a.answer(a.q?'Pat':'Fresh'));await settle();
// The old transport reports cancellation after the replacement has already answered.
asks[0].reject(new Error());await settle();
api.leavePage();reopened.root.remove();const returned=mount();await settle();
const shown=p=>p.root.textContent.includes('No active rule applies to this person here.');
console.log(JSON.stringify([sent,asks.length,asks[0].signal.aborted,asks[1].signal.aborted,
    await shared,await hover,await again,shown(reopened),shown(returned)]));""")
    assert got == [3, 3, True, False, 'Fresh', 'Pat', 'Pat', True, True]
