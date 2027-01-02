"""Compiled client tests proving Rules catalogue reads are shared by URL across list and detail navigation while
preserving freshness invalidation, error recovery, abort isolation, and tenant isolation."""
import json
import subprocess

from .test_client_menu_keep import SELECTORS
from .test_client_reach_list_repaint import CLONE
from .test_client_toast_save import FAKE_DOM

PREAMBLE = FAKE_DOM + SELECTORS + CLONE + r"""
globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};
globalThis.sessionStorage=globalThis.localStorage;
globalThis.getComputedStyle=()=>({getPropertyValue:()=>''});
globalThis.CSS={escape:s=>String(s)};
globalThis.ResizeObserver=class{observe(){}unobserve(){}disconnect(){}};
globalThis.HTMLButtonElement=N;globalThis.HTMLInputElement=N;
for(const k of ['placeholder'])Object.defineProperty(N.prototype,k,{get(){return this.attrs[k]??'';},set(v){this.attrs[k]=String(v);}});
let nowMs=Date.UTC(2026,10,20,12);
const RealDate=Date;
globalThis.Date=class extends RealDate{constructor(...a){super(...(a.length?a:[nowMs]));}static now(){return nowMs;}};
const tick=()=>new Promise(r=>setTimeout(r,15));
const settle=async(n=4)=>{for(let i=0;i<n;i++)await tick();};
"""


def _run_node(client_modules, body: str):
    modules = {name: (client_modules / f'{name}.js').as_uri() for name in ('api', 'bulk', 'dom', 'rule_catalogue', 'generated_tables')}
    script = (
        PREAMBLE
        + f"const api=await import({json.dumps(modules['api'])});\n"
        + f"const bulk=await import({json.dumps(modules['bulk'])});\n"
        + f"const dom=await import({json.dumps(modules['dom'])});\n"
        + f"const rc=await import({json.dumps(modules['rule_catalogue'])});\n"
        + f"const gen=await import({json.dumps(modules['generated_tables'])});\n"
        + "dom.setWeekStart(0,'UTC');\n"
        + body
        + "\nprocess.exit(0);\n"
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stdout[-2000:] + out.stderr[-4000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_rules_list_and_detail_navigation_shares_one_catalogue_read(client_modules):
    """Initial Rules load plus list -> detail -> list navigation performs one catalogue read per URL, even after
    WEB_KEPT_READS.fresh_ms elapses or outside keptReads. Only reopening with a draft checks its base."""
    got = _run_node(
        client_modules,
        r"""
        const sent=[];
        const wlTemplate=gen.RULE_CATALOGUE_V2.find(e=>e.id==='workload_limit');
        const makeEntry=(rev=1)=>({
          ...wlTemplate,
          catalogue_version:2,
          rule:{id:'policy-1',revision:rev,status:'active',definition:{rule:{kind:'catalogue',on:true,settings:{},lines:[
            {id:'line-1',who:null,where:null,numbers:{max:{value:4,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6],settings:{}},
          ]}}},
          proposed:null,reach:{'line-1':2},people:2,overlaps:0,
        });
        const active=makeEntry(),tags=[];
        const v1Entry={...gen.RULE_CATALOGUE[0],catalogue_version:1,rule:null,proposed:null,reach:{},people:0,overlaps:0};
        globalThis.fetch=async(path,opts)=>{
          const p=String(path);
          sent.push(p);
          if(p==='/api/rules/catalogue?version=2&include_hidden=true'){
            const tag=JSON.stringify(active.rule.id);
            tags.push(new Headers(opts.headers).get('If-None-Match'));
            if(tags.at(-1)===tag)return new Response(null,{status:304,headers:{ETag:tag}});
            return new Response(JSON.stringify({
              families:[{id:wlTemplate.family,name:'Workload'}],
              entries:[active],day:'2026-11-20',catalogue_version:2,attention:[],
            }),{status:200,headers:{'Content-Type':'application/json',ETag:tag}});
          }
          if(p==='/api/rules/catalogue'){
            return new Response(JSON.stringify({
              families:[{id:v1Entry.family,name:'Legacy'}],
              entries:[v1Entry],day:'2026-11-20',catalogue_version:1,attention:[],
            }),{status:200,headers:{'Content-Type':'application/json',ETag:'"cat-v1"'}});
          }
          if(p.startsWith('/api/rules/catalogue/workload_limit/detail')){
            return new Response(JSON.stringify({entry:makeEntry(1),check:null,reach:null,day:'2026-11-20'}),
              {status:200,headers:{'Content-Type':'application/json'}});
          }
          if(p.startsWith('/api/rules-explained'))return new Response(JSON.stringify({at:'2026-11-20',groups:[],rules:[],conflicts:[]}),{status:200});
          if(p.startsWith('/api/table-views'))return new Response(JSON.stringify({views:[]}),{status:200});
          if(p.startsWith('/api/rules/catalogue/conversions'))return new Response(JSON.stringify({records:[]}),{status:200});
          if(p.startsWith('/api/workspaces'))return new Response(JSON.stringify({workspaces:[]}),{status:200});
          if(p.startsWith('/api/catalogues'))return new Response(JSON.stringify({services:[],locations:[],assignment_types:[]}),{status:200});
          return new Response(JSON.stringify({}),{status:200});
        };
        const makeCtx=(roles,version=2)=>({
          me:{identity_id:'id-1',roles,catalogue_version:version,
            organisation:{id:'org-1',week_start:0,timezone:'UTC'},
            department:{id:'dept-1',display_settings:{rule_catalogue:true}}},
          catalogues:{people:[],policies:[],exceptions:[],services:[],locations:[],assignment_types:[],categories:[],tags:[],memberships:[]},
          permits:(...k)=>k.some(x=>dom.hasAccess(roles,x)),
          refresh:async()=>{},navigate(){},ready:async()=>{},
        });
        const openPage=async(ctx,parts,ahead=null,opening=true)=>{
          const target=document.createElement('div');body.replaceChildren(target);
          await api.keptReads(()=>rc.ruleCataloguePage(ctx,target,{parts,openTag(){},navigate(){},ahead,opening}),()=>{});
          await settle();
          return target;
        };
        const catCount=url=>sent.filter(p=>p===url).length;
        const v2Url='/api/rules/catalogue?version=2&include_hidden=true';
        const v1Url='/api/rules/catalogue';

        // Every opening of a rule's page asks for that rule once, whoever reads it.
        const detailReads=()=>sent.filter(p=>p.startsWith('/api/rules/catalogue/workload_limit/detail')).length,perOpening=[];
        const openRule=async(ctx,...more)=>{const before=detailReads();await openPage(ctx,['workload_limit'],...more);perOpening.push(detailReads()-before);};

        // 1. Admin role: boot ahead -> list -> detail -> list -> +60s -> list.
        const adminCtx=makeCtx(['admin'],2);
        const ahead=rc.readRulesAhead(adminCtx);
        api.leavePage();
        await openPage(adminCtx,[],ahead);
        const afterBoot=catCount(v2Url);
        await openRule(adminCtx);
        const afterDetail=catCount(v2Url);
        // Advance well past WEB_KEPT_READS.fresh_ms (5s).
        nowMs+=60_000;
        await openPage(adminCtx,[]);
        const afterReturnPastFreshMs=catCount(v2Url);
        // Direct render outside keptReads (e.g. redraw) still shares the same read.
        const directTarget=document.createElement('div');body.replaceChildren(directTarget);
        await rc.ruleCataloguePage(adminCtx,directTarget,{parts:[],openTag(){},navigate(){}});
        await settle();
        const afterDirectRender=catCount(v2Url);
        // In-place draws of the detail and list still share the unsent draft and the same catalogue.
        const e=makeEntry(1);
        const draft=rc.draftOf(e);draft.lines[0].numbers.max.value=3;rc.keepDraft(e,draft);
        await openRule(adminCtx,null,false);
        await openPage(adminCtx,[],null,false);
        const afterDraftRedraw=catCount(v2Url);
        rc.discardDraft(e.id);

        // 2. Distinct URL (v1) has its own cache key and never collides with v2.
        const v1Ctx=makeCtx(['admin'],1);
        await openPage(v1Ctx,[]);
        await openPage(v1Ctx,[v1Entry.id]);
        await openPage(v1Ctx,[]);
        const v1Reads=catCount(v1Url);
        const v2StillOne=catCount(v2Url);

        // 3. Coordinator v2: detail uses /detail, returning to list still performs zero extra full catalogue builds.
        api.clearSessionState();
        const coordCtx=makeCtx(['coordinator'],2);
        const beforeCoord=catCount(v2Url);
        await openPage(coordCtx,[]);
        await openRule(coordCtx);
        nowMs+=60_000;
        await openPage(coordCtx,[]);
        const coordCatalogueReads=catCount(v2Url)-beforeCoord;

        // Navigate back with an unsent edit before the activation pulse arrives. The replacement
        // has the same revision but a different policy id. Keep the old edit for comparison only.
        const original=makeEntry(),unsent=rc.draftOf(original);
        unsent.lines[0].numbers.max.value=3;
        rc.keepDraft(original,unsent);
        await openPage(coordCtx,[]);
        const unchanged=rc.draftView(original).lines[0].numbers.max.value;
        active.rule.id='replacement';
        active.rule.definition.rule.lines[0].numbers.max.value=7;
        const list=await openPage(coordCtx,[]);
        const latest=(await rc.readRuleCatalogue(coordCtx)).entries[0];
        const replacement={reads:catCount(v2Url)-beforeCoord,tags:tags.slice(-2),unchanged,
          id:latest.rule.id,value:rc.draftView(latest).lines[0].numbers.max.value,
          changes:rc.changesOf(original),warning:list.querySelector('.notice.warning')?.textContent};

        console.log(JSON.stringify({
          replacement,afterBoot,afterDetail,afterReturnPastFreshMs,afterDirectRender,afterDraftRedraw,
          v1Reads,v2StillOne,coordCatalogueReads,perOpening,
        }));
        """,
    )
    replacement = got.pop('replacement')
    warning = replacement.pop('warning')
    assert 'changed while you were editing' in warning and 'your change' in warning
    assert replacement == {'reads': 3, 'tags': ['"policy-1"', '"policy-1"'], 'unchanged': 3,
                           'id': 'replacement', 'value': 7, 'changes': 0}
    assert got == {
        'afterBoot': 1,
        'afterDetail': 1,
        'afterReturnPastFreshMs': 1,
        'afterDirectRender': 1,
        'afterDraftRedraw': 1,
        'v1Reads': 1,
        'v2StillOne': 1,
        'coordCatalogueReads': 1,
        'perOpening': [1, 1, 1],
    }


def test_concurrent_rules_surfaces_share_inflight_read_and_unrelated_route_abort_stays_clean(client_modules):
    """Two concurrent Rules loads share one in-flight catalogue fetch without aborting or duplicating it;
    leaving to an unrelated route aborts cleanly without corrupting shared state, and returning fetches cleanly."""
    got = _run_node(
        client_modules,
        r"""
        const sent=[];
        const wlTemplate=gen.RULE_CATALOGUE_V2.find(e=>e.id==='workload_limit');
        const payload=()=>JSON.stringify({
          families:[{id:wlTemplate.family,name:'Workload'}],
          entries:[{...wlTemplate,catalogue_version:2,rule:null,proposed:null,reach:{},people:0,overlaps:0}],
          day:'2026-11-20',catalogue_version:2,attention:[],
        });
        let gate=null;
        let abortedCount=0;
        globalThis.fetch=(path,opts)=>{
          const p=String(path);
          sent.push(p);
          if(p==='/api/rules/catalogue?version=2&include_hidden=true'){
            return new Promise((resolve,reject)=>{
              let settled=false;
              const onAbort=()=>{if(settled)return;settled=true;abortedCount++;reject(new DOMException('Aborted','AbortError'));};
              const finish=()=>{if(settled)return;settled=true;opts?.signal?.removeEventListener('abort',onAbort);
                resolve(new Response(payload(),{status:200,headers:{'Content-Type':'application/json'}}));};
              if(opts?.signal){
                if(opts.signal.aborted){onAbort();return;}
                opts.signal.addEventListener('abort',onAbort,{once:true});
              }
              if(gate)gate.push(finish);else finish();
            });
          }
          // The rule's own read has no answer, so its page falls back on the whole catalogue, as the list does.
          if(p.startsWith('/api/rules/catalogue/workload_limit/detail'))return Promise.resolve(new Response(JSON.stringify({error:{code:'NOT_FOUND',message:'Not found'}}),{status:404,headers:{'Content-Type':'application/json'}}));
          if(p.startsWith('/api/workspaces'))return Promise.resolve(new Response(JSON.stringify({workspaces:[]}),{status:200}));
          if(p.startsWith('/api/rules-explained'))return Promise.resolve(new Response(JSON.stringify({at:'2026-11-20',groups:[],rules:[],conflicts:[]}),{status:200}));
          if(p.startsWith('/api/table-views'))return Promise.resolve(new Response(JSON.stringify({views:[]}),{status:200}));
          if(p.startsWith('/api/rules/catalogue/conversions'))return Promise.resolve(new Response(JSON.stringify({records:[]}),{status:200}));
          if(p.startsWith('/api/catalogues'))return Promise.resolve(new Response(JSON.stringify({services:[],locations:[],assignment_types:[]}),{status:200}));
          return Promise.resolve(new Response(JSON.stringify({}),{status:200}));
        };
        const ctx={
          me:{identity_id:'id-1',roles:['admin'],catalogue_version:2,
            organisation:{id:'org-1',week_start:0,timezone:'UTC'},
            department:{id:'dept-1',display_settings:{rule_catalogue:true}}},
          catalogues:{people:[],policies:[],exceptions:[],services:[],locations:[],assignment_types:[],categories:[],tags:[],memberships:[]},
          permits:(...k)=>k.some(x=>dom.hasAccess(['admin'],x)),
          refresh:async()=>{},navigate(){},ready:async()=>{},
        };
        const v2Url='/api/rules/catalogue?version=2&include_hidden=true';
        const catCount=()=>sent.filter(p=>p===v2Url).length;

        // 1. Two concurrent Rules surfaces (list + detail sub-route) share one in-flight fetch.
        gate=[];
        const t1=document.createElement('div'),t2=document.createElement('div');
        body.replaceChildren(t1,t2);
        const p1=rc.ruleCataloguePage(ctx,t1,{parts:[],openTag(){},navigate(){}});
        const p2=rc.ruleCataloguePage(ctx,t2,{parts:['workload_limit'],openTag(){},navigate(){}});
        for(let i=0;i<50&&!sent.some(p=>p.includes('/detail'));i++)await settle(1);
        await settle(4);  // the rule's page has joined the read the list still waits for
        const concurrentSent=catCount(),askedAlone=sent.filter(p=>p.includes('/detail')).length;
        gate.splice(0).forEach(fn=>fn());
        await Promise.all([p1,p2]);
        const afterConcurrent=catCount();

        // 2. readRulesAhead followed by leavePage() (boot -> first page) is NOT aborted and is shared even without o.ahead.
        api.clearSessionState();
        gate=[];
        const ahead=rc.readRulesAhead(ctx);
        await settle(2);
        api.leavePage();
        const t3=document.createElement('div');body.replaceChildren(t3);
        const p3=rc.ruleCataloguePage(ctx,t3,{parts:[],openTag(){},navigate(){}});
        await settle(2);
        const aheadSent=catCount()-afterConcurrent;
        gate.splice(0).forEach(fn=>fn());
        await Promise.all([ahead.catalogue(),p3]);
        const afterAhead=catCount()-afterConcurrent;

        // 3. Aborting a genuinely unrelated route (leavePage while page-scoped read is in flight) aborts cleanly
        //    and does NOT corrupt shared state; returning to Rules starts a clean fresh fetch.
        api.clearSessionState();
        const beforeAbort=catCount();
        gate=[];
        const t4=document.createElement('div');body.replaceChildren(t4);
        const leaving=rc.ruleCataloguePage(ctx,t4,{parts:[],openTag(){},navigate(){}}).then(()=>'ok',e=>e.code);
        await settle(2);
        api.leavePage();
        const leftCode=await leaving;
        const abortsAfterLeave=abortedCount;
        gate=null;
        const t5=document.createElement('div');body.replaceChildren(t5);
        await rc.ruleCataloguePage(ctx,t5,{parts:[],openTag(){},navigate(){}});
        const afterReturn=catCount()-beforeAbort;

        console.log(JSON.stringify({
          concurrentSent,askedAlone,afterConcurrent,aheadSent,afterAhead,leftCode,abortsAfterLeave,afterReturn,
        }));
        """,
    )
    assert got == {
        'concurrentSent': 1,
        'askedAlone': 1,
        'afterConcurrent': 1,
        'aheadSent': 1,
        'afterAhead': 1,
        'leftCode': 'PAGE_LEFT',
        'abortsAfterLeave': 1,
        'afterReturn': 2,
    }


def test_catalogue_freshness_invalidates_on_mutations_scopes_fresh_flag_and_detail_drift(client_modules):
    """Freshness is preserved across mutations, live scopes (rules/workspace vs unrelated), explicit fresh:true,
    unknown-outcome saves, and detail revision drift."""
    got = _run_node(
        client_modules,
        r"""
        const sent=[];
        let rev=1;
        let detailRev=1;
        const wlTemplate=gen.RULE_CATALOGUE_V2.find(e=>e.id==='workload_limit');
        const makeEntry=r=>({
          ...wlTemplate,catalogue_version:2,
          rule:{id:'policy-1',revision:r,status:'active',definition:{rule:{kind:'catalogue',on:true,settings:{},lines:[]}}},
          proposed:null,reach:{},people:0,overlaps:0,
        });
        let hangOnce=false;
        globalThis.fetch=async(path,opts)=>{
          const p=String(path);
          const tag=new Headers(opts?.headers).get('If-None-Match');
          sent.push({p,tag,method:opts?.method||'GET'});
          if(p==='/api/rules/catalogue?version=2&include_hidden=true'){
            if(hangOnce){hangOnce=false;return new Promise(()=>{});}
            return new Response(JSON.stringify({
              families:[{id:wlTemplate.family,name:'Workload'}],
              entries:[makeEntry(rev)],day:'2026-11-20',catalogue_version:2,attention:[],
            }),{status:200,headers:{'Content-Type':'application/json',ETag:`"rev-${rev}"`}});
          }
          if(p.startsWith('/api/rules/catalogue/workload_limit/detail')){
            return new Response(JSON.stringify({entry:makeEntry(detailRev),check:null,reach:null,day:'2026-11-20'}),
              {status:200,headers:{'Content-Type':'application/json'}});
          }
          if(p==='/api/commands'){
            return new Response(JSON.stringify({record:{id:'policy-1',revision:rev}}),{status:200});
          }
          if(p.startsWith('/api/rules-explained'))return new Response(JSON.stringify({at:'2026-11-20',groups:[],rules:[],conflicts:[]}),{status:200});
          if(p.startsWith('/api/table-views'))return new Response(JSON.stringify({views:[]}),{status:200});
          if(p.startsWith('/api/rules/catalogue/conversions'))return new Response(JSON.stringify({records:[]}),{status:200});
          if(p.startsWith('/api/workspaces'))return new Response(JSON.stringify({workspaces:[]}),{status:200});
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
        const v2Url='/api/rules/catalogue?version=2&include_hidden=true';
        const catReqs=()=>sent.filter(x=>x.p===v2Url);
        const read=o=>rc.readRuleCatalogue(ctx,o);

        // 1. Initial load.
        const r1=await read();
        const c1=catReqs().length;
        // 2. Unrelated live scopes keep the cached catalogue.
        api.forgetReads(new Set(['inbox']));
        api.forgetReads(new Set(['requests']));
        await read();
        const cAfterUnrelated=catReqs().length;
        // 3. Automatic validation save keeps the cached catalogue.
        dispatchEvent(new CustomEvent('rota-saved',{detail:{kind:'workspace.validate'}}));
        await read();
        const cAfterAutoSave=catReqs().length;
        // 4. Rule live scope invalidates and refetches with ETag revalidation.
        rev=2;
        api.forgetReads(new Set(['rules']),[{scope:'rules',id:'policy-1'}]);
        const r2=await read();
        const cAfterRulesScope=catReqs().length;
        const etagSentAfterRules=catReqs().at(-1).tag;
        // 5. Workspace live scope invalidates (draft source_options / blocking attention depend on workspaces).
        rev=3;
        api.forgetReads(new Set(['workspace']),[{scope:'workspace',id:'ws-1'}]);
        const r3=await read();
        const cAfterWorkspaceScope=catReqs().length;
        // 6. Real mutation via command() invalidates the cached catalogue.
        rev=4;
        await api.command('rule.propose',{catalogue_id:'workload_limit',catalogue_version:2,on:true,lines:[],reason:'Update'});
        const r4=await read();
        const cAfterMutation=catReqs().length;
        // 7. Explicit fresh:true refetches even when cached AND even when an earlier read is hung in flight.
        rev=5;
        const r5=await read({fresh:true});
        const cAfterFresh=catReqs().length;
        rc.forgetRuleCatalogue(ctx);
        hangOnce=true;
        void read().catch(()=>{});
        await settle(1);
        rev=6;
        const r6=await read({fresh:true});
        const cAfterHungFresh=catReqs().length;
        // 8. Detail endpoint returning a newer revision invalidates cached live catalogue for the return to list.
        detailRev=7;rev=7;
        const target=document.createElement('div');body.replaceChildren(target);
        await rc.ruleCataloguePage(ctx,target,{parts:['workload_limit'],openTag(){},navigate(){}});
        await settle();
        const r7=await read();
        const cAfterDetailDrift=catReqs().length;

        console.log(JSON.stringify({
          revs:[r1,r2,r3,r4,r5,r6,r7].map(d=>d.entries[0].rule.revision),
          counts:[c1,cAfterUnrelated,cAfterAutoSave,cAfterRulesScope,cAfterWorkspaceScope,cAfterMutation,cAfterFresh,cAfterHungFresh,cAfterDetailDrift],
          etagSentAfterRules,
        }));
        """,
    )
    assert got == {
        'revs': [1, 2, 3, 4, 5, 6, 7],
        'counts': [1, 1, 1, 2, 3, 4, 5, 7, 8],
        'etagSentAfterRules': '"rev-1"',
    }


def test_failed_catalogue_read_is_never_cached_and_recovers_cleanly_on_retry(client_modules):
    """A 500 or network error during Rules catalogue load surfaces the error without caching it;
    retrying sends a real new fetch and renders cleanly."""
    got = _run_node(
        client_modules,
        r"""
        const sent=[];
        let mode='500';
        const wlTemplate=gen.RULE_CATALOGUE_V2.find(e=>e.id==='workload_limit');
        globalThis.fetch=async(path)=>{
          const p=String(path);
          sent.push(p);
          if(p==='/api/rules/catalogue?version=2&include_hidden=true'){
            if(mode==='500')return new Response(JSON.stringify({error:{code:'INTERNAL_ERROR',message:'Catalogue failed.'}}),{status:500});
            if(mode==='network')throw new TypeError('offline');
            return new Response(JSON.stringify({
              families:[{id:wlTemplate.family,name:'Workload'}],
              entries:[{...wlTemplate,catalogue_version:2,rule:null,proposed:null,reach:{},people:0,overlaps:0}],
              day:'2026-11-20',catalogue_version:2,attention:[],
            }),{status:200,headers:{'Content-Type':'application/json'}});
          }
          if(p.startsWith('/api/rules-explained'))return new Response(JSON.stringify({at:'2026-11-20',groups:[],rules:[],conflicts:[]}),{status:200});
          if(p.startsWith('/api/table-views'))return new Response(JSON.stringify({views:[]}),{status:200});
          if(p.startsWith('/api/rules/catalogue/conversions'))return new Response(JSON.stringify({records:[]}),{status:200});
          if(p.startsWith('/api/catalogues'))return new Response(JSON.stringify({services:[],locations:[],assignment_types:[]}),{status:200});
          return new Response(JSON.stringify({}),{status:200});
        };
        const ctx={
          me:{identity_id:'id-1',roles:['admin'],catalogue_version:2,
            organisation:{id:'org-1',week_start:0,timezone:'UTC'},
            department:{id:'dept-1',display_settings:{rule_catalogue:true}}},
          catalogues:{people:[],policies:[],exceptions:[],services:[],locations:[],assignment_types:[],categories:[],tags:[],memberships:[]},
          permits:(...k)=>k.some(x=>dom.hasAccess(['admin'],x)),
          refresh:async()=>{},navigate(){},ready:async()=>{},
        };
        const v2Url='/api/rules/catalogue?version=2&include_hidden=true';
        const catCount=()=>sent.filter(p=>p===v2Url).length;
        const open=(ahead=null)=>{
          const t=document.createElement('div');body.replaceChildren(t);
          return rc.ruleCataloguePage(ctx,t,{parts:[],openTag(){},navigate(){},ahead});
        };

        // 1. Server 500 surfaces error and is not cached.
        const err500=await open().then(()=>'ok',e=>e.code);
        const after500=catCount();
        // 2. Network error surfaces READ_UNAVAILABLE and is not cached.
        mode='network';
        const errNet=await open().then(()=>'ok',e=>e.code);
        const afterNet=catCount();
        // 3. Recovery succeeds with one new fetch and then shares the healthy response.
        mode='ok';
        await open();
        await settle();
        const afterRecovery=catCount();
        await open();
        await settle();
        const afterReuse=catCount();
        // 4. Failed readRulesAhead does not poison subsequent retry.
        api.clearSessionState();
        mode='500';
        const badAhead=rc.readRulesAhead(ctx);
        const errAhead=await open(badAhead).then(()=>'ok',e=>e.code);
        mode='ok';
        await open();
        await settle();
        const afterAheadRecovery=catCount();

        console.log(JSON.stringify({
          err500,after500,errNet,afterNet,afterRecovery,afterReuse,errAhead,afterAheadRecovery,
        }));
        """,
    )
    assert got == {
        'err500': 'INTERNAL_ERROR',
        'after500': 1,
        'errNet': 'READ_UNAVAILABLE',
        'afterNet': 2,
        'afterRecovery': 3,
        'afterReuse': 3,
        'errAhead': 'INTERNAL_ERROR',
        'afterAheadRecovery': 5,
    }


def test_department_switch_and_sign_out_isolate_cached_rules_catalogue(client_modules):
    """Tenant isolation: switching department, organisation, signing out, or signing into another
    account via login or oidcChoose never serves a prior tenant's cached catalogue or sends its ETag."""
    got = _run_node(
        client_modules,
        r"""
        const sent=[];
        let activeDept='dept-a';
        const wlTemplate=gen.RULE_CATALOGUE_V2.find(e=>e.id==='workload_limit');
        globalThis.fetch=async(path,opts)=>{
          const p=String(path);
          const tag=new Headers(opts?.headers).get('If-None-Match');
          sent.push({p,tag,dept:activeDept});
          if(p==='/api/rules/catalogue?version=2&include_hidden=true'){
            return new Response(JSON.stringify({
              families:[{id:wlTemplate.family,name:'Workload'}],
              entries:[{...wlTemplate,catalogue_version:2,rule:{id:`policy-${activeDept}`,revision:1,status:'active',
                definition:{rule:{kind:'catalogue',on:true,settings:{},lines:[]}}},proposed:null,reach:{},people:0,overlaps:0}],
              day:'2026-11-20',catalogue_version:2,attention:[],
            }),{status:200,headers:{'Content-Type':'application/json',ETag:`"etag-${activeDept}"`}});
          }
          return new Response(JSON.stringify({ok:true}),{status:200});
        };
        const makeCtx=(orgId,deptId,identityId='id-1')=>({
          me:{identity_id:identityId,roles:['admin'],catalogue_version:2,
            organisation:{id:orgId,week_start:0,timezone:'UTC'},
            department:{id:deptId,display_settings:{rule_catalogue:true}}},
          catalogues:{people:[],policies:[],exceptions:[],services:[],locations:[],assignment_types:[],categories:[],tags:[],memberships:[]},
          permits:(...k)=>k.some(x=>dom.hasAccess(['admin'],x)),
          refresh:async()=>{},navigate(){},ready:async()=>{},
        });
        const v2Url='/api/rules/catalogue?version=2&include_hidden=true';
        const catReqs=()=>sent.filter(x=>x.p===v2Url);

        // 1. Dept A loads catalogue.
        activeDept='dept-a';
        const dA=await rc.readRuleCatalogue(makeCtx('org-1','dept-a'));
        // 2. Switching to Dept B (even without clearSessionState) never returns Dept A's cached catalogue.
        activeDept='dept-b';
        const dB=await rc.readRuleCatalogue(makeCtx('org-1','dept-b'));
        // 3. Switching to Org 2 (same dept id) never returns Org 1's cached catalogue.
        activeDept='org2-dept-a';
        const dOrg2=await rc.readRuleCatalogue(makeCtx('org-2','dept-a'));
        // 4. Sign-out (clearSessionState) clears both keptRead and ETag cache.
        activeDept='dept-a-after-signout';
        api.clearSessionState();
        const dSignOut=await rc.readRuleCatalogue(makeCtx('org-1','dept-a'));
        const tagAfterSignOut=catReqs().at(-1).tag;
        // 5. Direct login() into another department/account also clears keptRead and ETag cache.
        activeDept='dept-after-login';
        await api.login('synthetic-user','synthetic-pass','dept-a');
        const dLogin=await rc.readRuleCatalogue(makeCtx('org-1','dept-a'));
        const tagAfterLogin=catReqs().at(-1).tag;
        // 6. Direct oidcChoose() into another department also clears keptRead and ETag cache.
        activeDept='dept-after-oidc';
        await api.oidcChoose('cont-1','dept-a');
        const dOidc=await rc.readRuleCatalogue(makeCtx('org-1','dept-a'));
        const tagAfterOidc=catReqs().at(-1).tag;

        console.log(JSON.stringify({
          policies:[dA,dB,dOrg2,dSignOut,dLogin,dOidc].map(d=>d.entries[0].rule.id),
          totalCatalogueReads:catReqs().length,
          tags:[tagAfterSignOut,tagAfterLogin,tagAfterOidc],
        }));
        """,
    )
    assert got == {
        'policies': [
            'policy-dept-a',
            'policy-dept-b',
            'policy-org2-dept-a',
            'policy-dept-a-after-signout',
            'policy-dept-after-login',
            'policy-dept-after-oidc',
        ],
        'totalCatalogueReads': 6,
        'tags': [None, None, None],
    }


def test_opening_rule_page_while_bulk_proposal_is_in_flight_reads_fresh_catalogue(client_modules):
    """Navigating to a rule while a bulk rule proposal is in flight bypasses the cached catalogue so the page waits for
    a fresh read instead of rendering stale pre-proposal state."""
    got = _run_node(
        client_modules,
        r"""
        const sent=[];
        const template=gen.RULE_CATALOGUE.find(e=>e.id==='duties_per_month');
        globalThis.fetch=async(path)=>{
          const p=String(path);
          sent.push(p);
          if(p==='/api/rules/catalogue'){
            return new Response(JSON.stringify({
              families:[{id:template.family,name:'Workload'}],
              entries:[{...template,catalogue_version:1,rule:{id:'policy-1',revision:1,status:'active',definition:{rule:{kind:'catalogue',on:true,settings:{},lines:[]}}},proposed:null,reach:{},people:0,overlaps:0}],
              day:'2026-10-03',catalogue_version:1,attention:[],
            }),{status:200,headers:{'Content-Type':'application/json'}});
          }
          if(p.startsWith('/api/table-views'))return new Response(JSON.stringify({views:[]}),{status:200});
          if(p.startsWith('/api/workspaces'))return new Response(JSON.stringify({workspaces:[]}),{status:200});
          if(p.startsWith('/api/catalogues'))return new Response(JSON.stringify({services:[],locations:[],assignment_types:[]}),{status:200});
          return new Response(JSON.stringify({}),{status:200});
        };
        const ctx={
          me:{identity_id:'id-1',roles:['coordinator'],catalogue_version:1,
            organisation:{id:'org-1',week_start:0,timezone:'UTC'},
            department:{id:'dept-1',display_settings:{rule_catalogue:true}}},
          catalogues:{people:[],policies:[],exceptions:[],services:[],locations:[],assignment_types:[],categories:[],tags:[],memberships:[]},
          permits:(...k)=>k.some(x=>dom.hasAccess(['coordinator'],x)),
          refresh:async()=>{},navigate(){},ready:async()=>{},
        };
        const count=()=>sent.filter(p=>p==='/api/rules/catalogue').length;
        const open=async()=>{const t=document.createElement('div');body.replaceChildren(t);await rc.ruleCataloguePage(ctx,t,{parts:['duties_per_month'],opening:true,openTag(){},navigate(){}});};

        await open();
        const afterFirst=count();
        await open();
        const afterCachedReopen=count();
        bulk.markProposing(['policy-1'],true);
        const proposingNow=bulk.anyRuleProposing();
        await open();
        const afterProposingReopen=count();
        bulk.markProposing(['policy-1'],false);
        const proposingAfter=bulk.anyRuleProposing();

        console.log(JSON.stringify({afterFirst,afterCachedReopen,proposingNow,afterProposingReopen,proposingAfter}));
        """,
    )
    assert got == {
        'afterFirst': 1,
        'afterCachedReopen': 1,
        'proposingNow': True,
        'afterProposingReopen': 2,
        'proposingAfter': False,
    }
