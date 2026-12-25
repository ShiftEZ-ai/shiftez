"""#4683: one save for a double tap, each message said once and also over an open window, fresh data after the background."""
from pathlib import Path
import re

from tests.test_client_read_recovery import run as run_dom
from tests.test_client_unlinked_empty_state import cut

CSS = (Path(__file__).resolve().parents[1] / 'apps/web/public/assets/app.css').read_text(encoding='utf-8')


def test_an_icon_button_that_saves_once_is_held_while_it_runs_and_keeps_the_focus(client_modules):
    run_dom(client_modules, r"""
let runs=0;const first=hold(),b=dom.iconButton('Save it','check',()=>{runs++;return runs===1?first.promise:Promise.reject(new Error('No answer'));},{once:true});
main.append(b);b.focus();b.click();b.click();
assert.equal(runs,1);assert.equal(b.getAttribute('aria-busy'),'true');assert.equal(document.activeElement,b);
first.send();await settle();assert.equal(b.getAttribute('aria-busy'),null);
b.click();await settle();b.click();assert.equal(runs,3);  // free again, after a failure too
assert.equal(b.getAttribute('once'),null);
""")


def test_an_icon_button_whose_press_means_the_next_step_takes_every_press(client_modules):
    run_dom(client_modules, r"""
let runs=0;const slow=hold(),undo=dom.iconButton('Undo','undo',()=>{runs++;return slow.promise;});
main.append(undo);undo.click();undo.click();undo.click();
assert.equal(runs,3);assert.equal(undo.getAttribute('aria-busy'),null);slow.send();await settle();
""")


def test_a_wait_is_said_inside_the_window_that_is_open(client_modules):
    run_dom(client_modules, r"""
const {say}=await mod('loading.js');say('Loading people…');
assert.equal(document.querySelector('#loading-live').parentElement,document.body);
const window_=document.createElement('dialog'),find=document.querySelectorAll.bind(document);document.body.append(window_);
document.querySelectorAll=s=>s==='dialog:modal'?[window_]:find(s);
say('Loading rules…');
assert.equal(document.querySelector('#loading-live').parentElement,window_);
assert.equal(document.querySelector('#loading-live').textContent,'Loading rules…');
window_.remove();document.querySelectorAll=find;say('Loading people…');
assert.equal(document.querySelectorAll('#loading-live').length,1);assert.equal(document.querySelector('#loading-live').parentElement,document.body);
""")


def test_a_scrolled_table_has_a_role_for_its_name(client_modules):
    run_dom(client_modules, r"""
const box=dom.table(['A'],[['1']]);assert.equal(box.getAttribute('role'),'region');assert.ok(box.getAttribute('aria-label'));
""")


def test_a_silent_live_connection_is_opened_again_when_the_page_comes_back(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    back = cut(source, r"\n(document\.addEventListener\('visibilitychange', \(\) => \{\n\s*if \(document\.hidden \|\| !me.*?\n\}\);)")
    run_dom(client_modules, r"""
let me={},streamLost=false,streamSeen=Date.now(),lastPoll=0,opened=0,asked=0;let show=null;const real=document.addEventListener;document.addEventListener=(type,run)=>{if(type==='visibilitychange')show=run;};const resuming=()=>false,listen=()=>opened++,onPulse=async()=>{asked++;};
""" + back + r"""
document.addEventListener=real;
document.hidden=false;show();assert.deepEqual([opened,asked],[0,0]);  // it spoke a moment ago
streamSeen=Date.now()-60000;document.hidden=true;show();assert.deepEqual([opened,asked],[0,0]);
document.hidden=false;show();assert.deepEqual([opened,asked,streamLost],[1,1,true]);
show();assert.deepEqual([opened,asked],[1,1]);  // shown again at once: not asked twice
""")


def test_the_calendar_window_opens_before_its_read_ends(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    opening = cut(source, r'\n(function subscriptionDialog\(\) \{.*?\n\})\n')
    run_dom(client_modules, r"""
let me={person_id:'p1',identity_id:'i1',department:{id:'d1'},organisation:{id:'o1'}},feedReaderStale=false,feedDialog=null,feedVisit=null,shown=null;
const pageReadSignal=()=>new AbortController().signal,closeOrphanPopover=()=>{},reportError=e=>{throw e;},answer=hold();
const showDialog=(title,_,build)=>{shown=document.createElement('div');main.append(shown);const x=document.createElement('button');shown.append(x);build(shown,()=>{},()=>{},()=>{});x.focus();return {close(){shown.remove();}};};
const subscriptionPanel=visit=>{const box=document.createElement('section');box.textContent='Loading';visit.draw=()=>answer.promise.then(()=>{const b=document.createElement('button');b.textContent='Subscribe';box.replaceChildren(b);});return box;};
""" + opening + r"""
subscriptionDialog();
assert.match(shown.textContent,/Loading/);
answer.send();await settle();
assert.equal(document.activeElement.textContent,'Subscribe');
""")


def test_phone_fields_do_not_zoom_and_calendar_days_are_full_targets():
    phone = re.findall(r'@media ?\(max-width:720px\)\{(\.dt-search,.*?)\}\}', CSS)
    assert phone and 'font-size:var(--text-lg)' in phone[0]
    assert '--text-lg:16px' in CSS
    for name in ('.dt-search', '.dt-toolbar .field :is(select,input)', 'input[type=search]', '.picker-search'):
        assert name in phone[0]
    assert '.dp-day{width:100%;height:44px}' in CSS
