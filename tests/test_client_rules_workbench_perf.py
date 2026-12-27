"""Compiled client regression tests for #5474:
1. Opening three rules on the new Rules page issues 0 POST /api/rules/catalogue/{id}/check requests.
2. Switching rules mid-edit cancels pending 300ms timers and aborts in-flight /check requests
   (while shared checkLines requests stay alive until every waiting caller aborts).
"""
import json
import subprocess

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
    names = ('api', 'dom', 'rule_catalogue', 'wb_rules', 'wb_rules_sheet', 'wb_rules_lines', 'generated_tables')
    modules = {name: (client_modules / f'{name}.js').as_uri() for name in names}
    script = (
        PREAMBLE
        + f"const api=await import({json.dumps(modules['api'])});\n"
        + f"const dom=await import({json.dumps(modules['dom'])});\n"
        + f"const rc=await import({json.dumps(modules['rule_catalogue'])});\n"
        + f"const wb=await import({json.dumps(modules['wb_rules'])});\n"
        + f"const sheet=await import({json.dumps(modules['wb_rules_sheet'])});\n"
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
