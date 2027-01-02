/** The views a schedule asks for by what is in it: one source for the app's Schedule (wb_view.ts) and for the exported page
 *  (schedule_page.ts), which carries this module in its one script. So it knows words alone: no record, no page, no import. */

/** Letters as they are compared: no accents, no capitals. */
export const plainWords=(s:string)=>s.normalize('NFKD').replace(/\p{M}/gu,'').toLowerCase();
/** A short one-way mark of some words (FNV-1a): it stands for a name where the name itself must not be kept. */
export const markOf=(words:string)=>{let h=2166136261;for(const c of words){h^=c.codePointAt(0)!;h=Math.imul(h,16777619);}return (h>>>0).toString(36);};

/** Services that share their first or last words, two at least, are one department to whoever reads them, and it is called by
 *  those words: "Walk-in Eye Clinic" and "Virtual Eye Clinic" are Eye Clinic. Widest first. What is only a part of another,
 *  or is every service there is, is left out. */
export function serviceFamilies(services:readonly string[]):{name:string;services:string[]}[]{
  const ones=[...new Set(services)],by=new Map<string,{name:string;of:Set<string>}>();
  for(const one of ones){const w=one.split(/[^\p{L}\p{M}\p{N}&'’]+/u).filter(Boolean);
    for(let n=2;n<=w.length;n++)for(const at of new Set([0,w.length-n])){
      const name=w.slice(at,at+n).join(' '),key=plainWords(name);if(!by.has(key))by.set(key,{name,of:new Set()});by.get(key)!.of.add(one);}}
  const found=[...by.values()].filter(x=>x.of.size>1&&x.of.size<ones.length).sort((a,b)=>b.of.size-a.of.size||b.name.length-a.name.length);
  return found.filter((x,i)=>!found.slice(0,i).some(y=>[...x.of].every(s=>y.of.has(s)))).map(x=>({name:x.name,services:[...x.of]}));}

/** `services`: narrowed to these. `overtime`: to whoever works overtime. */
export interface ReadyView{id:string;name:string;rows:'people'|'duties';services?:string[];overtime?:true}
const FAMILIES=3;
/** A department of several services, and overtime (by the department's own short sign) as rows of people and as a grid. */
export const readyViews=(services:readonly string[],overtime:string):ReadyView[]=>[
  ...serviceFamilies(services).slice(0,FAMILIES).map((f):ReadyView=>({id:'services-'+markOf(plainWords(f.name)),name:f.name,rows:'duties',services:f.services})),
  ...(overtime?[{id:'overtime-people',name:overtime+' People',rows:'people',overtime:true},{id:'overtime-grid',name:overtime+' Grid',rows:'duties',overtime:true}] as ReadyView[]:[])];
