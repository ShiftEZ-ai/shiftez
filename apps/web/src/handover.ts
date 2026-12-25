/** Replacing somebody others depend on: who takes the lead, and who supervises each trainee of the person who leaves. The
 *  server says who may (fill options: `handover`); here it is shown, chosen where it has to be, and sent with the change. */
import {el,select} from './dom.js';
import type {DutyHandover} from './generated.js';
import type {Row} from './types.js';

type Choice={person_id:string;display_name:string};
export type Handover={team_lead?:{choices:Choice[];person_id:string|null};
  supervision?:{person_id:string;display_name:string;choices:Choice[];supervisor_person_id:string|null}[]};
const of=(c:Row)=>c.handover as Handover|undefined;

/** Somebody has to be chosen first: the person who comes may not take the role, and several already there may. */
export const handoverOpen=(c:Row)=>{const h=of(c);
  return !!h&&(!!h.team_lead&&!h.team_lead.person_id&&h.team_lead.choices.length>0||(h.supervision||[]).some(t=>!t.supervisor_person_id&&t.choices.length>0));};
/** The roles as the change names them, or nothing when nobody depended on the person who leaves. */
export const handoverCommand=(c:Row):DutyHandover|undefined=>{const h=of(c);
  return h&&{team_lead_person_id:h.team_lead?.person_id??null,
    supervisors:(h.supervision||[]).map(t=>({trainee_person_id:t.person_id,supervisor_person_id:t.supervisor_person_id}))};};
/** The seats of a draft session once `c` is on it: the lead and the trainees go where they were given, the rest stays. */
export const handedOver=(seats:Row[],c:Row):Row[]=>{const h=handoverCommand(c);if(!h)return seats;
  const taken=new Map(h.supervisors!.map(t=>[t.trainee_person_id,t.supervisor_person_id]));
  return seats.map(p=>({...p,...(of(c)!.team_lead&&p.person_id===h.team_lead_person_id?{team_lead:true}:{}),
    ...(taken.has(String(p.person_id))?{supervisor_person_id:taken.get(String(p.person_id))}:{})}));};
/** Whether a fresh answer still offers the same people for the same roles (what was chosen is the reader's, not compared). */
export const sameHandover=(a:Row,b:Row)=>{const roles=(c:Row)=>{const h=of(c);return JSON.stringify(h?[h.team_lead?.choices.map(x=>x.person_id)??null,
  (h.supervision||[]).map(t=>[t.person_id,t.choices.map(x=>x.person_id)])]:null);};return roles(a)===roles(b);};
/** "Team lead: Name", "Trainee: supervised by Name": the same words in the check, the list of changes and the approval. */
export const handoverWords=(h:DutyHandover|null|undefined,name:(id:string)=>string,led:boolean)=>!h?[]:[
  ...(led?[`Team lead: ${h.team_lead_person_id?name(h.team_lead_person_id):'nobody'}`]:[]),
  ...(h.supervisors||[]).map(t=>`${name(t.trainee_person_id)}: ${t.supervisor_person_id?`supervised by ${name(t.supervisor_person_id)}`:'no named supervisor'}`)];

/** On a person's card: each role with who takes it. A choice only where there is one; it is never made silently. */
export function handoverFields(c:Row,redraw:()=>void):HTMLElement|null{
  const h=of(c);if(!h)return null;
  const line=(label:string,choices:Choice[],chosen:string|null,none:string,choose:(id:string)=>void)=>{
    if(choices.length<2)return el('p',{class:'muted'},`${label}: ${choices[0]?.display_name||none}`);
    const pick=select(label,choices.map(x=>({value:x.person_id,label:x.display_name})),chosen||'',false,chosen?undefined:'Choose…');
    pick.wrap.classList.add('wk-pick');
    pick.input.addEventListener('change',()=>{if(pick.input.value){choose(pick.input.value);redraw();}});
    return pick.wrap;};
  return el('div',{class:'wk-handover'},
    h.team_lead?line('Team lead',h.team_lead.choices,h.team_lead.person_id,'nobody',id=>{h.team_lead!.person_id=id;}):'',
    ...(h.supervision||[]).map(t=>line(`Who supervises ${t.display_name}`,t.choices,t.supervisor_person_id,'nobody by name',id=>{t.supervisor_person_id=id;})));
}
