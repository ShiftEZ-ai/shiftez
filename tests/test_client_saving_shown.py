"""Two edits to one session when the first reply is lost and a redraw overtakes the receipt's read."""
import json

import pytest

from .test_client_app_fragments import cut
from .test_client_command_confirm import run as confirm
from .test_client_draft_window import app_function
from .test_client_toast_save import FAKE_DOM


@pytest.mark.parametrize('case', [
    'stored', 'colleague', 'stale', 'refused read', 'navigation', 'access', 'identity', 'sign out',
    'no overlap', 'not stored', 'refused save',
])
def test_queued_edit_checks_the_draft_kept_after_the_receipt(client_modules, case):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    callbacks = cut(source, r'\n\s*(version: \(\) => Number\(scheduleCache\.drafts.*?\bfresh: async .*?),\n\s*show: async')
    reads = '\n'.join(
        app_function(client_modules, name) for name in ('behindKnown', 'forgetWholeRead', 'wholeRota', 'knownDraft')
    )
    first_reply = {'not stored': 'html502', 'refused save': 'refuse'}.get(case, 'drop')
    got = confirm(client_modules, f'()=>{json.dumps(first_reply)}', FAKE_DOM + reads
                  + f'\nconst options=o=>({{{callbacks}}}),scenario={json.dumps(case)};\n' + r"""
const {keepNewerDraft}=await import(new URL('edit_delta.js',url));
const {get,rotaWhole,forgetRotaRead,knownRevision,ApiError}=m,ROTA_CHANGED_WORDS='Changed';
const wholeSeen=new Set(),wholeReads=new Map(),scheduleCache={drafts:new Map()},schedView='month';
let scheduleEpoch=0,draftReadIn='';
const ss=await import(new URL('saving_shown.js',url)),{supervisorReads}=await import(new URL('supervisor_options.js',url));
const {draftImpact}=await import(new URL('draft_impact.js',url));
const ctx={me:{identity_id:'a',department:{id:'d'}},permits:()=>true,catalogues:{},refresh:async()=>{}};
const first=document.createElement('form'),later=document.createElement('form');body.append(first,later);
const original={id:'s',participants:[{person_id:'p',supervisor_person_id:'old'}]},work={id:'ws-1',revision:1,status:'draft'};
const payload={workspace_id:work.id,shift_id:'s',participants:[{person_id:'p',supervisor_person_id:'new'}]};
const stored={...original,...payload},after={...payload,participants:[{...payload.participants[0],overtime:true}]};
const data=(shift,revision)=>({workspace:{...work,revision},shifts:[shift]});
scheduleCache.drafts.set(work.id,data(original,1));
const callbacks=options({rota:work.id}),show=(form,shift,sent)=>ss.showSaving({...callbacks,form,shift,sent,from:1,rota:work.id,
  label:'Clinic',park:()=>({back(){},end(){form.remove();}}),draw:()=>true,show:async()=>{}});
show(first,original,payload);
const sending=m.command('shift.update',payload,undefined,1).catch(e=>e);
await until('first edit sent',()=>keys.length);
const opened=ss.withSaving(scheduleCache.drafts.get(work.id)).shifts[0];
// The editor may already have checked revision 2 (the supervisor choice) before the save receipt arrives.
const revision=['not stored','refused save','no overlap'].includes(scenario)?1:2;
m.knowRevision(work.id,revision);
const session=supervisorReads(later,ctx,{...work,revision},'edit',()=>false,()=>true,{opened:()=>[opened]});
const save=draftImpact(later,ctx,()=>({kind:'shift.update',payload:after,expected_revision:session.revision()}),false,
  undefined,undefined,undefined,session,undefined,undefined,form=>ss.savingTurn(form,work.id,opened,callbacks.now));
let parked=false;
later.addEventListener('rota-form-sending',()=>{parked=show(later,opened,after);});
const queued=save().then(()=>'saved',e=>e.code||e.message);
await until('later form parked',()=>parked);
const error=await sending;
first.dispatchEvent(new CustomEvent('rota-form-refused',{detail:{error,said:error.message}}));
const writes=[],answers=[],serve=globalThis.fetch;
const json=(value,status=200)=>new Response(JSON.stringify(value),{status,headers:{'Content-Type':'application/json'}});
const colleague=data({...stored,participants:[{person_id:'other'}]},3);
let reads=0;
globalThis.fetch=async(path,o)=>{
  if(path.startsWith('/api/workspaces/')){
    // Only a changed revision needs the editor's separate comparison against the colleague's session.
    if(++reads>2)return json(colleague);
    return new Promise(resolve=>answers.push(resolve));
  }
  if(o.body)writes.push(JSON.parse(o.body));return serve(path,o);
};
answer=()=>'ok';
window.addEventListener('rota-saved',e=>{if(e.detail.replayed)scheduleCache.drafts.clear();});
if(scenario==='not stored')clock+=m.SAVE_TIMEOUT_MS;
const found=await m.settleUnconfirmed();
let waiting,replaced;
if(found.saved){
  await until('receipt read',()=>answers.length===1);
  if(scenario==='no overlap')answers[0](json(data(stored,2)));
  else{
    // A redraw of the old revision asks for a fresh whole draft before the receipt's read returns.
    const receiptRead=wholeReads.get(work.id).read,replacement=knownDraft(data(original,1));
    await until('replacement read',()=>answers.length===2);
    answers[0](json(data(stored,2)));
    await receiptRead;
    // Advance the virtual clock only once any command digest and its dispatch guard have run.
    await new Promise(done=>setTimeout(done,0));
    waiting=ss.hasUnconfirmedSaving(work.id)&&m.stepPendingNow()&&!writes.length;
    if(scenario==='access')ctx.permits=()=>false;
    if(scenario==='identity')ctx.me.identity_id='b';
    if(scenario==='sign out')m.clearSessionState();
    if(scenario==='navigation')m.leavePage();
    if(scenario==='stale')m.knowRevision(work.id,3);
    answers[1](scenario==='refused read'?json({error:{code:'FORBIDDEN',message:'Access denied'}},403)
      :json(scenario==='colleague'?colleague:data(stored,2)));
    replaced=await replacement.then(()=>true,e=>e.code);
  }
}
const result=await queued;
console.log(JSON.stringify({code:error.code,waiting,replaced,result,writes,reads,keys:new Set(keys).size,held:ss.heldChanges()}));
""")
    assert got['code'] == ('SCHEMA_INVALID' if case == 'refused save' else 'SAVE_UNCONFIRMED')
    if case in ('not stored', 'refused save'):
        assert (got['result'], got['reads'], got['held']) == ('HELD_BACK', 0, 1)
    else:
        assert got['reads'] == {'no overlap': 1, 'colleague': 4, 'stale': 4}.get(case, 2), got
        if case != 'no overlap':
            assert got['waiting'], got
            assert got['replaced'] == {
                'navigation': 'PAGE_LEFT', 'sign out': 'SESSION_CHANGED', 'refused read': 'FORBIDDEN', 'stale': 'ROTA_CHANGED',
            }.get(case, True), got
    if case in ('stored', 'no overlap'):
        assert got['result'] == 'saved'
        assert got['keys'] == 2
        assert got['writes'] == [{'kind': 'shift.update', 'expected_revision': 2, 'payload': {
            'workspace_id': 'ws-1', 'shift_id': 's',
            'participants': [{'person_id': 'p', 'supervisor_person_id': 'new', 'overtime': True}],
        }}]
    else:
        assert got['keys'] == 1
        assert got['writes'] == []
        if case in ('stale', 'colleague'):
            assert got['result'].startswith('This session changed: the people on it.')
        else:
            assert got['result'] == ('HELD_BACK' if case in ('not stored', 'refused save') else 'PAGE_LEFT')
