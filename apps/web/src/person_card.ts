/** The person card (D67/D68): the person hub's Overview. Everything this reader may see, at once and in groups: who, today
 *  with its team, next, leave, every visible contact (tap to copy, Call / Message where configured), hours against the
 *  limit in force, clinics and skills, and how many rules apply. It comes from GET /api/people/{id}/card (sections and
 *  contacts the server permits) and the contact-type rows; nothing about a type, label or visibility is decided here. */
import {bidi,el,keepFocus,focusQuietly,button,formButton,opensForm,icon,iconButton,note,notify,formatDate,formatDay,formatDutySpan,toLocal,field,select,formDialog,routineReason,grants,labelOf,colourOf,holdsLists,overflowMore,type Child,departmentToday} from './dom.js';
import {readFailed} from './dom.js';  // a failed read: refused (403) or an error with Retry (maintenance)
import {get,command,sessionChanged,sessionKey,ApiError} from './api.js';
import {skeleton} from './loading.js';
import {teamGroups} from './planner_teams.js';
import {teamView,rankOn} from './team_view.js';
import {personPill} from './person_pill.js';
import {personLink,personName} from './person_label.js';
import {type Context} from './forms.js';
import {activeOn} from './form_facts.js';
import {appliesWords} from './rule_numbers.js';
import {contactAutocomplete,contactTypeLabel,contactVisibleTo} from './contacts.js';
import {lastIncludedDate} from './date_picker.js';
import {tagChips,whoChips} from './person_chips.js';
import {hoursNow,unitQuota,PERIOD_WORDS} from './person_hours.js';
import {awayLines,cardFacts,cardCurrent,cardRead,dutyWords} from './person_summary.js';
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

/** The cards on the page. An open card outlives the redraws around it (side_panel.ts keepDock), so it follows its own
 *  answer: once that is forgotten (a live change, a save) or the department's day turns, it reads again in place; a burst
 *  is one read. When the session changes it is emptied at once, and reads again only for the same account in the same
 *  department (a sign-in over the page); anybody else's page starts afresh without it. */
export type PersonReadWatcher={check:()=>void;clear:()=>void};
const mounted=new Set<PersonReadWatcher>(),TOGETHER=300;
let due=0,clock=0,day='';
const checkSoon=()=>{if(!due&&mounted.size)due=window.setTimeout(()=>{due=0;for(const m of [...mounted])m.check();
  if(!mounted.size){window.clearInterval(clock);clock=0;}},TOGETHER);};
if(typeof window!=='undefined')for(const change of ['reads-forgotten','rota-saved'])window.addEventListener(change,checkSoon);
if(typeof window!=='undefined')window.addEventListener('rota-session-changed',()=>{for(const m of mounted)m.clear();checkSoon();});
function mount(m:PersonReadWatcher){
  mounted.add(m);day||=departmentToday();
  clock||=window.setInterval(()=>{const now=departmentToday();if(now!==day){day=now;checkSoon();}},15_000);
}
/** Register a person-page reader with the same live-change batching as the open person card. */
export function watchPersonRead(m:PersonReadWatcher){
  mount(m);return ()=>{mounted.delete(m);if(!mounted.size&&clock){window.clearInterval(clock);clock=0;}};
}

export function personCard(ctx:Context,p:Row,hooks:CardHooks={}):HTMLElement{
  const box=el('div',{class:'pc'}),opened=new Set<string>(),who=()=>`${ctx.me?.identity_id}|${ctx.me?.department?.id}`,owner=who();
  let shown:PersonCard|null=null,drawn='',reading=false,again=false;  // `again`: something changed while it was read
  const load=async()=>{
    if(reading)return;reading=true;again=false;const generation=sessionKey(),over=()=>generation!==sessionKey();
    if(!shown)box.replaceChildren(skeleton('lines','Loading…'));  // later the old card stands until the new one is there
    try{
      const own=!!ctx.me.person_id&&ctx.me.person_id===p.id,admin=grants(ctx.me.roles,'catalogue.department');
      const [card,types]=await Promise.all([cardRead(p.id,!!shown),
        admin||own?get<{contact_types:ContactType[]}>('/api/contact-types').then(r=>r.contact_types):Promise.resolve([] as ContactType[])]);
      if(over()||!box.isConnected)return;
      shown=card;const next=draw(ctx,p,card,types,hooks,opened),words=next.map(n=>typeof n==='string'?n:(n as HTMLElement).outerHTML).join('');
      if(words!==drawn)swapCard(box,next);
      drawn=words;
    }catch(e){
      if(over()||!box.isConnected||sessionChanged(e))return;
      const failed=readFailed('this person’s card',e,()=>void load());
      // Access lost, or the person gone: nothing of the old card stays. A read that only failed leaves it, and says so.
      if(!shown||e instanceof ApiError&&(e.status===403||e.status===404)){shown=null;box.replaceChildren(failed);}
      else if(!box.querySelector(':scope>.pc-failed'))box.prepend(el('div',{class:'pc-failed'},failed));
      drawn='';
    }finally{reading=false;if(again||over()||shown&&!cardCurrent(p.id,shown)&&!box.querySelector(':scope>.pc-failed'))checkSoon();}  // changed while it was read
  };
  const m:PersonReadWatcher={check:()=>{if(!box.isConnected||who()!==owner){mounted.delete(m);return;}
    if(document.querySelector('dialog.login-resume')){checkSoon();return;}  // whoever signs in over the page is not known yet
    if(reading){again=true;return;}
    if(!shown||!cardCurrent(p.id,shown))void load();},
    clear:()=>{shown=null;drawn='';box.replaceChildren();}};
  watchPersonRead(m);void load();return box;
}
/** Swaps part of an open panel: the control in use keeps the focus; when it is gone with the change, the focus goes to the
 *  panel's open tab (without tabs: its first control), never to the page behind. */
export function swapInPanel(part:HTMLElement,swap:()=>void){
  const had=part.contains(document.activeElement);keepFocus(part,swap);
  if(!had||document.activeElement&&document.activeElement!==document.body)return;
  const panel=part.closest<HTMLElement>('.dock-panel,.side-panel')||part,next=panel.querySelector<HTMLElement>('[role=tab][aria-selected=true]')||part.querySelector<HTMLElement>('a[href],button');
  if(next)focusQuietly(next);
}
/** The new card in the old one's place: keyboard focus and the panel's scroll place stay. */
export function swapCard(box:HTMLElement,next:(Node|string)[]){
  const scroller=box.closest<HTMLElement>('.dock-body'),at=scroller?.scrollTop;
  swapInPanel(box,()=>box.replaceChildren(...next));
  if(scroller&&at)scroller.scrollTop=at;
}

/** One group of the card: its word on the left, its facts on the right; left out when it has none. */
const group=(title:string,...facts:Child[]):HTMLElement|null=>{const shown=facts.filter(f=>f!==null&&f!==''&&f!==false);
  return shown.length?el('section',{class:'pc-group'},el('h3',{},title),el('div',{class:'pc-body'},...shown)):null;};
/** The first few of a long list, then "+N", which opens the rest in place; `opened` remembers it when the card is drawn again. */
function firstOf(items:HTMLElement[],limit:number,noun:[string,string],cls:string,opened:Set<string>):HTMLElement|null{
  if(!items.length)return null;
  const box=el('div',{class:cls},...items.slice(0,limit));
  if(opened.has(noun[1]))box.append(...items.slice(limit));
  else if(items.length>limit){const more=overflowMore(items.length-limit,noun,{open:()=>{opened.add(noun[1]);const rest=items.slice(limit);more.replaceWith(...rest);rest[0].tabIndex=-1;rest[0].focus({preventScroll:true});}});box.append(more);}
  return box;
}

/** Everything this reader may see, at once and in one order: who, today, next, leave, contact, hours, can do, rules. */
function draw(ctx:Context,p:Row,card:PersonCard,types:ContactType[],hooks:CardHooks,opened=new Set<string>()):(Node|string)[]{
  const zone=ctx.me.organisation.timezone,person=card.person as Row,name=String(person.display_name||p.display_name||''),today=departmentToday();
  const own=!!ctx.me.person_id&&ctx.me.person_id===p.id,facts=cardFacts(card,own,holdsLists(ctx.catalogues));
  const chips=whoChips(facts),tags=tagChips(facts.tags),since=activeSince(ctx,p.id,today);
  if(since)(chips||tags)?.append(el('small',{class:'pc-since'},since));
  const who=chips||tags?el('div',{class:'pc-who'},chips,tags):null;
  const duties=card.today.map(d=>{const box=team(ctx,p,d);if(box)box.dataset.lgSelf='';return el('div',{class:'pc-duty'},el('p',{class:'pc-when'},el('span',{class:'mono'},formatDutySpan(d.start,d.end,zone,{omitSameDayDate:true})),' '+dutyWords(d),box?teamHelp():null),box);});
  const next=card.coming_up[0],said=sharedWords(card.coming_up.map(dutyWords)),
    coming=card.coming_up.map((d,i)=>line(formatDay(d.start,zone),formatDutySpan(d.start,d.end,zone,{omitSameDayDate:true}),said.own[i]));
  const leave=awayLines(card,zone).map(a=>line('',a.dates,a.label)),contacts=contactRows(ctx,p,name,card.contacts,types);
  const link=(words:string,run:()=>void)=>button(words,run,'',{class:'link-button'});
  const schedule=card.actions.includes('schedule.open')?link('Open in Schedule',()=>ctx.navigate(`schedule/week/${next?toLocal(next.start,zone).slice(0,10):today}?person=${encodeURIComponent(p.id)}`)):null;
  const addLeave=card.actions.includes('availability.record')&&hooks.leave?link('Add leave',hooks.leave):null;
  return [who,group('Today',...duties),group('Next',said.shared?el('div',{class:'pc-shared'},said.shared):null,...coming),group('Leave',firstOf(leave,3,['absence','absences'],'pc-body',opened)),
    group('Contact',contacts.list,contacts.add),group('Hours',...hoursFacts(card,zone,p.id)),group('Can do',...canDo(ctx,card,today,opened)),
    card.rules?group('Rules',rulesCount(card.rules.length,card.rules_incomplete||0,hooks.tab)):null,schedule||addLeave?el('div',{class:'pc-links'},schedule,addLeave):null].filter((x):x is HTMLElement=>!!x);
}
/** How many rules apply, and how many could not be worked out (an incomplete count never reads as complete); it opens the
 *  hub's Rules tab where there is one. */
function rulesCount(n:number,left:number,tab?:(key:string)=>void):HTMLElement{
  const said=appliesWords(n,left),words=[el('b',{},String(n)),' ',el('span',{},said.slice(String(n).length+1))];
  if(!(n||left)||!tab)return el('div',{class:'pc-num'},...words);
  const b=el('button',{type:'button',class:'pc-num pc-open','aria-label':`${said}: open the rules`},...words);b.addEventListener('click',()=>tab('rules'));return b;
}
/** What several duties have in common (their type, clinic or place), said once, and what each has of its own. */
export function sharedWords(words:string[]):{shared:string;own:string[]}{
  const parts=words.map(w=>w.split(' · ')),same=words.length>1?parts[0].filter(x=>parts.every(p=>p.includes(x))):[];
  return {shared:same.join(' · '),own:parts.map(p=>p.filter(x=>!same.includes(x)).join(' · '))};
}
/** A dated line: the day (or nothing), the time or dates in bold, what it is. */
const line=(day:string,when:string,what:string)=>el('div',{class:'pc-line'},day?el('small',{},day):null,el('b',{class:'mono'},when),what?el('span',{},what):null);
/** Since when (and until when) the current rank holds, for a reader who holds the ranks' dates. */
function activeSince(ctx:Context,id:string,today:string):string{
  const held=((ctx.catalogues.memberships||[]) as Row[]).filter(r=>r.person_id===id&&!r.withdrawn&&activeOn(r,today)),first=held.map(r=>String(r.starts_on)).sort()[0];
  const until=held.length&&held.every(r=>r.ends_on)?held.map(r=>String(r.ends_on)).sort().at(-1)!:'';
  return first?`since ${formatDate(first)}${until?` – ${formatDate(lastIncludedDate(until))}`:''}`:'';
}

/** Hours (and session units) as a number, against their limit or target where there is one. Over the limit is said by a
 *  mark and by how much, never by colour alone. */
function hoursFacts(card:PersonCard,zone:string,person:string):HTMLElement[]{
  const h=hoursNow(card,zone),out:HTMLElement[]=[];
  if(h){
    const over=h.maximum!=null&&h.hours>h.maximum,bar=h.maximum==null?null:el('span',{class:'pr-bar'+(over?' err':''),'aria-hidden':'true'},el('span',{class:'pr-fill'}));
    if(bar)(bar.firstChild as HTMLElement).style.setProperty('width',Math.min(100,h.maximum?h.hours/h.maximum*100:100)+'%');
    out.push(el('div',{class:'pc-num'+(over?' over':''),'data-tip':h.rule||undefined},el('b',{},num(h.hours)),el('span',{},h.maximum==null?'h':`/ ${num(h.maximum)} h`),
      over?el('span',{class:'pc-over'},icon('alert'),el('span',{class:'sr-only'},'Over the limit by '),`+${num(h.hours-h.maximum!)}`):null,bar,el('small',{},h.period)));
  }
  const period=card.workload?.periods.find(x=>x.key==='this_rota')||card.workload?.periods.find(x=>x.key==='this_month');
  if(period&&typeof period.totals.session_units==='number'&&period.totals.session_units){
    const target=unitQuota(period,person)?.amount;
    const units=unitNum(period.totals.session_units);
    out.push(el('div',{class:'pc-num small'},el('b',{},units),el('span',{},`${target!=null?`/ ${unitNum(target)} `:''}${units==='1'&&target==null?'session':'sessions'}`),el('small',{},PERIOD_WORDS[period.key])));
  }
  return out;
}
/** Clinics in their colour, then skills (with the clinic a skill is limited to). */
function canDo(ctx:Context,card:PersonCard,today:string,opened:Set<string>):(HTMLElement|null)[]{
  if(!card.can_work)return [];
  const row=(kind:string,id:unknown)=>((ctx.catalogues[kind]||[]) as Row[]).find(r=>r.id===id),now=(list:unknown)=>((list||[]) as Row[]).filter(r=>!r.revoked&&!r.withdrawn&&activeOn(r,today));
  const clinics=[...new Set(now(card.can_work.eligibilities).map(r=>r.service_id))].map(id=>row('services',id)).filter((r):r is Row=>!!r);
  const skills=[...new Set(now(card.can_work.skills).map(r=>{const name=String(row('capabilities',r.capability_id)?.name||''),at=r.service_id?String(row('services',r.service_id)?.name||''):'';
    return name&&at?`${name} · ${at}`:name;}).filter(Boolean))];
  return [firstOf(clinics.map(r=>el('span',{class:`role-chip duty-${colourOf(r)}`,'data-lg-self':''},el('span',{class:'chip-text'},bidi(labelOf(r))))),12,['clinic','clinics'],'who-chips',opened),
    firstOf(skills.map(x=>el('span',{class:'tag-chip duty-slate','data-lg-self':''},el('span',{class:'chip-text'},bidi(x)))),12,['skill','skills'],'who-chips',opened)];
}

/** What the team box means, behind a "?" on its duty: the card shows facts, never a key of its own. */
const teamHelp=()=>el('button',{type:'button',class:'icon-button bare pc-help','aria-label':'About the team','data-help':'','data-tip':'The supervisor first, then their trainees.'},icon('help'));
/** The person's own supervision team on a duty, drawn by the one team box (team_view.ts); others' names open their card. */
function team(ctx:Context,p:Row,d:PersonCardDuty):HTMLElement|null{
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
      ?personPill({label:nameOf(id),full:fullName(id)}):personPill({base:personLink(id,nameOf(id),ctx.navigate,fullName(id)),label:nameOf(id)});},words:true});
}

/** An address too long for its line goes on before its "@" or a dot, never in the middle of a word. */
const breakable=(value:string):(string|HTMLElement)[]=>value.includes('@')?value.split(/(?=[@.])/).flatMap((part,i)=>i?[el('wbr'),part]:[part]):[value];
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
  // Like a native contact card: label over the value (tap it to copy), then the kind's action on the right.
  const row=(c:VisibleContact)=>{const t=types.find(x=>x.id===c.contact_type_id),act=actionOf(c),label=contactTypeLabel(c);
    const value=el('button',{type:'button',class:'pc-value','aria-label':`Copy ${label} ${c.value}`,'data-tip':'Copy'},el('small',{},label),el('span',{class:'mono'},...breakable(c.value)));
    value.addEventListener('click',()=>void copy(c));
    return el('li',{class:'pc-contact'},value,el('span',{class:'pc-contact-actions'},
      c.can_edit&&t?opensForm(iconButton('Edit '+label,'edit',()=>contactForm(p,[t],own,c),{class:'pc-act pc-quiet'})):'',
      act?el('a',{class:'icon-button pc-act pc-dial',href:c.dial_target!,'aria-label':`${act.verb} ${name}, ${label} ${c.value}`,'data-tip':`${act.verb} ${label}`},icon(act.icon)):''));};
  return {list:shown.length?el('ul',{class:'pc-contacts','aria-label':'Contact'},...shown.map(row)):null,
    add:empty.length?formButton('Add contact',()=>contactForm(p,empty,own),'',{class:'link-button'}):null};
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
