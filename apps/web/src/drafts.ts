/** Private drafts, sharing and merging reviewed.
 *
 *  - One shared rota per period (`purpose: integrated`) that every group edits in its own slice.
 *  - A private draft (`visibility: private, purpose: sandbox`) is a copy only its creator sees; nothing in it notifies
 *    anyone or counts anywhere. The client opts in explicitly (maintenance: omitted fields keep legacy shared alternatives).
 *  - Sharing is one-way and shows its audience first. Others can view and copy a shared draft, never edit it.
 *  - Merge into rota… previews a three-way merge (base, rota now, draft) and applies the chosen changes at once
 *    (`workspace.merge.preview` / `workspace.merge.apply`, P2-BE). Merging shares the draft and archives it. Both run as
 *    worker jobs (PERF-5): waited for in the panel, cancelled with job.cancel; a failed one keeps the draft and choices. */
import {el,icon,button,badge,note,plural,notify,confirmAction,rolePlural,reportError,type Child,needText,needCount,needRow} from './dom.js';import {get,background,command,sessionChanged,onSessionChange,onSessionReset,awaitJob,ApiError,stepSaveBlock,beginSaveHold,UNCONFIRMED_MESSAGE} from './api.js';
import {elapsed,working} from './loading.js';
import {dockPanel,closeDock} from './side_panel.js';
import {outcome,tile,change} from './autoschedule_result.js';
import {issueList} from './issue_marker.js';
import {CAPABILITIES,type LiveChange,type WorkerSummary} from './generated.js';
import type {Row} from './types.js';
import type {PlanningSettingsRead} from './scheduling_groups.js';

export type DraftKind='rota'|'private'|'mine_shared'|'shared'|'alternative';
/** What a workspace is to this person, from its access facts (maintenance serialization: visibility, purpose, owner). */
export function draftKind(w:Row,me:string):DraftKind{
  if(w.purpose==='integrated')return 'rota';
  if(w.purpose!=='sandbox')return 'alternative';
  return w.visibility==='private'?'private':w.owner_identity_id===me?'mine_shared':'shared';
}
/** A sandbox only its creator edits; everyone else views and copies it (maintenance require_edit). */
export const editableDraft=(w:Row,me:string)=>w.purpose!=='sandbox'||w.owner_identity_id===me;
/** The drafts list's groups, in order (maintenance): the period's rota, your private drafts, shared drafts, other drafts, in review. */
export const DRAFT_GROUPS=['Rota','Your private drafts','Shared drafts','Drafts','In review'];
export function draftGroup(w:Row,me:string):string{
  const k=draftKind(w,me);
  return w.status!=='draft'?'In review':k==='rota'?'Rota':k==='private'?'Your private drafts':k==='alternative'?'Drafts':'Shared drafts';
}
export const draftHint=(w:Row,me:string)=>({private:'Private',mine_shared:'Yours · shared',shared:'View only',rota:'',alternative:''})[draftKind(w,me)];
export const draftGlyph=(w:Row,me:string)=>({private:'lock',mine_shared:'eye',shared:'eye',rota:undefined,alternative:undefined} as const)[draftKind(w,me)];
/** The top bar's stage pill for a sandbox: "Private draft" with a lock, "Shared draft" with an eye. */
export function sandboxPill(w:Row,me:string):HTMLElement|null{
  const k=draftKind(w,me);if(k==='rota'||k==='alternative')return null;
  return el('span',{class:'rota-status sandbox','data-tip':k==='private'?'Only you can see this draft':k==='mine_shared'?'Planners can view and copy it; only you change it':'View only · copy it to change it'},
    icon(k==='private'?'lock':'eye'),k==='private'?'Private draft':'Shared draft');
}
/** The period's shared rota a draft merges into: an integrated rota still being planned that overlaps it. */
export const rotaFor=(w:Row,list:Row[])=>list.find(r=>r.purpose==='integrated'&&r.id!==w.id&&r.status==='draft'&&!r.archived_at&&r.starts_on<w.ends_on&&w.starts_on<r.ends_on)||null;

/** New private draft (maintenance): a fork of the rota (or draft) shown (P2-BE `fork_from`: people, rule adjustments and target
 *  overrides, with the lineage a merge needs), named "<name> · draft N", opened at once. No dialog. */
export async function newPrivateDraft(source:Row,mine:Row[]):Promise<Row>{
  const base=String(source.name).replace(/ · draft \d+$/,''),n=mine.filter(x=>String(x.name).startsWith(base+' · draft ')).length+1;
  const r=await command<{workspace:Row}>('workspace.create',{name:`${base} · draft ${n}`,starts_on:source.starts_on,ends_on:source.ends_on,
    visibility:'private',purpose:'sandbox',fork_from:{workspace_id:source.id,revision:source.revision}});
  notify(`${r.workspace.name} created. Only you can see it.`);
  return r.workspace;
}
/** Share with schedulers… (D18): who will see it, said before; one-way, so the button is armed. */
export function shareDraft(w:Row,done:()=>unknown){
  const who=new Intl.ListFormat('en').format(CAPABILITIES['planning.read'].map(r=>rolePlural(r).toLowerCase()));
  confirmAction(`Share ${w.name}`,'',async reason=>{await command('workspace.share',{reason},w.id,w.revision);notify(`${w.name} is shared. Planners can view and copy it.`);await done();},
    'Share',el('p',{class:'span-2'},`${who.replace(/^./,c=>c.toUpperCase())} can view it and copy it. Only you can change it. A shared draft can’t be made private again.`),true,true);
}
/** Make this the rota (maintenance workspace.designate): a configured Rota Coordinator makes a shared draft the period's rota. */
export function designateDraft(w:Row,done:()=>unknown){
  confirmAction(`Make ${w.name} the rota`,'',async reason=>{await command('workspace.designate',{reason},w.id,w.revision);notify(`${w.name} is now the rota for its period.`);await done();},
    'Make it the rota',el('p',{class:'span-2'},'Every scheduling group edits its own people in it. Other drafts stay as they are.'));
}
let coordinators:Promise<string[]>|null=null;
/** The configured Rota Coordinators (planning settings), kept until the settings change or the session ends; the reply's
 *  one type is the contract's. A failed read rejects and is asked again next time: it never answers "none". */
export const rotaCoordinators=()=>coordinators||=get<PlanningSettingsRead>('/api/planning-settings')
  .then(r=>r.definition.coordinator_identity_ids).catch(e=>{coordinators=null;throw e;});
window.addEventListener('rota-saved',e=>{if(String((e as CustomEvent).detail?.kind||'').startsWith('planning.settings'))coordinators=null;});
window.addEventListener('live-changes',e=>{const changes=(e as CustomEvent<LiveChange[]|null>).detail;if(!changes||changes.some(c=>c.scope==='settings'))coordinators=null;});
onSessionReset(()=>{coordinators=null;});

// ---- maintenance · Merge into rota (P2-BE `workspace.merge.preview` / `.apply`) ----
type Choice='rota'|'yours'|'left_out'|'not_merged';
/** One merge bundle (P2-BE contract): a person's changed assignments (or one adjustment) as one atomic unit, its conflict
 *  kind and the choices it allows. `facts.sentence`/`facts.detail` (wiring point) name it; without them it is said by
 *  its person and number of changes. */
export type MergeBundle={id:string;kind:'fits'|'both_changed'|'protected_coupling'|'input_changed'|'out_of_scope';allowed_choices:Choice[];
  changes?:{shift_id?:string;person_id?:string|null}[];person_id?:string|null;
  /** `sessions` and `people`: what the row is about, also where nothing of it is merged; `causes`: why not. */
  facts?:{sentence?:string;detail?:string;shift_ids?:string[];people?:string[];causes?:string[];
    sessions?:{shift_id?:string|null;draft_shift_id?:string;start:string;end:string}[];[k:string]:unknown};changed_inputs?:{at?:string;by_name?:string;what?:string}[]};
/** `workspace.merge.preview` reply's `merge`: `after` is the canonical Fix-list summary of the default batch (fits);
 *  `can_apply` false when that batch would add or worsen a must-fix observation. */
export type MergePreview={id:string;target_revision:number;bundles:MergeBundle[];can_apply?:boolean;/** Changes the rota has too: nothing to merge. */already_in_rota?:number;
  after:{must:number;could?:number;places_open?:number;submit_blocked?:boolean};new_or_worse_findings?:{message?:string;shift_id?:string|null;person_id?:string|null}[];copied_at?:string|null;
  /** What this preview checked, bundle by bundle: only that may be merged. */choices?:Record<string,Choice>};
const KIND:Record<MergeBundle['kind'],{glyph:Parameters<typeof icon>[0];label:string;sentence:string}>={
  fits:{glyph:'check',label:'Fits',sentence:'Changes that fit'},
  both_changed:{glyph:'swap',label:'Both changed',sentence:'You and the rota both changed this'},
  protected_coupling:{glyph:'lock',label:'Kept in the rota',sentence:'The rota keeps this'},
  input_changed:{glyph:'calendar',label:'Changed since you copied',sentence:'The rota’s session changed since you copied'},
  out_of_scope:{glyph:'people',label:'Not merged',sentence:'Not merged'}};
/** What stays behind although the people are merged: a lock, another version of the duty type, other details. */
const STAYS=new Set(['locked','unlocked','type_version','details','keep_assigned']);
const FIRST_SESSIONS=3;
const CHOICE_WORDS:Record<Choice,string>={rota:'Rota’s',yours:'Yours',left_out:'Left out',not_merged:'Not merged'};
/** SX-26: a change is a session changed (a replace is one, not its removal and addition rows). */
const count=(b:MergeBundle)=>Math.max(1,new Set((b.changes||[]).map(c=>c.shift_id||'')).size);
const STAGE:Record<string,string>={checking:'Checking your changes against the rota',saving:'Saving'};
/** Why a merge job ended without a result, in plain words (a failed job carries only its code). */
function mergeFailed(j:Row){const code=String(j.error_code||j.status.toUpperCase());
  return new ApiError(code,j.status==='cancelled'?'The merge was cancelled. Nothing changed.'
    :outdated(code)?MOVED_ON
    :code==='MERGE_CONFLICT'?'Merging would add or worsen a must-fix cause. Preview the merge again.'
    :`The merge could not finish. Reference: ${code}`,409);}
/** The rota, the draft or what decides them changed after the preview: another planner merged first, for one. */
const outdated=(code:unknown)=>/STALE|MERGE_RULE_CHANGED/.test(String(code));
const MOVED_ON='The draft or the rota changed meanwhile. Nothing was merged.';
/** An applied merge followed to its end, whatever page is open: a page left, a lost connection or a new sign-in only
 *  interrupts the reading. Null once `held()` says its account signed out; throws when the job cannot be read any more. */
async function followMerge(job:Row,seen:(j:Row)=>void,held:()=>boolean):Promise<Row|null>{
  for(let every=1000;held();){
    try{const last=await awaitJob(job,{seen,every});if(last)return last;}
    catch(e){
      if(!(e instanceof ApiError)||e.status>=400&&e.status<500&&![401,408,429].includes(e.status))throw e;
      if(e.status===401)await new Promise<void>(done=>{const off=onSessionChange(()=>{off();done();});});
      else every=Math.min(every*2,10_000);
    }
  }
  return null;
}
/** A merge command queued as a worker job (PERF-5): its wait shown (Waiting to start, then its stage, with the elapsed
 *  time and Cancel), its result the former command reply. Null when `stop()` ends the wait (a preview) or its account
 *  signed out (an apply); a failed job throws. An apply holds the rota's steps until the job has ended, its panel open or
 *  closed, with the same Cancel beside them.
 *  shortcut: a reload during the wait does not reattach to the job; a preview is asked again, an apply's outcome shows in the rota. */
async function mergeJob<T>(kind:string,payload:Record<string,unknown>,rota:Row,revision:number,show:(line:HTMLElement)=>void,stop?:()=>boolean):Promise<T|null>{
  const job=(await command<{job:Row}>(kind,payload,rota.id,revision)).job;
  const since=Date.now();let said='';
  const cancel=()=>command('job.cancel',{reason:'Cancelled the merge'},job.id).catch(e=>{if(!sessionChanged(e))reportError(e);});
  const hold=kind==='workspace.merge.apply'?beginSaveHold(kind,[String(rota.id)],{words:'Drafts are being merged.',label:'Cancel merge',run:cancel}):null;
  try{
    const seen=(j:Row)=>{const t=j.status==='queued'?'Waiting to start':STAGE[j.progress?.stage]||STAGE.checking;if(t!==said){said=t;show(elapsed(t,since,cancel));}};
    seen(job);
    const last=hold?await followMerge(job,seen,hold.held).catch(()=>{hold.unconfirm();throw new ApiError('SAVE_UNCONFIRMED',UNCONFIRMED_MESSAGE,0);})
      :await awaitJob(job,{seen,stop});
    if(!last)return null;
    if(last.status!=='succeeded')throw mergeFailed(last);
    if(!hold)return (await get<{job:{result:T}}>('/api/jobs/'+job.id)).job.result;
    // Merged, whatever becomes of this read (an app read: leaving the page does not abort it).
    const result=await background<{job:{result:T}}>('/api/jobs/'+job.id).then(r=>r.job.result,()=>({} as T));
    return hold.held()?result:null;
  }finally{hold?.();}
}

export interface MergeHooks{rota:Row;time:(iso:string)=>string;day:(iso:string)=>string;ring:(shiftIds:string[])=>void;done:(rotaId:string)=>unknown;
  person:(id:string)=>string;/** The rota's Fix-list summary now (the merge's "from"). */before?:{must:number;places_open:number}|null}
/** Merge into rota… (maintenance): the docked panel, the same as the auto-schedule result (a merge applies a proposal). */
export async function mergePanel(w:Row,h:MergeHooks,kept=new Map<string,Choice>(),said=''){
  // A new preview reads the rota as it is now: a failed merge may mean the rota moved on since this page read it.
  // Only its revision is asked for, so the summary's small view is enough.
  const again=async(choices:Map<string,Choice>,why='')=>{const now=await get<WorkerSummary>(`/api/workspaces/${h.rota.id}/summary?view=worker`);await mergePanel(w,{...h,rota:{...h.rota,revision:now.revision}},choices,why);};
  dockPanel({key:'merge',className:'merge-panel',title:'Merge into rota',sub:`${w.name} → ${h.rota.name}`,width:480,build:({body,close})=>{
    body.append(working('Checking your changes against the rota…'));
    mergeJob<{merge:MergePreview}>('workspace.merge.preview',{source_workspace_id:w.id,reason:'Preview merge into the rota',...(kept.size?{choices:Object.fromEntries(kept)}:{})},h.rota,h.rota.revision,line=>body.replaceChildren(line),()=>!body.isConnected)
      .then(r=>{if(r)draw(r.merge);},e=>{if(sessionChanged(e))return;body.replaceChildren(note((e as Error).message,'error',e),el('div',{class:'actions'},button('Try again',()=>again(kept),'secondary small')));});
    function draw(p:MergePreview){
      const fits=p.bundles.filter(b=>b.kind==='fits'),look=p.bundles.filter(b=>b.kind!=='fits');
      // Choices made before a failed merge are kept for its new preview (bundle ids are stable), where still allowed.
      // The preview checked these choices; after another one it is checked again, so what is pressed is what was checked.
      const checked=(b:MergeBundle)=>p.choices?.[b.id]||b.allowed_choices[0];
      const chosen=new Map<string,Choice>(p.bundles.map(b=>[b.id,checked(b)])),unchecked=()=>p.bundles.some(b=>chosen.get(b.id)!==checked(b));
      // Only what the planner decided goes along to the next preview: a change that merely fitted may be contested by then.
      const decided=new Map<string,Choice>([...kept].filter(([id])=>chosen.has(id)));
      // Which changes a new must-fix comes from: they stand first, each with Leave out.
      const worst=p.can_apply===false?p.new_or_worse_findings||[]:[];
      const guilty=(b:MergeBundle)=>worst.some(f=>f.shift_id&&(b.facts?.shift_ids||(b.changes||[]).map(c=>c.shift_id)).includes(f.shift_id)&&(!f.person_id||who(b).includes(f.person_id)));
      const total=p.bundles.reduce((n,b)=>n+count(b),0),fit=fits.reduce((n,b)=>n+count(b),0);
      const inputs=[...new Map(p.bundles.flatMap(b=>b.changed_inputs||[]).map(x=>[`${x.at}|${x.what}`,x])).values()];
      const already=p.already_in_rota||0,has=already?`The rota already has ${plural(already,'other change')} of yours.`:'';
      const head=!total?outcome('neutral','Nothing to merge',already?`The rota already has your ${plural(already,'change')}.`:'This draft changes nothing yet.')
        :look.length?outcome('warn',`${fit} of ${plural(total,'change')} fit · the rest need a look`,inputs.length&&p.copied_at?`The rota changed since you copied it on ${h.day(p.copied_at)}, ${h.time(p.copied_at)}.`:'',has)
        :outcome('ok',`All ${plural(total,'change')} fit`,has);
      const changed=inputs.length?el('ul',{class:'changed-list','aria-label':'What changed in the rota'},...inputs.slice(0,8).map(x=>el('li',{},x.at?el('span',{class:'mono'},h.time(x.at)):'',el('span',{},[x.by_name,x.what].filter(Boolean).join(' '))))):'';
      const merging=()=>p.bundles.filter(b=>chosen.get(b.id)==='yours').reduce((n,b)=>n+count(b),0);
      // Its wait is the line beside it (stage, time, Cancel), not a second spinner on the button.
      const go=button('',()=>void (unchecked()?again(decided).catch(reportError):apply()),'primary',{type:'button'});
      const label=()=>{const recheck=unchecked()&&!!merging();go.replaceChildren(icon(recheck?'reset':'fork'),el('span',{class:'label'},recheck?'Check again':`Merge ${plural(merging(),'change')}`));go.disabled=!merging()||blocked&&!recheck;};
      // A row: its kind as an icon pill (a change that fits: how many), the sentence and the choices it allows.
      // Assignment changes in the same unit as the counts above, naming who they touch (SX-26: the server's sentence
      // counts assignment rows); a rota adjustment keeps the server's sentence.
      const who=(b:MergeBundle)=>b.person_id?[b.person_id]:b.facts?.people?.length?b.facts.people:[...new Set((b.changes||[]).map(c=>c.person_id).filter((x):x is string=>!!x))];
      const named=(b:MergeBundle)=>b.changes?.length?[who(b).map(h.person).join(', '),plural(count(b),'change')].filter(Boolean).join(' · ')
        :who(b).map(h.person).join(', ')||b.facts?.sentence||KIND[b.kind].sentence;
      // Its days: every one where something is not merged, the first few where it simply fits.
      const days=(b:MergeBundle)=>(b.facts?.sessions||[]).map(x=>`${h.day(x.start)}, ${h.time(x.start)}–${h.time(x.end)}`);
      const fold=(all:string[])=>all.length>FIRST_SESSIONS+1?[...all.slice(0,FIRST_SESSIONS),`and ${all.length-FIRST_SESSIONS} more`]:all;
      const line=(b:MergeBundle,why:string)=>{const all=days(b),short=b.kind==='fits'||!who(b).length;
        return {text:[(short?fold(all):all).join(' · '),why].filter(Boolean).join('. '),tip:short&&all.length>FIRST_SESSIONS+1?all.join(' · '):undefined};};
      const row=(b:MergeBundle)=>{const k=KIND[b.kind],sentence=named(b),fitting=b.kind==='fits',said=line(b,fitting?'':b.facts?.detail?String(b.facts.detail):k.label);
        const glyph=b.facts?.causes?.some(c=>STAYS.has(c))?'lock' as const:k.glyph;
        const end:Child=fitting?(b.allowed_choices.includes('not_merged')?leaveOut(b,()=>li):''):b.allowed_choices.length>1?segment(b,()=>label()):badge(CHOICE_WORDS[b.allowed_choices[0]]||k.label,'neutral');
        const li:HTMLElement=el('li',{'data-bundle':b.id,class:fitting&&chosen.get(b.id)!=='yours'?'left-out':undefined},needRow(needCount(fitting?count(b):icon(glyph),fitting?'ok':'warn',{cls:'g-ipill',hidden:true}),
          needText(guilty(b)?[sentence,' ',badge('Causes a must-fix','err')]:sentence,said.text,{tip:said.tip}),end));
        // The page behind shows the draft, whose sessions have ids of their own.
        const shifts=[...b.facts?.shift_ids||(b.changes||[]).map(c=>String(c.shift_id||'')),...(b.facts?.sessions||[]).map(x=>String(x.draft_shift_id||''))].filter(Boolean);
        if(shifts.length)li.addEventListener('mouseenter',()=>h.ring(shifts));
        return li;};
      // One change that does not work never stops the rest: it can be left out, and put back.
      const leaveOut=(b:MergeBundle,at:()=>HTMLElement)=>{const out=()=>chosen.get(b.id)!=='yours',words=()=>out()?'Put back':'Leave out';
        const x=button(words(),()=>{if(out()){chosen.set(b.id,'yours');decided.delete(b.id);}else{chosen.set(b.id,'not_merged');decided.set(b.id,'not_merged');}x.textContent=words();x.setAttribute('aria-label',`${words()}: ${named(b)}`);
          at().classList.toggle('left-out',out());label();},'ghost small',{type:'button','aria-label':`${words()}: ${named(b)}`});return x;};
      const segment=(b:MergeBundle,changed:()=>void)=>{const seg=el('div',{class:'segmented',role:'radiogroup','aria-label':'Keep: '+named(b)});
        for(const c of b.allowed_choices){const x=el('button',{type:'button',role:'radio','aria-checked':String(chosen.get(b.id)===c)},CHOICE_WORDS[c]);
          x.addEventListener('click',()=>{chosen.set(b.id,c);decided.set(b.id,c);for(const y of seg.querySelectorAll('button'))y.setAttribute('aria-checked',String(y===x));changed();});seg.append(x);}
        return seg;};
      const before=h.before,blocked=p.can_apply===false,UNDO='You can undo',slot=el('span',{class:'muted'},UNDO),dismiss=button('Cancel',close,'ghost');
      const after=el('section',{'aria-label':'After merging'},el('h3',{},'After merging'),el('div',{class:'auto-stats',role:'group','aria-label':'After merging'},
        tile('Must fix',String(p.after.must),change(p.after.must,before?.must),p.after.must?'err':''),
        p.after.places_open!=null?tile('Open places',String(p.after.places_open),change(p.after.places_open,before?.places_open),''):'',
        p.after.could!=null?tile('Could improve',String(p.after.could),'',''):''));
      // A merge may never add a must-fix or make one worse (D20): said, and Merge stays off.
      const worse=blocked?[outcome('err','Merging would add or worsen a must-fix cause'),issueList((p.new_or_worse_findings||[]).map(f=>({severity:'error' as const,words:String(f.message||'')})),{limit:3,expand:true}),el('p',{class:'g-held'},'Leave out what causes it, then check again.')]:null;
      const disclose=w.visibility==='private'?el('p',{class:'g-held'},icon('eye'),'Merging shares this draft and its history with department planners'):'';
      body.replaceChildren(said?note(`${said} This is how it stands now.`,'warning'):'',...(worse||[head]),changed,
        look.length?el('section',{'aria-label':'Need a look'},el('div',{class:'decide-head'},el('h3',{},'Need a look'),badge(String(look.length),'warn')),el('ul',{class:'fix-list merge-look'},...look.map(row))):'',
        after,
        fits.length?el('section',{'aria-label':'Changes that fit'},el('h3',{},`${plural(fit,'change')} that fit${fit===1?'s':''}`),el('ul',{class:'fix-list merge-fits'},...[...fits].sort((x,y)=>Number(guilty(y))-Number(guilty(x))).map(row))):'',
        look.some(b=>b.allowed_choices[0]==='not_merged')?el('p',{class:'g-held'},icon('inbox'),'What is not merged stays in this draft. Merging archives it; Restore brings it back.'):'',
        disclose,
        el('footer',{class:'form-footer merge-foot'},go,dismiss,el('span',{class:'grow'}),slot));
      label();
      async function apply(){
        const blocked=stepSaveBlock(String(h.rota.id))||stepSaveBlock(String(w.id));
        if(blocked){
          const err=new ApiError(blocked.kind==='unconfirmed'?'SAVE_UNCONFIRMED':'SAVE_IN_PROGRESS',blocked.words,0);
          body.querySelector('.merge-error')?.remove();
          body.querySelector('.merge-foot')?.before(el('div',{class:'merge-error'},note(err.message,'error',err)));
          return;
        }
        go.disabled=true;dismiss.hidden=true;body.querySelector('.merge-error')?.remove();
        // Exactly what this preview checked; every choice is sent.
        const ids=p.bundles.filter(b=>chosen.get(b.id)==='yours').map(b=>b.id);
        const payload={merge_id:p.id,bundle_ids:ids,choices:Object.fromEntries(chosen),reason:`Merge ${w.name} into ${h.rota.name}`};
        try{const result=await mergeJob('workspace.merge.apply',payload,h.rota,p.target_revision,line=>slot.replaceChildren(line));
          if(!result)return;  // signed out meanwhile
          // The job's result is the merge's reply: announced as the command's was (the rota's list row, the toast's delta).
          // Its panel closed meanwhile, the person stays where they are: that page only reads again (`replayed`).
          const open=body.isConnected;
          window.dispatchEvent(new CustomEvent('rota-saved',{detail:{kind:'workspace.merge.apply',payload,result,replayed:!open}}));
          if(open)closeDock();notify(`${plural(merging(),'change')} merged into ${h.rota.name}. ${w.name} is archived.`);if(open)await h.done(h.rota.id);}
        catch(e){
          if(!body.isConnected){if((e as ApiError).code==='CANCELLED')notify((e as Error).message,'info');else notify((e as Error).message,'error',undefined,e);return;}
          // A press on what is no longer so merges nothing and shows how it is now, with the choices already made.
          if(e instanceof ApiError&&outdated(e.code))return void await again(decided,MOVED_ON).catch(reportError);
          label();dismiss.hidden=false;slot.replaceChildren(UNDO);
          // Said where the button is; the draft and these choices stay, and a new preview keeps them.
          if(!sessionChanged(e))body.querySelector('.merge-foot')?.before(el('div',{class:'merge-error'},note((e as Error).message,'error',e),
            el('div',{class:'actions'},button('Preview again',()=>again(decided),'secondary small'))));}}
    }
  }});
}
