"""An interrupted closure is checked against its own receipt and the latest rota before another submission."""
import pytest

from .test_client_submit_save_hold import OPENING_COMMAND, run_api


METHODS = ['policy', 'manual', 'command', 'opening']


CLOSURE = OPENING_COMMAND + r"""
const J=(o,s=200)=>new Response(JSON.stringify(o),{status:s,headers:{'Content-Type':'application/json'}});
const sent=[],asked=[],read=[],saved=[];
let reply='lost',revision=7,receipt='missing',down=false;
window.addEventListener('rota-saved',e=>saved.push([e.detail.key===sent[0],e.detail.replayed,e.detail.result?.workspace?.revision]));
const row={shift_id:'s1',series_id:'series',occurrence_on:opening.from_on,calendar_id:opening.calendar_id,date_set_id:opening.date_set_id,
  start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',action:'close',reasons:[],
  participants:[{person_id:'p1',source:'recurring',fixed:false}]};
const omitted={...row,shift_id:null,series_id:'omitted',action:'review',reasons:['REOPEN_UNSAFE']};
const impact={closed_count:1,reopened_count:1,review_count:3,opening_impact:[row,{...row,shift_id:'s2',action:'reopen'},
  {...row,shift_id:'s3',series_id:null,occurrence_on:null,action:'review',reasons:['SERIES_LINEAGE_UNKNOWN']},
  {...row,shift_id:'s4',action:'unchanged',reasons:['CALENDAR_CLOSED']},omitted,{...omitted,series_id:'other'}]};
const good={workspace:{id:'A',revision:8},...(method==='opening'?impact:method==='manual'?{}:{applied_count:1,closed_shift_ids:['s1']})};
let result=good;
globalThis.fetch=async(path,o)=>{
  if(o.method==='POST'){
    sent.push(o.headers.get('Idempotency-Key'));
    if(reply==='lost')throw new TypeError('Disconnected');
    if(reply==='html')return new Response('<html>Proxy</html>');
    if(reply==='timeout')return J({error:{code:'COMMAND_WRITE_TIMEOUT',message:'Unknown'}},503);
    if(reply==='refused')return J({error:{code:'INVALID_PERIOD',message:'Check dates'}},422);
    return J(result);
  }
  if(path.startsWith('/api/commands/')){
    asked.push(path==='/api/commands/'+sent[0]);
    if(receipt==='missing')return J({error:{code:'RECEIPT_NOT_FOUND',message:'Missing'}},404);
    if(receipt==='down')return new Response('Gateway',{status:502});
    return J({status:'committed',result});
  }
  read.push([path,o.method,o.headers.has('If-None-Match')]);
  return down?new Response('Gateway',{status:502}):J({workspace:{id:'A',revision}});
};
const submit=(client=api)=>(
  method==='opening'?applyOpening(client)
  :method==='manual'?client.command('shift.action',{workspace_id:'A',shift_ids:['s1'],action:'cancel',reason:'Synthetic reason'},undefined,7)
  :method==='command'?client.command('workspace.reconcile_closures',{workspace_id:'A'},'A',7)
  :client.reconcileClosures('A',new URLSearchParams({expected_revision:'7',reason:'Synthetic reason'}))
).then(()=>'saved',e=>e.code);
const held=()=>api.stepSaveBlock('A')?.kind??null;
virtualClock=true;
"""


@pytest.mark.parametrize('method', METHODS)
@pytest.mark.parametrize('failure', ['lost', 'html', 'timeout'])
def test_after_commit_checks_only_and_announces_once_when_readback_catches_up(client_modules, method, failure):
    got = run_api(client_modules, f"const method='{method}';" + CLOSURE + f"reply='{failure}';" + r"""
const first=await submit(),before=held();receipt='committed';reply='ok';
const early=await api.settleUnconfirmed();api.clearUnconfirmedSave('A');
const pending=held(),again=await submit();revision=8;down=true;
const unavailable=await api.settleUnconfirmed(),still=held();down=false;
const confirmed=await api.settleUnconfirmed();await api.settleUnconfirmed();
const afterCheck=await submit();
console.log(JSON.stringify({first,before,early,pending,again,unavailable,still,confirmed,afterCheck,after:held(),saved,
  posts:sent.length,asked,read,own:api.ownChange({command:sent[0]})}));
""")
    assert got['first'] == got['again'] == 'SAVE_UNCONFIRMED'
    assert got['before'] == got['pending'] == got['still'] == 'unconfirmed'
    assert got['early'] == got['unavailable'] == {'saved': 0, 'unsaved': 0}
    assert got['confirmed'] == {'saved': 1, 'unsaved': 0}
    assert got['after'] is None and got['own'] and got['afterCheck'] == 'saved'
    assert got['posts'] == 1 and got['saved'] == [[True, True, 8]]
    assert got['asked'] and all(got['asked'])
    assert got['read'] and all(row == ['/api/workspaces/A?view=compact', 'GET', False] for row in got['read'])


@pytest.mark.parametrize('method', METHODS)
def test_before_commit_only_an_explicit_retry_after_both_checks_can_send_the_same_key(client_modules, method):
    got = run_api(client_modules, f"const method='{method}';" + CLOSURE + r"""
const first=submit(),duplicate=submit();const pair=await Promise.all([first,duplicate]);
const early=await api.settleUnconfirmed();clock+=api.SAVE_TIMEOUT_MS;
receipt='down';const unknown=await api.settleUnconfirmed();api.clearUnconfirmedSave('A');
const still=held();receipt='missing';down=true;const incomplete=await api.settleUnconfirmed();
down=false;const checked=await api.settleUnconfirmed(),before=sent.length;reply='ok';
const retry=await submit();
console.log(JSON.stringify({pair,early,unknown,still,incomplete,checked,before,retry,after:held(),posts:sent.length,
  keys:new Set(sent).size,saved,privateDataStored:[...store.values()].some(v=>v.includes('Synthetic reason'))}));
""")
    assert got['pair'] == ['SAVE_UNCONFIRMED', 'SAVE_IN_PROGRESS']
    assert got['early'] == got['unknown'] == got['incomplete'] == {'saved': 0, 'unsaved': 0}
    assert got['still'] == 'unconfirmed' and got['before'] == 1
    assert got['checked'] == {'saved': 0, 'unsaved': 1}
    assert got['retry'] == 'saved' and got['after'] is None
    assert got['posts'] == 2 and got['keys'] == 1 and not got['privateDataStored']
    assert got['saved'] == [[True, False, 8]]


def test_a_late_reply_to_an_early_receipt_read_cannot_rule_out_a_closure(client_modules):
    got = run_api(client_modules, "const method='policy';" + CLOSURE + r"""
await submit();virtualClock=false;
const serve=fetch;
let deliver;
globalThis.fetch=async(path,o)=>{
  const response=await serve(path,o);
  if(path.startsWith('/api/commands/'))await new Promise(resolve=>{deliver=resolve;});
  return response;
};
const checking=api.settleUnconfirmed();await until('early receipt read',()=>deliver);
clock+=api.SAVE_TIMEOUT_MS;deliver();
const early=await checking,still=held();
globalThis.fetch=serve;const fresh=await api.settleUnconfirmed();
console.log(JSON.stringify({early,still,fresh,after:held(),asked,posts:sent.length,saved}));
""")
    assert got == {'early': {'saved': 0, 'unsaved': 0}, 'still': 'unconfirmed', 'fresh': {'saved': 0, 'unsaved': 1},
                   'after': None, 'asked': [True, True], 'posts': 1, 'saved': []}


@pytest.mark.parametrize('failure', ['rota', 'receipt'])
def test_recovery_rechecks_a_failed_closure_pair_while_another_is_pending(client_modules, failure):
    got = run_api(client_modules, f"const method='manual',failure='{failure}';" + CLOSURE + r"""
await submit();virtualClock=false;
await api.command('shift.action',{workspace_id:'B',shift_ids:['s2'],action:'cancel'},undefined,7).catch(e=>e);
const steps=[],serve=fetch;
let release,offline=true;
globalThis.fetch=async(path,o)=>{
  if(o.method==='POST')return serve(path,o);
  const rota=path.startsWith('/api/workspaces/');
  const id=rota?path.split('/')[3].split('?')[0]:'AB'[sent.indexOf(path.split('/')[3])];
  const step=rota?'rota':'receipt';steps.push([id,step]);
  if(id==='A'&&offline&&step===failure)return J({error:{code:'READ_UNAVAILABLE'}},503);
  if(id==='B'&&!rota)await new Promise(done=>{release=done;});
  const result={workspace:{id,revision:8}};
  return J(rota?result:{status:'committed',result});
};
const batch=api.settleUnconfirmed();await until('other receipt',()=>release);
const during=[held(),api.unconfirmedReceipts(true),saved.length];
offline=false;const recovery=api.settleUnconfirmed();release();
console.log(JSON.stringify({during,shared:batch===recovery,counts:await batch,after:api.ownUnconfirmedNow(),
  steps,saved,posts:sent.length}));
""")
    pair = [['A', 'rota'], ['A', 'receipt']]
    assert got == {'during': ['unconfirmed', False, 0], 'shared': True, 'counts': {'saved': 2, 'unsaved': 0},
                   'after': False, 'steps': pair[:1 if failure == 'rota' else 2] + [['B', 'rota'], ['B', 'receipt']] + pair,
                   'saved': [[False, True, 8], [True, True, 8]], 'posts': 2}


def test_the_form_and_page_share_the_closure_pair_and_announce_it_once(client_modules):
    got = run_api(client_modules, "const method='manual';" + CLOSURE + r"""
const error=await api.command('shift.action',{workspace_id:'A',shift_ids:['s1'],action:'cancel'},undefined,7).catch(e=>e);
revision=8;receipt='committed';
const form=error.checkReceipt(()=>true),page=api.settleUnconfirmed();
console.log(JSON.stringify({revision:(await form)?.workspace.revision,counts:await page,after:held(),
  asked,reads:read.length,saved,posts:sent.length}));
""")
    assert got == {'revision': 8, 'counts': {'saved': 1, 'unsaved': 0}, 'after': None, 'asked': [True],
                   'reads': 1, 'saved': [[True, True, 8]], 'posts': 1}


def test_closure_preview_retry_is_read_only_and_a_lost_save_only_offers_a_check(client_modules):
    from .test_client_read_recovery import run

    run(client_modules, r"""
const cp=await mod('closure_proposal.js');
const writes=[],reads=[],buttons=()=>Array.from(document.body.querySelectorAll('button'));
const find=label=>buttons().find(b=>b.textContent===label);
globalThis.fetch=async(path,o)=>{
  if(o.method==='POST'){
    writes.push(path);
    return new Response('Lost',{status:502});
  }
  reads.push(path);
  if(reads.length===1)return new Response(JSON.stringify({error:{code:'DATABASE_READ_TIMEOUT',message:'Busy'}}),{status:503});
  const session={
    shift_id:'s1',start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',
    service_ids:[],assignment_type_id:'ty1',location_id:'loc1',away:[],
    required_by:[],selected:true,closure_allowed:true,auto_close_eligible:true,
  };
  return json({ends_on:'2026-10-10',sessions:[session,
    {...session,shift_id:'s2',auto_close_eligible:false,auto_close_review:'Check supervision before closing.'}]});
};
cp.closureProposalPanel(ctx,{id:'w1',revision:7,status:'draft',starts_on:'2026-10-04',ends_on:'2026-10-10'},()=>null);
await settle();
assert.equal(reads.length,1);assert.ok(!find('Apply policy closures'));
find('Retry').click();await settle();
assert.equal(reads.length,2);assert.equal(reads[0],reads[1]);assert.deepEqual(writes,[]);
assert.match(document.body.textContent,/Rules apply \(1\)/);
assert.match(document.body.textContent,/Check supervision before closing/);
assert.ok(find('Close 1 session'));
const apply=find('Apply policy closures');
apply.click();apply.click();
await until(()=>find('Check the rota'));
assert.match(document.body.textContent,/Couldn’t confirm/);
assert.ok(!find('Apply policy closures')&&!find('Close 1 session'));
let checks=0;window.addEventListener('rota-recheck',()=>checks++);
find('Check the rota').click();await settle();
assert.equal(checks,1);assert.equal(writes.length,1);
""")


def test_gateway_replies_for_read_only_checks_are_never_success_or_writes(client_modules):
    got = run_api(client_modules, r"""
const calls=[],failed=[];
globalThis.fetch=async(path,o)=>{
  calls.push([path,o.method||'GET']);
  return new Response('<html>Gateway</html>',{status:502});
};
for(const path of ['/health/live','/api/workspaces/A/quotas?format=json','/api/catalogues?include=policies'])
  await api.get(path,{fresh:true}).catch(e=>failed.push([e.status,e.code]));
console.log(JSON.stringify({calls,failed,held:api.stepSaveBlock('A')}));
""")
    assert got['calls'] == [[path, 'GET'] for path in
                            ['/health/live', '/api/workspaces/A/quotas?format=json', '/api/catalogues?include=policies']]
    assert got['failed'] == [[502, 'UNEXPECTED_RESPONSE']] * 3 and got['held'] is None


@pytest.mark.parametrize('method', ['policy', 'opening'])
def test_reloaded_tab_checks_its_original_key_without_posting_again(client_modules, method):
    got = run_api(client_modules, f"const url={(client_modules / 'api.js').as_uri()!r},method='{method}';" + CLOSURE + r"""
await submit();const privateDataStored=[...store.values()].some(v=>v.includes('Synthetic reason'));
const reloaded=await import(url+'?reload');
reply='ok';receipt='committed';revision=8;
const outcome=await submit(reloaded),found=await reloaded.settleUnconfirmed();
console.log(JSON.stringify({outcome,found,privateDataStored,posts:sent.length,asked,saved}));
""")
    assert got == {'outcome': 'SAVE_UNCONFIRMED', 'found': {'saved': 1, 'unsaved': 0}, 'privateDataStored': False,
                   'posts': 1, 'asked': [True], 'saved': [[True, True, 8]]}


def test_closure_refusal_does_not_leave_a_hold_or_replay_the_write(client_modules):
    got = run_api(client_modules, "const method='policy';" + CLOSURE + r"""
reply='refused';const outcome=await submit();
console.log(JSON.stringify({outcome,held:held(),posts:sent.length,asked,saved}));
""")
    assert got == {'outcome': 'INVALID_PERIOD', 'held': None, 'posts': 1, 'asked': [], 'saved': []}


def test_reopen_and_review_are_visible_even_without_sessions_to_close(client_modules):
    from .test_client_read_recovery import run

    run(client_modules, r"""
const cp=await mod('closure_proposal.js'),writes=[];
const preview={ends_on:'2026-10-10',sessions:[],closure_review_shift_ids:['s2']};
globalThis.fetch=async(path,o)=>{
  if(o.method!=='POST')return json(preview);
  writes.push(path);
  return json({workspace:{id:'w1',revision:8},applied_count:1,closed_shift_ids:[],reopened_shift_ids:['s1'],closure_review_shift_ids:['s2']});
};
const open=async()=>{
  cp.closureProposalPanel(ctx,{id:'w1',revision:7,status:'draft',starts_on:'2026-10-04',ends_on:'2026-10-10'},()=>null);
  await settle();
};
const apply=()=>Array.from(document.body.querySelectorAll('button')).find(b=>b.textContent==='Apply closure policy');
await open();assert.match(document.body.textContent,/Review 1 session on the rota/);
assert.ok(!apply());assert.deepEqual(writes,[]);
preview.reopen_shift_ids=['s1'];await open();
assert.match(document.body.textContent,/1 session to reopen/);
assert.doesNotMatch(document.body.textContent,/No session in this period|Close 0 sessions/);
apply().click();await until(()=>writes.length===1);
assert.match(writes[0],/reconcile-closures\?expected_revision=7/);
assert.doesNotMatch(writes[0],/reason=/);
for(const prefix of ['','auto_']){
  const r={[prefix+'reopened_shift_ids']:['s1'],[prefix+'closure_review_shift_ids']:['s2']};
  assert.deepEqual(cp.closureNotice(r),{words:'1 session reopened · Review 1 session on the rota',tone:'warning'});
  r[prefix+'closed_shift_ids']=['s3','s4'];
  assert.match(cp.closureNotice(r).words,/^2 sessions closed · 1 session reopened/);
}
assert.equal(cp.closureNotice({}),null);
""")


def test_a_check_started_before_another_press_cannot_clear_the_pending_closure(client_modules):
    got = run_api(client_modules, "const method='policy';" + CLOSURE + r"""
await submit();revision=8;
let release;const serve=fetch;
globalThis.fetch=(path,options)=>path.endsWith('view=compact')
  ?new Promise(done=>{release=()=>done(serve(path,options));}):serve(path,options);
const first=api.settleUnconfirmed();
const repeated=await submit();release();const older=await first,still=held();
globalThis.fetch=serve;
const later=await api.settleUnconfirmed();
console.log(JSON.stringify({repeated,older,still,later,after:held(),posts:sent.length}));
""")
    assert got == {'repeated': 'SAVE_UNCONFIRMED', 'older': {'saved': 0, 'unsaved': 0}, 'still': 'unconfirmed',
                   'later': {'saved': 0, 'unsaved': 1}, 'after': None, 'posts': 1}


RENEW = r"""
virtualClock=false;
let who='first',finish;
const serve=fetch;
globalThis.fetch=(path,o)=>{
  if(path==='/api/me')return J({identity_id:who,department:{id:'d'}});
  if(o.method!=='POST')return serve(path,o);
  return new Promise(resolve=>{finish=()=>resolve(serve(path,o));});
};
const renew=async()=>(await api.probeSession()).adopt();
await renew();
const write=submit();await until('closure sent',()=>finish);
"""


@pytest.mark.parametrize('method', METHODS)
@pytest.mark.parametrize('late_reply', ['lost', 'ok'])
def test_renewal_preserves_the_closure_key_and_readback_requirement(client_modules, method, late_reply):
    got = run_api(client_modules, f"const method='{method}';" + CLOSURE + RENEW + f"reply='{late_reply}';" + r"""
const outcomes=[];
window.addEventListener('rota-save-outlived',e=>outcomes.push(e.detail.message));
await renew();finish();const first=await write;
globalThis.fetch=serve;
const missing=await api.settleUnconfirmed();api.clearUnconfirmedSave('A');
const still=held(),again=await submit();
receipt='committed';const stale=await api.settleUnconfirmed();
revision=8;const done=await api.settleUnconfirmed();
console.log(JSON.stringify({first,missing,still,again,stale,done,after:held(),asked,reads:read.length,posts:sent.length,saved,outcomes}));
""")
    if late_reply == 'ok':
        assert got['outcomes'] == ['It is not known whether the change you were saving was saved. Check the page.']
    assert got['still'] == 'unconfirmed' and got['again'] == got['first'] == 'SAVE_UNCONFIRMED'
    assert got['missing'] == got['stale'] == {'saved': 0, 'unsaved': 0}
    assert got['done'] == {'saved': 1, 'unsaved': 0} and got['after'] is None
    assert got['asked'] == [True] * 3 and got['reads'] == 3
    assert got['posts'] == 1 and got['saved'] == [[True, True, 8]]


@pytest.mark.parametrize('method', METHODS)
def test_old_account_cannot_deliver_a_closure_payload_after_sign_out(client_modules, method):
    got = run_api(client_modules, f"const method='{method}';" + CLOSURE + RENEW + r"""
api.clearSessionState();who='second';await renew();
const events=[];
for(const type of ['rota-save-settled','rota-save-failed','rota-save-unsent','rota-saved'])
  window.addEventListener(type,e=>events.push([type,e.detail]));
reply='ok';finish();const outcome=await write;
console.log(JSON.stringify({outcome,events,after:held(),pending:api.unconfirmedReceipts(),saved}));
""")
    assert got == {'outcome': 'SESSION_CHANGED', 'events': [], 'after': None, 'pending': False, 'saved': []}


def test_a_form_cannot_reuse_its_lost_closure_error_after_sign_out(client_modules):
    got = run_api(client_modules, "const method='manual';" + CLOSURE + r"""
const error=await api.command('shift.action',{workspace_id:'A',shift_ids:['s1'],action:'cancel'},undefined,7).catch(e=>e);
api.clearSessionState();receipt='committed';revision=8;
const found=await api.savedAfterAll(error);
console.log(JSON.stringify({found,asked,saved,posts:sent.length}));
""")
    assert got == {'found': False, 'asked': [], 'saved': [], 'posts': 1}


@pytest.mark.parametrize('method', ['policy', 'command'])
def test_zero_change_receipt_allows_new_policy_eligibility_at_the_same_revision(client_modules, method):
    got = run_api(client_modules, f"const method='{method}';" + CLOSURE + r"""
const first=await submit();receipt='committed';
result={workspace:{id:'A',revision:7},applied_count:0,closed_shift_ids:[],reopened_shift_ids:[]};
const checked=await api.settleUnconfirmed(),before=sent.length;
const serve=fetch;
globalThis.fetch=(path,o)=>{
  if(o.method==='POST'){
    reply='ok';
    result={...result,workspace:good.workspace,applied_count:1,reopened_shift_ids:['s1']};
  }
  return serve(path,o);
};
const next=await submit();
console.log(JSON.stringify({first,checked,before,next,keys:new Set(sent).size,saved,after:held()}));
""")
    assert got == {'first': 'SAVE_UNCONFIRMED', 'checked': {'saved': 1, 'unsaved': 0}, 'before': 1,
                   'next': 'saved', 'keys': 2, 'saved': [[True, True, 7], [False, False, 8]], 'after': None}


@pytest.mark.parametrize('method', METHODS)
def test_malformed_success_and_receipt_cannot_confirm_a_closure(client_modules, method):
    got = run_api(client_modules, f"const method='{method}';" + CLOSURE + r"""
reply='ok';receipt='committed';revision=9;
const cases=[{},null,{error:{code:'TIMEOUT'}},{...good,error:{code:'TIMEOUT'}},
  ...[{id:'B',revision:8},{id:'A',revision:'8'},{id:'A',revision:7},{id:'A',revision:9}].map(workspace=>({...good,workspace}))];
if(method==='opening')cases.push({workspace:good.workspace},{...good,closed_count:'1'},{...good,reopened_count:0},
  {...good,preview:true,committed:false},{...good,review_count:2},{...good,opening_impact:null},
  {...good,closed_count:0,reopened_count:0,review_count:0,opening_impact:[]},
  ...['close','reopen','unchanged'].map(action=>({...good,opening_impact:impact.opening_impact.map(
    r=>r.action===action?{...r,shift_id:null}:r)})),
  ...[omitted,{...omitted,series_id:null},{...omitted,occurrence_on:null},{...omitted,series_id:'other',shift_id:undefined}]
    .map(r=>({...good,opening_impact:[...impact.opening_impact.slice(0,-1),r]})),
  ...[null,{...row,calendar_id:'other'},{...row,date_set_id:'other'},{...row,occurrence_on:opening.until_on},
    {...row,shift_id:'s2'},{...row,reasons:['SERIES_LINEAGE_UNKNOWN']},{...row,participants:[{}]},
    {...row,start:null},{...row,series_id:null}].map(r=>({...good,opening_impact:[r,...impact.opening_impact.slice(1)]})),
  {...good,opening_impact:[...impact.opening_impact,{...row,shift_id:'s5',action:'unknown'}]});
else if(method!=='manual')cases.push({workspace:good.workspace},{...good,applied_count:0},{...good,closed_shift_ids:'s1'});
const outcomes=[];
for(result of cases){
  const first=await submit(),checked=await api.settleUnconfirmed();api.clearUnconfirmedSave('A');
  outcomes.push([first,checked.saved,held(),await submit()]);
  api.clearSessionState();
}
console.log(JSON.stringify({outcomes,saved,posts:sent.length}));
""")
    count = {'manual': 8, 'opening': 32}.get(method, 11)
    assert got == {'outcomes': [['SAVE_UNCONFIRMED', 0, 'unconfirmed', 'SAVE_UNCONFIRMED']] * count,
                   'saved': [], 'posts': count}


@pytest.mark.parametrize('reply', ['ok', 'lost'])
def test_protected_opening_assignments_can_only_be_reported_for_review(client_modules, reply):
    got = run_api(client_modules, "const method='opening';" + CLOSURE + f"reply='{reply}';" + r"""
receipt='committed';revision=8;
const outcomes=[];
for(const change of [{fixed:true},{source:'manual'},{source:null},{source:'unknown'}]){
  for(const action of ['close','reopen','review']){
    const reasons=action==='review'?[change.fixed?'ASSIGNMENT_FIXED':'SERIES_MODIFIED']:[];
    const participants=[...row.participants,{...row.participants[0],person_id:'p2',...change}];
    result={workspace:good.workspace,closed_count:1+Number(action==='close'),reopened_count:Number(action==='reopen'),
      review_count:Number(action==='review'),opening_impact:[row,{...row,shift_id:'protected',series_id:'other',action,reasons,participants}]};
    const first=await submit(),checked=await api.settleUnconfirmed();
    outcomes.push([first,checked.saved,held(),saved.splice(0).map(([,replayed,revision])=>[replayed,revision])]);
    api.clearSessionState();
  }
}
console.log(JSON.stringify({outcomes,posts:sent.length,reads:read.length}));
""")
    blocked = ['SAVE_UNCONFIRMED', 0, 'unconfirmed', []]
    reviewed = (['saved', 0, None, [[False, 8]]] if reply == 'ok' else
                ['SAVE_UNCONFIRMED', 1, None, [[True, 8]]])
    assert got == {'outcomes': [blocked, blocked, reviewed] * 4, 'posts': 12, 'reads': 8 if reply == 'ok' else 12}


@pytest.mark.parametrize('reply', ['ok', 'lost'])
@pytest.mark.parametrize('action', ['close', 'reopen', 'unchanged'])
@pytest.mark.parametrize('omitted_first', [False, True])
def test_omitted_review_cannot_also_be_a_saved_occurrence(client_modules, reply, action, omitted_first):
    got = run_api(client_modules, "const method='opening';" + CLOSURE
                  + f"reply='{reply}';const action='{action}',omittedFirst={int(omitted_first)};" + r"""
opening.until_on='2026-10-06';receipt='committed';revision=8;
const persisted={...row,action,reasons:action==='unchanged'?['CALENDAR_CLOSED']:[]};
const missing={...omitted,series_id:row.series_id};
const outcomes=[];
for(const review of [missing,omitted,{...missing,occurrence_on:'2026-10-05',start:'2026-10-05T08:00:00Z',end:'2026-10-05T12:00:00Z'}]){
  const rows=omittedFirst?[review,persisted]:[persisted,review];
  if(action==='unchanged')rows.push({...row,shift_id:'s2',series_id:'another'});
  result={workspace:good.workspace,closed_count:Number(action!=='reopen'),reopened_count:Number(action==='reopen'),
    review_count:1,opening_impact:rows};
  const first=await submit(),checked=await api.settleUnconfirmed();
  outcomes.push([first,checked,held(),saved.splice(0).map(([,replayed,revision])=>[replayed,revision])]);
  api.clearSessionState();
}
console.log(JSON.stringify({outcomes,posts:sent.length,reads:read.length,receipts:asked.length}));
""")
    blocked = ['SAVE_UNCONFIRMED', {'saved': 0, 'unsaved': 0}, 'unconfirmed', []]
    valid = (['saved', {'saved': 0, 'unsaved': 0}, None, [[False, 8]]] if reply == 'ok' else
             ['SAVE_UNCONFIRMED', {'saved': 1, 'unsaved': 0}, None, [[True, 8]]])
    checks = 1 if reply == 'ok' else 3
    assert got == {'outcomes': [blocked, valid, valid], 'posts': 3, 'reads': checks, 'receipts': checks}


def test_restored_sessions_get_ids_while_each_protected_date_stays_in_review(client_modules):
    got = run_api(client_modules, "const method='opening';" + CLOSURE + r"""
opening.until_on='2026-10-06';
result={workspace:good.workspace,closed_count:0,reopened_count:2,review_count:4,
  opening_impact:[opening.from_on,'2026-10-05'].flatMap(day=>{
    const span={occurrence_on:day,start:day+'T08:00:00Z',end:day+'T12:00:00Z'};
    return [{...omitted,...span,reasons:['SERIES_LINEAGE_UNKNOWN']},
      {...omitted,...span,shift_id:'old-'+day,reasons:['SERIES_CHANGED']},
      {...row,...span,action:'reopen',shift_id:'created-'+day}];
  })};
const first=await submit();receipt='committed';revision=8;
const checked=await api.settleUnconfirmed();
console.log(JSON.stringify({first,checked,saved,held:held(),posts:sent.length}));
""")
    assert got == {'first': 'SAVE_UNCONFIRMED', 'checked': {'saved': 1, 'unsaved': 0},
                   'saved': [[True, True, 8]], 'held': None, 'posts': 1}


def test_ordinary_series_update_needs_no_opening_impact(client_modules):
    got = run_api(client_modules, "const method='opening';" + CLOSURE + r"""
reply='ok';result={workspace:good.workspace};
const edit={workspace_id:'A',series_id:'series',expected_series_revision:2,from_on:opening.from_on,
  participant_policy:'preserve_offsets',reason:'Synthetic reason'};
await api.command('series.reconcile',edit,undefined,7);
console.log(JSON.stringify({held:held(),posts:sent.length,asked,saved}));
""")
    assert got == {'held': None, 'posts': 1, 'asked': [], 'saved': [[True, False, 8]]}
