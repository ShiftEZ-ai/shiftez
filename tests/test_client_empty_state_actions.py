"""Empty states on Requests (desktop and phone) and Access and approvals carry their real permission-gated
next-step actions instead of pointing at hidden or easy-to-miss header controls.
Runs the real compiled client modules in Node against the shared fake DOM (no browser)."""
import json
from pathlib import Path
import subprocess

from tests.test_client_empty_picker_next_steps import PICKER_DOM

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / 'apps/web/src'

# Extend PICKER_DOM with Element, matchMedia, and minimal search/dialog helpers for requestsPage and dataTable.
EMPTY_STATE_DOM = PICKER_DOM + r"""
const billingOnly=()=>false,billingAccount=()=>false,allowed=()=>true;
globalThis.Element=N;
let _phoneMatches=false;
const _mqlListeners=new Set();
globalThis.matchMedia=q=>{
  const isPhone=String(q).includes('720px');
  return {
    get matches(){return isPhone?_phoneMatches:false;},
    media:q,
    addEventListener:(_t,fn)=>{if(isPhone)_mqlListeners.add(fn);},
    removeEventListener:(_t,fn)=>{_mqlListeners.delete(fn);},
  };
};
globalThis.setPhoneMode=v=>{_phoneMatches=!!v;};
globalThis.URLSearchParams=URLSearchParams;
globalThis.AbortController=AbortController;
globalThis.IntersectionObserver=class{observe(){}unobserve(){}disconnect(){}};
Object.defineProperty(N.prototype,'scrollWidth',{get(){return 0;},configurable:true});
Object.defineProperty(N.prototype,'clientWidth',{get(){return 0;},configurable:true});
Object.defineProperty(HTMLInputElement.prototype,'placeholder',{
  get(){return this.attrs.placeholder||'';},
  set(v){this.attrs.placeholder=String(v);},
  configurable:true,
});
const _origMatches=N.prototype.matches;
N.prototype.matches=function(s){
  if(s==='h2'||s==='h1'||s==='h3')return this.tagName===s.toUpperCase();
  if(s==='input[type="search"]')return this.tagName==='INPUT'&&this.attrs.type==='search';
  if(s==='dialog h2')return this.tagName==='H2'&&!!this.closest('dialog');
  if(s==='.empty-state h2')return this.tagName==='H2'&&!!this.closest('.empty-state');
  if(s==='.empty-state p')return this.tagName==='P'&&!!this.closest('.empty-state');
  return _origMatches.call(this,s);
};
globalThis.window.location=globalThis.location;
globalThis.window.history=globalThis.history;
globalThis.window.matchMedia=globalThis.matchMedia;
globalThis.window.requestAnimationFrame=fn=>{fn(0);return 0;};
globalThis.window.cancelAnimationFrame=()=>{};
globalThis.document.getElementById=id=>document.body.all().find(n=>n.attrs.id===id)||null;
"""


def run(client_modules, body):
    dom_url = (client_modules / 'dom.js').as_uri()
    api_url = (client_modules / 'api.js').as_uri()
    script = (
        EMPTY_STATE_DOM
        + f"const MODS={json.dumps(str(client_modules))};const {{pathToFileURL}}=await import('node:url');"
          f"const DOM_URL={json.dumps(dom_url)},API_URL={json.dumps(api_url)};"
          "const mod=f=>import(pathToFileURL(MODS+'/'+f).href);"
        + body
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_requests_empty_state_carries_action_on_desktop_and_phone_and_respects_permissions(client_modules):
    """Empty Requests list carries the New request button inside .empty-state on desktop and phone when permitted,
    never names a control that disappears at phone width, keeps the phone header plus labelled for screen readers,
    hides duplicate desktop header CTA while empty (restoring it when rows load), omits unauthorized buttons for
    read-only roles, and keeps filtered-to-zero distinct."""
    got = run(client_modules, r"""
const dom=await import(DOM_URL);
const api=await import(API_URL);
const req=await mod('requests.js');

let nextPage={items:[],total:0,limit:100,offset:0,has_more:false,counts:{to_decide:0,stages:{}},wishes:null};
globalThis.fetch=async url=>{
  const u=String(url);
  if(u.includes('/api/requests/all')){
    return {ok:true,status:200,headers:new Headers({'content-type':'application/json'}),json:async()=>nextPage,text:async()=>JSON.stringify(nextPage)};
  }
  if(u.includes('/api/my-leave-balances')||u.includes('/api/overtime-eligibility')||u.includes('/api/swaps/options')||u.includes('/api/table-views')){
    const body=u.includes('swaps/options')?{assignments:[],colleagues:[]}:u.includes('table-views')?{views:[],defaults:{}}:u.includes('overtime')?{eligible:false}:{balances:[]};
    return {ok:true,status:200,headers:new Headers({'content-type':'application/json'}),json:async()=>body,text:async()=>JSON.stringify(body)};
  }
  return {ok:true,status:200,headers:new Headers({'content-type':'application/json'}),json:async()=>({}),text:async()=>'{}'};
};

const makeCtx=(roles,person_id)=>({
  ...ctx,
  me:{roles,person_id,identity_id:'id-1',staff_swap_access:false,organisation:{timezone:'UTC',week_start:0}},
  permits:(...ks)=>ks.some(k=>dom.hasAccess(roles,k)),
  catalogues:{people:[],leave_types:[],duty_types:[],assignment_types:[],locations:[],categories:[],tags:[]},
  refresh:async()=>{},
  navigate:()=>{},
});

const mount=async(roles,person_id,phone,queryStr='')=>{
  setPhoneMode(phone);
  document.body.replaceChildren();
  const topbar=dom.el('div',{class:'topbar'},dom.el('div',{class:'page-actions'}));
  const main=dom.el('main',{id:'main'});
  document.body.append(topbar,main);
  await req.requestsPage(makeCtx(roles,person_id),main,{
    query:new URLSearchParams(queryStr),
    setQuery:()=>{},
    showDay:()=>{},
  });
  // Simulate app.ts liftHeader moving the section-head actions into .topbar .page-actions.
  const head=main.children[0];
  if(head&&head.classList.contains('section-head')){
    const acts=head.querySelector('.actions');
    if(acts)topbar.querySelector('.page-actions').replaceChildren(...acts.children);
    head.remove();
  }
  const emptyBox=main.querySelector('.empty-state');
  const emptyTitle=emptyBox?.querySelector('h2')?.textContent||'';
  const emptyDesc=emptyBox?.querySelector('p')?.textContent||'';
  const emptyBtns=emptyBox?emptyBox.querySelectorAll('button').map(b=>({text:b.textContent.trim(),label:b.attrs['aria-label']||''})):[];
  const headerBtns=topbar.querySelector('.page-actions').querySelectorAll('button').map(b=>({
    text:b.textContent.trim(),
    label:b.attrs['aria-label']||'',
    tip:b.attrs['data-tip']||'',
    cls:b.className,
  }));
  return {topbar,main,emptyBox,emptyTitle,emptyDesc,emptyBtns,headerBtns};
};

// 1. Linked staff on phone (empty): header has labelled plus icon; empty state carries visible "New request" button.
nextPage={items:[],total:0,limit:100,offset:0,has_more:false,counts:{to_decide:0,stages:{}},wishes:null};
const staffPhone=await mount(['staff'],'p1',true);
staffPhone.emptyBox.querySelector('button').click();
const phoneDialogTitle=document.querySelector('dialog h2')?.textContent||'';
document.querySelector('dialog')?.remove();

// 2. Linked staff on desktop (empty): empty state carries the single "New request" button; no duplicate in header.
const staffDesktop=await mount(['staff'],'p1',false);
staffDesktop.emptyBox.querySelector('button').click();
const desktopDialogTitle=document.querySelector('dialog h2')?.textContent||'';
document.querySelector('dialog')?.remove();

// When a row arrives via in-place refresh on desktop, the header button returns.
nextPage={items:[{id:'r1',source:'request',type:'leave',kind:'leave',stage:'waiting',title:'Annual',person_id:'p1',person_name:'Staff One',start:'2026-12-20T08:00:00Z',end:'2026-12-21T08:00:00Z',proposed_at:'2026-12-15T00:00:00Z'}],total:1,limit:100,offset:0,has_more:false,counts:{to_decide:0,stages:{waiting:1}},wishes:null};
await req.refreshRequests();
const desktopHeaderAfterLoad=staffDesktop.topbar.querySelector('.page-actions').querySelectorAll('button').map(b=>b.textContent.trim());

// 2b. Populated desktop Requests built off-screen before swap + liftHeader keeps "New request" in head (never steals into old topbar).
setPhoneMode(false);
document.body.replaceChildren();
const prevTopbar=dom.el('div',{class:'topbar'},dom.el('div',{class:'page-actions'},dom.el('button',{},'Previous action')));
const swapMain=dom.el('main',{id:'main'});
document.body.append(prevTopbar,swapMain);
const detachedStage=dom.el('div');
await req.requestsPage(makeCtx(['staff'],'p1'),detachedStage,{
  query:new URLSearchParams(''),
  setQuery:()=>{},
  showDay:()=>{},
});
const prevTopbarBeforeSwap=prevTopbar.querySelector('.page-actions').querySelectorAll('button').map(b=>b.textContent.trim());
swapMain.replaceChildren(...detachedStage.children);
const swapHead=swapMain.children[0];
if(swapHead&&swapHead.classList.contains('section-head')){
  const acts=swapHead.querySelector('.actions');
  if(acts)prevTopbar.querySelector('.page-actions').replaceChildren(...acts.children);
  swapHead.remove();
}
const populatedHeaderAfterLift=prevTopbar.querySelector('.page-actions').querySelectorAll('button').map(b=>b.textContent.trim());

// 3. Filtered-to-zero (link filter ?type=swap) on desktop and phone: stays "No matching requests", no empty-state New request button.
nextPage={items:[],total:0,limit:100,offset:0,has_more:false,counts:{to_decide:0,stages:{}},wishes:null};
const filteredDesktop=await mount(['staff'],'p1',false,'type=swap');
const filteredPhone=await mount(['staff'],'p1',true,'type=swap');

// 4. Read-only roles (auditor, approver, unlinked staff): zero New request buttons anywhere.
const auditorPhone=await mount(['auditor'],null,true);
const approverDesktop=await mount(['approver'],null,false);
const unlinkedPhone=await mount(['staff'],null,true);

console.log(JSON.stringify({
  staffPhone:{title:staffPhone.emptyTitle,desc:staffPhone.emptyDesc,emptyBtns:staffPhone.emptyBtns,headerBtns:staffPhone.headerBtns,dialogTitle:phoneDialogTitle},
  staffDesktop:{title:staffDesktop.emptyTitle,desc:staffDesktop.emptyDesc,emptyBtns:staffDesktop.emptyBtns,headerBtns:staffDesktop.headerBtns,dialogTitle:desktopDialogTitle,headerAfterLoad:desktopHeaderAfterLoad},
  populatedOffscreen:{prevTopbarBeforeSwap,populatedHeaderAfterLift},
  filteredDesktop:{title:filteredDesktop.emptyTitle,emptyBtns:filteredDesktop.emptyBtns,headerBtns:filteredDesktop.headerBtns},
  filteredPhone:{title:filteredPhone.emptyTitle,emptyBtns:filteredPhone.emptyBtns,headerBtns:filteredPhone.headerBtns},
  auditorPhone:{title:auditorPhone.emptyTitle,emptyBtns:auditorPhone.emptyBtns,headerBtns:auditorPhone.headerBtns},
  approverDesktop:{title:approverDesktop.emptyTitle,emptyBtns:approverDesktop.emptyBtns,headerBtns:approverDesktop.headerBtns},
  unlinkedPhone:{title:unlinkedPhone.emptyTitle,emptyBtns:unlinkedPhone.emptyBtns,headerBtns:unlinkedPhone.headerBtns},
  failures,
}));
process.exit(0);
""")
    assert got['failures'] == [], got

    # Phone empty Requests: copy does not point to an unshown label; empty state carries "New request"; header plus is labelled.
    sp = got['staffPhone']
    assert sp['title'] == 'No requests yet', sp
    assert 'with New request' not in sp['desc'], sp
    assert sp['desc'] == 'Ask for leave, a wish or a swap.', sp
    assert [b['text'] for b in sp['emptyBtns']] == ['New request'], sp
    assert sp['dialogTitle'] == 'New request', sp
    assert len(sp['headerBtns']) == 1, sp
    assert sp['headerBtns'][0]['label'] == 'New request' and sp['headerBtns'][0]['tip'] == 'New request', sp
    assert 'phone-primary' in sp['headerBtns'][0]['cls'], sp

    # Desktop empty Requests: single primary "New request" inside empty state; header restores once a row loads.
    sd = got['staffDesktop']
    assert sd['title'] == 'No requests yet', sd
    assert 'with New request' not in sd['desc'], sd
    assert [b['text'] for b in sd['emptyBtns']] == ['New request'], sd
    assert [b['text'] for b in sd['headerBtns']] == ['Import requests'], sd
    assert 'secondary' in sd['headerBtns'][0]['cls'], sd
    assert sd['dialogTitle'] == 'New request', sd
    assert sd['headerAfterLoad'] == ['Import requests', 'New request'], sd

    # Populated desktop Requests built off-screen must not pollute old topbar and must keep "New request" after liftHeader.
    assert got['populatedOffscreen']['prevTopbarBeforeSwap'] == ['Previous action'], got['populatedOffscreen']
    assert got['populatedOffscreen']['populatedHeaderAfterLift'] == ['Import requests', 'New request'], got['populatedOffscreen']

    # Filtered-to-zero stays distinct on both desktop and phone (no empty-state New request button; header CTA available).
    assert got['filteredDesktop']['title'] == 'No matching requests', got['filteredDesktop']
    assert all(b['text'] != 'New request' for b in got['filteredDesktop']['emptyBtns']), got['filteredDesktop']
    assert [b['text'] for b in got['filteredDesktop']['headerBtns']] == ['Import requests', 'New request'], got['filteredDesktop']
    assert got['filteredPhone']['title'] == 'No matching requests', got['filteredPhone']
    assert all(b['text'] != 'New request' for b in got['filteredPhone']['emptyBtns']), got['filteredPhone']

    # Read-only / non-creating roles never see a New request button.
    assert got['auditorPhone']['emptyBtns'] == [] and got['auditorPhone']['headerBtns'] == [], got['auditorPhone']
    assert got['approverDesktop']['headerBtns'] == [], got['approverDesktop']
    assert all(b['text'] != 'New request' for b in got['approverDesktop']['emptyBtns']), got['approverDesktop']
    assert got['unlinkedPhone']['emptyBtns'] == [] and got['unlinkedPhone']['headerBtns'] == [], got['unlinkedPhone']


def test_access_people_empty_state_carries_invite_action_and_distinguishes_filtered_zero(client_modules):
    """Access and approvals People & roles empty state carries Invite person (opening inviteDialog) for admins when
    invitations are enabled, Add institutional sign-in when invitations are off, read-only copy without a button for
    non-admins, and keeps filtered-to-zero distinct."""
    got = run(client_modules, r"""
const dom=await import(DOM_URL);
const accounts=await mod('accounts.js');
const tv=await mod('table_view.js');

globalThis.fetch=async()=>({ok:true,status:200,headers:new Headers({'content-type':'application/json'}),json:async()=>({views:[],defaults:{}}),text:async()=>'{}'});

const buildTable=(opts,rows)=>{
  document.body.replaceChildren();
  const spec=accounts.accessPeopleEmptyState(opts);
  let institutionalClicked=0;
  const openInvite=()=>accounts.inviteDialog(
    [{value:'p1',label:'Person One'}],
    async()=>{},
    [{value:'staff',label:'Staff'}],
  );
  const table=tv.dataTable({
    id:'access-test-'+Math.random().toString(36).slice(2),
    noun:['person','people'],
    rows,
    rowId:r=>r.id,
    searchLabel:'Search people with access',
    searchPlaceholder:'Name',
    empty:[spec.title,spec.description],
    emptyIcon:'people',
    emptyAction:spec.actionLabel==='Invite person'?()=>dom.withIcon(dom.button('Invite person',openInvite,'primary'),'plus')
      :spec.actionLabel==='Add institutional sign-in'?()=>dom.withIcon(dom.button('Add institutional sign-in',()=>{institutionalClicked++;},'primary'),'plus')
      :undefined,
    columns:[
      {key:'name',label:'Person',text:r=>r.display_name,cell:r=>r.display_name},
      {key:'status',label:'Status',facet:r=>r.status,cell:r=>r.status},
    ],
  });
  document.body.append(table.root);
  return {spec,table,institutionalClicked:()=>institutionalClicked};
};

// 1. Admin with accounts enabled, truly empty -> Invite person inside empty state opens inviteDialog.
const adminInvite=buildTable({admin:true,accountsEnabled:true},[]);
const emptyBox=adminInvite.table.root.querySelector('.empty-state');
const inviteBtn=emptyBox.querySelector('button');
inviteBtn.click();
const inviteDialogTitle=document.querySelector('dialog h2')?.textContent||'';
document.querySelector('dialog')?.remove();

// 2. Admin with accounts disabled, truly empty -> Add institutional sign-in inside empty state.
const adminInst=buildTable({admin:true,accountsEnabled:false},[]);
const instBtns=adminInst.table.root.querySelector('.empty-state').querySelectorAll('button');
instBtns[0].click();

// 3. Non-admin viewer (e.g. operator), truly empty -> read-only copy, zero buttons.
const readOnly=buildTable({admin:false,accountsEnabled:true},[]);
const roBox=readOnly.table.root.querySelector('.empty-state');

// 4. Admin with existing rows, filtered to zero via search -> "No matching people", NO Invite person button.
const filtered=buildTable({admin:true,accountsEnabled:true},[{id:'i1',display_name:'Alex Example',status:'Active'}]);
const search=filtered.table.root.querySelector('input[type="search"]');
search.value='nobody-matches-this';
search.dispatchEvent(new Event('input',{bubbles:true}));
const filtBox=filtered.table.root.querySelector('.empty-state');

console.log(JSON.stringify({
  adminInvite:{
    title:emptyBox.querySelector('h2')?.textContent||'',
    desc:emptyBox.querySelector('p')?.textContent||'',
    btn:inviteBtn?.textContent.trim()||'',
    dialogTitle:inviteDialogTitle,
  },
  adminInst:{
    title:adminInst.table.root.querySelector('.empty-state h2')?.textContent||'',
    desc:adminInst.table.root.querySelector('.empty-state p')?.textContent||'',
    btns:instBtns.map(b=>b.textContent.trim()),
    clicked:adminInst.institutionalClicked(),
  },
  readOnly:{
    title:roBox.querySelector('h2')?.textContent||'',
    desc:roBox.querySelector('p')?.textContent||'',
    btns:roBox.querySelectorAll('button').map(b=>b.textContent.trim()),
  },
  filtered:{
    title:filtBox?.querySelector('h2')?.textContent||'',
    btns:filtBox?filtBox.querySelectorAll('button').map(b=>b.textContent.trim()):[],
  },
  failures,
}));
process.exit(0);
""")
    assert got['failures'] == [], got

    ai = got['adminInvite']
    assert ai['title'] == 'No people can sign in yet', ai
    assert 'Invite' in ai['desc'], ai
    assert ai['btn'] == 'Invite person', ai
    assert ai['dialogTitle'] == 'Invite a person', ai

    inst = got['adminInst']
    assert inst['title'] == 'No people can sign in yet', inst
    assert inst['btns'] == ['Add institutional sign-in'], inst
    assert inst['clicked'] == 1, inst

    ro = got['readOnly']
    assert ro['title'] == 'No people can sign in yet', ro
    assert 'administrator' in ro['desc'], ro
    assert ro['btns'] == [], ro

    filt = got['filtered']
    assert filt['title'] == 'No matching people', filt
    assert 'Invite person' not in filt['btns'], filt


def test_app_wires_access_empty_state_with_matching_permission_gate():
    app = (WEB / 'app.ts').read_text(encoding='utf-8')
    fn = app[app.index('async function accessPage('):app.index('let operationsOffset=')]
    assert 'accessPeopleEmptyState({admin,accountsEnabled:!!access.accounts_enabled})' in fn
    assert "empty:[emptySpec.title,emptySpec.description]" in fn
    assert "emptyAction:emptySpec.actionLabel==='Invite person'" in fn
    assert "button('Invite person',openInvite,'primary')" in fn
    assert 'identities.length?invite:null' in fn
