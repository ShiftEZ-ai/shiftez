import {disabledWhy,missingProblem,aOrAn,holdAfterPress,holdOnRefusal,unavailableNote,el,icon,button,notify,armed,note,select,field,area,multiPick,badge,statusBadge,menu,opens,phoneQuery,plural,routineReason,departmentDateTime,EMPTY_DASH,type Choice,type Child,type Tone} from './dom.js';
import {coverLines,type Impacts} from './configuration_impact.js';
import {working} from './loading.js';
import {repeatedNote,sayRepeated,type RepeatedTime} from './repeated_times.js';
import {maybeSavedKind,savedAfterAll,SAVED_AFTER_ALL,STILL_UNCONFIRMED,bulkSessionOutcomes,UnavailableChange,sessionRefusal,readOutcome,request,command,instant,applyUndone,sessionChanged,sessionKey,ApiError,onSessionReset} from './api.js';
import {dockPanel,setPanelWidth} from './side_panel.js';
import {dateInput,dateTimeInput,dateValue,lastDayIncluded,showDay,lastIncludedDate} from './date_picker.js';
import {dataTable,openFiltered,tableFilters,tableSearch,type Column,type FilterState} from './table_view.js';
import {conditionBuilder} from './conditions.js';
import {CONDITION_FIELD_DEFINITIONS,type BulkPreviewItem,type RuleLeavers} from './generated.js';
import {LEAVERS_UNKNOWN} from './rule_leavers.js';
import {keepRows,stagedRows,registry,nounOf,bulkContext,bulkSettings,resolveSelection,knownName,markRows,ruleHasDraft,markProposing,bulkWork,lineSelection,LAST_DAY,actingList,switchesOff,commandConfirmation,combineConfirmations,bulkChangeConfirmation,bulkBodyConfirmation,SWITCH_OFF_CONFIRMATION,type FieldSpec,type ActionSpec,type SelectionValue,type CommandConfirmation} from './bulk.js';
import {recordText,isStructured,writtenOut,bothWritten} from './record_text.js';
import {countingWindowEditor} from './counting_window.js';
import {settingWords} from './rule_words.js';
import {BULK_DEFAULTS,REASON_LIMITS} from './generated.js';
import {BULK_COLLECTIONS} from './generated_tables.js';
import {DEFAULT_LEGACY_CONTACT_LABELS,legacyContactLabel} from './contacts.js';
import {stepper} from './dom.js';  // the one step rail (UX › controls S7)

/* One flow for every bulk change: Change → Preview → Results in the docked
 * panel. Preview is the server's dry run of the same handlers; Apply is one `bulk.apply` (one transaction, one audit
 * entry, one Undo, which the server returns as `undo`). A clean small change skips the panel (the light path). */

export type BulkItem={target_id?:string;expected_revision?:number;item_kind?:string;payload?:Record<string,unknown>;changes?:BulkChange[]};
export type BulkChange={field?:string;how?:string;value?:unknown;item_kind?:string;payload?:Record<string,unknown>};
export type BulkBody={item_kind?:string;common?:Record<string,unknown>;items?:BulkItem[];changes?:BulkChange[];selection?:SelectionValue;
  reason:string;resolutions?:Record<string,string>;only?:number[];apply_ready_only?:boolean;staged_id?:string};
type Resolution={id:string;label:string;best?:boolean};
type Issue={code:string;message:string;fixable_here:boolean;group_key:string;handoff?:{role:string;people?:Record<string,unknown>[];route:string}|null;resolutions?:Resolution[]};
// Preview: ready / unchanged / problem / waiting (a ready row that carries its issue was fixed); apply: changed / skipped /
// refused / waiting / unchanged / staged (kept to resolve, shown as Skipped).
type Outcome='ready'|'unchanged'|'problem'|'waiting'|'fixed'|'skipped'|'changed'|'refused'|'staged';
type Row=Omit<BulkPreviewItem,'result'> & {result:Outcome;action?:string;record?:Record<string,any>};
type Preview=Impacts & {source_fingerprint:string;counts:Record<string,number>;items?:Row[];undoable?:boolean;cover_partial?:boolean;repeated_times?:RepeatedTime[]};
type BulkJob={id:string;status:string;total_items:number;processed_items:number;changed_items:number;unchanged_items:number;failed_items:number;percent:number;cancel_requested:boolean;result_summary?:Record<string,unknown>|null;error_code?:string|null};
type Reply={batch_id:string;count:number;items:Row[];counts:Record<string,number>;undo?:{kind:string;payload:Record<string,unknown>};staged?:{id:string;expires_at:string}|null;staged_count:number;message?:string;repeated_times?:RepeatedTime[];async_job?:boolean;job?:BulkJob};

export const previewBulk=(body:BulkBody)=>request<Preview>('/api/commands/preview',{method:'POST',question:true,body:JSON.stringify({kind:'bulk.apply',payload:body})})
  .then(result=>bulkSessionOutcomes(result,body,true),error=>{throw sessionRefusal(error,'bulk.apply',body,true);});
export const applyBulk=(body:BulkBody,fingerprint?:string)=>command<Reply>('bulk.apply',body as unknown as Record<string,unknown>,undefined,undefined,fingerprint);
const settings=()=>bulkSettings().then(r=>({...BULK_DEFAULTS,...r.settings,limits:r.limits}));

/** What a bulk change is about: its collection, the records, how they are named, and what it may do. */
export type BulkRun={
  collection:string;noun:[string,string];
  /** The records: ids (with revisions, when the list knows them) or a server selection. */
  ids?:string[];revision?:(id:string)=>number|undefined;selection?:SelectionValue;
  /** Share the source table's row lookups for one synchronous read or draw only. */
  withRows?:<R>(read:()=>R)=>R;
  /** A change already chosen (a shortcut, a form of its own): straight to Preview. */body?:BulkBody;
  /** Rows of the universal form to start with (e.g. the field a shortcut changes). */preset?:BulkChange[];
  title?:string;reviewNote?:string;skippedNote?:string;destructive?:boolean;governed?:boolean;
  /** The destructive verb, for the armed Apply: "End" → "Confirm end 88?". */verb?:string;
  /** The page shows what changed (redraws its list). */onDone?:(reply:Reply)=>unknown;
  /** The changed rows, to mark "Changed" in the list (table id). */table?:string;
  /** Where the change was made, when not the Change form (the Bulk editor's sheet): Preview's Back goes there, and
   *  editing there re-checks this preview. */back?:{label:string;run:()=>void};
  /** How the list names a record (its row's first column), for Preview and Results. */labelOf?:(id:string)=>string;
  /** Physical row in the source spreadsheet, keyed by the matched record. */sheetRowOf?:(id:string)=>number|undefined;
  /** The list's row of a record (as read from the server): the Change form's "now" values and Group by person /
   *  clinic / tag in Preview and Results. */rowOf?:(id:string)=>Record<string,unknown>|undefined;
  /** What the toast says once applied ({n} or function: how many changed), instead of "N records changed". */message?:string|((n:number)=>string);
  /** Always opens Preview, however small and clean the change (rows added from a paste are checked before they are saved). */review?:boolean;
  /** Optional product warning rendered from the server's checked row before Apply. */
  previewNotice?:(rows:readonly Row[])=>Child|null};

const withRows=<R>(run:BulkRun,read:()=>R)=>run.withRows?run.withRows(read):read();

// ---- Words and tones (one each) ----
const PREVIEW:Record<Outcome,[string,Tone]>={ready:['Ready','draft'],fixed:['Fixed','ok'],problem:['Problem','err'],waiting:['Waiting for approval','info'],skipped:['Skipped','neutral'],unchanged:['No change','neutral'],
  changed:['Changed','ok'],refused:['Refused','err'],staged:['Skipped','neutral']};
type Result='changed'|'skipped'|'refused'|'waiting'|'unchanged';
const RESULT:Record<Result,[string,Tone]>={changed:['Changed','ok'],skipped:['Skipped','neutral'],refused:['Refused','err'],waiting:['Waiting for approval','info'],unchanged:['No change','neutral']};
const humane=(k:string)=>k.replace(/_ids?$/,'').replace(/_/g,' ').replace(/^./,c=>c.toUpperCase());
const contactFieldLabel=(collection:string,key:string)=>collection==='people'&&Object.hasOwn(DEFAULT_LEGACY_CONTACT_LABELS,key)
  ?legacyContactLabel(key,[],bulkContext().contactTypes?.()||[]):'';
export const bulkFieldLabel=(collection:string,key:string)=>contactFieldLabel(collection,key)||registry(collection)?.fields[key]?.label||registry(collection)?.columns?.[key]?.label||humane(key);
const fieldLabel=bulkFieldLabel;
function valueText(collection:string,key:string,v:unknown,label?:(spec:FieldSpec,value:string)=>string|undefined):string{
  if(v===null||v===undefined||v===''||(Array.isArray(v)&&!v.length))return EMPTY_DASH;
  if(isStructured(key,v))return recordText(key,v,knownName);
  if(Array.isArray(v))return v.map(x=>valueText(collection,key,x,label)).join(', ');
  if(typeof v==='boolean')return v?'Yes':'No';
  const s=String(v),spec=registry(collection)?.fields[key];
  const named=spec&&(label?label(spec,s):choicesOf(collection,key,spec).find(c=>c.value===s)?.label);if(named)return named;
  // ends_on is stored as the day after the last day: shown as the last day included, as every date field does.
  if(/^\d{4}-\d{2}-\d{2}$/.test(s))return showDay(LAST_DAY.has(key)?lastIncludedDate(s):s);
  if(/^\d{4}-\d{2}-\d{2}T/.test(s))return departmentDateTime(s);
  return s;
}
/** A field's name and its value in words, a list of structures written out in full; `both`: two versions, to be compared. */
export const bulkWords={label:bulkFieldLabel,value:(collection:string,key:string,v:unknown)=>v&&typeof v==='object'&&isStructured(key,v)?writtenOut(key,v,knownName):valueText(collection,key,v),
  both:(collection:string,key:string,mine:unknown,theirs:unknown):[string,string]=>[mine,theirs].some(v=>v&&typeof v==='object'&&isStructured(key,v))?bothWritten(key,mine,theirs,knownName)
    :[valueText(collection,key,mine),valueText(collection,key,theirs)]};
/** "Last day 30 Nov 2026 → 31 Dec 2026 · Tags #a → #a, #b" (only what changes). */
const changeText=(collection:string,r:Row)=>Object.keys({...r.before,...r.after}).map(k=>[fieldLabel(collection,k),valueText(collection,k,r.before?.[k]),valueText(collection,k,r.after?.[k])]).filter(([,a,b])=>a!==b);
const META=/^(id|revision|department_id|schema_version|object_revision|.*_by|.*_at)$/;
/** What a new record is created with, as [label, value]: a related record created beside the row (a person's grant) is
 *  read from its own fields; blanks, bookkeeping and the row's own record (its person_id) are left out. */
const newValues=(collection:string,r:Row):[string,string][]=>{
  const values=Object.values(r.after!),rec=(values.length===1&&values[0]&&typeof values[0]==='object'&&!Array.isArray(values[0])?values[0]:r.after) as Record<string,unknown>;
  return Object.entries(rec).filter(([k,v])=>!META.test(k)&&v!==null&&v!==undefined&&v!==''&&v!==false&&!(Array.isArray(v)&&!v.length)&&v!==r.target_id)
    .map(([k,v])=>[LAST_DAY.has(k)?'Last day':contactFieldLabel(collection,k)||Object.values(registry(collection)?.actions||{}).map(a=>a.fields?.[k]?.label).find(Boolean)||fieldLabel(collection,k),isStructured(k,v)||typeof v!=='string'||!/^[0-9a-f]{8}-/i.test(v)?valueText(collection,k,v):knownName(v)||'Record']);};
/** A rule proposed from chosen lines (rule.propose): each line it changes, by whom and where it applies, with what
 *  changes on it ("Counting starts 1 Oct 2026 → 1 Nov 2026"), from the rule in force (`record`) and the proposal. */
type RuleLineRow=Record<string,any>;
const linesOf=(x:unknown)=>(x as {definition?:{rule?:{lines?:RuleLineRow[]}}}|null|undefined)?.definition?.rule?.lines;
function lineChanges(collection:string,r:Row):{line:string;parts:string[][]}[]{
  const now=linesOf(r.record),next=linesOf(r.after?.['rule.propose']);if(!now||!next)return [];
  const was=new Map(now.map(l=>[l.id,l])),same=(a:unknown,b:unknown)=>JSON.stringify(a??null)===JSON.stringify(b??null);
  return next.flatMap(l=>{const o=was.get(l.id);if(!o)return [];
    const parts=Object.keys({...o,...l}).filter(k=>k!=='settings'&&!same(o[k],l[k])).map(k=>[fieldLabel(collection,k),valueText(collection,k,o[k]),valueText(collection,k,l[k])]);
    const os=o.settings||{},ns=l.settings||{};
    for(const kind of Object.keys({...os,...ns}))for(const k of Object.keys({...os[kind],...ns[kind]}))if(!same(os[kind]?.[k],ns[kind]?.[k]))
      parts.push([settingWords(kind,k),valueText(collection,k,os[kind]?.[k]),valueText(collection,k,ns[kind]?.[k])]);
    return parts.length?[{line:[recordText('who',l.who,knownName),recordText('where',l.where,knownName)].join(' · '),parts}]:[];});
}
/** What changes on a row as plain words (the column's search and sort). */
const changeWords=(collection:string,r:Row)=>{const lines=lineChanges(collection,r);
  return lines.length?lines.map(x=>x.line+': '+x.parts.map(p=>p.join(' ')).join(' · ')).join('; '):changeText(collection,r).map(x=>x.join(' ')).join(' ');};
const baParts=(parts:string[][])=>parts.flatMap(([f,a,b],i)=>[i?el('span',{class:'muted'},' · '):null,
  el('span',{class:'muted'},f+' '),el('span',{class:'ba-before'},a),el('span',{class:'ba-arrow','aria-label':'changes to'},' → '),el('span',{class:'ba-after'},b)]);
const ba=(collection:string,r:Row):Child=>{
  const lines=lineChanges(collection,r);
  if(lines.length)return el('div',{class:'ba ba-lines'},...lines.map(x=>el('div',{class:'ba-line'},el('span',{},x.line+': '),...baParts(x.parts))));
  // A new record (a grant, a leave record, a proposal): "New" and the values it is created with (Skill, Starts, Last
  // day, Evidence…), not its ids, revision or the record it hangs off (the row already names that).
  if(r.after&&Object.keys(r.after).length&&Object.values(r.before||{}).every(v=>v===null||v===undefined))return el('span',{class:'ba'},el('span',{class:'ba-after'},'New'),
    ...newValues(collection,r).flatMap(([f,v])=>[el('span',{class:'muted'},' · '+f+' '),el('span',{class:'ba-after'},v)]));
  const parts=changeText(collection,r);return parts.length?el('span',{class:'ba'},...baParts(parts)):el('span',{class:'muted'},EMPTY_DASH);};
/** Group by person, clinic or tag in Preview and Results: from the record the server returned, else the list's row. */
const related=(run:BulkRun,r:Row)=>{const rec={...(r.target_id?run.rowOf?.(String(r.target_id)):undefined),...r.record} as Record<string,unknown>,ctx=bulkContext();
  const person=run.collection==='people'?nameOf(run,r):rec.person_id?ctx.labelOf('people',String(rec.person_id)):String(rec['person.display_name']||'');
  const clinic=run.collection==='services'?nameOf(run,r):rec.service_id?ctx.labelOf('services',String(rec.service_id)):String(rec['service.name']||'');
  const tags=[...(Array.isArray(rec.tags)?rec.tags:[]),...(Array.isArray(rec['person.tags'])?rec['person.tags'] as unknown[]:[])].map(t=>'#'+String(t).replace(/^#/,''));
  return {person,clinic,tags};};
const relatedColumns=(run:BulkRun,rows:Row[])=>{const seen=rows.map(r=>related(run,r));
  return ([['person','Person',(r:Row)=>related(run,r).person],['clinic','Clinic',(r:Row)=>related(run,r).clinic],['tag','Tag',(r:Row)=>related(run,r).tags]] as const)
    .filter(([k])=>seen.some(x=>k==='tag'?x.tags.length:x[k as 'person'|'clinic']))
    .map(([key,label,facet])=>({key,label,hidden:true,cell:()=>null,text:(r:Row)=>([] as string[]).concat(facet(r)).join(' '),facet:(r:Row)=>facet(r) as string|string[]}));};
/** A row's record by its identity: the list's own name for it, else the record's name or code, else whom and when it is
 *  for (a leave record: "Dr A · 3 Nov 2026 – 5 Nov 2026"); never a generic "Record". */
const nameOf=(run:BulkRun,r:Row)=>{const id=r.target_id||r.record?.id,ctx=bulkContext();
  const rec={...(id?run.rowOf?.(String(id)):undefined),...r.record} as Record<string,unknown>;
  const known=(c:string,x:unknown)=>{const l=x?ctx.labelOf(c,String(x)):'';return l==='Record'?'':l;};
  const own=(id&&run.labelOf?.(String(id)))||rec.display_name||rec.name||rec.short_code||rec.code||known(run.collection,id);
  if(own)return String(own);
  const from=rec.starts_on??rec.starts_at,to=rec.ends_on??rec.ends_at;
  const when=from?valueText(run.collection,from===rec.starts_on?'starts_on':'starts_at',from)+(to?' – '+valueText(run.collection,to===rec.ends_on?'ends_on':'ends_at',to):''):'';
  return [known('people',rec.person_id)||String(rec['person.display_name']||''),when].filter(Boolean).join(' · ')||`Row ${r.index+1}`;};
function choicesOf(collection:string,key:string,f:FieldSpec):Choice[]{
  const own=f.choices?.map(c=>({value:String(c.value),label:String(c.label)}));if(own?.length)return own;
  const given=bulkContext().choices(f,key,collection);if(given?.length)return given;
  const e=(f.schema?.enum||f.schema?.anyOf?.find((x:any)=>x.enum)?.enum) as string[]|undefined;
  return e?e.filter(x=>x!=='').map(x=>({value:x,label:humane(x)})):[];
}

// ---- Entry points ----
/** A change chosen elsewhere (a shortcut or a form of its own): checked on the server, then applied at once when it
 *  is clean, small, not destructive and not governed (the light path), otherwise opened in Preview. */
/** Saved rule lines proposed while their rule has unsaved edits on the Rules page: the proposal would drop those edits,
 *  so every path that proposes from saved lines (Change…, the Sheet, Set a rule number) asks for them first. */
// Checked when the change opens and again before every request that proposes (Preview, a fix's re-check, Apply): the
// rule may be edited on the Rules page while the panel is open.
/** The rules (policy ids) a change proposes: a rule's own records are the rule; its lines name theirs. */
function rulesOf(run:BulkRun,body:BulkBody|null|undefined=run.body){
  const ids=new Set<string>();if(run.collection!=='policy_lines'&&run.collection!=='policies')return ids;
  const add=(x:unknown)=>{if(typeof x==='string'&&x)ids.add(x);};
  withRows(run,()=>{for(const id of run.ids||[])add(run.collection==='policies'?id:run.rowOf?.(id)?.policy_id);});
  for(const sel of [run.selection,body?.selection])for(const p of sel?.where?.filters?.policy_id||[])add(p);
  // A first version (a rule not in use yet) has no policy: it is named by its catalogue entry (bulk.ts ruleKey).
  for(const i of body?.items||[])if((i.item_kind||body?.item_kind)==='rule.propose'){add(i.target_id);
    const entry=(i.payload as {catalogue_id?:unknown}|undefined)?.catalogue_id;if(!i.target_id&&typeof entry==='string')add('catalogue:'+entry);}
  return ids;
}
function draftedRules(run:BulkRun,body:BulkBody|null|undefined=run.body){
  if(![...rulesOf(run,body)].some(ruleHasDraft))return false;
  notify('This rule has unsaved edits on the Rules page: propose or discard them first.','warning');return true;
}
function sheetRefusal(run:BulkRun,body:BulkBody,error:unknown){
  if(!run.sheetRowOf||!(error instanceof ApiError)||error.status<400||error.status>=500)return error;
  const index=(error.details as {failed_index?:number})?.failed_index;
  const id=index!==undefined&&Number.isInteger(index)?body.items?.[index]?.target_id:undefined;
  const row=id&&run.sheetRowOf(id);
  return row?new ApiError(error.code,`Row ${row}: ${error.message}`,error.status,error.details,error.ux):error;
}
const previewRun=(run:BulkRun,body:BulkBody)=>previewBulk(body).catch(e=>{throw sheetRefusal(run,body,e);});
export const runBulk=(run:BulkRun)=>bulkWork(()=>runBulkNow(run));
async function runBulkNow(run:BulkRun){
  if(draftedRules(run))return;
  // Every step after an await belongs to the session it started in: a change begun by another account is dropped.
  const session=sessionKey(),body=run.body!;const p=await previewRun(run,body);
  const confirm=bulkBodyConfirmation(run.collection,body);
  const quick=await light(run,p,!!run.destructive||confirm.preview);if(sessionKey()!==session)return;
  if(quick){
    if(draftedRules(run,body))return;
    const reply=await applyNow(run,body,p);
    if(reply?.async_job&&reply.job)openFlow(run,{step:3,body,preview:p,reply});
    return reply;
  }
  openFlow(run,{step:2,body,preview:p});
}
/** The universal Change form: any field or action of the collection, for every selected record. */
export function openChange(run:BulkRun){
  if(phoneQuery.matches){notify('Bulk changes need a larger screen. Use a computer to change several records together.','warning');return;}
  if(draftedRules(run))return;
  // A type whose fields change by proposing (rules) is governed wherever its Change opens (Propose, waiting for approval).
  openFlow({...run,governed:run.governed??!!vehicle(registry(run.collection))?.governed},{step:1,body:null,preview:null});
}
/** Reopen a change kept to resolve (its skipped or held-back rows), or one sent for independent review, re-checked. */
export async function resolveStaged(run:Omit<BulkRun,'body'>|null,stagedId:string){
  const r=await request<{staged:{id:string;payload:BulkBody;expires_at:string;status?:string;review_role?:string|null};preview:Preview|null;expired?:boolean}>(`/api/bulk/staged/${encodeURIComponent(stagedId)}/reopen`,{method:'POST'});
  if(r.expired||!r.preview){notify(`These kept rows expired on ${departmentDateTime(String(r.staged.expires_at))} and were dropped; History has a note.`,'warning');return;}
  const body={...r.staged.payload,staged_id:stagedId};delete body.only;delete body.apply_ready_only;
  // Opened from a notification: the change names its own collection (its selection, catalogue or item kind).
  const collection=run?.collection||collectionOf(body);
  // An open panel gives way through its own unsaved-changes guard (a finished change's Results holds nothing unsaved).
  openFlow({...(run||{collection,noun:nounOf(collection)}),body,...(r.staged.status==='waiting'?{title:'Review a change sent for approval'}:{})},{step:2,body,preview:bulkSessionOutcomes(r.preview,body,true)});
}
/** A notification's change sent for independent review (`staged_id`), opened in the same Resolve flow. */
export const openStaged=(stagedId:string)=>resolveStaged(null,stagedId);
const collectionOf=(body:BulkBody):string=>{
  const catalogue=typeof body.common?.catalogue==='string'?body.common.catalogue:'',kind=body.item_kind||body.items?.find(i=>i.item_kind)?.item_kind||body.changes?.find(c=>c.item_kind)?.item_kind;
  const all=Object.keys(BULK_COLLECTIONS);
  return body.selection?.collection||(catalogue&&all.find(k=>registry(k)?.catalogue===catalogue))||
    (kind&&(all.find(k=>Object.values(registry(k)?.actions||{}).some(a=>a.kind===kind))))||'people';};
/** Fills a list's notice of its kept rows (openers.ts stagedNotice): "Resolve N". */
export function fillStagedNotice(box:HTMLElement,run:Omit<BulkRun,'body'>){
  const ctx=bulkContext(),{kept,review}=stagedRows();
  const pending=kept?(review?'kept changes and pending reviews':'kept changes'):'pending reviews';
  const kinds=new Set((registry(run.collection) as {item_kinds?:string[]}|undefined)?.item_kinds||[]);
  type Staged={id:string;payload:BulkBody;expires_at:string;status?:string;owner_id?:string};
  let version=0;
  function load(){
    const attempt=++version;
    void readOutcome(()=>request<{items:Staged[]}>('/api/bulk/staged'),r=>!r.items.length).then(result=>{
      if(attempt!==version)return;
      box.replaceChildren();
      if(result.status==='unavailable'){
        box.hidden=false;
        box.append(unavailableNote(pending,result.error,{retry:load,what:pending,compact:true}));
        return;
      }
      box.hidden=true;
      const r=result.data;
      const here=r.items.filter(x=>[x.payload.item_kind,...(x.payload.items||[]).map(i=>i.item_kind),...(x.payload.changes||[]).map(c=>c.item_kind)].some(k=>k&&kinds.has(k))
        &&(!x.payload.common?.catalogue||x.payload.common.catalogue===run.collection));
      const me=ctx.identity?.()||'',reviews=here.filter(x=>x.status==='waiting'&&x.owner_id!==me),mine=here.filter(x=>x.status!=='waiting'&&(!me||x.owner_id===me));
      const rows=(list:typeof here)=>list.reduce((a,x)=>a+(x.payload.items?.length||0),0);
      const parts:Node[]=[];
      if(mine.length)parts.push(el('span',{},`${plural(rows(mine),'row')} of an earlier change kept to resolve · until ${departmentDateTime(mine[0].expires_at)}`),
        ...mine.map(x=>button(mine.length>1?`Resolve ${x.payload.items?.length||0}`:'Resolve',()=>resolveStaged(run,x.id),'secondary small')));
      if(reviews.length)parts.push(el('span',{},`${plural(reviews.length,'change')} sent for independent review · until ${departmentDateTime(reviews[0].expires_at)}`),
        ...reviews.map((x,i)=>button(reviews.length>1?`Review ${i+1}`:'Review',()=>resolveStaged(run,x.id),'secondary small')));
      if(!parts.length)return;
      box.hidden=false;box.replaceChildren(icon('alert'),...parts);
    }).catch(e=>{if(!sessionChanged(e))throw e;});
  }
  load();
}
const rowsOf=(p:Preview|null)=>(p?.items||[]).map(r=>r.result==='ready'&&r.issues?.length?{...r,result:'fixed' as const}:r);
const counted=(rows:Row[])=>{const c={ready:0,unchanged:0,problem:0,waiting:0,fixed:0,skipped:0,changed:0,refused:0,staged:0} as Record<Outcome,number>;for(const r of rows)c[r.result]++;return c;};
export const policyLineLeaverNotice=(run:BulkRun,rows:readonly Row[]):Child|null=>{
  if(run.collection!=='policy_lines' && !(run.collection==='policies' && rows.some(row=>row.leavers||row.action==='rule.propose'||row.item_kind==='rule.propose')))return null;
  const reports=rows.map(row=>row.leavers as RuleLeavers|null|undefined);
  const unknown=rows.some((row,index)=>row.result==='waiting'&&!reports[index]?.complete);
  const leaving=reports.flatMap(report=>report?.leave||[]),joining=reports.flatMap(report=>report?.join||[]);
  if(!unknown&&!leaving.length&&!joining.length)return null;
  if(unknown)return note(LEAVERS_UNKNOWN,'warning');
  const parts=[leaving.length?`${plural(leaving.reduce((count,row)=>count+row.people,0),'person','people')} may leave a mandatory line`:'',
    joining.length?`${plural(joining.reduce((count,row)=>count+row.people,0),'person','people')} may come under a mandatory line`:''].filter(Boolean);
  return note(`Review this rule change carefully: ${parts.join(' and ')}.`,'warning');
};
async function light(run:BulkRun,p:Preview,destructive=!!run.destructive){
  const rows=rowsOf(p),c=counted(rows);
  let bulk_direct_max=0;
  try{bulk_direct_max=(await settings()).bulk_direct_max;}catch(e){if(sessionChanged(e))throw e;}
  return !p.cover_partial&&!p.cover_limited&&!p.published_impact?.count&&!p.draft_impact?.count&&!c.problem&&!c.waiting&&!c.skipped&&c.ready>0&&rows.length<=bulk_direct_max&&!destructive&&!run.governed&&!run.review;
}
/** Apply and tell: the toast says what happened, with the server's one Undo (claimed by notify). */
/** While a rule proposal is being sent, the page's rule editors wait: an edit made then would be dropped when the new
 *  proposal arrives (a draft never outlives a proposal of its rule). The page is inert and busy until the reply is drawn. */
// The rules stay marked while the request is out (another page drawn meanwhile reads them read-only, rule_catalogue.ts);
// `settled` unmarks them once the reply is in (before the page is drawn again), `thaw` also frees the page it began on.
function freezeRules(run:BulkRun,body:BulkBody){
  const rules=rulesOf(run,body),page=rules.size?document.querySelector<HTMLElement>('#main'):null;
  markProposing(rules,true);
  if(page){page.inert=true;page.setAttribute('aria-busy','true');}
  // Each request settles its rules once, however often settled()/thaw() are called.
  // A reply that arrives after a sign-out belongs to the old account: its marks went with that session (reset), and it
  // never releases the next account's.
  const session=sessionKey();
  let done=false;const settled=()=>{if(done)return;done=true;if(sessionKey()===session)markProposing(rules,false);};
  return {settled,thaw:()=>{settled();if(page){page.inert=false;page.removeAttribute('aria-busy');}}};
}
async function applyNow(run:BulkRun,body:BulkBody,p:Preview){
  const hold=freezeRules(run,body);
  try{const reply=await applyBulk(body,p.source_fingerprint);hold.settled();
    markChanged(run,reply);if(!reply.async_job){sayRepeated(said(run,reply),reply.repeated_times);await run.onDone?.(reply);}return reply;}
  finally{hold.thaw();}
}
const changedIds=(reply:Reply)=>reply.items.filter(r=>r.result==='changed'||r.result==='ready'||r.result==='fixed').map(r=>String(r.target_id||r.record?.id||'')).filter(Boolean);
function said(run:BulkRun,reply:Reply){
  const c=counted(reply.items),changed=c.changed+c.ready+c.fixed,kept=reply.staged_count||0;
  // Explicit skips can also be kept for resolution. Count each row only once.
  const skipped=c.skipped-(kept-c.staged);
  return [changed?run.message?typeof run.message==='function'?run.message(changed):run.message.replace('{n}',String(changed)):`${plural(changed,run.noun[0],run.noun[1])} changed`:'',
    c.waiting?`${c.waiting} waiting for approval`:'',skipped>0?`${skipped} skipped`:'',kept?`${kept} kept to resolve`:''].filter(Boolean).join(' · ')||'Nothing needed changing.';
}
function markChanged(run:BulkRun,reply:Reply){if(reply.staged_count)keepRows();const table=run.table||actingList;if(table)markRows(table,changedIds(reply),(reply.undo?.payload?.items as unknown[]|undefined)?.length?reply.undo:undefined);}

// ---- The panel ----
const sameFilter=(a:string[]|undefined,b:string[])=>!!a&&a.length===b.length&&[...a].sort().join('\0')===[...b].sort().join('\0');
const hasStatusCondition=(c:FilterState['conditions']):boolean=>!!c&&c.conditions.some(n=>'conditions' in n?hasStatusCondition(n):n.field==='status');
const fixableProblem=(r:Row)=>r.result==='problem'&&!!r.issues?.some(i=>i.fixable_here);
const unavailableStatus='Unavailable';
const unavailable=(r:Row)=>r.result==='problem'&&!r.issues?.some(i=>i.fixable_here||i.resolutions?.length||i.handoff);
const previewStatus=(r:Row)=>unavailable(r)?unavailableStatus:r.result==='problem'&&!r.issues?.some(i=>i.fixable_here)?PREVIEW.waiting[0]:PREVIEW[r.result][0];

type State={step:1|2|3;body:BulkBody|null;preview:Preview|null;reply?:Reply;rows?:Row[];stale?:boolean;error?:string;cause?:unknown;busy?:boolean;wide?:boolean;fixes?:Record<string,string>;
  /** An Apply that ended without an answer (it may be stored) and what it sent; `saved`: it turned out to be stored. */unsure?:{error:unknown;sent?:string};saved?:boolean;
  /** Dry runs: `gen` numbers each (only the latest reply is shown, over every row asked since), `checking` while one is out. */gen?:number;checking?:boolean;asked?:Set<number>;jobPoll?:AbortController;jobFinished?:boolean};
function openFlow(run:BulkRun,s:State){
  const n=run.ids?.length;
  const title=run.title||`Change ${n?plural(n,run.noun[0],run.noun[1]):run.noun[1]}`;
  s.fixes={...(s.body?.resolutions||{})};s.rows=rowsOf(s.preview);
  // Each new bulk review starts with clean shared table filters so a prior run's tile filter never carries over.
  if(s.step===2)openFiltered('bulk-preview',{});
  else if(s.step===3)openFiltered('bulk-results',{});
  dockPanel({key:'bulk-change',title,width:s.step===1?620:820,className:'bulk-panel',onClose:()=>{s.jobPoll?.abort();s.jobPoll=undefined;},build:d=>{
    let rail:HTMLElement=stepper([]),stage=el('div',{class:'bulk-stage'});
    d.body.append(rail,stage);
    const form=s.step===1||run.preset||!run.body?changeForm(run,d.tryClose):null;
    const go=(step:1|2|3)=>{s.step=step;draw();(stage.querySelector('h3') as HTMLElement|null)?.focus();};
    // Confirmation contract from BULK_COLLECTIONS (shared with single-record actions): withdraw is reasoned and previewed
    // with one-press Apply + Undo; other destructive changes arm Apply.
    const explicitDestructive=():CommandConfirmation[]=>run.destructive?[{preview:true,requireReason:true,armed:true,undoable:true,withdrawal:false,verb:run.verb||'',hint:''}]:[];
    const confirmOf=():CommandConfirmation=>form?form.confirmation:combineConfirmations([...explicitDestructive(),bulkBodyConfirmation(run.collection,s.body||run.body)]);
    const verb=()=>run.verb||confirmOf().verb||'change';
    // A committed change leaves nothing unsaved: the panel's guard starts afresh (no "Not saved" on Esc or ×).
    const committed=()=>d.body.parentElement?.dispatchEvent(new Event('rota-form-saved',{bubbles:true}));
    const width=()=>setPanelWidth(d.panel,s.wide?'100%':s.step===1?'620px':'820px');
    function draw(){
      width();
      const next=stepper(['Change','Preview','Results'].map((t,i)=>{const k=(i+1) as 1|2|3;
        return {title:t,state:k===s.step?'current' as const:k<s.step?'done' as const:undefined,go:()=>go(k),disabled:k>s.step||k===1&&!form||s.step===3&&k<3};}),
        {cls:'stepper bulk-steps'});
      rail.replaceWith(next);rail=next;
      stage.replaceChildren(...(s.step===1?[form!.root]:withRows(run,s.step===2?previewStep:resultsStep)).filter(Boolean) as (Node|string)[]);
      if(s.step===3&&s.reply?.async_job&&s.reply.job&&!s.jobPoll)void pollBulkJob(s.reply.job.id);
      // Preview replaces the pressed control. Only take back focus if the user has not moved elsewhere.
      if(s.step===2&&s.cause instanceof UnavailableChange&&stage.isConnected){
        const active=document.activeElement,alert=stage.querySelector<HTMLElement>('[role=alert]');
        if(alert&&(!active?.isConnected||active===document.body)){alert.tabIndex=-1;alert.focus();}
      }
    }
    // An Apply that may be stored is settled before another change is made from here: a new preview makes it another command,
    // so the server could not tell that it is the same one. Sent again as it was, it keeps its key and needs no question.
    // Returns what to say when the press ends here.
    const settle=async(sent?:string):Promise<string>=>{
      if(s.saved)return SAVED_AFTER_ALL;
      const first=s.unsure;if(!first||!maybeSavedKind(first.error)||sent&&first.sent===sent)return '';
      s.unsure=undefined;  // asked once: the next press is the person's answer
      if(!await savedAfterAll(first.error))return STILL_UNCONFIRMED;
      s.saved=true;committed();return SAVED_AFTER_ALL;
    };
    // Step 1 → 2: the dry run; a clean small change applies at once (the light path) and the panel closes.
    if(form)form.next=()=>bulkWork(async()=>{
      // The mode the clicked button showed: settings arriving while the dry run is out never turn Preview into Apply.
      const applying=form.applies(),stop=s.unsure||s.saved?await settle():'';if(stop)throw new Error(stop);
      // Whether it requires preview comes from the body just read (read() updates confirmation), never from fields changed during the dry run.
      const body=await form.read(),needsPreview=confirmOf().preview;if(draftedRules(run,body))return;s.body=body;s.fixes={};s.error='';
      const session=sessionKey(),mine=s.gen=(s.gen||0)+1;
      // The light path only behind a button that says Apply: a button labelled Preview never applies.
      const p=await previewBulk(body),quick=applying&&await light(run,p,needsPreview);
      if(sessionKey()!==session||s.gen!==mine)return;
      if(quick){
        if(draftedRules(run,body))return;
        const reply=await applyNow(run,body,p).catch(e=>{if(maybeSavedKind(e))s.unsure={error:e};throw e;});
        if(reply?.async_job&&reply.job){s.reply=reply;s.rows=[];go(3);return;}
        if(d.body.isConnected)d.close();return;
      }
      s.preview=p;s.rows=rowsOf(p);s.stale=false;
      openFiltered('bulk-preview',s.rows.some(fixableProblem)?{status:[PREVIEW.problem[0]]}:{});
      go(2);
    });
    // A fix re-checks only the rows it touches (dry run `only`); the counts update in place.
    // A newer fix re-checks every row asked since the last reply, so an older reply (slower, or reversed) is dropped and
    // Apply waits for the latest one: its rows and fingerprint are what Apply sends.
    // `gen` only grows (every dry run takes the next one); `checking` says one is in flight.
    const recheck=(indexes:number[])=>bulkWork(async()=>{
      if(s.cause instanceof UnavailableChange||draftedRules(run,s.body))return;
      const mine=s.gen=(s.gen||0)+1;s.checking=true;s.asked=new Set([...(s.asked||[]),...indexes]);draw();
      const body={...s.body!,resolutions:{...s.fixes},...(s.preview?.published_impact?{}:{only:[...s.asked]})};
      let p:Preview;
      try{p=await previewRun(run,body);}catch(e){if(!sessionChanged(e)&&s.gen===mine){s.checking=false;s.asked=undefined;s.error=(e as Error).message;s.cause=e;draw();}return;}
      if(s.gen!==mine)return;
      s.checking=false;s.asked=undefined;
      const before=s.rows!,by=new Map(rowsOf(p).map(r=>[r.index,r]));
      s.rows=before.map(r=>by.get(r.index)||r);s.preview={...p,items:s.rows};
      // A status filter that held rows before a fix and now holds none (the last problem fixed) clears so the fix is seen.
      const current=tableFilters('bulk-preview'),activeStatus=current.status;
      if(activeStatus?.length){
        const had=before.some(r=>activeStatus.includes(previewStatus(r))),still=s.rows.some(r=>activeStatus.includes(previewStatus(r)));
        if(had&&!still){const next={...current};delete next.status;openFiltered('bulk-preview',next,tableSearch('bulk-preview'));}
        else if(activeStatus.includes(PREVIEW.fixed[0])&&activeStatus.includes(PREVIEW.ready[0])&&!s.rows.some(r=>r.result==='fixed')){
          openFiltered('bulk-preview',{...current,status:[PREVIEW.ready[0]]},tableSearch('bulk-preview'));
        }
      }
      draw();
    });
    const fix=(keys:{index?:number;group?:string}[],id:string|null)=>{
      // Undo fix on a row fixed with its group (a group's fix is kept under the group's key): the group's fix is undone.
      if(!id)keys=keys.flatMap(k=>{const g=k.index===undefined?undefined:s.rows!.find(r=>r.index===k.index)?.issues?.map(i=>i.group_key).find(x=>x in s.fixes!);return g?[k,{group:g}]:[k];});
      for(const k of keys){const key=k.group??String(k.index);if(id)s.fixes![key]=id;else delete s.fixes![key];}
      const idx=new Set<number>();for(const k of keys){if(k.index!==undefined)idx.add(k.index);else for(const r of s.rows!)if(r.issues?.some(i=>i.group_key===k.group))idx.add(r.index);}
      return recheck([...idx]);
    };
    function previewStep():Child[]{
      const back=run.back?button(`← ${run.back.label}`,()=>{d.close();run.back!.run();},'secondary'):form?button('← Back',()=>go(1),'secondary'):null;
      const cause=s.cause;
      if(cause instanceof UnavailableChange){
        form?.refuse(cause);
        return [note(cause.message,'error',cause),el('div',{class:'bulk-foot'},back,button('Close',d.tryClose))];
      }
      if(s.saved)return [note(SAVED_AFTER_ALL,'warning'),el('div',{class:'bulk-foot'},button('Close',d.tryClose))];
      const rows=s.rows!,c=counted(rows),here=rows.filter(fixableProblem).length,blocked=rows.filter(unavailable).length,other=c.problem-here-blocked;
      // What Apply sends: ready and fixed rows, and proposals (they go for approval on their own).
      const ready=c.ready+c.fixed,total=rows.length,send=ready+c.waiting;
      const valuesFor={
        unavailable:[unavailableStatus],
        ready:c.ready&&c.fixed?[PREVIEW.ready[0],PREVIEW.fixed[0]]:c.fixed?[PREVIEW.fixed[0]]:[PREVIEW.ready[0]],
        unchanged:[PREVIEW.unchanged[0]],
        problem:[PREVIEW.problem[0]],
        waiting:[PREVIEW.waiting[0]],
      };
      const tiles=new Map<string,{button:HTMLButtonElement;values:string[]}>();
      const syncTiles=(state:FilterState)=>{
        const active=!hasStatusCondition(state.conditions)?state.filters.status:undefined;
        for(const {button:b,values} of tiles.values())b.setAttribute('aria-pressed',String(sameFilter(active,values)));
      };
      let table:ReturnType<typeof dataTable<Row>>;
      const tile=(key:keyof typeof valuesFor,label:string,count:number,glyph:Parameters<typeof icon>[0],tone:Tone)=>{
        const values=valuesFor[key];
        const b=el('button',{type:'button',class:`bulk-tile ${tone}`,'aria-pressed':'false'},icon(glyph),el('strong',{},String(count)),el('span',{},label)) as HTMLButtonElement;
        b.addEventListener('click',()=>{
          const cur=table.filters();
          const pressed=!hasStatusCondition(cur.conditions)&&sameFilter(cur.filters.status,values);
          table.setFilter('status',pressed?[]:values);
        });
        tiles.set(key,{button:b,values});
        return b;
      };
      const tileRow=el('div',{class:'bulk-tiles',role:'group','aria-label':'Results of the check'},tile('ready','ready',ready,'check','draft'),tile('unchanged','no change needed',c.unchanged,'close','neutral'),
        tile('problem','to resolve here',here,'alert','err'),blocked?tile('unavailable','unavailable',blocked,'alert','err'):null,tile('waiting','waiting for someone else',c.waiting+other,'clock','info'));
      const problemOf=(r:Row)=>r.issues?.[0];
      const groupOf=(r:Row)=>r.result==='fixed'?'Fixed · '+(problemOf(r)?.message||''):r.result==='problem'?problemOf(r)!.message:r.result==='waiting'?'Waiting for approval':r.result==='skipped'?'Skipped':r.result==='unchanged'?'No change needed':'Ready';
      const fixMenu=(anchor:HTMLElement,keys:{index?:number;group?:string}[],issue:Issue)=>menu(anchor,'Fixes',
        (issue.resolutions||[]).map(x=>({label:x.label,icon:x.id==='skip'?'close' as const:'check' as const,run:()=>fix(keys,x.id)})),{placement:'below-end'});
      table=dataTable<Row>({id:'bulk-preview',noun:['row','rows'],rows,rowId:r=>String(r.index),pageSize:100,groupLimit:20,
        defaults:{group:'problem'},
        onViewChange:syncTiles,
        columns:[...relatedColumns(run,rows),
          {key:'status',label:'Status',text:r=>unavailable(r)?unavailableStatus:PREVIEW[r.result][0],facet:previewStatus,
            cell:r=>r.result==='waiting'?statusBadge('waiting',PREVIEW.waiting[0]):badge(unavailable(r)?unavailableStatus:PREVIEW[r.result][0],PREVIEW[r.result][1])},
          {key:'record',label:'Record',text:r=>nameOf(run,r),cell:r=>{const id=r.target_id;const open=bulkContext().open;
            return id&&open?button(nameOf(run,r),()=>open(run.collection,String(id)),'',{class:'link-button'}):nameOf(run,r);}},
          {key:'change',label:'What changes',text:r=>changeWords(run.collection,r),cell:r=>ba(run.collection,r)},
          {key:'problem',label:'Problem',text:groupOf,facet:groupOf,ordered:true,cell:r=>{const i=problemOf(r);if(!i||r.result==='ready')return '';
            return el('span',{},i.message,...(i.handoff?[' ',el('a',{href:i.handoff.route,class:'link-button'},'See who approves')]:[]));}},
          {key:'fix',label:'Fix',sort:false,cell:r=>{const i=problemOf(r);if(r.result==='fixed')return button('Undo fix',()=>fix([{index:r.index}],null),'ghost small');
            if(r.result!=='problem'||!i?.resolutions?.length)return '';const b=button('Fix',()=>fixMenu(b,[{index:r.index}],i),'secondary small',{'aria-haspopup':'menu','aria-label':'Fix '+nameOf(run,r)});b.append(icon('chevronDown'));return b;}},
        ],
        // Selected rows take one fix together (the fixes they share).
        bulk:ids=>{
          const selected=new Set(ids),picked=rows.filter(r=>selected.has(String(r.index))&&r.result==='problem');
          const shared=(picked[0]?.issues?.[0]?.resolutions||[]).filter(x=>picked.every(r=>r.issues?.[0]?.resolutions?.some(y=>y.id===x.id)));
          return shared.map((x,i)=>({label:x.label,icon:x.id==='skip'?'close' as const:'check' as const,primary:i===0,run:(chosen:string[],done:()=>void)=>fix(chosen.map(id=>({index:Number(id)})),x.id).then(done)}));},
        // A problem group's header: its best fix as a split button (others in its menu) and Skip all.
        groupAction:(_,group)=>{const i=group[0]?.result==='problem'?group[0].issues?.[0]:undefined;if(!i?.resolutions?.length||!group.every(r=>r.issues?.[0]?.group_key===i.group_key))return null;
          const best=i.resolutions.find(x=>x.best)||i.resolutions.find(x=>x.id!=='skip');
          // A server group may also include an unavailable row whose fixes have been withheld.
          const keys=blocked?group.map(r=>({index:r.index})):[{group:i.group_key}];
          const more=opens(el('button',{type:'button',class:'button secondary small bulk-split-more','aria-label':'Other fixes'},icon('chevronDown')),'menu');
          more.addEventListener('click',()=>fixMenu(more,keys,i));
          return el('span',{class:'bulk-group-fix'},...(best?[el('span',{class:'bulk-split'},button(best.label,()=>fix(keys,best.id),'primary small'),more)]:[]),
            ...(i.resolutions.some(x=>x.id==='skip')?[button('Skip all',()=>fix(keys,'skip'),'ghost small')]:[]));}});
      syncTiles(table.filters());
      const apply=button(s.busy?'Applying…':run.governed?`Propose ${send}`:`Apply ready rows (${send}) → Results`,()=>bulkWork(applyStep),'primary',{disabled:!send||s.busy||s.stale||!!s.checking||s.preview?.cover_partial===true,why:s.busy?'Applying…':s.checking?'Checking…':s.stale?'The records changed: check again first.':'No ready rows to send.'});
      if(confirmOf().armed&&send)armed(apply,`Confirm ${verb().toLowerCase()} ${send}?`);
      return [el('h3',{tabindex:-1},'Preview — nothing saved yet'),
        ...(run.reviewNote?[el('p',{class:'muted'},run.reviewNote)]:[]),
        tileRow,
        el('p',{class:'bulk-sum muted',role:'status'},`${ready} ready + ${c.unchanged} no change + ${here} to resolve${blocked?` + ${blocked} unavailable`:''} + ${c.waiting+other} waiting${c.skipped?` + ${c.skipped} skipped`:''} = ${total}`),
        ...(s.preview?.cover_partial?[note('The full duty impact could not be checked. Nothing has been saved.','warning')]
          :s.preview?.published_impact?coverLines(s.preview):[]),
        ...(!c.problem&&total?[el('p',{class:'bulk-clear'},icon('check'),'All clear — nothing to resolve')]:[]),
        ...(s.preview?.undoable===false?[note('undo_partial' in s.preview&&s.preview.undo_partial?'Undo will not restore removed records or erased personal details. Other changes can be undone.':'This change cannot be undone once applied.','warning')]:[]),
        ...repeatedNote(s.preview?.repeated_times,false),
        ...(total?[run.previewNotice?.(rows)||policyLineLeaverNotice(run,rows)||'']:[]),
        ...(s.stale?[el('div',{class:'bulk-stale'},s.error?note(s.error,'error',s.cause):note('Things changed since the preview.','warning'),button('Preview again',()=>again(),'secondary small'))]:
          s.error?[note(s.error,'error',s.cause)]:[]),
        ...(run.back?[el('p',{class:'muted bulk-keep'},`Editing the ${run.back.label.replace(/^Back to /i,'')} re-checks this preview.`)]:[]),
        ...(s.busy?[el('div',{class:'bulk-progress',role:'status'},el('div',{class:'bulk-progress-bar'}),el('span',{},`Applying ${plural(send,'change')}… you can close this panel; you will be told when it is done.`))]:[]),
        table.root,
        el('div',{class:'bulk-foot'},back,el('span',{class:'grow'}),button(s.wide?'Narrower':'Wider',()=>{s.wide=!s.wide;width();},'ghost small'),apply)];
    }
    const again=()=>bulkWork(async()=>{if(s.cause instanceof UnavailableChange||draftedRules(run,s.body))return;s.stale=false;s.error='';const mine=s.gen=(s.gen||0)+1;s.checking=true;s.asked=undefined;draw();
      try{const p=await previewRun(run,{...s.body!,resolutions:{...s.fixes}});if(s.gen!==mine)return;s.preview=p;s.rows=rowsOf(p);}
      catch(e){if(sessionChanged(e)||s.gen!==mine)return;s.stale=true;s.error=(e as Error).message;s.cause=e;}
      s.checking=false;draw();});
    async function applyStep(){
      if(s.cause instanceof UnavailableChange||draftedRules(run,s.body))return;
      const rows=s.rows!,held=rows.some(r=>r.result==='problem'||r.result==='skipped');
      const body={...s.body!,resolutions:s.fixes,...(held?{apply_ready_only:true}:{})};
      const sent=JSON.stringify([body,s.preview!.source_fingerprint]);
      s.busy=true;s.error='';draw();
      let reply:Reply;const hold=freezeRules(run,body);
      try{const stop=s.unsure?await settle(sent):'';if(stop)throw new Error(stop);
        reply=await applyBulk(body,s.preview!.source_fingerprint);}
      catch(e){hold.thaw();s.busy=false;if(maybeSavedKind(e))s.unsure={error:e,sent};if(sessionChanged(e))return;
        const refusal=sheetRefusal(run,body,e) as Error;
        s.stale=e instanceof ApiError&&e.code.startsWith('STALE_');
        if(!s.stale||refusal!==e){s.error=refusal.message;s.cause=refusal;}
        if(d.body.isConnected)draw();else notify(refusal.message,'error',undefined,refusal);return;}
      s.busy=false;s.reply=reply;markChanged(run,reply);committed();
      hold.settled();
      if(!reply.async_job){sayRepeated(said(run,reply),d.body.isConnected?[]:reply.repeated_times);try{await run.onDone?.(reply);}finally{hold.thaw();}}
      else hold.thaw();
      // A reviewed change always ends on Results (with its Undo), however clean: the panel never closes by itself.
      // The dock reuses its aside for another bulk-change review (d.panel stays connected): only our own body says we are still shown.
      if(!d.body.isConnected)return;
      openFiltered('bulk-results',{});go(3);  // Results start with every row (a Preview tile's filter means nothing there)
    }
    async function pollBulkJob(jobId:string){
      const session=sessionKey(),stop=new AbortController();s.jobPoll=stop;
      while(d.body.isConnected&&sessionKey()===session&&!stop.signal.aborted){
        try{
          const job=await request<BulkJob>(`/api/bulk/jobs/${encodeURIComponent(jobId)}`,{signal:stop.signal});
          if(!d.body.isConnected||stop.signal.aborted||sessionKey()!==session)return;
          if(!s.reply)return;
          s.reply={...s.reply,job};draw();
          if(['completed','partial','failed','cancelled'].includes(job.status)){
            if(!s.jobFinished){s.jobFinished=true;s.reply={...s.reply,job};sayRepeated(job.status==='completed'?'Bulk change completed':`Bulk change ${job.status}`,job.status==='completed'?[]:undefined);await run.onDone?.(s.reply);}
            return;
          }
          await new Promise<void>(resolve=>{const timer=window.setTimeout(resolve,1000);stop.signal.addEventListener('abort',()=>{window.clearTimeout(timer);resolve();},{once:true});});
        }catch(error){if(sessionChanged(error)||stop.signal.aborted)return;s.error=(error as Error).message;draw();return;}
      }
    }
    function asyncJobStep(job:BulkJob){
      const terminal=['completed','partial','failed','cancelled'].includes(job.status),pct=Math.max(0,Math.min(100,job.percent));
      const progress=el('progress',{class:'bulk-determinate-progress',max:String(job.total_items),value:String(job.processed_items),'aria-label':'Bulk change progress','aria-valuenow':String(job.processed_items),'aria-valuemax':String(job.total_items)}) as HTMLProgressElement;
      const cancel=button('Cancel',async()=>{try{await request(`/api/bulk/jobs/${encodeURIComponent(job.id)}/cancel`,{method:'POST'});notify('Cancellation requested.','info');}catch(e){notify((e as Error).message,'error',undefined,e);}},'secondary small',{disabled:terminal||job.cancel_requested,why:terminal?'The job is already finished.':job.cancel_requested?'Cancellation is already requested.':''});
      const retry=s.error?button('Retry',()=>{s.error='';s.jobPoll=undefined;void pollBulkJob(job.id);draw();},'secondary small'):null;
      return [el('h3',{tabindex:-1},terminal?'Bulk change finished':'Bulk change in progress'),...(s.error?[note(s.error,'error'),el('div',{class:'bulk-foot'},retry,el('span',{class:'grow'}),button('Close',()=>d.close(),'secondary'))]:[]),el('div',{class:'bulk-progress bulk-determinate'},progress,el('div',{role:'status'},`${pct}% · ${job.processed_items} / ${job.total_items} processed · ${job.changed_items} applied · ${job.failed_items} failed`),!terminal?cancel:el('span',{class:'muted'},job.status)),...(terminal?[el('p',{class:'bulk-sum'},String(job.result_summary?.undo_instructions||`Status: ${job.status}.`)),el('div',{class:'bulk-foot'},el('span',{class:'grow'}),button('Close',()=>d.close(),'primary'))]:[])];
    }
    function resultsStep():Child[]{
      if(s.reply?.async_job&&s.reply.job)return asyncJobStep(s.reply.job);
      const reply=s.reply!,by=new Map(reply.items.map(r=>[r.index,r]));
      const outcome=(r:Row):Result=>{const x=by.get(r.index);// Kept as a staged change (Resolve reopens it) reads Skipped; Refused is only what the server refused outright.
        return !x||x.result==='problem'||x.result==='refused'?'refused':x.result==='changed'||x.result==='ready'||x.result==='fixed'?'changed':x.result==='waiting'?'waiting':x.result==='skipped'||x.result==='staged'?'skipped':'unchanged';};
      const all=s.rows!.map(r=>({...r,...(by.get(r.index)||{}),out:outcome(r)}));
      const counts=Object.fromEntries((Object.keys(RESULT) as Result[]).map(k=>[k,all.filter(r=>r.out===k).length]));
      const tiles=new Map<Result,{button:HTMLButtonElement;values:string[]}>();
      const syncTiles=(state:FilterState)=>{
        const active=!hasStatusCondition(state.conditions)?state.filters.status:undefined;
        for(const {button:b,values} of tiles.values())b.setAttribute('aria-pressed',String(sameFilter(active,values)));
      };
      let table:ReturnType<typeof dataTable<typeof all[number]>>;
      const filter=(k:Result)=>{const values=[RESULT[k][0]];
        const b=el('button',{type:'button',class:`bulk-tile ${RESULT[k][1]}`,'aria-pressed':'false'},el('strong',{},String(counts[k])),el('span',{},RESULT[k][0])) as HTMLButtonElement;
        b.addEventListener('click',()=>{
          const cur=table.filters();
          const pressed=!hasStatusCondition(cur.conditions)&&sameFilter(cur.filters.status,values);
          table.setFilter('status',pressed?[]:values);
        });
        tiles.set(k,{button:b,values});
        return b;};
      const tileRow=el('div',{class:'bulk-tiles',role:'group','aria-label':'What happened'},...(Object.keys(RESULT) as Result[]).map(filter));
      const resolve=reply.staged?.id?button(`Resolve ${reply.staged_count}`,()=>resolveStaged(run,reply.staged!.id),'secondary small'):null;
      table=dataTable<typeof all[number]>({id:'bulk-results',noun:['row','rows'],rows:all,rowId:r=>String(r.index),pageSize:100,
        onViewChange:syncTiles,
        columns:[...relatedColumns(run,all) as Column<typeof all[number]>[],
          {key:'status',label:'Status',text:r=>RESULT[r.out][0],facet:r=>RESULT[r.out][0],cell:r=>r.out==='waiting'?statusBadge('waiting',RESULT.waiting[0]):badge(RESULT[r.out][0],RESULT[r.out][1])},
          {key:'record',label:'Record',text:r=>nameOf(run,r),cell:r=>{const id=r.target_id;const open=bulkContext().open;
            return id&&open?button(nameOf(run,r),()=>open(run.collection,String(id)),'',{class:'link-button','aria-label':'Open '+nameOf(run,r)}):nameOf(run,r);}},
          {key:'change',label:'Before → after',text:r=>changeWords(run.collection,r),cell:r=>ba(run.collection,r)},
          {key:'why',label:'Why',text:r=>r.out==='refused'||r.out==='skipped'?r.issues?.[0]?.message||'':'',cell:r=>r.out==='refused'||r.out==='skipped'?r.issues?.[0]?.message||'Kept to resolve':''},
        ]});
      syncTiles(table.filters());
      const undo=reply.undo?.payload&&(reply.undo.payload.items as unknown[]|undefined)?.length?holdOnRefusal(button('Undo the whole change',async()=>{
        const r=await command('bulk.apply',reply.undo!.payload);await applyUndone([{kind:'bulk.apply',result:r}]);notify('Undone. The previous values are back.');if(d.body.isConnected)d.close();},'secondary')):null;
      return [el('h3',{tabindex:-1},run.governed?'Proposed · waiting for approval':'Results'),
        tileRow,
        ...repeatedNote(reply.repeated_times),
        ...(counts.skipped&&run.skippedNote?[note(run.skippedNote,'warning')]:[]),
        ...(resolve?[el('div',{class:'bulk-staged-note'},icon('alert'),el('span',{},`${plural(reply.staged_count,'row')} kept to resolve.`),resolve)]:[]),
        table.root,
        el('div',{class:'bulk-foot'},undo,el('a',{href:'#system/audit',class:'link-button'},'Audit entry'),el('span',{class:'grow'}),button('Close',()=>d.close(),'primary'))];
    }
    draw();
  }});
}

// ---- The universal Change form (step 1) ----
const HOW:Record<string,string>={set:'Set to',clear:'Clear',move_by:'Move by days',add:'Add',remove:'Remove',give:'Give',end:'End',extend:'Extend'};
/** "Now": the spread of a field's current values among the selected records, as the list read them from the server
 *  ("30 Nov 2026 · 88  Not set · 3"), the most common first; nothing when the list does not hold the field. A blank last
 *  day reads Until changed, as a relationship without an end does. */
function nowValues(run:BulkRun,key:string):[string,number][]{
  const rows=(run.ids||[]).map(id=>run.rowOf?.(id)).filter((r):r is Record<string,unknown>=>!!r&&key in r);if(!rows.length)return [];
  // Choices can scan the whole catalogue. Index them only for this summary, keeping the first match as find does.
  let labels:Map<string,string>|undefined;
  const label=(spec:FieldSpec,value:string)=>{
    if(!labels){
      labels=new Map();
      for(const c of choicesOf(run.collection,key,spec))if(!labels.has(c.value))labels.set(c.value,c.label);
    }
    return labels.get(value);
  };
  const m=new Map<string,number>();for(const r of rows){const v=valueText(run.collection,key,r[key],label);const t=v===EMPTY_DASH?LAST_DAY.has(key)?'Until changed':'Not set':v;m.set(t,(m.get(t)||0)+1);}
  const all=[...m.entries()].sort((a,b)=>b[1]-a[1]);return all.length>4?[...all.slice(0,3),[`${all.length-3} other values`,all.slice(3).reduce((a,x)=>a+x[1],0)]]:all;
}
/** The kind that carries field changes (the collection's edit / update / update-dates command); records whose one
 *  action is a proposal (rule lines) change their fields by proposing, approved by another person. */
const vehicle=(spec:ReturnType<typeof registry>)=>{const all=Object.values(spec?.actions||{});
  // Rules and their lines change their fields by proposing (the type's own `propose`, as the Sheet's edits do).
  return all.find(a=>a.kind==='catalogue.update'||/\.update(_dates)?$/.test(a.kind))||(spec?.actions.propose?.kind==='rule.propose'?spec.actions.propose:undefined);};
/** Whether the Change form has an input for a field: a free-form object (a rule's Settings, Attributes) has none, so it
 *  is not offered (its own screen edits it); who / where conditions and rule numbers have theirs. */
// A structured value (a Definition, a rule line, entries or participants: a $ref, an object, a list of objects) has no
// input here (its own editor changes it); only Conditions and line numbers have theirs.
// A quota line's Counting window has its own editor (the line panel's, rule_catalogue.ts countingWindowEditor).
const formEditable=(f:FieldSpec,key:string)=>{const refs=JSON.stringify(f.schema||{});
  if(key==='counting'||refs.includes('#/$defs/Conditions')||refs.includes('#/$defs/LineNumber'))return true;
  const plain=f.schema?.anyOf?.find((x:any)=>x.type!=='null')||f.schema||{},items=plain.items||{};
  return !plain.$ref&&plain.type!=='object'&&!(plain.type==='array'&&(items.$ref||items.type==='object'));};
const actionLabel=(key:string,a:ActionSpec)=>a.label||({authorise:'Authorise also at…',rank:'Give a rank',grant:'Grant a skill',record_leave:'Record leave',rule_number:'Set a rule number…',programme:'Add to a programme'} as Record<string,string>)[key]||humane(key);
export {switchesOff};
const IDENTITY=new Set(['name','display_name','short_code','staff_number']);
function changeForm(run:BulkRun,close:()=>void){
  const spec=registry(run.collection)!,ctx=bulkContext(),edit=vehicle(spec);
  const can=(a?:ActionSpec)=>!!a&&ctx.permits(...a.roles);
  // A name, short code or staff number says which record it is: changed one record at a time, never for several at once
  // (UX review P-01), unless a shortcut presets it. shortcut: the identity fields are named here; a registry flag
  // (`identity: true` from the contracts) replaces the list once another collection needs one.
  const several=!run.ids||run.ids.length>1,preset=new Set((run.preset||[]).map(p=>p.field));
  const fields=can(edit)?Object.entries(spec.fields).filter(([k,f])=>formEditable(f,k)&&(!several||!IDENTITY.has(k)||preset.has(k))):[];
  // A record with its own Tags field (people) changes tags there: the tag-members action is the same idea, not offered
  // twice (P-07). The server keeps both commands in step (tags.py).
  const acts=Object.entries(spec.actions).filter(([,a])=>a!==edit&&can(a)&&!a.governed&&!(a.kind==='tag.members'&&fields.some(([k])=>k==='tags')));
  const choices:Choice[]=[...fields.map(([k,f])=>({value:'f:'+k,label:f.label||humane(k),group:`Fields of a ${run.noun[0]}`})),
    ...acts.map(([k,a])=>({value:'a:'+k,label:actionLabel(k,a),group:'Actions'}))];
  type Line={what:string;read:()=>Promise<BulkChange|null>;confirmation:()=>CommandConfirmation};
  const lines:Line[]=[];
  const list=el('div',{class:'cond-list bulk-changes'}),root=el('form',{class:'bulk-form',novalidate:true});
  const reason=area('Reason','',2);reason.input.maxLength=REASON_LIMITS.max;
  const error=el('div',{'aria-live':'assertive'});
  const explicitConfirm=():CommandConfirmation[]=>run.destructive?[{preview:true,requireReason:true,armed:true,undoable:true,withdrawal:false,verb:run.verb||'',hint:''}]:[];
  const currentConfirm=()=>combineConfirmations([...explicitConfirm(),...lines.map(l=>l.confirmation())]);
  const syncReason=(c:CommandConfirmation)=>{
    reason.input.required=c.requireReason;
    if(c.requireReason)reason.input.minLength=REASON_LIMITS.min;else reason.input.removeAttribute('minlength');
    reason.input.placeholder=c.requireReason?'Required — why this change is made':'Optional note';
  };
  // Confirmation facts of the change last read: read anew each time, so going Back and choosing another change updates Apply.
  const refuse=(cause:UnavailableChange)=>{
    disabledWhy(holdAfterPress(next,()=>true),cause.message,[],undefined,true);
    error.replaceChildren(note(cause.message,'error',cause),button('Close',close));
  };
  const out={root,refuse,confirmation:combineConfirmations(explicitConfirm()),next:async()=>{},applies:()=>applies(),read:async():Promise<BulkBody>=>{
    const changes=(await Promise.all(lines.map(l=>l.read()))).filter(Boolean) as BulkChange[];
    if(!changes.length)throw new Error('Choose what to change.');
    const confirm=combineConfirmations([...explicitConfirm(),bulkChangeConfirmation(run.collection,changes)]);
    out.confirmation=confirm;
    if(confirm.requireReason&&reason.input.value.trim().length<REASON_LIMITS.min)
      throw new Error(confirm.withdrawal?'Give a reason for withdrawing these records.':'Give a reason: this change ends or removes records.');
    const targets=withRows(run,()=>{
      const ids=run.ids;
      if(!ids)return {selection:run.selection};
      // Saved rule lines propose one version per rule: chosen lines go as these lines of their rule versions.
      if(run.collection==='policy_lines'&&edit?.kind==='rule.propose')
        return {selection:lineSelection(ids.map(id=>String(run.rowOf?.(id)?.policy_id||'')).filter(Boolean),ids)};
      return {items:ids.map(id=>{
        const revision=run.revision?.(id);
        return {target_id:id,...(revision!==undefined?{expected_revision:revision}:{})};
      })};
    });
    return {...(changes.some(c=>c.field)&&edit?{item_kind:edit.kind}:{}),...(spec.catalogue?{common:{catalogue:spec.catalogue}}:{}),
      ...targets,changes,reason:routineReason(reason.input.value,!confirm.requireReason)};}};
  function line(start?:BulkChange){
    const what=select('What to change',choices,start?.field?'f:'+start.field:start?.item_kind?'a:'+(acts.find(([,a])=>a.kind===start.item_kind)?.[0]||''):'');
    const how=el('span',{class:'bulk-how'}),value=el('span',{class:'bulk-value cond-rest'});
    let read:()=>Promise<BulkChange|null>=async()=>null,confirm:()=>CommandConfirmation=()=>commandConfirmation(null);
    const me:Line={what:what.input.value,read:()=>read(),confirmation:()=>confirm()};
    const remove=el('button',{type:'button',class:'icon-button bare cond-x','aria-label':'Remove this change'},icon('close'));
    const now=el('div',{class:'now-values',hidden:true});
    const row=el('div',{class:'cond-row'},el('div',{class:'cond-join'},el('span',{class:'cond-where'},lines.length?'and':'Change')),el('div',{class:'cond-line'},what.wrap,how,value,remove,now));
    remove.addEventListener('click',()=>{lines.splice(lines.indexOf(me),1);row.remove();relabel();});
    const paint=()=>{
      const [type,key]=what.input.value.split(/:(.*)/s);me.what=what.input.value;
      // Nothing chosen yet (a new line starts empty): the select's own "Choose…" asks for it.
      if(!key){how.replaceChildren();value.replaceChildren();now.hidden=true;read=async()=>null;confirm=()=>commandConfirmation(null);return;}
      const spread=type==='f'?withRows(run,()=>nowValues(run,key)):[];now.hidden=!spread.length;
      now.replaceChildren(el('span',{class:'muted'},'Now'),...spread.map(([v,n])=>el('span',{class:'now-chip'},v,el('span',{class:'sr-only'},': '),el('b',{},String(n)))));
      if(type==='a'){const a=spec.actions[key],c=commandConfirmation(a,actionLabel(key,a));how.replaceChildren();
        confirm=()=>c;
        const inputs=Object.entries(a.fields||{}).map(([k,f])=>[k,widget(run.collection,k,f,'set',!f.required,a.kind)] as const);
        value.replaceChildren(...inputs.map(([,w])=>el('div',{class:'field'},w.node)),...(inputs.length?[]:[el('span',{class:'muted'},c.hint)]));
        read=async()=>{const payload:Record<string,unknown>={};for(const [k,w] of inputs){const v=await w.read();if(v!==undefined)payload[k]=v;}return {item_kind:a.kind,payload};};return;}
      const f=spec.fields[key],ways=(f.how||['set']).filter(h=>h!=='clear'||!f.required);
      const h=select('How',ways.map(x=>({value:x,label:HOW[x]||humane(x)})),start?.field===key&&start.how?start.how:ways[0]);
      const draw=()=>{const w=widget(run.collection,key,f,h.input.value);value.replaceChildren(w.node);
        confirm=()=>key==='active'&&h.input.value==='set'&&(value.querySelector('select') as HTMLSelectElement|null)?.value==='false'?SWITCH_OFF_CONFIRMATION:commandConfirmation(null);
        read=async()=>{const v=await w.read();return {field:key,how:h.input.value,...(h.input.value==='clear'?{}:{value:v})};};};
      h.input.addEventListener('change',draw);how.replaceChildren(h.wrap);draw();
    };
    what.input.addEventListener('change',paint);paint();
    lines.push(me);list.append(row);return row;
  }
  const relabel=()=>{list.querySelectorAll('.cond-where').forEach((n,i)=>n.textContent=i?'and':'Change');label();};
  const add=button('+ Add another change',()=>{const r=line();r.querySelector<HTMLElement>('select')?.focus();},'',{class:'link-button'});
  if(!choices.length)root.append(note('You may not change these records.','info'));
  else{for(const p of run.preset?.length?run.preset:[undefined])line(p);}
  // Checking says so; a failed check keeps the form as it is, with Try again.
  // The button says what it does: "Apply N changes" when a clean result applies at once (the light path: N records, at
  // most the department's Most applied directly, not governed or preview-required), else "Preview →", which only previews.
  let max=-1;
  const applies=(c=currentConfirm())=>!!run.ids&&run.ids.length<=max&&!run.governed&&!c.preview;
  const direct=el('span',{class:'muted bulk-direct',hidden:true},'Anything to resolve opens Preview first.');
  const preflight=el('span',{class:'bulk-preflight muted',role:'status','aria-live':'polite'},'');
  const label=()=>{const c=currentConfirm();syncReason(c);const on=applies(c);next.textContent=on?`Apply ${plural(run.ids!.length,'change')}`:'Preview →';direct.hidden=!on;};
  // Checking says so; a failed check keeps the form as it is, with Try again.
  const next=button('Preview →',async()=>{error.replaceChildren();if(!root.reportValidity())return;
    error.replaceChildren(working('Checking the latest records…'));
    try{await out.next();error.replaceChildren();}
    catch(e){
      if(sessionChanged(e))return;
      if(e instanceof UnavailableChange)refuse(e);
      else error.replaceChildren(note((e as Error).message,'error',e),button('Try again',()=>next.click(),'secondary small'));
    }},'primary',{disabled:!choices.length,why:!choices.length?'Nothing here can be changed.':''});
  label();
  settings().then(async s=>{max=s.bulk_direct_max;const count=run.selection?((await resolveSelection(run.selection)).count):run.ids?.length||0;
    if(count>s.bulk_max_items)preflight.textContent=`${count.toLocaleString()} selected · exceeds the ${s.bulk_max_items.toLocaleString()} item limit. Narrow the filter or adjust Settings.`;
    else if(count>s.bulk_direct_max)preflight.textContent=`${count.toLocaleString()} selected · Preview required above ${s.bulk_direct_max.toLocaleString()} direct changes.`;
    else if(count&&JSON.stringify(run.body||{}).length>s.limits.payload_bytes*.8)preflight.textContent='This change is close to the payload limit.';
    label();}).catch(e=>{if(!sessionChanged(e))preflight.textContent=`Bulk limits unavailable. ${e instanceof Error?e.message:String(e)}`;});
  root.addEventListener('change',label);
  const count=run.ids?plural(run.ids.length,run.noun[0],run.noun[1])+' selected':'';
  root.append(el('h3',{tabindex:-1},'Change'),preflight,list,el('div',{class:'cond-actions'},add),reason.wrap,error,
    el('div',{class:'bulk-foot'},el('span',{class:'muted'},count),direct,el('span',{class:'grow'}),next));
  root.addEventListener('submit',e=>{e.preventDefault();next.click();});
  return out;
}
/** Who fields pick people, where fields pick sessions (the contract's condition fields). */
const conditionKeysFor=(key:string)=>CONDITION_FIELD_DEFINITIONS.filter(d=>d.key!=='roles'&&(key==='where')===d.session).map(d=>d.key as string);
/** A field's standard shared input for one way of changing it ("Move by days" is a number of days). */
/** `optional` (an action's input it may leave out): left empty, it is not sent. */
function widget(collection:string,key:string,f:FieldSpec,how:string,optional=false,action?:string):{node:HTMLElement;read:()=>Promise<unknown>}{
  const label=f.label||humane(key),type=f.schema?.type||f.schema?.anyOf?.find((x:any)=>x.type!=='null')?.type,format=f.schema?.format||f.schema?.anyOf?.find((x:any)=>x.format)?.format;
  if(how==='clear')return {node:el('span',{class:'muted'},'Left empty'),read:async()=>null};
  const refs=JSON.stringify(f.schema||{});
  // A who / where (rule lines): the shared condition builder.
  if(refs.includes('#/$defs/Conditions')){const b=conditionBuilder(bulkContext().conditionFields(conditionKeysFor(key)),null,{startEmpty:true,context:'rule'});
    return {node:b.root,read:async()=>b.read()};}
  // A rule line's numbers: Min / Max / Target (blank keeps each line's own).
  if(refs.includes('#/$defs/LineNumber')){const parts=(['min','max','target'] as const).map(k=>{const n=field(humane(k),'number','',{step:'any',placeholder:'keep'});n.input.setAttribute('aria-label',humane(k));return [k,n] as const;});
    return {node:el('span',{class:'bulk-numbers'},...parts.map(([,n])=>n.wrap)),read:async()=>{const out:Record<string,{value:number}>={};for(const [k,n] of parts)if(n.input.value!=='')out[k]={value:Number(n.input.value)};
      if(!Object.keys(out).length)throw new Error('Give at least one number.');return out;}};}
  // A quota line's counting window: the line panel's own editor; what is left empty keeps each line's own.
  if(key==='counting'){const c=countingWindowEditor({},true);
    return {node:c.node,read:async()=>{const v=c.read();if(!Object.keys(v).length)throw new Error('Choose counting dates, repeat or the block anchor.');return v;}};}
  if(how==='move_by'){const d=field('Days','number','7',{required:true,step:1});d.input.setAttribute('aria-label',label+': move by days');return {node:d.input,read:async()=>Number(d.input.value)};}
  if(f.kind==='multi'){const whole=f.schema?.items?.type==='integer',m=multiPick(label,choicesOf(collection,key,f),[],undefined,'Choose…',!whole);
    return {node:m.wrap,read:async()=>{const v=m.values();if(!v.length){if(optional)return undefined;throw new Error(`Choose ${label.toLowerCase()}.`);}return whole?v.map(Number):v;}};}
  if(f.kind==='date'&&format==='date-time'){
    const availability=collection==='availability'||action==='availability.record'||action==='availability.update';
    const allDay=availability&&(key==='start'||key==='end')?key:undefined;
    const input=el('input',{'aria-label':label,required:!optional}) as HTMLInputElement,node=dateTimeInput(input,label,{allDay});
    const time=node.querySelector<HTMLInputElement>('input[role=spinbutton]')!;  // left blank: the whole day
    return {node,read:async()=>{const v=dateValue(input);return !v&&optional?undefined:instant(v,!!allDay&&!time.value.trim());}};
  }
  if(f.kind==='date'){const input=el('input',{'aria-label':label,required:!optional,placeholder:optional?label+' (optional)':label}) as HTMLInputElement,node=dateInput(input);if(LAST_DAY.has(key))lastDayIncluded(input);return {node,read:async()=>{const v=dateValue(input);if(!v){if(optional)return undefined;throw new Error(missingProblem(input)+'.');}return v;}};}
  // These inputs show no label of their own: what is still empty says what it is.
  const left=`${label} (optional)`;
  if(type==='boolean'){const options=[{value:'true',label:'Yes'},{value:'false',label:'No'}];
    const s=select(label,optional?[{value:'',label:left},...options]:options,optional?'':String(f.schema?.default??true),!optional);
    s.input.setAttribute('aria-label',label);return {node:s.input,read:async()=>optional&&s.input.value===''?undefined:s.input.value==='true'};}
  const options=choicesOf(collection,key,f);
  // An action's own choice (Give rank: which rank) is asked, never made: the first of several would be given unseen.
  const ask=!optional&&!!action&&options.length>1;
  if(options.length){const s=select(label,optional?[{value:'',label:left},...options]:ask?[{value:'',label:`Choose ${aOrAn(label.toLowerCase())}…`},...options]:options,optional||ask?'':options[0].value,!optional);s.input.setAttribute('aria-label',label);return {node:s.input,read:async()=>s.input.value||(optional?undefined:s.input.value)};}
  const t=field(label,type==='integer'||type==='number'?'number':'text','',{required:!!f.required,...(f.schema?.maxLength?{maxLength:f.schema.maxLength}:{})});t.input.setAttribute('aria-label',label);
  // A number has no empty value: left blank, it is asked for at the field, never sent as 0.
  t.input.required=!optional&&(!!f.required||type==='integer'||type==='number');return {node:t.input,read:async()=>t.input.value===''&&optional?undefined:type==='integer'||type==='number'?Number(t.input.value):t.input.value};
}
