"""An action a role can never take is decided once, in dom.ts roleAction / roleMenuAction, for every screen:
a reader who may take it gets it; a reader with a stake in the record (owner, co-editor or assignee) sees it disabled
with the capability-derived reason in words; anyone else does not see it. Real compiled client modules in Node."""
import json
import subprocess

from .test_client_menu_keep import SELECTORS
from .test_client_not_yet_reason import AFTER
from .test_client_rules_checkbox_reason import PREAMBLE
from .test_client_toast_save import FAKE_DOM


def test_a_role_action_is_offered_shown_disabled_with_its_reason_or_hidden(client_modules):
    script = FAKE_DOM + SELECTORS + AFTER + f"""
const dom=await import({json.dumps((client_modules / 'dom.js').as_uri())});
const make=()=>{{const b=document.createElement('button');body.append(b);return b;}};
const why='Only approvers change this';
const may=dom.roleAction(make(),true,true,why),stake=dom.roleAction(make(),false,true,why),none=dom.roleAction(make(),false,false,why);
const described=b=>(b.getAttribute('aria-describedby')||'').split(' ').filter(Boolean).map(id=>body.querySelector('#'+id)?.textContent).join(' ');
console.log(JSON.stringify({{may:{{disabled:may.disabled,described:described(may)}},stake:{{disabled:stake.disabled,described:described(stake)}},none}}));
process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {'may': {'disabled': False, 'described': ''},
                                      'stake': {'disabled': True, 'described': 'Only approvers change this'},
                                      'none': None}


def test_role_menu_action_and_only_holders_follow_the_shared_stake_rule(client_modules):
    script = FAKE_DOM + SELECTORS + AFTER + f"""
const dom=await import({json.dumps((client_modules / 'dom.js').as_uri())});
let ran=0;
const item={{label:'Switch off',icon:'close',run:()=>{{ran++;}}}};
const why=dom.onlyHolders('planning.configure','change scheduling groups');
const may=dom.roleMenuAction(item,true,false,why);
const stake=dom.roleMenuAction(item,false,true,why);
const none=dom.roleMenuAction(item,false,false,why);
may.run();
stake.run();
console.log(JSON.stringify({{
  why,
  approverWhy:dom.onlyHolders(dom.CAPABILITY.APPROVER,'activate review routes'),
  draftWhy:dom.onlyHolders('planning.draft','change a draft rota'),
  proposeWhy:dom.onlyHolders('rule.propose','propose department rule changes'),
  mayDisabled:!!may.disabled,
  mayHint:may.hint||'',
  stakeDisabled:!!stake.disabled,
  stakeHint:stake.hint||'',
  none,
  ran,
}}));
process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got['why'] == 'Only Admins change scheduling groups.'
    assert got['approverWhy'] == 'Only Approvers activate review routes.'
    assert got['draftWhy'] == 'Only Coordinators change a draft rota.'
    assert got['proposeWhy'] == 'Only Admins and Coordinators propose department rule changes.'
    assert got['mayDisabled'] is False and got['mayHint'] == ''
    assert got['stakeDisabled'] is True and got['stakeHint'] == got['why']
    assert got['none'] is None
    assert got['ran'] == 1


def test_governance_review_routes_uses_shared_role_action_for_author_stake_vs_bystander(client_modules):
    dom_url = (client_modules / 'dom.js').as_uri()
    gov_url = (client_modules / 'governance.js').as_uri()
    script = PREAMBLE + f"""
const dom=await import({json.dumps(dom_url)});
const gov=await import({json.dumps(gov_url)});
const route={{
  id:'route-1',revision:1,name:'Proposed route',purpose:'rota',status:'proposed',
  starts_on:'2026-10-01',ends_on:null,created_by:'admin-owner',
  definition:{{steps:[{{key:'review',label:'Independent review',role:'approver',approvals_required:1,deadline_hours:48}}],urgent_steps:[]}},
}};
globalThis.fetch=async(url)=>{{
  const s=String(url);
  const payload=s.includes('self-approval')?{{permissions:[]}}:s.includes('delegation')?{{delegations:[]}}:s.includes('table-views')?{{views:[]}}:{{routes:[route],total:1,has_more:false}};
  return {{
    ok:true,status:200,headers:{{get:()=>'application/json'}},
    text:async()=>JSON.stringify(payload),
    json:async()=>payload,
  }};
}};
const described=(root,b)=>(b.getAttribute('aria-describedby')||'').split(' ').filter(Boolean)
  .map(id=>root.querySelector('#'+id)?.textContent||document.body.querySelector('#'+id)?.textContent||'').join(' ').trim();
async function inspect(id,roles){{
  const host=document.createElement('div');
  document.body.append(host);
  const ctx={{
    me:{{identity_id:id,roles,organisation:{{id:'org-1',week_start:0,timezone:'UTC'}},department:{{id:'dept-1',display_settings:{{}}}},self_approval_permissions:[]}},
    permits:(...keys)=>keys.some(k=>dom.hasAccess(roles,k)),
    catalogues:{{people:[]}},
    refresh:async()=>{{}},
    navigate:()=>{{}},
  }};
  await gov.routingPage(ctx,host,{{phone:false}});
  await new Promise(r=>queueMicrotask(r));
  const btn=host.querySelectorAll('button').find(b=>b.textContent==='Activate route')||null;
  const result=btn?{{present:true,disabled:!!btn.disabled,why:described(host,btn)}}:{{present:false,disabled:false,why:''}};
  host.remove();
  return result;
}}
const approver=await inspect('app-1',['approver']);
const authorAdmin=await inspect('admin-owner',['admin']);
const bystander=await inspect('coord-1',['coordinator']);
console.log(JSON.stringify({{approver,authorAdmin,bystander}}));
process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stdout[-1000:] + out.stderr[-2000:]
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got['approver'] == {'present': True, 'disabled': False, 'why': ''}
    assert got['authorAdmin'] == {'present': True, 'disabled': True, 'why': 'Only Approvers activate review routes.'}
    assert got['bystander'] == {'present': False, 'disabled': False, 'why': ''}


def test_scheduling_groups_uses_shared_role_action_and_menu_action(client_modules):
    dom_url = (client_modules / 'dom.js').as_uri()
    sg_url = (client_modules / 'scheduling_groups.js').as_uri()
    script = PREAMBLE + f"""
const dom=await import({json.dumps(dom_url)});
const sg=await import({json.dumps(sg_url)});
const group={{
  group_id:'grp-1',id:'ver-1',revision:1,
  owner_names:['Dr. Elena Parker'],
  definition:{{name:'Core Team',owner_identity_ids:['coord-owner'],co_editor_identity_ids:['coord-co'],membership:null,primary_priority:1,starts_on:'2026-10-01',ends_on:null,active:true}},
}};
const settings={{coordinator_identity_ids:['coord-owner'],group_lookahead:'coupled',archive_after_days:90,revision:1}};
globalThis.fetch=async(url)=>{{
  const s=String(url);
  const payload=s.includes('planning-settings')?{{definition:settings,revision:1}}:s.includes('table-views')?{{views:[]}}:s.includes('/api/access')?{{bindings:[],identities:[{{id:'coord-owner',display_name:'Dr. Elena Parker',roles:['coordinator']}},{{id:'coord-co',display_name:'Dr. Keiko Al Cooper',roles:['coordinator']}}]}}:{{groups:[group]}};
  return {{ok:true,status:200,headers:{{get:()=>'application/json'}},text:async()=>JSON.stringify(payload),json:async()=>payload}};
}};
const described=(root,b)=>(b.getAttribute('aria-describedby')||'').split(' ').filter(Boolean)
  .map(id=>root.querySelector('#'+id)?.textContent||document.body.querySelector('#'+id)?.textContent||'').join(' ').trim();
async function inspect(id,roles){{
  const host=document.createElement('div');
  document.body.append(host);
  await sg.schedulingGroupsPage(host,{{
    me:{{identity_id:id,roles}},
    today:'2026-10-04',zone:'UTC',fields:[],people:[],words:()=>'Everyone',refresh:async()=>{{}},
  }});
  await new Promise(r=>queueMicrotask(r));
  const edit=host.querySelectorAll('button').find(b=>b.getAttribute('aria-label')==='Edit Core Team')||null;
  const more=host.querySelectorAll('button').find(b=>(b.getAttribute('aria-label')||'').startsWith('More actions'))||null;
  let switchItem=null;
  if(more){{
    more.click();
    const menuItems=document.body.querySelectorAll('[role=menuitem]');
    const sw=menuItems.find(m=>(m.textContent||'').includes('Switch off'))||null;
    if(sw)switchItem={{disabled:!!sw.disabled,text:sw.textContent}};
    dom.closePopover();
  }}
  const res={{
    // A row's Edit is held in place (aria-disabled): its reason is a tip and a description, not words on every row.
    edit:edit?{{present:true,held:edit.getAttribute('aria-disabled')==='true',tip:edit.dataset.tip||'',why:described(host,edit)}}:{{present:false,held:false,tip:'',why:''}},
    switchItem,
  }};
  host.remove();
  return res;
}}
const admin=await inspect('admin-1',['admin']);
const owner=await inspect('coord-owner',['coordinator']);
const coEditor=await inspect('coord-co',['coordinator']);
const bystander=await inspect('coord-other',['coordinator']);
console.log(JSON.stringify({{admin,owner,coEditor,bystander}}));
process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stdout[-1000:] + out.stderr[-2000:]
    got = json.loads(out.stdout.strip().splitlines()[-1])
    expected_why = 'Only Admins change scheduling groups.'
    assert got['admin']['edit'] == {'present': True, 'held': False, 'tip': '', 'why': ''}
    assert got['admin']['switchItem'] is not None and got['admin']['switchItem']['disabled'] is False
    for stakeholder in ('owner', 'coEditor'):
        assert got[stakeholder]['edit'] == {'present': True, 'held': True, 'tip': expected_why, 'why': expected_why}
        assert got[stakeholder]['switchItem'] is not None
        assert got[stakeholder]['switchItem']['disabled'] is True
        assert expected_why in got[stakeholder]['switchItem']['text']
    assert got['bystander']['edit'] == {'present': False, 'held': False, 'tip': '', 'why': ''}
    assert got['bystander']['switchItem'] is None
