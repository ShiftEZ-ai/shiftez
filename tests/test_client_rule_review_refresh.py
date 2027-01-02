"""A check created while the previous poll is reading still gets its own fresh result."""

import pytest

from tests.test_client_read_recovery import run

REVIEW = r"""
const {ruleReview}=await mod('rule_review.js');
const policy={id:'rule',name:'Hours',revision:1,status:'proposed',created_by:'other',
  definition:{rule:{kind:'max_hours',hours:48},scope:{}}};
const workspaces=['A','B'].map(id=>({id,name:id,revision:1,status:'draft'}));
const job=id=>({id,kind:'feasibility',status:'queued',checked_rules:[{policy_id:policy.id}]});
const finish=j=>Object.assign(j,{status:'succeeded',result:{full_feasibility_established:true,no_new_problems:true}});
const jobs={A:job('a')},writes=[],reads=[];
let slow,trial,failHistory,refuseCheck;
globalThis.fetch=async(path,options)=>{
  if(path.startsWith('/api/workspaces?'))return json({workspaces});
  if(path.startsWith('/api/workspaces/'))return json({workspace:workspaces.find(w=>path.includes('/'+w.id+'?'))});
  if(path.startsWith('/api/policies/rule/review'))return json({policy_id:policy.id,weakens_safety:false});
  if(path==='/api/catalogues')return json({people:[],locations:[],tags:[]});
  if(path==='/api/policies/check')return json({compatible:true});
  if(path.startsWith('/api/jobs?workspace_id=')){
    const id=path.split('=')[1];reads.push(id);
    if(id===failHistory)return fail();
    return json({jobs:jobs[id]?[jobs[id]]:[]});
  }
  if(path==='/api/jobs/a'&&slow)return slow.promise;
  if(path==='/api/jobs/trial')return json({job:trial});
  if(path.startsWith('/api/jobs/'))return json({job:Object.values(jobs).find(j=>path.endsWith('/'+j.id))});
  if(path==='/api/commands'){
    const {kind,payload}=JSON.parse(options.body),id=payload.workspace_id;
    writes.push([kind,id]);
    if(kind==='policy.activate')return new Response(JSON.stringify({error:{
      code:'RULE_CHECK_REQUIRED',message:'Check B',details:{workspace_id:'B'}}}),{status:409});
    if(id===refuseCheck)return new Response(JSON.stringify({error:{
      code:'CONFLICT',message:'Rota changed'}}),{status:409});
    if(payload.rule_changes?.[0].definition)return json({job:trial=job('trial')});
    return json({job:jobs[id]=job(id.toLowerCase())});
  }
  throw new Error('Unexpected request '+path);
};
await ruleReview(policy,true,true,async()=>{},(_,id)=>id,'UTC',false,[],'','',ctx);
await settle();
const dialog=document.querySelector('dialog');
const bind=named(dialog,'Use completed checks for approval');
const labels=()=>dialog.querySelectorAll('.review-result').map(n=>n.textContent);
const polls=()=>[...timers.values()].filter(t=>t.ms===3000).length;
const press=words=>{
  const b=dialog.querySelectorAll('button').find(b=>b.textContent===words);
  assert.ok(b&&!b.disabled,words+' in '+dialog.textContent);b.click();return b;
};
const waiting='Waiting to check',done='Works with this rule';
assert.deepEqual(labels(),[waiting,'Not checked'],dialog.textContent);
assert.equal(polls(),1);
const lastPoll=async()=>{
  slow=hold();finish(jobs.A);await tick(3000);
  assert.deepEqual(reads,['A','B','A','B']); // B already answered before the command.
};
const release=async()=>{slow.send(json({job:jobs.A}));slow=null;await settle();};
"""


@pytest.mark.parametrize('button', ['Check rota', 'Check all affected rotas', 'Check B'])
def test_check_during_last_poll_refreshes_then_polls_until_complete(client_modules, button):
    run(client_modules, REVIEW + f"const action='{button}';" + r"""
if(action==='Check B'){
  dialog.querySelector('textarea').value='Test approval';
  press('Activate');await until(()=>writes.length===1);
  assert.deepEqual(writes.shift(),['policy.activate',undefined]);
}
await lastPoll();
const checking=press(action);await until(()=>writes.length===1);
assert.equal(reads.length,4);
const stillBusy=checking.disabled;
await release();
assert.deepEqual(labels(),[done,waiting]);
assert.ok(stillBusy);
assert.ok(bind.parentElement.hidden);
assert.equal(polls(),1);
assert.deepEqual(reads,['A','B','A','B','A','B']);
finish(jobs.B);await tick(3000);
assert.deepEqual(labels(),[done,done]);
assert.ok(!bind.parentElement.hidden&&!bind.checked);
assert.equal(polls(),0);
assert.deepEqual(writes,[['job.create','B']]);
""")


def test_trial_and_regular_check_during_one_poll_share_a_single_refresh(client_modules):
    run(client_modules, REVIEW + r"""
await lastPoll();
press('Check rota');await until(()=>writes.length===1);
press('Check a change');await settle();
const form=document.querySelector('form');
assert.ok(form,document.body.textContent);
form.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
await until(()=>writes.length===2);
await release();
assert.equal(reads.length,6);
assert.deepEqual(labels(),[done,waiting]);
assert.match(dialog.textContent,/Change check waiting/);
assert.equal(polls(),1);
finish(jobs.B);await tick(3000);
assert.deepEqual(labels(),[done,done]);
assert.equal(polls(),1);
finish(trial);await tick(3000);
assert.match(dialog.textContent,/Change check complete/);
assert.equal(polls(),0);
assert.deepEqual(writes,[['job.create','B'],['job.create','A']]);
""")


def test_manual_refresh_joins_poll_and_ordinary_check_reads_once(client_modules):
    run(client_modules, REVIEW + r"""
await lastPoll();
press('Refresh checks');await settle();await release();
assert.equal(reads.length,4);
assert.equal(polls(),0);
assert.deepEqual(labels(),[done,'Not checked']);
dialog.querySelector('tbody').querySelectorAll('tr')[1].querySelector('button').click();
await until(()=>writes.length===1);
assert.deepEqual(labels(),[done,waiting]);
assert.equal(reads.length,6);
assert.equal(polls(),1);
""")


@pytest.mark.parametrize('end', ['dom.closeDialog(dialog)', 'api.clearSessionState()'])
def test_pending_refresh_stops_with_review_or_session(client_modules, end):
    run(client_modules, REVIEW + r"""
await lastPoll();
press('Check rota');await until(()=>writes.length===1);
""" + end + r""";
await release();
assert.equal(reads.length,4);
assert.equal(polls(),0);
""")


def test_failed_refresh_keeps_the_last_complete_batch_and_does_not_retry(client_modules):
    run(client_modules, REVIEW + r"""
await lastPoll();
press('Check rota');await until(()=>writes.length===1);
failHistory='A';await release();
assert.match(dialog.textContent,/Try again later/);
assert.deepEqual(labels(),[waiting,'Not checked']);
assert.equal(reads.length,6);
assert.equal(polls(),0);
failHistory=null;press('Refresh checks');await settle();
assert.deepEqual(labels(),[done,waiting]);
assert.equal(polls(),1);
assert.deepEqual(writes,[['job.create','B']]);
""")


def test_late_result_from_failed_poll_cannot_change_check_all_targets(client_modules):
    run(client_modules, REVIEW + r"""
failHistory='B';await lastPoll();
assert.match(dialog.textContent,/Try again later/);
await release(); // A's late answer says complete, but the table still shows A in progress.
assert.deepEqual(labels(),[waiting,'Not checked']);
failHistory=null;press('Check all affected rotas');await until(()=>writes.length>0);
assert.deepEqual(writes,[['job.create','B']]);
assert.deepEqual(labels(),[done,waiting]);
""")


def test_check_all_shows_successful_checks_and_reports_a_sibling_refusal(client_modules):
    run(client_modules, REVIEW + r"""
finish(jobs.A);await tick(3000);
refuseCheck='A';press('Check all affected rotas');await until(()=>writes.length===2);
assert.deepEqual(labels(),[done,waiting]);
assert.match(document.body.textContent,/Rota changed/);
assert.equal(polls(),1);
""")
