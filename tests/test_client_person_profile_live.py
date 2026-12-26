"""The open staff member's private records follow the same live answer as the person card.
The previous list remains visible while the replacement is read, with one read for a burst of changes."""

from .test_client_read_recovery import run


def test_own_records_refresh_in_place_after_a_burst_without_replacing_the_old_list(client_modules):
    run(client_modules, r"""
const profile=await mod('person_profile.js'),clientApi=await mod('api.js'),clientDom=await mod('dom.js');
window.setInterval=()=>1;window.clearInterval=()=>{};
ctx.me.person_id='p1';ctx.me.roles=['staff'];let marker='First',reads=0,release;
globalThis.fetch=async path=>{
  if(!String(path).includes('/api/me/profile'))return json({});
  reads++;const answer=json({person_id:'p1',catalogues:{marker}});
  if(reads===2)return new Promise(resolve=>{release=()=>resolve(answer);});
  return answer;
};
const parts={contact:()=>clientDom.el('div'),records:source=>[clientDom.el('input',{'aria-label':'Your records',value:source.marker})],feed:()=>clientDom.el('div')};
const root=profile.personProfilePanels(ctx,{id:'p1'},parts)[0][2](),dock=clientDom.el('div',{class:'dock-body'});dock.append(root);main.append(dock);
await settle();const input=()=>root.querySelector('input');input().focus();dock.scrollTop=42;
marker='Second';clientApi.forgetReads(new Set(['people']));await tick(300);
assert.equal(reads,2);assert.equal(input().value,'First');assert.equal(dock.scrollTop,42);
marker='Third';clientApi.forgetReads(new Set(['people']));await tick(300);release();await settle();
await tick(300);await settle();
assert.equal(reads,3);assert.equal(input().value,'Third');assert.equal(dock.scrollTop,42);assert.equal(document.activeElement.getAttribute('aria-label'),'Your records');
""")
