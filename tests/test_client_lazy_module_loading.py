"""#4914: what every screen loads at start-up, and what a part says when it does not arrive (apps/web/src/lazy_part.ts).

Before: 174 modules at start-up on every screen. Every module of the start-up set is downloaded and run on all of them."""
from pathlib import Path
import re

import pytest

from packages.web_assets import WEB, bundle_directory
from scripts.check_web_import_cycles import graph
from scripts.preload_web import module_names
from tests.test_client_app_fragments import cut
from tests.test_client_read_recovery import run

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'
START_UP = 132  # modules, app.js included: 130 when this landed. Give a new page or dialog a line in PARTS instead.
MAX_FILES = 60  # bundle files of one screen: 39 when this landed (scripts/bundle_web.mjs shares code between the parts)


@pytest.fixture(scope='module')
def modules(client_modules):
    edges = graph(client_modules)

    def closure(*roots):
        seen, todo = set(), list(roots)
        while todo:
            name = todo.pop()
            if name not in seen:
                seen.add(name)
                todo += edges[name]
        return seen
    return closure


def registry():
    """{part: its modules}, from the one list in lazy_part.ts."""
    text = (SRC / 'lazy_part.ts').read_text(encoding='utf-8').split('export const PARTS={', 1)[1]
    found = {name: re.findall(r"import\('\./(\w+)\.js'\)", body)
             for name, body in re.findall(r"^  (\w+):lazyPart\((.*(?:\n    .*)*)", text, re.M)}
    assert len(found) > 40 and all(found.values()), found
    return found


def test_the_start_up_set_stays_small(modules):
    eager = modules('app')
    assert len(eager) <= START_UP, sorted(eager)


def built(*parts):
    """The bundle files behind these parts' modules, themselves included."""
    folder, seen = bundle_directory(), set()
    todo = [next(folder.glob(f'{name}-*.js')).name for name in parts]
    while todo:
        name = todo.pop()
        if name not in seen:
            seen.add(name)
            todo += re.findall(r"""\b(?:from|import)\s*["']\./([\w-]+\.js)["']""", (folder / name).read_text(encoding='utf-8'))
    return seen


def test_the_built_page_asks_ahead_for_the_start_up_set_only():
    ahead = {Path(name).name for name in re.findall(r'<link rel="modulepreload"[^>]*href="([^"]+)"', (WEB / 'index.html').read_text(encoding='utf-8'))}
    assert ahead and ahead == set(module_names(WEB))
    folder = bundle_directory()
    own = {next(folder.glob(f'{module}-*.js')).name for names in registry().values() for module in names}
    assert len(own) > 40 and not ahead & own  # each part's own file is asked for when it opens


def test_no_part_is_in_the_start_up_set(modules):
    """A static import anywhere in the start-up set would bring its part back into every screen without a word."""
    eager = modules('app')
    assert not {part: names for part, names in registry().items() if eager & set(names)}


def test_every_part_is_reached_through_the_one_helper():
    """Only lazy_part.ts writes import(…): so every part says that it needs a connection, or a reload."""
    others = {path.name for path in SRC.glob('*.ts') if path.name != 'lazy_part.ts'
              and re.search(r"(?<!typeof )\bimport\('\./(?![^)]*\)\.[A-Z])", path.read_text(encoding='utf-8'))}
    assert not others


@pytest.mark.parametrize('page, today, new', [
    ('rules', (), ('wbRules',)),
    ('schedule', ('scheduleGrid', 'plannerTools'), ('wbSchedule', 'wbDims', 'scheduleLayouts')),
])
def test_only_the_look_on_screen_is_loaded(modules, page, today, new):
    """Rules and Schedule each have today's page and the new one. Neither is in the start-up set, nor in the other."""
    parts, eager = registry(), modules('app')
    of = lambda names: modules(*[module for name in names for module in parts[name]]) - eager if names else set()  # noqa: E731
    old, fresh = of(today), of(new)
    assert fresh and not {name for name in eager | old if name.startswith('wb_')} - {'wb_switch'}
    assert not fresh & {module for name in today for module in parts[name]}


def test_a_schedule_layout_loads_alone(modules):
    parts, eager = registry(), modules('app')
    layouts = {name: parts[name][0] for name in ('scheduleMonth', 'scheduleHours', 'scheduleYear', 'scheduleCoverage', 'scheduleBoard', 'scheduleMatrix')}
    shell = modules('schedule_layouts', 'wb_schedule') - eager
    assert not shell & set(layouts.values())
    for name, module in layouts.items():
        assert not (modules(module) - eager) & (set(layouts.values()) - {module}), name


@pytest.mark.parametrize('roots', [('schedule_layouts', 'wb_schedule', 'wb_dims', 'schedule_matrix'), ('wb_rules', 'rules_tree'),
                                   ('person_profile', 'person_card', 'person_timeline'), ('home',)], ids=['schedule', 'rules', 'people', 'home'])
def test_the_heaviest_screens_ask_for_few_files(roots):
    files = {'app.js', *module_names(WEB)} | built(*roots)
    assert len(files) <= MAX_FILES, sorted(files)


# A part's file that did not arrive, in each browser's own words; `served`: what the server's /sw.js answers.
PART = r"""
const lazy=await mod('lazy_part.js'),stale=await mod('stale_bundle.js'),{ApiError}=api;
const WORDS=['Failed to fetch dynamically imported module: https://rota.test/assets/old/sheet.js',
  'error loading dynamically imported module: https://rota.test/assets/old/sheet.js','Importing a module script failed.'];
let online=true,served=api.OWN_BUILD,asked=[],bar=0;
Object.defineProperty(globalThis,'navigator',{configurable:true,value:{get onLine(){return online;}}});
stale.staleHooks({unsaved:()=>true,ask:()=>{bar++;},waiting:()=>{}});
globalThis.fetch=async(path,o)=>{asked.push([String(path),o?.cache]);if(!served)throw new TypeError('Failed to fetch');
  return new Response("const SHELL = 'rota-shell-"+served+"';");};
const NEXT='b'.repeat(64);let works=false,reads=0;
const failing=word=>lazy.lazyPart(async()=>{reads++;if(works)return {open:(...a)=>a.join(' ')};throw new TypeError(word);});
const why=p=>p.then(()=>null,e=>[e instanceof ApiError,e.code,e.message]);
const toasts=()=>document.querySelectorAll('.toast').map(t=>t.textContent);
"""


def test_a_first_press_without_a_connection_says_so_and_the_next_one_works(client_modules):
    run(client_modules, PART + r"""
for(const word of WORDS)for(const noted of [true,false]){  // the browser knows that it is offline, or only the read tells
  works=false;online=!noted;served='';bar=0;
  const part=failing(word);
  assert.deepEqual(await why(part()),[true,noted?'NETWORK_OFFLINE':'READ_UNAVAILABLE',lazy.PART_WORDS.offline]);
  assert.equal(part.now(),undefined);assert.equal(bar,0);
  works=online=true;assert.equal((await part()).open('a','b'),'a b');assert.ok(part.now());  // nothing of the failure is kept
}
assert.match(lazy.PART_WORDS.offline,/needs a connection/);
// A press: the message, no unhandled rejection, and the next press opens it with what it was given.
works=false;online=false;served='';const part=failing(WORDS[0]),open=lazy.later(part,m=>m.open);
const button=dom.button('Open',()=>open('one','two'));main.append(button);button.click();await until(()=>toasts().length===1);
assert.match(toasts()[0],/needs a connection the first time it opens/);await until(()=>!button.disabled);
works=online=true;assert.equal(await open('one','two'),'one two');assert.equal(open('now'),'now');  // here: at once
""")


def test_a_part_drawn_in_place_never_stays_loading(client_modules):
    run(client_modules, PART + r"""
online=false;served='';const part=failing(WORDS[1]);
main.append(lazy.partNode(part,'the issues',m=>dom.el('p',{},m.open('drawn'))));
await until(()=>/needs a connection/.test(main.textContent));assert.match(main.textContent,/Couldn’t load the issues/);
works=online=true;main.querySelectorAll('button').find(b=>b.textContent==='Retry').click();
await until(()=>main.textContent.includes('drawn'));assert.doesNotMatch(main.textContent,/Couldn’t load|Loading/);
assert.equal(lazy.partNode(part,'the issues',m=>dom.el('p',{},m.open('again'))).textContent,'again');
""")


def test_after_a_release_an_open_page_asks_for_a_reload(client_modules):
    run(client_modules, PART + r"""
served=NEXT;const part=failing(WORDS[0]);
assert.deepEqual(await why(part()),[true,'PART_OUTDATED',lazy.PART_WORDS.outdated]);
assert.equal(bar,1);assert.equal(stale.serverBuild,NEXT);  // the update bar, before any pulse has named the release
assert.deepEqual(asked.at(-1),['/sw.js','no-store']);
assert.equal(reads,1);  // its files are gone: not asked for twice
assert.match(lazy.PART_WORDS.outdated,/Reload/);
// A press says it too, offers no problem report (nothing is broken) and never reloads by itself.
await lazy.later(part,m=>m.open)();assert.equal(toasts().length,1);assert.match(toasts()[0],/earlier version of the app\. Reload/);
assert.doesNotMatch(toasts()[0],/Report this problem/);assert.equal(bar,2);
""")


def test_a_file_missing_from_the_same_release_is_asked_for_once_more(client_modules):
    run(client_modules, PART + r"""
const part=failing(WORDS[0]);
assert.deepEqual(await why(part()),[true,'PART_MISSING',lazy.PART_WORDS.missing]);assert.equal(reads,2);assert.equal(bar,0);
let first=true;const blip=lazy.lazyPart(async()=>{if(first){first=false;throw new TypeError(WORDS[0]);}return 'here';});
assert.equal(await blip(),'here');
// A fault in the part itself is neither: it is thrown as it is, and the server is not asked.
asked=[];const fault=lazy.lazyPart(async()=>{throw new TypeError("x is not a function");});
await assert.rejects(fault(),/x is not a function/);assert.deepEqual(asked,[]);
""")


def test_a_part_is_read_once_and_never_opens_over_another_page(client_modules):
    run(client_modules, PART + r"""
works=true;const part=failing(WORDS[0]);assert.equal(await part(),await part());assert.equal(reads,1);
let arrive,ran=0;const slow=lazy.lazyPart(()=>new Promise(r=>{arrive=()=>r({});}));
location.hash='#people';const opening=lazy.openPart(slow,()=>{ran++;});location.hash='#home';arrive();
await opening;assert.equal(ran,0);lazy.openPart(slow,()=>{ran++;});assert.equal(ran,1);
""")


# Parts that arrive when the test says so. `opened`: what was opened, in order.
SLOW = PART + r"""
const opened=[],turn=()=>new Promise(r=>setTimeout(r)),slow=()=>{let send;const part=lazy.lazyPart(()=>new Promise(r=>{send=()=>r({});}));
  return {part,arrive:async()=>{send();await turn();}};};
const open=(p,name,wanted)=>lazy.openPart(p.part,()=>{opened.push(name);},wanted);
const field=(tag='input')=>{const n=document.createElement(tag);main.append(n);return n;};
const step=hash=>{location.hash=hash;window.dispatchEvent(new Event('hashchange'));};
"""


def test_a_late_part_never_opens_over_another_person_on_the_same_page(client_modules):
    run(client_modules, SLOW + r"""
const a=slow(),b=slow();
location.hash='#people?open=A';open(a,'A');location.hash='#people?open=B';await a.arrive();assert.deepEqual(opened,[]);
open(b,'B');await b.arrive();assert.deepEqual(opened,['B']);
location.hash='#rules/one';const line=slow();open(line,'one');location.hash='#rules/two';await line.arrive();
const back=slow();step('#people?open=A');open(back,'A');step('#people?open=B');step('#people?open=A');await back.arrive();  // away and back
assert.deepEqual(opened,['B']);
""")


def test_only_the_newest_press_opens(client_modules):
    run(client_modules, SLOW + r"""
for(const first of [0,1]){  // whichever of the two arrives first
  const a=slow(),b=slow();opened.length=0;open(a,'A');open(b,'B');
  for(const p of first?[b,a]:[a,b])await p.arrive();assert.deepEqual(opened,['B']);
}
const here=slow();open(here,'here');await here.arrive();opened.length=0;
const late=slow();open(late,'late');open(here,'here');await late.arrive();assert.deepEqual(opened,['here']);
const off=slow();let on=true;open(off,'off',()=>on);on=false;await off.arrive();assert.deepEqual(opened,['here']);
// A window or a panel that opened or closed meanwhile, whoever opened it.
const {dockPanel,closeDock}=await mod('side_panel.js'),panel=()=>dockPanel({key:'k',title:'Panel',build:({body})=>{body.append('x');}});
const during=async change=>{const p=slow();open(p,'late');change();await p.arrive();assert.deepEqual(opened,['here']);};
let shown;await during(()=>{shown=dom.showDialog('Other','',()=>{});});await during(()=>shown.close());
await during(panel);await during(closeDock);
// A redraw of the open panel is neither.
panel();const kept=slow();open(kept,'kept');dockPanel({key:'k',title:'Panel',refresh:true,build:()=>{}});await kept.arrive();
assert.deepEqual(opened,['here','kept']);
""")


def test_details_opened_twice_show_the_last_one(client_modules):
    run(client_modules, SLOW + r"""
const {provideDetails,openDetails}=await mod('details.js');
const kind=name=>{let send;provideDetails(name,{can:()=>true,later:()=>new Promise(r=>{send=r;}).then(()=>
  provideDetails(name,{open:ref=>{opened.push(name+':'+ref.id);}}))});return async()=>{send();await turn();};};
let clinic=kind('clinic'),place=kind('place');
openDetails({kind:'clinic',id:'a'});openDetails({kind:'place',id:'b'});await place();await clinic();assert.deepEqual(opened,['place:b']);
clinic=kind('clinic');location.hash='#people?open=A';openDetails({kind:'clinic',id:'a'});location.hash='#people?open=B';await clinic();
clinic=kind('clinic');openDetails({kind:'clinic',id:'a'});const person=slow();open(person,'person');await clinic();await person.arrive();
assert.deepEqual(opened,['place:b','person']);
clinic=kind('clinic');openDetails({kind:'clinic',id:'c'});await clinic();assert.deepEqual(opened.at(-1),'clinic:c');
""")


def test_a_late_part_leaves_someone_typing_alone(client_modules):
    run(client_modules, SLOW + r"""
for(const tag of ['input','textarea','select']){
  const p=slow(),n=field(tag),press=dom.button('Open',()=>{});main.append(press);press.focus();
  open(p,tag);await turn();n.focus();n.value='typed';await p.arrive();
  assert.deepEqual(opened,[]);assert.equal(document.activeElement,n);assert.equal(n.value,'typed');
}
const p=slow(),n=field();n.value='An';n.focus();open(p,'same');n.value='Anna';await p.arrive();assert.deepEqual(opened,[]);  // Enter, then more words
const q=slow();open(q,'same');await q.arrive();assert.deepEqual(opened,['same']);  // Enter in a search still opens
// Drawn in place: it is drawn, and the field keeps the focus even where the part takes it.
const r=slow();main.append(lazy.partNode(r.part,'it',()=>{const own=field();own.focus();return dom.el('p',{},'drawn');}));await turn();
n.focus();n.value='Annabel';await r.arrive();
assert.match(main.textContent,/drawn/);assert.equal(document.activeElement,n);assert.equal(n.value,'Annabel');
""")


def test_a_late_part_draws_nothing_where_something_newer_stands(client_modules):
    run(client_modules, SLOW + r"""
const host=dom.el('div',{}),built=[],node=(p,name)=>lazy.partNode(p.part,'it',()=>{built.push(name);return dom.el('p',{},name);});main.append(host);
const a=slow(),b=slow();host.replaceChildren(node(a,'A'));await turn();host.replaceChildren(node(b,'B'));await turn();
await b.arrive();await a.arrive();assert.deepEqual(built,['B']);assert.equal(host.textContent,'B');
// The box itself was given something else, with words typed in it.
const c=slow(),box=node(c,'C');host.replaceChildren(box);await turn();
const typed=dom.el('input',{});box.replaceChildren(typed);typed.focus();typed.value='mine';await c.arrive();
assert.deepEqual(built,['B']);assert.equal(typed.parentElement,box);assert.equal(typed.value,'mine');assert.equal(document.activeElement,typed);
// Neither does a late failure.
let broke;const d=lazy.lazyPart(()=>new Promise((_,no)=>{broke=()=>no(new Error('broken'));})),lost=lazy.partNode(d,'it',()=>dom.el('p',{}));
host.replaceChildren(lost);await turn();lost.replaceChildren('newer');broke();await turn();assert.equal(host.textContent,'newer');
""")


def test_a_box_off_the_page_is_never_drawn(client_modules):
    run(client_modules, SLOW + r"""
// The browser reports a box once it has a size: on the page, never off it. loading.ts observeSize answers in the next frame.
const watched=new Set(),frames=[];let report;
globalThis.requestAnimationFrame=f=>frames.push(f);
globalThis.ResizeObserver=class{constructor(run){report=run;}observe(n){watched.add(n);}unobserve(n){watched.delete(n);}disconnect(){watched.clear();}};
const laidOut=async()=>{const sized=[...watched].filter(n=>n.isConnected);
  if(sized.length)report(sized.map(target=>({target,contentRect:{width:100,height:20}})));
  for(const f of frames.splice(0))f();await turn();};
const host=dom.el('div',{}),built=[],node=(p,name)=>lazy.partNode(p.part,'it',()=>{built.push(name);return dom.el('p',{},name);});main.append(host);
// Put on the page and dropped again in the same turn, before anything could look; and dropped later.
const a=slow(),b=slow();host.replaceChildren(node(a,'A'));host.replaceChildren();await a.arrive();
host.replaceChildren(node(b,'B'));await turn();host.replaceChildren();await b.arrive();await laidOut();assert.deepEqual(built,[]);
// Two in one form that is still being built: nothing until it is on the page, then both.
const e=slow(),f=slow(),ahead=dom.el('div',{});ahead.append(node(e,'E'),node(f,'F'));await turn();await f.arrive();await e.arrive();await laidOut();
assert.deepEqual(built,[]);host.append(ahead);await laidOut();assert.equal(ahead.textContent,'EF');assert.deepEqual(built.sort(),['E','F']);
// The page the shell builds off-screen: drawn as it is shown, without waiting for a size.
const g=slow(),page=dom.el('div',{});dom.buildingPage(page);page.append(node(g,'G'));await g.arrive();assert.ok(!built.includes('G'));
host.replaceChildren(page);dom.buildingPage(null);assert.equal(page.textContent,'G');
// Given up before it was shown: never.
const h=slow(),left=dom.el('div',{});dom.buildingPage(left);left.append(node(h,'H'));await h.arrive();dom.buildingPage(null);await laidOut();
assert.ok(!built.includes('H'));
// A failure waits in the same way.
let broke;const lost=lazy.lazyPart(()=>new Promise((_,no)=>{broke=()=>no(new Error('broken'));})),late=dom.el('div',{});
late.append(lazy.partNode(lost,'it',()=>dom.el('p',{})));broke();await turn();assert.doesNotMatch(late.textContent,/Couldn’t/);
host.append(late);await laidOut();assert.match(late.textContent,/Couldn’t load it/);
""")


def test_away_and_back_before_the_browser_says_so_is_another_visit(client_modules):
    """Both events come after both moves, so each finds the first address again."""
    run(client_modules, SLOW + r"""
location.hash='#people?open=A';const p=slow();open(p,'A');location.hash='#people?open=B';location.hash='#people?open=A';
window.dispatchEvent(new Event('hashchange'));window.dispatchEvent(new Event('hashchange'));await p.arrive();assert.deepEqual(opened,[]);
open(p,'A');assert.deepEqual(opened,['A']);
""")


def test_a_window_closed_and_opened_again_is_another_one(client_modules):
    run(client_modules, SLOW + r"""
const box=dom.el('dialog',{});main.append(box);box.showModal();
const p=slow();open(p,'late');box.close();box.showModal();await p.arrive();assert.deepEqual(opened,[]);
const q=slow();open(q,'now');await q.arrive();assert.deepEqual(opened,['now']);  // the window it was pressed in is still open
// A press that closes its window and opens something: the browser tells of the close only afterwards.
const first=slow(),next=slow();open(first,'first');delete box.attrs.open;open(next,'next');box.dispatchEvent(new Event('close'));
await first.arrive();await next.arrive();assert.deepEqual(opened,['now','next']);
""")


def test_a_failure_nobody_waits_for_is_not_said(client_modules):
    run(client_modules, SLOW + r"""
const {provideDetails,openDetails}=await mod('details.js');
let broke;provideDetails('clinic',{can:()=>true,later:()=>new Promise((_,no)=>{broke=async()=>{no(new Error('gone'));await turn();};})});
location.hash='#people';openDetails({kind:'clinic',id:'a'});step('#home');await broke();assert.deepEqual(toasts(),[]);
openDetails({kind:'clinic',id:'a'});await broke();assert.equal(toasts().length,1);assert.match(toasts()[0],/could not be opened/);
""")


def test_closing_the_schedules_own_panel_ends_what_was_asked_for_before(client_modules):
    run(client_modules, SLOW + r"""
const pw=await mod('planner_week.js'),content=dom.el('div',{class:'wk-content'});
const me={...ctx.me,organisation:{timezone:'UTC',week_start:6}},grid={...ctx,me};
const data={workspace:{id:'w1',revision:2,status:'draft',starts_on:'2026-10-04',ends_on:'2026-10-11',validation:{findings:[],coverage:[]}},shifts:[],wishes:[]};
const {root}=pw.plannerPanels(grid,data,{days:['2026-10-05'],page:0,unit:'week'},{live:()=>data,name:()=>'',code:()=>''},dom.el('div',{}),dom.el('div',{class:'wk-layout'},content));
main.append(root);
const during=async change=>{const p=slow();open(p,'late');change();await p.arrive();assert.deepEqual(opened,[]);};
const shown=()=>root.querySelectorAll('aside').length,close=()=>root.querySelectorAll('button').find(b=>/^Close/.test(b.getAttribute('aria-label')||'')).click();
await during(()=>pw.toggleHelp('w1'));assert.equal(shown(),1);
await during(close);assert.equal(shown(),0);  // its own Close
pw.toggleHelp('w1');await during(()=>pw.closeWeekPanel());assert.equal(shown(),0);
const q=slow();open(q,'q');pw.closeWeekPanel();await q.arrive();assert.deepEqual(opened,['q']);  // there was none to close
""")


def test_showing_or_hiding_auto_schedule_ends_what_was_asked_for_before(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    schedule = cut(source, r"\n    (const closeAuto = \(\) => \{ schedulingSettings\.open.*?'false'\); \};)\n")
    fix_list = cut(source, r'\n    (const hideAuto = .*?\n    const closeAuto = [^\n]*)\n') + cut(source, r'\n    (const openAuto = \(b\) => \{.*?\n    \};)\n')
    press = cut(source, r'\n(function pressAuto\(.*?\n\})\n')
    run(client_modules, SLOW + r"""
const {slotMoved}=await mod('side_panel.js'),side=dom.el('aside',{id:'auto-panel'}),auto=dom.el('button',{class:'auto-button'});main.append(auto,side);side.hidden=true;
const schedulingSettings={},currentAuto=()=>auto,data={},schedulingPanel=async()=>{},reportError=e=>{throw e;};let autoOpenedUnder=-Infinity,opener=null;
""" + press + '\nconst schedule=(()=>{' + schedule + 'return closeAuto;})();\nconst [hide,close,toggle]=(()=>{' + fix_list + r"""return [hideAuto,closeAuto,openAuto];})();
const moves=async(change,hidden)=>{opened.length=0;const p=slow();open(p,'late');change();await p.arrive();assert.equal(side.hidden,hidden);assert.deepEqual(opened,[]);};
const press=()=>pressAuto(auto,side);
await moves(press,false);await moves(press,true);press();await moves(schedule,true);
await moves(()=>toggle(auto),false);await moves(()=>toggle(auto),true);toggle(auto);await moves(hide,true);toggle(auto);await moves(close,true);
// Hidden already: nothing moved.
for(const still of [schedule,hide]){opened.length=0;const p=slow();open(p,'kept');still();await p.arrive();assert.deepEqual(opened,['kept']);}
""")


def test_the_app_settling_its_own_address_is_no_move(client_modules):
    """The page fills in its address when its draw ends. What was pressed before that still opens."""
    run(client_modules, SLOW + r"""
const {writeAddress}=await mod('routes.js');
globalThis.history={state:null,replaceState(state,_,url){if(url!==undefined)location.hash=String(url);},pushState(state,_,url){location.hash=String(url);}};
const late=async(from,...rewrites)=>{location.hash=from;opened.length=0;const p=slow();open(p,'it');
  for(const [url,o] of rewrites)writeAddress(url,o);await p.arrive();return opened.length===1;};
const R='#schedule/week/2026-10-04?edit=R';
assert.ok(await late('#schedule?approve=R',['#schedule'],[R]));  // the review link, spent and then filled in
assert.ok(await late('#schedule',[R]));assert.ok(await late(R,[R+'&range=week']));
// Somebody chose something else: another rota, week, record or page, whichever way its address is written.
assert.ok(!await late(R,['#schedule/week/2026-10-04?edit=S']));assert.ok(!await late(R,['#schedule/week/2026-10-11?edit=R']));
assert.ok(!await late('#rules/one',['#rules/two']));assert.ok(!await late('#people?open=A',['#people?open=B']));assert.ok(!await late('#people',['#home']));
assert.ok(!await late('#rules',['#rules/one',{asked:true}]));assert.ok(!await late('#people',['#people?open=A',{push:true}]));
// Moved by hand, and settled before anything looked.
location.hash='#schedule';opened.length=0;const p=slow();open(p,'it');location.hash='#rules';writeAddress('#rules/one');await p.arrive();assert.deepEqual(opened,[]);
""")


def test_nobody_decides_before_the_part_beside_it_is_drawn(client_modules):
    run(client_modules, SLOW + r"""
const held=b=>b.getAttribute('aria-disabled')==='true',form=dom.el('form',{});main.append(form);
const button=name=>dom.button(name,()=>{}),say=b=>{b.click();return toasts()[0]||'';};  // the newest message is first
// Made after the part, as a form's own button is.
const p=slow();form.append(lazy.partNode(p.part,'the issues',()=>dom.el('p',{},'drawn'),()=>[save,more]));const save=button('Save'),more=button('More');form.append(save,more);
await turn();assert.ok(held(save)&&held(more));assert.match(say(save),/Loading the issues…/);
dom.addStepHold(more,'other',{why:'Another reason.'});
await p.arrive();assert.match(form.textContent,/drawn/);assert.ok(!held(save));assert.ok(held(more));  // each reason ends by itself
// It does not come: said beside the decision, which stays back until Retry has drawn it.
online=false;served='';const lost=failing(WORDS[0]),apply=button('Apply'),box=dom.el('div',{});main.append(box);
box.append(lazy.partNode(lost,'the changes',m=>dom.el('p',{},m.open('all','here')),()=>[apply]),apply);
await until(()=>/Couldn’t load the changes\./.test(apply.dataset.tip||''));
assert.ok(held(apply));assert.match(say(apply),/Couldn’t load the changes/);
works=online=true;box.querySelectorAll('button').find(b=>b.textContent==='Retry').click();
await until(()=>box.textContent.includes('all here'));assert.ok(!held(apply));assert.doesNotMatch(box.textContent,/Couldn’t load/);
// Here already: never held.
const now=button('Now');box.append(lazy.partNode(lost,'it',()=>dom.el('p',{}),()=>[now]),now);await turn();assert.ok(!held(now));
""")
