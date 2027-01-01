"""A failed Fill read belongs to the panel. Retrying keeps the schedule beneath it."""

import pytest

from tests.test_client_read_recovery import run
from tests.test_client_supervisor_options import SUPERVISION


@pytest.mark.parametrize('layout', ['week', 'agenda'])
def test_fill_retry_keeps_schedule(client_modules, layout):
    run(client_modules, SUPERVISION + f"const layout='{layout}';" + r"""
const pw=await mod('planner_week.js'),shift=session('gap',[]);
workspace.validation={findings:[],coverage:[{shift_id:shift.id,required:1,scheduled:0,places_open:1,status:'gap'}]};
const data={workspace,shifts:[shift]},period={days:['2026-10-04'],page:0,unit:'week'};
let live=data;
const hooks={name:p=>p?.display_name||'',code:()=>'X',details(){},editable:true,fresh:true,
  selected:new Set(),dnd:n=>n,onSelect(){},refresh(){},live:()=>live};
const reads=[],pending=hold();
globalThis.fetch=async(path,opts)=>{
  if(path==='/health/service')return json({});
  reads.push([path,JSON.parse(opts.body)]);
  if(reads.length<=2)throw new TypeError('Connection dropped');
  return pending.promise;
};
pw.queueFill(workspace.id,shift.id);
const week=layout==='week';
main.append(week?pw.weekGrid(ctx,data,data.shifts,period,()=>{},hooks)
  :pw.dayAgenda(ctx,data.shifts,period,()=>{},hooks,{data}));
await settle();
const item=()=>main.querySelector(week?'.pchip':'.ag-item'),before=item();
assert.ok(before,main.textContent);
const read=revision=>['/api/planner/fill-options?async_options=true',{workspace_id:'w1',shift_id:'gap',expected_revision:revision}];
assert.deepEqual(reads,[read(4)]);
// First retry must forget the failed read. A subsequent retry must use the current draft.
for(const revision of [4,5]){
  live={...data,workspace:{...workspace,revision}};
  const again=main.querySelectorAll('button').find(b=>b.textContent==='Try again');
  assert.ok(again,main.textContent);
  again.focus();again.click();
  assert.ok(item()===before,'Retry rebuilt the schedule');
  assert.match(main.querySelector('.wk-cands').textContent,/Finding who can work it/);
  await settle();
  assert.deepEqual(reads.at(-1),read(revision));
}
pending.send(json({candidates:[{person_id:'s1',display_name:'Synthetic s1',status:'ok',findings:[]}]}));
await settle();
assert.match(main.querySelector('.wk-cand').textContent,/Synthetic s1/);
assert.ok(item()===before);
assert.deepEqual(reads,[read(4),read(4),read(5)]);
""")
