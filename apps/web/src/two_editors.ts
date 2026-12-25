/** Two people edit one record. A save made on an older version is refused, so nothing is overwritten; this shows what
 *  the other person changed beside one's own entries and saves both together. The form itself is never redrawn: what
 *  was typed stays. A field only the other person changed is taken over; one that both changed waits for an answer. */
import {ApiError,get} from './api.js';
import {announce,el,note,shownName} from './dom.js';
import type {Row,Catalogues} from './types.js';

type Values=Record<string,unknown>;
export type Side='mine'|'theirs';
export interface Difference{path:string;mine:unknown;theirs:unknown;/** Both changed it, or it belongs with something this person changed. */asks:boolean}

const plain=(v:unknown):v is Values=>!!v&&typeof v==='object'&&!Array.isArray(v);
/** A record's settings one by one: its own fields and, one level down, those of its definition. */
const flat=(v:Values):Values=>Object.fromEntries(Object.entries(v).flatMap(([k,x])=>k==='definition'&&plain(x)?Object.entries(x).map(([d,y])=>['definition.'+d,y]):[[k,x]]));
const sorted=(v:unknown):unknown=>Array.isArray(v)?v.map(sorted):plain(v)?Object.fromEntries(Object.keys(v).sort().filter(k=>v[k]!==undefined).map(k=>[k,sorted(v[k])])):v;
const exact=(v:unknown)=>JSON.stringify(sorted(v))??'';
/** Empty in the form ('') and empty in the record (null, no list) are the same. */
const same=(a:unknown,b:unknown)=>{const n=(v:unknown)=>v===''||v==null||Array.isArray(v)&&!v.length?'':exact(v);return n(a)===n(b);};
/** The stored switch, not today's state of a dated record. */
const stored=(r:Row):Values=>flat({...r,active:r.configured_active??r.active});

const DATES=['starts_on','ends_on','active','inactive_from'];
/** Settings that only mean something together: half of each version could be a record nobody meant. */
const TOGETHER:Record<string,string[][]>={
  rotations:[['person_id','cohort_id','rotation_type_id','service_id','department_available',...DATES]],
  mentorships:[['person_id','mentor_id','programme_id','assignment_type_ids','service_ids','strength',...DATES]],
  programme_memberships:[['person_id','programme_id','external','home_programme',...DATES]],
  recurring_series:[['assignment_type_id','location_id',...DATES]],
  event_types:[['blocks_duties','attendance','rsvp']],
  contact_types:[['kind','visibility','edited_by','person_may_change']],
};
const ALONE=new Set(['definition.colour']);
const groupOf=(kind:string,path:string):number=>{
  if(path.startsWith('definition.'))return ALONE.has(path)?-1:kind==='recurring_series'?0:100;
  const i=(TOGETHER[kind]||[]).findIndex(g=>g.includes(path));return i>=0?i:DATES.includes(path)?101:-1;};

/** What the record holds now that it did not when the form opened. `was` and `latest` are the record then and now,
 *  `opened` and `now` what the form would send then and now. `meant`: fields it opened with already changed. */
export function differences(kind:string,was:Row,latest:Row,opened:Values,now:Values,meant:readonly string[]=[]):Difference[]{
  const w=stored(was),l=stored(latest),o=flat(opened),n=flat(now),paths=[...new Set([...Object.keys(o),...Object.keys(n)])];
  const typed=new Set(paths.filter(p=>meant.includes(p)||exact(o[p])!==exact(n[p])));
  const groups=new Set([...typed].map(p=>groupOf(kind,p)).filter(g=>g>=0));
  return paths.flatMap(path=>{
    if(!(path in w)&&!(path in l))return [];  // asked only when sending (send to the inbox again)
    const before=path in w?w[path]:o[path],theirs=l[path],mine=n[path]===undefined?before:n[path];
    if(same(before,theirs)||same(mine,theirs))return [];
    return [{path,mine,theirs,asks:typed.has(path)||groups.has(groupOf(kind,path))}];});
}

/** What to send: this person's values with the chosen side of each difference. */
export function merged(kind:string,opened:Values,now:Values,found:readonly Difference[],side:(d:Difference)=>Side):Values{
  const o=flat(opened),n=flat(now);
  for(const d of found){
    if(side(d)==='mine')n[d.path]=d.mine;
    // Left out by the form while unchanged (a contact it cannot show): left out, the server keeps what is stored.
    else if((kind==='people'||kind==='recurring_series')&&o[d.path]===undefined)delete n[d.path];
    else n[d.path]=d.theirs;
  }
  const out:Values={},definition:Values={};
  for(const [k,v] of Object.entries(n))if(k.startsWith('definition.'))definition[k.slice(11)]=v;else out[k]=v;
  if(plain(now.definition))out.definition=definition;
  return out;
}

export interface TwoEditors{
  /** What the form would send, with the other person's changes in it. */value:()=>Values;
  /** The version it is based on. */revision:()=>number|undefined;
  /** The record as it was last read. */record:()=>Row|undefined;
  /** Takes a refusal: true when it was a newer version, which is now shown. */refused:(e:unknown)=>Promise<boolean>;
  /** Throws while a field that both changed has no answer, or while the changes were not in view yet. */settled:()=>void}
/** A field's name and a value in words: bulkWords (bulk_change.ts), handed in so that this file stays free of the forms. */
export interface Words{label:(kind:string,key:string)=>string;value:(kind:string,key:string,v:unknown)=>string}
export interface Pair{label:string;mine:string;theirs:string;/** Chosen already. */side?:Side;pick:(side:Side)=>void}
let sets=0;
/** The fields that differ, one's own value beside the other person's; each row holds one answer. */
export function sideBySide(pairs:readonly Pair[]):HTMLElement{
  const set=++sets;
  return el('table',{class:'two-editors-table'},el('thead',{},el('tr',{},...['Field','Use mine','Use theirs'].map(t=>el('th',{scope:'col'},t)))),
    el('tbody',{},...pairs.map((p,i)=>{const cell=(side:Side,title:string,value:string)=>{
      const input=el('input',{type:'radio',name:`two-editors-${set}-${i}`,value:side,checked:p.side===side,'aria-label':shownName([value],`${p.label}, ${title}`)});
      input.addEventListener('change',()=>p.pick(side));
      return el('td',{'data-side':title},el('label',{},input,el('bdi',{},value)));};
      return el('tr',{},el('th',{scope:'row'},p.label),cell('mine','Use mine',p.mine),cell('theirs','Use theirs',p.theirs));})));
}
/** The first choice of the first row without an answer. */
const unanswered=(root:ParentNode)=>[...root.querySelectorAll('tbody tr')].find(r=>![...r.querySelectorAll('input')].some(i=>i.checked))?.querySelector('input');
/** Throws while a row has no answer, and puts the focus there. */
export function answered(root:ParentNode){
  const first=unanswered(root);
  if(!first)return;
  first.focus();throw new Error('Choose “Use mine” or “Use theirs” for each field.');
}
/** `read`: what the form would send now. Call it once the form holds every field: that is what it opened with. */
export function twoEditors(form:HTMLFormElement,kind:string,row:Row|undefined,read:()=>Values,say:Words,o:{department?:boolean;meant?:string[]}={}):TwoEditors{
  // A stored record the form cannot read back: every field then counts as this person's.
  let opened:Values={};if(row)try{opened=read();}catch{/* said on Save */}
  const slot=el('div',{class:'span-2 two-editors',role:'group','aria-label':'Changed by someone else'});
  slot.hidden=true;form.append(slot);
  let latest=row,drawn='',pressed=false,unseen=false;
  form.addEventListener('submit',()=>{pressed=true;});form.addEventListener('input',()=>{pressed=false;});
  /** Into view, with the focus on the first open question. */
  const show=()=>{unseen=false;slot.scrollIntoView({block:'nearest'});unanswered(slot)?.focus();};
  const answers=new Map<string,{side:Side;theirs:string}>();
  const found=()=>row&&latest&&latest!==row?differences(kind,row,latest,opened,read(),o.meant):[];
  // An answer holds only for the value it was given for: a further change by the other person asks again.
  const answer=(d:Difference):Side|undefined=>{const a=answers.get(d.path);return a&&a.theirs===exact(d.theirs)?a.side:d.asks?undefined:'theirs';};
  const words=(d:Difference,v:unknown)=>say.value(kind,d.path.replace('definition.',''),v);
  const draw=()=>{
    let list:Difference[];try{list=found();}catch{return;}  // a line still being filled in
    const now=exact(list.map(d=>[d,answer(d)]));
    if(now===drawn)return;
    drawn=now;slot.hidden=latest===row;
    const open=list.some(d=>!answer(d));
    slot.replaceChildren(note(!list.length?'Someone else saved this record meanwhile. Nothing differs from yours: save again.'
      :open?'Someone else saved this record meanwhile. Choose where you both changed something, then save again.'
      :'Someone else saved this record meanwhile. Their changes are taken over: save again.','warning'),
      list.length?sideBySide(list.map(d=>({label:say.label(kind,d.path.replace('definition.','')),mine:words(d,d.mine),theirs:words(d,d.theirs),side:answer(d),
        pick:side=>answers.set(d.path,{side,theirs:exact(d.theirs)})}))):'');
  };
  // Typing on changes what is asked. A choice made here only changes the words above.
  for(const type of ['input','change'])form.addEventListener(type,e=>{if(latest===row)return;
    if(slot.contains(e.target as Node)){drawn=exact(found().map(d=>[d,answer(d)]));return;}draw();});
  return {
    value:()=>merged(kind,opened,read(),found(),d=>answer(d)||'mine'),revision:()=>latest?.revision,record:()=>latest,
    async refused(e){
      if(!row||!(e instanceof ApiError&&e.code==='STALE_REVISION'))return false;
      const next=(await get<Catalogues>(`/api/catalogues?include=${kind}${o.department?'&people_scope=department':''}`,{fresh:true}))[kind]?.find(r=>r.id===row.id);
      if(!next||!form.isConnected||next.revision===row.revision)return false;  // removed: the refusal speaks for itself
      latest=next;drawn='';draw();
      form.dispatchEvent(new Event('configuration-inputs-changed'));
      // A check while typing never moves the page or the focus: the next Save shows it first.
      if(pressed)show();else unseen=true;
      announce(slot.querySelector('.notice')?.textContent||'');
      return true;
    },
    settled:()=>{if(unseen){show();throw new Error('');}answered(slot);}};
}
