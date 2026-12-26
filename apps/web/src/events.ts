/** Department events (teaching, meetings): Configuration › Messages & alerts › Events, where they are made, moved,
 *  cancelled and followed, and Home › Events, where the people an event is for see it and answer. The list holds dates
 *  (occurrences): a repeating event is one definition with many dates, so each action says which of the two it changes. */
import {el,area,badge,button,check,empty,field,formButton,formDialog,formatDay,formatTime,helpHeading,inlineCheck,multi,note,notify,sectionHead,segmented,select,withIcon,toLocal,
  weekOrder,WEEKDAYS,CAPABILITY,type Choice} from './dom.js';
import {command,get,instant} from './api.js';
import {emailPanel,forms} from './openers.js';
import {peopleChoices} from './form_facts.js';
import type {Context} from './forms.js';
import {createLabel,emptyLineOf,helpOf,kindLabel} from './config_kinds.js';
import {dateValue,lastDayIncluded,setDateValue} from './date_picker.js';
import {dataTable,type RowAction} from './table_view.js';
import {countWords,receiptsPanel} from './receipts.js';
import {emailChoice} from './email_choice.js';
import {EVENT_OCCURRENCE_RANGE_MAX_DAYS,type EventInput,type EventOccurrenceList,type EventOccurrenceRow,type EventTypeInput,type SeriesDefinition} from './generated.js';
import type {Row} from './types.js';

type EventType=EventTypeInput&{id:string;active:boolean};
type EventData=EventInput&{type:EventType;tag_ids:string[]};
const dataOf=(o:EventOccurrenceRow)=>o.data as unknown as EventData;
/** The answer this person gave, if any. */
type Answer='going'|'not_going';
const answerOf=(o:EventOccurrenceRow)=>(o.receipt?.response??null) as Answer|null;

const day=(iso:string,zone:string)=>toLocal(iso,zone).slice(0,10),clock=(iso:string,zone:string)=>toLocal(iso,zone).slice(11,16);
const addDays=(value:string,n:number)=>{const d=new Date(value+'T12:00:00Z');d.setUTCDate(d.getUTCDate()+n);return d.toISOString().slice(0,10);};
/** Monday 0 … Sunday 6, as the server counts a series' weekdays. */
const weekdayOf=(value:string)=>(new Date(value+'T12:00:00Z').getUTCDay()+6)%7;
const read=(from:string,until:string)=>get<EventOccurrenceList>(`/api/events/occurrences?starts_on=${from}&ends_on=${until}`,{fresh:true}).then(r=>r.occurrences);

/** "Tue 5 Jan · 13:00–14:00"; an event over several days names both. */
export function eventWhen(o:{start:string;end:string},zone:string):string{
  const same=day(o.start,zone)===day(o.end,zone);
  return `${formatDay(o.start,zone)} · ${formatTime(o.start,zone)}–${same?'':formatDay(o.end,zone)+' '}${formatTime(o.end,zone)}`;
}
const placeOf=(o:EventOccurrenceRow)=>[...new Set([o.location_name,dataOf(o).place])].filter(Boolean).join(', ')||(dataOf(o).format==='online'?'Online':'');

// ---- Home: the events a person is asked to, and their answer ----
const HOME_SHOWN=4;
/** What an event says, as Home draws a notice: the first lines, and "More" when there is more (home.ts). */
type Body=(item:{id:string;name:string;description:string})=>{text:HTMLElement;more:HTMLElement};
/** One event as the people it is for see it. */
function eventItem(o:EventOccurrenceRow,zone:string,body:Body):HTMLElement{
  const d=dataOf(o),place=placeOf(o),said=d.description?.trim()?body({id:o.id,name:d.heading,description:d.description}):null;
  const acts=el('div',{class:'home-notice-acts'},said?.more||null),item=el('li',{class:o.cancelled?'cancelled':'','data-event-id':o.id},
    el('strong',{},o.cancelled?badge('Cancelled','neutral'):null,d.heading),
    el('p',{},[eventWhen(o,zone),place].filter(Boolean).join(' · ')),
    said?.text||null,
    d.url&&!o.cancelled?el('a',{href:d.url,rel:'noopener noreferrer',target:'_blank','aria-label':`Join: ${d.heading}`},'Join'):null);
  if(d.type.rsvp&&!o.cancelled){
    let given=answerOf(o);
    const choice=segmented<Answer>(`Are you going to ${d.heading}?`,[['going','Going'],['not_going','Not going']],given,response=>{
      void command('event.rsvp',{response,reason:'Answer to an event'},o.id,o.revision).then(()=>{given=response;o.receipt={...o.receipt,response};notify(response==='going'?'You are going.':'You are not going.');},
        (e:Error)=>{choice.set(given);notify(e.message,'error',undefined,e);});
    });
    acts.append(choice);
  }
  item.append(acts);
  return item;
}
/** The list on Home: a few at a glance, the rest on request. */
export function eventList(rows:EventOccurrenceRow[],zone:string,body:Body):HTMLElement[]{
  const list=el('ul',{class:'home-event-list'},...rows.slice(0,HOME_SHOWN).map(o=>eventItem(o,zone,body)));
  if(rows.length<=HOME_SHOWN)return [list];
  const more=button(`Show all ${rows.length}`,()=>{const rest=rows.slice(HOME_SHOWN).map(o=>eventItem(o,zone,body));list.append(...rest);more.remove();rest[0].tabIndex=-1;rest[0].focus();},'secondary small',{'aria-label':`Show all ${rows.length} events`});
  return [list,more];
}

// ---- Configuration › Events ----
export async function eventsPage(target:HTMLElement,ctx:Context,zone:string,today:string){
  let past=false;const rows=await read(today,addDays(today,EVENT_OCCURRENCE_RANGE_MAX_DAYS));
  const types=()=>(ctx.catalogues.event_types||[]).filter(t=>t.active!==false) as unknown as EventType[];
  const create=()=>withIcon(formButton(createLabel('events'),()=>eventForm(ctx,zone,today,types(),reload),'primary'),'plus');
  const needsType=()=>empty('No event types yet','An event starts from its type.',ctx.permits(CAPABILITY.ADMIN)?button('Open Event types',()=>ctx.navigate('configuration/event-types'),'primary'):null,'calendar');
  const bare=!rows.length&&!(await read(addDays(today,-EVENT_OCCURRENCE_RANGE_MAX_DAYS+1),addDays(today,1))).length;
  target.append(sectionHead(helpHeading(el('h2',{},kindLabel('events')),helpOf('events',bare)),'',types().length&&!bare?create():null));
  if(bare){target.append(types().length?empty('No events yet',emptyLineOf('events'),create(),'calendar'):needsType());return;}
  async function reload(){
    if(bare){await ctx.refresh();return;}
    const next=past?await read(addDays(today,-EVENT_OCCURRENCE_RANGE_MAX_DAYS+1),addDays(today,1)):await read(today,addDays(today,EVENT_OCCURRENCE_RANGE_MAX_DAYS));
    if(!target.isConnected)return;
    rows.splice(0,rows.length,...(past?next.filter(o=>Date.parse(o.end)<=Date.now()):next));table.refresh(true);
  }
  const status=(o:EventOccurrenceRow)=>o.cancelled?'Cancelled':Date.parse(o.end)<=Date.now()?'Ended':Date.parse(o.start)<=Date.now()?'Now':'Planned';
  const period=segmented<'next'|'past'>('Period',[['next','Upcoming'],['past','Past year']],'next',v=>{past=v==='past';void reload().catch((e:Error)=>notify(e.message,'error',undefined,e));});
  const table=dataTable<EventOccurrenceRow>({id:'events',noun:['event date','event dates'],rows,rowId:o=>o.id,scroll:'page',controls:[period],
    searchLabel:'Search events',searchPlaceholder:'Title or place',
    empty:['No events here',emptyLineOf('events')],
    columns:[
      {key:'heading',label:'Event',text:o=>dataOf(o).heading,sort:o=>dataOf(o).heading,cell:o=>el('span',{class:'ct-name'},el('h3',{},dataOf(o).heading),o.overridden?el('small',{},'Changed for this date'):null)},
      {key:'when',label:'When',text:o=>eventWhen(o,zone),sort:o=>o.start,cell:o=>eventWhen(o,zone)},
      {key:'type',label:'Type',text:o=>dataOf(o).type.name,facet:o=>dataOf(o).type.name,cell:o=>dataOf(o).type.name},
      {key:'place',label:'Place',text:placeOf,cell:o=>placeOf(o)||'—'},
      {key:'reached',label:'Answers and reads',text:o=>countWords(o.counts||{},{answers:!!dataOf(o).type.rsvp}).join(' · '),cell:o=>countWords(o.counts||{},{answers:!!dataOf(o).type.rsvp}).join(' · ')},
      {key:'status',label:'Status',text:status,facet:status,cell:o=>badge(status(o),o.cancelled?'neutral':status(o)==='Now'?'info':status(o)==='Planned'?'ok':'neutral')}],
    defaults:{sort:['when','asc']},
    rowButtons:o=>[formButton('Who',()=>receiptsPanel({title:dataOf(o).heading,path:`/api/events/${encodeURIComponent(o.id)}/receipts`,zone,answers:!!dataOf(o).type.rsvp,
      acknowledge:dataOf(o).type.attendance==='must_acknowledge'}),'secondary small',{'aria-label':`Who: ${dataOf(o).heading}, ${eventWhen(o,zone)}`})],
    rowActions:o=>{
      const actions:RowAction[]=[],open=Date.parse(o.start)>Date.now();
      if(open)actions.push({label:'Edit this date',icon:'edit',form:true,run:()=>eventForm(ctx,zone,today,types(),reload,{occurrence:o})});
      actions.push({label:'Edit the whole event',icon:'edit',form:true,run:async()=>{const {record}=await get<{record:Row}>(`/api/events/definitions/${encodeURIComponent(o.event_id)}`,{fresh:true});eventForm(ctx,zone,today,types(),reload,{definition:record});}});
      actions.push({label:'Email and draft',icon:'send',form:true,run:()=>emailPanel('events',o.id,dataOf(o).heading)});
      if(open)actions.push({label:o.cancelled?'Restore this date':'Cancel this date',icon:o.cancelled?'undo':'close',form:true,danger:!o.cancelled,run:()=>cancelForm(o,zone,reload)});
      actions.push({label:'Cancel or restore the whole event',icon:'close',form:true,danger:true,run:async()=>{const {record}=await get<{record:Row}>(`/api/events/definitions/${encodeURIComponent(o.event_id)}`,{fresh:true});cancelWhole(record,reload);}});
      return actions;}});
  target.append(table.root);
}

/** What the server takes back of a stored event: its input fields only. */
const INPUT_KEYS=['event_type_id','heading','description','start','end','format','location_id','place','url','organiser_ids','presenter_ids','audience','tag_ids','repeat','repeat_until','skip_date_set_id',
  'cancelled','max_attendees','also_email','email_sender','email_sender_identity_id'] as const satisfies readonly (keyof EventInput)[];
const inputOf=(row:Row):EventInput=>Object.fromEntries(INPUT_KEYS.filter(k=>k in row).map(k=>[k,row[k]])) as unknown as EventInput;
const occurrenceInput=(o:EventOccurrenceRow):EventInput=>({...inputOf(o.data as Row),start:o.start,end:o.end,repeat:null,repeat_until:null,cancelled:o.cancelled});
const reasonField=(label='Reason')=>{const reason=area(label,'',2);reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;reason.wrap.classList.add('span-2');return reason;};

function cancelForm(o:EventOccurrenceRow,zone:string,done:()=>Promise<void>){
  const back=o.cancelled;
  formDialog(back?'Restore this date':'Cancel this date',`${dataOf(o).heading} · ${eventWhen(o,zone)}. The people it is for are told.`,form=>{
    const reason=reasonField();form.append(reason.wrap);
    return async()=>{await command('event.occurrence.update',{value:{...occurrenceInput(o),cancelled:!back},reason:reason.input.value.trim()},o.id,o.revision);notify(back?'Date restored.':'Date cancelled.');await done();};
  },back?'Restore date':'Cancel date');
}
function cancelWhole(row:Row,done:()=>Promise<void>){
  const back=!!row.cancelled;
  formDialog(back?'Restore the whole event':'Cancel the whole event',`${row.heading}. ${back?'Its coming dates are planned again':'Every coming date is cancelled'}; the people it is for are told.`,form=>{
    const reason=reasonField();form.append(reason.wrap);
    return async()=>{await command('catalogue.update',{catalogue:'events',value:{...inputOf(row),cancelled:!back},reason:reason.input.value.trim()},row.id,row.revision);notify(back?'Event restored.':'Event cancelled.');await done();};
  },back?'Restore event':'Cancel event');
}

const ORDINALS=['first','second','third','fourth','fifth'];
/** New event, one date of an event (`occurrence`) or the whole event (`definition`). */
function eventForm(ctx:Context,zone:string,today:string,types:EventType[],done:()=>Promise<void>,on:{occurrence?:EventOccurrenceRow;definition?:Row}={}):unknown{
  const code=forms.now();if(!code)return forms.later(()=>eventForm(ctx,zone,today,types,done,on));
  const {audienceFields}=code,given=on.occurrence?occurrenceInput(on.occurrence):on.definition?inputOf(on.definition):undefined,fresh=!given;
  const kept=on.occurrence?dataOf(on.occurrence).type:undefined,choices=kept&&!types.some(t=>t.id===kept.id)?[kept,...types]:types;
  return formDialog(fresh?'New event':on.occurrence?'Edit this date':'Edit the whole event',on.definition?.repeat?'Coming dates change; dates changed on their own and past dates stay.':'',form=>{
    const typeOf=(id:string)=>choices.find(t=>t.id===id);
    const type=select('Event type',choices.map(t=>({value:t.id,label:t.name})),given?.event_type_id||choices[0]?.id||'');
    const heading=field('Title','text',given?.heading||'',{required:true,maxLength:160}),description=area('Description',given?.description||'');
    heading.wrap.classList.add('span-2');description.wrap.classList.add('span-2');description.input.maxLength=10000;
    const first=given?day(given.start,zone):addDays(today,1),last=given?day(given.end,zone):first;
    const startDay=field('First day','date',first,{required:true,...(fresh?{min:today}:{})}),startTime=field('Starts','time',given?clock(given.start,zone):'',{required:true});
    const endDay=field('Last day','date',last,{required:true}),endTime=field('Ends','time',given?clock(given.end,zone):'',{required:true});
    /** The end the type's usual length gives, from the start as it stands. */
    const usualEnd=()=>{const t=typeOf(type.input.value);if(!t||!startTime.input.value||!dateValue(startDay.input))return;
      const end=new Date(Date.parse(`${dateValue(startDay.input)}T${startTime.input.value}:00Z`)+(t.default_length_minutes??60)*60000).toISOString();
      setDateValue(endDay.input,end.slice(0,10));endTime.input.value=end.slice(11,16);};
    let ownEnd=!fresh;
    const format=select('Format',[{value:'in_person',label:'In person'},{value:'online',label:'Online'},{value:'hybrid',label:'In person and online'}],given?.format||'in_person');
    const location=select('Location',(ctx.catalogues.locations||[]).filter(l=>l.active!==false||l.id===given?.location_id).map((l):Choice=>({value:l.id,label:String(l.name)})),given?.location_id||'',false,'None');
    const place=field('Place','text',given?.place||'',{maxLength:500}),url=field('Join link','url',given?.url||'',{maxLength:2000,placeholder:'https://…'});
    const organisers=multi('Organisers',peopleChoices(ctx),given?.organiser_ids||[],'None'),presenters=multi('Presenters',peopleChoices(ctx),given?.presenter_ids||[],'None');
    const limit=field('Most people who can go','number',given?.max_attendees??'',{min:1,step:1,placeholder:'No limit'});
    const eventTags=(ctx.catalogues.tags||[]).filter(t=>t.active!==false&&(t.labels||[]).includes('events')).map((t):Choice=>({value:t.id,label:String(t.name)}));
    const tags=on.occurrence||!eventTags.length?null:multi('Tags',eventTags,given?.tag_ids||[],'None');
    // Who it is for follows the type until this event says otherwise; a saved event keeps its own.
    const who=el('div',{class:'span-2'});let audience=audienceFields(ctx,given?.audience as Row|undefined);who.append(audience.root);
    const fromType=()=>{const t=typeOf(type.input.value);if(!t)return;
      startTime.input.value=t.default_start_time||'09:00';usualEnd();
      const next=audienceFields(ctx,t.default_audience as Row|undefined);audience.root.replaceWith(next.root);audience=next;};
    if(fresh){fromType();type.input.addEventListener('change',fromType);}
    const online=()=>{const f=format.input.value;url.input.required=f!=='in_person';url.wrap.hidden=f==='in_person';location.wrap.hidden=place.wrap.hidden=f==='online';limitShown();
      place.input.setCustomValidity(f!=='online'&&!location.input.value&&!place.input.value.trim()?'Choose a location or write the place.':'');};
    const limitShown=()=>{limit.wrap.hidden=!typeOf(type.input.value)?.rsvp;};
    for(const x of [format.input,location.input,type.input])x.addEventListener('change',online);place.input.addEventListener('input',online);online();
    // How it repeats: read from the first day, so the first date is always one of the dates.
    const repeat=on.occurrence?null:repeatFields(given,zone,()=>dateValue(startDay.input));
    for(const x of [startDay.input,startTime.input])x.addEventListener('change',()=>{if(!ownEnd)usualEnd();repeat?.sync();});
    for(const x of [endDay.input,endTime.input])x.addEventListener('change',()=>{ownEnd=true;});
    inlineCheck(endTime,()=>{const s=`${dateValue(startDay.input)}T${startTime.input.value}`,e=`${dateValue(endDay.input)}T${endTime.input.value}`;
      if(e<=s)return 'It ends before it starts.';
      return repeat?.on()&&Date.parse(e+':00Z')-Date.parse(s+':00Z')>=864e5?'A repeating event lasts less than a day.':'';});
    const email=emailChoice(given,()=>'As the event type says');
    const reason=fresh?null:reasonField('What changed');
    form.append(type.wrap,heading.wrap,startDay.wrap,startTime.wrap,endDay.wrap,endTime.wrap,...(repeat?[repeat.root]:[]),format.wrap,location.wrap,place.wrap,url.wrap,description.wrap,who,organisers.wrap,presenters.wrap,limit.wrap,email.root,
      ...(tags?[tags.wrap]:[]),...(reason?[reason.wrap]:[]));
    return async()=>{
      const from=dateValue(startDay.input),[start,end]=await Promise.all([instant(`${from}T${startTime.input.value}`),instant(`${dateValue(endDay.input)}T${endTime.input.value}`)]);
      const inPerson=format.input.value!=='online',joins=format.input.value!=='in_person';
      const value:EventInput={...given,event_type_id:type.input.value,heading:heading.input.value.trim(),description:description.input.value,start,end,format:format.input.value as EventInput['format'],
        location_id:inPerson&&location.input.value||null,place:inPerson?place.input.value.trim():'',url:joins?url.input.value.trim():'',organiser_ids:organisers.values(),presenter_ids:presenters.values(),
        audience:audience.read() as EventInput['audience'],max_attendees:!limit.wrap.hidden&&limit.input.value?Number(limit.input.value):null,...email.read(),
        ...(tags?{tag_ids:tags.values()}:{}),...(repeat?repeat.read(startTime.input.value,endTime.input.value):{})};
      // A new event left without tags takes its type's.
      if(fresh&&!value.tag_ids?.length)delete value.tag_ids;
      const why=reason?.input.value.trim()||'New event';
      if(on.occurrence)await command('event.occurrence.update',{value,reason:why},on.occurrence.id,on.occurrence.revision);
      else await command(on.definition?'catalogue.update':'catalogue.create',{catalogue:'events',value,reason:why},on.definition?.id,on.definition?.revision);
      notify(fresh?'Event added. The people it is for are told.':'Event saved. The people it is for are told.');await done();};
  },fresh?'Add event':'Save');
}

/** Does not repeat, every few weeks on chosen weekdays, or monthly on the first day's weekday. */
function repeatFields(given:EventInput|undefined,zone:string,firstDay:()=>string){
  const old=given?.repeat as SeriesDefinition|null|undefined,weeks=[...new Set([1,2,3,4,...(old&&!old.month_occurrence?[old.interval_weeks??1]:[])])].sort((a,b)=>a-b);
  const how=select('Repeats',[{value:'once',label:'Does not repeat'},...weeks.map(n=>({value:String(n),label:n===1?'Every week':`Every ${n} weeks`})),{value:'month',label:'Every month'}],
    old?old.month_occurrence?'month':String(old.interval_weeks??1):'once');
  const chosenRepeat=()=>how.input.value==='once'?'':how.input.value;
  const chosen=new Set((old?.days||[]).map(d=>d.weekday));
  const boxes=weekOrder().map(w=>{const c=check(WEEKDAYS[w],chosen.has(w));c.input.dataset.day=String(w);return c;});
  const days=el('fieldset',{class:'multi-field span-2'},el('legend',{},'On'),el('div',{class:'switch-group'},...boxes.map(b=>b.wrap)));
  const until=field('Repeats until (included)','date',given?.repeat_until||'');lastDayIncluded(until.input);
  const monthly=note('','info'),root=el('div',{class:'span-2 form-grid'},how.wrap,until.wrap,days,monthly);
  // Days with times of their own (the form has one pair for all) keep them, and say so.
  const oldZone=old?.timezone||zone,usual=given?[clock(given.start,oldZone),clock(given.end,oldZone)].join():'';
  const own=(old?.days||[]).filter(d=>[d.start_time.slice(0,5),d.end_time.slice(0,5)].join()!==usual),ownTimes=note('','info');
  const kept=(w:number)=>own.filter(d=>d.weekday===w&&w!==weekdayOf(firstDay()));
  const nth=()=>Math.ceil(Number(firstDay().slice(8,10))/7);
  let must=-1;
  const sayOwn=()=>{
    const lines=!chosenRepeat()||how.input.value==='month'?[]:boxes.filter(b=>b.input.checked).flatMap(b=>kept(Number(b.input.dataset.day)));
    ownTimes.hidden=!lines.length;ownTimes.textContent=lines.map(d=>`${WEEKDAYS[d.weekday]} keeps its own time, ${d.start_time.slice(0,5)}–${d.end_time.slice(0,5)}.`).join(' ');
  };
  const sync=()=>{
    const mode=chosenRepeat(),first=firstDay();until.wrap.hidden=!mode;days.hidden=!mode||mode==='month';monthly.hidden=mode!=='month'||!first;
    if(!first)return;
    // The first day is always one of the dates (the server's own rule), so its weekday stays on.
    const now=weekdayOf(first);
    for(const b of boxes){const w=Number(b.input.dataset.day);if(w===must&&w!==now&&!chosen.has(w))b.input.checked=false;if(w===now)b.input.checked=true;b.input.disabled=w===now;}
    must=now;sayOwn();monthly.textContent=`On the ${old?.month_occurrence===-1&&day(given!.start,old.timezone||'UTC')===first?'last':ORDINALS[nth()-1]} ${WEEKDAYS[now]} of each month.`;
  };
  root.append(ownTimes);days.addEventListener('change',sayOwn);
  how.input.addEventListener('change',sync);sync();
  return {root,sync,on:()=>!!chosenRepeat(),
    read:(start_time:string,end_time:string):Pick<EventInput,'repeat'|'repeat_until'>=>{
      const mode=chosenRepeat(),first=firstDay();if(!mode)return {repeat:null,repeat_until:null};
      const last=old?.month_occurrence===-1&&day(given!.start,old.timezone||'UTC')===first;
      const weekdays=mode==='month'?[weekdayOf(first)]:boxes.filter(b=>b.input.checked).map(b=>Number(b.input.dataset.day)).sort();
      return {repeat:{...(old||{}),timezone:zone,anchor:first,interval_weeks:mode==='month'?1:Number(mode),month_occurrence:mode==='month'?(last?-1:nth() as 1|2|3|4|5):null,
        days:weekdays.flatMap(weekday=>mode!=='month'&&kept(weekday).length?kept(weekday):[{weekday,start_time,end_time}])} as SeriesDefinition,repeat_until:dateValue(until.input)||null};}};
}
