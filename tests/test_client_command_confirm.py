"""maintenance: a command whose outcome is unknown (a dropped response, a gateway's 502–504, an unreadable reply) is never
"Not saved". The real compiled api.ts in Node (no DOM): the footer hears "Checking whether it saved…" (rota-save-checking),
the same command is sent again with the SAME Idempotency-Key until a real answer, and a confirmed save is "Saved"
(rota-saved, replayed, so the page reads the rota again). A JSON refusal is "Not saved"; still unknown after the bound is
SAVE_UNCONFIRMED. No new key is ever minted for an unconfirmed body: not by a retry, not after a reload."""
import json
import subprocess
import pytest

from .client_clock import CLOCK

# A synthetic previous storage prefix, as a deployment in the prefix transition serves it (storage_names.ts).
PRIOR = 'prior_app'

# A fictional server: a command is committed once per Idempotency-Key and its receipt replayed (apps/api/commands.py).
# `answer(n,key)` returns how the n-th request is answered: 'drop' (committed, response lost), 'html502' (not reached),
# 'html503', 'html200' (a 200 with a proxy's page), 'hang' (no answer: committed, nothing comes back until aborted),
# 'slow' (a 200 after 12 s), 'refuse' (a JSON 422), 'stale' (a JSON 409 STALE_REVISION, nothing committed), 'busy' (the
# server's own 503: not saved), 'limited' (a JSON 429), 'committed500' and 'fault500' (a JSON 500 after the commit, or
# without one), or 'ok'. Timers run on the virtual clock (client_clock.py): an answer that does come beats every timer,
# however busy the machine is. `answer` may
# return a promise, to answer when the test says so; 'hang' and 'slow' leave the time to the virtual clock.
# Backoff delays (`delays`) and command timeouts (`timeouts`) are recorded.
HARNESS = """const PREFIX=%s;
globalThis.document={cookie:'rota_csrf=fictional',querySelector:q=>q==='meta[name="rota-legacy-client-prefix"]'&&PREFIX?{content:PREFIX}:null,createElement:()=>({classList:{contains:()=>false,add(){},remove(){}},setAttribute(){}})};
const store=new Map();globalThis.sessionStorage={getItem:k=>store.has(k)?store.get(k):null,setItem:(k,v)=>store.set(k,String(v)),removeItem:k=>store.delete(k)};
""" + CLOCK + """virtualClock=true;const delays=[],timeouts=[],BACKOFF=[1000,2000,4000,8000,15000,30000],onClock=setTimeout;
globalThis.setTimeout=(fn,ms=0,...args)=>{if(ms>=1000)(BACKOFF.includes(ms)?delays:timeouts).push(ms);return onClock(fn,ms,...args);};
const committed=new Map(),keys=[],receipts=[];let n=0;
globalThis.fetch=async(path,options)=>{
  // The receipt read (GET /api/commands/{key}): committed, or RECEIPT_NOT_FOUND. Not a send: not counted in keys.
  if(String(path).startsWith('/api/commands/')){const k=decodeURIComponent(String(path).slice(14));receipts.push(k);
    return committed.has(k)?new Response(JSON.stringify({status:'committed',result:committed.get(k)}),{headers:{'Content-Type':'application/json'}})
      :new Response(JSON.stringify({error:{code:'RECEIPT_NOT_FOUND',message:'No committed receipt was found for this operation key'}}),{status:404,headers:{'Content-Type':'application/json'}});}
  const key=new Headers(options.headers).get('Idempotency-Key');keys.push(key);let how=answer(++n,key);if(how instanceof Promise)how=await atWork(how);
  if(how==='html502'||how==='html503')return new Response('<html>Bad gateway</html>',{status:how==='html502'?502:503,headers:{'Content-Type':'text/html'}});
  if(how==='slow')await new Promise(done=>setTimeout(done,12000));  // a slow answer that succeeds (past the old 10 s alarm)
  if(how==='html200')return new Response('<html>Signed out by the proxy</html>',{status:200,headers:{'Content-Type':'text/html'}});
  if(how==='hang'){if(!committed.has(key))committed.set(key,{workspace:{id:'ws-1',revision:committed.size+2,content_revision:1}});
    return new Promise((_,fail)=>options.signal.addEventListener('abort',()=>fail(new DOMException('Aborted','AbortError'))));}
  if(how==='stale')return new Response(JSON.stringify({error:{code:'STALE_REVISION',message:'Another session changed this record; reload and reconcile'}}),{status:409,headers:{'Content-Type':'application/json'}});
  if(how==='refuse')return new Response(JSON.stringify({error:{code:'SCHEMA_INVALID',message:'Choose a person.'}}),{status:422});
  if(how==='busy')return new Response(JSON.stringify({error:{code:'CATALOGUE_BUSY',message:'The catalogue is busy. Try again.'}}),{status:503});
  if(how==='limited')return new Response(JSON.stringify({error:{code:'RATE_LIMITED',message:'Too many changes in a short time; wait a minute and try again'}}),{status:429});
  if(how==='timeout503')return new Response(JSON.stringify({error:{code:'COMMAND_WRITE_TIMEOUT',message:'The system is busy, so this change was not saved. Try again.'}}),{status:503});
  if(how==='uncoded503')return new Response(JSON.stringify({error:{message:'Unavailable'}}),{status:503,headers:{'Content-Type':'application/json'}});
  if(how==='fault500')return new Response(JSON.stringify({error:{code:'INTERNAL_ERROR',message:'Unexpected error'}}),{status:500});
  if(!committed.has(key))committed.set(key,{workspace:{id:'ws-1',revision:committed.size+2,content_revision:1}});
  if(how==='drop')throw new TypeError('Response lost after the commit');
  if(how==='committed500')return new Response(JSON.stringify({error:{code:'INTERNAL_ERROR',message:'Unexpected error'}}),
    {status:500,headers:{'Content-Type':'application/json'}});
  return new Response(JSON.stringify(committed.get(key)),{headers:{'Content-Type':'application/json'}});};
const legacy=PREFIX&&PREFIX+'.pending-commands',neutral='rota.pending-commands';
const url=%s;const m=await import(url);
const events=[];globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout});
for(const t of ['rota-save-checking','rota-saved','rota-save-failed'])window.addEventListener(t,e=>events.push({t,code:e.detail?.code,replayed:e.detail?.replayed}));
const assign=api=>api.command('shift.update',{assignments:['person-a']},'shift-1',3).then(r=>({ok:r}),e=>({code:e.code,message:e.message}));
"""


def run(client_modules, answer, body, prefix=PRIOR):
    script = f"let answer={answer};" + HARNESS % (json.dumps(prefix), json.dumps((client_modules / 'api.js').as_uri())) + body
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_a_dropped_assign_response_is_checked_then_saved_with_the_same_key(client_modules):
    got = run(client_modules, "(n)=>n===1?'drop':'ok'",
              "const r=await assign(m);console.log(JSON.stringify({r,keys,writes:committed.size,events,checking:m.confirmingNow()}));")
    assert got['r'] == {'ok': {'workspace': {'id': 'ws-1', 'revision': 2, 'content_revision': 1}}}
    assert len(got['keys']) == 2 and got['keys'][0] == got['keys'][1] and got['writes'] == 1
    assert got['events'] == [{'t': 'rota-save-checking'}, {'t': 'rota-saved', 'replayed': True}]
    assert got['checking'] is False


def test_a_502_or_an_unreadable_reply_is_replayed_with_the_same_key_until_saved(client_modules):
    got = run(client_modules, "(n)=>n===1?'html502':n===2?'html503':'ok'",
              "const r=await assign(m);console.log(JSON.stringify({r:!!r.ok,keys,writes:committed.size,events,delays}));")
    assert got['r'] and len(got['keys']) == 3 and len(set(got['keys'])) == 1 and got['writes'] == 1
    assert got['events'] == [{'t': 'rota-save-checking'}, {'t': 'rota-saved', 'replayed': True}]
    assert got['delays'] == [1000, 2000]  # bounded backoff, never "Reload before making changes"


def test_a_json_refusal_is_not_saved_with_the_servers_message(client_modules):
    busy = run(client_modules, "(n)=>'busy'", "const r=await assign(m);console.log(JSON.stringify({r,keys,events}));")
    # A 503 the contract classes DEFINITE (UNAVAILABLE_OUTCOME) is said at once with the server's words: never replayed.
    assert busy['r'] == {'code': 'CATALOGUE_BUSY', 'message': 'The catalogue is busy. Try again.'} and len(busy['keys']) == 1
    assert [e['t'] for e in busy['events']] == ['rota-save-failed']
    got = run(client_modules, "(n)=>'refuse'",
              "const r=await assign(m);const again=await assign(m);"
              "console.log(JSON.stringify({r,keys,events,stored:[legacy,neutral].map(k=>sessionStorage.getItem(k))}));")
    assert got['r'] == {'code': 'SCHEMA_INVALID', 'message': 'Choose a person.'}
    assert [e['t'] for e in got['events']] == ['rota-save-failed', 'rota-save-failed']
    assert got['events'][0]['code'] == 'SCHEMA_INVALID'
    assert got['keys'][0] != got['keys'][1]  # a real refusal releases its key: the next try is a new command
    assert got['stored'] == [None, None]


@pytest.mark.parametrize('how', ['timeout503', 'uncoded503'])
def test_an_unknown_503_is_confirmed_with_the_same_key_never_said_not_saved(client_modules, how):
    """UNAVAILABLE_OUTCOME: COMMAND_WRITE_TIMEOUT is UNKNOWN (a commit-phase failure can follow the save), as is a 503
    with no code: the same command is replayed with the same key, and the server's "not saved" sentence is never shown."""
    got = run(client_modules, f"(n)=>n===1?'{how}':'ok'",
              "const r=await assign(m);console.log(JSON.stringify({r:!!r.ok,keys,events}));")
    assert got['r'] and len(got['keys']) == 2 and len(set(got['keys'])) == 1
    assert got['events'] == [{'t': 'rota-save-checking'}, {'t': 'rota-saved', 'replayed': True}]


@pytest.mark.parametrize('later', ['busy', 'limited'])
@pytest.mark.parametrize('first', ['drop', 'timeout503'])
def test_being_turned_away_after_an_unknown_answer_is_never_said_not_saved(client_modules, first, later):
    """The first sending may be stored ('drop') or not ('timeout503'). A replay the server turned away before it looked at
    the command proves neither, so the page keeps asking with the same key until an answer does."""
    got = run(client_modules, f"(n)=>n===1?'{first}':n<4?'{later}':'ok'",
              "const r=await assign(m);console.log(JSON.stringify({r:!!r.ok,keys,writes:committed.size,events}));")
    assert got['r'] and len(got['keys']) == 4 and len(set(got['keys'])) == 1 and got['writes'] == 1
    assert got['events'] == [{'t': 'rota-save-checking'}, {'t': 'rota-saved', 'replayed': True}]


@pytest.mark.parametrize('later,stored', [('committed500', True), ('fault500', False)])
def test_a_replay_that_fails_on_the_server_is_settled_by_the_receipt_alone(client_modules, later, stored):
    got = run(client_modules, f"(n)=>n===1?'timeout503':'{later}'",
              "const r=await assign(m);console.log(JSON.stringify({ok:!!r.ok,code:r.code??null,keys,receipts,events}));")
    assert (got['ok'], got['code']) == ((True, None) if stored else (False, 'SAVE_UNCONFIRMED'))
    assert len(got['keys']) == 2 and got['receipts'] == got['keys'][:1]
    assert got['events'][-1] == ({'t': 'rota-saved', 'replayed': True} if stored
                                 else {'t': 'rota-save-failed', 'code': 'SAVE_UNCONFIRMED'})


def test_a_change_pressed_again_after_an_unknown_end_is_not_said_not_saved_either(client_modules):
    """The change is stored and every answer lost: unconfirmed. Pressed again while the server is busy, it is still the
    same operation, so "busy" is no answer about it; one that stays so ends unconfirmed, never "not saved"."""
    got = run(client_modules, "()=>'drop'",
              "const first=await assign(m);answer=()=>'busy';const busy=await assign(m);let k=0;answer=()=>++k<3?'busy':'ok';"
              "const saved=await assign(m);console.log(JSON.stringify({first:first.code,busy:busy.code,saved:!!saved.ok,"
              "keys:[...new Set(keys)].length,writes:committed.size,failed:events.filter(e=>e.t==='rota-save-failed').map(e=>e.code)}));")
    assert got == {'first': 'SAVE_UNCONFIRMED', 'busy': 'SAVE_UNCONFIRMED', 'saved': True, 'keys': 1, 'writes': 1,
                   'failed': ['SAVE_UNCONFIRMED', 'SAVE_UNCONFIRMED']}


@pytest.mark.parametrize('reloaded', [False, True])
@pytest.mark.parametrize('answer,code', [('busy', 'CATALOGUE_BUSY'), ('limited', 'RATE_LIMITED'), ('refuse', 'SCHEMA_INVALID')])
def test_a_change_refused_for_certain_is_no_more_in_doubt_on_the_next_press(client_modules, answer, code, reloaded):
    """The server said that nothing was saved, and no earlier sending of it is in doubt. So the same press again is a press
    like the first: sent once, with the same plain words, never "Checking whether it saved…", also after a reload."""
    got = run(client_modules, f"()=>'{answer}'",
              f"const first=await assign(m),api={'await import(url+"?reloaded")' if reloaded else 'm'};const again=await assign(api);"
              "await new Promise(done=>setTimeout(done,240_000));"
              "console.log(JSON.stringify({said:[first,again],sent:keys.length,receipts,delays,events,kept:[...store.values()]}));")
    assert got['said'][0]['code'] == code and got['said'][0] == got['said'][1]
    assert (got['sent'], got['receipts'], got['delays'], got['kept']) == (2, [], [], [])
    assert got['events'] == [{'t': 'rota-save-failed', 'code': code}] * 2


def test_an_earlier_sending_in_doubt_stays_so_after_a_reload(client_modules):
    """The change may be stored: its answer never came. "Busy" is no answer about that one, in a page loaded again either."""
    got = run(client_modules, "()=>'drop'",
              "const first=await assign(m);answer=()=>'busy';const api=await import(url+'?reloaded'),busy=await assign(api);answer=()=>'ok';"
              "const saved=await assign(api);console.log(JSON.stringify({said:[first.code,busy.code],saved:!!saved.ok,"
              "keys:new Set(keys).size,writes:committed.size,kept:[...store.values()]}));")
    assert got == {'said': ['SAVE_UNCONFIRMED'] * 2, 'saved': True, 'keys': 1, 'writes': 1, 'kept': []}


def test_unknown_past_the_bound_is_unconfirmed_and_never_mints_a_new_key(client_modules):
    got = run(client_modules, "(n)=>n<=20?'html503':'ok'",
              "const r=await assign(m);const retry=await assign(m);"
              # A reload: a fresh api.ts in the same tab (sessionStorage kept) sends the same command with the same key.
              "const reloaded=await import(url+'?reload');const after=await assign(reloaded);"
              "console.log(JSON.stringify({r,retry:retry.code,after:!!after.ok,tries:keys.length,keys:[...new Set(keys)],events,writes:committed.size,"
              "stored:[legacy,neutral].map(k=>sessionStorage.getItem(k))}));")
    assert got['r'] == {'code': 'SAVE_UNCONFIRMED',
                        'message': 'Couldn’t confirm whether it saved. Check the rota before trying again.'}
    assert got['retry'] == 'SAVE_UNCONFIRMED' and got['tries'] == 21  # each: the first send and nine replays in the window
    assert got['events'] == [{'t': 'rota-save-checking'}, {'t': 'rota-save-failed', 'code': 'SAVE_UNCONFIRMED'},
                             {'t': 'rota-save-checking'}, {'t': 'rota-save-failed', 'code': 'SAVE_UNCONFIRMED'},
                             {'t': 'rota-saved', 'replayed': False}]
    assert got['after'] and got['writes'] == 1 and got['stored'] == [None, None]
    assert len(got['keys']) == 1  # one key for this body: the person's retry and the reloaded tab reused it


@pytest.mark.parametrize(('answer', 'code'), [('drop', 'SAVE_UNCONFIRMED'), ('committed500', 'INTERNAL_ERROR')])
def test_a_committed_write_without_its_reply_leaves_its_live_change_for_the_page_to_read(client_modules, answer, code):
    got = run(client_modules, f"(n,key)=>{{if(n===1)early=m.ownChange({{command:key}});return '{answer}';}}", """
let early;
const r=await assign(m),change={command:keys[0]},failed=m.ownChange(change);
answer=()=>'ok';
const retry=await assign(m);
console.log(JSON.stringify({code:r.code,early,failed,saved:!!retry.ok,confirmed:m.ownChange(change),keys:[...new Set(keys)],
  writes:committed.size}));""")
    assert got['code'] == code and got['writes'] == 1
    assert got['early'] is False and got['failed'] is False  # the pulse can arrive before or after the failure
    assert got['saved'] and got['confirmed'] and len(got['keys']) == 1  # confirmed receipt, same write


def test_the_unconfirmed_words_name_a_rota_only_for_a_rota_command(client_modules):
    got = run(client_modules, "(n)=>'ok'", "console.log(JSON.stringify([m.unconfirmedWords('shift.update'),m.unconfirmedWords('person.update'),"
              "m.unconfirmedWords('workspace.validate')]));")
    assert got == ['Couldn’t confirm whether it saved. Check the rota before trying again.',
                   'Couldn’t confirm whether it saved. Check it before trying again.',
                   'No clear answer came back. A check does not change the rota.']  # a check saves nothing: never "saved"


def test_a_hanging_assign_is_abandoned_at_the_timeout_then_confirmed_with_the_same_key(client_modules):
    got = run(client_modules, "(n)=>n===1?'hang':'ok'",
              "const r=await assign(m);console.log(JSON.stringify({r:!!r.ok,keys,writes:committed.size,events,timeouts,checking:m.confirmingNow()}));")
    assert got['r'] and len(got['keys']) == 2 and got['keys'][0] == got['keys'][1] and got['writes'] == 1
    assert got['events'] == [{'t': 'rota-save-checking'}, {'t': 'rota-saved', 'replayed': True}]  # never "Saving…" forever
    assert got['timeouts'] == [150000, 20000] and got['checking'] is False  # the first try, then a short replay


def test_a_200_with_an_unreadable_body_is_unknown_not_saved(client_modules):
    got = run(client_modules, "(n)=>n===1?'html200':'ok'",
              "const r=await assign(m);console.log(JSON.stringify({r,keys,writes:committed.size,events}));")
    assert got['r'] == {'ok': {'workspace': {'id': 'ws-1', 'revision': 2, 'content_revision': 1}}}  # the server's answer, not the page
    assert len(got['keys']) == 2 and got['keys'][0] == got['keys'][1] and got['writes'] == 1
    assert got['events'] == [{'t': 'rota-save-checking'}, {'t': 'rota-saved', 'replayed': True}]


def test_a_server_that_never_answers_is_unconfirmed_within_the_window(client_modules):
    """The first try waits COMMAND_TIMEOUT_MS (above the server's 120 s write budget); each replay REPLAY_TIMEOUT_MS; the
    whole confirmation ends CONFIRM_WINDOW_MS after the first try: never 23 minutes of "Checking whether it saved…"."""
    got = run(client_modules, "(n)=>'hang'",
              "const start=clock;const r=await assign(m);console.log(JSON.stringify({r:r.code,keys:[...new Set(keys)],sends:keys.length,"
              "events,timeouts,checking:m.confirmingNow(),took:clock-start,limits:[m.COMMAND_TIMEOUT_MS,m.REPLAY_TIMEOUT_MS,m.CONFIRM_WINDOW_MS]}));")
    first, replay, window = got['limits']
    assert (first, replay, window) == (150000, 20000, 180000)
    assert got['r'] == 'SAVE_UNCONFIRMED' and got['checking'] is False and len(got['keys']) == 1 and got['sends'] > 2
    assert got['timeouts'][0] == first and all(t <= replay for t in got['timeouts'][1:])
    assert got['events'] == [{'t': 'rota-save-checking'}, {'t': 'rota-save-failed', 'code': 'SAVE_UNCONFIRMED'}]
    return locals()


@pytest.mark.wall_benchmark
def test_a_server_that_never_answers_stays_within_confirmation_window(client_modules):
    state = test_a_server_that_never_answers_is_unconfirmed_within_the_window(client_modules)
    first, _, window = state['got']['limits']
    assert state['got']['took'] <= first + window


def test_a_slow_200_is_saved_with_no_busy_or_outage_signal(client_modules):
    """maintenance: slowness that ends in success is never an alarm: no server-health change ("Server busy" was the footer's
    word for a read past 10 s), no Checking, no failure; the save state alone said Saving… meanwhile."""
    got = run(client_modules, "(n)=>'slow'",
              "const health=[];window.addEventListener('server-health',e=>health.push(e.detail));"
              "const r=await assign(m);const read=await m.request('/api/me');"
              "console.log(JSON.stringify({r:!!r.ok,read:!!read.workspace,health,now:m.serverHealth(),events,keys:keys.length}));")
    assert got['r'] and got['read'] and got['keys'] == 2  # one save, one read: nothing resent
    assert got['health'] == [] and got['now'] == 'ok'
    assert got['events'] == [{'t': 'rota-saved', 'replayed': False}]


def test_a_slow_background_read_says_updating_and_never_touches_the_connection(client_modules):
    """LEAD-UIUX (supersedes D-1): a background read (a refresh after a save, a live update) still waiting after 10 s
    says "Updating…" (api.ts updatingNow, UPDATING_WORDS), clears when its 200 lands, and is never a connection state.
    An opening page's own reads keep their skeleton's "Still loading · 0:18" instead: no "Updating…" for them."""
    got = run(client_modules, "(n)=>'slow'",
              "const health=[],updating=[];window.addEventListener('server-health',e=>health.push(e.detail));"
              "window.addEventListener('reads-updating',e=>updating.push(e.detail));"
              "let mid=null;setTimeout(()=>{mid=m.updatingNow();},11000);"
              "const read=await m.background('/api/rota-refresh');const after=m.updatingNow();"
              "m.openingPage(true);let opening=null;setTimeout(()=>{opening=m.updatingNow();},11000);"
              "await m.get('/api/page-open');m.openingPage(false);"
              "console.log(JSON.stringify({read:!!read.workspace,mid,after,opening,updating,health,now:m.serverHealth(),words:m.UPDATING_WORDS}));")
    assert got['read'] and got['words'] == 'Updating…'
    assert got['mid'] is True and got['after'] is False and got['updating'] == [True, False]  # shown at 10 s, gone on the 200
    assert got['opening'] is False  # the opening page's read: its own skeleton speaks
    assert got['health'] == [] and got['now'] == 'ok'


def test_updating_never_repeats_what_the_footer_already_says(client_modules):
    """Never what is on screen already: a rota check's status poll is said by "Checking the rota · m:ss", and a read
    slow while a save is on its way is under "Saving…": neither says "Updating…"."""
    got = run(client_modules, "(n)=>'slow'",
              "const footer=()=>{const save=m.confirmingNow()||m.ownSavingNow();return {save:save?m.savingWords():'',updating:m.updatingNow()};};"
              "const states=[];for(const t of ['reads-updating','rota-saving','rota-save-checking','rota-save-settled','rota-saved'])"
              "window.addEventListener(t,()=>states.push({t,...footer()}));"
              "let poll=null;setTimeout(()=>{poll=m.updatingNow();},11000);await m.background('/api/jobs/job-1/status');"
              "let during=null;setTimeout(()=>{during=m.updatingNow();},11000);"
              "await Promise.all([assign(m),m.background('/api/rota-refresh')]);"
              "console.log(JSON.stringify({poll,during,states,after:m.updatingNow()}));")
    assert got['poll'] is False and got['during'] is False and got['after'] is False
    assert got['states'] and all(not sample['save'] or not sample['updating'] for sample in got['states'])


def test_a_save_waiting_for_its_turn_counts_as_a_save_on_its_way(client_modules):
    """A save of a draft waits until the one before it is answered and the edit is allowed. While it waits, a read that
    turned slow is not "Updating…" beside "Saving…", and a live update waits for it too; a merge's worker job, held for as
    long as no worker runs, is said as "Saving…" but keeps no live update waiting."""
    got = run(client_modules, "(n)=>'ok'",
              "let open;m.guardDraftEdits(()=>new Promise(r=>{open=r;}));const samples=[];"
              "const look=()=>samples.push([m.ownSavingNow(),m.updatingNow(),m.savingNow()]);"
              "for(const t of ['reads-updating','rota-save-pending'])window.addEventListener(t,look);"
              "const save=n=>m.command('shift.update',{workspace_id:'ws-1',n},'shift-1',2).then(()=>'ok',e=>e.code);"
              "const real=fetch;let read;globalThis.fetch=(p,o)=>String(p)==='/api/rota-refresh'?new Promise(r=>{read=()=>r(new Response('{}'));}):real(p,o);"
              "const first=save(1);await new Promise(r=>realSetTimeout(r,5));"
              # The first save is answered; the second one, still behind the guard, has not been sent when the read turns slow.
              "let queued;window.addEventListener('rota-saved',()=>look(),{once:true});queued=save(2);open(true);await first;"
              "const slow=m.background('/api/rota-refresh');await new Promise(r=>setTimeout(r,11000));look();const sent=keys.length,waiting=[...samples];"
              "open(true);await queued;const after=[m.ownSavingNow(),m.updatingNow(),m.savingNow()];read();await slow;"
              "const end=m.beginSaveHold('workspace.merge.apply',['ws-1'],{words:'x',label:'y',run(){}});"
              "const merge=[m.ownSavingNow(),m.savingNow()];end();"
              "console.log(JSON.stringify({waiting,sent,after,merge}));")
    assert got['sent'] == 1 and len(got['waiting']) >= 5
    assert all(sample == [True, False, True] for sample in got['waiting']), got['waiting']
    assert got['after'] == [False, True, False]
    assert got['merge'] == [True, False]


def test_a_background_check_job_is_not_the_persons_save(client_modules):
    """maintenance: an effect check a review panel starts (job.create kind feasibility) or a rota check (validation) is not
    "Saving…": only the person's own change (an Assign) drives the save state."""
    got = run(client_modules, "(n)=>'slow'",
              "const own=[];const at5=()=>new Promise(r=>setTimeout(()=>{own.push(m.ownSavingNow());r();},5000));"
              "const check=m.command('job.create',{workspace_id:'ws-1',kind:'feasibility',rule_changes:[{policy_id:'p-1',expected_revision:2}]},undefined,3);"
              "await at5();await check;"
              "const rota=m.command('job.create',{workspace_id:'ws-1',kind:'validation',automatic:true},undefined,3);await at5();await rota;"
              "const mine=assign(m);await at5();await mine;"
              # An auto-schedule run and a job's release are not saves; applying the run's proposal is.
              "const run=m.command('job.create',{workspace_id:'ws-1',kind:'generation'},undefined,3);await at5();await run;"
              "const release=m.command('job.release',{},'job-1');await at5();await release;"
              "const apply=m.command('generation.apply',{reason:'Apply'},'job-1',3);await at5();await apply;"
              "console.log(JSON.stringify({own,saved:events.filter(e=>e.t==='rota-saved').length,"
              "auto:[m.automatic('job.create',{kind:'feasibility'}),m.automatic('job.create',{kind:'validation'}),m.automatic('shift.update',{}),"
              "m.automatic('job.create',{kind:'generation'}),m.automatic('job.cancel',{}),m.automatic('job.attach',{}),m.automatic('generation.apply',{}),m.automatic('workspace.baseline.refresh.preview',{})]}));")
    assert got['own'] == [False, False, True, False, False, True]  # "Saving…" only for the Assign and the Apply
    assert got['auto'] == [True, True, False, True, True, True, False, True] and got['saved'] == 6


@pytest.mark.parametrize('late_ms', [0, 60])
def test_automatic_background_commands_do_not_drop_pending_undo(client_modules, late_ms):
    """An automatic validation/read-only command finishing after a reversible draft edit must not wipe its unclaimed Undo.
    `late_ms`: the Submit that ends the Undo is answered late, as by a busy machine; no timer overtakes it."""
    got = run(client_modules, f"(n)=>n===5?new Promise(r=>realSetTimeout(r,{late_ms},'ok')):'ok'",
              "const unclaimed=[];window.addEventListener('undo-unclaimed',e=>unclaimed.push(e.detail));"
              "await assign(m);"
              "await m.command('job.create',{workspace_id:'ws-1',kind:'validation',automatic:true},undefined,2);"
              "await m.command('workspace.baseline.refresh.preview',{workspace_id:'ws-1'},undefined,2);"
              "await new Promise(r=>setTimeout(r,10));"
              "const firstUnclaimed=[...unclaimed],kept=m.takeUndo();"
              "await assign(m);"
              "await m.command('workspace.submit',{},'ws-1',3);"
              "await new Promise(r=>setTimeout(r,10));"
              "console.log(JSON.stringify({firstUnclaimed,unclaimed,kept:kept?.said||null,afterSubmit:!!m.takeUndo()}));")
    assert got == {'firstUnclaimed': ['Session saved'], 'unclaimed': ['Session saved'], 'kept': 'Session saved', 'afterSubmit': False}


def test_a_replay_refused_stale_after_the_first_try_committed_is_saved_from_its_receipt(client_modules):
    """D-139: the first try committed late (no answer by the timeout); its replay was refused STALE_REVISION (the rota had
    moved on, by that very commit or an Undo after it). The receipt is read and says committed: saved (Undone, Session
    added), never "Not saved · Another session changed this record"."""
    got = run(client_modules, "(n)=>n===1?'hang':'stale'",
              "const r=await assign(m);console.log(JSON.stringify({r,keys,receipts,writes:committed.size,events,checking:m.confirmingNow(),"
              "stored:[legacy,neutral].map(k=>sessionStorage.getItem(k))}));")
    assert got['r'] == {'ok': {'workspace': {'id': 'ws-1', 'revision': 2, 'content_revision': 1}}}
    assert len(got['keys']) == 2 and len(set(got['keys'])) == 1 and got['receipts'] == got['keys'][:1] and got['writes'] == 1
    assert got['events'] == [{'t': 'rota-save-checking'}, {'t': 'rota-saved', 'replayed': True}]
    assert got['checking'] is False and got['stored'] == [None, None]


def test_a_replay_refused_with_no_receipt_is_not_saved_once_and_never_blocks_the_next_save(client_modules):
    """D-139: nothing committed (no receipt): the refusal is said once and its key released; it is never sent again, and
    a save on another rota goes through at once with its own key."""
    got = run(client_modules, "(n)=>n===1?'html502':n===2?'stale':'ok'",
              "const r=await assign(m);"
              "const other=await m.command('shift.create',{workspace_id:'ws-2'},'ws-2',1).then(x=>({ok:!!x}),e=>({code:e.code}));"
              "console.log(JSON.stringify({r:r.code,other,keys,receipts,events,stored:[legacy,neutral].map(k=>sessionStorage.getItem(k))}));")
    assert got['r'] == 'STALE_REVISION' and got['other'] == {'ok': True}
    assert len(got['keys']) == 3 and got['keys'][0] == got['keys'][1] != got['keys'][2]  # sent, replayed once, then the other save
    assert got['receipts'] == got['keys'][:1]
    assert [e['t'] for e in got['events']] == ['rota-save-checking', 'rota-save-failed', 'rota-saved']
    assert got['events'][1]['code'] == 'STALE_REVISION' and got['stored'] == [None, None]


def test_a_first_try_refused_stale_reads_no_receipt(client_modules):
    """Only a replay can have been overtaken by its own commit: a first try's refusal is the answer, nothing is read."""
    got = run(client_modules, "(n)=>'stale'", "const r=await assign(m);console.log(JSON.stringify({r:r.code,keys,receipts}));")
    assert got['r'] == 'STALE_REVISION' and len(got['keys']) == 1 and got['receipts'] == []


@pytest.mark.parametrize('refresh', ['reloaded', 'unavailable', 'left'])
def test_confirmed_redo_keeps_its_receipt_when_the_page_cannot_apply_it(client_modules, refresh):
    got = run(client_modules, "()=>'ok'", f"const refresh={json.dumps(refresh)};" + """
        const stages=[];
        window.addEventListener('undo-refresh-failed', e=>stages.push(e.detail.message));
        m.undoInPlace(async done=>{
            stages.push(['patch', done[0].result.workspace.revision]);
            if(refresh==='left')m.leavePage();
            throw new Error('Patch failed');
        });
        m.onUndone(async done=>{
            stages.push(['reload', done[0].result.workspace.revision]);
            if(refresh==='unavailable')throw new Error('Refresh failed');
        });
        const done=await m.redoDraft({id:'ws-1',revision:1});
        console.log(JSON.stringify({done, stages, sends:keys.length, events}));
    """)
    assert got['done'] == [{'kind': 'workspace.redo', 'result': {
        'workspace': {'id': 'ws-1', 'revision': 2, 'content_revision': 1},
    }}]
    assert got['sends'] == 1
    assert got['events'] == [{'t': 'rota-saved', 'replayed': False}]
    expected = [['patch', 2]]
    if refresh != 'left':
        expected.append(['reload', 2])
    if refresh == 'unavailable':
        expected.append('Refresh failed')
    assert got['stages'] == expected


def test_a_reload_sends_nothing_by_itself(client_modules):
    """D-139: the tab keeps only a body digest → key map (sessionStorage), never a command: loading the page with keys kept
    from an unconfirmed save (an older build's or another rota's) sends nothing; only the same command, pressed again,
    reuses its key."""
    got = run(client_modules, "(n)=>'ok'",
              "sessionStorage.setItem(legacy,JSON.stringify([['0'.repeat(64),'kept-key-from-an-older-build']]));"
              "const reloaded=await import(url+'?reload');const sentOnLoad=keys.length;"
              "const r=await assign(reloaded);console.log(JSON.stringify({r:!!r.ok,sentOnLoad,keys,receipts}));")
    assert got['sentOnLoad'] == 0 and got['r'] and len(got['keys']) == 1 and got['keys'][0] != 'kept-key-from-an-older-build' and got['receipts'] == []


# The previous bundle's pending store exactly (api.ts before the prefix transition): the previous name only.
PREVIOUS_BUNDLE = """const previous={read:()=>new Map(JSON.parse(sessionStorage.getItem(legacy)||'[]')),
  write:map=>{if(map.size)sessionStorage.setItem(legacy,JSON.stringify([...map].slice(-50)));else sessionStorage.removeItem(legacy);}};
const bodyId=async()=>[...new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(
  JSON.stringify({kind:'shift.update',payload:{assignments:['person-a']},target_id:'shift-1',expected_revision:3}))))]
  .map(b=>b.toString(16).padStart(2,'0')).join('');
const neutralMatches=()=>{const copy=JSON.parse(sessionStorage.getItem(neutral)??'null'),old=sessionStorage.getItem(legacy);
  return copy?copy.value===old&&copy.legacy===old:old===null;};
"""


@pytest.mark.parametrize('previous', ['completed', 'still pending', 'another pending'])
def test_a_rollback_and_return_never_replays_a_completed_command_or_duplicates_an_uncertain_one(client_modules, previous):
    """This bundle leaves a command unconfirmed; the tab reloads onto the previous bundle, which either completes and
    releases it, retries it without an answer, or adds another command of its own; then back onto this bundle, the same
    command is pressed again. A completed command is a new write (never its old receipt replayed); an uncertain one keeps
    its key (never a second write)."""
    got = run(client_modules, "(n)=>'html502'", PREVIOUS_BUNDLE + '''
        const first=await assign(m),k1=keys.at(-1),id=await bodyId();
        const keptBoth=previous.read().get(id)===k1&&neutralMatches();
        const map=previous.read();
        if(__PREVIOUS__==='completed'){committed.set(k1,{workspace:{id:'ws-1',revision:4,content_revision:1}});map.delete(id);}
        if(__PREVIOUS__==='another pending')map.set('f'.repeat(64),'other-key');
        previous.write(map);
        answer=()=>'ok';const before=keys.length,writes=committed.size;
        const r=await assign(await import(url+'?returned'));const sent=keys.slice(before);
        console.log(JSON.stringify({first:first.code,keptBoth,sameKey:sent.length>0&&sent.every(k=>k===k1),
          newWrite:committed.size===writes+1,ok:!!r.ok,left:[...previous.read()],neutralMatches:neutralMatches()}));
    '''.replace('__PREVIOUS__', json.dumps(previous)))
    assert got == {'first': 'SAVE_UNCONFIRMED', 'keptBoth': True, 'sameKey': previous != 'completed', 'newWrite': True,
                   'ok': True, 'left': [['f' * 64, 'other-key']] if previous == 'another pending' else [],
                   'neutralMatches': True}


@pytest.mark.parametrize('written_by,expected', [
    ('previous bundle', 'legacy-key'),  # before the deploy: the previous name only
    ('this bundle', 'neutral-key'),  # both names, the neutral copy recording the previous-name value
    ('later bundle', 'later-key'),  # the neutral name only, the previous name recorded unchanged (none)
])
def test_pending_keys_are_read_under_either_name(client_modules, written_by, expected):
    got = run(client_modules, "(n)=>'ok'", PREVIOUS_BUNDLE + '''
        const id=await bodyId(),rows=key=>JSON.stringify([[id,key]]),by=__BY__;
        if(by==='previous bundle')sessionStorage.setItem(legacy,rows('legacy-key'));
        if(by==='this bundle'){sessionStorage.setItem(legacy,rows('neutral-key'));
          sessionStorage.setItem(neutral,JSON.stringify({value:rows('neutral-key'),legacy:rows('neutral-key')}));}
        if(by==='later bundle')sessionStorage.setItem(neutral,JSON.stringify({value:rows('later-key'),legacy:null}));
        await assign(await import(url+'?reloaded'));
        console.log(JSON.stringify({keys,left:[legacy,neutral].map(k=>sessionStorage.getItem(k))}));
    '''.replace('__BY__', json.dumps(written_by)))
    assert got == {'keys': [expected], 'left': [None, None]}


def test_without_a_previous_prefix_pending_keys_are_kept_under_the_neutral_name_only(client_modules):
    """A deployment that names no previous prefix keeps the same one key across a reload, under the neutral name alone."""
    got = run(client_modules, "(n)=>'html502'", '''
        const first=await assign(m);const names=[...store.keys()];
        answer=()=>'ok';const r=await assign(await import(url+'?reloaded'));
        console.log(JSON.stringify({first:first.code,names,keys:[...new Set(keys)].length,ok:!!r.ok,left:[...store.keys()]}));
    ''', prefix=None)
    assert got == {'first': 'SAVE_UNCONFIRMED', 'names': ['rota.pending-commands'], 'keys': 1, 'ok': True, 'left': []}


def test_sign_out_clears_pending_keys_under_both_names(client_modules):
    got = run(client_modules, "(n)=>'html502'", '''
        await assign(m);const held=[legacy,neutral].map(k=>sessionStorage.getItem(k)!==null);m.clearSessionState();
        console.log(JSON.stringify({held,left:[legacy,neutral].map(k=>sessionStorage.getItem(k))}));
    ''')
    assert got == {'held': [True, True], 'left': [None, None]}


def test_an_unconfirmed_command_is_confirmed_only_by_its_own_receipt(client_modules):
    """Issue 3851: after an unknown outcome, the caller asks whether THIS command committed (its kept key's receipt), never
    whether something else on the same record did. Editor A's first try commits and its reply is lost; editor B's
    command on the same record never commits, while another key's receipt for that record exists."""
    got = run(client_modules, "(n)=>n===1?'hang':'html502'", """
const a=await m.command('shift.update',{assignments:['person-a']},'shift-1',3).catch(e=>e);
const mine=await m.committedCommand(a);
committed.set('another-editor',{reconciliation:{status:'applied'}});
answer=()=>'html502';
const b=await m.command('shift.update',{assignments:['person-b']},'shift-1',3).catch(e=>e);
const theirs=await m.committedCommand(b);
const unrelated=await m.committedCommand(new Error('not a command'));
console.log(JSON.stringify({a:a.code,mine,b:b.code,theirs,unrelated:unrelated===undefined,receipts,
  sends:[...new Set(keys)]}));""")
    assert got['a'] == got['b'] == 'SAVE_UNCONFIRMED'
    assert got['mine'] == {'status': 'committed', 'result': {'workspace': {'id': 'ws-1', 'revision': 2, 'content_revision': 1}}}
    assert got['theirs'] is None and got['unrelated'] is True
    assert got['receipts'] == got['sends'] and len(got['sends']) == 2
def test_whole_undo_batch_is_checked_before_any_patch_and_redo_keeps_its_receipt(client_modules):
    got = run(client_modules, """(n,key)=>{
      committed.set(key,{workspace:{id:'ws-1',revision:2,content_revision:1,undo_change_id:'redo'},
        workspace_reread_required:true,shifts:[],removed_shift_ids:[],delta:null});
      return 'ok';
    }""", """
    const stages=[];
    m.undoInPlace(done=>{stages.push(['patch',done.length]);return true;});
    m.onUndone(async done=>{stages.push(['read',done.length]);});
    const entry={kind:'workspace.undo',result:{workspace:{id:'ws-1',revision:1},
      shifts:[],removed_shift_ids:[],issues:{added:[],removed:[]}}};
    const marked={kind:'workspace.redo',result:{...entry.result,workspace_reread_required:true}};
    await m.applyUndone([entry,marked]);
    await m.applyUndone([marked,entry]);
    await m.applyUndone([entry]);
    const done=await m.redoDraft({id:'ws-1',revision:1});
    const undo=m.takeUndo();
    console.log(JSON.stringify({stages,events,sends:keys.length,saving:m.savingNow(),
      revision:done[0].result.workspace.revision,undo:!!undo}));
    """)
    assert got == {'stages': [['read', 2], ['read', 2], ['patch', 1], ['read', 1]],
                   'events': [{'t': 'rota-saved', 'replayed': False}], 'sends': 1,
                   'saving': False, 'revision': 2, 'undo': True}


def test_workbook_retry_keeps_only_the_digest_and_replays_the_exact_selection(client_modules):
    got = run(client_modules, "(n)=>n===1?'html200':n===2?'drop':'ok'", r"""
const sent=[],send=globalThis.fetch;
globalThis.fetch=async(path,options)=>{
  const fields=options.body;
  sent.push({csrf:options.headers.get('X-CSRF-Token'),fields:[...fields.keys()],
    file:await fields.get('file').text(),selection:JSON.parse(fields.get('selection')),stored:[...store.values()]});
  return send(path,options);
};
const file=new File(['Synthetic data'], 'example.xlsx');
await m.stageWorkbook(file,{fingerprint:'review',rows:[{row:7,decision:'leave'}]},()=>true);
console.log(JSON.stringify({keys,sent,writes:committed.size,events}));
""")
    assert len(got['keys']) == 3 and len(set(got['keys'])) == 1 and got['writes'] == 1
    assert got['events'] == [{'t': 'rota-save-checking'}, {'t': 'rota-saved', 'replayed': True}]
    for attempt in got['sent']:
        assert attempt['fields'] == ['file', 'selection'] and attempt['file'] == 'Synthetic data'
        assert attempt['csrf'] == 'fictional'
        assert attempt['selection'] == {'fingerprint': 'review', 'rows': [{'row': 7, 'decision': 'leave'}]}
        assert attempt['stored'] and not any(
            word in str(attempt['stored']) for word in ('Synthetic data', 'example.xlsx', 'review', 'leave')
        )


def test_draft_excel_uses_the_file_source_and_checks_currency_before_dispatch(
    client_modules,
):
    got = run(client_modules, "(n)=>n===1?'drop':'ok'", r"""
const pending=[],saved=[];
window.addEventListener('rota-save-pending',e=>pending.push(e.detail.rotas));
window.addEventListener('rota-saved',e=>saved.push(e.detail.rotas));
const payload={draft_grid:{source:{kind:'draft',id:'ws-1',revision:2}}};
const apply=current=>m.command('bulk.apply',payload,undefined,undefined,'review',current);
const closed=await apply(()=>false).then(()=>'sent',e=>e.code);
await apply(()=>true);
console.log(JSON.stringify({closed,pending,saved,keys,writes:committed.size}));
""")
    assert got['closed'] == 'PAGE_LEFT'
    assert got['pending'] == [['ws-1'], ['ws-1']] and got['saved'] == [['ws-1']]
    assert len(got['keys']) == 2 and len(set(got['keys'])) == got['writes'] == 1
