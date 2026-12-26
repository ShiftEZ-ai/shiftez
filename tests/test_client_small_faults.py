"""Small client values and words, from the compiled client in Node: what a form sends, what a failed read leaves, a list of
more than one page, and one record in words. Synthetic data only."""
import json

import pytest

from .test_client_read_recovery import run


@pytest.mark.parametrize('kind,typed,sent', [
    ('choice', '1', '1'), ('text', 'true', 'true'), ('number', '1', 1), ('number', 'one', 'one'), ('boolean', 'true', True)])
def test_a_condition_is_sent_as_the_kind_of_the_field_it_names(client_modules, kind, typed, sent):
    run(client_modules, f"const kind={json.dumps(kind)},typed={json.dumps(typed)},want={json.dumps(sent)};" + r"""
const {catalogueForm}=await mod('forms.js');let posted;
globalThis.fetch=async(path,o)=>{if(o?.body&&String(path).startsWith('/api/commands')){const b=JSON.parse(o.body);if(b.kind?.startsWith('catalogue.'))posted=b;}
  return json({record:{id:'t1',revision:2},impacts:[],views:[],items:[]});};
ctx.me.roles=['admin'];
const field=(key,more)=>({key,label:key,kind:'text',required:false,export:false,visibility:'staff',help_text:'',options:[],minimum:null,maximum:null,...more});
catalogueForm(ctx,'assignment_types',{id:'t1',revision:1,name:'Day duty',description:'',starts_on:'2026-01-01',ends_on:null,active:true,
  definition:{purpose:'staffed',requirements:[],resources:[],fields:[field('first',{kind,options:kind==='choice'?['1','2']:[]}),field('second',{required_when:{field:'first',equals:'x'}})]}});
await settle();
const dialog=document.querySelector('dialog'),form=dialog.querySelector('form');
const equals=form.querySelectorAll('input').filter(n=>n.getAttribute('name')==='Required when equals')[1];
change(equals,typed);
N.prototype.checkValidity=N.prototype.reportValidity=()=>true;
form.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
await until(()=>posted);
assert.deepEqual(posted.payload.value.definition.fields[1].required_when,{field:'first',equals:want});
""")


def test_a_failed_show_more_keeps_the_history_and_asks_again(client_modules):
    run(client_modules, r"""
const version=n=>({version:n,saved:'1 Oct 2026',by:'Admin 01',value:'Value '+n,reason:'Synthetic'});let broken=true;const asked=[];
const {dialog}=dom.historyDialog('History','Setting',async offset=>{asked.push(offset);if(!offset)return {versions:[version(2)],more:true};
  if(broken)throw new Error('Try again later.');return {versions:[version(1)],more:false};});
await settle();const more=dialog.querySelectorAll('button').find(b=>b.textContent==='Show more');
more.click();await settle();
assert.ok(dialog.textContent.includes('Value 2'),dialog.textContent);assert.ok(dialog.textContent.includes('Try again later.'));
assert.equal(more.hidden,false);assert.equal(more.textContent,'Try again');
broken=false;more.click();await settle();
assert.deepEqual(asked,[0,1,1]);assert.equal(more.hidden,true);
assert.ok(dialog.textContent.includes('Value 2')&&dialog.textContent.includes('Value 1'));assert.ok(!dialog.textContent.includes('Try again later.'));
""")


def test_every_scheduling_group_is_listed_when_there_is_more_than_one_page(client_modules):
    run(client_modules, r"""
const {schedulingGroupsPage}=await mod('scheduling_groups.js');
const groups=Array.from({length:101},(_,i)=>({id:'v'+i,group_id:'g'+i,revision:1,actor_id:'a',reason:'x',created_at:'2026-10-01T08:00:00Z',
  definition:{name:'Group '+i,owner_identity_ids:[],co_editor_identity_ids:[],membership:{},primary_priority:i,starts_on:'2026-10-01'}}));
globalThis.fetch=async path=>{const q=new URL(path,'http://x'),from=Number(q.searchParams.get('offset')||0);
  if(q.pathname==='/api/planning-groups')return json({groups:groups.slice(from,from+100),has_more:from+100<groups.length});
  if(q.pathname==='/api/planning-settings')return json({settings:null,definition:{coordinator_identity_ids:[],active_private_drafts_per_owner:null,archive_after_days:null}});
  return json({views:[],defaults:{},bindings:[],identities:[]});};
await schedulingGroupsPage(main,{me:{...ctx.me,identity_id:'me',roles:['coordinator']},zone:'UTC',today:'2026-10-08',fields:[],words:()=>'Everyone'});await settle();
assert.match(document.body.textContent,/101 scheduling groups/);
""")


def test_a_weight_the_server_refuses_is_never_proposed(client_modules):
    run(client_modules, r"""
const {scoreReview}=await mod('score_review.js');
const rule={id:'line-1',who:null,where:null,numbers:{target:{value:1,level:'medium'}},settings:{balance_goal:{weight:2}}};
globalThis.fetch=async path=>json(path.includes('score-review')?{score:{score:90,components:{}},
  lines:[{rule_id:'rule-1',line_id:'line-1',kind:'balance_goal',name:'Fair share',level:'medium',weight:2,lost_points:0,lost_share:0,session_count:1,people_count:1}]}
  :path.includes('catalogue')?{entries:[{id:'fair',name:'Fair share',rule:{id:'rule-1',revision:1,definition:{rule:{on:true,lines:[rule],settings:{}}}}}]}:{views:[],defaults:{}});
main.append(await scoreReview({drafts:[{id:'d1',name:'Draft'}],draft:'d1',label:(_,v)=>v,canPropose:true,chosen(){}},()=>{}));await settle();
const weight=main.querySelectorAll('input').find(n=>n.getAttribute('aria-label')?.startsWith('Weight of'));assert.ok(weight,main.textContent);
// The browser checks a number field against its own limits; this page has none, so they are read as it reads them.
const has=(n,k)=>n.getAttribute(k)??n[k];
N.prototype.checkValidity=function(){const v=this.value;return v===''?!(this.required||this.hasAttribute('required')):Number(v)>=Number(has(this,'min'))&&Number(v)<=Number(has(this,'max')??Infinity);};
for(const refused of ['0','150','']){change(weight,refused);await settle();assert.equal(document.querySelector('dialog'),null,refused);assert.equal(weight.value,'2');}
change(weight,'3');await settle();assert.match(document.querySelector('dialog').textContent,/Propose weight 3/);
""")


def test_one_request_is_said_as_one(client_modules):
    run(client_modules, r"""
const {requestsPage}=await mod('requests.js'),said=[];
const item={id:'r1',revision:1,source:'request',type:'other',kind:'meeting',stage:'waiting',can_decide:true,person_id:'p1',person_name:'Staff 01',impact_count:1,impact:[{day:'2026-10-14',type:'Day duty',publication_id:'pub-1'}],
  start:'2026-10-14T09:00:00+02:00',end:'2026-10-14T10:00:00+02:00',proposed_at:'2026-10-01T09:00:00Z'};
globalThis.fetch=async(path,o)=>String(path).startsWith('/api/commands')?json({records:[item]})
  :json(path.includes('/api/requests/all')?{items:[item],total:1,limit:100,offset:0,has_more:false,counts:{to_decide:1,stages:{waiting:1}},wishes:null}
    :path.includes('table-views')?{views:[],defaults:{}}:{balances:[],offers:[],assignments:[],colleagues:[]});
N.prototype.checkValidity=N.prototype.reportValidity=()=>true;
ctx.me.roles=['coordinator'];ctx.me.identity_id='me';Object.assign(ctx.catalogues,{people:[{id:'p1',display_name:'Staff 01'}]});ctx.refresh=async()=>{};
const press=async(root,words)=>{const b=root.querySelectorAll('button').find(n=>n.textContent.trim()===words||n.getAttribute('aria-label')===words);
  assert.ok(b,words+': '+root.querySelectorAll('button').map(n=>n.textContent).join(' | '));b.click();await settle();};
for(const [verb,word] of [['Decline','declined'],['Approve','approved']]){
  main.replaceChildren();document.querySelectorAll('dialog').forEach(d=>d.remove());
  await requestsPage(ctx,main,{query:new URLSearchParams(),setQuery(){},showDay(){}});await settle();
  const box=main.querySelectorAll('tbody input').find(n=>n.type==='checkbox'||n.getAttribute('type')==='checkbox');box.checked=true;
  box.dispatchEvent(new Event('change',{bubbles:true}));box.dispatchEvent(new Event('click',{bubbles:true}));await settle();
  await press(document.body,verb+' 1');
  const dialog=document.querySelector('dialog');
  if(verb==='Decline'){assert.match(dialog.textContent,/1 request touches the schedule/);
    dialog.querySelector('textarea').value='Synthetic';await press(dialog,'Decline 1');await press(dialog,'Confirm decline 1?');}
  else dialog.querySelector('form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
  await until(()=>document.body.textContent.includes('1 request '+word+'.'));
}
""")
