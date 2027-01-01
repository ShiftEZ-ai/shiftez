"""Opening a draft has no check IDs yet. An explicit refresh still reads job history."""

from .test_client_autoschedule_live import node
from .test_client_planning_context import DIALOG_DOM


def test_unsaved_rule_skips_history_only_on_open(client_modules):
    out = node(client_modules, 'rule_review.js', DIALOG_DOM + r"""
const {mock}=await import('node:test');
mock.timers.enable({apis:['setTimeout']});
const rota=(id,status)=>({id,name:'Rota '+id,status,starts_on:'2027-01-01',ends_on:'2027-02-01'});
const workspaces=[rota('B','submitted'),rota('C','published'),rota('A','draft')];
globalThis.fetch=async path=>{
  asked.push(path);
  if(path.startsWith('/api/workspaces?'))return Response.json({workspaces,has_more:false});
  if(path.startsWith('/api/jobs?'))return Response.json({jobs:[{id:'unrelated',kind:'feasibility'}]});
  throw new Error(path);
};
await m.ruleReview({name:'Draft',starts_on:'2027-01-01'},true,false,async()=>{},(_,id)=>id,'UTC',true);
const rows=()=>document.querySelector('tbody')?.children||[];
await until('affected rotas',()=>rows().length===2);
const open=asked.splice(0),labels=rows().map(row=>row.children.map(cell=>cell.textContent));
const refresh=document.querySelectorAll('button').find(b=>b.textContent==='Refresh checks');
refresh.click();
await until('refresh complete',()=>!refresh.disabled);
document.querySelector('dialog').dispatchEvent(new Event('close'));
console.log(JSON.stringify({open,labels,refresh:asked}));
""")
    assert out['open'] == ['/api/workspaces?limit=100&current_only=true']
    assert out['labels'] == [['Rota B', 'Not checked', 'Check rota'], ['Rota A', 'Not checked', 'Check rota']]
    assert out['refresh'] == ['/api/jobs?workspace_id=B', '/api/jobs?workspace_id=A']
