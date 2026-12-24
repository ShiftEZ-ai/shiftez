/** The person card (D67/D68): the person hub's Overview. Everything this reader may see, at once and in groups: who, today
 *  with its team, next, leave, every visible contact (tap to copy, Call / Message where configured), hours against the
 *  limit in force, clinics and skills, and how many rules apply. It comes from GET /api/people/{id}/card (sections and
 *  contacts the server permits) and the contact-type rows; nothing about a type, label or visibility is decided here. */
import {bidi,el,button,icon,iconButton,note,notify,formatDate,formatDay,formatDutySpan,toLocal,field,select,formDialog,routineReason,grants,legend,labelOf,colourOf,holdsLists,overflowMore,type Child,type Legend,departmentToday} from './dom.js';
import {readFailed} from './dom.js';  // a failed read: refused (403) or an error with Retry (maintenance)
import {get,command,sessionChanged,sessionKey} from './api.js';
import {skeleton} from './loading.js';
import {teamGroups} from './planner_teams.js';
import {teamView,rankOn} from './team_view.js';
import {personPill} from './person_pill.js';
import {personLink,personName} from './person_label.js';
import {activeOn,type Context} from './forms.js';
import {contactAutocomplete,contactTypeLabel,contactVisibleTo} from './contacts.js';
import {lastIncludedDate} from './date_picker.js';
import {tagChips,whoChips} from './person_chips.js';
import {awayLines,cardFacts,dutyWords} from './person_summary.js';
import {CONTACT_KIND_ACTIONS,type PersonCard,type PersonCardDuty,type VisibleContact,type ContactTypeInput} from './generated.js';
import type {Row} from './types.js';

export type CardHooks={
  /** Opens another tab of the hub (Rules). */tab?:(key:string)=>void;
  /** Records leave for this person (the one availability form). */leave?:()=>void};
type ContactType=ContactTypeInput&{id:string;revision:number};
type Member={person_id:string;display_name?:string;rank?:string;supervisor_person_id?:string|null};

/** Each contact kind's action beside Copy comes from the contract's one mapping (CONTACT_KIND_ACTIONS); its words,
 *  icon and link scheme are keyed by that action, so a new action fails the build here. The link itself is the
 *  server's dial target, which the type's one-tap setting can switch off. */
const ACTIONS:Record<NonNullable<typeof CONTACT_KIND_ACTIONS[keyof typeof CONTACT_KIND_ACTIONS]>,{verb:string;icon:'phone'|'message';scheme:string}>=
  {call:{verb:'Call',icon:'phone',scheme:'tel:'},email:{verb:'Email',icon:'message',scheme:'mailto:'}};
const actionOf=(c:VisibleContact)=>{const a=CONTACT_KIND_ACTIONS[c.kind as keyof typeof CONTACT_KIND_ACTIONS],x=a?ACTIONS[a]:null;
  return x&&c.dial_target?.startsWith(x.scheme)?x:null;};
const num=(n:number)=>String(Math.round(n*10)/10);
const unitNum=(n:number)=>String(Math.round(n*100)/100);

export function personCard(ctx:Context,p:Row,hooks:CardHooks={}):HTMLElement{
  const box=el('div',{class:'pc'}),generation=sessionKey();let serial=0;
  const load=async()=>{
    const mine=++serial;box.replaceChildren(skeleton('lines','Loading…'));
    try{
      const own=!!ctx.me.person_id&&ctx.me.person_id===p.id,admin=grants(ctx.me.roles,'catalogue.department');
      const [card,types]=await Promise.all([get<PersonCard>(`/api/people/${encodeURIComponent(p.id)}/card`),
        admin||own?get<{contact_types:ContactType[]}>('/api/contact-types').then(r=>r.contact_types):Promise.resolve([] as ContactType[])]);
      if(mine!==serial||generation!==sessionKey()||!box.isConnected)return;
      box.replaceChildren(...draw(ctx,p,card,types,hooks));
    }catch(e){
      if(mine!==serial||generation!==sessionKey()||!box.isConnected||sessionChanged(e))return;
      box.replaceChildren(readFailed('this person’s card',e,()=>void load()));
    }
  };
  // A contact saved or undone anywhere (this card's form, Undo in a toast) draws the card again.
  const saved=(e:Event)=>{if(!box.isConnected){window.removeEventListener('rota-saved',saved);return;}
    if((e as CustomEvent).detail?.kind==='person.contact.set')void load();};
  window.addEventListener('rota-saved',saved);
  void load();return box;
}

/** One group of the card: its word on the left, its facts on the right; left out when it has none. */
const group=(title:string,...facts:Child[]):HTMLElement|null=>{const shown=facts.filter(f=>f!==null&&f!==''&&f!==false);
  return shown.length?el('section',{class:'pc-group'},el('h3',{},title),el('div',{class:'pc-body'},...shown)):null;};
/** The first few of a long list, then "+N", which opens the rest in place. */
function firstOf(items:HTMLElement[],limit:number,noun:[string,string],cls:string):HTMLElement|null{
  if(!items.length)return null;
  const box=el('div',{class:cls},...items.slice(0,limit));
  if(items.length>limit){const more=overflowMore(items.length-limit,noun,{open:()=>{const rest=items.slice(limit);more.replaceWith(...rest);rest[0].tabIndex=-1;rest[0].focus({preventScroll:true});}});box.append(more);}
  return box;
}

/** Everything this reader may see, at once and in one order: who, today, next, leave, contact, hours, can do, rules. */
function draw(ctx:Context,p:Row,card:PersonCard,types:ContactType[],hooks:CardHooks):(Node|string)[]{
  const zone=ctx.me.organisation.timezone,person=card.person as Row,name=String(person.display_name||p.display_name||''),today=departmentToday();
  const own=!!ctx.me.person_id&&ctx.me.person_id===p.id,facts=cardFacts(card,own,holdsLists(ctx.catalogues));
  const chips=whoChips(facts),tags=tagChips(facts.tags),since=activeSince(ctx,p.id,today);
  if(since)(chips||tags)?.append(el('small',{class:'pc-since'},since));
  const who=chips||tags?el('div',{class:'pc-who'},chips,tags):null;
  // The card's own key (the shared legend, as the session panel's): today's team boxes, as drawn (every mark has one).
  const key=legend('Key'),duties=card.today.map(d=>el('div',{class:'pc-duty'},el('p',{class:'pc-when'},el('span',{class:'mono'},formatDutySpan(d.start,d.end,zone,{omitSameDayDate:true})),' '+dutyWords(d)),team(ctx,p,d,key)));
  const next=card.coming_up[0],coming=card.coming_up.map(d=>line(formatDay(d.start,zone),formatDutySpan(d.start,d.end,zone,{omitSameDayDate:true}),dutyWords(d)));
  const leave=awayLines(card,zone).map(a=>line('',a.dates,a.label)),contacts=contactRows(ctx,p,name,card.contacts,types);
  const link=(words:string,run:()=>void)=>button(words,run,'',{class:'link-button'});
  const schedule=card.actions.includes('schedule.open')?link('Open in Schedule',()=>ctx.navigate(`schedule/week/${next?toLocal(next.start,zone).slice(0,10):today}?person=${encodeURIComponent(p.id)}`)):null;
  const addLeave=card.actions.includes('availability.record')&&hooks.leave?link('Add leave',hooks.leave):null;
  return [who,group('Today',...duties),group('Next',...coming,schedule),group('Leave',firstOf(leave,3,['absence','absences'],'pc-body'),addLeave),
    group('Contact',contacts.list,contacts.add),group('Hours',...hoursFacts(card,zone)),group('Can do',...canDo(ctx,card,today)),
    card.rules?group('Rules',rulesCount(card.rules.length,hooks.tab)):null,key.root].filter((x):x is HTMLElement=>!!x);
}
/** How many rules apply; it opens the hub's Rules tab where there is one. */
function rulesCount(n:number,tab?:(key:string)=>void):HTMLElement{
  const words=[el('b',{},String(n)),' ',el('span',{},n===1?'applies':'apply')];
  if(!n||!tab)return el('div',{class:'pc-num'},...words);
  const b=el('button',{type:'button',class:'pc-num pc-open','aria-label':`${n} ${n===1?'applies':'apply'}: open the rules`},...words);b.addEventListener('click',()=>tab('rules'));return b;
}
/** A dated line: the day (or nothing), the time or dates in bold, what it is. */
const line=(day:string,when:string,what:string)=>el('div',{class:'pc-line'},day?el('small',{},day):null,el('b',{class:'mono'},when),what?el('span',{},what):null);
/** Since when (and until when) the current rank holds, for a reader who holds the ranks' dates. */
function activeSince(ctx:Context,id:string,today:string):string{
  const held=((ctx.catalogues.memberships||[]) as Row[]).filter(r=>r.person_id===id&&!r.withdrawn&&activeOn(r,today)),first=held.map(r=>String(r.starts_on)).sort()[0];
  const until=held.length&&held.every(r=>r.ends_on)?held.map(r=>String(r.ends_on)).sort().at(-1)!:'';
  return first?`since ${formatDate(first)}${until?` – ${formatDate(lastIncludedDate(until))}`:''}`:'';
}

export type HoursNow={hours:number;maximum:number|null;period:string;rule:string};
const PERIOD_WORDS:Record<string,string>={this_week:'this week',this_month:'this month',this_rota:'this rota'};
/** The hours to judge now: the limit in force today that is nearest to (or furthest over) its maximum, with the hours of
 *  that limit's own week or month, never another period's hours beside it. No limit today: the rota's hours (else the
 *  month's), and no maximum. */
export function hoursNow(card:PersonCard,zone:string,now=Date.now()):HoursNow|null{
  const periods=card.workload?.periods||[];
  const limit=periods.flatMap(x=>x.limits).filter(l=>l.kind==='max_hours'&&Date.parse(l.start)<=now&&now<Date.parse(l.end)).sort((a,b)=>b.actual-b.maximum-(a.actual-a.maximum))[0];
  if(limit){
    const first=toLocal(limit.start,zone).slice(0,10),end=toLocal(limit.end,zone).slice(0,10),same=periods.find(x=>x.key in PERIOD_WORDS&&x.starts_on===first&&x.ends_on===end);
    return {hours:limit.actual,maximum:limit.maximum,period:same?PERIOD_WORDS[same.key]:`${formatDate(first)} – ${formatDate(lastIncludedDate(end))}`,rule:limit.policy_name};
  }
  const period=periods.find(x=>x.key==='this_rota')||periods.find(x=>x.key==='this_month');
  return period?{hours:period.totals.hours,maximum:null,period:PERIOD_WORDS[period.key],rule:''}:null;
}
/** Hours (and session units) as a number, against their limit or target where there is one. Over the limit is said by a
 *  mark and by how much, never by colour alone. */
function hoursFacts(card:PersonCard,zone:string):HTMLElement[]{
  const h=hoursNow(card,zone),out:HTMLElement[]=[];
  if(h){
    const over=h.maximum!=null&&h.hours>h.maximum,bar=h.maximum==null?null:el('span',{class:'pr-bar'+(over?' err':''),'aria-hidden':'true'},el('span',{class:'pr-fill'}));
    if(bar)(bar.firstChild as HTMLElement).style.setProperty('width',Math.min(100,h.maximum?h.hours/h.maximum*100:100)+'%');
    out.push(el('div',{class:'pc-num'+(over?' over':''),'data-tip':h.rule||undefined},el('b',{},num(h.hours)),el('span',{},h.maximum==null?'h':`/ ${num(h.maximum)} h`),
      over?el('span',{class:'pc-over'},icon('alert'),el('span',{class:'sr-only'},'Over the limit by '),`+${num(h.hours-h.maximum!)}`):null,bar,el('small',{},h.period)));
  }
  const period=card.workload?.periods.find(x=>x.key==='this_rota')||card.workload?.periods.find(x=>x.key==='this_month');
  if(period&&typeof period.totals.session_units==='number'&&period.totals.session_units){
    const target=((period.quotas||[]) as Row[]).find(q=>q.metric==='session_units'&&!((q.assignment_type_ids as unknown[]|undefined)?.length));
    out.push(el('div',{class:'pc-num small'},el('b',{},unitNum(period.totals.session_units)),el('span',{},`${target?.amount!=null?`/ ${unitNum(Number(target.amount))} `:''}session units`),el('small',{},PERIOD_WORDS[period.key])));
  }
  return out;
}
/** Clinics in their colour, then skills (with the clinic a skill is limited to). */
function canDo(ctx:Context,card:PersonCard,today:string):(HTMLElement|null)[]{
  if(!card.can_work)return [];
  const row=(kind:string,id:unknown)=>((ctx.catalogues[kind]||[]) as Row[]).find(r=>r.id===id),now=(list:unknown)=>((list||[]) as Row[]).filter(r=>!r.revoked&&!r.withdrawn&&activeOn(r,today));
  const clinics=[...new Set(now(card.can_work.eligibilities).map(r=>r.service_id))].map(id=>row('services',id)).filter((r):r is Row=>!!r);
  const skills=[...new Set(now(card.can_work.skills).map(r=>{const name=String(row('capabilities',r.capability_id)?.name||''),at=r.service_id?String(row('services',r.service_id)?.name||''):'';
    return name&&at?`${name} · ${at}`:name;}).filter(Boolean))];
  return [firstOf(clinics.map(r=>el('span',{class:`role-chip duty-${colourOf(r)}`,'data-lg-self':''},el('span',{class:'chip-text'},bidi(labelOf(r))))),12,['clinic','clinics'],'who-chips'),
    firstOf(skills.map(x=>el('span',{class:'tag-chip duty-slate','data-lg-self':''},el('span',{class:'chip-text'},bidi(x)))),12,['skill','skills'],'who-chips')];
}

/** The person's own supervision team on a duty, drawn by the one team box (team_view.ts); others' names open their card. */
function team(ctx:Context,p:Row,d:PersonCardDuty,key:Legend):HTMLElement|null{
  const people=d.team as unknown as Member[];
  const group=teamGroups(people).find(g=>g.some(e=>e.p.person_id===p.id));
  if(!group||group.length<2)return null;
  // The card's heading keeps the full name (D75); its team shows the label, full names in the tips and the group's name.
  const fullName=(id:string)=>id===ctx.me.person_id?'You':String(people.find(x=>x.person_id===id)?.display_name||'Named supervisor');
  const nameOf=(id:string)=>{const known=people.find(x=>x.person_id===id)?.display_name;return id!==ctx.me.person_id&&known?personName(id,known):fullName(id);};
  // The rank's own short code where this reader holds the rank list (as the Schedule's boxes show it), else its name.
  const day=toLocal(d.start,ctx.me.organisation.timezone).slice(0,10);
  return teamView(group,{density:'card',nameOf,fullName,rankOf:id=>rankOn(ctx.catalogues,id,day)||String(people.find(x=>x.person_id===id)?.rank||''),
    member:e=>{const id=e.p.person_id;return id===p.id||id===ctx.me.person_id||!people.some(x=>x.person_id===id&&x.display_name)
      ?personPill({label:nameOf(id),full:fullName(id),key}):personPill({base:personLink(id,nameOf(id),ctx.navigate,fullName(id)),label:nameOf(id),key});},words:true,key});
}

/** Every contact this reader may see, always shown (owner): its type's label, then the value in full. Tapping the value
 *  copies it; Message and Call sit on the row only where the type's configuration gives a dial target; Edit where the
 *  server says this reader may change it; Add for an empty type they may fill. Order and labels are the server's. */
function contactRows(ctx:Context,p:Row,name:string,contacts:VisibleContact[],types:ContactType[]):{list:HTMLElement|null;add:HTMLElement|null}{
  const shown=contacts.filter(c=>c.value),today=departmentToday();
  const own=!!ctx.me.person_id&&ctx.me.person_id===p.id,admin=grants(ctx.me.roles,'catalogue.department');
  const empty=types.filter(t=>activeOn(t as unknown as Row,today)&&(admin||own&&t.edited_by==='person_and_admins')&&contactVisibleTo(t.visibility,ctx.me,p.id)
    &&!shown.some(c=>c.contact_type_id===t.id));
  if(!shown.length&&!empty.length)return {list:null,add:null};
  const copy=async(c:VisibleContact)=>{try{await navigator.clipboard.writeText(c.value);notify('Copied.');}catch{notify(`Copying is blocked here. ${c.name} ${c.value}`,'info');}};
  // Like a native contact card: label over the value (tap it to copy), then Copy and the kind's action on the right.
  const row=(c:VisibleContact)=>{const t=types.find(x=>x.id===c.contact_type_id),act=actionOf(c),label=contactTypeLabel(c);
    const value=el('button',{type:'button',class:'pc-value','aria-label':`Copy ${label} ${c.value}`,'data-tip':'Copy'},el('small',{},label),el('span',{class:'mono'},c.value));
    value.addEventListener('click',()=>void copy(c));
    return el('li',{class:'pc-contact'},value,el('span',{class:'pc-contact-actions'},
      c.can_edit&&t?iconButton('Edit '+label,'edit',()=>contactForm(p,[t],own,c),{class:'pc-act pc-quiet'}):'',
      iconButton('Copy '+label,'copy',()=>void copy(c),{class:'pc-act'}),
      act?el('a',{class:'icon-button pc-act pc-dial',href:c.dial_target!,'aria-label':`${act.verb} ${name}, ${label} ${c.value}`,'data-tip':`${act.verb} ${label}`},icon(act.icon)):''));};
  return {list:shown.length?el('ul',{class:'pc-contacts','aria-label':'Contact'},...shown.map(row)):null,
    add:empty.length?button('Add contact',()=>contactForm(p,empty,own),'',{class:'link-button'}):null};
}

/** One contact value through person.contact.set (revision-checked; the reply's Undo is played as returned). */
function contactForm(p:Row,choices:ContactType[],own:boolean,current?:VisibleContact){
  const first=choices[0];
  formDialog(`${current?'Edit':'Add'} ${current?current.name:'contact'}`,'',form=>{
    const kind=choices.length>1?select('Type',choices.map(t=>({value:t.id,label:t.name})),first.id):null;
    const value=field(current?.name||(choices.length>1?'Value':first.name),'text',current?.value||'',{maxlength:254,autocomplete:'off'});
    const reason=field('Reason','text','',{maxlength:500,placeholder:'Optional note'});
    // The chosen type's own format: its input kind, autofill purpose (own record only), required, length and pattern.
    const fit=()=>{const t=chosen(),i=value.input;
      i.type=t.kind==='email'?'email':t.kind==='phone'?'tel':'text';i.inputMode=t.kind==='pager'||t.kind==='extension'?'numeric':'';
      i.autocomplete=contactAutocomplete(t.kind,own);
      i.required=!!t.required;i.maxLength=Math.min(254,t.format?.max_length||254);
      if(t.format?.pattern)i.pattern=t.format.pattern.replace(/^\^/,'').replace(/\$$/,'');else i.removeAttribute('pattern');
      if(kind)value.wrap.querySelector('label')!.textContent=t.name;};
    const chosen=()=>choices.find(t=>t.id===kind?.input.value)||first;
    kind?.input.addEventListener('change',fit);fit();
    form.append(...(kind?[kind.wrap]:[]),value.wrap,reason.wrap);
    return async()=>{const t=chosen(),c=current?.contact_type_id===t.id?current:undefined;
      const result=await command<{message?:string}>('person.contact.set',{person_id:p.id,contact_type_id:t.id,value:value.input.value.trim(),
        reason:routineReason(reason.input.value)},c?.id||undefined,c?.revision??undefined);
      notify(result.message||'Contact saved.');};
  },current?'Save':'Add');
}
