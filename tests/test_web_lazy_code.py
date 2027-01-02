"""What each visitor downloads before anything is on screen: the static import graph of the page's script (start.ts) and
of the app it opens (app.ts), and how the code behind an import() comes (lazy.ts)."""
import json
import re
from pathlib import Path

from scripts.check_web_import_cycles import graph

from .test_client_app_fragments import node

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'


def reached(edges, entry):
    seen, todo = set(), [entry]
    while todo:
        name = todo.pop()
        if name not in seen:
            seen.add(name)
            todo += edges[name]
    return seen


def test_the_sign_in_form_and_the_first_page_load_no_code_of_other_pages(client_modules):
    edges = graph(client_modules)
    signed_out, app = reached(edges, 'start'), reached(edges, 'app')
    assert 'sign_in' in signed_out
    assert 'score_check_report' not in reached(edges, 'score_check')
    assert signed_out.isdisjoint({'app', 'home', 'table_view', 'conditions', 'generated_tables'})
    assert len(signed_out) <= 40, sorted(signed_out)
    # Each of these opens from a press or a page of its own: page_code.ts and openers.ts.
    assert app.isdisjoint({
        'forms', 'leave_forms', 'bulk_change', 'rule_review', 'draft_impact', 'configuration_impact',
        'planner_week', 'planner_rules', 'planner_tools', 'schedule', 'schedule_grid', 'schedule_export', 'schedule_print', 'export_render', 'export_layout', 'print_presets',
        'fix_list', 'autoschedule_result', 'published_changes', 'issues', 'score_check', 'score_check_audit', 'score_check_report',
        'rule_catalogue', 'rules_tree', 'rule_simplify', 'fairness', 'requests', 'governance', 'sheet', 'rotation_board',
        'person_profile', 'person_timeline', 'accounts', 'agent_access', 'feedback', 'notifications', 'staff_import',
        'settings_pages', 'autoschedule_settings', 'scheduling_groups', 'branding_settings', 'integrations',
        'wb_schedule', 'wb_page', 'wb_rules', 'wb_dims', 'schedule_two', 'schedule_layouts', 'schedule_year',
        'details_records', 'details_rules', 'platform_organisations',
        'events', 'receipts', 'email', 'email_settings', 'closures', 'monitor_connection', 'org_blueprints', 'org_governance'})


def test_all_code_that_comes_later_comes_through_lazy():
    """Only lazy.ts knows a file that a release has taken away from a lost connection, and moves the page on."""
    plain = {path.name: found for path in SRC.glob('*.ts') if not path.name.startswith('generated')
             and (found := [line.strip() for line in path.read_text(encoding='utf-8').splitlines()
                            if re.search(r"(?<!typeof )(?<!:)\bimport\('", line) and 'lazy(' not in line])}
    assert not plain, plain


def test_code_that_does_not_come_is_asked_for_again_and_nobody_warms_on_a_saving_connection(client_modules):
    got = node(f"const base={json.dumps(client_modules.as_uri() + '/')};" + r"""
globalThis.window=globalThis;globalThis.addEventListener=()=>{};globalThis.dispatchEvent=()=>true;
globalThis.location={hash:'',href:'http://x/',reload(){}};globalThis.document={cookie:'',addEventListener(){},querySelector:()=>null,querySelectorAll:()=>[]};
const net={saveData:true,effectiveType:'4g'};Object.defineProperty(globalThis,'navigator',{value:{connection:net},configurable:true});
globalThis.requestIdleCallback=run=>setTimeout(run,0);
let pages=0;globalThis.fetch=async()=>{pages++;return new Response('<script type="module" src="/assets/'+'b'.repeat(64)+'/start.js">');};
const {lazy,warm}=await import(base+'lazy.js'),stale=await import(base+'stale_bundle.js'),wait=()=>new Promise(r=>setTimeout(r,30));
let asked=0,lost=true;
const code=lazy(async()=>{asked++;if(lost)throw new TypeError('Failed to fetch dynamically imported module');return {twice:n=>2*n};});
const twice=code.call('twice');
const failed=await twice(2).then(()=>null,e=>[e.code,e.status]);
lost=false;const came=await twice(2),now=twice(4);
// Pressed twice while its code comes: it opens once, for the record pressed last.
let arrives;const opened=[],slow=lazy(()=>new Promise(done=>{arrives=()=>done({form:id=>{opened.push(id);}});})),form=slow.opens('form');
form('first');form('last');arrives();await wait();
// Warming: one at a time, stopping at the first that does not come; nothing where data is saved.
const order=[],file=(name,ok=true)=>({ahead:async()=>{order.push(name);if(!ok)throw new TypeError('gone');}});
warm([file('saved')]);await wait();net.saveData=false;net.effectiveType='2g';warm([file('slow')]);await wait();net.effectiveType='4g';
warm([file('a'),file('b',false),file('c')]);await wait();
// A page opened meanwhile goes first.
let drawn;const page=new Promise(done=>{drawn=done;});warm([file('d')],()=>page);await wait();const waited=[...order];drawn();await wait();
console.log(JSON.stringify({failed,came,now,asked,pages,newer:stale.serverBuild===('b'.repeat(64)),waited,order,opened}));""")
    assert got == {'failed': ['READ_UNAVAILABLE', 0], 'came': 4, 'now': 8, 'asked': 2, 'pages': 1, 'newer': True,
                   'waited': ['a', 'b'], 'order': ['a', 'b', 'd'], 'opened': ['last']}


def test_idle_imports_recheck_the_session_and_connection_after_each_draw(client_modules):
    got = node(f"const base={json.dumps(client_modules.as_uri() + '/')};" + r"""
globalThis.window=globalThis;globalThis.addEventListener=()=>{};globalThis.dispatchEvent=()=>true;
globalThis.location={hash:'',href:'http://x/'};
globalThis.document={cookie:'',addEventListener(){},querySelector:()=>null,querySelectorAll:()=>[]};
const net={};Object.defineProperty(globalThis,'navigator',{value:{connection:net},configurable:true});
const {lazy,warm}=await import(base+'lazy.js'),{clearSessionState}=await import(base+'api.js');
const timer=setTimeout,queue=[],enqueue=run=>queue.push(run),settle=()=>new Promise(done=>setImmediate(done));
async function drain(){while(queue.length){queue.shift()();await settle();}}
const results=[];
for(const idle of [true,false])for(const size of [1,8,257])for(const change of ['reset','save','2g','slow-2g']){
  if(idle)globalThis.requestIdleCallback=enqueue;
  else{delete globalThis.requestIdleCallback;globalThis.setTimeout=enqueue;}
  net.saveData=false;net.effectiveType='3g';
  let started=0,finish;
  const files=Array.from({length:size},(_,i)=>lazy(async()=>{started++;return {open:()=>i};}));
  // On longer queues let one file arrive, then hold the next draw until conditions change.
  const first=size===1?0:1,page=new Promise((ok,fail)=>{finish=idle?ok:fail;});
  warm(files,()=>started<first?Promise.resolve():page);
  await drain();
  const held=started;
  if(change==='reset')clearSessionState();
  else if(change==='save')net.saveData=true;
  else net.effectiveType=change;
  finish();await settle();await drain();globalThis.setTimeout=timer;
  const obsolete=started-first,opened=await files[first].opens('open')();
  results.push({idle,size,change,held,obsolete,opened,started});
}
// On reconnect, an explicit load can still join an import started before a reset.
net.effectiveType='3g';globalThis.requestIdleCallback=enqueue;
let arrive,requests=0;
const pending=lazy(()=>new Promise(done=>{requests++;arrive=done;}));
warm([pending]);await drain();const inFlight=requests;clearSessionState();
const joined=pending.load();arrive({name:'ready'});await joined;await drain();
// A fresh queue on 3G still runs after a failed draw. A failed import waits for a real press to retry.
let attempts=0;
const retry=lazy(async()=>{if(++attempts===1)throw new TypeError('lost');return {open:()=>42};});
warm([retry],()=>Promise.reject(new Error('draw')));await drain();
console.log(JSON.stringify({results,inFlight,requests,joined:pending.now().name,before:attempts,opened:await retry.opens('open')(),attempts}));""")
    results = got.pop('results')
    assert len(results) == 24
    for row in results:
        first = 0 if row['size'] == 1 else 1
        assert (row['held'], row['obsolete'], row['opened'], row['started']) == (first, 0, first, first + 1), row
    assert got == {'inFlight': 1, 'requests': 1, 'joined': 'ready', 'before': 1, 'opened': 42, 'attempts': 2}


def test_what_a_page_uses_at_once_is_never_a_promise(client_modules):
    """A page's own functions (page_code.ts `on`) give their value once the page's code is here, and throw before."""
    got = node(f"const base={json.dumps(client_modules.as_uri() + '/')};" + r"""
globalThis.location={hash:'',href:'http://x/',reload(){}};globalThis.document={cookie:'',addEventListener(){},querySelector:()=>null,querySelectorAll:()=>[]};
const {lazy}=await import(base+'lazy.js'),code=lazy(async()=>({words:()=>'Everyone'})),words=code.on('words');
let early='';try{early='Applies to '+words();}catch(e){early=e.message;}
await code.load();console.log(JSON.stringify([early,'Applies to '+words()]));process.exit(0);""")
    assert got == ['words ran before its code was loaded', 'Applies to Everyone']


def test_a_panel_opened_by_code_that_comes_late_knows_the_button_it_was_opened_from(client_modules):
    """The button is disabled while its code comes and so loses the focus: the panel keeps its "Back to …" all the same."""
    got = node(f"const base={json.dumps(client_modules.as_uri() + '/')};" + r"""
const body={},pressed={isConnected:true},elsewhere={isConnected:true,getClientRects:()=>[1],closest:()=>null};
globalThis.location={hash:'',href:'http://x/'};
globalThis.document={activeElement:pressed,body,cookie:'',addEventListener(){},querySelector:()=>null,querySelectorAll:()=>[]};
const {lazy}=await import(base+'lazy.js'),{pressedFrom}=await import(base+'dom.js'),name=n=>n===pressed?'pressed':n===body?'body':'elsewhere';
const seen=[];
for(const now of [body,elsewhere]){
  let arrive;document.activeElement=pressed;
  const opening=lazy(()=>new Promise(done=>{arrive=()=>done({panel:()=>{seen.push(name(pressedFrom()));}});})).opens('panel')();
  document.activeElement=now;arrive();await opening;seen.push(name(pressedFrom()));
}
console.log(JSON.stringify(seen));process.exit(0);""")
    assert got == ['pressed', 'body', 'elsewhere', 'elsewhere']


def test_extracted_screen_and_dialog_loaders_attach_their_stylesheets_once(client_modules):
    """On-demand stylesheets (fairness, feedback, export_print, bulk_sheet, score_check_audit) load once through
    lazy.ts loadStyle before their page or dialog module resolves."""
    from .test_client_read_recovery import run as run_dom

    run_dom(client_modules, """
const links=[];
document.head={append:link=>{links.push(link);queueMicrotask(()=>link.dispatchEvent(new Event('load')));}};
const {insightsCode,exportCode,scoreCheckCode}=await mod('page_code.js');
const {feedbackForm}=await mod('feedback_open.js');
const {bulkChanges,sheetCode}=await mod('openers.js');
assert.equal(links.length,0);
await Promise.all([insightsCode.load(),feedbackForm.load(),exportCode.load(),bulkChanges.load(),sheetCode.load(),scoreCheckCode.load()]);
const names=links.map(l=>new URL(l.href).pathname.split('/').pop()).sort();
assert.deepEqual(names,['bulk_sheet.css','export_print.css','fairness.css','feedback.css','score_check_audit.css']);
// Loading again reuses the cached sheet promises and never appends duplicate <link> elements.
await Promise.all([insightsCode.load(),feedbackForm.load(),exportCode.load(),bulkChanges.load(),sheetCode.load(),scoreCheckCode.load()]);
assert.equal(links.length,5);
""")


def test_shared_selectors_stay_in_app_css_and_not_stranded_in_lazy_stylesheets():
    """Shared rules used by screens or helpers that do not load an extracted lazy stylesheet must stay in app.css."""
    assets = SRC.parent / 'public/assets'
    app_css = (assets / 'app.css').read_text(encoding='utf-8')
    lazy_files = ('bulk_sheet.css', 'feedback.css', 'score_check_audit.css', 'fairness.css', 'export_print.css')
    lazy_css = {name: (assets / name).read_text(encoding='utf-8') for name in lazy_files}

    shared_selectors = (
        # bulk_sheet.css callers outside bulkChanges / sheetCode (bulk.ts, closure_proposal.ts, openers.ts, requests.ts, bulk_rule.ts)
        '.bulk-paste-count{',
        '.bulk-paste-list{',
        '.bulk-paste-none{',
        '.bulk-condition-pop{',
        '.bulk-condition-count{',
        '.bulk-tiles{',
        '.bulk-tile{',
        '.bulk-staged-note{',
        '.bulk-foot{',
        '.bulk-sheet{',
        '.bulk-sheet-impact{',
        '.bulk-numbers{',
        # feedback.css callers outside feedbackForm (dom.ts, sign_in_config.ts)
        '.notice .notice-report{',
        '.sign-in-link-issuer code{',
        '@media (max-width:720px){.sign-in-link{',
        # score_check_audit.css callers outside scoreCheckCode (ai_provider.ts)
        '.ai-key .icon{',
        '.ai-name{',
        # fairness.css callers outside insightsCode (planner_tools.ts, dom.ts, change_effect.ts cascade)
        '.fx-compare{',
        '.fx-delta{',
        '.fx-delta.up{',
        '.fx-more{',
        '@media (max-width:600px){.view-legend .lg-act{',
    )
    missing_from_app = [sel for sel in shared_selectors if sel not in app_css]
    assert not missing_from_app, f'Shared selectors missing from app.css: {missing_from_app}'

    stranded = [
        (name, sel)
        for name, css in lazy_css.items()
        for sel in shared_selectors
        if sel in css
    ]
    assert not stranded, f'Shared selectors stranded in lazy stylesheets: {stranded}'

    # Also verify cascade order for .fx-more: its heading rule in app.css stays before change_effect's .fx-rest,.fx-more rule.
    assert app_css.index('.fx-more{') < app_css.index('.fx-rest,.fx-more{')
