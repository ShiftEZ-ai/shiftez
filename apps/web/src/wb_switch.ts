/** Which look a page opens in while the new Schedule and Rules are built beside today's. `?look=new` in the address turns
 *  the new one on in this browser and `?look=today` turns it off; nothing in the product offers it yet. */
import {phoneQuery} from './dom.js';

export type WbPage='schedule'|'rules';
/** Flip a page to true once it covers every feature of today's page. */
export const WB_DEFAULT:Readonly<Record<WbPage,boolean>>={schedule:false,rules:false};
const KEY='rota.look.';
/** The page's look from the address, else as last chosen in this browser, else the default. A phone keeps today's page. */
export function workbenchOn(page:WbPage,query:URLSearchParams=new URLSearchParams(location.hash.split('?')[1]||'')):boolean{
  const asked=query.get('look');
  let kept:string|null=null;
  try{
    if(asked==='new'||asked==='today')localStorage.setItem(KEY+page,asked);
    kept=localStorage.getItem(KEY+page);
  }catch{kept=asked;/* nothing kept in this browser */}
  return !phoneQuery.matches&&(kept==='new'||kept!=='today'&&WB_DEFAULT[page]);
}
const sheets=new Map<string,Promise<void>>();
/** Loads a stylesheet of the new pages once, before their first draw. */
export function loadStyle(file:string):Promise<void>{
  let hit=sheets.get(file);
  if(!hit){
    hit=new Promise<void>((done,failed)=>{
      const link=document.createElement('link');link.rel='stylesheet';link.href=new URL(file,import.meta.url).href;
      link.addEventListener('load',()=>done());
      link.addEventListener('error',()=>{link.remove();sheets.delete(file);failed(new Error('A part of this page did not load. Try again.'));});
      document.head.append(link);
    });
    sheets.set(file,hit);
  }
  return hit;
}
