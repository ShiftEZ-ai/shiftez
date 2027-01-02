"""Compiled client regression tests for #5474:
1. Opening three rules on the new Rules page issues 0 POST /api/rules/catalogue/{id}/check requests.
2. Switching rules mid-edit cancels pending 300ms timers and aborts in-flight /check requests
   (while shared checkLines requests stay alive until every waiting caller aborts).
"""
import json
import subprocess

from .client_clock import RUNNING_CLOCK
from .test_client_menu_keep import SELECTORS
from .test_client_reach_list_repaint import CLONE
from .test_client_toast_save import FAKE_DOM

PREAMBLE = FAKE_DOM + SELECTORS + CLONE + r"""
globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};
globalThis.sessionStorage=globalThis.localStorage;
globalThis.getComputedStyle=()=>({getPropertyValue:()=>'',direction:'ltr'});
globalThis.CSS={escape:s=>String(s)};
globalThis.ResizeObserver=class{observe(){}unobserve(){}disconnect(){}};
globalThis.matchMedia=()=>({matches:false,addEventListener(){},removeEventListener(){}});
globalThis.addEventListener=()=>{};
globalThis.removeEventListener=()=>{};
globalThis.location={hash:'#rules'};
globalThis.history={replaceState(_s,_t,u){globalThis.location.hash=String(u);},pushState(_s,_t,u){globalThis.location.hash=String(u);}};
globalThis.HTMLButtonElement=N;globalThis.HTMLInputElement=N;globalThis.HTMLSelectElement=N;globalThis.HTMLTextAreaElement=N;
for(const k of ['placeholder','rel','href','type','value','name'])if(!(k in N.prototype))Object.defineProperty(N.prototype,k,{get(){return this.attrs[k]??'';},set(v){this.attrs[k]=String(v);}});
if(!('isConnected' in N.prototype))Object.defineProperty(N.prototype,'isConnected',{get(){let cur=this;while(cur){if(cur===body||cur===document.head)return true;cur=cur.parentElement;}return false;}});
if(!('scrollTop' in N.prototype))Object.defineProperty(N.prototype,'scrollTop',{get(){return this._st||0;},set(v){this._st=v;}});
if(!('tabIndex' in N.prototype))Object.defineProperty(N.prototype,'tabIndex',{get(){return this._ti??0;},set(v){this._ti=v;}});
N.prototype.scrollIntoView=()=>{};
N.prototype.focus=()=>{};
N.prototype.setPointerCapture=()=>{};
document.head=new N('head');
const origHeadAppend=document.head.append.bind(document.head);
document.head.append=(...nodes)=>{origHeadAppend(...nodes);for(const n of nodes)if(n&&n.tagName==='LINK')queueMicrotask(()=>n.dispatchEvent(new Event('load')));};
document.createElementNS=(_ns,tag)=>new N(tag);
window.setTimeout=setTimeout;
window.clearTimeout=clearTimeout;
window.addEventListener=()=>{};
window.removeEventListener=()=>{};
const wait=ms=>new Promise(r=>setTimeout(r,ms));
"""


def _run_node(client_modules, body: str):
    names = ('api', 'dom', 'rule_catalogue', 'wb_rules', 'wb_rules_sheet', 'wb_rules_lines', 'generated_tables', 'wb_tabs')
    modules = {name: (client_modules / f'{name}.js').as_uri() for name in names}
    script = (
        PREAMBLE
        + f"const api=await import({json.dumps(modules['api'])});\n"
        + f"const dom=await import({json.dumps(modules['dom'])});\n"
        + f"const rc=await import({json.dumps(modules['rule_catalogue'])});\n"
        + f"const wb=await import({json.dumps(modules['wb_rules'])});\n"
        + f"const sheet=await import({json.dumps(modules['wb_rules_sheet'])});\n"
        + f"const tools=await import({json.dumps(modules['wb_tabs'])});\n"
        + f"const gen=await import({json.dumps(modules['generated_tables'])});\n"
        + "dom.setWeekStart(0,'UTC');\n"
        + body
        + "\nprocess.exit(0);\n"
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stdout[-2000:] + out.stderr[-4000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_opening_three_rules_on_new_rules_page_sends_zero_check_requests(client_modules):
    """Opening the new Rules page and viewing three rules in sequence issues 0 POST /check calls."""
    got = _run_node(
        client_modules,
        r"""
        const ids=['workload_limit','people_per_session','team_leads'];
        const entries=ids.map((id,i)=>{
          const tmpl=gen.RULE_CATALOGUE_V2.find(e=>e.id===id);
          const lineId=`line-${id}`;
          const numKey=id==='workload_limit'?'max':'min';
          return {
            ...tmpl,
            catalogue_version:2,
            rule:{id:`pol-${i+1}`,revision:1,status:'active',definition:{rule:{kind:'catalogue',id,catalogue_version:2,on:true,settings:{},lines:[
              {id:lineId,who:null,where:null,numbers:{[numKey]:{value:2,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6],settings:{}},
            ]}}},
            proposed:null,
            applied_strengths:{[lineId]:{[numKey]:['mandatory']}},
            line_specificity:{[lineId]:1},
            line_validity:{[lineId]:{effective:'active',starts_on:null,ends_on:null}},
            reach:{[lineId]:4},people:4,overlaps:0,line_overlaps:{},line_replaces:{},inherited:{},warnings:[],
          };
        });
        const checks=[];
        globalThis.fetch=async(path,opts)=>{
          const p=String(path);
          if(p.endsWith('/check')&&opts?.method==='POST'){
            checks.push({path:p,body:JSON.parse(String(opts.body||'{}'))});
            return new Response(JSON.stringify({duplicates:[],overlaps:[],warnings:[],issues:[],lines:[],line_replaces:{},line_specificity:{},inherited:{}}),
              {status:200,headers:{'Content-Type':'application/json'}});
          }
          if(p.startsWith('/api/rules/catalogue?')){
            return new Response(JSON.stringify({
              families:[...new Map(entries.map(e=>[e.family,{id:e.family,name:e.family}])).values()],
              entries,day:'2026-11-20',catalogue_version:2,attention:[],rule_notices:[],
            }),{status:200,headers:{'Content-Type':'application/json'}});
          }
          if(p.startsWith('/api/rules-explained'))return new Response(JSON.stringify({at:'2026-11-20',groups:[],rules:[],conflicts:[]}),{status:200});
          if(p.startsWith('/api/table-views'))return new Response(JSON.stringify({views:[]}),{status:200});
          if(p.startsWith('/api/rules/catalogue/conversions'))return new Response(JSON.stringify({records:[]}),{status:200});
          if(p.startsWith('/api/policies/capabilities'))return new Response(JSON.stringify({definition_schema:{properties:{rule:{discriminator:{mapping:{}}}}},$defs:{}}),{status:200});
          if(p.startsWith('/api/catalogues'))return new Response(JSON.stringify({services:[],locations:[],assignment_types:[]}),{status:200});
          return new Response(JSON.stringify({}),{status:200});
        };
        const ctx={
          me:{identity_id:'id-1',roles:['coordinator'],catalogue_version:2,
            organisation:{id:'org-1',week_start:0,timezone:'UTC'},
            department:{id:'dept-1',display_settings:{rule_catalogue:true}}},
          catalogues:{people:[],policies:[],exceptions:[],services:[],locations:[],assignment_types:[],categories:[],tags:[],memberships:[]},
          permits:(...k)=>k.some(x=>dom.hasAccess(['coordinator'],x)),
          refresh:async()=>{},navigate(){},ready:async()=>{},
        };
        const target=document.createElement('div');body.replaceChildren(target);
        await wb.rulesPage(ctx,target,{parts:[],openTag(){},navigate(){}});
        await wait(420);
        const visited=[];
        const currentRule=()=>target.querySelector('.wr-item[aria-current="true"]')?.getAttribute('data-rule')||null;
        visited.push(currentRule());
        for(const id of ids){
          if(currentRule()===id)continue;
          const btn=target.querySelector(`.wr-item[data-rule="${id}"]`);
          btn.dispatchEvent(new Event('click'));
          await wait(420);
          visited.push(currentRule());
        }
        console.log(JSON.stringify({visited,checkCount:checks.length,checkPaths:checks.map(c=>c.path)}));
        """,
    )
    assert len(set(got['visited'])) == 3, got
    assert got['checkCount'] == 0, f"Expected 0 POST /check calls on read-only open/switch, got {got}"


def test_switching_rules_cancels_pending_and_aborts_inflight_check(client_modules):
    """Switching rules cancels a pending 300ms edit check timer and aborts an in-flight /check fetch,
    while shared checkLines requests stay alive until every waiter aborts."""
    got = _run_node(
        client_modules,
        r"""
        const ids=['workload_limit','people_per_session'];
        const entries=ids.map((id,i)=>{
          const tmpl=gen.RULE_CATALOGUE_V2.find(e=>e.id===id);
          const lineId=`line-${id}`;
          const numKey=id==='workload_limit'?'max':'min';
          return {
            ...tmpl,
            catalogue_version:2,
            rule:{id:`pol-${i+1}`,revision:1,status:'active',definition:{rule:{kind:'catalogue',id,catalogue_version:2,on:true,settings:{},lines:[
              {id:lineId,who:null,where:null,numbers:{[numKey]:{value:2,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6],settings:{}},
            ]}}},
            proposed:null,
            applied_strengths:{[lineId]:{[numKey]:['mandatory']}},
            line_specificity:{[lineId]:1},
            line_validity:{[lineId]:{effective:'active',starts_on:null,ends_on:null}},
            reach:{[lineId]:4},people:4,overlaps:0,line_overlaps:{},line_replaces:{},inherited:{},warnings:[],
          };
        });
        const heldChecks=[];
        globalThis.fetch=(path,opts)=>{
          const p=String(path);
          if(p.endsWith('/check')&&opts?.method==='POST'){
            return new Promise((resolve,reject)=>{
              const rec={path:p,body:JSON.parse(String(opts.body||'{}')),aborted:false,resolve:()=>resolve(new Response(JSON.stringify({
                duplicates:[],overlaps:[],warnings:[],issues:[],lines:[],line_replaces:{},line_specificity:{},inherited:{},
              }),{status:200,headers:{'Content-Type':'application/json'}}))};
              heldChecks.push(rec);
              const onAbort=()=>{rec.aborted=true;reject(new DOMException('Aborted','AbortError'));};
              if(opts?.signal){
                if(opts.signal.aborted){onAbort();return;}
                opts.signal.addEventListener('abort',onAbort,{once:true});
              }
            });
          }
          if(p.startsWith('/api/rules/catalogue?')){
            return Promise.resolve(new Response(JSON.stringify({
              families:[...new Map(entries.map(e=>[e.family,{id:e.family,name:e.family}])).values()],
              entries,day:'2026-11-20',catalogue_version:2,attention:[],rule_notices:[],
            }),{status:200,headers:{'Content-Type':'application/json'}}));
          }
          if(p.startsWith('/api/rules-explained'))return Promise.resolve(new Response(JSON.stringify({at:'2026-11-20',groups:[],rules:[],conflicts:[]}),{status:200}));
          if(p.startsWith('/api/table-views'))return Promise.resolve(new Response(JSON.stringify({views:[]}),{status:200}));
          if(p.startsWith('/api/rules/catalogue/conversions'))return Promise.resolve(new Response(JSON.stringify({records:[]}),{status:200}));
          if(p.startsWith('/api/policies/capabilities'))return Promise.resolve(new Response(JSON.stringify({definition_schema:{properties:{rule:{discriminator:{mapping:{}}}}},$defs:{}}),{status:200}));
          if(p.startsWith('/api/catalogues'))return Promise.resolve(new Response(JSON.stringify({services:[],locations:[],assignment_types:[]}),{status:200}));
          return Promise.resolve(new Response(JSON.stringify({}),{status:200}));
        };
        const ctx={
          me:{identity_id:'id-1',roles:['coordinator'],catalogue_version:2,
            organisation:{id:'org-1',week_start:0,timezone:'UTC'},
            department:{id:'dept-1',display_settings:{rule_catalogue:true}}},
          catalogues:{people:[],policies:[],exceptions:[],services:[],locations:[],assignment_types:[],categories:[],tags:[],memberships:[]},
          permits:(...k)=>k.some(x=>dom.hasAccess(['coordinator'],x)),
          refresh:async()=>{},navigate(){},ready:async()=>{},
        };
        const target=document.createElement('div');body.replaceChildren(target);
        // Open people_per_session first so the Rules page initializes the account draft session (0 checks).
        await wb.rulesPage(ctx,target,{parts:['people_per_session'],openTag(){},navigate(){}});
        // Stage an edit on workload_limit so opening it schedules a 300ms /check.
        const wl=entries[0],draft=rc.draftOf(wl);
        draft.lines[0].numbers.max.value=5;
        rc.keepDraft(wl,draft);

        // 1. Open workload_limit, switch to people_per_session BEFORE 300ms -> 0 /check requests sent.
        target.querySelector('.wr-item[data-rule="workload_limit"]').dispatchEvent(new Event('click'));
        await wait(50);
        target.querySelector('.wr-item[data-rule="people_per_session"]').dispatchEvent(new Event('click'));
        await wait(420);
        const sentAfterEarlySwitch=heldChecks.length;

        // 2. Switch back to workload_limit, wait for /check to go in-flight, then switch away -> fetch aborted!
        target.querySelector('.wr-item[data-rule="workload_limit"]').dispatchEvent(new Event('click'));
        await wait(380);
        const inflightBeforeSwitch=heldChecks.length;
        const editCheckReachPreview=heldChecks.at(-1)?.body?.reach_preview;
        const abortedBeforeSwitch=heldChecks.at(-1)?.aborted??null;
        target.querySelector('.wr-item[data-rule="people_per_session"]').dispatchEvent(new Event('click'));
        await wait(30);
        const abortedAfterSwitch=heldChecks.at(-1)?.aborted??null;

        // 3. Shared checkLines abort isolation: two waiters share one fetch; aborting one keeps it alive,
        //    aborting both aborts the underlying fetch.
        const c1=new AbortController(),c2=new AbortController();
        const bodyReq={on:true,lines:draft.lines,settings:{},day:'2026-11-20',reach_preview:false};
        const p1=rc.checkLines(wl,bodyReq,c1.signal,true).catch(e=>e.code);
        const p2=rc.checkLines(wl,bodyReq,c2.signal,true).catch(e=>e.code);
        const sharedCount=heldChecks.length;
        c1.abort();
        await wait(10);
        const abortedAfterOne=heldChecks.at(-1)?.aborted??null;
        c2.abort();
        const codes=await Promise.race([Promise.all([p1,p2]),wait(200).then(()=>['TIMEOUT','TIMEOUT'])]);
        const abortedAfterBoth=heldChecks.at(-1)?.aborted??null;

        console.log(JSON.stringify({
          sentAfterEarlySwitch,inflightBeforeSwitch,editCheckReachPreview,abortedBeforeSwitch,abortedAfterSwitch,
          sharedCount,abortedAfterOne,abortedAfterBoth,codes,
        }));
        """,
    )
    assert got['sentAfterEarlySwitch'] == 0, got
    assert got['inflightBeforeSwitch'] == 1, got
    assert got['editCheckReachPreview'] is False, got
    assert got['abortedBeforeSwitch'] is False, got
    assert got['abortedAfterSwitch'] is True, got
    assert got['sharedCount'] == 2, got
    assert got['abortedAfterOne'] is False, got
    assert got['abortedAfterBoth'] is True, got
    assert got['codes'] == ['PAGE_LEFT', 'PAGE_LEFT'], got


def test_staffing_table_renders_in_linear_work_and_single_nav_draw_at_xl_scale(client_modules):
    """#5474: XL staffingTable (480 cells) pre-indexes cells in O(N) with 1 pass of per-line metadata,
    never calls r.reach(), and opening/switching rules draws .wr-nav once (not twice)."""
    got = _run_node(
        client_modules,
        r"""
        const tmpl=gen.RULE_CATALOGUE_V2.find(e=>e.id==='people_per_session');
        const clinics=Array.from({length:24},(_,i)=>`clinic-${i+1}`);
        const duties=Array.from({length:4},(_,i)=>`duty-${i+1}`);
        const cells=[];
        for(const c of clinics){
          for(const d of duties){
            for(let w=0;w<5;w++){
              const id=`l-${c}-${d}-${w}`;
              cells.push({
                id,
                who:null,
                where:{match:'all',conditions:[{field:'service_ids',op:'any',values:[c]},{field:'assignment_type_ids',op:'any',values:[d]}]},
                numbers:{min:{value:c==='clinic-1'&&w===0?3:2,level:'mandatory'}},
                weekdays:[w],
                settings:{},
              });
            }
          }
        }
        const counts={proposed:0,changedLine:0,issues:0,inherited:0,applied:0,reach:0};
        const r={
          ctx:{me:{organisation:{timezone:'UTC',week_start:0}},catalogues:{services:[],locations:[],assignment_types:[],people:[],categories:[],tags:[],memberships:[]}},
          entry:{...tmpl,catalogue_version:2},
          draft:{on:true,lines:cells,settings:{},balance:true,base:1,baseId:'pol-1',seen:cells.map(l=>l.id)},
          rows:cells.map((line,n)=>({entry:tmpl,line,n})),
          day:'2026-11-20',
          editable:true,
          names:{label:(_f,id)=>id,tag:()=>undefined},
          marks:rc.ruleViewKey(),
          proposed:()=>{counts.proposed++;return false;},
          changedLine:()=>{counts.changedLine++;return false;},
          reach:()=>{counts.reach++;return 10;},
          inherited:()=>{counts.inherited++;return undefined;},
          applied:()=>{counts.applied++;return {min:['mandatory']};},
          replaces:()=>undefined,
          checked:()=>false,
          unsettled:()=>'',
          issues:()=>{counts.issues++;return [];},
          pointed:()=>null,
          check:()=>'',
          open(){},decide(){},openTag(){},edit(){},add(){},start(){},affected:()=>false,
        };
        const t0=performance.now();
        const wrap=sheet.staffingTable(r,cells);
        const renderMs=performance.now()-t0;
        const buttons=wrap.querySelectorAll('button.wr-cell[data-line]').length;
        const otherCells=wrap.querySelectorAll('td.is-other').length;

        // Also verify single nav draw on rule switch (no duplicate initial draw from changed(false)).
        const ids=['workload_limit','people_per_session'];
        const entries=ids.map((id,i)=>{
          const t=gen.RULE_CATALOGUE_V2.find(e=>e.id===id);
          const lineId=`line-${id}`;
          const numKey=id==='workload_limit'?'max':'min';
          return {
            ...t,catalogue_version:2,
            rule:{id:`pol-${i+1}`,revision:1,status:'active',definition:{rule:{kind:'catalogue',id,catalogue_version:2,on:true,settings:{},lines:[
              {id:lineId,who:null,where:null,numbers:{[numKey]:{value:2,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6],settings:{}},
            ]}}},
            proposed:null,applied_strengths:{[lineId]:{[numKey]:['mandatory']}},
            line_specificity:{[lineId]:1},line_validity:{[lineId]:{effective:'active',starts_on:null,ends_on:null}},
            reach:{[lineId]:4},people:4,overlaps:0,line_overlaps:{},line_replaces:{},inherited:{},warnings:[],
          };
        });
        globalThis.fetch=async(path)=>{
          const p=String(path);
          if(p.startsWith('/api/rules/catalogue?'))return new Response(JSON.stringify({
            families:[...new Map(entries.map(e=>[e.family,{id:e.family,name:e.family}])).values()],
            entries,day:'2026-11-20',catalogue_version:2,attention:[],rule_notices:[],
          }),{status:200,headers:{'Content-Type':'application/json'}});
          if(p.startsWith('/api/rules-explained'))return new Response(JSON.stringify({at:'2026-11-20',groups:[],rules:[],conflicts:[]}),{status:200});
          if(p.startsWith('/api/table-views'))return new Response(JSON.stringify({views:[]}),{status:200});
          if(p.startsWith('/api/rules/catalogue/conversions'))return new Response(JSON.stringify({records:[]}),{status:200});
          if(p.startsWith('/api/policies/capabilities'))return new Response(JSON.stringify({definition_schema:{properties:{rule:{discriminator:{mapping:{}}}}},$defs:{}}),{status:200});
          if(p.startsWith('/api/catalogues'))return new Response(JSON.stringify({services:[],locations:[],assignment_types:[]}),{status:200});
          return new Response(JSON.stringify({}),{status:200});
        };
        const ctx={
          me:{identity_id:'id-1',roles:['coordinator'],catalogue_version:2,
            organisation:{id:'org-1',week_start:0,timezone:'UTC'},
            department:{id:'dept-1',display_settings:{rule_catalogue:true}}},
          catalogues:{people:[],policies:[],exceptions:[],services:[],locations:[],assignment_types:[],categories:[],tags:[],memberships:[]},
          permits:(...k)=>k.some(x=>dom.hasAccess(['coordinator'],x)),
          refresh:async()=>{},navigate(){},ready:async()=>{},
        };
        const target=document.createElement('div');body.replaceChildren(target);
        await wb.rulesPage(ctx,target,{parts:['workload_limit'],openTag(){},navigate(){}});
        const nav=target.querySelector('.wr-nav');
        let navDraws=0;
        const origReplace=nav.replaceChildren.bind(nav);
        nav.replaceChildren=(...a)=>{navDraws++;return origReplace(...a);};
        target.querySelector('.wr-item[data-rule="people_per_session"]').dispatchEvent(new Event('click'));

        console.log(JSON.stringify({cellCount:cells.length,buttons,otherCells,counts,renderMs:Math.round(renderMs),navDraws}));
        """,
    )
    assert got['cellCount'] == 480 and got['buttons'] == 480, got
    assert got['otherCells'] == 4, got  # clinic-1 differs on day 0 across 4 duties
    assert got['counts'] == {'proposed': 480, 'changedLine': 480, 'issues': 480, 'inherited': 480, 'applied': 480, 'reach': 0}, got
    assert got['navDraws'] == 1, f"Expected 1 nav draw on rule switch (no duplicate draw), got {got['navDraws']}"


def test_saved_rule_warnings_match_post_check_on_open_with_zero_checks(client_modules):
    """P0 (#5544): Opening rules on the new Rules page renders all 5 saved-rule warning classes
    (companion_*, no_effect, split_order, future-dated pool_shortfall, number_ceases) identically to
    POST /check while issuing 0 POST /check requests."""
    got = _run_node(
        client_modules,
        r"""
        const mk=(id,lines,warnings,settings={})=>{
          const tmpl=gen.RULE_CATALOGUE_V2.find(e=>e.id===id);
          return {
            ...tmpl,
            catalogue_version:2,
            rule:{id:`pol-${id}`,revision:1,status:'active',definition:{rule:{kind:'catalogue',id,catalogue_version:2,on:true,settings,lines}}},
            proposed:null,
            applied_strengths:Object.fromEntries(lines.map(l=>[l.id,Object.fromEntries(Object.entries(l.numbers).map(([k,v])=>[k,[v.level||'mandatory']]))])),
            line_specificity:Object.fromEntries(lines.map(l=>[l.id,l.who?3:1])),
            line_validity:Object.fromEntries(lines.map(l=>[l.id,{effective:l.starts_on?'future':'active',starts_on:l.starts_on??null,ends_on:l.ends_on??null}])),
            reach:Object.fromEntries(lines.map(l=>[l.id,1])),
            people:1,overlaps:0,line_overlaps:{},line_replaces:{},inherited:{},
            warnings,
          };
        };
        const cases=[
          mk('companion_cover',
            [{id:'l-comp',who:null,where:null,numbers:{min:{value:1,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6],settings:{}}],
            [{kind:'companion_no_supervised_duty',line:0,line_id:'l-comp',message:'Adds no cover yet: none of the duty types this line covers has supervision set up'}],
            {minimum_cover:{companion_count:'supervisor'}}),
          mk('workload_limit',
            [
              {id:'l-cov-1',who:null,where:null,numbers:{max:{value:2,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6],settings:{max_duties:{window:'week'}}},
              {id:'l-cov-2',who:{match:'all',conditions:[{field:'person_ids',op:'any',values:['p-1']}]},where:null,numbers:{max:{value:4,level:'mandatory'}},weekdays:[0,1,2,3,4],settings:{max_duties:{window:'week'}}},
            ],
            [{kind:'no_effect',line:1,line_id:'l-cov-2',other:0,other_id:'l-cov-1',behind:['l-cov-1'],numbers:['max'],message:'Covered by line 1: at most 2 is always reached first, as planned today'}]),
          mk('allocation_order',
            [
              {id:'l-ord-1',who:null,where:{match:'all',conditions:[{field:'service_ids',op:'any',values:['svc-1']}]},numbers:{session_priority:{value:20,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6],settings:{allocation_preference:{order_scope:'department'}}},
              {id:'l-ord-2',who:null,where:{match:'all',conditions:[{field:'service_ids',op:'any',values:['svc-2']}]},numbers:{session_priority:{value:10,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6],settings:{allocation_preference:{order_scope:'location'}}},
            ],
            [{kind:'split_order',line:0,line_id:'l-ord-1',other:1,other_id:'l-ord-2',people:1,message:'Another mandatory line ranks 1 of the same person with a different order scope'}]),
          mk('team_leads',
            [{id:'l-fut',who:{match:'all',conditions:[{field:'person_ids',op:'any',values:['p-1']}]},where:null,numbers:{min:{value:2,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6],starts_on:'2026-12-01',settings:{}}],
            [{kind:'pool_shortfall',line:0,line_id:'l-fut',required:2,eligible_people:1,message:'Team leads needs 2 people, but only 1 eligible person matches this line'}]),
          mk('days_in_a_row',
            [
              {id:'l-end-1',who:null,where:null,numbers:{max:{value:5,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6],ends_on:'2026-12-05',settings:{}},
              {id:'l-end-2',who:{match:'all',conditions:[{field:'person_ids',op:'any',values:['p-1']}]},where:null,numbers:{max:{value:4,level:'medium'}},weekdays:[0,1,2,3,4,5,6],settings:{}},
            ],
            [{kind:'number_ceases',message:'From 5 Dec 2026, only advice applies'}]),
        ];
        const ctx={
          me:{identity_id:'id-1',roles:['coordinator'],catalogue_version:2,
            organisation:{id:'org-1',week_start:0,timezone:'UTC'},
            department:{id:'dept-1',display_settings:{rule_catalogue:true}}},
          catalogues:{
            people:[{id:'p-1',display_name:'Dr One'}],policies:[],exceptions:[],
            services:[{id:'svc-1',name:'Clinic A'},{id:'svc-2',name:'Clinic B'}],
            locations:[],assignment_types:[],categories:[],tags:[],memberships:[],
          },
          permits:(...k)=>k.some(x=>dom.hasAccess(['coordinator'],x)),
          refresh:async()=>{},navigate(){},ready:async()=>{},
        };
        const snap=(host)=>({
          bar:(host.querySelector('.rc-checkbar')?.textContent||'').trim(),
          badges:[...host.querySelectorAll('.rc-overlap')].map(n=>(n.textContent||'').trim()),
          badCards:[...host.querySelectorAll('.wr-card.is-bad')].map(n=>n.getAttribute('data-line')),
        });

        // 1. New Rules page (o.bench): open every rule in sequence and verify 0 POST /check calls.
        const benchChecks=[];
        globalThis.fetch=async(path,opts)=>{
          const p=String(path);
          if(p.endsWith('/check')&&opts?.method==='POST'){
            benchChecks.push(p);
            return new Response(JSON.stringify({duplicates:[],overlaps:[],warnings:[],issues:[],lines:[],line_replaces:{},line_specificity:{},inherited:{}}),{status:200});
          }
          if(p.startsWith('/api/rules/catalogue?'))return new Response(JSON.stringify({
            families:[...new Map(cases.map(e=>[e.family,{id:e.family,name:e.family}])).values()],
            entries:cases,day:'2026-11-20',catalogue_version:2,attention:[],rule_notices:[],
          }),{status:200,headers:{'Content-Type':'application/json'}});
          if(p.startsWith('/api/rules-explained'))return new Response(JSON.stringify({at:'2026-11-20',groups:[],rules:[],conflicts:[]}),{status:200});
          if(p.startsWith('/api/table-views'))return new Response(JSON.stringify({views:[]}),{status:200});
          if(p.startsWith('/api/rules/catalogue/conversions'))return new Response(JSON.stringify({records:[]}),{status:200});
          if(p.startsWith('/api/policies/capabilities'))return new Response(JSON.stringify({definition_schema:{properties:{rule:{discriminator:{mapping:{}}}}},$defs:{}}),{status:200});
          if(p.startsWith('/api/catalogues'))return new Response(JSON.stringify({services:ctx.catalogues.services,locations:[],assignment_types:[]}),{status:200});
          return new Response(JSON.stringify({}),{status:200});
        };
        const target=document.createElement('div');body.replaceChildren(target);
        await wb.rulesPage(ctx,target,{parts:[cases[0].id],openTag(){},navigate(){}});
        await wait(360);
        const fromCatalogue={};
        for(const c of cases){
          const btn=target.querySelector(`.wr-item[data-rule="${c.id}"]`);
          if(btn?.getAttribute('aria-current')!=='true'){btn.dispatchEvent(new Event('click'));await wait(360);}
          fromCatalogue[c.id]=snap(target);
        }

        // 2. Compare against primed POST /check warnings on the exact same entries (with e.warnings stripped).
        const fromPostCheck={};
        const data={families:[...new Map(cases.map(e=>[e.family,{id:e.family,name:e.family}])).values()],entries:cases,day:'2026-11-20',catalogue_version:2,attention:[],rule_notices:[]};
        for(const c of cases){
          const stripped={...c,warnings:[]};
          const host=document.createElement('div');body.replaceChildren(host);
          rc.rulePage(ctx,host,data,stripped,{
            parts:[],openTag(){},navigate(){},
            bench:{
              head:()=>[],
              lines:(r)=>{
                const box=dom.el('div',{});
                const draw=()=>box.replaceChildren(...r.draft.lines.map(l=>dom.el('div',{class:'wr-card'+(r.checked()&&r.issues(l.id).length?' is-bad':''),'data-line':l.id},r.check(l))));
                draw();
                return {root:box,refresh:draw,ids:()=>r.draft.lines.map(l=>l.id),position:()=>undefined};
              },
              changed(){},
            },
          },true,async()=>{},{check:{duplicates:[],overlaps:[],warnings:c.warnings,issues:[],lines:c.rule.definition.rule.lines,line_replaces:{},line_specificity:c.line_specificity,inherited:{}},reach:null,period:''});
          fromPostCheck[c.id]=snap(host);
        }
        console.log(JSON.stringify({benchCheckCount:benchChecks.length,fromCatalogue,fromPostCheck}));
        """,
    )
    assert got['benchCheckCount'] == 0, got
    for cid in ('companion_cover', 'workload_limit', 'allocation_order', 'team_leads', 'days_in_a_row'):
        assert got['fromCatalogue'][cid]['bar'], (cid, got['fromCatalogue'][cid])
        assert got['fromCatalogue'][cid]['bar'] == got['fromPostCheck'][cid]['bar'], (cid, got['fromCatalogue'][cid], got['fromPostCheck'][cid])
        assert got['fromCatalogue'][cid]['badges'] == got['fromPostCheck'][cid]['badges'], (cid, got['fromCatalogue'][cid], got['fromPostCheck'][cid])
        assert got['fromCatalogue'][cid]['badCards'] == got['fromPostCheck'][cid]['badCards'], (cid, got['fromCatalogue'][cid], got['fromPostCheck'][cid])


# The Rules page on three current rules and one older rule, drawn into `target`. `globalThis.waitingRule` names a rule
# whose change waits for approval.
THREE_RULES_PAGE = r"""
        const entries=['workload_limit','days_in_a_row','team_leads'].map((id,i)=>{
          const tmpl=gen.RULE_CATALOGUE_V2.find(e=>e.id===id);
          const numKey=id==='team_leads'?'min':'max';
          const lines=id==='workload_limit'
            ?[
              {id:'l-wl-all',who:null,where:null,numbers:{max:{value:5,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6],settings:{}},
              {id:'l-wl-p1',who:{match:'all',conditions:[{field:'person_ids',op:'any',values:['p-1']}]},where:{match:'all',conditions:[{field:'service_ids',op:'any',values:['svc-1']}]},numbers:{max:{value:3,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6],settings:{}},
            ]
            :[{id:`l-${id}`,who:null,where:null,numbers:{[numKey]:{value:2,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6],settings:{}}];
          return {
            ...tmpl,catalogue_version:2,
            rule:{id:`pol-${i+1}`,revision:1,status:'active',definition:{rule:{kind:'catalogue',id,catalogue_version:2,on:true,settings:{},lines}}},
            proposed:globalThis.waitingRule===id?{id:'pol-waiting',revision:1,definition:{rule:{kind:'catalogue',id,catalogue_version:2,on:true,settings:{},lines}}}:null,
            applied_strengths:Object.fromEntries(lines.map(l=>[l.id,{[numKey]:['mandatory']}])),
            line_specificity:Object.fromEntries(lines.map(l=>[l.id,l.who?3:1])),
            line_validity:Object.fromEntries(lines.map(l=>[l.id,{effective:'active',starts_on:null,ends_on:null}])),
            reach:Object.fromEntries(lines.map(l=>[l.id,2])),people:2,overlaps:0,line_overlaps:{},line_replaces:{},inherited:{},warnings:[],
          };
        });
        const olderPolicy={
          id:'old-1',name:'Legacy ward cap',kind:'max_duties',status:'active',revision:1,
          effective_severity:'mandatory',
          definition:{rule:{kind:'max_duties',maximum:4,window:'week'},scope:{service_ids:['svc-1']},severity:'mandatory'},
        };
        globalThis.fetch=async(path)=>{
          const p=String(path);
          if(p.startsWith('/api/rules/catalogue?'))return new Response(JSON.stringify({
            families:[...new Map(entries.map(e=>[e.family,{id:e.family,name:e.family}])).values()],
            entries,day:'2026-11-20',catalogue_version:2,attention:[],rule_notices:[],
          }),{status:200,headers:{'Content-Type':'application/json'}});
          if(p.startsWith('/api/rules-explained'))return new Response(JSON.stringify({at:'2026-11-20',groups:[],rules:[],conflicts:[]}),{status:200});
          if(p.startsWith('/api/table-views'))return new Response(JSON.stringify({views:[]}),{status:200});
          if(p.startsWith('/api/rules/catalogue/conversions'))return new Response(JSON.stringify({records:[]}),{status:200});
          if(p.startsWith('/api/policies/capabilities'))return new Response(JSON.stringify({definition_schema:{properties:{rule:{discriminator:{mapping:{}}}}},$defs:{}}),{status:200});
          if(p.startsWith('/api/catalogues'))return new Response(JSON.stringify({services:[{id:'svc-1',name:'Harbour Clinic'}],locations:[],assignment_types:[]}),{status:200});
          return new Response(JSON.stringify({}),{status:200});
        };
        const ctx={
          me:{identity_id:'id-1',roles:['coordinator'],catalogue_version:2,
            organisation:{id:'org-1',week_start:0,timezone:'UTC'},
            department:{id:'dept-1',display_settings:{rule_catalogue:true}}},
          catalogues:{
            people:[{id:'p-1',display_name:'Dr Nightingale'}],
            policies:[olderPolicy],exceptions:[],
            services:[{id:'svc-1',name:'Harbour Clinic'}],
            locations:[],assignment_types:[],categories:[],tags:[],memberships:[],
          },
          permits:(...k)=>k.some(x=>dom.hasAccess(['coordinator'],x)),
          refresh:async()=>{},navigate(){},ready:async()=>{},
        };
        const target=document.createElement('div');body.replaceChildren(target);
        await wb.rulesPage(ctx,target,{parts:['workload_limit'],openTag(){},navigate(){}});
        await wait(20);
"""


def test_typing_in_rules_search_skips_toolbar_fit_fields_and_nav_rebuild(client_modules):
    """#5293: Typing in Rules search keeps toolbar tabs out of getBoundingClientRect(), skips host.fields() when no
    filter conditions are active, patches .wr-nav in place without nav.replaceChildren(), preserves cached rule nodes,
    and matches v2 rules (by name or line person/clinic), link-opened rules, and older-form rules identically."""
    got = _run_node(
        client_modules,
        RUNNING_CLOCK + r"""
        // Fit the tabs on mount, before measuring the work caused by typing.
        globalThis.ResizeObserver=class{
          constructor(cb){this.cb=cb;}
          observe(target){setTimeout(()=>this.cb([{target,contentRect:{width:1000,height:32}}]),0);}
          unobserve(){}disconnect(){}
        };
        N.prototype.getBoundingClientRect=function(){return {left:0,right:80,top:0,bottom:24,width:80,height:24};};

        """ + THREE_RULES_PAGE + r"""
        const nav=target.querySelector('.wr-nav');
        const tabs=target.querySelector('.wb-tabs');
        const search=target.querySelector('.wb-search input');
        const wlBtnBefore=target.querySelector('.wr-item[data-rule="workload_limit"]');
        let navReplaces=0,tabRects=0;
        const origReplace=nav.replaceChildren.bind(nav);
        nav.replaceChildren=(...a)=>{navReplaces++;return origReplace(...a);};
        const origRect=N.prototype.getBoundingClientRect;
        N.prototype.getBoundingClientRect=function(){
          if(tabs&&(this===tabs||tabs.contains(this)))tabRects++;
          return origRect?origRect.call(this):{left:0,right:100,top:0,bottom:20,width:100,height:20};
        };

        const typeValue=async(v,settle=250)=>{
          search.value=v;
          search.dispatchEvent(new Event('input'));
          await wait(settle);
        };
        const listed=()=>[...nav.querySelectorAll('.wr-item')].map(b=>b.getAttribute('data-rule')||b.getAttribute('data-key'));

        const results={initial:listed()};
        const version=rc.draftVersion();
        for(const ch of ['w','wo','wor'])await typeValue(ch,130);
        await typeValue('work',249);
        results.beforePause=listed();
        await wait(1);
        results.work=listed();
        const wlSameAfterWork=target.querySelector('.wr-item[data-rule="workload_limit"]')===wlBtnBefore;
        const openAfterWork=target.querySelector('.wr-item[aria-current="true"]')?.getAttribute('data-rule')||null;

        await typeValue('Nightingale');
        results.person=listed();
        await typeValue('Harbour Clinic');
        results.clinic=listed();

        await typeValue('Legacy ward');
        results.older=listed();

        await typeValue('zzzz-no-match');
        results.empty=listed();
        results.emptyText=(nav.textContent||'').trim();

        await typeValue('');
        results.cleared=listed();
        const wlSameAfterClear=target.querySelector('.wr-item[data-rule="workload_limit"]')===wlBtnBefore;

        results.draftChanges=rc.draftVersion()-version;

        // Exercise both readers directly. A filter needs field labels, a plain query never does.
        let reads=0,refresh;
        const host={search:{label:'Search'},counts:()=>({shown:1,of:3,noun:['rule','rules']}),fields:()=>{
          reads++;
          return [{key:'state',label:'Rule state',kind:'multiple_choice',choices:[{value:'On',label:'Active'}]}];
        }};
        const view={layout:'ladder',mode:'rules',quick:[],sort:[],group:'none',hiddenGroups:[],search:'work'};
        const store={page:'rules',meta:{},view,on:fn=>{refresh=fn;return ()=>{};},leaving:()=>()=>{}};
        const toolbar=tools.viewTools(store,host),strip=tools.filteredStrip(store,host);
        target.append(toolbar,strip);
        view.search='workload';refresh();strip.refresh();
        results.plainFieldReads=reads;
        results.chip=strip.querySelector('.wb-chip').getAttribute('aria-label');
        view.filter={match:'all',conditions:[{field:'state',op:'any',values:['On']}]};
        refresh();strip.refresh();
        results.filterWords=toolbar.querySelector('[data-page="filter"]').getAttribute('aria-label');
        results.filterChip=strip.querySelectorAll('.wb-chip')[1].getAttribute('aria-label');
        console.log(JSON.stringify({navReplaces,tabRects,wlSameAfterWork,wlSameAfterClear,openAfterWork,results}));
        """,
    )
    assert got['navReplaces'] == 0, f"Expected 0 nav.replaceChildren calls during search typing, got {got}"
    assert got['tabRects'] == 0, f"Expected 0 .wb-tabs getBoundingClientRect calls during search typing, got {got}"
    assert got['wlSameAfterWork'] is True and got['wlSameAfterClear'] is True, got
    assert got['openAfterWork'] == 'workload_limit', got
    assert got['results']['plainFieldReads'] == 0, got
    assert got['results']['chip'] == 'Remove Search: workload', got
    assert 'Active' in got['results']['filterWords'] and 'Active' in got['results']['filterChip'], got
    assert got['results']['draftChanges'] == 0, got
    assert got['results']['beforePause'] == got['results']['initial'] == got['results']['cleared'], got
    assert got['results']['work'] == ['workload_limit'], got
    assert got['results']['clinic'] == ['workload_limit'], got
    assert got['results']['person'] == ['workload_limit'], got
    assert got['results']['older'] == ['older:old-1'], got
    assert got['results']['empty'] == [], got
    assert 'No rule matches' in got['results']['emptyText'], got
    assert got['results']['cleared'] == ['workload_limit', 'days_in_a_row', 'team_leads', 'older:old-1'], got


def test_arrows_and_tab_stop_of_the_side_list_pass_over_a_held_boxs_help_button(client_modules):
    """A held box's help button (.check-why) is a Tab stop of its own, never one of the list's: no arrow reaches it, a key
    pressed on it moves nothing, and focus on it leaves the list's own Tab stop where the reader left it. A search that
    hides and shows rows again keeps the nodes, the help button and what was ticked."""
    got = _run_node(
        client_modules,
        RUNNING_CLOCK + r"""
        globalThis.waitingRule='days_in_a_row';
        """ + THREE_RULES_PAGE + r"""
        const nav=target.querySelector('.wr-nav'),search=target.querySelector('.wb-search input');
        // The fake DOM does not bubble: each event reaches the list's own listeners with its target.
        const at=(type,node,key)=>{
          const e=new Event(type,{cancelable:true});Object.defineProperty(e,'target',{value:node});
          if(key)e.key=key;
          nav.dispatchEvent(e);return e.defaultPrevented;
        };
        N.prototype.focus=function(){document.activeElement=this;if(nav.contains(this))at('focusin',this);};
        const rule=id=>nav.querySelector(`.wr-item[data-rule="${id}"]`),row=id=>rule(id).parentElement;
        const ask=()=>row('days_in_a_row').querySelector('.check-why'),box=id=>row(id).querySelector('input');
        const keyOf=b=>b.classList.contains('check-why')?'why':b.getAttribute('data-key');
        const list=()=>nav.querySelectorAll('button').filter(b=>!b.classList.contains('check-why'));
        const stops=()=>nav.querySelectorAll('button').filter(b=>b.tabIndex===0).map(keyOf);
        const press=key=>{const moved=at('keydown',document.activeElement,key);return [keyOf(document.activeElement),moved];};
        const typeValue=async v=>{search.value=v;search.dispatchEvent(new Event('input'));await wait(250);};
        const out={keys:list().map(keyOf),initial:stops()};

        // Every arrow step down the list, then back up: each of the list's own buttons, in order.
        list()[0].focus();out.down=[keyOf(document.activeElement)];
        for(let i=1;i<list().length;i++)out.down.push(press('ArrowDown')[0]);
        out.up=[keyOf(document.activeElement)];
        for(let i=1;i<list().length;i++)out.up.push(press('ArrowUp')[0]);

        rule('team_leads').focus();out.before=stops();
        ask().focus();out.onHelp=stops();
        out.keysOnHelp=['ArrowDown','ArrowUp','Home','End'].map(press);
        out.afterHelp=stops();

        const held=row('days_in_a_row'),picked=box('workload_limit');
        picked.checked=true;picked.dispatchEvent(new Event('change'));
        const state=()=>({same:row('days_in_a_row')===held,disabled:box('days_in_a_row').disabled,helps:held.querySelectorAll('.check-why').length,
          tip:ask().getAttribute('data-tip')||ask().dataset.tip,ticked:['workload_limit','days_in_a_row','team_leads'].filter(id=>box(id).checked)});
        out.drawn=state();
        await typeValue('Legacy ward');out.hidden=[rule('days_in_a_row'),rule('workload_limit')].filter(Boolean).length;
        await typeValue('');out.again=state();out.stopsAgain=stops();
        console.log(JSON.stringify(out));
        """,
    )
    assert {'rule:workload_limit', 'rule:days_in_a_row', 'rule:team_leads', 'older:old-1'} <= set(got['keys']), got
    assert sorted(got['initial']) == ['rule:workload_limit', 'why'], got
    assert got['down'] == got['keys'] and got['up'] == got['keys'][::-1], got
    assert sorted(got['before']) == sorted(got['onHelp']) == sorted(got['afterHelp']) == ['rule:team_leads', 'why'], got
    assert got['keysOnHelp'] == [['why', False]] * 4, got
    assert got['drawn'] == got['again'] == {
        'same': True, 'disabled': True, 'helps': 1, 'ticked': ['workload_limit'],
        'tip': 'Days in a row already has a change waiting for approval.'}, got
    assert got['hidden'] == 0 and sorted(got['stopsAgain']) == ['rule:workload_limit', 'why'], got
