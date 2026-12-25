/** "Cover all" in the people panel: who takes each duty of someone who is away, worked out together by the server so
 *  nobody is used twice or pushed past a limit (the Fix list's Replace: preview, then one command and one Undo). */
import {command,request,rotaWhole} from './api.js';
import {plural} from './dom.js';
import {issueKey} from './findings.js';
import {ABSENCE_CODES} from './terms.js';
import type {Row as Saved,WorkspaceData} from './types.js';

type Row=Saved&Record<string,any>;
/** One duty of the plan, as the server answers it (apps/api/services/issues.py best_replacements). */
export type CoverRow={keys:string[];shift_id:string;person_id:string;assignment_id:string|null;replacement_id:string|null;replacement_name:string|null;why:string|null};
export type CoverPlan={workspace:string;revision:number;person:string;keys:string[];hash:string;rows:CoverRow[];found:number};

/** The checks that say this person is away from a duty they still hold. */
export const awayKeys=(data:WorkspaceData,person:string)=>[...new Set(((data.workspace.validation?.findings||[]) as unknown as Row[])
  .filter(f=>f.shift_id&&f.person_id===person&&ABSENCE_CODES.includes(String(f.code))).map(issueKey))];
/** Reads the whole rota first: the days on screen may hold only some of their duties. */
export async function planCover(workspace:string,person:string):Promise<CoverPlan>{
  const whole=await rotaWhole(workspace),keys=awayKeys(whole,person),revision=Number(whole.workspace.revision);
  if(!keys.length)return {workspace,revision,person,keys,hash:'',rows:[],found:0};
  const r=await request<Row>('/api/planner/issues/replace-preview',{method:'POST',body:JSON.stringify({workspace_id:workspace,expected_revision:revision,keys})});
  return {workspace,revision,person,keys,hash:r.plan_hash,rows:r.plan,found:r.replaceable};
}
/** Saves exactly the plan shown; the server refuses it when the rota moved on since. */
export const applyCover=(plan:CoverPlan,name:string)=>command<Row>('issues.resolve',{workspace_id:plan.workspace,action:'replace',keys:plan.keys,
  plan_hash:plan.hash,reason:`Cover for ${name} (${plural(plan.found,'duty','duties')})`},undefined,plan.revision);
/** What a stand-in does not take over: the seat is saved without the lead or the trainees of the one who is away, so
 *  someone still has to be chosen for them. */
export function leftToChoose(shift:Row,person:string):string[]{
  const all=shift.participants as Row[],seat=all.find(p=>p.person_id===person),others=all.filter(p=>p!==seat);
  return [...(seat?.team_lead&&!others.some(p=>p.team_lead)?['a team lead']:[]),...(others.some(p=>p.supervisor_person_id===person)?['a supervisor']:[])];
}
