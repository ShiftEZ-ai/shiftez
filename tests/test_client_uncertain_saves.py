"""A save that ended without an answer and names no rota, as a rule proposal (issue 4637): its own receipt ends the doubt,
before anything is sent again. The real compiled client in Node."""
import json

import pytest

from .test_client_app_fragments import cut, health_listener
from .test_client_command_confirm import run as confirm
from .test_client_form_first_receipt import form
from .test_client_submit_save_hold import CHECK_FRAGMENT, CHECK_STUBS, run_api

# The answers of test_client_command_confirm's server: 'drop' stores the command and loses the answer, 'html502' never reaches it.
PROPOSE = r"""
const proposal=()=>m.command('rule.propose',{catalogue_id:'duties_per_week',lines:[],reason:'Synthetic'}).then(()=>'saved',e=>e.code);
const later=ms=>new Promise(done=>setTimeout(done,ms)),held=()=>[m.ownUnconfirmedNow(),m.stepSaveBlock('A')?.kind??null,m.failureStands(0)];
const last=()=>events.at(-1);
"""


def test_a_stored_proposal_is_settled_by_its_receipt_and_nothing_is_sent(client_modules):
    got = confirm(client_modules, "()=>'drop'", PROPOSE + r"""
const code=await proposal(),before=held(),sends=keys.length,had=receipts.length;
const found=await m.settleUnconfirmed(),after=held();
const again=await m.settleUnconfirmed();
console.log(JSON.stringify({code,before,found,after,again,last:last(),more:keys.length-sends,writes:committed.size,
  asked:receipts.slice(had).map(k=>k===keys[0]),kept:sessionStorage.getItem(neutral)}));""")
    assert got == {'code': 'SAVE_UNCONFIRMED', 'before': [True, 'unconfirmed', True], 'found': {'saved': 1, 'unsaved': 0},
                   'after': [False, None, False], 'again': {'saved': 0, 'unsaved': 0},
                   'last': {'t': 'rota-saved', 'replayed': True}, 'more': 0, 'writes': 1, 'asked': [True], 'kept': None}


def test_no_receipt_means_not_saved_only_once_the_server_can_no_longer_store_it(client_modules):
    """The last sending may still be running on the server, so "no receipt" is no answer yet. Later it is one. The same
    command pressed again keeps its key all the same."""
    got = confirm(client_modules, "()=>'html502'", PROPOSE + r"""
const code=await proposal(),early=await m.settleUnconfirmed(),still=held();
await later(m.SAVE_TIMEOUT_MS);const late=await m.settleUnconfirmed(),after=held().slice(0,2),said=last();
answer=()=>'ok';const pressed=await proposal();
console.log(JSON.stringify({code,early,still,late,after,said,pressed,keys:new Set(keys).size,writes:committed.size}));""")
    assert got == {'code': 'SAVE_UNCONFIRMED', 'early': {'saved': 0, 'unsaved': 0}, 'still': [True, 'unconfirmed', True],
                   'late': {'saved': 0, 'unsaved': 1}, 'after': [False, None],
                   'said': {'t': 'rota-save-failed', 'code': 'SAVE_UNCONFIRMED'}, 'pressed': 'saved', 'keys': 1, 'writes': 1}


def test_a_save_bound_to_a_revision_keeps_its_key_after_its_receipt_was_found(client_modules):
    """An open session form may press the very same command again: the server answers it with the same receipt."""
    got = confirm(client_modules, "()=>'drop'", PROPOSE + r"""
const first=await assign(m),found=await m.settleUnconfirmed(),after=held();answer=()=>'ok';const again=await assign(m);
console.log(JSON.stringify({first:first.code,found,after,again:!!again.ok,keys:new Set(keys).size,writes:committed.size,kept:sessionStorage.getItem(neutral)}));""")
    assert got == {'first': 'SAVE_UNCONFIRMED', 'found': {'saved': 1, 'unsaved': 0}, 'after': [False, None, False],
                   'again': True, 'keys': 1, 'writes': 1, 'kept': None}


def test_a_receipt_that_cannot_be_read_settles_only_the_others(client_modules):
    got = confirm(client_modules, "()=>'drop'", PROPOSE + r"""
await proposal();await m.command('policy.create',{name:'Synthetic'}).catch(()=>{});await later(m.SAVE_TIMEOUT_MS);
const serve=globalThis.fetch;let down=true;
globalThis.fetch=async(path,options)=>down&&String(path)==='/api/commands/'+keys[0]
  ?new Response('{}',{status:503,headers:{'Content-Type':'application/json'}}):serve(path,options);
const some=await m.settleUnconfirmed(),still=held().slice(0,2);down=false;
const rest=await m.settleUnconfirmed();
console.log(JSON.stringify({some,still,rest,after:held(),writes:committed.size}));""")
    assert got == {'some': {'saved': 1, 'unsaved': 0}, 'still': [True, 'unconfirmed'], 'rest': {'saved': 1, 'unsaved': 0},
                   'after': [False, None, False], 'writes': 2}


def test_a_signed_out_account_leaves_no_question_to_the_next_one(client_modules):
    got = confirm(client_modules, "()=>'drop'", PROPOSE + r"""
await proposal();const had=receipts.length;m.clearSessionState();
console.log(JSON.stringify({found:await m.settleUnconfirmed(),asked:receipts.length-had,held:m.ownUnconfirmedNow()}));""")
    assert got == {'found': {'saved': 0, 'unsaved': 0}, 'asked': 0, 'held': False}


def test_the_same_form_never_sends_a_save_again_that_was_found_meanwhile(client_modules):
    """The page asked while the form was still open. Its next press, with the same values, is that same save."""
    form(client_modules, 'policy.create', r"""
let tries=0;answer=()=>{if(!tries++)throw new TypeError('Answer lost');return unknown();};
change(reason,'First');submit(form);await until(()=>api.confirmingNow());window.dispatchEvent(new Event('online'));
await until(()=>!saveButton.hasAttribute('aria-busy'));
assert.equal(sent.length,2);assert.equal(sent[0].key,sent[1].key);assert.ok(api.ownUnconfirmedNow());
answer=saved;receipt=found;await api.settleUnconfirmed();
assert.ok(!api.ownUnconfirmedNow());assert.deepEqual(said,[[kind,sent[0].key]]);const questions=asked.length;
await press();assert.equal(sent.length,2,'no second proposal');assert.equal(asked.length,questions);
assert.match(words(),STORED);assert.doesNotMatch(words(),CHANGED);assert.equal(said.length,1);
""")


@pytest.mark.parametrize('first', ['page', 'form'])
def test_the_page_and_an_open_form_ask_one_question_and_announce_the_save_once(client_modules, first):
    """Asked twice, the form could go on waiting for its own answer although the page already had one."""
    got = confirm(client_modules, "()=>'drop'", f'const first={json.dumps(first)};' + PROPOSE + r"""
const error=await m.command('rule.propose',{catalogue_id:'x',lines:[],reason:'Synthetic'}).catch(e=>e),had=receipts.length;
const page=()=>m.settleUnconfirmed(),form=()=>m.savedAfterAll(error);
const both=first==='page'?[page(),form()]:[form(),page()];await Promise.all(both);
console.log(JSON.stringify({form:await both[first==='page'?1:0],asked:receipts.length-had,said:events.filter(e=>e.t==='rota-saved').length,
  held:m.ownUnconfirmedNow()}));""")
    assert got == {'form': True, 'asked': 1, 'said': 1, 'held': False}


PAGE = r"""
const J=(o,s=200)=>new Response(JSON.stringify(o),{status:s,headers:{'Content-Type':'application/json','X-Session-Id':'s1'}});
const stored=new Map(),sent=[],asked=[];
globalThis.fetch=async(path,o)=>{
  if(String(path).startsWith('/api/commands/')){const key=decodeURIComponent(String(path).slice(14));asked.push(key);
    return stored.has(key)?J({status:'committed',result:stored.get(key)}):J({error:{code:'RECEIPT_NOT_FOUND',message:'None'}},404);}
  if(path!=='/api/commands')return J({identity_id:'me'});
  const key=new Headers(o.headers).get('Idempotency-Key');sent.push(key);
  stored.set(key,{record:{id:'p1',revision:1}});throw new TypeError('Answer lost');
};
virtualClock=true;const proposalError=await api.command('rule.propose',{catalogue_id:'x',lines:[],reason:'Synthetic'}).catch(e=>e);virtualClock=false;
const code=proposalError.code;
const held=()=>[api.ownUnconfirmedNow('X'),api.ownUnconfirmedNow('W'),api.ownUnconfirmedNow()];
"""


def test_check_the_rota_ends_the_doubt_about_a_proposal_for_every_rota(client_modules):
    """It read the rota in view, which knows nothing of a proposal: every other rota stayed held, and the page went on
    asking before it was left."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = run_api(client_modules, PAGE + CHECK_STUBS + "let saveErrorIn=null;\n" + cut(source, CHECK_FRAGMENT) + r"""
saveError='Couldn’t confirm';saveUnconfirmed=true;const before=held(),sends=sent.length;
await checkRotaAfterUnconfirmed();
console.log(JSON.stringify({code,before,after:held(),footer:[saveError,saveUnconfirmed],more:sent.length-sends,asked:asked.map(k=>k===sent[0])}));""")
    assert got == {'code': 'SAVE_UNCONFIRMED', 'before': [True] * 3, 'after': [False] * 3, 'footer': ['', False],
                   'more': 0, 'asked': [True]}


def receipt_listeners(source):
    return health_listener(source) + r"""
let wasDown=false,probing=false,pulseDown=false;
const paintConnection=()=>{},showConnection=()=>false,billingOnly=()=>false;
""" + cut(source, r"\n(window\.addEventListener\('rota-recheck'.*?)\nlet saveErrorIn ")


def overlap(client_modules, body, *, recent=False):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    return run_api(client_modules, PAGE + CHECK_STUBS + cut(source, CHECK_FRAGMENT) + receipt_listeners(source) + r"""
let me={},saveErrorIn=null;
const serve=fetch,questions=[],saved=[],hasUnconfirmedSaving=()=>false;
let background=async()=>{};
const healthy=()=>window.dispatchEvent(new CustomEvent('server-health',{detail:'ok'}));
window.addEventListener('rota-saved',e=>saved.push(e.detail.kind));
globalThis.fetch=async(path,o)=>{
  if(!String(path).startsWith('/api/commands/'))return serve(path,o);
  return new Promise(resolve=>questions.push({key:String(path).slice(14),resolve}));
};
const failed=()=>J({error:{code:'READ_UNAVAILABLE'}},503);
const committed=(activity=1)=>J({status:'committed',result:{record:{id:'p1',revision:1},activity}});
const first=settleDoubts();
await until('first question',()=>questions.length);
// End confirmation without firing the held GET's timeout. For a recent save, fit one last sending in the window.
""" + f'const recent={json.dumps(recent)};' + r"""
window.addEventListener('rota-save-checking',()=>{
  clock+=api.CONFIRM_WINDOW_MS;
  if(recent){clock-=1500;queueMicrotask(()=>window.dispatchEvent(new Event('online')));}
},{once:true});
""" + body)


@pytest.mark.parametrize('trigger', ['hashchange', 'online', 'server-health', 'explicit'])
def test_a_new_doubt_during_a_failed_receipt_gets_one_question(client_modules, trigger):
    got = overlap(client_modules, f'const trigger={json.dumps(trigger)};' + r"""
const before=sent.length;
const second=await api.command('policy.create',{name:'Synthetic'}).catch(e=>e.code);
const writes=sent.length;
const ask=()=>trigger==='explicit'?checkRotaAfterUnconfirmed():trigger==='server-health'?healthy():window.dispatchEvent(new Event(trigger));
const pending=[ask(),ask()];
questions[0].resolve(failed());
await until('second question or idle',()=>questions.length>1||!api.openSaveNow());
if(questions[1])questions[1].resolve(committed());
await Promise.all([first,...pending]);
healthy();
console.log(JSON.stringify({second,keys:questions.map(q=>q.key===sent[0]?'A':q.key===sent.at(-1)?'B':'other'),
  saved,held:api.ownUnconfirmedNow(),writes:[writes-before,sent.length-writes]}));""")
    assert got == {'second': 'SAVE_UNCONFIRMED', 'keys': ['A', 'B'], 'saved': ['policy.create'], 'held': True, 'writes': [1, 0]}


@pytest.mark.parametrize('delayed', ['batch', 'response'])
def test_a_missing_receipt_cannot_age_into_a_refusal(client_modules, delayed):
    """B's GET starts just before the deadline. Delay either its answer or the page consuming it."""
    got = overlap(client_modules, f'const delayed={json.dumps(delayed)};' + r"""
const error=await api.command('policy.create',{name:'Synthetic'}).catch(e=>e),writes=sent.length;
const missing=()=>J({error:{code:'RECEIPT_NOT_FOUND',message:'None'}},404);
clock+=api.SAVE_TIMEOUT_MS-1;
healthy();
const form=api.savedAfterAll(error);
if(delayed==='response')clock++;
questions[1].resolve(missing());
const answer=await form;
if(delayed==='batch')clock++;
questions[0].resolve(committed());
await first;
const early=[held(),api.maybeSavedKind(error),questions.length];
const check=api.settleUnconfirmed();
if(questions[2])questions[2].resolve(missing());
console.log(JSON.stringify({answer,early,fresh:await check,after:held(),saved,
  keys:questions.map(q=>q.key===sent[0]?'A':q.key===sent.at(-1)?'B':'other'),extra:sent.length-writes}));""", recent=True)
    assert got == {'answer': False, 'early': [[True] * 3, 'policy.create', 2], 'fresh': {'saved': 0, 'unsaved': 1},
                   'after': [False] * 3, 'saved': ['rule.propose'], 'keys': ['A', 'B', 'B'], 'extra': 0}


@pytest.mark.parametrize('failed_first', ['form', 'page', 'unknown_status'])
def test_recovery_rechecks_a_finished_failure_while_another_receipt_is_pending(client_modules, failed_first):
    """The failed read is either B's form ahead of the page, or A already visited by the page."""
    got = overlap(client_modules, f'const failedFirst={json.dumps(failed_first)};' + r"""
const error=await api.command('policy.create',{name:'Synthetic'}).catch(e=>e),writes=sent.length;
healthy();
background=async()=>{throw new ApiError('READ_UNAVAILABLE','Offline',0);};
const failedIndex=failedFirst==='page'?0:1;
if(failedIndex===1){
  const form=api.savedAfterAll(error);
  questions[1].resolve(failedFirst==='form'?failed():J({status:'unknown'}));
  await form;
}else{
  questions[0].resolve(failed());
  await until('page asking B',()=>questions.length===2);
}
window.dispatchEvent(new CustomEvent('server-health',{detail:'down'}));
await until('outage confirmed',()=>wasDown&&!probing);
healthy();healthy();
questions[1-failedIndex].resolve(committed());
await until('fresh question or idle',()=>questions.length>2||!api.openSaveNow());
if(questions[2])questions[2].resolve(committed());
await first;healthy();
console.log(JSON.stringify({keys:questions.map(q=>q.key===sent[0]?'A':q.key===sent.at(-1)?'B':'other'),
  saved:saved.sort(),held:held(),open:api.openSaveNow(),extra:sent.length-writes}));""")
    assert got == {'keys': ['A', 'B', 'A' if failed_first == 'page' else 'B'], 'saved': ['policy.create', 'rule.propose'],
                   'held': [False] * 3, 'open': False, 'extra': 0}


@pytest.mark.parametrize('old_form', [False, True])
def test_a_new_mark_for_the_same_key_ignores_the_earlier_answer(client_modules, old_form):
    got = overlap(client_modules, f'const oldForm={json.dumps(old_form)};' + r"""
const before=sent.length,announced=[];
window.addEventListener('rota-saved',e=>announced.push(e.detail.activity));
const earlier=oldForm?api.savedAfterAll(proposalError):false;
const retry=await api.command('rule.propose',{catalogue_id:'x',lines:[],reason:'Synthetic'}).catch(e=>e);
healthy();
const form=api.savedAfterAll(retry);
questions[0].resolve(committed());
const accepted=await earlier;
await until('current question or idle',()=>questions.length>1||!api.openSaveNow());
const stale=[held(),saved.length];
if(questions[1])questions[1].resolve(committed(2));
await first;
console.log(JSON.stringify({stale,accepted,form:await form,keys:questions.map(q=>q.key===sent[0]),announced,
  after:held(),writes:sent.length-before}));""")
    assert got == {'stale': [[True] * 3, 0], 'accepted': False, 'form': True, 'keys': [True, True], 'announced': [2],
                   'after': [False] * 3, 'writes': 1}


def test_rechecked_session_asks_again_while_the_old_receipt_retires(client_modules):
    got = overlap(client_modules, r"""
const writes=sent.length;
(await api.probeSession()).adopt();
healthy();
const before=questions.length;
questions[0].resolve(committed());
await first;
const stale=[held(),saved.length];
window.dispatchEvent(new Event('online'));
await until('current question',()=>questions.length>1);
questions[1].resolve(committed());
await until('settled or duplicate',()=>!api.openSaveNow()||questions.length>2);
console.log(JSON.stringify({before,stale,keys:questions.map(q=>q.key===sent[0]),saved,after:held(),extra:sent.length-writes}));""")
    assert got == {'before': 2, 'stale': [[True] * 3, 0], 'keys': [True, True], 'saved': ['rule.propose'],
                   'after': [False] * 3, 'extra': 0}


def test_an_explicit_check_already_covers_the_next_healthy_pulse(client_modules):
    got = overlap(client_modules, r"""
const writes=sent.length;
questions[0].resolve(failed());await first;
healthy();
console.log(JSON.stringify({reads:questions.length,open:api.openSaveNow(),held:held(),extra:sent.length-writes}));""")
    assert got == {'reads': 1, 'open': False, 'held': [True] * 3, 'extra': 0}


def test_an_unavailable_receipt_does_not_keep_probing_a_healthy_server(client_modules):
    """The receipt fails alone. Its successful health probe must not start another receipt read."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = run_api(client_modules, PAGE + CHECK_STUBS + cut(source, CHECK_FRAGMENT) + receipt_listeners(source) + r"""
let me={},saveErrorIn=null,refused=0,available=false;
const serve=fetch,probes=[],banners=[];
window.addEventListener('api-status',e=>banners.push(e.detail.status));
globalThis.fetch=async(path,o)=>{
  if(String(path).startsWith('/api/commands/')&&!available){refused++;return J({error:{code:'READ_UNAVAILABLE'}},503);}
  return serve(path,o);
};
// Deliver the healthy probe after the failed receipt has settled.
const pulse=()=>api.request('/api/pulse');
const background=path=>new Promise((resolve,reject)=>probes.push({path,resolve,reject})).then(pulse);
const sends=sent.length;
await pulse();await until('receipt failed',()=>probes.length&&!api.openSaveNow());
const first=probes.shift();first.resolve();
await until('probe answered',()=>!probing||probes.length);
await until('receipt settled',()=>!api.openSaveNow());
const healthy=[first.path,refused,probes.length,held()];
// Opening a page during an outage must not consume the next real recovery.
window.dispatchEvent(new CustomEvent('server-health',{detail:'down'}));
probes.shift().reject(new ApiError('READ_UNAVAILABLE','Offline',0));
await until('outage confirmed',()=>wasDown&&!probing);
window.dispatchEvent(new Event('hashchange'));
await until('navigation check',()=>!api.openSaveNow());
const offline=[refused,held()];
available=true;
await pulse();
await until('receipt answered',()=>!api.openSaveNow());
console.log(JSON.stringify({healthy,offline,banners,after:held(),asked:asked.length,writes:sent.length-sends}));""")
    assert got == {'healthy': ['/api/pulse', 1, 0, [True] * 3], 'offline': [2, [True] * 3], 'banners': [],
                   'after': [False] * 3, 'asked': 1, 'writes': 0}


@pytest.mark.parametrize('type', ['hashchange', 'online', 'server-health'])
def test_a_page_opened_again_ends_the_doubt_by_itself(client_modules, type):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = run_api(client_modules, PAGE + CHECK_STUBS + "let me={};\n" + cut(source, CHECK_FRAGMENT)
                  + receipt_listeners(source) + f'\nconst type={json.dumps(type)};' + r"""
let saveErrorIn=null;saveError='Couldn’t confirm';saveUnconfirmed=true;const before=held(),sends=sent.length;
const again=()=>window.dispatchEvent(type==='server-health'?new CustomEvent(type,{detail:'ok'}):new Event(type));
again();again();for(let n=0;n<200;n++)await new Promise(r=>setImmediate(r));
console.log(JSON.stringify({before,after:held(),footer:[saveError,saveUnconfirmed],more:sent.length-sends,asked:asked.length}));process.exit(0);""")
    assert got == {'before': [True] * 3, 'after': [False] * 3, 'footer': ['', False], 'more': 0, 'asked': 1}


LOST = r"""
globalThis.fetch=async path=>{if(path==='/api/commands')throw new TypeError('Answer lost');
  return new Response(JSON.stringify({identity_id:'me'}),{headers:{'Content-Type':'application/json','X-Session-Id':'s1'}});};
const lose=async(kind,payload,target,revision)=>{virtualClock=true;const code=await api.command(kind,payload,target,revision).catch(e=>e.code);virtualClock=false;return code;};
const kind=id=>api.stepSaveBlock(id)?.kind??null;
"""


@pytest.mark.parametrize('payload', [
    {'items': [{'target_id': 'p1'}, {'target_id': 'p2'}], 'common': {'catalogue': 'people'}},
    {'items': [{'item_kind': 'rule.propose', 'target_id': 'r1', 'payload': {}}]},
    {'item_kind': 'role.revoke', 'items': [{'target_id': 'b1'}]},
], ids=['people', 'rule', 'role'])
def test_a_bulk_change_of_other_records_names_no_rota(client_modules, payload):
    """A person, a rule or a role was taken for a rota: no rota was held, and Check the rota read the person as one. Nor does
    a session form say later that an own save may be missing from its rota: such a change is in none."""
    got = run_api(client_modules, LOST + f'const payload={json.dumps(payload)};' + r"""
const code=await lose('bulk.apply',payload);
const held={ids:api.unconfirmedRotaIds(),A:kind('A'),B:kind('B')};api.clearUnconfirmedSave();
console.log(JSON.stringify({code,held,lacks:api.mayLackOwnSave('A',1)}));""")
    assert got == {'code': 'SAVE_UNCONFIRMED', 'held': {'ids': [], 'A': 'unconfirmed', 'B': 'unconfirmed'}, 'lacks': False}


@pytest.mark.parametrize('payload,rotas', [
    ({'item_kind': 'shift.undo_batch', 'items': [{'target_id': 'B', 'payload': {}}]}, ['B']),
    ({'item_kind': 'shift.action', 'items': [{'target_id': 's1', 'payload': {'action': 'cancel'}}]}, []),
    ({'item_kind': 'shift.action', 'common': {'workspace_id': 'B'}, 'items': [{'target_id': 's1'}]}, ['B']),
    ({'items': [{'item_kind': 'issues.resolve', 'target_id': 'i1', 'payload': {}}]}, []),
], ids=['rota', 'session', 'session of a named rota', 'issue'])
def test_a_bulk_change_of_sessions_holds_its_rota_or_every_one(client_modules, payload, rotas):
    """Only a batch taken back names its rota as the target: otherwise that is the session or the issue."""
    got = run_api(client_modules, LOST + f'const payload={json.dumps(payload)};' + r"""
await lose('bulk.apply',payload);const ids=api.unconfirmedRotaIds(),held=['A','B'].map(kind);api.clearUnconfirmedSave();
console.log(JSON.stringify({ids,held,lacks:['A','B'].map(id=>api.mayLackOwnSave(id,1))}));""")
    every = not rotas
    assert got == {'ids': rotas, 'held': ['unconfirmed' if every else None, 'unconfirmed'], 'lacks': [every, True]}


def test_the_next_account_hears_nothing_of_an_earlier_ones_unconfirmed_save(client_modules):
    """Signed out on the same page: the next person is not told that an earlier save of theirs could not be confirmed."""
    got = run_api(client_modules, LOST + r"""
await lose('shift.update',{workspace_id:'A'},undefined,4);
const lacks=()=>[api.ownUnconfirmedNow('A'),api.mayLackOwnSave('A',4)],before=lacks();
api.clearUnconfirmedSave('A');const read=lacks();api.clearSessionState();
console.log(JSON.stringify({before,read,after:lacks()}));""")
    assert got == {'before': [True, True], 'read': [False, True], 'after': [False, False]}
