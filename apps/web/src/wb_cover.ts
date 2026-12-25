/** "Cover all" in the people panel: who takes each duty of someone who is away, worked out together by the server so
 *  nobody is used twice or pushed past a limit (the Fix list's Replace: preview, then one command and one Undo). */
import {ApiError,command,request,rotaWhole} from './api.js';
import {plural} from './dom.js';
import {issueKey} from './findings.js';
import {ABSENCE_CODES} from './terms.js';
import type {Row as Saved,WorkspaceData} from './types.js';

type Row=Saved&Record<string,any>;
/** One duty of the plan, as the server answers it (apps/api/services/issues.py best_replacements). */
export type CoverRow={keys:string[];shift_id:string;person_id:string;assignment_id:string|null;replacement_id:string|null;replacement_name:string|null;why:string|null;/** 'warn': nobody fits every rule cleanly, and `findings` say what this one adds. */status?:string;findings?:Row[];/** The stand-in leads the team, or supervises these trainees, as the one away did. */team_lead?:boolean;trainee_ids?:string[];left?:('team_lead'|'trainee_ids')[]};
export type CoverPlan={workspace:string;revision:number;person:string;keys:string[];hash:string;rows:CoverRow[];found:number};

/** The checks that say this person is away from a duty they still hold. */
export const awayKeys=(data:WorkspaceData,person:string)=>[...new Set(((data.workspace.validation?.findings||[]) as unknown as Row[])
  .filter(f=>f.shift_id&&f.person_id===person&&ABSENCE_CODES.includes(String(f.code))).map(issueKey))];
let asked:{key:string;plan:Promise<CoverPlan>}|null=null;
/** The plan for this revision of the rota, worked out once however often the panel is drawn; a refusal is asked again. */
export function planCover(workspace:string,person:string,revision:number):Promise<CoverPlan>{
  const key=`${workspace}:${revision}:${person}`;
  if(asked?.key!==key){const next={key,plan:workOut(workspace,person)};asked=next;next.plan.catch(()=>{if(asked===next)asked=null;});}
  return asked.plan;
}
/** Reads the whole rota first: the days on screen may hold only some of their duties. */
async function workOut(workspace:string,person:string):Promise<CoverPlan>{
  const whole=await rotaWhole(workspace),keys=awayKeys(whole,person),revision=Number(whole.workspace.revision);
  if(!keys.length)return {workspace,revision,person,keys,hash:'',rows:[],found:0};
  const r=await request<Row>('/api/planner/issues/replace-preview',{method:'POST',body:JSON.stringify({workspace_id:workspace,expected_revision:revision,keys})});
  return {workspace,revision,person,keys,hash:r.plan_hash,rows:r.plan,found:r.replaceable};
}
/** The rota moved on since its last check: it is checked first, then the plan is worked out again. */
export const needsCheck=(e:unknown)=>e instanceof ApiError&&e.code==='STALE_CHECK';
export const checkFirst=async(workspace:string)=>{const w=(await rotaWhole(workspace)).workspace;await command('workspace.validate',{reason:'Check before covering duties'},workspace,Number(w.revision));};
/** Saves exactly the plan shown; the server refuses it when the rota moved on since. */
export const applyCover=(plan:CoverPlan,name:string)=>command<Row>('issues.resolve',{workspace_id:plan.workspace,action:'replace',keys:plan.keys,
  plan_hash:plan.hash,reason:`Cover for ${name} (${plural(plan.found,'duty','duties')})`},undefined,plan.revision);
/** What the one away does on this duty that nobody free can take over: it stays to be chosen after the cover is saved. */
export const leftToChoose=(r:CoverRow):string[]=>(r.left||[]).map(k=>k==='team_lead'?'the team lead':'the supervisor');
