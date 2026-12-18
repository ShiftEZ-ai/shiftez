"""A credential receipt ends the form, even if its follow-up read is slow or fails."""
from tests.test_client_read_recovery import run


def test_grant_replay_claims_undo_once_before_refresh_and_never_closes_another_form(client_modules):
    run(client_modules, r"""
const {relationshipForm}=await mod('forms.js');
const person={id:'p1',display_name:'Synthetic person'};
ctx.catalogues={people:[person],services:[],capabilities:[{id:'skill',name:'Synthetic skill'}]};
const sent=Array.from({length:5},()=>hold()),checking=hold(),older=hold(),newer=hold(),requests=[];
window.addEventListener('rota-save-checking',()=>checking.send(),{once:true});
let reads=0;
// Exercise a rejected refresh callback here. The browser covers the app's own stale banner and Retry.
ctx.refresh=async()=>{
  assert.equal(document.querySelector('dialog'),null,'close before reading');
  if(++reads===1){await older.promise;throw new Error('Earlier read failed');}
  await newer.promise;
};
globalThis.fetch=async(path,opts)=>{
  assert.equal(path,'/api/commands');
  requests.push({body:JSON.parse(opts.body),key:opts.headers.get('Idempotency-Key')});
  const response=hold();sent[requests.length-1].send(response);return response.promise;
};
function openGrant(evidence){
  relationshipForm(ctx,'grant',person);
  const form=document.querySelector('dialog').querySelector('form');
  named(form,'Skill').value='skill';
  form.querySelector('textarea').value=evidence;
  return form;
}
const submit=f=>f.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
const first=openGrant('First certificate');
submit(first);submit(first);
const attempt=await sent[0].promise;
assert.equal(requests.length,1);
assert.equal(requests[0].body.kind,'grant.create');
assert.ok(requests[0].key);
attempt.send(fail(502));await checking.promise;
assert.equal(reads,0);
assert.ok(first.isConnected);
assert.doesNotMatch(body.textContent,/Skill granted/);
window.dispatchEvent(new Event('online'));
const replay=await sent[1].promise;
assert.deepEqual(requests,[requests[0],requests[0]]);
replay.send(json({record:{id:'g1',revision:1}}));await settle();
assert.equal(first.isConnected,false);assert.equal(reads,1);
assert.match(body.textContent,/Skill granted/);
assert.equal(body.querySelectorAll('.toast-action').filter(b=>b.textContent==='Undo').length,1);
const second=openGrant('Other certificate');
submit(second);
const next=await sent[2].promise;
next.send(json({record:{id:'g2',revision:3},published_impact:{count:1}}));await settle();
assert.equal(second.isConnected,false);assert.equal(reads,2);
const warning=body.querySelector('.toast.warning');
assert.match(warning.textContent,/published duty affected/);
const actions=warning.querySelectorAll('.toast-action').filter(b=>b.textContent==='Undo');
assert.equal(actions.length,1);
actions[0].click();
const undo=await sent[3].promise;
assert.equal(requests[3].body.kind,'grant.undo_create');
assert.deepEqual(requests[3].body.payload.items,[{id:'g2',revision:3}]);
undo.send(json({removed:1,kept:0}));await settle();
newer.send();await settle();
const third=openGrant('Still editing');
const evidence=third.querySelector('textarea');
evidence.focus();
older.send();await settle();
assert.match(body.textContent,/Saved\. Could not refresh the person’s records\. Earlier read failed/);
assert.ok(third.isConnected);
assert.equal(document.activeElement,evidence);
assert.equal(requests.length,4);assert.equal(reads,2);
submit(third);
const refused=await sent[4].promise;
refused.send(fail(422));await settle();
assert.ok(third.isConnected);
assert.match(third.textContent,/Try again later/);
assert.equal(evidence.value,'Still editing');
assert.equal(requests.length,5);assert.equal(reads,2);
""")
