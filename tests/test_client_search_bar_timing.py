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
  const listeners=new Set();
  const store={{page:pageName,view,meta:{{id:pageName,name:pageName,locked:false,scope:'department',builtin:true,canEdit:true}},dirty:false,
    on(fn){{listeners.add(fn);return ()=>listeners.delete(fn);}},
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
