"""Issue 3851: candidate evidence opened from a proposal shows only that proposal's result, even on its first page, and a
replaced result leads to the latest proposal instead of rebinding the old dialog; an unchanged result can be retried
(real compiled candidate_review.ts in Node with the small fake DOM of test_client_form_answers.py, fetch stubbed)."""
import json
import subprocess

from tests.test_client_form_answers import FORM_DOM


def test_a_replaced_first_page_is_never_shown_and_an_unchanged_retry_is(client_modules):
    script = FORM_DOM + r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};
const {candidateReview}=await import(""" + json.dumps((client_modules / 'candidate_review.js').as_uri()) + r""");
const turn=async()=>{for(let i=0;i<10;i++)await new Promise(r=>setTimeout(r,0));};
const page=(proposal,rows)=>({total:rows.length,eligible:rows.length,reasons:{},candidates:rows,has_more:false,
  proposal_identity:proposal,identity:proposal+'-page'});
const answer=body=>new Response(JSON.stringify(body),{status:200,headers:{'content-type':'application/json'}});
const name=(kind,id)=>id,row={person_id:'p1',shift_id:'s1',exclusions:[]},out={};
const open=()=>document.querySelectorAll('dialog').filter(d=>d.open).at(-1);
const buttons=()=>open()?.querySelectorAll('button')||[];

// 1. The result was replaced before the first page: nothing of it is shown; Review latest proposal opens the latest one.
let latest=0;
globalThis.fetch=async()=>answer(page('replaced',[row]));
candidateReview('job',name,'UTC',undefined,undefined,undefined,{proposal:'opened',reviewLatest:()=>{latest++;}});
await turn();
const dialog=open();
out.replaced={text:dialog.textContent.includes('This proposal changed since it was opened.'),rows:dialog.textContent.includes('p1')};
const latestButton=[...buttons()].find(b=>b.textContent==='Review latest proposal');
latestButton.click();await turn();
out.latest={called:latest,closed:!dialog.open};

// 2. The same result, read again after a failure, is shown.
let calls=0;
globalThis.fetch=async()=>{calls++;return calls===1?new Response('{}',{status:500}):answer(page('opened',[row]));};
candidateReview('job',name,'UTC',undefined,undefined,undefined,{proposal:'opened',reviewLatest:()=>{latest++;}});
await turn();
const retry=[...buttons()].find(b=>/Retry|Try again/.test(b.textContent));
out.retryOffered=!!retry;retry?.click();await turn();
out.retried={calls,rows:open().textContent.includes('p1'),stale:open().textContent.includes('changed since')};
console.log(JSON.stringify(out));process.exit(0);"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    got = json.loads(run.stdout.strip().splitlines()[-1])
    assert got == {'replaced': {'text': True, 'rows': False}, 'latest': {'called': 1, 'closed': True},
                   'retryOffered': True, 'retried': {'calls': 2, 'rows': True, 'stale': False}}, got
