/** Which dated records hold on one day: the server's rule (packages/domain/conditions.py rule_holds), over the lists this
 *  reader holds. Imports nothing but types, so any screen may use it. */
import type {Catalogues,Row} from './types.js';

/** Dated facts apply from their start, up to (but not including) their end. */
export const activeOn=(r:Row|undefined,day:string)=>!!r&&!r.revoked&&r.active!==false&&(!r.starts_on||r.starts_on<=day)&&(!r.ends_on||r.ends_on>day);

export type Placement={ranks:string[];programmes:string[];rotations:string[];cohorts:string[]};
/** Every person's rank, programme, rotation and cohort on `day`, as ids. A record counts while it and what it names are
 *  both in force; a rotation, while its cohort and the cohort's programme are too. A record the lists do not hold (another
 *  programme's, a rotation that ended over a year ago) is left out: what is missing here is not known to be missing. */
export function placedOn(c:Catalogues,day:string):(person:Row)=>Placement{
  const rows=(kind:string)=>(c[kind]||[]) as Row[];
  const inForce=(kind:string)=>new Map(rows(kind).filter(r=>activeOn(r,day)).map(r=>[String(r.id),r]));
  const held=(kind:string)=>{const m=new Map<string,Row[]>();
    for(const r of rows(kind))if(!r.withdrawn&&activeOn(r,day)){const own=m.get(r.person_id);if(own)own.push(r);else m.set(r.person_id,[r]);}return m;};
  const ranks=inForce('categories'),programmes=inForce('programmes'),types=inForce('rotation_types'),cohorts=inForce('cohorts');
  const memberships=held('memberships'),roster=held('programme_memberships'),rotations=held('rotations');
  return p=>{
    // Somebody who has left holds nothing from their last day on, whatever their records still say.
    const here=p.configured_active===true||(p.inactive_from?day<String(p.inactive_from):p.active!==false);
    const of=(list:Map<string,Row[]>)=>here&&list.get(p.id)||[],ids=(own:Row[],key:string,known:Map<string,Row>)=>[...new Set(own.map(r=>String(r[key]||'')))].filter(id=>known.has(id));
    const running=of(rotations).filter(r=>{const cohort=cohorts.get(String(r.cohort_id));return !!cohort&&(!cohort.programme_id||programmes.has(String(cohort.programme_id)));});
    return {ranks:ids(of(memberships),'category_id',ranks),programmes:ids(of(roster),'programme_id',programmes),
      rotations:ids(running,'rotation_type_id',types),cohorts:ids(running,'cohort_id',cohorts)};
  };
}
