"""Scheduling-group editor pickers show active non-schedulers as unavailable with a plain-language reason,
keep them strictly unselectable across pointer/keyboard/select-all/submit flows, rank active schedulers first,
and exclude disabled sign-in accounts. Runs the real compiled client modules in Node (no browser)."""
import json
import subprocess

from tests.test_client_empty_picker_next_steps import PICKER_DOM


def run_node(client_modules, body):
    script = (
        PICKER_DOM
        + "globalThis.Element=N;globalThis.HTMLElement=N;globalThis.Node=N;"
          "Object.defineProperty(HTMLInputElement.prototype,'placeholder',{get(){return this.attrs.placeholder||'';},set(v){this.attrs.placeholder=String(v);},configurable:true});"
          "globalThis.sessionStorage={getItem:()=>null,setItem(){},removeItem(){}};"
          "globalThis.location=globalThis.location||{hash:'',pathname:'/',search:'',href:'http://localhost/'};"
          "document.cookie='';"
        + f"const CLIENT_DIR={json.dumps(str(client_modules))};"
          "const {pathToFileURL}=await import('node:url');"
          "const loadClient=f=>import(pathToFileURL(CLIENT_DIR+'/'+f).href);"
        + body
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_scheduling_editor_choices_ranks_active_schedulers_first_and_explains_non_schedulers(client_modules):
    access = {
        'identities': [
            {'id': 'id-staff', 'display_name': 'Staff 01 (test)', 'disabled': False},
            {'id': 'id-disabled', 'display_name': 'Disabled Scheduler (test)', 'disabled': True},
            {'id': 'id-coord', 'display_name': 'Coordinator 01 (test)', 'disabled': False},
            {'id': 'id-revoked', 'display_name': 'Former Coordinator (test)', 'disabled': False},
            {'id': 'id-future', 'display_name': 'Future Coordinator (test)', 'disabled': False},
            {'id': 'id-ended', 'display_name': 'Ended Coordinator (test)', 'disabled': False},
            {'id': 'id-admin', 'display_name': 'Admin 01 (test)', 'disabled': False},
            {'id': 'id-unbound', 'display_name': 'Unbound Account (test)', 'disabled': False},
        ],
        'bindings': [
            {'identity_id': 'id-staff', 'role': 'staff', 'starts_on': '2026-01-01', 'ends_on': None},
            {'identity_id': 'id-disabled', 'role': 'coordinator', 'starts_on': '2026-01-01', 'ends_on': None},
            {'identity_id': 'id-coord', 'role': 'coordinator', 'starts_on': '2026-01-01', 'ends_on': None},
            {'identity_id': 'id-revoked', 'role': 'coordinator', 'revoked': True, 'starts_on': '2026-01-01', 'ends_on': None},
            {'identity_id': 'id-future', 'role': 'coordinator', 'starts_on': '2026-10-05', 'ends_on': None},
            {'identity_id': 'id-ended', 'role': 'coordinator', 'starts_on': '2026-01-01', 'ends_on': '2026-10-04'},
            {'identity_id': 'id-admin', 'role': 'admin', 'starts_on': '2026-01-01', 'ends_on': None},
        ],
    }
    got = run_node(
        client_modules,
        f"const sg=await loadClient('scheduling_groups.js');"
        f"const access={json.dumps(access)};"
        "const asAdmin=sg.schedulingEditorChoices(access,'2026-10-04',['admin']);"
        "const asOther=sg.schedulingEditorChoices(access,'2026-10-04',['coordinator']);"
        "console.log(JSON.stringify({asAdmin,asOther}));process.exit(0);",
    )
    as_admin = got['asAdmin']
    # Disabled account is excluded even though it has a live coordinator binding.
    assert [c['value'] for c in as_admin] == [
        'id-coord', 'id-admin',
        'id-staff', 'id-revoked', 'id-future', 'id-ended', 'id-unbound',
    ]
    # Active schedulers appear first and remain selectable without disabled hints.
    for choice in as_admin[:2]:
        assert not choice.get('disabled'), choice
        assert not choice.get('hint'), choice
    # Active non-schedulers appear after schedulers as disabled with a clear reason pointing to Access & approvals.
    for choice in as_admin[2:]:
        assert choice['disabled'] is True, choice
        assert choice['hint'] == 'Needs scheduling permission · grant Coordinator in Access & approvals'
    # A viewer without role.grant sees who grants scheduling permission.
    assert got['asOther'][2]['hint'] == 'Needs scheduling permission · Admins grant Coordinator in Access & approvals'


def test_scheduling_group_picker_keeps_unavailable_identities_unselectable_and_submits_only_schedulers(client_modules):
    got = run_node(
        client_modules,
        r"""
const sg=await loadClient('scheduling_groups.js');
const posted=[];
const access={
  identities:[
    {id:'id-approver',display_name:'Approver 01 (test)',disabled:false},
    {id:'id-disabled',display_name:'Disabled Scheduler (test)',disabled:true},
    {id:'id-coord-1',display_name:'Coordinator 01 (test)',disabled:false},
    {id:'id-staff',display_name:'Staff 01 (test)',disabled:false},
    {id:'id-coord-2',display_name:'Coordinator 02 (test)',disabled:false},
  ],
  bindings:[
    {identity_id:'id-approver',role:'approver',starts_on:'2026-01-01',ends_on:null},
    {identity_id:'id-disabled',role:'coordinator',starts_on:'2026-01-01',ends_on:null},
    {identity_id:'id-coord-1',role:'coordinator',starts_on:'2026-01-01',ends_on:null},
    {identity_id:'id-staff',role:'staff',starts_on:'2026-01-01',ends_on:null},
    {identity_id:'id-coord-2',role:'coordinator',starts_on:'2026-01-01',ends_on:null},
  ],
};
const groups=[{
  id:'gv-1',group_id:'g-1',revision:1,actor_id:'id-admin',reason:'Initial setup',created_at:'2026-10-01T08:00:00Z',
  definition:{
    name:'Group A',owner_identity_ids:['id-coord-2'],co_editor_identity_ids:[],
    membership:{match:'all',conditions:[{field:'person_ids',values:['p-1']}]},
    primary_priority:1,starts_on:'2026-10-01',ends_on:null,active:true,
  },
}];
const settingsReply={
  settings:{id:'sv-1',revision:1,actor_id:'id-admin',reason:'Initial settings',created_at:'2026-10-01T08:00:00Z',
    definition:{coordinator_identity_ids:['id-coord-1'],active_private_drafts_per_owner:null,archive_after_days:null}},
  definition:{coordinator_identity_ids:['id-coord-1'],active_private_drafts_per_owner:null,archive_after_days:null},
};
globalThis.fetch=async(url,init={})=>{
  const path=String(url);
  if(path.startsWith('/api/commands')){
    const body=JSON.parse(init.body||'{}');
    posted.push(body);
    return new Response(JSON.stringify({settings:settingsReply.settings,group:groups[0]}),{status:200,headers:{'content-type':'application/json'}});
  }
  const payload=path.startsWith('/api/planning-groups')?{groups}
    :path.startsWith('/api/planning-settings')?settingsReply
    :path.startsWith('/api/access')?access
    :{};
  return new Response(JSON.stringify(payload),{status:200,headers:{'content-type':'application/json'}});
};
const host=document.createElement('div');
document.body.append(host);
await sg.schedulingGroupsPage(host,{
  me:{identity_id:'id-admin',display_name:'Admin 01 (test)',roles:['admin','coordinator'],organisation:{name:'Org',timezone:'UTC',week_start:0}},
  zone:'UTC',today:'2026-10-04',
  fields:[{key:'person_ids',label:'Person',kind:'choice',choices:[{value:'p-1',label:'Member 01 (test)'}]}],
  words:()=>'Member 01 (test)',
});

// 1. Open Edit on existing group -> inspect Responsible picker, try clicking/keyboard/select-all on unavailable rows.
const editGroupBtn=host.querySelectorAll('button').find(b=>b.getAttribute('aria-label')==='Edit Group A');
editGroupBtn.click();
const groupDlg=[...document.querySelectorAll('dialog')].at(-1);
const respField=groupDlg.querySelectorAll('.pick-field').find(f=>f.textContent.includes('Responsible'));
const respTrigger=respField.querySelector('.pick-button');
respTrigger.click();
const panel=document.querySelector('.picker');
const optionRows=panel.querySelectorAll('.picker-row');
const inspectRows=optionRows.map(r=>{
  const descId=r.getAttribute('aria-describedby');
  return {
    label:r.getAttribute('aria-label'),
    disabledAttr:r.getAttribute('aria-disabled'),
    hasDisabledClass:r.classList.contains('disabled'),
    checked:r.getAttribute('aria-checked'),
    boxDisabled:!!r.querySelector('input')?.disabled,
    hint:descId?panel.querySelector('#'+descId)?.textContent||'':'',
  };
});
const nativeOptions=respField.querySelector('select').querySelectorAll('option').map(o=>({
  value:o.value,disabled:!!o.disabled,selected:!!o.selected,
}));

// Attempt to select unavailable row via click, checkbox click, Enter, and Space.
const unavailableRow=optionRows.find(r=>r.getAttribute('aria-label')==='Approver 01 (test)');
unavailableRow.click();
unavailableRow.querySelector('input').click();
const search=panel.querySelector('.picker-search');
// Move active highlight to index 2 (first unavailable row) and press Enter and Space.
search.dispatchEvent(Object.assign(new Event('keydown',{bubbles:true,cancelable:true}),{key:'ArrowDown'}));
search.dispatchEvent(Object.assign(new Event('keydown',{bubbles:true,cancelable:true}),{key:'ArrowDown'}));
search.dispatchEvent(Object.assign(new Event('keydown',{bubbles:true,cancelable:true}),{key:'Enter'}));
search.dispatchEvent(Object.assign(new Event('keydown',{bubbles:true,cancelable:true}),{key:' '}));
const afterDisabledAttempts=respField.querySelector('select').querySelectorAll('option').filter(o=>o.selected).map(o=>o.value);

// Click "Select all N" -> must only select the 2 active schedulers, never the 2 unavailable rows.
const selectAllBtn=panel.querySelectorAll('.picker-actions button').find(b=>b.textContent.startsWith('Select all'));
const selectAllText=selectAllBtn.textContent;
selectAllBtn.click();
const afterSelectAll=respField.querySelector('select').querySelectorAll('option').filter(o=>o.selected).map(o=>o.value);
panel.querySelector('.picker-done').click();

const submitForm=(form,ms=5000)=>new Promise(resolve=>{
  let done=false;
  const finish=()=>{if(done)return;done=true;clearTimeout(timer);form.removeEventListener('rota-form-saved',finish);resolve();};
  const timer=setTimeout(finish,ms);
  form.addEventListener('rota-form-saved',finish,{once:true});
  form.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
});

// Submit group form and wait for the async save and page redraw to complete.
const reason=groupDlg.querySelector('textarea');
reason.value='Updated owners after checking picker';
await submitForm(groupDlg.querySelector('form'));

// 2. Open Rota Coordinators settings dialog -> verify unavailable rows stay unselectable and submit sends only schedulers.
const settingsRegion=host.querySelector('.planning-settings');
settingsRegion.querySelectorAll('button').find(b=>b.textContent==='Edit').click();
const settingsDlg=[...document.querySelectorAll('dialog')].at(-1);
const coordField=settingsDlg.querySelector('.pick-field');
coordField.querySelector('.pick-button').click();
const sPanel=document.querySelector('.picker');
const sRows=sPanel.querySelectorAll('.picker-row');
const sStaffRow=sRows.find(r=>r.getAttribute('aria-label')==='Staff 01 (test)');
sStaffRow.click();
sPanel.querySelector('.picker-done').click();
settingsDlg.querySelector('textarea').value='Confirmed Rota Coordinators';
await submitForm(settingsDlg.querySelector('form'));

console.log(JSON.stringify({
  inspectRows,
  nativeOptions,
  afterDisabledAttempts,
  selectAllText,
  afterSelectAll,
  posted,
  failures,
}));
process.exit(0);
""",
    )
    assert got['failures'] == [], got
    rows = got['inspectRows']
    # Disabled account is absent; active schedulers appear first, non-schedulers appear below as unavailable.
    assert [r['label'] for r in rows] == [
        'Coordinator 01 (test)',
        'Coordinator 02 (test)',
        'Approver 01 (test)',
        'Staff 01 (test)',
    ]
    assert rows[0]['disabledAttr'] is None and rows[0]['hasDisabledClass'] is False and rows[0]['boxDisabled'] is False
    assert rows[1]['disabledAttr'] is None and rows[1]['checked'] == 'true'
    for row in rows[2:]:
        assert row['disabledAttr'] == 'true', row
        assert row['hasDisabledClass'] is True, row
        assert row['boxDisabled'] is True, row
        assert row['checked'] == 'false', row
        assert 'scheduling permission' in row['hint'] and 'Access & approvals' in row['hint'], row

    # Hidden <select multiple> reflects disabled state and excludes disabled accounts.
    assert got['nativeOptions'] == [
        {'value': 'id-coord-1', 'disabled': False, 'selected': False},
        {'value': 'id-coord-2', 'disabled': False, 'selected': True},
        {'value': 'id-approver', 'disabled': True, 'selected': False},
        {'value': 'id-staff', 'disabled': True, 'selected': False},
    ]
    # Clicking, Enter, and Space on unavailable rows never changes the selected editors.
    assert got['afterDisabledAttempts'] == ['id-coord-2']
    # Select all counts and selects only the active schedulers.
    assert got['selectAllText'] == 'Select all 2'
    assert got['afterSelectAll'] == ['id-coord-1', 'id-coord-2']

    # Submitted payloads contain only active scheduler IDs, never unavailable identities.
    assert len(got['posted']) == 2, got['posted']
    assert got['posted'][0]['kind'] == 'planning_group.update'
    assert got['posted'][0]['payload']['definition']['owner_identity_ids'] == ['id-coord-2', 'id-coord-1']
    assert got['posted'][1]['kind'] == 'planning.settings'
    assert got['posted'][1]['payload']['definition']['coordinator_identity_ids'] == ['id-coord-1']
