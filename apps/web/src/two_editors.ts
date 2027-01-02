/** Two people edit one record. A save made on an older version is refused, so nothing is overwritten; this shows what
 *  the other person changed beside one's own entries and saves both together. The form itself is never redrawn: what
 *  was typed stays. What only the other person changed is taken over; what both changed waits for an answer. Fields that
 *  mean something only together are one question with one answer. */
import {ApiError,get} from './api.js';
import {announce,el,note,shownName} from './dom.js';
import type {Row,Catalogues} from './types.js';

type Values=Record<string,unknown>;
export type Side='mine'|'theirs';
export interface Difference{path:string;mine:unknown;theirs:unknown;/** The question it is part of: its group's, or its own. */key:string;/** Both people changed something in that question. */asks:boolean}

const plain=(v:unknown):v is Values=>!!v&&typeof v==='object'&&!Array.isArray(v);
/** A record's settings one by one: its own fields and, one level down, those of its definition. */
const flat=(v:Values):Values=>Object.fromEntries(Object.entries(v).flatMap(([k,x])=>k==='definition'&&plain(x)?Object.entries(x).map(([d,y])=>['definition.'+d,y]):[[k,x]]));
const sorted=(v:unknown):unknown=>Array.isArray(v)?v.map(sorted):plain(v)?Object.fromEntries(Object.keys(v).sort().filter(k=>v[k]!==undefined).map(k=>[k,sorted(v[k])])):v;
const exact=(v:unknown)=>JSON.stringify(sorted(v))??'';
/** Opening hours by day: a form names every day, a record may leave its closed ones out. */
const openDays=(v:unknown)=>Array.isArray(v)&&v.length&&v.every(x=>plain(x)&&'weekday' in x&&Array.isArray(x.windows))
  ?(v as {weekday:number;windows:unknown[]}[]).filter(x=>x.windows.length).sort((a,b)=>a.weekday-b.weekday):v;
/** Empty in the form ('') and empty in the record (null, no list) are the same. */
const empty=(v:unknown)=>v===''||v==null||Array.isArray(v)&&!v.length;
/** Settings whose form leaves out what is empty or off inside them, while the record names it. */
const SPARSE=new Set(['audience','default_audience','entries']);
const filled=(v:unknown):unknown=>Array.isArray(v)?v.map(filled):plain(v)?Object.fromEntries(Object.entries(v).filter(([,x])=>!empty(x)&&x!==false).map(([k,x])=>[k,filled(x)])):v;
const same=(path:string,a:unknown,b:unknown)=>{const n=(x:unknown)=>{const v=openDays(SPARSE.has(path)?filled(x):x);return empty(v)?'':exact(v);};return n(a)===n(b);};
/** Stored settings the server leaves out when empty or unset (exclude_if in schemas.py): still compared so an edit on
 *  one side is never kept or lost unseen. */
const OMITTED_STORED:Record<string,()=>Values>={
  recurring_series:()=>({'definition.time_overrides':{},'definition.excluded_date_set_ids':[],'definition.suspend_default_date_set_ids':[]}),
  operating_calendars:()=>({'definition.date_set_rules':[]}),
  assignment_types:()=>({'definition.mandatory_compensation':null}),
};
/** Settings a form leaves out while unchanged and the server keeps as stored when missing: always compared even when
 *  absent from both `opened` and `now`, and left out on “Use theirs” so the server keeps its stored value. */
const OMITTED_UNCHANGED:Record<string,readonly string[]>={
  people:['work_phone','work_extension','pager'],
  recurring_series:['definition.time_overrides'],
  assignment_types:['definition.mandatory_compensation'],
};
/** The stored switch, not today's state of a dated record. */
const stored=(kind:string,r:Row):Values=>({...OMITTED_STORED[kind]?.(),...flat({...r,active:r.configured_active??r.active})});

const DATES=['starts_on','ends_on','active','inactive_from'];
/** Fields that only mean something together, by kind: half of each version could be a record nobody meant. In every kind
 *  the dates and the switch are one group, and so are the definition's fields that no group here names. */
const TOGETHER:Record<string,string[][]>={
  people:[['work_phone','work_extension'],['rota_name','rota_aliases'],['directory_section','directory_order']],
  rotations:[['person_id','cohort_id','rotation_type_id','service_id','include_service_ids','exclude_service_ids','department_available',...DATES]],
  mentorships:[['person_id','mentor_id','programme_id','assignment_type_ids','service_ids','strength',...DATES]],
  programme_memberships:[['person_id','programme_id','external','home_programme','training_years',...DATES]],
  programme_calendar_entries:[['programme_id','kind',...DATES]],
  cohorts:[['programme_id',...DATES]],
  rotation_templates:[['programme_id','blocks']],
  recurring_series:[['assignment_type_id','location_id','definition',...DATES]],
  assignment_types:[['definition.workload_credit_per_hour','definition.training_credit_per_hour','definition.session_units']],
  event_types:[['default_start_time','default_length_minutes'],
    ['attendance','rsvp','blocks_duties','calendar','notify_inbox','also_email','default_audience','default_tag_ids']],
  contact_types:[['kind','one_tap','action_off','dial','format','visibility','person_may_change','edited_by']],
  department_content:[['name','description','url'],['audience','importance','also_email','email_sender','email_sender_identity_id']],
  locations:[['location_type_id','parent_id']],
  resource_pools:[['capacity','location_id','calendar_id']],
};
/** Of a definition, what stands on its own. */
const ALONE=new Set(['definition.colour','definition.fields','definition.allowed_location_type_ids']);
/** The question a field belongs to: every field of it is answered by one choice. */
const keyOf=(kind:string,path:string):string=>{
  const part=path.startsWith('definition.')?'definition':path,i=(TOGETHER[kind]||[]).findIndex(g=>g.includes(path)||g.includes(part));
  return i>=0?'group '+i:DATES.includes(path)?'dates':part==='definition'&&!ALONE.has(path)?part:path;};

/** Settings a form sends (or leaves to the server) without having a control for them, by kind. Nobody can answer for what
 *  the form does not show: they are no part of the comparison, and whichever side is chosen, the latest stored value is
 *  sent. tests/test_client_carried_fields.py opens every form and finds them. */
export const CARRIED:Record<string,string[]>={
  rotations:['mentor_id'],
  contact_types:['icon'],
  department_content:['kind'],
  date_sets:['entries.overrides'],
  assignment_types:['definition.lead.most_turns','definition.lead.most_turns_per','definition.supervision.programme_required'],
  recurring_series:['definition.close_when_all_usual_unavailable'],
};
/** What a form always sends the same, whatever is stored: nothing to compare or to carry. */
export const CONSTANT=['definition.schema_version','definition.session_unit_basis'];
/** A copy of `v` with the setting at `path` as `from` has it. A part only one of them has (a team lead) stays as it is.
 *  In a list each item takes its own, while it still repeats in the same way: a date set's exceptions are counted in the
 *  years of that calendar. Without `from` the setting is left out. */
const carry=(v:unknown,[key,...rest]:string[],from?:unknown):unknown=>{
  if(Array.isArray(v))return v.map(x=>carry(x,[key,...rest],from===undefined?from:Array.isArray(from)&&from.find(y=>y.id&&y.id===x.id&&y.repeat===x.repeat)||null));
  if(!plain(v)||from!==undefined&&!plain(from))return v;
  if(rest.length)return v[key]?{...v,[key]:carry(v[key],rest,from&&(from[key]??null))}:v;
  const {[key]:_,...others}=v;return from?.[key]===undefined?others:{...others,[key]:from[key]};
};
const carried=<T extends Values>(kind:string,v:T,from?:Values):T=>(CARRIED[kind]||[]).reduce((x,path)=>carry(x,path.split('.'),from) as T,v);

/** What the record holds now that it did not when the form opened. `was` and `latest` are the record then and now,
 *  `opened` and `now` what the form would send then and now. `meant`: fields it opened with already changed. */
export function differences(kind:string,was:Row,latest:Row,opened:Values,now:Values,meant:readonly string[]=[],previouslyChanged?:ReadonlySet<string>):Difference[]{
  const w=stored(kind,carried(kind,was)),l=stored(kind,carried(kind,latest)),o=flat(carried(kind,opened)),n=flat(carried(kind,now));
  const paths=[...new Set([...Object.keys(o),...Object.keys(n),...(OMITTED_UNCHANGED[kind]||[])])].filter(p=>!CONSTANT.includes(p));
  const typed=new Set(paths.filter(p=>meant.includes(p)||exact(o[p])!==exact(n[p]))),touched=new Set([...typed].map(p=>keyOf(kind,p)));
  const all=paths.flatMap(path=>{
    if(!(path in w)&&!(path in l))return [];  // asked only when sending (send to the inbox again)
    const before=path in w?w[path]:o[path],theirs=l[path],mine=n[path]===undefined?before:n[path],key=keyOf(kind,path);
    return same(path,mine,theirs)?[]:[{path,mine,theirs,key,asks:touched.has(key),changed:previouslyChanged?.has(path)||!same(path,before,theirs)}];});
  // Where the other person changed one field of a group, one's own other fields of it are part of the same question.
  const news=new Set(all.filter(d=>d.changed).map(d=>d.key));
  return all.filter(d=>d.changed||typed.has(d.path)&&news.has(d.key)).map(({changed:_,...d})=>d);
}

/** What to send: this person's values with the chosen side of each difference. What the form does not
 *  show goes along as stored now; in a part the other person took away and this one keeps, as it was. */
export function merged(kind:string,was:Row,latest:Row,opened:Values,now:Values,found:readonly Difference[],side:(d:Difference)=>Side):Values{
  const o=flat(opened),n=flat(now);
  for(const d of found){
    if(side(d)==='mine')n[d.path]??=d.mine;
    // Left out by the form while unchanged: left out, the server keeps what is stored.
    else if(OMITTED_UNCHANGED[kind]?.includes(d.path)&&o[d.path]===undefined)delete n[d.path];
    else n[d.path]=d.theirs;
  }
  const out:Values={},definition:Values={};
  for(const [k,v] of Object.entries(n))if(k.startsWith('definition.'))definition[k.slice(11)]=v;else out[k]=v;
  if(plain(now.definition))out.definition=definition;
  return carried(kind,carried(kind,out,was),latest);
}

export interface TwoEditors{
  /** What the form would send, with the other person's changes in it. */value:()=>Values;
  /** The version it is based on. */revision:()=>number|undefined;
  /** The record as it was last read. */record:()=>Row|undefined;
  /** Takes a refusal: true when it was a newer version, which is now shown. */refused:(e:unknown)=>Promise<boolean>;
  /** Throws while something that both changed has no answer, or while the changes were not in view yet. */settled:()=>void}
/** A field's name and its two values in words: bulkWords (bulk_change.ts), handed in so that this file stays free of the forms. */
export interface Words{label:(kind:string,key:string)=>string;both:(kind:string,key:string,mine:unknown,theirs:unknown)=>[mine:string,theirs:string]}
/** One question: a line for each field it decides, both sides written out. */
export interface Pair{lines:{label:string;mine:string;theirs:string}[];/** Chosen already. */side?:Side;pick:(side:Side)=>void}
let sets=0;
/** The comparison's own stylesheet, beside this module in the versioned bundle: read once when first needed. */
export function twoEditorsStyle(){
  if(!document.head)return;
  const href=new URL('./two_editors.css',import.meta.url).href;
  if(![...document.querySelectorAll<HTMLLinkElement>('link[rel=stylesheet]')].some(l=>l.href===href))document.head.append(el('link',{rel:'stylesheet',href}));
}
/** What differs, one's own values beside the other person's; each row holds one answer. */
export function sideBySide(pairs:readonly Pair[]):HTMLElement{
  twoEditorsStyle();
  const set=++sets;
  return el('table',{class:'two-editors-table'},el('thead',{},el('tr',{},...['Field','Use mine','Use theirs'].map(t=>el('th',{scope:'col'},t)))),
    el('tbody',{},...pairs.map(({lines,side:chosen,pick},i)=>{const label=lines.map(l=>l.label).join(', ');
      const cell=(side:Side,title:string)=>{
        // Alone, a field's name is the row's; of several, each value says which it is.
        const said=lines.map(l=>lines.length>1?`${l.label}: ${l[side]}`:l[side]);
        const input=el('input',{type:'radio',name:`two-editors-${set}-${i}`,value:side,checked:chosen===side,'aria-label':shownName(said,`${label}, ${title}`)});
        input.addEventListener('change',()=>pick(side));
        return el('td',{'data-side':title},el('label',{},input,el('span',{},...lines.map(l=>el('span',{class:'two-editors-line'},
          lines.length>1?el('span',{class:'muted'},l.label+': '):null,el('bdi',{},l[side]))))));};
      return el('tr',{},el('th',{scope:'row'},label),cell('mine','Use mine'),cell('theirs','Use theirs'));})));
}
/** The first choice of the first row without an answer. */
const unanswered=(root:ParentNode)=>[...(root.querySelector('tbody')?.querySelectorAll('tr')||[])].find(r=>![...r.querySelectorAll('input')].some(i=>i.checked))?.querySelector('input');
/** Throws while a row has no answer, and puts the focus there. */
export function answered(root:ParentNode){
  const first=unanswered(root);
  if(!first)return;
  first.focus();throw new Error('Choose “Use mine” or “Use theirs” for each field.');
}
/** `read`: what the form would send now. Call it once the form holds every field: that is what it opened with. */
export function twoEditors(form:HTMLFormElement,kind:string,row:Row|undefined,read:()=>Values,say:Words,o:{department?:boolean;meant?:string[]}={}):TwoEditors{
  if(row)twoEditorsStyle();
  // A stored record the form cannot read back: every field then counts as this person's.
  let opened:Values={};if(row)try{opened=read();}catch{/* said on Save */}
  const slot=el('div',{class:'span-2 two-editors',role:'group','aria-label':'Changed by someone else'});
  slot.hidden=true;form.append(slot);
  let latest=row,drawn='',pressed=false,unseen=false;
  form.addEventListener('submit',()=>{pressed=true;});form.addEventListener('input',()=>{pressed=false;});
  /** Into view, with the focus on the first open question. */
  const show=()=>{unseen=false;slot.scrollIntoView({block:'nearest'});unanswered(slot)?.focus();};
  const answers=new Map<string,{side:Side;to:string}>();
  type Question={key:string;fields:Difference[]};
  // A later save can restore the opening value. It still supersedes the version we last compared.
  const previouslyChanged=new Set<string>();
  const found=()=>row&&latest&&latest!==row?differences(kind,row,latest,opened,read(),o.meant,previouslyChanged):[];
  const questions=(list:Difference[]):Question[]=>[...new Set(list.map(d=>d.key))].map(key=>({key,fields:list.filter(d=>d.key===key)}));
  /** What an answer was given to: the other person's values, and for “theirs” one's own too. A further change by either
   *  asks again, so that nothing typed after “Use theirs” is dropped. */
  const to=({key,fields}:Question,side:Side)=>exact([Object.entries(stored(kind,carried(kind,latest!))).filter(([p])=>keyOf(kind,p)===key),side==='theirs'?fields.map(d=>[d.path,d.mine]):0]);
  const answer=(q:Question):Side|undefined=>{const a=answers.get(q.key);return a&&a.to===to(q,a.side)?a.side:q.fields[0].asks?undefined:'theirs';};
  const line=(d:Difference)=>{const key=d.path.replace('definition.',''),[mine,theirs]=say.both(kind,key,d.mine,d.theirs);return {label:say.label(kind,key),mine,theirs};};
  const state=(list:Question[])=>exact(list.map(q=>[q,answer(q)]));
  const draw=()=>{
    let list:Question[];try{list=questions(found());}catch{return;}  // a line still being filled in
    const now=state(list);
    if(now===drawn)return;
    drawn=now;slot.hidden=latest===row;
    const open=list.some(q=>!answer(q));
    slot.replaceChildren(note(!list.length?'Someone else saved this record meanwhile. Nothing differs from yours: save again.'
      :open?'Someone else saved this record meanwhile. Choose where you both changed something, then save again.'
      :'Someone else saved this record meanwhile. Their changes are taken over: save again.','warning'),
      list.length?sideBySide(list.map(q=>({lines:q.fields.map(line),
        side:answer(q),pick:side=>answers.set(q.key,{side,to:to(q,side)})}))):'');
  };
  // Typing on changes what is asked. A choice made here only changes the words above.
  for(const type of ['input','change'])form.addEventListener(type,e=>{if(latest===row)return;
    if(slot.contains(e.target as Node)){drawn=state(questions(found()));return;}draw();});
  return {
    value:()=>{if(!latest||latest===row)return read();const list=found(),sides=new Map(questions(list).map(q=>[q.key,answer(q)]));return merged(kind,row!,latest,opened,read(),list,d=>sides.get(d.key)||'mine');},revision:()=>latest?.revision,record:()=>latest,
    async refused(e){
      if(!row||!(e instanceof ApiError&&e.code==='STALE_REVISION'))return false;
      const next=(await get<Catalogues>(`/api/catalogues?include=${kind}${o.department?'&people_scope=department':''}`,{fresh:true}))[kind]?.find(r=>r.id===row.id);
      if(!next||!form.isConnected||next.revision===row.revision)return false;  // removed: the refusal speaks for itself
      const before=stored(kind,carried(kind,latest!)),after=stored(kind,carried(kind,next));
      for(const path of new Set([...Object.keys(before),...Object.keys(after)]))
        if(!same(path,before[path],after[path])){previouslyChanged.add(path);answers.delete(keyOf(kind,path));}
      latest=next;drawn='';draw();
      form.dispatchEvent(new Event('configuration-inputs-changed'));
      // A check while typing never moves the page or the focus: the next Save shows it first.
      if(pressed)show();else unseen=true;
      announce(slot.querySelector('.notice')?.textContent||'');
      return true;
    },
    settled:()=>{if(unseen){show();throw new Error('');}answered(slot);}};
}
