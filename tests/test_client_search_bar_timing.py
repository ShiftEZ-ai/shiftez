"""The shared Schedule and Rules search keeps letters while its toolbar is redrawn."""
import json
import subprocess

from tests.test_client_empty_picker_next_steps import PICKER_DOM


def test_search_letters_survive_a_replaced_toolbar(client_modules):
    script = PICKER_DOM + f"""
const MODS={json.dumps(str(client_modules))};
const {{pathToFileURL}}=await import('node:url');
const mod=file=>import(pathToFileURL(MODS+'/'+file).href);
const {{viewTools}}=await mod('wb_tabs.js');
const delayed=[];window.setTimeout=fn=>{{delayed.push(fn);return delayed.length;}};window.clearTimeout=()=>{{}};
const page=document.createElement('main');document.body.append(page);
const check=(pageName,view,host)=>{{
  const listeners=new Set(),leavers=new Set();
  const store={{page:pageName,view,meta:{{id:pageName,name:pageName,locked:false,scope:'department',builtin:true,canEdit:true}},dirty:false,
    on(fn){{listeners.add(fn);return ()=>listeners.delete(fn);}},
    leaving(fn){{leavers.add(fn);return ()=>leavers.delete(fn);}},
    change(edit){{edit(view);for(const fn of [...listeners])fn('view');return true;}},
    isDirty(){{return false;}},tabs:[],hiddenTabs:[],tabStyle:'both',canShare:false}};
  let bar=viewTools(store,host);page.append(bar);
  const oldInput=bar.querySelector('input');oldInput.value='code-17';
  oldInput.dispatchEvent(new Event('input',{{bubbles:true}}));
  // A page redraw can happen after the keystroke, before the debounce sends it.
  document.activeElement=document.body;
  store.change(v=>{{v[pageName==='schedule'?'status':'quick']=[pageName==='schedule'?'open':'recent'];}});
  bar.remove();
  bar=viewTools(store,host);page.append(bar);
  const newInput=bar.querySelector('input');
  delayed.splice(0).forEach(fn=>fn());
  return {{input:newInput.value,search:store.view.search}};
}};
const schedule=check('schedule',{{layout:'grid',search:'',searchOptions:null,status:[],filter:null,hiddenGroups:[],weekdays:null,window:null,
  layers:{{mine:false}},group:'none',sort:[]}},{{planner:true,search:{{label:'Search people',placeholder:'Search people'}},fields:()=>[],
  counts:()=>({{shown:0,of:0,noun:['person','people']}})}});
const rules=check('rules',{{layout:'ladder',mode:'rules',search:'',searchOptions:null,quick:[],filter:null,hiddenGroups:[],group:'question',sort:[]}},
  {{planner:false,search:{{label:'Search rules',placeholder:'Search rules'}},fields:()=>[],counts:()=>({{shown:0,of:0,noun:['rule','rules']}})}});
console.log(JSON.stringify({{schedule,rules}}));
process.exit(0);
"""
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        'schedule': {'input': 'code-17', 'search': 'code-17'},
        'rules': {'input': 'code-17', 'search': 'code-17'},
    }


def test_search_letters_follow_the_tab_seen_when_its_read_replaces_the_toolbar(client_modules):
    script = PICKER_DOM + f"""
const MODS={json.dumps(str(client_modules))};
const {{pathToFileURL}}=await import('node:url');
const mod=file=>import(pathToFileURL(MODS+'/'+file).href);
const {{viewTools}}=await mod('wb_tabs.js');
const delayed=[];window.setTimeout=fn=>{{delayed.push(fn);return delayed.length;}};window.clearTimeout=()=>{{}};
const page=document.createElement('main');document.body.append(page);
const views={{week:{{search:'',searchOptions:null,status:[],hiddenGroups:[],weekdays:null,window:null,layers:{{mine:false}},group:'none',sort:[]}},
  people:{{search:'',searchOptions:null,status:[],hiddenGroups:[],weekdays:null,window:null,layers:{{mine:false}},group:'rank',sort:[]}}}};
let current='week';const listeners=new Set(),leavers=new Set();
const store={{page:'schedule',get view(){{return views[current];}},get meta(){{return {{id:current,name:current,locked:false,scope:'department',builtin:true,canEdit:true}};}},dirty:false,
  on(fn){{listeners.add(fn);return ()=>listeners.delete(fn);}},
  leaving(fn){{leavers.add(fn);return ()=>leavers.delete(fn);}},
  open(id){{for(const fn of [...leavers])fn();current=id;for(const fn of [...listeners])fn('view');}},
  change(edit){{const before=views[current].search;edit(views[current]);if(before==='zq7'&&views[current].search==='')console.error(new Error('search cleared').stack);for(const fn of [...listeners])fn('view');return true;}},
  isDirty(){{return false;}},tabs:[],hiddenTabs:[],tabStyle:'both',canShare:false}};
const host={{planner:true,search:{{label:'Search people',placeholder:'Search people'}},fields:()=>[],counts:()=>({{shown:0,of:0,noun:['person','people']}})}};
let bar=viewTools(store,host);page.append(bar);const oldInput=bar.querySelector('input');oldInput.focus();
oldInput.value='zq7';oldInput.dispatchEvent(new Event('input',{{bubbles:true}}));oldInput.dispatchEvent(new Event('blur'));
store.open('people');
bar.remove();bar=viewTools(store,host);page.append(bar);const newInput=bar.querySelector('input');
delayed.splice(0).forEach(fn=>fn());
console.log(JSON.stringify({{input:newInput.value,current,week:views.week.search,people:views.people.search}}));
process.exit(0);
"""
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'input': '', 'current': 'people', 'week': 'zq7', 'people': ''}


def test_search_letters_survive_a_held_page_draw_after_switching_tabs(client_modules):
    script = PICKER_DOM + f"""
const MODS={json.dumps(str(client_modules))};
const {{pathToFileURL}}=await import('node:url');
const mod=file=>import(pathToFileURL(MODS+'/'+file).href);
const {{viewTools}}=await mod('wb_tabs.js');
const {{PageView}}=await mod('wb_page.js');
const {{carry}}=await mod('wb_page.js');
const V=await mod('wb_view.js'),full=x=>V.withDefaults(V.scheduleDefaults(),x);
const delayed=[];window.setTimeout=fn=>{{delayed.push(fn);return delayed.length;}};window.clearTimeout=()=>{{}};
const page=document.createElement('main');document.body.append(page);
const views={{week:full({{layout:'grid',search:'',searchOptions:null,status:[],hiddenGroups:[],weekdays:null,window:null,layers:{{mine:false}},group:'none',sort:[]}}),
  people:full({{layout:'grid',search:'',searchOptions:null,status:[],hiddenGroups:[],weekdays:null,window:null,layers:{{mine:false}},group:'rank',sort:[]}})}};
let current='week';const listeners=new Set(),leavers=new Set();
const store={{page:'schedule',get view(){{return views[current];}},get meta(){{return {{id:current,name:current,locked:false,scope:'department',builtin:true,canEdit:true}};}},dirty:false,
  on(fn){{listeners.add(fn);return ()=>listeners.delete(fn);}},
  leaving(fn){{leavers.add(fn);return ()=>leavers.delete(fn);}},
  open(id){{for(const fn of [...leavers])fn();current=id;for(const fn of [...listeners])fn('view');}},
  change(edit){{const before=views[current].search;edit(views[current]);if(before==='zq7'&&views[current].search==='')console.error(new Error('search cleared').stack);for(const fn of [...listeners])fn('view');return true;}},
  isDirty(){{return false;}},tabs:[],hiddenTabs:[],tabStyle:'both',canShare:false}};
const host={{planner:true,search:{{label:'Search people',placeholder:'Search people'}},fields:()=>[],counts:()=>({{shown:0,of:0,noun:['person','people']}})}};
let held=true,bar=viewTools(store,host);page.append(bar);let state=structuredClone({{...views.week,search:'zq7'}});
const pageView=new PageView(store,{{read:()=>structuredClone(state),show:next=>{{state={{...structuredClone(next),search:state.search}};}},opened:()=>{{}}}},()=>{{if(!held){{bar.remove();bar=viewTools(store,host);page.append(bar);}}}});
pageView.settle(true);state.search='';store.open('people');
const oldInput=bar.querySelector('input');oldInput.focus();oldInput.value='zq7';oldInput.dispatchEvent(new Event('input',{{bubbles:true}}));
await new Promise(resolve=>setTimeout(resolve,0));
delayed.splice(0).forEach(fn=>fn());held=false;pageView.settle();
const carried=carry(views.people,full({{search:'zq7'}}),full({{search:''}}));store.change(v=>Object.assign(v,carried));
bar.remove();bar=viewTools(store,host);page.append(bar);
console.log(JSON.stringify({{input:bar.querySelector('input').value,current,week:views.week.search,people:views.people.search,carried:carried.search}}));
process.exit(0);
"""
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'input': 'zq7', 'current': 'people', 'week': '', 'people': 'zq7', 'carried': 'zq7'}


def test_page_carry_keeps_search_owned_by_view_and_show_all_clears_it(client_modules):
    script = f"""
const {{pathToFileURL}}=await import('node:url');
const mods={json.dumps(str(client_modules))};const mod=file=>import(pathToFileURL(mods+'/'+file).href);
const {{carry}}=await mod('wb_page.js');const {{showAll}}=await mod('wb_tabs.js');const V=await mod('wb_view.js');
const full=x=>V.withDefaults(V.scheduleDefaults(),x);const before=full({{search:'zq7'}}),after=full({{search:''}}),view=full({{search:'zq7'}});
const kept=carry(view,before,after),listeners=[];const store={{view,change(edit){{edit(view);return true;}},on(fn){{listeners.push(fn);return ()=>{{}};}}}};
showAll(store);console.log(JSON.stringify({{carried:kept.search,cleared:view.search}}));process.exit(0);
"""
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'carried': 'zq7', 'cleared': ''}


def test_bare_schedule_route_clears_view_search_without_touching_saved_view_links(client_modules):
    script = f"""
const {{pathToFileURL}}=await import('node:url');
const mods={json.dumps(str(client_modules))};const mod=file=>import(pathToFileURL(mods+'/'+file).href);
const {{PageView}}=await mod('wb_page.js');const V=await mod('wb_view.js');
const full=x=>V.withDefaults(V.scheduleDefaults(),x);
const views={{week:full({{search:'zq7'}}),saved:full({{search:'zq7',group:'rank'}})}};
const saved=Object.fromEntries(Object.entries(views).map(([id,v])=>[id,structuredClone(v)]));let current='week';const listeners=new Set();
const store={{page:'schedule',get view(){{return views[current];}},get meta(){{return {{id:current,name:current,locked:false,scope:'department',builtin:false,canEdit:true}};}},
  get dirty(){{return V.canonical(views[current])!==V.canonical(saved[current]);}},
  on(fn){{listeners.add(fn);return ()=>listeners.delete(fn);}},open(id){{for(const fn of [...listeners])fn('before-view');current=id;for(const fn of [...listeners])fn('view');}},
  async reach(id){{this.open(id);}},change(edit){{const next=structuredClone(views[current]);edit(next);views[current]=next;for(const fn of [...listeners])fn('view');return true;}}}};
let state=V.toSaved('schedule',views.week).definition;
const page=new PageView(store,{{read:()=>structuredClone(state),show:next=>{{state=structuredClone(next);}},opened:()=>{{}}}},()=>{{}});
page.settle(true);state={{...state,planner:{{...state.planner,search:''}}}};page.settle(false,undefined,null,true);
const bare={{search:store.view.search,dirty:store.dirty}};
await page.visit('saved',()=>{{}},null);const savedLink={{search:store.view.search,dirty:store.dirty}};
console.log(JSON.stringify({{bare,savedLink}}));process.exit(0);
"""
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        'bare': {'search': '', 'dirty': True},
        'savedLink': {'search': 'zq7', 'dirty': False},
    }


def test_the_page_and_the_tab_never_differ_in_the_search(client_modules):
    """A page that lost the search is given it back by the tab, never drawn whole under the word that was typed; an address
    that clears it clears both, also when it is the same address again; and a group image stays free of it."""
    script = f"""
const {{pathToFileURL}}=await import('node:url');
const mods={json.dumps(str(client_modules))};const mod=file=>import(pathToFileURL(mods+'/'+file).href);
const {{PageView}}=await mod('wb_page.js');const V=await mod('wb_view.js');
const full=x=>V.withDefaults(V.scheduleDefaults(),x);let view=full({{search:'zq7'}});const listeners=new Set();
const store={{page:'schedule',get view(){{return view;}},meta:{{id:'week',name:'Week',locked:false,builtin:true,canEdit:true}},find:()=>'',
  on(fn){{listeners.add(fn);return ()=>listeners.delete(fn);}},change(edit){{const next=structuredClone(view);edit(next);view=next;for(const fn of [...listeners])fn('view');return true;}}}};
let state=V.toSaved('schedule',view).definition;const lose=()=>{{state={{...state,planner:{{...state.planner,search:''}}}};}},both=()=>[state.planner.search||'',view.search];
const page=new PageView(store,{{read:()=>structuredClone(state),show:next=>{{state=structuredClone(next);}},opened:()=>{{}}}},()=>{{}});page.settle(true);
const said={{}};lose();page.settle();said.lost=both();
for(const n of ['cleared','cleared again']){{store.change(v=>{{v.search='zq7';}});page.settle();lose();page.settle(false,undefined,null,true);said[n]=both();}}
store.change(v=>{{v.search='zq7';}});page.settle();page.lend();lose();page.settle();said.paper=page.view.search;page.giveBack();said.tab=view.search;
console.log(JSON.stringify(said));process.exit(0);
"""
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'lost': ['zq7', 'zq7'], 'cleared': ['', ''], 'cleared again': ['', ''], 'paper': '', 'tab': 'zq7'}


def test_search_enter_defers_redraw_until_after_paint(client_modules):
    script = PICKER_DOM + f"""
const MODS={json.dumps(str(client_modules))};
const {{pathToFileURL}}=await import('node:url');
const mod=file=>import(pathToFileURL(MODS+'/'+file).href);
const {{viewTools}}=await mod('wb_tabs.js');
const frames=[],timers=[];
globalThis.requestAnimationFrame=fn=>{{frames.push(fn);return frames.length;}};
globalThis.cancelAnimationFrame=id=>{{frames[id-1]=null;}};
window.setTimeout=fn=>{{timers.push(fn);return timers.length;}};
window.clearTimeout=id=>{{timers[id-1]=null;}};
const view={{layout:'grid',search:'',searchOptions:null,status:[],filter:null,
  hiddenGroups:[],weekdays:null,window:null,layers:{{mine:false}},group:'none',
  sort:[]}};
const store={{page:'schedule',view,meta:{{id:'week',name:'Week',locked:false,
  scope:'department',builtin:true,canEdit:true}},dirty:false,
  on(){{return ()=>{{}};}} ,leaving(){{return ()=>{{}};}},
  change(edit){{edit(view);return true;}},
  isDirty(){{return false;}},tabs:[],hiddenTabs:[],tabStyle:'both',canShare:false}};
const host={{planner:true,search:{{label:'Search sessions',placeholder:'Search'}},
  fields:()=>[],counts:()=>({{shown:0,of:0,noun:['session','sessions']}})}};
const bar=viewTools(store,host);document.body.append(bar);
const input=bar.querySelector('input');
input.value='cardiology';
input.dispatchEvent(new Event('input',{{bubbles:true}}));
input.dispatchEvent(Object.assign(new Event('keydown'),{{key:'Enter'}}));
const syncAfterEnter=store.view.search;
for(const fn of frames.splice(0))if(fn)fn();
const afterFrameBeforeTimer=store.view.search;
for(const fn of timers.splice(0))if(fn)fn();
console.log(JSON.stringify({{
  syncAfterEnter,
  afterFrameBeforeTimer,
  afterTimer:store.view.search,
}}));
process.exit(0);
"""
    result = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        'syncAfterEnter': '',
        'afterFrameBeforeTimer': '',
        'afterTimer': 'cardiology',
    }
