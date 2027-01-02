/** Which look a page opens in: the new Schedule and Rules, or today's. `?look=today` in the address keeps today's for this
 *  account in this browser and `?look=new` turns the new one on again. */
import {phoneQuery} from './dom.js';
import {keepPageState,keptPageState} from './table_view.js';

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
const sheets=new Map<string,Promise<void>|Comment>();
/** Loads a stylesheet of the new pages once, before their first draw. It fails as a module does (lazy.ts missing): a deploy may have taken it away. */
export function loadStyle(file:string):Promise<void>{
  const hit=sheets.get(file);
  if(hit instanceof Promise)return hit;
  const ready=new Promise<void>((done,failed)=>{
    const link=document.createElement('link');link.rel='stylesheet';link.href=new URL(file,import.meta.url).href;
    link.addEventListener('load',()=>done());
    link.addEventListener('error',()=>{
      // Keep the cascade order when a shared sheet fails but the page's own sheet loads.
      const slot=document.createComment(file);link.replaceWith(slot);sheets.set(file,slot);
      failed(new TypeError('Part of this page is missing. Try again.'));
    });
    if(hit)hit.replaceWith(link);else document.head.append(link);
  });
  sheets.set(file,ready);
  return ready;
}
/** Shared controls first, then the page's own styles. */
const workbenchStyles=(...files:string[])=>Promise.all(['workbench.css',...files].map(loadStyle)).then(()=>{});
export const scheduleStyles=()=>workbenchStyles('raised_marks.css','load_bar.css','wb_schedule.css');
export const rulesStyles=()=>workbenchStyles('wb_rules.css');
