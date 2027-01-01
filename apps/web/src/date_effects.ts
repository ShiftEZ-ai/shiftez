/** The date-set save changes the calendar only. Draft reconciliation is a separate decision. */
import {bidi,el,formatDate,plural,table} from './dom.js';
import {parseDay} from './date_picker.js';
import type {OpeningImpact,OpeningParticipant} from './generated.js';
import {openingActions,openingReasons} from './opening_labels.js';
import {renderPager} from './table_view.js';

const actions={...openingActions,omit:'Omit session',suspend:'Release usual staff',restore:'Restore'};
type Action=keyof typeof actions;
type Effect=Pick<OpeningImpact,'occurrence_on'|'reasons'> & {
  action:Action;series_name:string|null;before_participants:OpeningParticipant[];after_participants:OpeningParticipant[];skipped:string[];
};
type DateImpact={name:string;date_effect_count:number;date_effects?:Effect[];date_effect_counts?:Partial<Record<Action,number>>;date_people?:Record<string,string>};

// Rows render lazily, so verify the whole result before the save button can use its fingerprint.
export function validDateEffects({date_effect_count:total,date_effects:rows,date_effect_counts:counts,date_people:people}:Partial<DateImpact>){
  if(total===undefined||!Number.isSafeInteger(total)||total<0)return false;
  if(counts!==undefined)return rows===undefined&&people===undefined&&counts!==null&&
    typeof counts==='object'&&!Array.isArray(counts)&&Object.entries(counts).every(([key,n])=>
      Object.hasOwn(actions,key)&&Number.isSafeInteger(n)&&n>0)&&Object.values(counts).reduce((a,b)=>a+b,0)===total;
  const seats=(list:OpeningParticipant[])=>Array.isArray(list)&&list.every(p=>typeof p?.person_id==='string'&&
    (p.source===null||typeof p.source==='string')&&typeof p.fixed==='boolean');
  return Array.isArray(rows)&&rows.length===total&&people!==null&&typeof people==='object'&&!Array.isArray(people)&&
    Object.values(people).every(v=>typeof v==='string')&&
    rows.every(r=>r&&typeof r.action==='string'&&Object.hasOwn(actions,r.action)&&
      (r.occurrence_on===null?r.action==='review':typeof r.occurrence_on==='string'&&parseDay(r.occurrence_on)===r.occurrence_on)&&
      (r.series_name===null||typeof r.series_name==='string')&&seats(r.before_participants)&&seats(r.after_participants)&&
      Array.isArray(r.reasons)&&r.reasons.every(key=>Object.hasOwn(openingReasons,key))&&
      Array.isArray(r.skipped)&&r.skipped.every(value=>typeof value==='string'));
}

export function hasDateEffects(impact:DateImpact){
  return impact.date_effect_count>0;
}

export function dateEffects(impact:DateImpact){
  const rows=impact.date_effects||[],counts=impact.date_effect_counts;
  const summary=el('summary',{},bidi(impact.name),' · ');
  if(counts)return el('p',{},bidi(impact.name),' · ',
    (Object.keys(counts) as Action[]).map(key=>actions[key]+' '+counts[key]).join(' · '),' · Details limited to rota editors');
  const held=rows.filter(r=>r.action==='review').length;
  summary.append(plural(rows.length,'affected session'),held?' · '+held+' held for review':'');
  const grid=el('div'),pager=el('div'),details=el('details',{},summary,grid,pager),size=20;
  const people=(seats:OpeningParticipant[])=>seats.length?el('div',{},...seats.map(p=>el('div',{},
    bidi(impact.date_people?.[p.person_id]||'Staff member'),' · ',p.source?.replaceAll('_',' ')||'Unknown source',p.fixed?' · Fixed':''))):'—';
  function show(first:number){
    const page=rows.slice(first,first+size);
    grid.replaceChildren(table(['Date and session','Draft change','Before','After'],page.map(r=>[
      el('div',{},r.occurrence_on?formatDate(r.occurrence_on):'Date unknown',el('div',{},bidi(r.series_name||'Single session'))),
      el('div',{},actions[r.action],...r.reasons.map(code=>el('div',{},openingReasons[code])),
        ...r.skipped.map(code=>el('div',{},'Skipped · ',code.toLowerCase().replaceAll('_',' ')))),
      people(r.before_participants),r.action==='close'?'Closed':people(r.after_participants),
    ])));
    renderPager(pager,{status:`${first+1}–${first+page.length} of ${rows.length}`,statusRole:true,
      hasPrevious:first>0,hasNext:first+size<rows.length,onPrevious:()=>show(first-size),onNext:()=>show(first+size)});
  }
  details.addEventListener('toggle',()=>{if(details.open&&!grid.childElementCount)show(0);});
  return details;
}
