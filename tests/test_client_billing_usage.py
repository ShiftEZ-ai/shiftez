"""Exercise the real billing page with held responses and an organisation period crossing New Year."""
import json

from .client_clock import CLOCK
from .test_client_billing_parity import _run_node
from .test_client_settings_sections import DEPT_DOM


def usage(client_modules, scenario):
    script = DEPT_DOM + CLOCK + f"const base={json.dumps(client_modules.as_uri() + '/')};" + r"""
globalThis.Element = Node;
const {billingPage} = await import(base+'billing.js'), api = await import(base+'api.js');
const asked = [], held = [];
globalThis.fetch = async (path, options) => {
  if (path === '/api/billing') return json({status:'none', usage:{people:{used:4,limit:15},
    departments:{used:2,limit:null}}, auto_schedule_runs:7, subscription:null, plans:[]});
  if (path === '/api/billing/account') return json({invoices:[], payments:[]});
  asked.push([path, options.method]);
  return new Promise(resolve => held.push(resolve));
};
const metric = (n, total=null, measured=0) => ({total, measured, missing:n-measured, estimated:0, estimated_total:null});
const result = (offset=0, total=5) => {
  const jobs = Math.min(2,total-offset);
  return {period:{starts_on:'2026-12-28', ends_on:'2027-01-05'}, jobs,
    pagination:{limit:2,offset,total,has_more:offset+2<total}, retries:offset||!jobs?0:3,
    by_kind_status:!jobs?{}:offset?{score_check:{completed:jobs}}:{generation:{failed:1},validation:{succeeded:1}},
    queue_seconds:jobs?metric(jobs,0,1):metric(0), preparation_seconds:metric(jobs),
    search_seconds:jobs?metric(jobs,62,1):metric(0)};
};
const reply = async (data, status=200) => {
  held.shift()(new Response(JSON.stringify(data),{status,headers:{'Content-Type':'application/json'}}));
  await settle();
};
const host=document.createElement('div');document.body.append(host);
let active=true;
await billingPage(host,()=>active);
const byName=name=>host.querySelectorAll('button').find(b=>b.textContent===name);
const toggle=byName('Usage history for jobs'), panel=document.getElementById(toggle.getAttribute('aria-controls'));
const read=()=>({text:panel.textContent,expanded:toggle.getAttribute('aria-expanded'),
  next:!!byName('Next'),previous:!!byName('Previous'),retry:!!byName('Retry')});
const out={initial:asked.length,overview:host.textContent};
""" + scenario + """
console.log(JSON.stringify({...out,asked,failures}));
"""
    observed = _run_node(script)
    assert observed['failures'] == []
    return observed


def test_job_pages_use_the_server_bounds_and_only_total_describes_the_period(client_modules):
    got = usage(client_modules, """
toggle.click();await reply(result());out.first=read();
byName('Next').click();out.waiting=read();await reply(result(2));out.middle=read();
byName('Next').click();await reply(result(4));out.last=read();
byName('Previous').click();await reply(result(2));out.back=read();
toggle.click();out.closed=read();toggle.click();await reply(result(0,0));out.empty=read();
""")
    path = '/api/billing/usage'
    period = path + '?from=2026-12-28&to=2027-01-05&limit=2&offset='
    assert got['initial'] == 0
    assert got['asked'] == [[url, 'GET'] for url in [path, period+'2', period+'4', period+'2', path]]
    assert 'Active people4 of 15' in got['overview'] and 'Auto-schedule runs this month7' in got['overview']
    first = got['first']
    assert first['expanded'] == 'true' and first['next'] and not first['previous']
    for text in ('28 Dec 2026 – 4 Jan 2027', 'Jobs this period5', 'This page Jobs 1–2 3 retries',
                 'Auto-schedule1 failed', 'Rota check1 succeeded', 'Queue time0 s (1 measured) 1 unknown',
                 'Preparation time2 unknown', 'Search time1 min 2 s (1 measured) 1 unknown'):
        assert text in first['text']
    assert 'Jobs this period' not in got['waiting']['text']
    assert got['middle']['next'] and got['middle']['previous'] and got['back'] == got['middle']
    assert 'This page Jobs 3–4 0 retries' in got['middle']['text']
    assert 'Jobs this period5' in got['last']['text'] and 'Score check1 completed' in got['last']['text']
    assert not got['last']['next'] and got['last']['previous']
    assert got['closed']['expanded'] == 'false' and not got['closed']['text']
    assert 'Jobs this period0' in got['empty']['text'] and 'This page' not in got['empty']['text']


def test_denied_and_failed_pages_clear_results_and_never_echo_error_details(client_modules):
    got = usage(client_modules, """
toggle.click();await reply(result());byName('Next').click();
await reply({error:{code:'INTERNAL_ERROR',message:'Synthetic private detail'}},500);out.failed=read();
byName('Retry').click();await reply({error:{code:'FORBIDDEN',message:'Synthetic private detail'}},403);out.denied=read();
toggle.click();toggle.click();await reply({...result(),pagination:{...result().pagination,total:true}});out.invalid=read();
""")
    assert got['asked'][1] == got['asked'][2]
    for key in ('failed', 'invalid'):
        assert got[key]['retry'] and 'Couldn’t load job usage.' in got[key]['text']
        assert 'Jobs this period' not in got[key]['text'] and 'private' not in got[key]['text']
    assert got['denied']['text'] == 'Not available for your role.' and not got['denied']['retry']


def test_closed_replaced_and_signed_out_reads_cannot_repopulate_job_usage(client_modules):
    got = usage(client_modules, """
toggle.click();toggle.click();toggle.click();
held.reverse();await reply(result(0,8));await reply(result());out.reopened=read();
byName('Next').click();active=false;await reply(result(2,8));out.left=read();
active=true;toggle.click();toggle.click();await reply(result());out.before=read();
window.dispatchEvent(new Event('session-expired'));out.expired=read();
toggle.click();api.clearSessionState();await reply(result(0,9));out.after=read();toggle.click();
""")
    assert 'Jobs this period8' in got['reopened']['text']
    assert 'Jobs this period' not in got['left']['text']
    assert 'Jobs this period5' in got['before']['text']
    assert not got['after']['text'] and got['after']['expanded'] == 'false'
    assert not got['expired']['text'] and got['expired']['expanded'] == 'false'
    assert len(got['asked']) == 5
