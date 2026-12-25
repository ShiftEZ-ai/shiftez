"""#4914: what every screen loads at start-up, and what a part says when it does not arrive (apps/web/src/lazy_part.ts).

Before: 174 modules at start-up on every screen, and up to 225 requests for the Schedule. Every file of the start-up set
is one more request on all of them, against MAX_REQUESTS = 200 in tests/route_screens.py."""
from pathlib import Path
import re

import pytest

from scripts.check_web_import_cycles import graph
from tests.route_screens import MAX_REQUESTS
from tests.test_client_read_recovery import run

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'
START_UP = 132  # modules, app.js included: 130 when this landed. Give a new page or dialog a line in PARTS instead.
BUILT_IN = {'loading_clock'}  # scripts/preload_web.py writes it into the modules that use it: never a request of its own
# The most any screen asked for beside its modules (document, start-up script, styles, fonts, pictures and reads): 36.
BESIDE = 40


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
    eager = modules('app') - BUILT_IN
    assert len(eager) <= START_UP, sorted(eager)


def test_the_built_page_asks_ahead_for_the_start_up_set_only(modules):
    dist = SRC.parents[1] / 'web/dist/index.html'
    ahead = {Path(name).stem for name in re.findall(r'<link rel="modulepreload"[^>]*href="([^"]+)"', dist.read_text(encoding='utf-8'))}
    assert ahead == modules('app') - {'app'} - BUILT_IN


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


def test_the_heaviest_screens_keep_a_margin(modules):
    heaviest = {
        'schedule': ('schedule_layouts', 'wb_schedule', 'wb_dims', 'schedule_matrix'),
        'rules': ('wb_rules', 'rules_tree'),
        'people': ('person_profile', 'person_card', 'person_timeline'),
        'home': ('home',),
    }
    counts = {page: len(modules('app', *roots) - BUILT_IN) + BESIDE for page, roots in heaviest.items()}
    assert max(counts.values()) <= MAX_REQUESTS - 10, counts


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
