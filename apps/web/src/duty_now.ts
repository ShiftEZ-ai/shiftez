import {ApiError,UnavailableChange,checkSchedule,get,ownErrors,rotaMeta,rotaWhole} from './api.js';
import {namesWords} from './dom.js';
import {addDays} from './planner_logic.js';
import type {Row} from './types.js';

/** What a session form or dialog started from, compared with the rota as it is now. Every save of any session gives the rota
 *  a new version, so a newer version alone says nothing about the session at hand: these fields do. */
function stableValue(value:unknown):unknown{
  if(Array.isArray(value))return value.map(stableValue);
  if(value&&typeof value==='object'){
    const out:Record<string,unknown>={};
    for(const key of Object.keys(value as Record<string,unknown>).sort()){
      const v=(value as Record<string,unknown>)[key];
      if(v!==undefined)out[key]=stableValue(v);
    }
    return out;
  }
  return value===undefined?null:value;
}
export const canonicalJson=(value:unknown)=>JSON.stringify(stableValue(value));

/** A participant as a save sends them: ids and provenance are the server's own. */
export const keep=(p:Row)=>({person_id:p.person_id,start:p.start,end:p.end,fixed:!!p.fixed,participation:p.participation||'staff',overtime:!!p.overtime,supervisor_person_id:p.supervisor_person_id||null,team_lead:!!p.team_lead,segments:p.segments||[]});

/** Every value of a session that a save sends or an action rests on: how it is read for comparing, and its name in a
 *  sentence. A field the session form gains belongs here too (test_client_duty_now.py). */
export const DUTY_FIELDS:Readonly<Record<string,{read:(s:Row)=>unknown;said:string}>>={
  start:{read:s=>s.start??null,said:'the start'},
  end:{read:s=>s.end??null,said:'the end'},
  assignment_type_id:{read:s=>s.assignment_type_id??null,said:'the duty type'},
  location_id:{read:s=>s.location_id??null,said:'the location'},
  service_ids:{read:s=>[...((s.service_ids||[]) as string[])].map(String).sort(),said:'the clinics'},
  cancelled:{read:s=>[Boolean(s.cancelled),Boolean(s.closed)],said:'whether it is closed'},
  locked:{read:s=>Boolean(s.locked),said:'its lock'},
  attributes:{read:s=>s.attributes??{},said:'its details'},
  participants:{read:s=>((s.participants||[]) as Row[]).map(keep).sort((a,b)=>String(a.person_id).localeCompare(String(b.person_id))),said:'the people on it'},
};
/** The fields that differ between two readings of one session. */
export const changedFields=(was:Row,now:Row)=>Object.keys(DUTY_FIELDS)
  .filter(k=>canonicalJson(DUTY_FIELDS[k].read(was))!==canonicalJson(DUTY_FIELDS[k].read(now)));

/** `light`: one request, the sessions of those days. It carries the rota's version; its stage is the server's to say, to the
 *  check or the save that follows.
 *  The rota and these sessions as they are now, read past every cache. A session is null once it is no longer in the rota.
 *  `near`: the other sessions of the same days. Nothing is read of a rota that is no longer a draft. */
export async function readDuties(workspaceId:string,was:Row[],days?:{from:string;to:string},light=false):Promise<{workspace:Row;duties:(Row|null)[];near:Row[]}>{
  let workspace={id:workspaceId,revision:0,status:'draft'} as Row;
  if(!light||!was.length&&!days)workspace=(await rotaMeta(workspaceId,path=>get<Row>(path,{fresh:true}) as never) as unknown as Row).workspace as Row;
  const wanted=new Map(was.map(s=>[String(s.id),null as Row|null])),near:Row[]=[];
  let missing=wanted.size;
  const result=()=>({workspace,duties:was.map(s=>wanted.get(String(s.id))||null),near});
  if(!workspace||workspace.status!=='draft'||!was.length&&!days)return result();
  const take=(items:Row[])=>{for(const s of items){const id=String(s.id);if(wanted.has(id)){if(wanted.get(id)===null)missing--;wanted.set(id,s);}else if(!s.context)near.push(s);}};
  const found=()=>missing===0;
  const day=(value:unknown)=>typeof value==='string'&&/^\d{4}-\d{2}-\d{2}/.test(value)?value.slice(0,10):'';
  const from=[...was.map(s=>day(s.start)),day(days?.from)].filter(Boolean).sort()[0]||'';
  const to=[...was.map(s=>day(s.end)||day(s.start)),day(days?.to)].filter(Boolean).sort().at(-1)||from;
  if(from){
    try{
      const basePath=`/api/workspaces/${encodeURIComponent(workspaceId)}/parts?part=shifts&start=${addDays(from,-1)}&end=${addDays(to,2)}`;
      const takePage=(page:Row)=>{
        // The oldest page counts: sent with it, a save is refused if anything moved in between.
        if(light&&typeof page.revision==='number')workspace.revision=workspace.revision?Math.min(workspace.revision,page.revision):page.revision;
        take((page.items||[]) as Row[]);
      };
      const p0=await get<Row>(`${basePath}&offset=0`,{fresh:true});
      takePage(p0);
      if(!(found()&&!days)&&p0.has_more&&p0.limit){
        const limit=Number(p0.limit),total=Number(p0.total||0);
        let offset=limit,last=p0;
        if(total>limit&&days){
          const offsets:number[]=[];
          for(let o=limit;o<total;o+=limit)offsets.push(o);
          const pages=await Promise.all(offsets.map(o=>get<Row>(`${basePath}&offset=${o}`,{fresh:true})));
          for(const page of pages){takePage(page);last=page;}
          offset=offsets[offsets.length-1]+limit;
        }
        if(!(found()&&!days)&&last.has_more){
          for(;;){
            const page=await get<Row>(`${basePath}&offset=${offset}`,{fresh:true});
            takePage(page);
            if(found()&&!days||!page.has_more||!page.limit)break;
            offset+=Number(page.limit);
          }
        }
      }
      if(found())return result();
    }catch(e){
      if(!(e instanceof ApiError&&[404,422].includes(e.status)))throw e;
    }
  }
  // Not on its own days any more: moved further away, or gone. Only the whole rota can tell.
  near.length=0;
  const detail=await rotaWhole(workspaceId,path=>get(path,{fresh:true}));
  take((detail.shifts||[]) as Row[]);
  return {...result(),workspace:(detail.workspace||workspace) as Row};
}

export const NOT_DRAFT=`This rota is no longer a draft, so nothing was saved. ${checkSchedule}`;
export const draftEnded=(error:unknown)=>error instanceof ApiError&&error.status===409&&error.code==='WORKFLOW_STATE';
/** A refusal that no change of the values can answer: the rota has left the draft stage, or this account may not edit it. */
export const rotaClosed=(error:unknown)=>!(error instanceof ApiError)?'':draftEnded(error)?NOT_DRAFT
  :error.status===403&&error.code==='FORBIDDEN'?`Your access to this rota has changed. ${checkSchedule}`:'';
/** Whether a refusal sentence already states that the rota is closed to edits (stage changed, access lost, or signed out). */
export const closedWords=(said:string)=>/no longer a draft|access to this rota|not available any more|signed out|sign in again/i.test(said);

/** The one answer to "the rota has moved on": go on with what was typed or pressed, let the person decide, or nothing can
 *  be saved here any more. `said` names what changed ("the start and the people on it"); '' when a session is gone. `explain` puts a failed read in the form's own words. */
export type DutyChange={was:Row;now:Row|null;fields:string[]};
export type DutyAnswer=
  |{answer:'go';workspace:Row;duties:Row[];near:Row[]}
  |{answer:'ask';workspace:Row;changed:DutyChange[];said:string}
  |{answer:'closed';said:string};
export async function dutyNow(workspaceId:string,was:Row[],days?:{from:string;to:string},explain:(error:unknown)=>unknown=error=>error,light=false,same?:(was:Row,now:Row)=>boolean):Promise<DutyAnswer>{
  let read;
  try{read=await readDuties(workspaceId,was,days,light);}
  catch(caught){
    const error=explain(caught);
    const said=rotaClosed(error)||(error instanceof UnavailableChange?error.message:'')
      ||(error instanceof ApiError&&error.status===404&&error.code==='NOT_FOUND'?`This rota is not available any more, so nothing was saved. ${checkSchedule}`:'');
    if(!said)throw error;
    return {answer:'closed',said};
  }
  const {workspace,duties,near}=read;
  if(workspace?.status!=='draft')return {answer:'closed',said:NOT_DRAFT};
  const changed=was.map((s,i)=>({was:s,now:duties[i],fields:duties[i]?(same?.(s,duties[i]!) ? [] : changedFields(s,duties[i]!)):[]})).filter(c=>!c.now||c.fields.length);
  if(!changed.length)return {answer:'go',workspace,duties:duties as Row[],near};
  const fields=[...new Set(changed.flatMap(c=>c.fields))];
  return {answer:'ask',workspace,changed,said:changed.some(c=>!c.now)?'':namesWords(fields.map(f=>DUTY_FIELDS[f].said))};
}

const STALE_DRAFT_CODES=new Set(['STALE_REVISION','STALE_PREVIEW','STALE_INPUTS']);
/** Refused because the rota, its rules or its people moved on: nothing of this sending was stored. */
export const isStaleDraftError=(error:unknown):error is ApiError=>
  error instanceof ApiError&&STALE_DRAFT_CODES.has(error.code)&&(error.status===409||error.status===0);

/** One press with nothing typed (take off, lock, unlock): sent again by itself, once, after a definite refusal and only
 *  while every session is as it was when it was pressed. An unknown answer is never followed by a second sending.
 *  `nothing`: what did not happen ("Nobody was taken off"). `already`: what to say when somebody else did it meanwhile. */
export async function sendOnceMore<T>(workspace:Row,was:Row[],nothing:string,send:(workspace:Row,duties:Row[])=>Promise<T>,already?:(changed:DutyChange[])=>string):Promise<T>{
  try{return await ownErrors(()=>send(workspace,was));}
  catch(error){
    if(!isStaleDraftError(error)||error.status!==409)throw error;
    const now=await dutyNow(String(workspace.id),was);
    if(now.answer==='closed')throw new Error(now.said);
    if(now.answer==='ask'){
      const done=now.changed.length===was.length?already?.(now.changed):'';
      const which=was.length===1?'This session':now.changed.length===1?'One of these sessions':`${now.changed.length} of these sessions`;
      throw new Error(done||`${which} ${now.said?`changed meanwhile: ${now.said}`:'was removed from the rota meanwhile'}. ${nothing}. Look at it first, then try again.`);
    }
    try{return await ownErrors(()=>send(now.workspace,now.duties));}
    catch(again){throw isStaleDraftError(again)?new Error(`The rota keeps changing. ${nothing}. Try again.`):again;}
  }
}
