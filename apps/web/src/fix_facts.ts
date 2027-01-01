// The Fix list as read from the server, and its words: counted on Home and in every footer without the list's own page
// (fix_list.ts).
import {formatDate,departmentDateTime,departmentTimeZone,duration} from './dom.js';
import {get,keptRead,forgetInflight,ApiError} from './api.js';
import {compareCheckedAt} from './edit_delta.js';
import {checkRuntimeMs} from './job_state_api.js';
import {isClosed} from './planner_logic.js';
import {FIX_ACTION_LABELS} from './generated.js';
import type {KeptReadOptions} from './api.js';
import type {Row} from './types.js';
import type {FixListDetail,FixListLean,FixListDelta} from './generated.js';
import type {FixCause,FixLevel,FixList,FixSummary,ReviewItem,FixDelta} from './fix_list.js';

/** Fix kinds done in place by Assign (the Fix list's fill box), not by opening another step. */
export const ASSIGN_KINDS=new Set<string>(['assign','assign_supervisor']);
interface FixSlot{list?:FixList;issued:number;accepted:number}
const held=new Map<string,FixSlot>();
export const deferredEvidence=new WeakMap<FixCause,()=>Promise<void>>(),deferredLists=new WeakMap<FixList,()=>Promise<void>>();
interface HeldLeanState{workspaceId:string;group:string|null;lean:FixListLean}
const heldLeanState=new WeakMap<FixList,HeldLeanState>();
const CHANGED='The Fix list changed; refresh it before opening details';
const fixPath=(id:string,group?:string|null)=>`/api/workspaces/${encodeURIComponent(id)}/fix-list?${group?'group_version_id='+encodeURIComponent(group)+'&':''}`;
const CMP=(a:string,b:string)=>a<b?-1:a>b?1:0;
const SHA256_K=new Uint32Array([
  0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
  0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
  0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
  0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
  0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
  0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
  0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
  0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2,
]);
const SHA256_W=new Uint32Array(64);
const UTF8=new TextEncoder();
function sha256Hex16(text:string):string{
  const bytes=UTF8.encode(text),len=bytes.length,total=((len+9+63)>>6)<<6;
  const buf=new Uint8Array(total);buf.set(bytes);buf[len]=0x80;
  const view=new DataView(buf.buffer),bits=len*8;
  view.setUint32(total-8,Math.floor(bits/0x100000000),false);
  view.setUint32(total-4,bits>>>0,false);
  let h0=0x6a09e667,h1=0xbb67ae85,h2=0x3c6ef372,h3=0xa54ff53a,h4=0x510e527f,h5=0x9b05688c,h6=0x1f83d9ab,h7=0x5be0cd19;
  for(let off=0;off<total;off+=64){
    for(let i=0;i<16;i++)SHA256_W[i]=view.getUint32(off+i*4,false);
    for(let i=16;i<64;i++){
      const w15=SHA256_W[i-15],w2=SHA256_W[i-2];
      const s0=((w15>>>7)|(w15<<25))^((w15>>>18)|(w15<<14))^(w15>>>3);
      const s1=((w2>>>17)|(w2<<15))^((w2>>>19)|(w2<<13))^(w2>>>10);
      SHA256_W[i]=(SHA256_W[i-16]+s0+SHA256_W[i-7]+s1)>>>0;
    }
    let a=h0,b=h1,c=h2,d=h3,e=h4,f=h5,g=h6,h=h7;
    for(let i=0;i<64;i++){
      const s1=((e>>>6)|(e<<26))^((e>>>11)|(e<<21))^((e>>>25)|(e<<7));
      const ch=(e&f)^(~e&g);
      const t1=(h+s1+ch+SHA256_K[i]+SHA256_W[i])>>>0;
      const s0=((a>>>2)|(a<<30))^((a>>>13)|(a<<19))^((a>>>22)|(a<<10));
      const maj=(a&b)^(a&c)^(b&c);
      const t2=(s0+maj)>>>0;
      h=g;g=f;f=e;e=(d+t1)>>>0;d=c;c=b;b=a;a=(t1+t2)>>>0;
    }
    h0=(h0+a)>>>0;h1=(h1+b)>>>0;h2=(h2+c)>>>0;h3=(h3+d)>>>0;
    h4=(h4+e)>>>0;h5=(h5+f)>>>0;h6=(h6+g)>>>0;h7=(h7+h)>>>0;
  }
  return h0.toString(16).padStart(8,'0')+h1.toString(16).padStart(8,'0');
}
function canonicalNumber(value:number):string{
  if(!Number.isFinite(value))return 'null';
  if(value===0)return '0';
  if(Number.isInteger(value)&&Math.abs(value)<=Number.MAX_SAFE_INTEGER)return String(value);
  let raw=String(value),sign='';
  if(raw.startsWith('-')){sign='-';raw=raw.slice(1);}
  const eIdx=raw.search(/[eE]/);
  const mantissa=eIdx>=0?raw.slice(0,eIdx):raw;
  const exp=eIdx>=0?Number.parseInt(raw.slice(eIdx+1),10):0;
  const dotIdx=mantissa.indexOf('.');
  const intPart=dotIdx>=0?mantissa.slice(0,dotIdx):mantissa;
  const fracPart=dotIdx>=0?mantissa.slice(dotIdx+1):'';
  const digits=intPart+fracPart;
  const stripped=digits.replace(/^0+/,'');
  const leadingZeros=digits.length-stripped.length;
  const normExp=exp+intPart.length-1-leadingZeros;
  const sig=stripped.replace(/0+$/,'');
  const coeff=sig.length===1?sig:sig[0]+'.'+sig.slice(1);
  return `${sign}${coeff}e${normExp}`;
}
function canonicalString(value:string):string{
  return JSON.stringify(value).replace(/[\u007f-\uffff]/g,ch=>
    '\\u'+ch.charCodeAt(0).toString(16).padStart(4,'0'));
}
function canonicalJson(value:unknown):string{
  if(value===null)return 'null';
  if(typeof value==='boolean')return value?'true':'false';
  if(typeof value==='number')return canonicalNumber(value);
  if(typeof value==='string')return canonicalString(value);
  if(typeof value!=='object')return canonicalString(String(value));
  if(Array.isArray(value))return '['+value.map(item=>item===undefined?'null':canonicalJson(item)).join(',')+']';
  const obj=value as Record<string,unknown>;
  const entries=Object.keys(obj).filter(k=>obj[k]!==undefined)
    .map(k=>[canonicalString(k),obj[k]] as const)
    .sort((a,b)=>CMP(a[0],b[0]));
  return '{'+entries.map(([k,v])=>k+':'+canonicalJson(v)).join(',')+'}';
}
const UNASSIGNED_ATTRIBUTION={kind:'unassigned',classification:'unassigned',group_ids:[] as string[],
  responsible_group_ids:[] as string[],required_group_ids:[] as string[],complete:false};
const isUnassignedAttribution=(value:unknown):boolean=>{
  if(!value||typeof value!=='object'||Array.isArray(value))return false;
  const a=value as Record<string,unknown>;
  return (a.kind==='unassigned'||a.kind===undefined)&&a.classification==='unassigned'&&a.complete===false
    &&Array.isArray(a.group_ids)&&a.group_ids.length===0
    &&Array.isArray(a.responsible_group_ids)&&a.responsible_group_ids.length===0
    &&Array.isArray(a.required_group_ids)&&a.required_group_ids.length===0;
};
/** Deterministic 64-bit SHA-256 prefix over a lean Fix-list row, matching packages/domain/rota_summary.py lean_row_hash. */
export function leanRowHash(row:Record<string,unknown>):string{
  const normalized:Record<string,unknown>={};
  for(const [key,value] of Object.entries(row)){
    if(key==='row_hash'||value===undefined)continue;
    if((key==='already_published'||key==='from_absence')&&!value)continue;
    if(key==='attribution'&&isUnassignedAttribution(value)){normalized[key]=null;continue;}
    normalized[key]=value;
  }
  return sha256Hex16(canonicalJson(normalized));
}
const PATCH_FAILED=Symbol('patch-failed');
const isPlainObject=(v:unknown):v is Record<string,unknown>=>!!v&&typeof v==='object'&&!Array.isArray(v);
const hasPatchMarker=(v:Record<string,unknown>)=>'$d' in v||'$u' in v||'$s' in v||'$l' in v||'$v' in v;
function applyLeanPatch(before:unknown,patch:unknown):unknown{
  if(isPlainObject(patch)&&hasPatchMarker(patch)){
    if('$v' in patch)return patch.$v;
    if('$s' in patch){
      const spec=patch.$s;
      if(!Array.isArray(before)||!isPlainObject(spec))return PATCH_FAILED;
      const added=spec.a??[],removed=spec.r??[];
      if(!Array.isArray(added)||!Array.isArray(removed))return PATCH_FAILED;
      if(![...before,...added,...removed].every(x=>typeof x==='string'))return PATCH_FAILED;
      const rem=new Set(removed as string[]),merged=new Set<string>();
      for(const x of before as string[])if(!rem.has(x))merged.add(x);
      for(const x of added as string[])merged.add(x);
      return [...merged].sort(CMP);
    }
    if('$l' in patch){
      const spec=patch.$l;
      if(!Array.isArray(before)||!isPlainObject(spec))return PATCH_FAILED;
      const out=[...before];
      for(const [idxStr,itemPatch] of Object.entries(spec)){
        if(!/^\d+$/.test(idxStr))return PATCH_FAILED;
        const idx=Number(idxStr);
        if(idx<0||idx>=out.length)return PATCH_FAILED;
        const next=applyLeanPatch(out[idx],itemPatch);
        if(next===PATCH_FAILED)return PATCH_FAILED;
        out[idx]=next;
      }
      return out;
    }
    if('$d' in patch||'$u' in patch){
      if(!isPlainObject(before))return PATCH_FAILED;
      const out:Record<string,unknown>={...before};
      const unset=patch.$u??[];
      if(!Array.isArray(unset)||!unset.every(k=>typeof k==='string'))return PATCH_FAILED;
      for(const key of unset)delete out[key];
      const updates=patch.$d??{};
      if(!isPlainObject(updates))return PATCH_FAILED;
      for(const [key,subpatch] of Object.entries(updates)){
        const next=key in out?applyLeanPatch(out[key],subpatch)
          :(isPlainObject(subpatch)&&'$v' in subpatch?subpatch.$v:subpatch);
        if(next===PATCH_FAILED)return PATCH_FAILED;
        out[key]=next;
      }
      return out;
    }
    return PATCH_FAILED;
  }
  return patch;
}
/** Row facts (LEAD-UIUX, 8 Nov 2026): THE one place the lean view (`view=lean`) becomes the Fix list every surface draws.
 *  A lean row carries what a collapsed row shows and does (sentence, Safety / New, its line, its action and scope, its
 *  sessions and finding keys); what only Show evidence needs is empty here until that cause's detail lands (causeDetail).
 *  A field moved between the lean and detail views changes here only. */
type LeanCause=FixListLean['causes'][number];
// A lean scope's dates are one object, the client's scope (FixScope) has them at its top; a scope without shift_ids
// works on the cause's own sessions (the lean view need not send that list a second time).
const leanAction=(c:LeanCause,a:LeanCause['action'])=>({...a,scope:{...a.scope,...a.scope?.dates,
  shift_ids:a.scope?.shift_ids??c.shift_ids}});
const rowFacts=(l:FixListLean):FixList=>({...l,summary:l.summary as FixSummary,review_items:l.review_items as ReviewItem[]|undefined,
  causes:l.causes.map(c=>({evidence:[],who:[],missing:[],...c,
    // Every finding key, the per-session ones included once (session_findings), however the lean view sends them.
    finding_keys:[...new Set([...c.finding_keys||[],...Object.values(c.session_findings||{})])],
    // Its first rule and binding line (line_id, slot: tests/test_fix_list_row_facts.py), the rest with the detail.
    rule_lines:c.rule_id?[{rule_id:c.rule_id,line:c.line??null,line_id:c.line_id??null,slot:c.slot??null,
      source_kind:c.source_kind??undefined,policy_revision:c.policy_revision??null,comparison:c.comparison??null,
      catalogue_id:c.catalogue_id??null,adjustable:c.adjustable??null,exception_allowed:c.exception_allowed??null}]:[],
    action:leanAction(c,c.action),fixes:(c.fixes||[]).map(f=>leanAction(c,f))}) as unknown as FixCause)});
/** One cause's detail (its evidence, rule lines, who), read once per [rota, revision, fingerprint, cause] through api.ts
 *  keptRead: a second Show evidence, or the row drawn again, reads nothing. */
const DETAILS:KeptReadOptions={byId:['workspace'],cap:64};
const detailRead=(id:string,group:string|null|undefined,l:FixList,cause:string)=>{
  const q=['view=detail','cause_id='+encodeURIComponent(cause),...(l.revision!=null?['revision='+l.revision]:[]),...(l.fingerprint?['fingerprint='+encodeURIComponent(l.fingerprint)]:[])].join('&');
  return keptRead(`${id}|${l.revision??''}|${l.fingerprint??''}|${cause}|${group||''}`,()=>get<FixListDetail>(fixPath(id,group)+q).then(d=>d.cause as unknown as FixCause),DETAILS).p;};
/** The rota moved on since the list was read (the revision or fingerprint guard, or the cause is gone): read the lean
 *  list again, then that cause's detail once under it. */
export const STALE=new Set(['STALE_REVISION','STALE_INPUTS','FIX_LIST_CHANGED','NOT_FOUND']);
async function causeDetail(id:string,group:string|null|undefined,l:FixList,cause:string):Promise<FixCause>{
  try{return await detailRead(id,group,l,cause);}
  catch(error){if(!(error instanceof ApiError&&STALE.has(error.code)))throw error;
    const fresh=await readFixList(id,group);if(!fresh.causes.some(c=>c.id===cause))throw new Error(CHANGED);
    return detailRead(id,group,fresh,cause);}
}
/** Detach any pre-edit read too, even if it completes after the new one. */
export function forgetFixList(id:string,revision:number){
  if(Number(held.get(id)?.list?.revision)>revision)return;
  held.delete(id);
  forgetInflight(fixPath(id)+'view=lean');
}
/** Wire a lean Fix list (`view=lean` or an exact hash-proved delta) into the hydrated FixList with detail/full loaders. */
function hydrateLeanFixList(id:string,group:string|null|undefined,lean:FixListLean):FixList{
  const path=fixPath(id,group),l=rowFacts(lean);
  const apply=(cause:FixCause,full:FixCause)=>{Object.assign(cause,full);deferredEvidence.delete(cause);};
  for(const cause of l.causes){let pending:Promise<void>|undefined;
    deferredEvidence.set(cause,()=>pending||=causeDetail(id,group,l,cause.id).then(full=>apply(cause,full)).catch(error=>{pending=undefined;throw error;}));}
  // Search includes evidence text: hydrate once for the collection, never one request per row.
  deferredLists.set(l,async()=>{const full=await get<FixList>(path+'view=full');if(full.revision!==l.revision)throw new Error(CHANGED);
    const byId=new Map(full.causes.map(c=>[c.id,c]));
    for(const cause of l.causes){const f=byId.get(cause.id);if(!f)throw new Error(CHANGED);apply(cause,f);}deferredLists.delete(l);});
  heldLeanState.set(l,{workspaceId:id,group:group||null,lean});
  return l;
}
// A current check can replace another at the same revision, even with identical totals.
const fitsDraft=(l:FixList,w?:Row|null,pageList?:FixList)=>(!w?.id||l.workspace_id===w.id)&&
  (w?.revision==null||l.revision===w.revision)&&
  (pageList?l===pageList:w?.validation_current!==true||!w.validation?.fingerprint||w.validation.fingerprint===l.fingerprint);
/** `group`: the scheduling group's effective version the causes are classified for (P2-BE group_version_id). Opens on
 *  the lean view only; details load per cause (loadDetail). A list a live update forgot while it was read (forgetFixList:
 *  an approval's own update, seconds after the page opened) never fails its asker, who pressed Publish or opened the list:
 *  they get the newer list already held, else it is read again. A rota that keeps changing stops after `again` reads. */
export const readFixList=(id:string,group?:string|null,w?:Row|null,again=3):Promise<FixList>=>{
  const path=fixPath(id,group),slot:FixSlot=held.get(id)||{issued:0,accepted:0};
  const order=group?0:++slot.issued,revision=w?.revision;
  if(!group)held.set(id,slot);
  return get<FixListLean>(path+'view=lean').then(lean=>{
    if(!group&&slot!==held.get(id)){const now=held.get(id)?.list;if(now)return now;if(again>0)return readFixList(id,group,w,again-1);throw new Error(CHANGED);}
    // A later read or exact edit can finish first, even with the same revision and counts.
    const winner=!group&&order<slot.accepted&&slot.list;
    const l=winner||hydrateLeanFixList(id,group,lean);
    // A fresh read can legitimately supersede an earlier check of this revision.
    if(l.workspace_id!==id||revision!=null&&l.revision!==revision)throw new Error(CHANGED);
    if(!group&&!winner){slot.list=l;slot.accepted=order;}return l;});
};
/** The Fix list this page last read for the rota, while it is still the check `s` describes (F-10: the footer popover
 *  opens on it at once instead of reading it again). */
export const heldFixList=(id:string,s:FixSummary,w?:Row|null,pageList?:FixList):FixList|null=>{const l=held.get(id)?.list;
  return l&&fitsDraft(l,w,pageList)&&compareCheckedAt(l.summary.checked_at,s.checked_at)===0&&l.summary.must===s.must&&l.summary.could===s.could?l:null;};
/** The rota's Fix list this page last read (whole rota), or null. */
export const lastFixList=(id:string)=>held.get(id)?.list||null;
/** The Fix list wherever the server attached it (a rota summary, a Home item, a lifecycle reply), or null. */
export const fixListOf=(x:unknown):Partial<FixList>|null=>(x as Row|null|undefined)?.workspace_reread_required===true
  ?null:(x as {fix_list?:Partial<FixList>}|null|undefined)?.fix_list||null;
export const fixSummaryOf=(x:unknown):FixSummary|null=>fixListOf(x)?.summary||null;
export const actionLabel=(c:FixCause)=>c.action?(c.action.kind==='choose_cover'&&c.action.scope?.classification==='duties_during_approved_leave'?'Find cover / replace':FIX_ACTION_LABELS[c.action.kind]||'Open'):'';
/** The recorded end of a background check, independent of when the page learned about it. */
export function checkTiming(status?:string|null,started?:string|null,completed?:string|null,lead=status==='failed'?'Failed':'Finished'):string{
  if((status!=='failed'&&status!=='succeeded')||!completed||!Number.isFinite(Date.parse(completed)))return '';
  const ms=checkRuntimeMs(started,completed);
  return `${lead} ${departmentDateTime(completed)}`+(ms===null?'':` · ran for ${duration(ms/1000)}`);
}
/** "Checked 2 min ago", from the server's checked_at (never the client's clock for anything but the distance). */
export function checkedAgo(iso:string|null|undefined,word='Checked'){
  if(!iso)return '';const m=Math.round((Date.now()-Date.parse(iso))/6e4);
  return `${word} ${m<1?'just now':m<60?`${m} min ago`:m<1440?`${Math.round(m/60)} h ago`:formatDate(iso,departmentTimeZone())}`;
}
export const mustWords=(n:number)=>`${n} must fix`;
export const couldWords=(n:number)=>`${n} could improve`;
/** A mandatory session breach whose default action only opens the rule (e.g. a safety rule such as minimum rest):
 *  returns an unlocked, open session and the affected person's assignment so the coordinator can replace them directly. */
export function replaceableSession(c:FixCause,shifts:readonly Row[],preferredShift?:string):{shift:Row;assignment:Row}|null{
  if(c.level!=='must'||c.action?.kind!=='open_line')return null;
  const pids=new Set([...(c.person_ids||[]),...(c.action?.scope?.person_ids||[]),...(c.evidence||[]).map(e=>e.person_id||'')].filter(Boolean));
  if(!pids.size)return null;
  const sids=new Set([...(c.shift_ids||[]),...(c.action?.scope?.shift_ids||[]),...(c.evidence||[]).flatMap(e=>[e.shift_id||'',...(e.shift_ids||[])])].filter(Boolean));
  if(!sids.size)return null;
  const matching=shifts.filter(s=>sids.has(String(s.id))&&!s.locked&&!isClosed(s)).sort((a,b)=>String(a.start).localeCompare(String(b.start)));
  if(!matching.length)return null;
  const ordered=[
    ...(preferredShift?matching.filter(s=>String(s.id)===preferredShift):[]),
    ...matching.filter(s=>String(s.id)!==preferredShift&&!!c.session_findings?.[String(s.id)]),
    ...matching.filter(s=>String(s.id)!==preferredShift&&!c.session_findings?.[String(s.id)]),
  ];
  for(const shift of ordered){
    const assignment=((shift.participants||[]) as Row[]).find(p=>pids.has(String(p.person_id))&&p.id);
    if(assignment)return {shift,assignment};
  }
  return null;
}
/** One page of Fix-list rows: the rows a screen draws at once, with Show 50 more / Show all N for longer lists. */
export const FIX_LIST_PAGE_SIZE=50;
export const byLevel=(l:FixList,level:FixLevel)=>l.causes.filter(c=>c.level===level);
/** Whether a list's causes are the ones `s` counts: a check view never lists causes of another check (issue 2429). */
export const agrees=(l:FixList,s:Pick<FixSummary,'must'|'could'|'checked_at'>,w?:Row|null)=>
  fitsDraft(l,w)&&compareCheckedAt(l.summary.checked_at,s.checked_at)===0&&byLevel(l,'must').length===s.must&&byLevel(l,'could').length===s.could;
export interface ApplyFixDeltaOptions{
  workspaceId?:string;
  revision?:number|null;
  fingerprint?:string|null;
  basePublicationId?:string|null;
  scope?:string|null;
  rereadRequired?:boolean;
  inputsStale?:boolean;
  groupVersionId?:string|null;
}
const PRESERVED_JOB_KEYS=['check_status','check_queued_at','check_started_at','check_completed_at'] as const;
function leanStateOf(l:FixList,workspaceId?:string):HeldLeanState|null{
  const tracked=heldLeanState.get(l);
  if(tracked)return tracked;
  // A raw view=lean payload (e.g. direct unit/replay harness) is accepted only if every row carries a verified row_hash.
  const raw=l as unknown as FixListLean;
  if(!Array.isArray(raw.causes)||typeof raw.revision!=='number'||typeof raw.fingerprint!=='string'||!raw.fingerprint
    ||!raw.summary?.checked_at)return null;
  for(const c of raw.causes){
    const row=c as unknown as Record<string,unknown>;
    if(typeof row.row_hash!=='string'||leanRowHash(row)!==row.row_hash)return null;
  }
  return {workspaceId:String(raw.workspace_id||workspaceId||''),group:null,lean:raw};
}
function acceptPatch(id:string,previous:FixList,lean:FixListLean):FixList|null{
  const slot=held.get(id);
  // A panel can still have the old object after a newer footer read replaced it.
  if(slot&&slot.list!==previous)return null;
  const next=hydrateLeanFixList(id,null,lean);
  if(!agrees(next,next.summary))return null;
  if(slot){
    forgetInflight(fixPath(id)+'view=lean');
    slot.list=next;slot.accepted=++slot.issued;
  }
  return next;
}
/** Apply an exact `fix_list_delta` to a held `view=lean` Fix list. Returns null (fail-closed: caller drops the held list
 *  and reads `view=lean`) on ANY base mismatch, row-hash/order mismatch, group view / attribution, amendment, changed
 *  review items, stale rule-notice inputs, or replayed receipt older than the page. */
export function applyFixDelta(l:FixList,d:FixDelta,opts:ApplyFixDeltaOptions={}):FixList|null{
  if(!l||!d||opts.rereadRequired||d.reread_required||opts.basePublicationId||opts.scope==='published_changes'
    ||opts.inputsStale||opts.groupVersionId)return null;
  const state=leanStateOf(l,opts.workspaceId);
  if(!state||state.group)return null;
  const lean=state.lean,pc=lean.planning_context as Record<string,unknown>|null|undefined;
  if(isPlainObject(pc)&&Array.isArray(pc.groups)&&pc.groups.length>0)return null;
  if(lean.causes.some(c=>c.attribution!=null&&!isUnassignedAttribution(c.attribution)))return null;
  const wid=opts.workspaceId||state.workspaceId||String(lean.workspace_id||'');
  if(opts.workspaceId&&state.workspaceId&&state.workspaceId!==opts.workspaceId)return null;

  // Rule 1: exact base (revision, check_fingerprint, checked_at).
  const base=d.base;
  if(!base||typeof base.revision!=='number'||typeof base.fingerprint!=='string'||!base.fingerprint
    ||typeof base.checked_at!=='string'||!base.checked_at)return null;
  if(lean.revision!==base.revision||lean.fingerprint!==base.fingerprint
    ||!lean.summary?.checked_at||compareCheckedAt(lean.summary.checked_at,base.checked_at)!==0)return null;
  // Rule 6: never apply a replayed receipt older than (or equal to) the held page revision.
  if(opts.revision!=null&&lean.revision!=null&&opts.revision<=lean.revision)return null;

  const summary=d.summary;
  if(!summary)return null;
  const patches=d.patches||{};

  // Pending deferred-check reply: keep held causes & check stamp, advance revision + checking flag.
  if(d.pending){
    if(d.cleared.length||d.new.length||d.changed.length||d.causes.length||Object.keys(patches).length)return null;
    const nextLean:FixListLean={
      ...lean,
      workspace_id:wid||lean.workspace_id,
      revision:opts.revision??lean.revision,
      summary:{...lean.summary,...summary} as FixListLean['summary'],
    };
    return acceptPatch(wid,l,nextLean);
  }

  // Rule 6: a pending list must reload view=lean once a complete check lands.
  if(lean.summary.checking)return null;
  if(!Array.isArray(d.rows)||!isPlainObject(patches))return null;

  const useUnassigned=isPlainObject(pc)||lean.causes.some(c=>isUnassignedAttribution(c.attribution));
  const clearedSet=new Set(d.cleared),newSet=new Set(d.new),changedSet=new Set(d.changed);
  const patchKeys=Object.keys(patches);
  if(patchKeys.length!==changedSet.size||!patchKeys.every(k=>changedSet.has(k)))return null;

  const byId=new Map<string,Record<string,unknown>>();
  for(const cause of lean.causes){
    const raw=cause as unknown as Record<string,unknown>,cid=raw.id;
    if(typeof cid!=='string'||clearedSet.has(cid))continue;
    const plain:Record<string,unknown>={};
    for(const [k,v] of Object.entries(raw))if(k!=='new'&&k!=='row_hash')plain[k]=v;
    if(isUnassignedAttribution(plain.attribution))plain.attribution=null;
    byId.set(cid,plain);
  }
  for(const cid of d.changed){
    const prior=byId.get(cid);
    if(!prior)return null;
    const patched=applyLeanPatch(prior,patches[cid]);
    if(patched===PATCH_FAILED||!isPlainObject(patched)||patched.id!==cid)return null;
    byId.set(cid,patched);
  }
  const addedSeen=new Set<string>();
  for(const added of d.causes){
    const raw=added as unknown as Record<string,unknown>,cid=raw.id;
    if(typeof cid!=='string'||!newSet.has(cid)||addedSeen.has(cid))return null;
    addedSeen.add(cid);
    const plain:Record<string,unknown>={};
    for(const [k,v] of Object.entries(raw))if(k!=='new'&&k!=='row_hash')plain[k]=v;
    byId.set(cid,plain);
  }
  if(addedSeen.size!==newSet.size)return null;

  // Rule 2 + Rule 3: exact order, `new` derived from `delta.new`, and every single row hash proved.
  if(d.rows.length!==byId.size)return null;
  const nextCauses:LeanCause[]=[],seen=new Set<string>();
  for(const entry of d.rows){
    if(!Array.isArray(entry)||entry.length!==2||typeof entry[0]!=='string'||typeof entry[1]!=='string')return null;
    const [cid,expectedHash]=entry;
    if(seen.has(cid))return null;
    const baseRow=byId.get(cid);
    if(!baseRow)return null;
    seen.add(cid);
    const row:Record<string,unknown>={...baseRow,new:newSet.has(cid)};
    if(useUnassigned&&row.attribution==null)row.attribution={...UNASSIGNED_ATTRIBUTION};
    if(leanRowHash(row)!==expectedHash)return null;
    row.row_hash=expectedHash;
    nextCauses.push(row as unknown as LeanCause);
  }

  const nextSummary:Record<string,unknown>={...summary};
  const oldSummary=lean.summary as unknown as Record<string,unknown>;
  for(const key of PRESERVED_JOB_KEYS)if(nextSummary[key]==null&&oldSummary[key]!=null)nextSummary[key]=oldSummary[key];

  let nextContext=lean.planning_context;
  if(isPlainObject(pc)&&isPlainObject(pc.counts))nextContext={...pc,counts:{...pc.counts,unassigned:nextCauses.length}};

  const nextLean:FixListLean={
    ...lean,
    workspace_id:wid||lean.workspace_id,
    revision:opts.revision??lean.revision,
    fingerprint:d.fingerprint||opts.fingerprint||lean.fingerprint,
    summary:nextSummary as unknown as FixListLean['summary'],
    causes:nextCauses,
    planning_context:nextContext,
  };
  // Rule 4: hydrate through the exact same path as view=lean (attaches evidence loader keyed by new revision & fingerprint).
  return acceptPatch(wid,l,nextLean);
}
/** The delta an edit's reply carries, or null. `complete`: it carries an exact delta (ordered row hashes or pending
 *  deferred marker) that can stand for a read; a reply with only ids can still be said in toast words, not applied. */
export const fixDeltaOf=(reply:unknown):(FixDelta&{complete:boolean})|null=>{
  if((reply as Row|null|undefined)?.workspace_reread_required===true)return null;
  const d=(reply as {fix_list_delta?:Partial<FixListDelta>}|null|undefined)?.fix_list_delta;
  if(!d)return null;
  const patch=d.lean_patch;
  const complete=Array.isArray(patch?.causes)&&isPlainObject(patch.patches)&&Array.isArray(d.changed)
    &&(d.pending===true||Array.isArray(patch.rows));
  return {base:d.base??null,fingerprint:d.fingerprint??null,rows:patch?.rows??null,
    cleared:d.cleared||[],new:d.new||[],changed:d.changed||[],causes:patch?.causes??d.causes??[],patches:patch?.patches??{},
    summary:(d.summary as FixSummary|null)??null,pending:d.pending===true,reread_required:d.reread_required===true,complete};};
/** R3: what a draft edit cleared and broke, in the edit's own message ("1 cleared · 1 new: he is now over Duties per
 *  period"), from the reply's fix_list_delta (its causes name the new ones). Nothing said without it. */
export function deltaWords(reply:unknown):string{
  const d=fixDeltaOf(reply);if(!d||!(d.cleared.length||d.new.length))return '';
  const first=d.causes.find(c=>c.id===d.new[0]);
  return [d.cleared.length?`${d.cleared.length} cleared`:'',d.new.length?`${d.new.length} new${typeof first?.sentence==='string'?`: ${first.sentence.replace(/[.\s]+$/,'')}`:''}`:''].filter(Boolean).join(' · ')+'.';  // ME-20: one period
}
