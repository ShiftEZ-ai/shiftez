import {button,disabledWhy,el,formatDate,formatTime,labelOf,namesWords,segmented} from './dom.js';
import {canonicalJson,keep} from './duty_now.js';
import {fullNameOf} from './person_label.js';
import {PARTICIPATION} from './terms.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';

/** A session somebody else changed while it was being edited: what was typed beside what the rota has now, one line for each
 *  thing they changed. Nothing they did is taken back unseen, and nothing typed is dropped unseen. */
export type Side='yours'|'now';
export type Difference={key:string;label:string;yours:string;now:string;
  /** Both changed it: the person has to choose. Otherwise only the rota did, and its value stands until they say otherwise. */both:boolean};

const same=(a:unknown,b:unknown)=>canonicalJson(a)===canonicalJson(b);
/** A participant without the times of the whole session, which follow the session itself. */
const place=(p:Row|undefined,s:Row)=>{
  if(!p)return null;
  const {start,end,segments,person_id:_,...rest}=keep(p);
  const whole=start===s.start&&end===s.end&&!segments.length;
  return whole?rest:{...rest,start,end,segments};
};
/** The person as they stand on this version. Without times of their own they take the session's, whichever those will be. */
const seat=(p:Row,s:Row):Row=>(place(p,s) as unknown as Row).start?p:{...p,start:null,end:null,segments:[]};
const on=(s:Row,id:string)=>((s.participants||[]) as Row[]).find(p=>p.person_id===id);

function values(ctx:Context){
  const zone=ctx.me.organisation.timezone,named=(list:string,id:unknown)=>labelOf((ctx.catalogues[list as keyof typeof ctx.catalogues] as Row[]|undefined)?.find(x=>x.id===id))||'Not available';
  // The day only where the two differ in it.
  const when=(v:unknown,days:unknown[])=>!v?'Not set':[new Set(days.filter(Boolean).map(d=>formatDate(String(d),zone))).size>1?formatDate(String(v),zone):'',formatTime(String(v),zone)].filter(Boolean).join(', ');
  const person=(id:unknown)=>fullNameOf((ctx.catalogues.people as Row[]).find(p=>p.id===id))||'Someone';
  const fields=(typeId:unknown)=>((ctx.catalogues.assignment_types as Row[]|undefined)?.find(t=>t.id===typeId)?.definition?.fields||[]) as {key:string;label:string}[];
  const plain=(v:unknown)=>v===undefined||v===null||v===''?'Not set':v===true?'Yes':v===false?'No':Array.isArray(v)?v.join(', ')||'Not set':String(v);
  const role=(s:Row,id:string)=>{
    const p=on(s,id);if(!p)return 'Not on it';
    const own=place(p,s) as unknown as Row;
    return [PARTICIPATION[String(p.participation||'staff')]||String(p.participation),p.team_lead?'Team lead':'',p.supervisor_person_id?`Supervised by ${person(p.supervisor_person_id)}`:'',
      p.overtime?'Overtime':'',p.fixed?'Keep assigned':'',own.start?((p.segments?.length?p.segments:[p]) as Row[]).map(x=>`${formatTime(String(x.start),zone)}–${formatTime(String(x.end),zone)}`).join(', '):''].filter(Boolean).join(' · ');
  };
  return {when,named,person,fields,plain,role};
}

type Line={key:string;label:string;of:(s:Row)=>unknown;said:(s:Row)=>string;take:(into:Row,from:Row)=>void};
/** Every value of the session form as one line, in the order of the form. */
function lines(ctx:Context,versions:Row[]):Line[]{
  const say=values(ctx),whole=(key:string,label:string,said:(v:unknown)=>string,of=(s:Row)=>s[key]??null):Line=>({key,label,of,said:s=>said(s[key]),take:(into,from)=>{into[key]=from[key];}});
  const labels=new Map(versions.flatMap(s=>say.fields(s.assignment_type_id)).map(f=>[f.key,f.label]));
  const details=[...new Set(versions.flatMap(s=>Object.keys(s.attributes||{})))];
  const people=[...new Set(versions.flatMap(s=>((s.participants||[]) as Row[]).map(p=>String(p.person_id))))];
  return [
    whole('assignment_type_id','Duty type',v=>say.named('assignment_types',v)),
    whole('service_ids','Clinics',v=>namesWords(((v||[]) as string[]).map(id=>say.named('services',id)))||'None',s=>[...((s.service_ids||[]) as string[])].sort()),
    whole('location_id','Location',v=>say.named('locations',v)),
    ...(['start','end'] as const).map(key=>whole(key,key==='start'?'Start':'End',v=>say.when(v,versions.slice(1).map(s=>s[key])))),
    ...details.map((key):Line=>({key:'attributes.'+key,label:labels.get(key)||key,of:s=>s.attributes?.[key]??null,said:s=>say.plain(s.attributes?.[key]),
      take:(into,from)=>{const {[key]:_,...rest}=into.attributes||{};into.attributes=from.attributes?.[key]===undefined?rest:{...rest,[key]:from.attributes[key]};}})),
    ...people.map((id):Line=>({key:'person.'+id,label:say.person(id),of:s=>place(on(s,id),s),said:s=>say.role(s,id),
      take:(into,from)=>{const p=on(from,id),others=((into.participants||[]) as Row[]).filter(x=>x.person_id!==id);into.participants=p?[...others,seat(p,from)]:others;}})),
  ];
}

/** `was`: the session the form opened on; `mine`: with what was typed; `now`: as the rota has it. */
export function compareSessions(ctx:Context,was:Row,mine:Row,now:Row){
  const all=lines(ctx,[was,mine,now]);
  const typed=(l:Line)=>!same(l.of(was),l.of(mine)),moved=(l:Line)=>!same(l.of(was),l.of(now)),apart=(l:Line)=>!same(l.of(mine),l.of(now));
  const open=all.filter(l=>moved(l)&&apart(l));
  return {
    differences:open.map((l):Difference=>({key:l.key,label:l.label,yours:l.said(mine),now:l.said(now),both:typed(l)})),
    /** Typed, and untouched by anybody else: kept without a question, but named. */
    kept:all.filter(l=>typed(l)&&!moved(l)).map(l=>l.label),
    /** The rota's session with what was typed, line by line as chosen. */
    merged:(chosen:ReadonlyMap<string,Side>):Row=>{
      const out:Row={...now,participants:((now.participants||[]) as Row[]).map(p=>seat(p,now))};
      for(const l of all)if(typed(l)&&!moved(l)||chosen.get(l.key)==='yours')l.take(out,mine);
      // A row the rota has keeps its own identity. The form fits everybody's times to the session's new ones.
      out.participants=((out.participants||[]) as Row[]).map(p=>{
        const saved=on(now,String(p.person_id));
        return {...p,id:saved?.id||'',revision:saved?.revision||0,start:p.start||now.start,end:p.end||now.end};
      });
      return out;
    },
  };
}

/** The question above the form. `go` gets the session to go on with. It saves nothing. */
export function choiceBox(ctx:Context,was:Row,mine:Row,now:Row,go:(session:Row)=>void):HTMLElement{
  const {differences,kept,merged}=compareSessions(ctx,was,mine,now),chosen=new Map<string,Side>();
  const next=button('Continue and check',()=>go(merged(chosen)),'primary small',{'data-tip':'Nothing is saved yet. You save it yourself afterwards.'});
  const sync=()=>{const open=differences.filter(d=>!chosen.has(d.key));disabledWhy(next,open.length?`Choose for ${namesWords(open.map(d=>d.label))}.`:'');};
  const heading=el('h3',{tabindex:'-1',id:'duty-choice-title'},'This session changed. Nothing of yours is saved yet.');
  const box=el('section',{class:'duty-choice span-2',role:'group','aria-labelledby':heading.id},heading,
    el('div',{class:'duty-choice-head','aria-hidden':'true'},el('span',{},''),el('span',{},'Yours'),el('span',{},'Now')),
    ...differences.map(d=>{
      if(!d.both)chosen.set(d.key,'now');
      const pick=segmented<Side>(d.label,[['yours',d.yours],['now',d.now]],d.both?null:'now',side=>{chosen.set(d.key,side);sync();},{cls:'duty-choice-pick'});
      // The columns' names are read with each value.
      for(const b of pick.querySelectorAll<HTMLElement>('[role=radio]'))b.setAttribute('aria-label',`${b.dataset.value==='yours'?'Yours':'Now'}: ${b.textContent}`);
      return el('div',{class:'duty-choice-row'},el('strong',{},d.label),pick);
    }),
    kept.length?el('p',{class:'hint'},`Kept as you typed: ${namesWords(kept)}.`):null,
    el('div',{class:'actions'},next));
  sync();
  return box;
}

/** What was typed and is not in the rota, as text to keep: "Location: South consulting room", one line each. */
export const typedText=(ctx:Context,was:Row,mine:Row)=>lines(ctx,[was,mine]).filter(l=>!same(l.of(was),l.of(mine))).map(l=>`${l.label}: ${l.said(mine)}`).join('\n');
