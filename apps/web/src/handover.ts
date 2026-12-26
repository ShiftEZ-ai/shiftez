/** Replacing somebody others depend on, on a published rota: who takes the lead, and who supervises each trainee of the
 *  person who leaves. The server says who may (fill options: `handover`); here it is shown, chosen where it has to be, and
 *  sent with the change. */
import {el,select} from './dom.js';
import type {DutyHandover} from './generated.js';
import type {Row} from './types.js';

type Choice={person_id:string;display_name:string};
export type Handover={team_lead?:{choices:Choice[];person_id:string|null;optional?:boolean};
  supervision?:{person_id:string;display_name:string;choices:Choice[];supervisor_person_id:string|null}[];
  /** Two or more trainees whose supervisors depend on each other: the combinations that work, in the order of `supervision`,
   *  then the supervisor of whoever comes when that person needs one too. */
  pairs?:(string|null)[][];
  /** The supervisor chosen here for whoever comes. */
  joining?:string|null};
const of=(c:Row)=>c.handover as Handover|undefined;

/** Somebody has to be chosen first: the person who comes may not take the role, and several already there may. A lead that
 *  no rule asks for is never waited for. */
export const handoverOpen=(c:Row)=>{const h=of(c);
  return !!h&&(!!h.team_lead&&!h.team_lead.optional&&!h.team_lead.person_id&&h.team_lead.choices.length>0||(h.supervision||[]).some(t=>!t.supervisor_person_id&&t.choices.length>0));};
/** The roles as the change names them, or nothing when nobody depended on the person who leaves. */
export const handoverCommand=(c:Row):DutyHandover|undefined=>{const h=of(c);
  return h&&{team_lead_person_id:h.team_lead?.person_id??null,
    supervisors:(h.supervision||[]).map(t=>({trainee_person_id:t.person_id,supervisor_person_id:t.supervisor_person_id}))};};
/** "Team lead: Name", "Trainee: supervised by Name": the same words in the check, the list of changes and the approval. */
export const handoverWords=(h:DutyHandover|null|undefined,name:(id:string)=>string,led:boolean)=>!h?[]:[
  ...(led||h.team_lead_person_id?[`Team lead: ${h.team_lead_person_id?name(h.team_lead_person_id):'nobody'}`]:[]),
  ...(h.supervisors||[]).map(t=>`${name(t.trainee_person_id)}: ${t.supervisor_person_id?`supervised by ${name(t.supervisor_person_id)}`:'no named supervisor'}`)];

/** Who hears of the change: whoever comes and goes, and both people of each pair that changes. Each once. */
export const toldWords=(ids:(string|null|undefined)[],name:(id:string)=>string)=>{const names=[...new Set(ids.filter((id):id is string=>!!id))].map(name);
  return `${names.length>1?`${names.slice(0,-1).join(', ')} and ${names.at(-1)} are`:`${names[0]} is`} told once it is approved.`;};

/** Whom this trainee can still get: each list follows the choices above it, so every combination can be reached. */
const fitting=(h:Handover,at:number)=>{const rows=h.supervision||[],chosen=rows.map((t,i)=>i<at?t.supervisor_person_id:null).concat(h.joining??null);
  return !h.pairs?rows[at]!.choices:rows[at]!.choices.filter(x=>h.pairs!.some(p=>p[at]===x.person_id&&chosen.every((id,i)=>!id||p[i]===id)));};
/** One supervisor chosen. A choice elsewhere that does not go with it is asked for again, or made where only one is left.
 *  The place after the last trainee is that of whoever comes. */
export const chooseSupervisorOf=(h:Handover,at:number,id:string)=>{const rows=h.supervision||[],now=rows.map(t=>h.pairs?null:t.supervisor_person_id).concat(h.joining??null);
  now[at]=id;
  const fits=()=>h.pairs!.filter(p=>now.every((x,i)=>!x||p[i]===x));
  if(h.pairs)rows.forEach((t,i)=>{if(i===at||!t.supervisor_person_id)return;now[i]=t.supervisor_person_id;if(!fits().length)now[i]=null;});
  if(h.pairs)rows.forEach((_,i)=>{const left=now[i]?[]:[...new Set(fits().map(p=>p[i]))];if(left.length===1)now[i]=left[0]??null;});
  rows.forEach((t,i)=>{t.supervisor_person_id=now[i]!;});h.joining=now[rows.length]!;};

/** On a person's card: each role with who takes it. A choice only where there is one; it is never made silently. Where no
 *  rule asks for a lead the duty has none, unless one is picked. */
export function handoverFields(c:Row,redraw:()=>void):HTMLElement|null{
  const h=of(c);if(!h)return null;
  const line=(label:string,all:number,choices:Choice[],chosen:string|null,none:string,choose:(id:string)=>void)=>{
    if(all<2)return el('p',{class:'muted'},`${label}: ${choices[0]?.display_name||none}`);
    const pick=select(label,choices.map(x=>({value:x.person_id,label:x.display_name})),chosen||'',!!chosen,'Choose…');  // once chosen, only another person: no empty choice
    pick.wrap.classList.add('wk-pick');
    pick.input.addEventListener('change',()=>{if(pick.input.value){choose(pick.input.value);redraw();}});
    return pick.wrap;};
  const free=(lead:NonNullable<Handover['team_lead']>)=>{
    const pick=select('Team lead',lead.choices.map(x=>({value:x.person_id,label:x.display_name})),lead.person_id||'',false,'Nobody');
    pick.wrap.classList.add('wk-pick');
    pick.input.addEventListener('change',()=>{lead.person_id=pick.input.value||null;redraw();});
    return pick.wrap;};
  return el('div',{class:'wk-handover'},
    h.team_lead?.optional?free(h.team_lead):h.team_lead?line('Team lead',h.team_lead.choices.length,h.team_lead.choices,h.team_lead.person_id,'nobody',id=>{h.team_lead!.person_id=id;}):'',
    ...(h.supervision||[]).map((t,at)=>line(`Who supervises ${t.display_name}`,t.choices.length,fitting(h,at),t.supervisor_person_id,'nobody by name',id=>chooseSupervisorOf(h,at,id))));
}
