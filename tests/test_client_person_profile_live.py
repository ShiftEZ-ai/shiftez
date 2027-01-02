"""Live person tabs follow their own records and stop starting reads after the panel closes."""

from .test_client_app_fragments import cut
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


def test_own_schedule_only_starts_calendar_and_rotation_reads_while_open(client_modules):
    run(client_modules, r"""
const {personProfilePanels}=await mod('person_profile.js');
const schedule=()=>personProfilePanels(ctx,{id:'p1'},{}).find(([key])=>key==='schedule')[2]();
const late=hold(),reads=[];
globalThis.fetch=async path=>{
  if(path.includes('/timeline'))return json({layers:[],people:[],has_more:false,timezone:'UTC'});
  reads.push(path.split('?')[0]);
  if(path==='/api/me/profile')return late.promise;
  return json({events:[],programme_calendar:[],rotations:[]});
};
const closed=schedule();main.append(closed);await settle();closed.remove();
late.send(json({person_id:'p1',catalogues:{_versions:{},rotations:[]}}));await settle();
assert.deepEqual(reads,['/api/me/profile']);
main.append(schedule());await settle();
assert.deepEqual(reads,['/api/me/profile','/api/calendar','/api/people/p1/rotations']);
assert.match(main.textContent,/Nothing in these dates/);
""")


def test_team_import_only_starts_a_read_for_the_current_panel_and_session(client_modules):
    people = (client_modules / 'people_page.js').read_text(encoding='utf-8')
    team = cut(people, r'\n        team: (.*?),\n        feed: events => auditFeed')
    run(client_modules, r"""
const {personProfilePanels}=await mod('person_profile.js'),details=await mod('details_records.js');
const {el,readFailed}=dom,{skeleton}=await mod('loading.js'),p={id:'p1'},reads=[];
details.registerDetailsRecords({ctx:()=>ctx,read:async(from,to)=>{reads.push(from);return {ctx,from,to,shifts:[]};}});
let pending;
const detailsRecords={load:()=>pending.promise},loadDetailsRecords=()=>detailsRecords.load();
const teamFor=person=>personProfilePanels(ctx,person,{team:TEAM}).find(([key])=>key==='team');
assert.equal(teamFor({id:'someone-else'}),undefined);
for(const status of ['closed','session']){
  pending=hold();const root=teamFor(p)[2]();main.replaceChildren(root);
  if(status==='closed')root.remove();
  if(status==='session')api.clearSessionState();
  pending.send(details);await settle();
  assert.equal(reads.length,0,status);
}
pending=hold();main.replaceChildren(teamFor(p)[2]());
pending.send(Promise.reject(new Error('Unavailable')));await settle();
assert.equal(reads.length,0);
pending=hold();await retry(main,'their team');pending.send(details);await settle();
assert.equal(reads.length,1);
assert.match(main.textContent,/No shared sessions in these days/);
""".replace('TEAM', team))
