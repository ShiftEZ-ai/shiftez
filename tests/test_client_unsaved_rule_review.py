"""A draft can only match checks created during its own review."""

from tests.test_client_read_recovery import run

DRAFT = r"""
const {ruleReview}=await mod('rule_review.js');
const draft={name:'Draft',starts_on:'2027-01-01'};
const rota=(id,status)=>({id,name:'Rota '+id,status,revision:1,starts_on:'2027-01-01',ends_on:'2027-02-01'});
const workspaces=[rota('B','submitted'),rota('C','published'),rota('A','draft')];
const workspacePath='/api/workspaces?limit=100&current_only=true';
const histories=['/api/jobs?workspace_id=B','/api/jobs?workspace_id=A'];
const calls=[],jobs={},writes=[];
let slow;
globalThis.fetch=async(path,options)=>{
  calls.push(path);
  if(path===workspacePath)return json({workspaces,has_more:false});
  if(path.startsWith('/api/workspaces/'))return json({workspace:workspaces.find(w=>path.includes('/'+w.id+'?'))});
  if(path==='/api/commands'){
    const {kind,payload}=JSON.parse(options.body),id=payload.workspace_id;
    writes.push([kind,id,payload.proposed_rule]);
    return json({job:jobs[id]={id:'job-'+id,kind:'feasibility',status:'queued'}});
  }
  if(histories.includes(path)){
    const job=jobs[path.split('=')[1]];
    return json({jobs:[{id:'unrelated',kind:'feasibility'},...(job?[job]:[])]});
  }
  if(path==='/api/jobs/job-B'&&slow)return slow.promise;
  if(path.startsWith('/api/jobs/job-'))return json({job:jobs[path.slice(-1)]});
  throw new Error('Unexpected request '+path);
};
const open=()=>ruleReview(draft,true,false,async()=>{},(_,id)=>id,'UTC',true);
const rows=()=>document.querySelector('tbody').children;
const labels=()=>rows().map(row=>row.children[1].textContent);
"""


def test_unsaved_rule_skips_history_only_on_open(client_modules):
    run(client_modules, DRAFT + r"""
// Press at the first microtask after the table appears, before a completed load's finally can run.
const drawn=hold(),replace=N.prototype.replaceChildren;
N.prototype.replaceChildren=function(...nodes){
  replace.apply(this,nodes);
  if(this.isConnected&&this.querySelector('tbody'))drawn.send();
};
await open();await drawn.promise;
assert.deepEqual(calls,[workspacePath]);
assert.deepEqual(rows().map(row=>row.children.map(cell=>cell.textContent)),
  [['Rota B','Not checked','Check rota'],['Rota A','Not checked','Check rota']]);
document.querySelectorAll('button').find(b=>b.textContent==='Refresh checks').click();
await settle();
assert.deepEqual(calls,[workspacePath,...histories]);
""")


def test_unsaved_second_check_during_poll_gets_its_own_result(client_modules):
    run(client_modules, DRAFT + r"""
const finish=job=>Object.assign(job,{status:'succeeded',result:{full_feasibility_established:true,no_new_problems:true}});
const check=async index=>{rows()[index].querySelector('button').click();await until(()=>writes.length===index+1);};
const waiting='Waiting to check',done='Works with this rule';
await open();await settle();await check(0);
assert.deepEqual(labels(),[waiting,'Not checked']);
slow=hold();finish(jobs.B);await tick(3000);
assert.equal(calls.at(-1),'/api/jobs/job-B');
await check(1);
assert.deepEqual(writes,[['job.create','B',draft],['job.create','A',draft]]);
calls.length=0;
slow.send(json({job:jobs.B}));slow=null;await settle();
assert.deepEqual(calls,[...histories,'/api/jobs/job-B','/api/jobs/job-A']);
assert.deepEqual(labels(),[done,waiting]);
finish(jobs.A);await tick(3000);
assert.deepEqual(labels(),[done,done]);
assert.ok(![...timers.values()].some(t=>t.ms===3000));
""")
