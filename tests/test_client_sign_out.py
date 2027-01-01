"""maintenance, truthful sign-out (the real compiled api.ts in Node, no DOM): logout() forgets everything kept for the account
before the server answers, sends one request however often it is asked, says ended only on a 2xx or a 401 (the session
already gone), and says not ended on a refusal or after SIGN_OUT_TIMEOUT_MS without an answer. app.ts signOut is the one
path every Sign out control takes, and it forgets the page and the device's keys before it waits."""
import json
import re
import subprocess
from pathlib import Path

import pytest

from tests.test_client_app_fragments import cut

APP = Path(__file__).resolve().parents[1] / 'apps/web/src/app.ts'

# A fake clock (the timeout fires on demand), a cached read to forget and a logout the test answers when it chooses.
SETUP = ("globalThis.document={cookie:''};globalThis.window=globalThis;const timers=[];const realSet=setTimeout;"
         "Object.defineProperty(globalThis,'navigator',{value:{},configurable:true});"
         "globalThis.setTimeout=(f,ms)=>{if(ms===m.SIGN_OUT_TIMEOUT_MS){timers.push(f);return 0;}return realSet(f,ms);};"
         "const sent=[];let answer=null;"
         "globalThis.fetch=(p,o)=>{const h=new Headers(o.headers),tag=h.get('If-None-Match');sent.push({p,method:o.method||'GET',tag,csrf:h.get('X-CSRF-Token')});"
         "if(p!=='/auth/logout')return Promise.resolve(new Response(JSON.stringify({x:1}),{status:200,headers:{ETag:'\"v1\"'}}));"
         "return new Promise((ok,fail)=>{answer=ok;o.signal?.addEventListener('abort',()=>fail(new DOMException('aborted','AbortError')));});};")


def run(client_modules, body):
    script = (f"const m=await import({json.dumps((client_modules / 'api.js').as_uri())});{SETUP}"
              f"const out=await (async()=>{{{body}}})();console.log(JSON.stringify(out));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_everything_kept_is_forgotten_before_the_server_answers(client_modules):
    got = run(client_modules, "let forgot=0;m.onSessionReset(()=>forgot++);await m.get('/api/catalogues');const key=m.sessionKey();"
                              "const p=m.logout();const at={forgot,changed:m.sessionKey()!==key,signingOut:m.signingOutNow()};"
                              "await m.get('/api/catalogues');answer(new Response('{}',{status:200}));await p;"
                              "return {at,reread:sent[2].tag};")
    assert got['at'] == {'forgot': 1, 'changed': True, 'signingOut': True}
    assert got['reread'] is None  # the kept reply (its ETag) went with the session: the next read is in full


def test_one_request_however_often_it_is_asked(client_modules):
    got = run(client_modules, "const a=m.logout(),b=m.logout();answer(new Response('{}',{status:200}));"
                              "const [x,y]=await Promise.all([a,b]);return {same:a===b,x,y,posts:sent.filter(s=>s.p==='/auth/logout').length};")
    assert got == {'same': True, 'x': {'ended': True}, 'y': {'ended': True}, 'posts': 1}


def test_throwing_save_settled_listener_does_not_stop_sign_out(client_modules):
    """Session cleanup and the logout request survive a broken page listener."""
    got = run(client_modules, """
      globalThis.window=Object.assign(new EventTarget(),{clearTimeout, setTimeout});
      let commandAnswer,logoutPosts=0;
      globalThis.fetch=(path,options)=>path==='/auth/logout'
        ?(logoutPosts++,Promise.resolve(new Response('{}',{status:200})))
        :new Promise((resolve,reject)=>{commandAnswer=resolve;options.signal?.addEventListener('abort',()=>reject(new DOMException('aborted','AbortError')));});
      const dispatch=window.dispatchEvent.bind(window);
      window.dispatchEvent=event=>{if(event.type==='rota-save-settled')throw new Error('listener failed');return dispatch(event);};
      const pending=m.command('shift.update',{workspace_id:'rota-1'},'rota-1').catch(error=>error.code);
      await new Promise(resolve=>setTimeout(resolve,0));
      const result=await m.logout();
      commandAnswer?.(new Response('{}',{status:200}));
      return {result,logoutPosts,command:await pending,signingOut:m.signingOutNow()};
    """)
    assert got == {'result': {'ended': True}, 'logoutPosts': 1, 'command': 'SESSION_CHANGED', 'signingOut': False}


def test_ended_only_when_the_server_says_so(client_modules):
    got = run(client_modules, """const results=[];
      for(const [status,body] of [[200,'{"end_session_url":"https://idp.example/end"}'],[401,'{"error":{"code":"NOT_SIGNED_IN","message":"x"}}'],
                                   [500,'{"error":{"code":"INTERNAL_ERROR","message":"x"}}']]){
        const p=m.logout();answer(new Response(body||null,{status}));results.push(await p);}
      return results;""")
    assert got == [{'ended': True, 'endSession': 'https://idp.example/end'}, {'ended': True},
                   {'ended': False}]


def test_no_answer_in_time_is_not_a_sign_out_and_a_retry_sends_again(client_modules):
    got = run(client_modules, "const p=m.logout();timers.shift()();const first=await p;const after=m.signingOutNow();"
                              "const q=m.logout();answer(new Response('{}',{status:200}));"
                              "return {first,after,second:await q,posts:sent.filter(s=>s.p==='/auth/logout').length,limit:m.SIGN_OUT_TIMEOUT_MS};")
    assert got == {'first': {'ended': False}, 'after': False, 'second': {'ended': True}, 'posts': 2, 'limit': 20000}


def test_every_sign_out_control_takes_the_one_path_and_it_forgets_first():
    src = APP.read_text(encoding='utf-8')
    assert src.count('logout()') == 1, 'app.ts calls logout() only from signOut'
    body = re.search(r"async function signOut\(tellTabs=true,why=''\)\{(.*?)\n\}\n", src, re.S).group(1)
    wait = body.index('logout()')
    for forget in ('forgetSession()', 'signedOut()', 'clearOfflineDuties()', 'clearPrefs()', 'forgetPhoneContinue()', 'clearTableViews()',
                   'forgetRecent()', 'forgetPanelWidths()', 'forgetDeviceMemory()', 'writeAddress(', 'root.replaceChildren('):
        assert -1 < body.index(forget) < wait, f'{forget} runs before the server is asked'
    assert body.index('if(answer.ended){await showLogin(why)') > wait  # sign-in only after the server's word
    for control in re.findall(r"'Sign out'[^\n]{0,120}", src):
        assert 'signOut()' in control, control
    # Every channel name in use (storage_names.ts), so tabs on the previous bundle sign out with this one and this one with them.
    assert "SESSION_CHANNELS.map(name=>new BroadcastChannel(name))" in src
    assert "for(const channel of sessionChannels)channel.postMessage('signing-out')" in body
    # Each marker on its own, before the server is asked: a tab restored from the page cache, on either bundle, can tell.
    neutral = body.index('try{localStorage.setItem(SIGNED_OUT_AT,ownSignOutAt);}catch{')
    previous = body.index('if(LEGACY_SIGNED_OUT_AT)try{localStorage.setItem(LEGACY_SIGNED_OUT_AT,ownSignOutAt);}catch{')
    assert neutral < previous < wait
    restore = src[src.index("window.addEventListener('pageshow'"):][:900]
    assert 'if(!me){location.reload();return;}' in restore and 'signedOutSince()' in restore and 'askRestored(who,toSignIn)' in restore
    assert "window.addEventListener('pagehide',e=>{if(!e.persisted||!me)return;leftAt=document.activeElement as HTMLElement|null;document.documentElement.toggleAttribute('data-returning',true);});" in src


@pytest.mark.parametrize(('answers', 'asked', 'ends'), [
    (['me'], 1, 0), (['refused'], 1, 1), (['another'], 1, 1), (['busy', 'no connection', 'silence', 'another page', 'me'], 5, 0),
    (['busy', 'refused'], 2, 1), (['busy', 'hidden', 'refused'], 2, 1), (['busy', 'covered'], 1, 0), (['busy', 'left'], 1, 0)],
    ids=['holds', 'ended', 'another account', 'an answer at last', 'ended at last', 'not while hidden', 'the sign-in asks', 'signed out here'])
def test_a_page_restored_by_back_is_asked_about_until_there_is_an_answer(client_modules, answers, asked, ends):
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    ask = cut(app, r'\n(const showReturned = .*?\n\};)\n') + '\n' + cut(app, r'\n(async function askRestored\(.*?\n\})\n')
    script = f"const answers={json.dumps(answers)};" + r"""
      let me={identity_id:'me'},restores=0,leftAt=null,cover=false,asked=0,ends=0;const waits=[];
      const seen=[],page={hidden:true,removeAttribute(){this.hidden=false;}};  // hidden since it was left
      globalThis.document={hidden:false,documentElement:page};
      globalThis.window={clearTimeout,setTimeout:(run,ms)=>{if(ms===5_000)waits.push(ms);return setTimeout(()=>{if(ms===5_000)meanwhile();run();},ms/100);}};
      const resuming=()=>cover,signedOutSince=()=>false,clientHeaders=h=>h;
      // What happens between two questions is taken from the list too.
      const meanwhile=()=>{document.hidden=answers[0]==='hidden';if(document.hidden)answers.shift();
        if(answers[0]==='covered')cover=true;if(answers[0]==='left')me=null;};
      globalThis.fetch=async(path,options)=>{asked++;seen.push(!page.hidden);const answer=answers.shift();
        if(answer==='no connection')throw new TypeError('no answer');
        if(answer==='silence')return new Promise((_,no)=>options.signal.addEventListener('abort',()=>no(new DOMException('late','AbortError'))));
        if(answer==='another page')return new Response('<html>');
        return new Response(JSON.stringify({identity_id:answer}),{status:{busy:503,refused:401}[answer]??200});};
    """ + ask + "\nawait askRestored('me',()=>{ends++;seen.push(!page.hidden);});seen.push(!page.hidden);console.log(JSON.stringify({asked,ends,seen,left:answers.filter(a=>!['covered','left'].includes(a)).length}));"
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {
        'asked': asked, 'ends': ends, 'left': 0,
        # Hidden at the first question and until the sign-in stands; there at every later one, and in the end.
        'seen': [False] + [True] * (asked - 1) + [asked > 1] * ends + [True]}


STALE = "document.cookie='rota_csrf=stale';const csrf=()=>sent.filter(s=>s.p==='/auth/logout').map(s=>s.csrf);"
CSRF = "new Response(JSON.stringify({error:{code:'CSRF_FAILED',message:'x'}}),{status:403})"


def test_sign_out_waits_for_renewal_and_uses_the_current_csrf_token(client_modules):
    got = run(client_modules, STALE + """
      let release;
      Object.defineProperty(globalThis,'navigator',{value:{locks:{request:(name,options,run)=>new Promise(ok=>{
        release=()=>ok(run());})}}});
      const p=m.logout(),before=csrf();
      document.cookie='rota_csrf=fresh';release();
      answer(new Response('{}',{status:200}));
      return {before,r:await p,csrf:csrf()};
    """)
    assert got == {'before': [], 'r': {'ended': True}, 'csrf': ['fresh']}


def test_a_stale_csrf_token_is_renewed_and_the_sign_out_sent_again(client_modules):
    """The next sign-out is a fresh click after renewal. The refused sign-out sends just once."""
    got = run(client_modules, STALE + f"const p=m.logout();answer({CSRF});const first=await p,after=csrf();"
                              "document.cookie='rota_csrf=fresh';"
                              "const q=m.logout();answer(new Response('{}',{status:200}));"
                              "return {first,after,second:await q,csrf:csrf(),renewals:sent.filter(s=>s.p==='/auth/refresh').length};")
    assert got == {'first': {'ended': False}, 'after': ['stale'], 'second': {'ended': True},
                   'csrf': ['stale', 'fresh'], 'renewals': 0}


def test_a_failed_renewal_says_not_signed_out_and_try_again_renews_first(client_modules):
    got = run(client_modules, STALE + """
      let locks=0,release;
      Object.defineProperty(globalThis,'navigator',{value:{locks:{request:(name,options,run)=>{
        if(++locks===1)return Promise.reject(new DOMException('aborted','AbortError'));
        return new Promise(ok=>{release=()=>ok(run());});
      }}}});
      const first=await m.logout(),retry=m.logout(),before=csrf();
      document.cookie='rota_csrf=fresh';release();
      answer(new Response('{}',{status:200}));
      return {first,before,second:await retry,csrf:csrf(),locks};
    """)
    assert got == {'first': {'ended': False}, 'before': [], 'second': {'ended': True},
                   'csrf': ['fresh'], 'locks': 2}


def test_the_time_limit_covers_a_renewal_that_never_answers(client_modules):
    got = run(client_modules, STALE + """
      Object.defineProperty(globalThis,'navigator',{value:{locks:{request:()=>new Promise(()=>{})}}});
      const p=m.logout();timers.shift()();
      return {r:await p,signingOut:m.signingOutNow(),csrf:csrf()};
    """)
    assert got == {'r': {'ended': False}, 'signingOut': False, 'csrf': []}


def test_sign_out_stops_background_job_polling_and_aborts_in_flight_job_reads(client_modules):
    """S-40: signing out clears awaitJob's poll timer and aborts in-flight status reads cleanly with no SESSION_CHANGED error."""
    got = run(client_modules, """
      const tick = () => new Promise(r => realSet(r, 0));
      const jobTimers = new Map();
      let nextId = 1, aborted = 0, jobCalls = 0, jobAnswer = null;
      const prevSet = globalThis.setTimeout, prevClear = globalThis.clearTimeout;
      globalThis.setTimeout = (f, ms) => {
        if (ms === 5000) { const id = nextId++; jobTimers.set(id, f); return id; }
        return prevSet(f, ms);
      };
      globalThis.clearTimeout = (id) => {
        if (jobTimers.has(id)) { jobTimers.delete(id); return; }
        return prevClear(id);
      };
      const prevFetch = globalThis.fetch;
      globalThis.fetch = (p, o) => {
        if (p.startsWith('/api/jobs/')) {
          jobCalls++;
          return new Promise((ok, fail) => {
            jobAnswer = ok;
            o.signal?.addEventListener('abort', () => { aborted++; fail(new DOMException('aborted', 'AbortError')); });
          });
        }
        return prevFetch(p, o);
      };
      // Case 1: sign out while awaitJob is waiting on its poll timer.
      const wait1 = m.awaitJob({id: 'job-timer', status: 'running'}, {every: 5000});
      await tick();
      const pendingBeforeSignOut = jobTimers.size;
      const out1 = m.logout();
      const res1 = await wait1;
      answer(new Response('{}', {status: 200}));
      await out1;
      const pendingAfterSignOut = jobTimers.size;
      const watchedAfter1 = m.watchedJobs();
      // Case 2: sign out while awaitJob's /api/jobs/.../status fetch is in flight.
      const wait2 = m.awaitJob({id: 'job-inflight', status: 'running'}, {every: 5000});
      await tick();
      const fn = [...jobTimers.values()][0];
      jobTimers.clear();
      fn();
      await tick();
      const callsBeforeAbort = jobCalls;
      const out2 = m.logout();
      const res2 = await wait2;
      answer(new Response('{}', {status: 200}));
      await out2;
      return {pendingBeforeSignOut, pendingAfterSignOut, res1, watchedAfter1, callsBeforeAbort, aborted, res2, watchedAfter2: m.watchedJobs()};
    """)
    assert got == {
        'pendingBeforeSignOut': 1,
        'pendingAfterSignOut': 0,
        'res1': None,
        'watchedAfter1': [],
        'callsBeforeAbort': 1,
        'aborted': 1,
        'res2': None,
        'watchedAfter2': [],
    }


def test_sign_out_tears_down_background_job_checks_in_app():
    """S-40: forgetSession clears every background check and panel poll timer, and background loads ignore SESSION_CHANGED."""
    src = APP.read_text(encoding='utf-8')
    forget = re.search(r'function forgetSession\(\)\{(.*?)\n\}\n', src, re.S).group(1)
    for token in ('stopPanelPoll', 'checkDueTimer', 'checkSettleTimer', 'recheckTimer', 'burstTimer', 'streamTimer', "saveError=''", 'saveUnconfirmed=false'):
        assert token in forget, f'{token} must be cleared in forgetSession()'
    # The background panel load (and the open reload it may replay) ignores SESSION_CHANGED.
    panel_load = re.search(r'void panelLoad\.then\(r=>\{reloadScheduling=r;(.*)\},e=>\{if\(!sessionChanged\(e\)\)reportError\(e\);\}\);\n', src)
    assert panel_load, 'the background panel load must ignore SESSION_CHANGED'
    assert 'void r(true)' not in panel_load.group(1) or 'catch(e=>{if(!sessionChanged(e))reportError(e);})' in panel_load.group(1)
    assert 'inboxPulse(pulse.unread,pulse.push_enabled===true).catch(e=>{if(!sessionChanged(e))reportError(e);})' in src


@pytest.mark.parametrize('moved', [True, False], ids=['moved', 'refused'])
def test_a_refused_read_ends_no_session_while_support_access_is_opened_or_left(client_modules, moved):
    """The read of the session that the move ended is refused, which says nothing about the new one. A refused move does:
    the support session is over, and its page must go."""
    got = run(client_modules, "const expired=[];window.addEventListener=()=>{};window.dispatchEvent=e=>{if(e.type==='session-expired')expired.push(e.detail.code);return true;};"
              "const no=code=>new Response(JSON.stringify({error:{code,message:'Ended'}}),{status:401});"
              f"globalThis.fetch=async p=>p!=='/api/support-access/leave'?no('SESSION_EXPIRED'):{json.dumps(moved)}?new Response('{{}}',{{status:200}}):no('SUPPORT_ENDED');"
              "let during,failed='';try{await m.moveSession(async()=>{await m.get('/api/home').catch(()=>{});during=expired.length;"
              "await m.request('/api/support-access/leave',{method:'POST'});});}catch(e){failed=e.code;}"
              "const after=[...expired];await m.get('/api/calendar').catch(()=>{});"
              "return {during,failed,after,later:expired.length};")
    assert got == ({'during': 0, 'failed': '', 'after': [], 'later': 0} if moved
                   else {'during': 0, 'failed': 'SUPPORT_ENDED', 'after': ['SUPPORT_ENDED'], 'later': 2})


MOVE = ("const expired=[];window.addEventListener=()=>{};window.dispatchEvent=e=>{if(e.type==='session-expired')expired.push(e.detail.code);return true;};"
        "let reply;const asked=[];globalThis.fetch=(p,o)=>{asked.push(p);if(p==='/auth/logout')return Promise.resolve(new Response('{}',{status:200}));"
        "if(p!=='/api/support-access/leave')return Promise.resolve(new Response(JSON.stringify({error:{code:'SESSION_EXPIRED',message:'Ended'}}),{status:401}));"
        "return new Promise((ok,fail)=>{reply=ok;o.signal.addEventListener('abort',()=>fail(new DOMException('aborted','AbortError')));});};"
        "const read=()=>m.get('/api/home').catch(()=>{});"
        "const move=m.moveSession(signal=>m.request('/api/support-access/leave',{method:'POST',signal})).then(()=>'moved',e=>e.code);")


def test_a_sign_out_ends_a_support_move_without_an_answer(client_modules):
    got = run(client_modules, MOVE + "const before=[m.signingOutNow(),m.sessionMoving()];const out=await m.logout();"
              "return {before,out,move:await move,after:[m.signingOutNow(),m.sessionMoving()],asked,expired};")
    assert got == {'before': [True, True], 'out': {'ended': True}, 'move': 'SESSION_CHANGED', 'after': [False, False],
                   'asked': ['/api/support-access/leave', '/auth/logout'], 'expired': []}


def test_a_read_or_download_refused_during_a_support_move_covers_the_page_and_ends_no_session(client_modules):
    got = run(client_modules, MOVE + "document.createElement=()=>({setAttribute(){},classList:{contains:()=>true,add(){},remove(){}}});"  # the download's progress line
              "let covered=0;const heard=window.dispatchEvent;window.dispatchEvent=e=>{if(e.type==='session-refused-moving')covered++;return heard(e);};"
              "await read();const first=covered;await m.downloadBlob('/api/exports/x').catch(()=>{});const second=covered;"
              "reply(new Response('{}',{status:200}));return {first,second,expired,move:await move};")
    assert got == {'first': 1, 'second': 2, 'expired': [], 'move': 'moved'}


def test_refusals_count_again_once_a_support_move_had_its_time_and_a_late_answer_still_moves(client_modules):
    got = run(client_modules, MOVE + "await read();const during=expired.length;timers.shift()();await read();const late=expired.length;"
              "reply(new Response('{}',{status:200}));return {during,late,move:await move,quiet:m.signingOutNow()};")
    assert got == {'during': 0, 'late': 1, 'move': 'moved', 'quiet': True}
