"""loading.ts observeSize, the client's one ResizeObserver (real compiled module in Node, observer stubbed): a box that was
on the page and has left is let go, including one hidden (0x0) the whole time, which the observer never reports; a box
built off-page and not yet mounted is kept for when it is shown; a stopped watch lets its box go."""
import json
import subprocess

from .test_client_home_rota_strip import HOME_DOM
from .test_client_toast_save import FAKE_DOM


def test_a_legend_mounted_and_removed_between_frames_leaves_the_observer(client_modules):
    """A hidden legend gets no size report. Its page can be shown and replaced before the next frame."""
    script = FAKE_DOM + r"""
globalThis.window = new EventTarget();
const frames = [], watched = new Set();
globalThis.requestAnimationFrame = f => frames.push(f);
const flush = () => { while (frames.length) frames.shift()(0); };
let report;
globalThis.ResizeObserver = class {
  constructor(callback) { report = callback; }
  observe(el) { watched.add(el); }
  unobserve(el) { watched.delete(el); }
};
""" + f"const dom = await import({json.dumps((client_modules / 'dom.js').as_uri())});" + r"""
const page = dom.el('div', {});
dom.buildingPage(page);
const hidden = dom.legend().root, later = dom.legend().root, reported = dom.legend().root;
page.append(hidden);
flush();
const built = watched.has(hidden) && watched.has(later) && watched.has(reported);
body.append(page);
dom.buildingPage(null);
page.remove();
flush();
const removed = !watched.has(hidden) && watched.has(later) && watched.has(reported);
// A legend outside the page build can also leave between a connected delivery and its deferred fit.
body.append(reported);
report([{target: reported, contentRect: {width: 120, height: 20}}]);
reported.remove();
flush();
const deliveryReleased = !watched.has(reported);
const next = dom.el('div', {}, later);
dom.buildingPage(next);
body.append(next);
dom.buildingPage(null);
flush();
console.log(JSON.stringify({built, removed, deliveryReleased, onlyLive: watched.size === 1 && watched.has(later)}));
"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {'built': True, 'removed': True, 'deliveryReleased': True, 'onlyLive': True}


def test_a_late_answer_replaced_before_the_next_frame_leaves_the_observer(client_modules):
    """Home's Rota card, by the real homePage(): its rotas answer while the skeleton shows, then the reviews answer, then
    the skeleton gives way. The card is put on screen and drawn again at once, before any frame saw its first legend."""
    script = HOME_DOM + r"""
const frames = [], timers = [], held = {}, watched = new Set();
N.prototype.replaceChildren = function (...nodes) { for (const node of [...this.kids]) node.remove(); this.append(...nodes); };
let clock = 0;
performance.now = () => clock;
const real = globalThis.setTimeout, turn = async () => { for (let i = 0; i < 8; i++) await new Promise(done => real(done, 0)); };
globalThis.setTimeout = (run, wait) => timers.push(wait < 1000 && run);  // not the limits of the reads
globalThis.clearTimeout = id => { delete timers[id - 1]; };
globalThis.requestAnimationFrame = run => frames.push(run);
globalThis.ResizeObserver = class { observe(node) { watched.add(node); } unobserve(node) { watched.delete(node); } disconnect() {} };
globalThis.fetch = path => new Promise(done => {
  const answer = body => done(new Response(JSON.stringify(body), {status: 200, headers: {'Content-Type': 'application/json'}}));
  held[String(path).split('?')[0]] = answer;
});
""" + (f"const home = await import({json.dumps((client_modules / 'home.js').as_uri())});"
       f"const dom = await import({json.dumps((client_modules / 'dom.js').as_uri())});") + r"""
dom.setWeekStart(0, 'UTC');
const day = n => new Date(Date.now() + n * 864e5).toISOString().slice(0, 10);
const rota = {id: 'rota', name: 'Synthetic', status: 'submitted', starts_on: day(0), ends_on: day(7), base_publication_id: null};
const main = document.createElement('main');
document.body.append(main);
const legends = () => [...watched].filter(node => node.classList.contains('view-legend') && node.getAttribute('aria-label') === 'Rota key');
void home.homePage({
  me: {identity_id: 'one', person_id: null, display_name: 'Synthetic', roles: ['approver'], staff_swap_access: true,
       organisation: {id: 'org', name: 'Synthetic', timezone: 'UTC', week_start: 0}, department: {id: 'dept', name: 'Synthetic'}},
  permits: (...keys) => keys.some(key => dom.hasAccess(['approver'], key)), navigate() {}, setWorkspace() {}, refresh: async () => {},
  catalogues: {assignment_types: [], locations: [], services: [], people: [], categories: []},
}, main, {openCatalogue() {}, selfApproved() {}, reviewCount() {}, auditWords: () => ({}), allowed: () => true, phone: false,
  subscription: {current: () => true, open() {}}, readDutyCalendar: async () => ({events: [], pair_names: {}})});
await turn();
const out = {skeleton: !!main.querySelector('.home-rota .loading')};
clock = 350;  // the skeleton is on screen
held['/api/home/rotas']({workspaces: [rota], limit: 100, offset: 0, has_more: false});
await turn();
const [first] = legends();
out.firstBuiltOffPage = legends().length === 1 && !first.isConnected;
while (frames.length) frames.shift()(0);
out.keptUntilShown = watched.has(first);
held['/api/home']({attention: [], rotas: 1, review_rotas: [rota], my_requests: [], recent_changes: []});
await turn();
out.stillSkeleton = !!main.querySelector('.home-rota .loading') && !frames.length;
for (const run of timers.splice(0)) if (run) run();  // the skeleton has been shown long enough
await turn();
out.drawnAgain = !first.isConnected && !!main.querySelector('.home-rota .view-legend');
while (frames.length) frames.shift()(0);
out.watched = legends().map(node => node.isConnected);
console.log(JSON.stringify(out));
process.exit(0);
"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout.strip().splitlines()[-1]) == {'skeleton': True, 'firstBuiltOffPage': True, 'keptUntilShown': True,
        'stillSkeleton': True, 'drawnAgain': True, 'watched': [True]}


def test_observe_size_lets_go_of_boxes_that_left_the_page(client_modules):
    loading = (client_modules / 'loading.js').as_uri()
    script = (
        "const frames=[];globalThis.requestAnimationFrame=f=>{frames.push(f);return frames.length;};"
        "const flush=()=>{while(frames.length)frames.shift()(0);};"
        "const watched=new Set();globalThis.ResizeObserver=class{observe(e){watched.add(e);}unobserve(e){watched.delete(e);}};"
        "const box=on=>({isConnected:on,getRootNode(){return this;}});"
        f"const m=await import({json.dumps(loading)});"
        # Hidden on the page (never reported), then removed while hidden: let go at the next frame.
        "const hidden=box(true);m.observeSize(hidden,()=>{});flush();const out={hiddenOn:watched.has(hidden)};"
        "hidden.isConnected=false;m.observeSize(box(true),()=>{});flush();out.hiddenGone=!watched.has(hidden);"
        # Built off-page, not mounted yet: kept; mounted then removed: let go.
        "const later=box(false);m.observeSize(later,()=>{});flush();out.offPageKept=watched.has(later);"
        "later.isConnected=true;m.observeSize(box(true),()=>{});flush();later.isConnected=false;m.observeSize(box(true),()=>{});flush();"
        "out.mountedThenGone=!watched.has(later);"
        # A stopped watch lets its box go; a box still on the page stays.
        "const kept=box(true),stop=m.observeSize(kept,()=>{});flush();out.onPage=watched.has(kept);stop();out.stopped=!watched.has(kept);"
        "console.log(JSON.stringify(out));")
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout.strip().splitlines()[-1]) == {
        'hiddenOn': True, 'hiddenGone': True, 'offPageKept': True, 'mountedThenGone': True, 'onPage': True, 'stopped': True}


def test_observe_size_never_keeps_a_box_alive_by_itself(client_modules):
    """SC-01 (test_browser_schedule_memory): a box built off-page and hidden (the closed Auto-schedule panel's fields) that
    leaves before a frame saw it mounted is never let go by the sweep; the module must not be what keeps it, and its old
    page, alive. The stubbed observer holds nothing, as Chromium's does not."""
    loading = (client_modules / 'loading.js').as_uri()
    script = (
        "const frames=[];globalThis.requestAnimationFrame=f=>{frames.push(f);return frames.length;};"
        "const flush=()=>{while(frames.length)frames.shift()(0);};"
        "globalThis.ResizeObserver=class{observe(){}unobserve(){}};"
        f"const m=await import({json.dumps(loading)});"
        "const ref=(()=>{const box={isConnected:false,getRootNode(){return box;}};m.observeSize(box,()=>{});flush();return new WeakRef(box);})();"
        "for(let i=0;i<5&&ref.deref();i++){await new Promise(r=>setTimeout(r,0));gc();}"
        "console.log(JSON.stringify({released:!ref.deref()}));")
    run = subprocess.run(['node', '--expose-gc', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout.strip().splitlines()[-1]) == {'released': True}


def test_a_page_given_up_before_it_is_shown_lets_its_boxes_go(client_modules):
    """A page build overtaken by the next, or dropped (dom.ts buildingPage), never comes on the page: the boxes observed in
    it, before it was given up or by its late reads after, leave the observer at its next frame (giving the page up asks
    for none: the next page's observing brings it). A box moved out of it into another page before that frame stays, as
    does a box of a page still being built."""
    loading = (client_modules / 'loading.js').as_uri()
    script = (
        "const frames=[];globalThis.requestAnimationFrame=f=>{frames.push(f);return frames.length;};"
        "const flush=()=>{while(frames.length)frames.shift()(0);};"
        "const watched=new Set();globalThis.ResizeObserver=class{observe(e){watched.add(e);}unobserve(e){watched.delete(e);}};"
        "const page={},building={},box=root=>({isConnected:false,root,getRootNode(){return this.root;}});"
        f"const m=await import({json.dumps(loading)});"
        "const early=box(page),moved=box(page),other=box(building);"
        "for(const b of [early,moved,other])m.observeSize(b,()=>{});flush();const out={keptWhileBuilt:watched.has(early)};"
        "m.dropOffPage(page);moved.root=building;out.noFrameAsked=!frames.length;m.observeSize(box(building),()=>{});flush();"
        "Object.assign(out,{earlyGone:!watched.has(early),movedKept:watched.has(moved),otherKept:watched.has(other)});"
        "const late=box(page);m.observeSize(late,()=>{});flush();out.lateGone=!watched.has(late);"
        "console.log(JSON.stringify(out));")
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout.strip().splitlines()[-1]) == {
        'keptWhileBuilt': True, 'noFrameAsked': True, 'earlyGone': True, 'movedKept': True, 'otherKept': True, 'lateGone': True}


def test_a_kept_stop_never_keeps_its_box_alive(client_modules):
    """HEAP (live refresh memory): a stop function kept after its box left the page (a hook of a page left behind, such
    as the Schedule's scroll put-back or a fitted row) holds the box weakly, so it never keeps that page alive; called
    while the box lives, it still lets the box go."""
    loading = (client_modules / 'loading.js').as_uri()
    script = (
        "const frames=[];globalThis.requestAnimationFrame=f=>{frames.push(f);return frames.length;};"
        "const flush=()=>{while(frames.length)frames.shift()(0);};"
        "const watched=new Set();let report;globalThis.ResizeObserver=class{constructor(f){report=f;}"
        "observe(e){watched.add(new WeakRef(e));}unobserve(e){for(const r of watched)if(r.deref()===e)watched.delete(r);}};"
        f"const m=await import({json.dumps(loading)});"
        "const stops=[];const ref=(()=>{const box={isConnected:true};stops.push(m.observeSize(box,()=>{}));flush();"
        "box.isConnected=false;m.observeSize({isConnected:true},()=>{});flush();return new WeakRef(box);})();"
        "for(let i=0;i<5&&ref.deref();i++){await new Promise(setImmediate);gc();}"
        "const live={isConnected:true},calls=[];"
        "const stop=m.observeSize(live,()=>calls.push('first')),again=m.observeSize(live,()=>calls.push('second'));flush();"
        "const resize=n=>{report([{target:live,contentRect:{width:n,height:n}}]);flush();};"
        "resize(1);stops.forEach(s=>s());stop();resize(2);const afterFirstStop=[...calls];"
        "const observedAfterFirstStop=[...watched].some(r=>r.deref()===live);"
        "again();const observedAfterLastStop=[...watched].some(r=>r.deref()===live);resize(3);"
        "console.log(JSON.stringify({released:!ref.deref(),afterFirstStop,calls,observedAfterFirstStop,observedAfterLastStop}));")
    run = subprocess.run(['node', '--expose-gc', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout.strip().splitlines()[-1]) == {
        'released': True, 'afterFirstStop': ['first', 'second', 'second'], 'calls': ['first', 'second', 'second'],
        'observedAfterFirstStop': True, 'observedAfterLastStop': False}


def test_a_run_that_throws_never_skips_the_runs_after_it(client_modules):
    """A size run that throws (any box's) leaves every other run of that frame to run, on its own box and on the others,
    and its error is still raised. Before, the throw ended the frame: the runs after it never saw their size, and coming
    back to the size they last ran for was skipped as already seen (a grid's put-back after a collapse)."""
    loading = (client_modules / 'loading.js').as_uri()
    script = (
        "const frames=[];globalThis.requestAnimationFrame=f=>{frames.push(f);return frames.length;};"
        "let frameThrew=false;const flush=()=>{while(frames.length)try{frames.shift()(0);}catch{frameThrew=true;}};"
        "const raised=[];process.on('uncaughtException',e=>raised.push(e.message));"
        "let report;globalThis.ResizeObserver=class{constructor(f){report=f;}observe(){}unobserve(){}};"
        f"const m=await import({json.dumps(loading)});"
        "const a={isConnected:true},b={isConnected:true},calls=[];"
        "m.observeSize(a,()=>{throw new Error('broken run');});m.observeSize(a,()=>calls.push('a'));m.observeSize(b,()=>calls.push('b'));flush();"
        "report([{target:a,contentRect:{width:5,height:5}},{target:b,contentRect:{width:5,height:5}}]);flush();"
        "await new Promise(setImmediate);"
        "console.log(JSON.stringify({calls,raised,frameThrew}));")
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout.strip().splitlines()[-1]) == {'calls': ['a', 'b'], 'raised': ['broken run'], 'frameThrew': False}


def test_a_layout_read_sees_a_size_that_returns_before_the_next_frame(client_modules):
    loading = (client_modules / 'loading.js').as_uri()
    script = (
        "const frames=[];globalThis.requestAnimationFrame=f=>{frames.push(f);return frames.length;};"
        "const flush=()=>{while(frames.length)frames.shift()(0);};"
        "let report;globalThis.ResizeObserver=class{constructor(f){report=f;}observe(){}unobserve(){}};"
        f"const m=await import({json.dumps(loading)});"
        "const box={isConnected:true},calls=[];let height;"
        "const resize=n=>{height=n;report([{target:box,contentRect:{width:10,height}}]);};"
        "m.observeSize(box,()=>calls.push(['ordinary',height]));"
        "m.observeSize(box,()=>calls.push(['write',height]),()=>calls.push(['read',height]));"
        "resize(80);flush();resize(40);resize(80);const before=[...calls];flush();"
        "console.log(JSON.stringify({before,calls}));")
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    before = [['read', 80], ['ordinary', 80], ['write', 80], ['read', 40], ['read', 80]]
    # Back at the size they last ran for, both run again: the size between can have changed the box (a clamped scroll).
    assert json.loads(run.stdout) == {'before': before, 'calls': [*before, ['ordinary', 80], ['write', 80]]}


def test_a_size_that_comes_back_before_the_frame_runs_again_and_a_repeat_runs_once(client_modules):
    """Configuration's section list (app.ts revealConfigNav) taller then back before the frame (a reload's viewport): its
    scroll was clamped to the top while taller, so the run at the size it last ran for must bring the open item back
    into view. The same size reported again with no change between runs once."""
    loading = (client_modules / 'loading.js').as_uri()
    script = (
        "const frames=[];globalThis.requestAnimationFrame=f=>{frames.push(f);return frames.length;};"
        "const flush=()=>{while(frames.length)frames.shift()(0);};"
        "let report;globalThis.ResizeObserver=class{constructor(f){report=f;}observe(){}unobserve(){}};"
        f"const m=await import({json.dumps(loading)});"
        "const box={isConnected:true},calls=[];"
        "const resize=n=>report([{target:box,contentRect:{width:1440,height:n}}]);"
        "m.observeSize(box,(_,size)=>calls.push(size.height));"
        "resize(900);flush();resize(900);flush();resize(1200);resize(900);flush();resize(900);resize(900);flush();"
        "resize(1200);flush();resize(900);flush();"
        "console.log(JSON.stringify(calls));")
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == [900, 900, 1200, 900]
