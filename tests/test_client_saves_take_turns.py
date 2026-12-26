"""Saves of one saved view wait for each other (inTurn). A waiting save ends with its session, and is
refused when a list read meanwhile brought somebody else's change."""
import json

import pytest

from .test_client_app_fragments import DOM_GLOBALS, node


def store(client_modules, body):
    """The new Schedule's store against a small server: `rows` its views, `sent` the names of the saves it was sent, `letGo()`
    gives the answers held since `hold` was set."""
    url = {n: json.dumps((client_modules / f'{n}.js').as_uri()) for n in ('api', 'table_view', 'wb_store')}
    return node(DOM_GLOBALS + r"""
globalThis.location={hash:'#schedule',href:'http://test/#schedule',origin:'http://test',pathname:'/',search:''};document.cookie='rota_csrf=c';
document.body.contains=()=>false;document.body.appendChild=n=>n;
Object.defineProperty(N.prototype,'classList',{get:()=>({contains:()=>false,add(){},remove(){},toggle(){}})});
const heard=new EventTarget();for(const k of ['addEventListener','removeEventListener','dispatchEvent'])globalThis[k]=window[k]=heard[k].bind(heard);
""" + f"const api=await import({url['api']}),tv=await import({url['table_view']}),wb=await import({url['wb_store']});" + r"""
const rows=new Map(),sent=[];let hold=false,waiting=[],refuse=false;
const reply=(status,b)=>new Response(JSON.stringify(b),{status,headers:{'Content-Type':'application/json'}});
globalThis.fetch=async(url,o={})=>{
  if(String(url).includes('/api/table-views'))return reply(200,{views:structuredClone([...rows.values()]),defaults:{}});
  const {kind,payload,target_id:id,expected_revision:revision}=JSON.parse(o.body);
  if(kind==='table_view.set_tabs')return reply(200,{defaults:{tabs:payload.tabs}});
  const row=rows.get(id);let answer;sent.push(payload.name??'delete');
  if(refuse)answer=reply(422,{error:{code:'SCHEMA_INVALID',message:'No'}});
  else if(row&&row.revision!==revision)answer=reply(409,{error:{code:'STALE_REVISION',message:'Stale'}});
  else if(kind==='table_view.delete'){rows.delete(id);answer=reply(200,{deleted_view_id:id});}
  else{const view={id:id||'view-'+(rows.size+1),scope:'personal',can_edit:true,...row,name:payload.name,definition:payload.definition,revision:(row?.revision||0)+1};
    rows.set(view.id,view);answer=reply(200,{view});}
  if(hold)await new Promise(go=>waiting.push(go));
  return answer;};
const letGo=()=>{hold=false;waiting.splice(0).forEach(go=>go());},held=async n=>{while(waiting.length<n)await new Promise(go=>setTimeout(go));};
const end=p=>p.then(()=>'saved',e=>e.code||String(e)),group=by=>s.change(v=>{v.group=by;});
const s=wb.scheduleStore({planner:true});await s.ready;await s.add('Mine','users',{group:'location'});const id=s.meta.id;
await s.add('Other','users',{group:'location'});const other=s.meta.id;s.open(id);sent.length=0;
""" + body + '\nprocess.exit(0);')


def test_a_waiting_save_ends_with_its_session(client_modules):
    got = store(client_modules, r"""
hold=refuse=true;const first=end(s.rename('First'));await held(1);
const second=end(s.rename('Second')),print=end(tv.inTurn(id,()=>api.command('table_view.update',{table_key:'planner',name:'Print',definition:{}},id,1)));
api.clearSessionState();refuse=false;
letGo();await first;console.log(JSON.stringify([await second,await print,sent,rows.get(id).name]));""")
    assert got == ['SESSION_CHANGED', 'SESSION_CHANGED', ['First'], 'Mine']


@pytest.mark.parametrize('then', ['save', 'remove'])
def test_a_save_that_waited_is_not_laid_over_somebody_elses_change(client_modules, then):
    """The first save is refused and the list read again; with another tab open the view then stands there as they left it."""
    got = store(client_modules, r"""
const theirs=structuredClone(rows.get(id));theirs.revision++;theirs.definition.planner.group_by='service';rows.set(id,theirs);
hold=true;group('type');const first=end(s.save());await held(1);
group('rank');const second=end(s.""" + then + r"""());s.open(other);
letGo();console.log(JSON.stringify([await first,await second,sent,rows.get(id)?.definition.planner.group_by,rows.get(id)?.revision]));""")
    assert got == ['STALE_REVISION', 'STALE_REVISION', ['Mine'], 'service', 2]


def test_own_saves_that_wait_are_laid_over_each_other(client_modules):
    got = store(client_modules, r"""
hold=true;group('type');const first=end(s.save());await held(1);
const rest=[end(s.rename('Renamed')),end(s.lock(true))];letGo();
console.log(JSON.stringify([await first,...await Promise.all(rest),sent,rows.get(id).name,rows.get(id).definition.planner.group_by,rows.get(id).revision,s.meta.locked]));""")
    assert got == ['saved', 'saved', 'saved', ['Mine', 'Renamed', 'Renamed'], 'Renamed', 'type', 4, True]
