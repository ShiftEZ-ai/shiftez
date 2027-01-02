"""An answer that comes after a change of person, or for a page since left, is refused before it is read. The browser is told that
nobody will read it: otherwise its request never ends. The real compiled api.ts in Node."""
import pytest

from .test_client_command_confirm import run

# `late(body)`: one held answer whose body tells whether it was cancelled; `unhandled` collects what nobody caught.
LATE = """
const unhandled=[];process.on('unhandledRejection',e=>unhandled.push(String(e)));
let give,cancelled=0,asked=0;
const late=(body,status=200)=>{globalThis.fetch=()=>{asked++;return new Promise(done=>{give=()=>{
  const r=new Response(body==='none'?null:new ReadableStream({start(c){c.enqueue(new TextEncoder().encode('{"secret":"of the last person"}'));c.close();},
    cancel(){cancelled++;if(body==='fails')throw new Error('Connection gone');}}),{status:body==='none'?204:status,headers:{'Content-Type':'application/json'}});
  if(body==='locked')r.body.getReader();
  done(r);};});};};
const said=p=>p.then(v=>({value:v}),e=>({code:e.code,message:e.message}));
const turn=()=>atWork(new Promise(done=>realSetTimeout(done,20)));  // the page's own clock, and its read limit, stand still
"""


def test_worker_probes_release_both_bodies_even_when_the_older_answer_arrives_last(client_modules):
    got = run(client_modules, "()=>'ok'", LATE + """
        late('full',503);
        const first=m.probeWorkers(),finishFirst=give;
        late('full',200);
        const next=m.reprobeWorkers('job-1');
        give();
        const up=await next,released=cancelled;
        finishFirst();
        const old=await first;
        console.log(JSON.stringify({up,old,known:m.workersKnown(),released,cancelled}));
    """)
    assert got == {'up': True, 'old': False, 'known': True, 'released': 1, 'cancelled': 2}


@pytest.mark.parametrize('body', ['full', 'fails', 'locked', 'none'])
@pytest.mark.parametrize('ask', ["m.request('/api/pulse')", "m.request('/api/commands',{method:'POST',body:'{}'})", "m.downloadBlob('/api/file')"])
def test_an_answer_after_a_change_of_person_is_refused_as_before_and_ended(client_modules, ask, body):
    got = run(client_modules, "()=>'ok'", LATE + f"late('{body}');const p=said({ask});await turn();"
              "m.clearSessionState();give();const end=await atWork(p);await turn();console.log(JSON.stringify({end,cancelled,unhandled}));")
    assert got['end']['code'] == 'SESSION_CHANGED' and 'value' not in got['end']
    assert got['cancelled'] == (body in ('full', 'fails')) and got['unhandled'] == []


@pytest.mark.parametrize('ask', ["m.request('/api/pulse',{signal:stop.signal})", "m.downloadBlob('/api/file',{signal:stop.signal})"])
def test_an_answer_for_a_page_since_left_is_refused_as_before_and_ended(client_modules, ask):
    got = run(client_modules, "()=>'ok'", LATE + f"late('full');const stop=new AbortController(),p=said({ask});await turn();"
              "stop.abort();give();const end=await atWork(p);await turn();console.log(JSON.stringify({end,cancelled,unhandled}));")
    assert got['end']['code'] == 'PAGE_LEFT' and got['cancelled'] == 1 and got['unhandled'] == []


@pytest.mark.parametrize('changed', [False, True])
def test_two_callers_of_one_read_both_have_its_answer_or_its_refusal(client_modules, changed):
    got = run(client_modules, "()=>'ok'", LATE + "late('full');const both=[said(m.get('/api/shared')),said(m.get('/api/shared'))];await turn();"
              + ("m.clearSessionState();" if changed else "") + "give();const ends=await atWork(Promise.all(both));await turn();"
              "console.log(JSON.stringify({ends,asked,cancelled,unhandled}));")
    assert got['asked'] == 1 and got['unhandled'] == [] and got['cancelled'] == changed
    if changed:
        assert [end['code'] for end in got['ends']] == ['SESSION_CHANGED'] * 2
    else:
        assert [end['value'] for end in got['ends']] == [{'secret': 'of the last person'}] * 2
