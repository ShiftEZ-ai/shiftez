/** Which look a page opens in: the new Schedule and Rules, or today's. `?look=today` in the address keeps today's for this
 *  account in this browser and `?look=new` turns the new one on again. */
import {phoneQuery} from './dom.js';
import {loadStyle} from './lazy.js';
import {keepPageState,keptPageState} from './table_view.js';
export {loadStyle};

export type WbPage='schedule'|'rules';
/** Flip a page to true once it covers every feature of today's page. */
export const WB_DEFAULT:Readonly<Record<WbPage,boolean>>={schedule:true,rules:true};
/** The page's look from the address, else as last chosen in this browser, else the default. A phone keeps today's page. */
export function workbenchOn(page:WbPage,query:URLSearchParams=new URLSearchParams(location.hash.split('?')[1]||'')):boolean{
  const asked=query.get('look');
  if(asked==='new'||asked==='today')keepPageState('wb-look-'+page,asked);
  const kept=keptPageState<string>('wb-look-'+page);
  return !phoneQuery.matches&&(kept==='new'||kept!=='today'&&WB_DEFAULT[page]);
}
/** The stylesheets every layout of the new Schedule needs. */
export const scheduleStyles=()=>Promise.all([loadStyle('workbench.css'),loadStyle('raised_marks.css'),loadStyle('load_bar.css'),loadStyle('wb_schedule.css')]).then(()=>{});
