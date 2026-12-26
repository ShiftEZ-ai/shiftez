/** Which rule applies?, beside the rules: one person on one day. The server decides (/api/policies/applies) and person_day.ts
 *  draws its answer, here as everywhere else; this asks for whom and when, and tells the open rule how its lines fare. */
import {el,select,field,labelOf,departmentToday,readFailed,emptyLine} from './dom.js';
import {get,sessionChanged} from './api.js';
import {dateValue} from './date_picker.js';
import {peopleChoices} from './forms.js';
import {personName} from './person_label.js';
import {personDayView,type DayView} from './person_day.js';
import {tagLabel} from './tags.js';
import {working} from './loading.js';
import {linkButton,type Fares,type RulesDesk} from './wb_rules_model.js';
import type {Context} from './forms.js';

/** Whom and which day were asked about last, while this page is used. */
const last={person:'',day:'',name:'',lines:new Map<string,Fares>()};
export const askedNow=()=>last.person&&last.lines.size?{name:last.name,lines:last.lines}:null;
export const forgetAsked=()=>{last.person='';last.day='';last.name='';last.lines=new Map();};
const FARES={holds:'wins',no_effect:'covered',replaced:'replaced'} as const,ORDER:readonly Fares[]=['wins','covered','replaced'];
/** How each line fares for the person: one that holds with any of its numbers holds. */
export function faresOf(lines:DayView['lines']):Map<string,Fares>{
  const out=new Map<string,Fares>();
  for(const l of lines){if(!l.line_id)continue;const now=FARES[l.state],was=out.get(l.line_id);if(!was||ORDER.indexOf(now)<ORDER.indexOf(was))out.set(l.line_id,now);}
  return out;
}

export function whichRule(ctx:Context,desk:RulesDesk,schedule:(person:string,day:string)=>void,answered:()=>void):{root:HTMLElement;start:()=>void;turned:()=>void}{
  const who=select('Person',peopleChoices(ctx),last.person),day=field('Day','date',last.day||departmentToday(),{required:true}),out=el('div',{class:'wr-applies','aria-live':'polite'});
  who.wrap.dataset.lookup='';day.wrap.dataset.lookup='';
  let request=0,answer:{view:DayView;on:string;person:string;first:string}|null=null;
  const name=(kind:string,id:string)=>{const r=(ctx.catalogues[kind]||[]).find(x=>x.id===id);return r?labelOf(r):tagLabel(ctx,id)||labelOf(r);};
  /** Opens a line in its rule; an older kind of rule opens as it does from the list. */
  const open=(rule:string,line:string|null)=>{const list=desk.list(),entry=list.all.find(e=>e.rule?.id===rule);if(entry)return desk.open(entry.id,line||undefined);
    const older=list.older().find(p=>p.id===rule),kept=older?undefined:list.kept().find(p=>p.id===rule);if(older)list.openOlder(older);else if(kept)list.openKept(kept);};
  const show=()=>{const {view,on,person}=answer!,shown=answer!.first=desk.current(),first=desk.list().all.find(e=>e.id===shown)?.rule?.id as string|undefined;
    // The session decides the rest (its clinic, duty type and hours): the Schedule shows that day's.
    out.replaceChildren(personDayView(view,{person,name,open,first,noSessions:true}),linkButton('See on the Schedule',()=>schedule(person,on)));};
  async function run(){
    const current=++request,person=who.input.value,on=dateValue(day.input);last.person=person;last.day=on||'';answer=null;
    if(!person||!on){last.lines=new Map();out.replaceChildren(emptyLine('Choose a person to see the number each rule gives them.'));answered();return;}
    out.replaceChildren(working('Finding the rules…'));
    try{
      const view=await get<DayView>(`/api/policies/applies?person_id=${encodeURIComponent(person)}&day=${on}&view=true&partial=true`);if(current!==request)return;
      last.name=personName(person);last.lines=faresOf(view.lines);answer={view,on,person,first:''};show();answered();
    }catch(error){if(current===request&&!sessionChanged(error))out.replaceChildren(readFailed('the rules',error,()=>void run()));}
  }
  who.input.addEventListener('change',()=>void run());day.input.addEventListener('change',()=>void run());
  return {root:el('div',{class:'wr-check'},el('div',{class:'wr-check-ask'},who.wrap,day.wrap),out),/** Once the rules are there: asks again for whoever was asked about last. */start:()=>void run(),/** Another rule is open: what it limits comes first. */turned:()=>{if(answer&&answer.first!==desk.current())show();}};
}
