"""A Rules list reload sends its own reads in the burst beside the lists, not in waves after them (scale: 4–5 serial
waves made a 150-person reload take about 6 s). The real compiled rule_catalogue.ts page runs in Node with a small fake
DOM; fetch holds every request until the test answers the whole burst, so each request's wave is the number of bursts
answered before it was sent. The boot steps are app.ts boot()'s, in its order: the account, then the lists and the live
baseline (and readRulesAhead for a Rules list address), then the page's draw."""
import json
import re
import subprocess

from .test_client_menu_keep import SELECTORS
from .test_client_reach_list_repaint import CLONE
from .test_client_refused_list import list_loader
from .test_client_toast_save import FAKE_DOM

CLIENT_DAY = '2026-11-20'
RULES = ['/api/policies/capabilities', '/api/catalogues?active_only=true&include=services&include=locations&include=assignment_types',
         '/api/rules/catalogue?version=2&include_hidden=true', '/api/table-views?table=rule-tree',
         '/api/rules/catalogue/conversions?include_history=true', '/api/organisation/compliance-floors']


def reload(client_modules, server_day, ahead=True, floors_status=200):
    """The waves of one Rules list reload: {wave: [paths sent in it]}; without `ahead`, of opening it from another page."""
    modules = {name: (client_modules / f'{name}.js').as_uri() for name in ('api', 'dom', 'rule_catalogue')}
    script = FAKE_DOM + SELECTORS + CLONE + r"""
const storage=new Map();
globalThis.localStorage={getItem:key=>storage.get(key)??null,setItem:(key,value)=>storage.set(key,value),removeItem:key=>storage.delete(key)};
globalThis.sessionStorage=globalThis.localStorage;
globalThis.getComputedStyle=()=>({getPropertyValue:()=>''});globalThis.ResizeObserver=class{observe(){}disconnect(){}};
// What the Rules list's toolbar reads beyond the fake DOM: attributes the browser reflects as properties.
globalThis.HTMLButtonElement=N;globalThis.HTMLInputElement=N;
for(const k of ['placeholder'])Object.defineProperty(N.prototype,k,{get(){return this.attrs[k]??'';},set(v){this.attrs[k]=String(v);}});
// The department's today on this client is fixed (UTC zone); the server's catalogue answers DAY.
const FIXED=Date.UTC(2026,10,20,12),RealDate=Date;globalThis.Date=class extends RealDate{constructor(...a){super(...(a.length?a:[FIXED]));}static now(){return FIXED;}};
const DAY='""" + server_day + r"""';
const FLOORS_STATUS=""" + str(floors_status) + r""";
// Every request waits for the burst it belongs to; answer() answers all that are waiting: one wave.
let wave=1,waiting=[];const sent=[];
const reply=p=>p.startsWith('/api/me')?{identity_id:'i1',roles:['coordinator'],catalogue_version:2,
    organisation:{week_start:0,timezone:'UTC'},department:{id:'d1',display_settings:{rule_catalogue:true}}}
  :p.startsWith('/api/rules/catalogue/conversions')?{records:[]}
  :p.startsWith('/api/rules/catalogue')?{entries:[],families:[],day:DAY,catalogue_version:2,attention:[]}
  :p.startsWith('/api/rules-explained')?{questions:[],conflicts:[],people:null}
  :p.startsWith('/api/table-views')?{views:[]}
  :p.startsWith('/api/catalogues?active_only')?{services:[],locations:[],assignment_types:[]}
  :p.startsWith('/api/catalogues')?{people:[{id:'p1'}],_versions:{people:'1'}}:{};
globalThis.fetch=async(path)=>{const p=String(path);sent.push({p,wave});await new Promise(r=>waiting.push(r));
  const status=p==='/api/organisation/compliance-floors'?FLOORS_STATUS:200;
  const body=status>=400?{error:{code:'FORBIDDEN',message:'Not allowed'}}:reply(p);
  return new Response(JSON.stringify(body),{status,headers:{'Content-Type':'application/json'}});};
const settle=()=>new Promise(r=>setTimeout(r,20));
const answer=async()=>{await settle();const now=waiting;waiting=[];wave++;now.forEach(r=>r());await settle();};
const api=await import(""" + json.dumps(modules['api']) + r"""),dom=await import(""" + json.dumps(modules['dom']) + r""");
const rc=await import(""" + json.dumps(modules['rule_catalogue']) + r""");
// 1. The account.
const accountRead=api.request('/api/me');await answer();const account=await accountRead;dom.setWeekStart(0,'UTC');
const {hasAccess,grants,CAPABILITY}=dom,{background,notReadable}=api;
""" + list_loader((client_modules / 'app.js').read_text(encoding='utf-8')) + r"""
me=account;api.beginFirstReads();
const ctx={me:account,catalogues:{people:[],policies:[],exceptions:[]},permits:(...k)=>k.some(x=>dom.hasAccess(account.roles,x)),
  refresh:async()=>{},navigate(){},ready:async()=>{}};
// 2. The lists and the live baseline; a Rules list address starts its own reads beside them (absent before the fix).
const ahead=""" + ("rc.readRulesAhead?.(ctx)" if ahead else "undefined") + r""";
const lists=loadLists(true);api.background('/api/leave-types');api.background('/api/pulse');
await answer();await lists;
// 3. The page draws (a new page: the reads of the one left are aborted first), answering whatever it still asks.
api.leavePage();const target=document.createElement('div');body.append(target);
let done=false;rc.ruleCataloguePage(ctx,target,{parts:[],openTag(){},navigate(){},ahead}).then(()=>{done=true;},e=>{done=e;});
for(let i=0;i<8&&done!==true;i++){await settle();if(waiting.length)await answer();if(done&&done!==true)throw done;}
await settle();if(waiting.length)await answer();
api.endFirstReads(me,'#rules');
const remembered=JSON.parse(localStorage.getItem('rota.first-reads')).reads['#rules'];
console.log(JSON.stringify({done,sent,remembered}));process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stdout[-2000:] + out.stderr[-4000:]
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got['done'] is True
    assert '/api/catalogues?people_scope=department' in got['remembered']
    assert '/api/directory' not in got['remembered']
    waves = {}
    for r in got['sent']:
        waves.setdefault(r['wave'], []).append(r['p'])
    return waves


def sent_in(waves, path):
    return [wave for wave, paths in sorted(waves.items()) for p in paths if p == path]


def test_a_rules_reload_reads_the_rules_beside_the_lists_and_each_read_once(client_modules):
    waves = reload(client_modules, CLIENT_DAY)
    # Every read the Rules list makes is sent once, in the burst beside the lists (wave 2); none waits for another.
    for path in [*RULES, f'/api/rules-explained?group_by=question&at={CLIENT_DAY}']:
        assert sent_in(waves, path) == [2], (path, waves)
    assert sent_in(waves, '/api/catalogues?people_scope=department') == [2], waves
    assert not sent_in(waves, '/api/directory'), waves
    assert sorted(waves) == [1, 2], waves


def test_opening_rules_from_another_page_sends_its_reads_together(client_modules):
    """No boot reads to take: the questions and the simplifications start beside the catalogue, not after it."""
    waves = reload(client_modules, CLIENT_DAY, ahead=False)
    for path in [*RULES, f'/api/rules-explained?group_by=question&at={CLIENT_DAY}']:
        assert sent_in(waves, path) == [3], (path, waves)
    assert sorted(waves) == [1, 2, 3], waves


def test_a_catalogue_answering_another_day_still_draws_that_days_questions(client_modules):
    """Midnight between the client and the server: the questions shown are the catalogue's day, as before."""
    waves = reload(client_modules, '2026-11-21')
    assert sent_in(waves, '/api/rules-explained?group_by=question&at=2026-11-21') == [3], waves
    for path in RULES:
        assert sent_in(waves, path) == [2], (path, waves)


def test_refused_organisation_floors_read_does_not_block_or_retry_in_a_later_wave(client_modules):
    """A 403 on organisation compliance floors stays quiet and never triggers a second waterfall read."""
    ahead_waves = reload(client_modules, CLIENT_DAY, ahead=True, floors_status=403)
    assert sent_in(ahead_waves, '/api/organisation/compliance-floors') == [2], ahead_waves
    assert sorted(ahead_waves) == [1, 2], ahead_waves
    nav_waves = reload(client_modules, CLIENT_DAY, ahead=False, floors_status=403)
    assert sent_in(nav_waves, '/api/organisation/compliance-floors') == [3], nav_waves
    assert sorted(nav_waves) == [1, 2, 3], nav_waves


def test_boot_starts_the_rules_reads_before_it_waits_for_the_lists(client_modules):
    """app.ts wires it: boot starts readRulesAhead beside the lists (not after them), and the next draw takes it."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    boot = re.findall(r'\nasync function boot\(card, shown\) \{(.*?)\n\}', source, re.S)
    assert len(boot) == 1
    start, lists = boot[0].find('readRulesAhead(ctx())'), boot[0].find('await Promise.all([lists')
    assert 0 <= start < lists, (start, lists)
    assert len(re.findall(r'ahead: rulesRead\b', source)) == 1


def held_styles(client_modules):
    from .test_client_rules_workbench_perf import PREAMBLE

    return PREAMBLE + f"""
const moduleOf=name=>import(new URL(name+'.js',{json.dumps(client_modules.as_uri() + '/')}));
const media={{matches:false,addEventListener(){{}}}};
globalThis.matchMedia=()=>media;
document.head=new N('head');
document.createComment=text=>new N('#comment',text);
const sent=[],adopt=document.head._adopt.bind(document.head);
document.head._adopt=n=>{{if(n.rel==='stylesheet')sent.push(n);return adopt(n);}};
const name=n=>n.href.split('/').at(-1),tick=()=>new Promise(setImmediate);
const {{workbenchOn,rulesStyles,scheduleStyles}}=await moduleOf('wb_switch');
"""


def test_schedule_and_rules_share_the_first_sheet_and_retry_in_place(client_modules):
    from .test_client_app_fragments import node

    got = node(held_styles(client_modules) + r"""
const schedule=scheduleStyles(),early=sent.map(name);
const both=Promise.allSettled([schedule,rulesStyles()]);
const first=sent.map(name);
for(const link of sent)link.dispatchEvent(new Event(['workbench.css','load_bar.css'].includes(name(link))?'error':'load'));
const results=(await both).map(r=>r.status);
let ready=false;
const rules=rulesStyles(),retry=scheduleStyles().then(()=>{ready=true;});
const late=sent.slice(first.length);
late[0].dispatchEvent(new Event('load'));
await rules;await tick();
const waiting=!ready;
late[1].dispatchEvent(new Event('load'));
await retry;
console.log(JSON.stringify({early,first,results,late:late.map(name),waiting,order:document.head.children.map(name)}));
process.exit(0);
""")
    schedule = ['workbench.css', 'raised_marks.css', 'load_bar.css', 'wb_schedule.css']
    both = [*schedule, 'wb_rules.css']
    assert got == {'early': schedule, 'first': both, 'results': ['rejected', 'rejected'],
                   'late': ['workbench.css', 'load_bar.css'], 'waiting': True, 'order': both}


def test_rules_styles_start_with_the_lists_and_gate_the_first_draw(client_modules):
    """Run boot's request burst and the real workbench with the lists, styles and saved views held separately."""
    from .test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    look = cut(source, r'\n(const lookOf = .*?\nconst lookCode = .*?;)\n')
    eligible = cut(source, r'\n(const rulesListFirst = [^\n]+;)\n')
    burst = cut(source, r'(const lists = loadCatalogues\(.*?await Promise.all\(\[lists, baseline\]\);)')
    setup = held_styles(client_modules) + f"""
const {{rulesLook}}=await moduleOf('page_code');
(await moduleOf('table_view')).setTableAccount('user','dept');
{look}
async function start(held,{{view='rules',query='look=new',permit=true,catalogue=true,phone=false}}={{}}){{
  media.matches=phone;
  const routeParts=[],routeQuery=new URLSearchParams(query),allowed=()=>permit,ruleCatalogueOn=()=>catalogue,
    phoneLite=()=>phone,fitsPhone=()=>false,readRulesAhead=async()=>({{}}),ctx=()=>({{}}),
    loadCatalogues=()=>held,leave=null,needsDeferredCatalogues=()=>true,readAhead=()=>{{}},
    readTableViewsAhead=()=>{{}},onDesk=()=>false,billingAccount=()=>false,account={{}},background=async()=>({{}}),
    stale=()=>false,noticeNewVersion=()=>{{}},pageReadsAhead=()=>{{}};
  let rulesAhead,seenActivity,seenAt,lastPoll;
  {eligible}
  {burst}
}}
"""
    for fail in ('', 'workbench.css', 'wb_rules.css'):
        got = node(setup + f'const fail={json.dumps(fail)};\n' + r"""
// Leave the success case cold. Also exercise idle warmup and ineligible boots before each retry case.
if(fail){
  await Promise.all(lookCode('rules').map(m=>m.ahead()));
  for(const opts of [{view:'home'},{permit:false},{catalogue:false},{phone:true},{query:'look=today'},{query:'source=x&look=new'}])
    await start(Promise.resolve(),opts);
}
const excluded=sent.map(name),lists=Promise.withResolvers(),views=Promise.withResolvers();
const boot=start(lists.promise);
await tick();
const early=sent.map(name);
if(fail)for(const link of sent)link.dispatchEvent(new Event(name(link)===fail?'error':'load'));
await tick();  // a failed speculative load must already have a rejection handler
lists.resolve();await boot;
const reads=[];
globalThis.fetch=async path=>{
  reads.push(path);
  if(path.startsWith('/api/table-views')){await views.promise;return Response.json({views:[]});}
  if(path.startsWith('/api/rules/catalogue?'))return Response.json({entries:[],families:[],day:'2026-11-20',catalogue_version:2,attention:[]});
  if(path.startsWith('/api/rules-explained'))return Response.json({questions:[],conflicts:[],people:null});
  return Response.json({});
};
location.hash='#rules?view=table';
const ctx={me:{identity_id:'user',department:{id:'dept'},organisation:{timezone:'UTC'},catalogue_version:2},
  catalogues:{people:[],policies:[],exceptions:[]},permits:()=>false};
const target=new N('div');body.append(target);
const page=(await rulesLook.load()).rulesPage(ctx,target,{parts:[],openTag(){},navigate(){}});
await tick();
const order=document.head.children.map(name),late=sent.slice(early.length).map(name);
// Hold just the failed sheet's replacement, or just the saved view in the cold case.
const load=()=>sent.slice(fail?early.length:0).forEach(n=>n.dispatchEvent(new Event('load')));
if(fail)views.resolve();else load();
await tick();
const waiting=reads.slice();
if(fail)load();else views.resolve();
await page;
console.log(JSON.stringify({excluded,early,late,order,waiting,layout:target.querySelector('.wr')?.dataset.layout}));
process.exit(0);
""")
        sheets = ['workbench.css', 'wb_rules.css']
        assert got == {'excluded': [], 'early': sheets, 'late': [fail] if fail else [], 'order': sheets,
                       'waiting': ['/api/table-views?table=rule-tree'], 'layout': 'table'}
