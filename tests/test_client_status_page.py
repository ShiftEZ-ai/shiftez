"""The public page never inherits session credentials, data or mutation retries from the app."""
import json

from .test_client_app_fragments import node


def test_health_and_approved_notices_are_independent(client_modules):
    module = json.dumps((client_modules / 'public_status.js').as_uri())
    result = node(f'const {{statusView}}=await import({module});' + r"""
const now='2026-12-30T10:00:00Z',later='2026-12-31T10:00:00Z';
const healthy={status:'operational',observed_at:now,notices:[],
  components:['api','database','worker'].map(name=>({name,status:'operational'}))};
const incident=state=>({state,component:'worker',kind:'incident',starts_at:now});
const maintenance=state=>({state,component:'database',kind:'maintenance',starts_at:state==='scheduled'?later:now});
const view=(...notices)=>statusView({...healthy,notices});
const schedule=view(maintenance('scheduled')),outage=statusView({...healthy,status:'outage'});
const rejects=part=>{try{statusView({...healthy,...part});return false;}catch{return true;}};
console.log(JSON.stringify({
  checks:view().services,healthy:view().summary,future:schedule.summary,update:schedule.updates[0].state,
  incidents:['investigating','identified','monitoring'].map(state=>view(incident(state)).summary),
  maintaining:view(maintenance('in_progress')).summary,
  both:view(incident('investigating'),maintenance('in_progress')).summary,
  ended:view(incident('resolved'),maintenance('completed')).summary,
  outage:outage.summary,unknown:statusView({...healthy,status:'unknown'}).summary,
  malformed:[{status:'constructor'},{notices:[incident('__proto__')]},{components:[]},{observed_at:'yesterday'}].map(rejects)
}));""")
    assert result['checks'] == [
        {'name': name, 'state': 'Operational', 'tone': 'operational'}
        for name in ['API', 'Database', 'Background worker']
    ]
    assert result['healthy'] == result['future'] == result['ended'] == 'Service checks operational'
    assert result['update'] == 'Scheduled'
    assert result['incidents'] == ['Active incident'] * 3
    assert result['maintaining'] == 'Maintenance in progress'
    assert result['both'] == 'Active incident · Maintenance in progress'
    assert result['outage'] == 'Service outage'
    assert result['unknown'] == 'Service status unknown'
    assert result['malformed'] == [True] * 4


def test_anonymous_transport_and_uncertain_delivery(client_modules):
    module = json.dumps((client_modules / 'public_status.js').as_uri())
    result = node(f'const {{readStatus,sendReport}}=await import({module});' + r"""
const calls=[],id='00000000-0000-4000-8000-000000000001',now='2026-12-30T10:00:00Z';
const receipt={id,received_at:now},report={kind:'support',area:'sign_in',symptom:'help',extra:'never send'};
const answers=[Response.json({status:'unknown',observed_at:now,components:[{name:'worker',status:'unknown'}],notices:[]}),
  Response.json(receipt,{status:201}),new Response(null,{status:429}),new Response(null,{status:503}),
  Response.json(receipt),Response.json({id:'invalid',received_at:now},{status:201}),null];
globalThis.fetch=async(path,options)=>{
  const {method='GET',body,credentials,cache,redirect,headers,referrer,referrerPolicy,mode,signal}=options;
  calls.push([path,method,body&&JSON.parse(body),credentials,cache,redirect,headers,referrer,referrerPolicy,mode,!!signal]);
  const response=answers.shift();if(!response)throw new TypeError('offline');return response;
};
const attempt=async input=>{try{const response=await sendReport(input);return response.limited?'limited':response.id;}
  catch{return 'unconfirmed';}};
const summary=(await readStatus()).summary;
const results=[];
for(const value of ['sign_in','sign_in','sign_in','sign_in','sign_in','sign_in','constructor','private text'])
  results.push(await attempt({...report,area:value}));
console.log(JSON.stringify({calls,summary,results}));""")
    assert result['summary'] == 'Service status unknown'
    assert result['results'] == ['00000000-0000-4000-8000-000000000001', 'limited'] + ['unconfirmed'] * 6
    opts = ['omit', 'no-store', 'error']
    privacy = ['', 'same-origin', 'same-origin', True]
    report = {'kind': 'support', 'area': 'sign_in', 'symptom': 'help'}
    assert result['calls'] == [
        ['/api/status', 'GET', None, *opts, None, *privacy],
        *[['/api/status/intake', 'POST', report, *opts, {'Content-Type': 'application/json'}, *privacy]] * 6,
    ]
