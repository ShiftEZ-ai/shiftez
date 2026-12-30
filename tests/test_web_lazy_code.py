"""What each visitor downloads before anything is on screen: the static import graph of the page's script (start.ts) and
of the app it opens (app.ts), and how the code behind an import() comes (lazy.ts)."""
import json
import re
from pathlib import Path

from scripts.check_web_import_cycles import graph

from .test_client_app_fragments import node

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'


def test_boot_shell_defers_runtime_without_importing_signed_in_or_signed_out_helpers():
    """The first module remains a tiny routing boundary. Its helper code belongs to the lazy runtime entry."""
    shell = (SRC / 'start.ts').read_text(encoding='utf-8')
    assert "import {lazy} from './boot_lazy.js';" in shell
    assert "const runtime=lazy(()=>import('./start_runtime.js'));" in shell
    assert "import './app.js'" not in shell and "import './sign_in.js'" not in shell
    assert "import './brand.js'" not in shell and "from './api.js'" not in shell


def test_start_runtime_keeps_signed_out_signed_in_and_failure_routes():
    """The deferred runtime must retain every startup branch while the shell split changes only when it is loaded."""
    runtime = (SRC / 'start_runtime.ts').read_text(encoding='utf-8')
    for marker in (
        "if(e instanceof ApiError&&[401,403].includes(e.status))",
        "if(ownPage)void open();",
        "else if(runProviderRecoveryTab())endEarlyReads();",
        "else void (hasSessionCookie()?open():signIn());",
        "clearOfflineDuties();setBadge(0);",
        "signInFor({boot:card=>appInTime().then(m=>m.boot(card),appFailed),",
        "void Promise.resolve(early).then(v=>v||fetch('/api/branding'",
        "setTimeout(bundledLogos,Math.max(0,SLOW_AFTER-performance.now()));",
    ):
        assert marker in runtime, marker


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
    # start.ts is a dependency-free boot shell. The original startup behavior lives in start_runtime.ts and is loaded
    # after the shell has painted, so inspect that runtime entry for its signed-out/app static contract.
    signed_out, app = reached(edges, 'start_runtime'), reached(edges, 'app')
    assert 'sign_in' in signed_out
    assert signed_out.isdisjoint({'app', 'home', 'table_view', 'conditions', 'generated_tables'})
    assert len(signed_out) <= 40, sorted(signed_out)
    # Each of these opens from a press or a page of its own: page_code.ts and openers.ts.
    assert app.isdisjoint({
        'forms', 'leave_forms', 'bulk_change', 'rule_review', 'draft_impact', 'configuration_impact',
        'planner_week', 'planner_rules', 'planner_tools', 'schedule', 'schedule_grid', 'schedule_export', 'schedule_print', 'export_render', 'export_layout', 'print_presets',
        'fix_list', 'autoschedule_result', 'published_changes', 'issues', 'score_check',
        'rule_catalogue', 'rules_tree', 'rule_simplify', 'fairness', 'requests', 'governance', 'sheet', 'rotation_board',
        'person_profile', 'person_timeline', 'accounts', 'agent_access', 'feedback', 'notifications', 'staff_import',
        'settings_pages', 'autoschedule_settings', 'scheduling_groups', 'branding_settings', 'integrations',
        'wb_schedule', 'wb_page', 'wb_rules', 'wb_dims', 'schedule_two', 'schedule_layouts', 'schedule_year',
        'details_records', 'details_rules', 'platform_organisations',
        'events', 'receipts', 'email', 'email_settings', 'closures', 'monitor_connection', 'org_blueprints'})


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
