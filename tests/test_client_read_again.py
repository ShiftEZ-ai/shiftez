"""A page whose read keeps getting no answer is read again after a growing pause (#4473), one timer for the page on screen.
The compiled read_again.js on a clock moved by hand."""
import pytest

from .test_client_app_fragments import cut, node, read_again, AGAIN

CLOCK = r"""
let now=0,timers=[],id=0;
globalThis.window={setTimeout:(f,ms)=>{timers.push({id:++id,at:now+ms,f});return id;},clearTimeout:x=>{timers=timers.filter(t=>t.id!==x);}};
globalThis.document={hidden:false};
const go=ms=>{const end=now+ms;for(;;){const next=timers.filter(t=>t.at<=end).sort((a,b)=>a.at-b.at)[0];if(!next)break;
  timers=timers.filter(t=>t!==next);now=next.at;next.f();}now=end;};
const at=[];let answers=false;
"""


def run(client_modules, body, chance=0.5):
    module = (client_modules / 'read_again.js').as_uri()
    return node(CLOCK + f"const {{readAgainAfter,AGAIN_PAUSES,AGAIN_CHANCE}}=await import({module!r});Math.random=()=>{chance};\n"
                + "const again=readAgainAfter(()=>{at.push(Math.round(now/1000));if(answers)again.anew();else again.failed();});\n" + body)


def test_the_pause_grows_to_a_minute_and_stays_there(client_modules):
    got = run(client_modules, "again.failed();again.failed();const held=again.paused();go(600_000);console.log(JSON.stringify([held,at,timers.length]));")
    assert got == [True, [5, 15, 35, 75, 135, 195, 255, 315, 375, 435, 495, 555], 1]  # 12 tries in ten minutes, one timer


def test_tabs_that_failed_together_do_not_ask_together(client_modules):
    first = "again.failed();go(20_000);console.log(JSON.stringify(at[0]));"
    assert [run(client_modules, first, chance) for chance in (0, 0.999)] == [4, 6]


def test_the_pause_starts_anew_after_an_answer_a_retry_or_another_page(client_modules):
    got = run(client_modules, """again.failed();go(40_000);const grown=at.length;again.anew();const idle=[again.paused(),timers.length];
const from=now/1000;again.failed();go(16_000);const second=at.slice(grown).map(t=>t-from);
answers=true;go(60_000);const ended=[again.paused(),timers.length];console.log(JSON.stringify([grown,idle,second,ended]));""")
    assert got == [3, [False, 0], [5, 15], [False, 0]]


def test_a_hidden_tab_asks_nothing_and_asks_once_when_it_is_looked_at(client_modules):
    got = run(client_modules, """again.shown();const quiet=at.length;again.failed();document.hidden=true;go(600_000);const hidden=[at.length,again.paused()];
document.hidden=false;again.shown();const back=at.length;go(5_000);console.log(JSON.stringify([quiet,hidden,back,at.length]));""")
    assert got == [0, [0, True], 1, 2]


@pytest.mark.parametrize('ends', ['retryRefresh()', "sayFreshness(1,false,true)"], ids=['Retry', 'the page was read'])
def test_what_ends_the_pause_in_the_app(client_modules, ends):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(AGAIN + read_again(source) + cut(source, r'\n(const retryRefresh = .*?\};)\n') + cut(source, r'\n(function sayFreshness\(.*?\n\})\n') + r"""
const asked=[],transientRead=()=>true,refresh=(...a)=>asked.push(a),showStale=()=>{};
let unreadRota=null,refreshFailed=true,stale=true,me={},booting=false,redrawOwed=false,lastPoll=0;const resuming=()=>false,onPulse=()=>asked.push('pulse');
readAgain({});const own=againAll;AGAIN_RUNS();const page=asked.splice(0).map(a=>Array.isArray(a)?[a[0],a[1].size]:a);
readAgain({},true);AGAIN_RUNS();const all=[asked.splice(0),redrawOwed];readAgain({},true);const before=again.paused();
""" + ends + r""";console.log(JSON.stringify([own,page,all,before,again.paused(),againAll]));""")
    # The page's own read alone is asked again, not the lists and the account beside it; with those owed, everything is.
    assert got == [False, [[True, 0]], [['pulse'], True], True, False, False]
