import {el,bidi,note,plural,table} from './dom.js';
import {renderPager} from './table_view.js';
import {turnDates} from './balance_goal.js';
import type {RankedTurnReport,RankedTurnRow} from './generated.js';

/** Ranked fair turns evidence in review (issue 3851): the decision as proved, each turn period's resolved dates, and
 *  every eligible person with their tier, rank at duty time, earlier turns (unknown stays unknown), turns here and the
 *  reason for each fallback or repeat. Rows come from the reviewed run's own report, 50 to a page. */
const PAGE=50;
export const RANKED_DECISION:Record<RankedTurnReport['decision'],string>={proven:'Order proven',avoidable:'A better order exists',
  unverified:'Turn order could not be verified',not_applicable:'No counted places'};
export function rankedProblem(reason:string):string{
  switch(reason){
    case 'unknown_history':return 'Earlier turns are unknown for someone eligible: a published rota is missing or two overlap. Full and partial Apply stay blocked.';
    case 'changed_links':return 'The proposed links changed since the order was proved. Review the latest proposal.';
    case 'no_counted_places':return 'No place in this rota counts toward these turns.';
    // A solver status (OPTIMAL, FEASIBLE, INFEASIBLE, UNKNOWN) is shown exactly as the solver returned it.
    default:return `The order was not proved. Solver status: ${reason}. Full and partial Apply stay blocked.`;
  }
}
const count=(n:number|null|undefined)=>n==null?'Unknown':String(n);
export function rankedTurnDetails(report:RankedTurnReport,title:string,words:{person:(id:string)=>string;rank:(id:string)=>string;
  duty:(shiftId:string)=>string;service:(id:string)=>string}):HTMLElement{
  const pools=new Map(report.pools.map(pool=>[pool.goal_id,pool]));
  const proven=report.decision==='proven';
  // The proof compares whole rotas: it shows no order does better overall, not which constraint forced one place.
  const reason=(link:RankedTurnRow['links'][number])=>link.reason==='fallback'
    ?(proven?' · Fallback: no order of the whole rota fills earlier tiers more (a rota-wide trade-off)':' · Fallback, not verified')
    :link.reason==='repeat'?(proven?' · Repeat: no order of the whole rota gives fewer repeats (a rota-wide trade-off)':' · Repeat, not verified'):'';
  const group=(goal:string)=>{const ids=pools.get(goal)?.service_ids||[];
    return ids.length?'Service group: '+ids.map(words.service).join(', '):'Service group';};
  const host=el('div'),nav=el('div');
  let offset=0;
  const draw=()=>{
    const page=report.rows.slice(offset,offset+PAGE);
    host.replaceChildren(table(['Person','Counted with','Turn period','Tier','Rank at duty time','Earlier turns','Earlier this period','Turns','Places'],
      page.map(row=>{const pool=pools.get(row.pool.goal_id);
        const tiered=row.tier!=null;
        return [bidi(words.person(row.person_id)),row.pool.supervisor_person_id?bidi(words.person(row.pool.supervisor_person_id)):group(row.pool.goal_id),
          pool?turnDates([pool.period.starts_on,pool.period.ends_on]):'',tiered?`Tier ${row.tier}`:'Outside every tier',
          row.rank_category_id?bidi(words.rank(row.rank_category_id)):row.links.length?'See each place':'No place',
          tiered?count(row.prior):'Not compared',tiered?count(row.earlier):'Not compared',String(row.turns),
          row.links.length?el('ul',{},...row.links.map(link=>el('li',{},words.duty(link.shift_id),link.tier?` · Tier ${link.tier}`:' · Outside every tier',
            link.rank_category_id?el('span',{},' · ',bidi(words.rank(link.rank_category_id))):'',reason(link)))):'None'];}),
      'No one is eligible for these turns.'));
    renderPager(nav,{status:report.rows.length?`${offset+1}–${Math.min(offset+PAGE,report.rows.length)} of ${report.rows.length}`:'',
      hasPrevious:offset>0,hasNext:offset+PAGE<report.rows.length,style:'button',statusRole:true,
      onPrevious:()=>{offset-=PAGE;draw();},onNext:()=>{offset+=PAGE;draw();}});
  };
  draw();
  return el('details',{class:'auto-how'},el('summary',{},title,' · ',RANKED_DECISION[report.decision]),
    report.decision==='unverified'||report.decision==='not_applicable'?el('p',{},rankedProblem(report.reason)):'',
    report.decision==='avoidable'?note('Another order fills earlier tiers or gives fewer repeats. Full and partial Apply stay blocked.','warning'):'',
    el('ul',{},...report.pools.map(pool=>el('li',{},pool.service_ids?.length?group(pool.goal_id)+' · ':'',
      `${plural(pool.tiers,'tier')} · Turn period · ${turnDates([pool.period.starts_on,pool.period.ends_on])} · `,
      pool.history?`History · ${turnDates([pool.history.starts_on,pool.history.ends_on])}`:'History · None'))),
    host,nav);
}
