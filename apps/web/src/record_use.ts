/** What uses a record: read before it is renamed, switched off or ended, and an unused one stands out. Counted from
 *  lists this page already holds; when one of them is not held the column is left out, never shown as unused. No DOM. */
import {plural} from './dom.js';
import type {Row} from './types.js';

type Use={from:string;unit:[string,string];/** The records of this kind one row uses, while it is in use itself. */ids:(r:Row,today:string)=>string[];
  /** The People table's own filter for them. */people?:string};
const live=(r:Row,today:string)=>r.active!==false&&!r.revoked&&!r.withdrawn&&(!r.starts_on||String(r.starts_on)<=today)&&(!r.ends_on||String(r.ends_on)>today);
const USES:Record<string,Use>={
  categories:{from:'people',unit:['person','people'],ids:r=>r.active===false?[]:(r.current_category_ids||[]) as string[],people:'rank'},
  services:{from:'eligibilities',unit:['person','people'],ids:(r,t)=>live(r,t)?[String(r.service_id)]:[],people:'services'},
  capabilities:{from:'grants',unit:['person','people'],ids:(r,t)=>live(r,t)?[String(r.capability_id)]:[],people:'skills'},
  location_types:{from:'locations',unit:['location','locations'],ids:r=>r.active!==false&&r.location_type_id?[String(r.location_type_id)]:[]},
  operating_calendars:{from:'services',unit:['service','services'],ids:r=>r.active!==false&&r.calendar_id?[String(r.calendar_id)]:[]},
};
export interface RecordUse{count:(id:string)=>number;words:(id:string)=>string;people?:string}
/** How many records use each one of `kind`; null when this kind is not counted or its list is not held. */
export function recordUse(kind:string,catalogues:Record<string,Row[]>,held:object|undefined,today:string):RecordUse|null{
  const use=USES[kind];if(!use||!held||!(use.from in held))return null;
  const active=new Set((catalogues.people||[]).filter(p=>p.active!==false).map(p=>String(p.id))),users=new Map<string,Set<string>>();
  for(const r of catalogues[use.from]||[]){
    // Someone who has left no longer counts, and two grants for one person are one person.
    const who=String(r.person_id||r.id);if(r.person_id&&!active.has(who))continue;
    for(const id of use.ids(r,today))users.set(id,(users.get(id)||new Set()).add(who));}
  const count=(id:string)=>users.get(id)?.size||0;
  return {count,words:id=>count(id)?plural(count(id),use.unit[0],use.unit[1]):'Not used',people:use.people};
}
