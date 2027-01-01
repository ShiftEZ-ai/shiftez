"""When the connection returns, the page checks at once whether you are still signed in (the compiled client in Node)."""
import json

import pytest

from .test_client_app_fragments import cut, node
from .test_client_startup_pulse import pulse_harness

# The app's own listener and onPulse beside the real api.js. A redraw is on its way: `polling` stays true throughout.
PAGE = r"""
const sent=[],covers=[],answers=[];let covered=false;
globalThis.window=new EventTarget();globalThis.window.setTimeout=setTimeout;globalThis.window.clearTimeout=clearTimeout;globalThis.location={hash:''};globalThis.document={cookie:'rota_csrf=first'};
const api=await import(API),{checkSessionOnReturn}=api,resuming=()=>covered;
const headers={'X-Session-Id':'own'},settle=async()=>{for(let i=0;i<5;i++)await new Promise(done=>setImmediate(done));};
globalThis.fetch=async(path,options={})=>{
  if(path==='/api/me')return new Response('{}',{headers});
  sent.push([options.method||'GET',path]);
  return new Promise((ok,no)=>answers.push({ok,no}));};
window.addEventListener('session-expired',e=>covers.push(e.detail.code));
await api.request('/api/me');
let me={roles:['staff'],organisation:{}},polling=true,drops=0,reconnectQueued=false,connectionInterrupted=false,pulseOwed=false,burst=null,
  burstTimer=0,deferredPulse=null,connected=true,seenActivity=null;
const online=async()=>{window.dispatchEvent(new Event('online'));await settle();};
const reply={holds:a=>a.ok(new Response(null,{status:204,headers})),ended:a=>a.ok(new Response(null,{status:401})),
  refused:a=>a.ok(new Response(null,{status:403})),other:a=>a.ok(new Response(null,{status:204,headers:{'X-Session-Id':'another'}})),
  fault:a=>a.ok(new Response(null,{status:500})),down:a=>a.ok(new Response(null,{status:503})),busy:a=>a.ok(new Response(null,{status:429})),
  portal:a=>a.ok(new Response('<html>',{status:200})),unreachable:a=>a.no(new TypeError('no answer'))};
"""
HEAD = ['HEAD', '/auth/session']


def run(client_modules, body, setup=''):
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    listener = cut(app, r"\n(window\.addEventListener\('online', \(\) => \{ if \(me\).*?\}\);)\n")
    return node(PAGE.replace('API', json.dumps((client_modules / 'api.js').as_uri())) + pulse_harness(client_modules)
                + setup + listener + body + '\nprocess.exit(0);')


@pytest.mark.parametrize(('answer', 'covers'), [
    ('holds', []), ('ended', ['SESSION_EXPIRED']), ('refused', ['SESSION_EXPIRED']), ('other', ['SESSION_EXPIRED']),
    ('fault', []), ('down', []), ('busy', []), ('portal', []), ('unreachable', [])])
def test_the_session_is_checked_once_while_the_page_is_reloading(client_modules, answer, covers):
    """Only the server's own answer ends the session. No answer is not asked for again until the next return."""
    got = run(client_modules, f'const answer=reply[{json.dumps(answer)}];' + r"""
await online();await online();await online();const during=[...sent],early=[...covers];
if(answers[0])answer(answers[0]);await settle();
// A minute of the page's own clock would show a loop: no timer is left that could ask again.
const after=[...sent],said=[...covers],timers=process.getActiveResourcesInfo().filter(x=>x==='Timeout').length;
await online();
console.log(JSON.stringify({during,early,after,said,timers,next:sent.length,polling,pulseOwed,reconnectQueued}));""")
    assert got == {'during': [HEAD], 'early': [], 'after': [HEAD], 'said': covers, 'timers': 0, 'next': 2,
                   'polling': True, 'pulseOwed': True, 'reconnectQueued': True}  # the pulse still follows the redraw


@pytest.mark.parametrize(('state', 'setup'), [('signed out', 'me=null;'), ('covered', 'covered=true;')])
def test_nothing_is_asked_where_nobody_is_signed_in(client_modules, state, setup):
    assert run(client_modules, setup + 'await online();console.log(JSON.stringify(sent));') == []


def test_an_answer_for_an_earlier_session_is_dropped(client_modules):
    got = run(client_modules, "await online();api.clearSessionState();reply.ended(answers[0]);await settle();console.log(JSON.stringify({sent,covers}));")
    assert got == {'sent': [HEAD], 'covers': []}


def test_a_plan_and_billing_account_is_checked_without_a_pulse(client_modules):
    got = run(client_modules, "await online();reply.ended(answers[0]);await settle();console.log(JSON.stringify({sent,covers,accounts}));",
              'let accounts=0;billingOnly=()=>true;const checkAccount=async()=>{accounts++;};')
    assert got == {'sent': [HEAD], 'covers': ['SESSION_EXPIRED'], 'accounts': 1}


@pytest.mark.parametrize(('answer', 'doubt', 'covers'), [
    ('unreachable', True, []), ('holds', True, []), ('ended', False, ['SESSION_EXPIRED'])])
def test_a_session_already_in_doubt_keeps_its_own_clock(client_modules, answer, doubt, covers):
    """Its next question stays due whatever the return finds, except that the session has ended."""
    got = run(client_modules, f'const answer=reply[{json.dumps(answer)}];' + r"""
document.cookie='rota_csrf=next';
const read=api.request('/api/read').catch(e=>e.code);await settle();
answers[0].ok(new Response('{"error":{"code":"SESSION_EXPIRED","message":"ended"}}',{status:401}));await settle();
answers[1].no(new TypeError('no answer'));await read;await settle();
const before=api.sessionInDoubt(),clocks=()=>process.getActiveResourcesInfo().filter(x=>x==='Timeout').length,first=clocks();
await online();if(answers[2])answer(answers[2]);await settle();
console.log(JSON.stringify({before,doubt:api.sessionInDoubt(),kept:first>0&&clocks()===first,ended:clocks()===0,covers,asked:sent.slice(2)}));""")
    assert got == {'before': True, 'doubt': doubt, 'kept': doubt, 'ended': not doubt, 'covers': covers, 'asked': [HEAD]}
