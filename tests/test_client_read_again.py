"""A page whose read keeps getting no answer is read again after a growing pause (#4473), one timer for the page on screen.
The compiled read_again.js on a clock moved by hand."""
import pytest

from .test_client_app_fragments import cut, node, read_again, AGAIN

CLOCK = r"""
let now=0,timers=[],id=0;Date.now=()=>now;
globalThis.window={setTimeout:(f,ms)=>{timers.push({id:++id,at:now+ms,f});return id;},clearTimeout:x=>{timers=timers.filter(t=>t.id!==x);}};
globalThis.document={hidden:false};
const go=ms=>{const end=now+ms;for(;;){const next=timers.filter(t=>t.at<=end).sort((a,b)=>a.at-b.at)[0];if(!next)break;
  timers=timers.filter(t=>t!==next);now=next.at;next.f();}now=end;};
const at=[];let answers=false;
"""


def run(client_modules, body, chance=0.5):
    module = (client_modules / 'read_again.js').as_uri()
    return node(CLOCK + f"const {{readAgainAfter,AGAIN_PAUSES,AGAIN_CHANCE}}=await import({module!r});Math.random=()=>{chance};\n"
                + "const again=readAgainAfter(()=>{at.push(Math.round(now/1000));if(answers)again.read();else again.failed();});\n" + body)


def test_the_pause_grows_to_a_minute_and_stays_there(client_modules):
    got = run(client_modules, "again.failed();again.failed();const held=again.paused();go(600_000);console.log(JSON.stringify([held,at,timers.length]));")
    assert got == [True, [5, 15, 35, 75, 135, 195, 255, 315, 375, 435, 495, 555], 1]  # 12 tries in ten minutes, one timer


def test_tabs_that_failed_together_do_not_ask_together(client_modules):
    first = "again.failed();go(20_000);console.log(JSON.stringify(at[0]));"
    assert [run(client_modules, first, chance) for chance in (0, 0.999)] == [5, 6]


def test_the_pause_starts_anew_after_an_answer_a_retry_or_another_page(client_modules):
    got = run(client_modules, """again.failed();go(40_000);const grown=at.length;again.anew();const idle=[again.paused(),timers.length];
const from=now/1000;again.failed();go(16_000);const second=at.slice(grown).map(t=>t-from);
answers=true;go(60_000);const ended=[again.paused(),timers.length];console.log(JSON.stringify([grown,idle,second,ended]));""")
    assert got == [3, [False, 0], [5, 15], [False, 0]]


def test_a_hidden_tab_asks_nothing_and_asks_once_when_it_is_looked_at(client_modules):
    got = run(client_modules, """again.shown();const quiet=at.length;again.failed();document.hidden=true;go(600_000);const hidden=[at.length,again.paused()];
document.hidden=false;again.shown();go(0);const back=at.length;go(5_000);console.log(JSON.stringify([quiet,hidden,back,at.length]));""")
    assert got == [0, [0, True], 1, 2]


LOOK = "const look=()=>{document.hidden=false;again.shown();go(500);document.hidden=true;go(500);};"


def test_ten_looks_at_a_tab_in_ten_seconds_are_two_reads_at_most(client_modules):
    """A look reads only when a try was put off while the tab was hidden, once; else the running pause goes on."""
    got = run(client_modules, LOOK + """
again.failed();for(let i=0;i<10;i++)look();const early=at.slice();
document.hidden=true;go(600_000);at.length=0;for(let i=0;i<10;i++)look();console.log(JSON.stringify([early,at.length]));""")
    assert len(got[0]) <= 2 and got[1] <= 2, got


def test_one_look_after_an_hour_is_one_read_at_once(client_modules):
    got = run(client_modules, """again.failed();document.hidden=true;go(3_600_000);const hidden=at.length;
document.hidden=false;again.shown();go(0);const looked=at.length;again.shown();go(1000);console.log(JSON.stringify([hidden,looked,at.length]));""")
    assert got == [0, 1, 1]


def test_a_connection_that_comes_and_goes_reads_at_most_every_five_seconds(client_modules):
    got = run(client_modules, """answers=true;const atOnce=[];for(let i=0;i<24;i++){if(again.back())atOnce.push(now/1000);go(500);}
const flapping=[atOnce,at.slice()];go(60_000);at.length=0;console.log(JSON.stringify([flapping,again.back(),at.length,again.paused()]));""")
    assert got == [[[0], [5, 10]], True, 0, False]  # twelve seconds of flapping; later one that comes back is read at once


def test_a_computer_clock_set_back_puts_no_read_off_for_longer(client_modules):
    got = run(client_modules, """let back=0;Date.now=()=>now-back;
again.failed();document.hidden=true;go(60_000);back=3_600_000;document.hidden=false;again.shown();go(5_000);const looked=at.length;
answers=true;again.anew();again.back();back+=3_600_000;const atOnce=again.back();const before=at.length;go(5_000);
console.log(JSON.stringify([looked,atOnce,at.length-before,again.paused()]));""")
    assert got == [1, False, 1, False]  # five seconds at most, never the hour


@pytest.mark.parametrize('ends', ['retryRefresh()', "sayFreshness(1,false,true)"], ids=['Retry', 'the page was read'])
def test_what_ends_the_pause_in_the_app(client_modules, ends):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(AGAIN + read_again(source) + cut(source, r'\n(const retryRefresh = .*?\};)\n') + cut(source, r'\n(function sayFreshness\(.*?\n\})\n') + r"""
const asked=[],transientRead=()=>true,refresh=(...a)=>{asked.push(a);return Promise.resolve();},showStale=()=>{};
let unreadRota=null,refreshFailed=true,stale=true,me={},booting=false,redrawOwed=false,lastPoll=0;const resuming=()=>false,onPulse=()=>asked.push('pulse');
readAgain({});const own=againAll;AGAIN_RUNS();const page=asked.splice(0).map(a=>Array.isArray(a)?[a[0],a[1].size]:a);
readAgain({},true);AGAIN_RUNS();const all=[asked.splice(0),redrawOwed];readAgain({},true);const before=again.paused();
""" + ends + r""";console.log(JSON.stringify([own,page,all,before,again.paused(),againAll]));""")
    # The page's own read alone is asked again, not the lists and the account beside it; with those owed, everything is.
    assert got == [False, [[True, 0]], [['pulse'], True], True, False, False]


def test_a_redraw_that_waited_for_a_press_keeps_to_the_pause(client_modules):
    """What a press put off is paid as soon as nothing is open (payWhenFree); a page whose last read failed is not read
    before its pause is over, nor when that pause's own try has paid."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node("let tick=null;globalThis.window={setInterval:f=>{tick=f;return 1;},clearInterval:()=>{tick=null;}};\n"
               + AGAIN + "let payTimer=0,me={},redrawOwed=true,polling=false,booting=false,deferredPulse=null,reads=0;const behind=new Map([['main',1]]);"
               "const readerBusy=()=>false,plannerEditingNow=()=>false,reportError=()=>{},refresh=async()=>{reads++;redrawOwed=false;};\n"
               + cut(source, r'\n(function payWhenFree\(\) \{.*?\n\})\n') + r"""
const run=n=>{for(let i=0;i<n;i++)tick?.();return reads;};
again.failed();payWhenFree();const paused=run(20);again.anew();const over=[run(3),tick===null];
redrawOwed=true;again.failed();payWhenFree();run(5);redrawOwed=false;again.anew();const paid=[run(3),tick===null];
console.log(JSON.stringify([paused,over,paid]));process.exit(0);""")
    assert got == [0, [1, True], [1, True]]


SLOW = r"""
let now=0,timers=[],id=0;Date.now=()=>now;Math.random=()=>0;
globalThis.window={setTimeout:(f,ms)=>{timers.push({id:++id,at:now+ms,f});return id;},clearTimeout:x=>{timers=timers.filter(t=>t.id!==x);}};
globalThis.document={hidden:false};
const go=async ms=>{const end=now+ms;for(;;){const next=timers.filter(t=>t.at<=end).sort((a,b)=>a.at-b.at)[0];if(!next)break;
  timers=timers.filter(t=>t!==next);now=next.at;next.f();await tick();}now=end;};
const tick=async()=>{for(let i=0;i<5;i++)await null;};
"""


@pytest.mark.parametrize('ends', ['fails', 'answers'])
def test_what_happens_while_a_try_is_on_its_way_adds_no_second_read(client_modules, ends):
    """A try can last: it waits for a button held down (up to five seconds), then for its answer. The connection coming
    back meanwhile, or a pulse, starts no other read, and five seconds are counted from the end of that try."""
    module = (client_modules / 'read_again.js').as_uri()
    got = node(SLOW + f"const {{readAgainAfter}}=await import({module!r});const ends={ends!r};" + r"""
const tries=[];let finish;
const again=readAgainAfter(()=>{tries.push(now/1000);void again.during(new Promise(done=>{finish=()=>{if(ends==='fails')again.failed();else again.read();done();};}));});
again.failed();await go(5_000);await go(3_000);          // the try began at 5 and still waits
const during=[again.back(),again.trying()&&again.paused(),tries.length];await go(1_500);again.back();
finish();await tick();const ended=now/1000,after=again.paused(),soon=again.back();  // it ended at 9.5
await go(4_900);const early=tries.length;await go(200);console.log(JSON.stringify([during,ended,after,soon,early,tries]));process.exit(0);""")
    assert got[0] == [False, True, 1] and got[1] == 9.5, got
    assert got[2] is (ends == 'fails') and got[3] is False and got[4] == 1, got
    assert got[5] == [5, 14.5], got  # the next one: not the hour's rest, and never sooner than five seconds after the end


@pytest.mark.parametrize('ends', ['answers', 'fails', 'a fault', 'the reader is busy'])
def test_a_change_during_a_try_is_read_once_more_and_not_at_once(client_modules, ends):
    """The shared refresh runs once more right after one it is asked for meanwhile (loading.ts flight): not after a try.
    What changed while that try was on its way is read by the next one, in full, however the try ended."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    module = (client_modules / 'read_again.js').as_uri()
    app = (cut(source, r'\n(let againAll = [^\n]*;)\n') + cut(source, r'\n(const again = readAgainAfter\(.*?\n\}\);)\n')
           + cut(source, r'\n(const readingAgain = .*?return read;\s*\};)\n') + cut(source, r'\n(const readAgain = .*? \};)\n') + cut(source, r'\n(const againRead = .*? \};)\n')
           + cut(source, r'\n(const againBack = [^\n]*;)\n'))
    got = node(SLOW + f"const {{readAgainAfter}}=await import({module!r});const ends={ends!r};" + r"""
const asked=[],transientRead=()=>true;let me={},booting=false,redrawOwed=false,lastPoll=0,finish;const resuming=()=>false;
const refresh=(quiet,scopes)=>{asked.push([now/1000,scopes?'page':'all']);return new Promise(done=>{finish=()=>{if(ends==='fails')readAgain({});else if(ends==='answers')againRead();done();};});};
const onPulse=async()=>{if(again.paused())throw new Error('its own try is held back');redrawOwed=false;await readingAgain(refresh(true));};
""" + app + r"""
readAgain({});await go(5_000);await go(1_000);againBack();finish();await tick();  // the page's own try, from 5 to 6
await go(4_900);const early=asked.length;await go(200);finish();await tick();await go(200);
console.log(JSON.stringify([early,asked]));process.exit(0);""")
    assert got == [1, [[5, 'page'], [11, 'all']]], got


@pytest.mark.parametrize('when', ['during a pause', 'during a try', 'during a try, with a change heard'])
def test_a_refusal_ends_every_try(client_modules, when):
    """Refused is an answer: the page's own list refused (403, 404) is drawn, and not asked for again by itself."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    module, api = (client_modules / 'read_again.js').as_uri(), (client_modules / 'api.js').as_uri()
    app = (cut(source, r'\n(let againAll = [^\n]*;)\n') + cut(source, r'\n(const again = readAgainAfter\(.*?\n\}\);)\n')
           + cut(source, r'\n(const readingAgain = .*?return read;\s*\};)\n') + cut(source, r'\n(const readAgain = .*? \};)\n')
           + cut(source, r'\n(const againAnew = [^\n]*;)\n') + cut(source, r'\n(const againBack = [^\n]*;)\n')
           + cut(source, r"\n(window\.addEventListener\('page-list-failed', .*?\n\}\);)\n"))
    got = node(f"const {{ApiError,notReadable,notAnswered,transientRead}}=await import({api!r});const {{readAgainAfter}}=await import({module!r});const when={when!r};"
               + SLOW + "let hear;globalThis.window.addEventListener=(_,f)=>{hear=f;};globalThis.document.querySelector=()=>({contains:()=>true});" + r"""
const asked=[],drawn=[];let me={},booting=false,redrawOwed=false,lastPoll=0,finish,view='requests',lostRota=null,drawFailure=null,refreshFailed=false;const resuming=()=>false;
const refresh=()=>{asked.push(now/1000);return new Promise(done=>{finish=done;});},onPulse=async()=>{asked.push('pulse');};
const setRequestsBadge=()=>{},failedPageName=()=>'Requests',showStale=()=>{},renderPage=(_,__,e)=>drawn.push(e.status);
""" + app + r"""
const refuse=()=>hear({detail:{error:new ApiError('NOT_FOUND','Synthetic failure.',404),list:{},live:true},preventDefault(){}});
readAgain(new ApiError('DATABASE_UNAVAILABLE','Synthetic failure.',503));
if(when==='during a pause'){await go(2_000);refuse();}
else{await go(5_000);await go(1_000);if(when.includes('heard'))againBack();refuse();finish();await tick();}
const before=asked.length;await go(600_000);console.log(JSON.stringify([drawn,before,asked.length,timers.length,again.paused(),againMore]));process.exit(0);""")
    tried = 0 if when == 'during a pause' else 1
    assert got == [[404], tried, tried, 0, False, False], got
