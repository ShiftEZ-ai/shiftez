"""Empty required pickers and empty draft rotas surface a clear, permission-gated next step instead of a dead end.
Runs the real compiled client modules in Node against the shared fake DOM (no browser)."""
import json
from pathlib import Path
import subprocess

from tests.test_client_form_answers import FORM_DOM

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / 'apps/web/src'

# Extend FORM_DOM with the minimal picker/dialog hooks needed to open enhanced <select> and multiPick popups in Node.
PICKER_DOM = FORM_DOM + r"""
class HTMLOptionElement extends N{}
class HTMLOptGroupElement extends N{}
globalThis.HTMLOptionElement=HTMLOptionElement;
globalThis.HTMLOptGroupElement=HTMLOptGroupElement;
Object.defineProperty(N.prototype,'hidden',{
  get(){return 'hidden' in this.attrs;},
  set(v){if(v)this.attrs.hidden='';else delete this.attrs.hidden;},
  configurable:true,
});
const _origCreate=document.createElement;
document.createElement=t=>{
  const tag=String(t).toLowerCase();
  const ctor=tag==='select'?HTMLSelectElement:tag==='input'?HTMLInputElement:tag==='textarea'?HTMLTextAreaElement
    :tag==='form'?HTMLFormElement:tag==='fieldset'?HTMLFieldSetElement:tag==='button'?HTMLButtonElement
    :tag==='dialog'?HTMLDialogElement:tag==='option'?HTMLOptionElement:tag==='optgroup'?HTMLOptGroupElement:N;
  return new ctor(tag);
};
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0,
  addEventListener:EventTarget.prototype.addEventListener,removeEventListener:EventTarget.prototype.removeEventListener});
globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};
globalThis.ResizeObserver=class{observe(){}unobserve(){}disconnect(){}};
globalThis.cancelAnimationFrame=clearTimeout;
const _docListeners=new Map();
document.addEventListener=(type,fn)=>{if(!_docListeners.has(type))_docListeners.set(type,new Set());_docListeners.get(type).add(fn);};
document.removeEventListener=(type,fn)=>{_docListeners.get(type)?.delete(fn);};
document.dispatchEvent=e=>{for(const fn of [...(_docListeners.get(e.type)||[])])fn(e);return !e.defaultPrevented;};
const _origDispatch=N.prototype.dispatchEvent;
N.prototype.dispatchEvent=function(e){
  if(!e._targetSet){Object.defineProperty(e,'target',{value:this,configurable:true});e._targetSet=true;}
  _origDispatch.call(this,e);
  if(e.bubbles&&this.parentElement)this.parentElement.dispatchEvent(e);
  else if(e.bubbles)document.dispatchEvent(e);
  return !e.defaultPrevented;
};
"""


def run(client_modules, body):
    script = (PICKER_DOM
              + f"const MODS={json.dumps(str(client_modules))};const {{pathToFileURL}}=await import('node:url');"
                "const mod=f=>import(pathToFileURL(MODS+'/'+f).href);"
              + body)
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_empty_location_type_picker_guides_admin_and_closes_dialog_on_navigation(client_modules):
    got = run(client_modules, r"""
const forms=await mod('forms.js'),picker=await mod('picker.js');
picker.enhanceSelects();
const opened=[];
const adminCtx={...ctx,catalogues:{location_types:[],locations:[],operating_calendars:[]},
  setup:{can:()=>true,catalogue:k=>opened.push(k),page:p=>opened.push('page:'+p)}};
forms.catalogueForm(adminCtx,'locations');
const dlg=document.querySelector('dialog');
const nameInput=dlg.querySelectorAll('input').find(i=>i.attrs.name==='Name');
nameInput.value='Clinic Room A';nameInput.dispatchEvent(new Event('input',{bubbles:true}));
const sel=dlg.querySelectorAll('select').find(s=>s.attrs.name==='Location type');
const under=sel.parentElement.querySelector('.missing-setup')?.textContent||'';
sel.dispatchEvent(Object.assign(new Event('keydown',{bubbles:true,cancelable:true}),{key:'ArrowDown'}));
const panel=document.querySelector('.picker');
const emptyText=panel?.querySelector('.picker-empty')?.textContent||'';
const emptyBtn=panel?.querySelector('.picker-empty button');
const search=panel?.querySelector('.picker-search');
let filteredText='';
if(search){
  search.value='zzz';search.dispatchEvent(new Event('input',{bubbles:true}));
  filteredText=panel.querySelector('.picker-empty')?.textContent||'';
  search.value='';search.dispatchEvent(new Event('input',{bubbles:true}));
}
const restoredBtn=panel?.querySelector('.picker-empty button');
restoredBtn?.click();
console.log(JSON.stringify({
  under,emptyText,btnLabel:emptyBtn?.textContent||'',filteredText,
  opened,pickerStillOpen:!!document.querySelector('.picker'),dialogStillOpen:!!document.querySelector('dialog'),failures,
}));process.exit(0);""")
    assert got['failures'] == [], got
    assert 'No location types yet.' in got['under'] and 'Add location types' in got['under'], got
    assert 'No location types yet.' in got['emptyText'] and 'Nothing to choose yet' not in got['emptyText'], got
    assert got['btnLabel'] == 'Add location types', got
    assert got['filteredText'] == 'Nothing matches “zzz”', got
    assert got['opened'] == ['location_types'], got
    assert got['pickerStillOpen'] is False and got['dialogStillOpen'] is False, got


def test_empty_location_type_picker_is_permission_gated_for_non_admin(client_modules):
    got = run(client_modules, r"""
const forms=await mod('forms.js'),picker=await mod('picker.js');
picker.enhanceSelects();
const opened=[];
const coordCtx={...ctx,catalogues:{location_types:[],locations:[],operating_calendars:[]},
  setup:{can:()=>false,catalogue:k=>opened.push(k),page:p=>opened.push('page:'+p)}};
forms.catalogueForm(coordCtx,'locations');
const dlg=document.querySelector('dialog');
const sel=dlg.querySelectorAll('select').find(s=>s.attrs.name==='Location type');
const under=sel.parentElement.querySelector('.missing-setup');
sel.dispatchEvent(Object.assign(new Event('keydown',{bubbles:true,cancelable:true}),{key:'ArrowDown'}));
const emptyNode=document.querySelector('.picker .picker-empty');
console.log(JSON.stringify({
  underText:under?.textContent||'',underHasButton:!!under?.querySelector('button'),
  emptyText:emptyNode?.textContent||'',emptyHasButton:!!emptyNode?.querySelector('button'),opened,failures,
}));process.exit(0);""")
    assert got['failures'] == [], got
    assert 'No location types yet.' in got['underText'] and 'Configuration' in got['underText'], got
    assert got['underHasButton'] is False, got
    assert 'No location types yet.' in got['emptyText'] and 'Configuration' in got['emptyText'], got
    assert 'Nothing to choose yet' not in got['emptyText'] and got['emptyHasButton'] is False, got


def test_empty_recurring_sessions_multipick_guides_admin_and_non_admin(client_modules):
    got = run(client_modules, r"""
const dom=await mod('dom.js'),guide=await mod('setup_guide.js');
const check=async(can,opts)=>{
  const opened=[];
  const roleCtx={...ctx,catalogues:{recurring_series:[]},setup:{can:()=>can,catalogue:k=>opened.push(k),page:p=>opened.push('page:'+p)}};
  let result=null;
  dom.formDialog('Add recurring sessions','',form=>{
    const pick=dom.multiPick('Recurring sessions',[], [],undefined,'Choose recurring sessions',false,undefined,undefined,()=>guide.pickerEmpty(roleCtx,'recurring_series',opts));
    form.append(pick.wrap);
    return async()=>{};
  });
  const dlg=[...document.querySelectorAll('dialog')].at(-1);
  dlg.querySelector('.pick-button').click();
  const emptyNode=document.querySelector('.picker .picker-empty');
  const btn=emptyNode?.querySelector('button');
  result={text:emptyNode?.textContent||'',btnLabel:btn?.textContent||'',hasButton:!!btn};
  if(btn)btn.click(); else dlg.remove();
  result.opened=opened;
  result.pickerOpen=!!document.querySelector('.picker');
  result.dialogOpen=dlg.isConnected;
  return result;
};
const admin=await check(true);
const nonAdmin=await check(false);
const outOfRangeAdmin=await check(true,{always:true,lead:'No active recurring sessions cover these dates.',actionLabel:'Open Recurring sessions'});
const outOfRangeNonAdmin=await check(false,{always:true,lead:'No active recurring sessions cover these dates.',actionLabel:'Open Recurring sessions'});
console.log(JSON.stringify({admin,nonAdmin,outOfRangeAdmin,outOfRangeNonAdmin,failures}));process.exit(0);""")
    assert got['failures'] == [], got
    assert 'No recurring sessions yet.' in got['admin']['text'] and got['admin']['btnLabel'] == 'Add recurring sessions', got
    assert got['admin']['opened'] == ['recurring_series'] and not got['admin']['pickerOpen'] and not got['admin']['dialogOpen'], got
    assert 'No recurring sessions yet.' in got['nonAdmin']['text'] and 'Configuration' in got['nonAdmin']['text'], got
    assert got['nonAdmin']['hasButton'] is False, got
    assert 'No active recurring sessions cover these dates.' in got['outOfRangeAdmin']['text'], got
    assert got['outOfRangeAdmin']['btnLabel'] == 'Open Recurring sessions' and got['outOfRangeAdmin']['opened'] == ['recurring_series'], got
    assert 'No active recurring sessions cover these dates.' in got['outOfRangeNonAdmin']['text'] and not got['outOfRangeNonAdmin']['hasButton'], got


def test_other_required_pickers_share_the_empty_state_helper(client_modules):
    got = run(client_modules, r"""
const forms=await mod('forms.js'),picker=await mod('picker.js');
picker.enhanceSelects();
const openEmptySelect=(sel)=>{
  sel.dispatchEvent(Object.assign(new Event('keydown',{bubbles:true,cancelable:true}),{key:'ArrowDown'}));
  const emptyNode=document.querySelector('.picker .picker-empty');
  const out={text:emptyNode?.textContent||'',btn:emptyNode?.querySelector('button')?.textContent||''};
  picker.closePicker();
  return out;
};
const adminCtx={...ctx,catalogues:{assignment_types:[],locations:[],services:[],capabilities:[],categories:[],people:[]},
  setup:{can:()=>true,catalogue:()=>{},page:()=>{}}};
const nonAdminCtx={...adminCtx,setup:{can:()=>false,catalogue:()=>{},page:()=>{}}};

forms.catalogueForm(adminCtx,'recurring_series');
const recDlg=[...document.querySelectorAll('dialog')].at(-1);
const recDuty=openEmptySelect(recDlg.querySelectorAll('select').find(s=>s.attrs.name==='Duty type'));
const recLoc=openEmptySelect(recDlg.querySelectorAll('select').find(s=>s.attrs.name==='Location'));
recDlg.remove();

forms.relationshipForm(adminCtx,'grant');
const grantAdminDlg=[...document.querySelectorAll('dialog')].at(-1);
const skillAdmin=openEmptySelect(grantAdminDlg.querySelectorAll('select').find(s=>s.attrs.name==='Skill'));
grantAdminDlg.remove();

forms.relationshipForm(nonAdminCtx,'grant');
const grantCoordDlg=[...document.querySelectorAll('dialog')].at(-1);
const skillCoord=openEmptySelect(grantCoordDlg.querySelectorAll('select').find(s=>s.attrs.name==='Skill'));
grantCoordDlg.remove();

console.log(JSON.stringify({recDuty,recLoc,skillAdmin,skillCoord,failures}));process.exit(0);""")
    assert got['failures'] == [], got
    assert 'No duty types yet.' in got['recDuty']['text'] and got['recDuty']['btn'] == 'Add a duty type', got
    assert 'No locations yet.' in got['recLoc']['text'] and got['recLoc']['btn'] == 'Add locations', got
    assert 'No skills yet.' in got['skillAdmin']['text'] and got['skillAdmin']['btn'] == 'Open Skills & capabilities', got
    assert 'No skills yet.' in got['skillCoord']['text'] and 'Configuration' in got['skillCoord']['text'] and got['skillCoord']['btn'] == '', got


def test_empty_schedule_rota_surfaces_add_recurring_sessions_action(client_modules):
    got = run(client_modules, r"""
const sched=await mod('schedule.js');
let created=0,recurring=0;
const editable=sched.scheduleEmpty('week',{filtered:false,hooks:{create:'Add session',onCreate:()=>{created++;},onAddRecurring:()=>{recurring++;}}});
const editableBtns=editable.querySelectorAll('button').map(b=>b.textContent);
editable.querySelectorAll('button').find(b=>b.textContent==='Add recurring sessions')?.click();
const readOnly=sched.scheduleEmpty('week',{filtered:false,hooks:{},published:false});
const readOnlyBtns=readOnly.querySelectorAll('button').map(b=>b.textContent);
const noDraft=sched.scheduleEmpty('week',{filtered:false,hooks:{create:'New rota',onCreate:()=>{}}});
const noDraftBtns=noDraft.querySelectorAll('button').map(b=>b.textContent);
console.log(JSON.stringify({
  editableText:editable.textContent,editableBtns,created,recurring,readOnlyBtns,noDraftBtns,failures,
}));process.exit(0);""")
    assert got['failures'] == [], got
    assert 'No sessions this week' in got['editableText'], got
    assert got['editableBtns'] == ['Add session', 'Add recurring sessions'], got
    assert got['recurring'] == 1, got
    assert got['readOnlyBtns'] == [], got
    assert got['noDraftBtns'] == ['New rota'], got


def test_remote_picker_status_describes_search_and_failure_before_results(client_modules):
    """Screen readers hear the same pending or failed state that the picker shows visually."""
    got = run(client_modules, r"""
const {openPicker}=await mod('picker.js');
const timers=new Map();let nextTimer=0;
window.setTimeout=(fn,ms)=>{const id=++nextTimer;timers.set(id,{fn,ms});return id;};
window.clearTimeout=id=>timers.delete(id);
const flush=ms=>{for(const [id,t] of [...timers])if(t.ms===ms){timers.delete(id);t.fn();}};
const main=document.createElement('main');body.append(main);
const anchor=document.createElement('button');main.append(anchor);
let pending;
const lookup=()=>new Promise((resolve,reject)=>{pending={resolve,reject};});
openPicker(anchor,main,{label:'People',choices:[],multiple:false,selected:new Set(),onPick(){},lookup,lookupOnly:true});
const search=document.querySelector('.picker-search'),status=document.querySelectorAll('[role=status]').find(n=>n.classList.contains('sr-only'));
const announced=()=>status.childNodes.at(-1)?.textContent||'';
search.value='Synthetic';search.dispatchEvent(new Event('input',{bubbles:true}));
flush(150);flush(400);
const waiting=announced();
pending.reject(new Error('offline'));await settle();flush(400);
const failed=announced();
search.value='Synthetic';search.dispatchEvent(new Event('input',{bubbles:true}));
flush(150);pending.resolve([{value:'p1',label:'Synthetic Person'}]);await settle();flush(400);
const answered=announced();
console.log(JSON.stringify({waiting,failed,answered}));process.exit(0);""")
    assert got == {'waiting': 'Searching…', 'failed': 'Could not search. Type again to retry.', 'answered': '1 result'}


def test_app_wires_empty_rota_and_recurring_pickers_to_shared_helpers():
    app = (WEB / 'app.ts').read_text(encoding='utf-8')
    mat = app[app.index('function seriesMaterialise('):app.index('function seriesFollowing(')]
    fol = app[app.index('function seriesFollowing('):app.index('/** What a coordinator')]
    auto = app[app.index('const nothing=editable&&'):app.index('const NOT_WEIGHED')]
    hooks = app[app.index('const weekHooks:WeekHooks='):app.index('let listParts:')]
    assert 'pickerEmpty(' in mat and "recurring_series" in mat
    assert 'attachEmptySetup(' in fol and "recurring_series" in fol
    assert "formButton('Add recurring sessions'" in auto and 'seriesMaterialise' in auto
    assert 'onAddRecurring:' in hooks and 'seriesMaterialise' in hooks
