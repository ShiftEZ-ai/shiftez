// Recurring sessions counted as one per series: setup reads it without the page that edits them (recurring_sessions.ts).
import {labelOf} from './dom.js';
import {activeOn} from './form_facts.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';
import type {SeriesGroup} from './recurring_sessions.js';

const timesOf=(s:Row)=>[...new Set(((s.definition?.days||[]) as Row[]).map(d=>`${d.start_time}–${d.end_time}`))].join(', ');
/** The series grouped into series types, sorted by clinic, then start time and duty type. */
export function seriesGroups(ctx:Context,today:string):SeriesGroup[]{
  const c=ctx.catalogues,find=(kind:string)=>(id:string)=>(c[kind]||[]).find(r=>r.id===id);
  const service=find('services'),location=find('locations'),locType=find('location_types'),type=find('assignment_types');
  const groups=new Map<string,SeriesGroup>();
  for(const s of c.recurring_series||[]){
    const d=s.definition||{},svc=service(d.service_ids?.[0]||''),loc=location(s.location_id);
    const clinic=svc?labelOf(svc):loc?labelOf(loc):'No clinic',times=timesOf(s),t=type(s.assignment_type_id);
    const key=[svc?.id||loc?.id||'',s.assignment_type_id,times,s.starts_on,s.ends_on||'',s.active!==false].join('|');
    let g=groups.get(key);
    if(!g){const state=s.active===false?'Inactive':activeOn(s,today)?'Active':s.starts_on>today?'Upcoming':'Ended';
      g={id:key,series:[],clinic,clinicType:loc?labelOf(locType(loc.location_type_id)||{name:'Other places'}):'Other places',type:t,typeName:t?labelOf(t):'No duty type',
        times,start:times.slice(0,5),starts_on:s.starts_on,ends_on:s.ends_on||null,active:s.active!==false,state,days:new Map(),people:[],description:''};groups.set(key,g);}
    g.series.push(s);
    for(const day of (d.days||[]) as Row[]){const list=g.days.get(day.weekday)||[];list.push(s);g.days.set(day.weekday,list);}
    for(const p of (d.default_person_ids||[]) as string[])if(!g.people.includes(p))g.people.push(p);
  }
  // A description repeated across rows ("Reference fixed clinic; …") says nothing about this row: only its own shows.
  const said=new Map<string,number>();
  for(const g of groups.values()){const ds=new Set(g.series.map(s=>String(s.description||'').trim()));g.description=ds.size===1?[...ds][0]:'';said.set(g.description,(said.get(g.description)||0)+1);}
  for(const g of groups.values())if((said.get(g.description)||0)>1)g.description='';
  return [...groups.values()].sort((a,b)=>a.clinic.localeCompare(b.clinic)||a.start.localeCompare(b.start)||a.typeName.localeCompare(b.typeName)||a.starts_on.localeCompare(b.starts_on));
}
