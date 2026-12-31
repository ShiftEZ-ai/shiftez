import {plural,formatDate,weekOrder,EMPTY_DASH} from './dom.js';
import {lastIncludedDate} from './date_picker.js';
import {type Namer} from './rule_catalogue.js';
import {treeText,numbersText,daysText,validText} from './rule_words.js';
import {staffNeeded,SETTING_LABELS} from './form_facts.js';
import {type RuleLine} from './generated.js';
import {RULE_CATALOGUE,RULE_CATALOGUE_V2} from './generated_tables.js';
import type {Row} from './types.js';

/* A record's structured or coded value in words, as the app's own screens say it — never JSON or ids: a who / where as
 * the rule catalogue reads it, a rule line as its line words, weekdays by name, a rule type by its catalogue name, a
 * duty type's hours and staff needed, an audience by whom it reaches. One formatter for the Bulk editor's Sheet, the
 * child lists of Show their… and the Change form (its Now values and Preview). */

const UUID=/^[0-9a-f]{8}-[0-9a-f]{4}-/i;
const isObject=(v:unknown):v is Record<string,unknown>=>!!v&&typeof v==='object'&&!Array.isArray(v);
const blank=(v:unknown)=>v==null||v===''||v===false||Array.isArray(v)&&!v.length||isObject(v)&&!Object.keys(v).length;
const words=(k:string)=>SETTING_LABELS[k]||k.replace(/_ids?$/,'').replaceAll('_',' ').replace(/^./,c=>c.toUpperCase());

/** Whether a value needs this formatter (a structure, or a code its screens show by name). */
export const isStructured=(key:string,v:unknown)=>key==='catalogue_id'||key==='weekdays'||key==='who'||key==='where'||isObject(v)||Array.isArray(v)&&v.some(x=>x&&typeof x==='object');

/** `name`: a record's name by its id (undefined when unknown: it then reads "Record", never the id). */
export function recordText(key:string,v:unknown,name:(id:string)=>string|undefined):string{
  // No who is everyone, no where every clinic (as a rule line says).
  if(v==null&&(key==='who'||key==='where'))return key==='where'?'All clinics':'Everyone';
  if(v==null||v===''||Array.isArray(v)&&!v.length)return EMPTY_DASH;
  // A day as every list shows it; an end stored as the day after (ends_on) as the last day included.
  const id=(x:string)=>/^\d{4}-\d{2}-\d{2}$/.test(x)?formatDate(key==='ends_on'?lastIncludedDate(x):x,'UTC'):name(x)||(UUID.test(x)?'Record':/^[a-z]+(_[a-z]+)+$/.test(x)?x.replaceAll('_',' '):x);
  const names={label:(field:string,x:string)=>{const n=name(x);return n?(field==='tags'?'#'+n:n):UUID.test(x)?'Record':x;},tag:()=>undefined} as unknown as Namer;
  if(key==='catalogue_id'&&typeof v==='string')return (RULE_CATALOGUE_V2.find(e=>e.id===v)||RULE_CATALOGUE.find(e=>e.id===v))?.name||words(v);
  if(key==='weekdays'&&Array.isArray(v))return daysText({weekdays:v} as RuleLine);
  if(typeof v!=='object')return typeof v==='boolean'?(v?'Yes':'No'):typeof v==='string'?id(v):String(v);
  const line=(l:Record<string,any>)=>[treeText(l.who,names,'Everyone'),treeText(l.where,names,'All clinics'),daysText(l as RuleLine),
    numbersText(l as RuleLine)||'no number',validText(l as RuleLine)].join(' · ');
  if(Array.isArray(v)){
    if(!v.every(isObject))return v.map(x=>recordText(key,x,name)).join(', ');
    const items=v as Record<string,any>[];
    if(key==='lines')return plural(items.length,'line')+': '+items.slice(0,3).map(line).join('; ')+(items.length>3?'; …':'');
    if(items.every(x=>x.person_id))return items.map(x=>id(x.person_id)).join(', ');
    if(items.every(x=>typeof x.name==='string'))return items.map(x=>x.name).join(', ');
    if(items.every(x=>x.length&&x.unit))return items.map(x=>x.length+(x.unit==='weeks'?' wk':' mo')).join(', ');
    return plural(items.length,'item');
  }
  const o=v as Record<string,any>;
  if(Array.isArray(o.conditions))return treeText(o as never,names,key==='where'?'All clinics':'Everyone');
  if(key==='numbers')return numbersText({numbers:o} as RuleLine)||EMPTY_DASH;
  if(o.numbers&&('who' in o||'where' in o))return line(o);
  // An audience: everyone, or whom its condition and lists reach.
  if('everyone' in o)return o.everyone?'Everyone':[o.where?.conditions?.length?treeText(o.where,names,'Everyone'):'',
    ...(o.roles||[]).map(words),...Object.entries(o).filter(([k,x])=>/_ids$/.test(k)&&Array.isArray(x)).flatMap(([,x])=>(x as string[]).map(id)),
    ...(o.tags||[]).map((t:string)=>'#'+t)].filter(Boolean).join(', ')||'No one';
  // A duty type's details: as its Configuration list reads them (session hours, staff needed).
  if('requirements' in o||'purpose' in o)return [o.default_timing?`${o.default_timing.start_time}–${o.default_timing.end_time}`:'',staffNeeded({definition:o} as unknown as Row)].filter(Boolean).join(' · ')||EMPTY_DASH;
  return Object.entries(o).filter(([k,x])=>!blank(x)&&k!=='schema_version').map(([k,x])=>`${words(k)}: ${recordText(k,x,name)}`).join(' · ')||EMPTY_DASH;
}
type Item=Record<string,unknown>;
/** What tells the items of a list apart: the first of these that every item has, each a different one. */
const ITEM_KEYS=['weekday','on','year','id','key','date_set_id','resource_pool_id','capability_id'];
const dayName=(day:unknown)=>daysText({weekdays:[day]} as unknown as RuleLine);
/** Two versions of a structured value, one item on a line, written so that they can be compared: both list the same items
 *  in the same order with the same settings. What both leave out is not listed; what one leaves out is said there (a day
 *  "Closed", a setting "No" or a dash). */
export function bothWritten(key:string,mine:unknown,theirs:unknown,name:(id:string)=>string|undefined):[string,string]{
  const sides=[mine,theirs],lists=sides.every(v=>blank(v)||Array.isArray(v)&&v.every(isObject));
  if(lists&&sides.some(v=>!blank(v)&&Array.isArray(v)))return itemsWritten(key,(mine||[]) as Item[],(theirs||[]) as Item[],name);
  if(!sides.every(isObject)||key==='who'||key==='where'||sides.some(v=>'everyone' in (v as Item)||'conditions' in (v as Item)))
    return sides.map(v=>isObject(v)&&!sides.every(isObject)?writtenOut(key,v,name):recordText(key,v,name)) as [string,string];
  const [a,b]=sides as Item[],said:[string[],string[]]=[[],[]];
  const add=(x:string,y:string)=>{said[0].push(x);said[1].push(y);};
  if('weekday' in a||'weekday' in b)add(dayName(a.weekday),dayName(b.weekday));
  if('on' in a||'on' in b)add(recordText('on',a.on,name),recordText('on',b.on,name));
  const hours=[a,b].map(x=>x.start_time||x.end_time?`${x.start_time||''}–${x.end_time||''}`:EMPTY_DASH);
  if(hours.some(h=>h!==EMPTY_DASH))add(hours[0],hours[1]);
  for(const k of new Set([...Object.keys(a),...Object.keys(b)])){
    if(['id','schema_version','weekday','on','start_time','end_time'].includes(k)||k!=='windows'&&blank(a[k])&&blank(b[k]))continue;
    const [x,y]=bothWritten(k,a[k],b[k],name).map(t=>t.replaceAll('\n',', ')),label=/^\d{4}-/.test(k)?recordText('',k,name):words(k);
    if(k==='windows')add(blank(a[k])?'Closed':x,blank(b[k])?'Closed':y);
    else if(k==='name'||k==='label')add(String(a[k]||EMPTY_DASH),String(b[k]||EMPTY_DASH));
    else add(`${label}: ${x}`,`${label}: ${y}`);
  }
  return [said[0].join(' · ')||EMPTY_DASH,said[1].join(' · ')||EMPTY_DASH];
}
/** One version alone. */
export const writtenOut=(key:string,v:unknown,name:(id:string)=>string|undefined):string=>blank(v)?recordText(key,v,name):bothWritten(key,v,v,name)[0];

function itemsWritten(key:string,mine:Item[],theirs:Item[],name:(id:string)=>string|undefined):[string,string]{
  // Hours within a day: each side reads as its own day.
  const alone=(v:Item[])=>v.map(x=>writtenOut(key,x,name)).join('\n')||EMPTY_DASH;
  if([...mine,...theirs].every(x=>'start_time' in x&&!('weekday' in x)))return [alone(mine),alone(theirs)];
  const by=ITEM_KEYS.find(k=>[mine,theirs].every(v=>v.every(x=>!blank(x[k]))&&new Set(v.map(x=>x[k])).size===v.length));
  const ids=(v:Item[])=>v.map((x,i)=>by?x[by]:i),own=ids(mine),other=ids(theirs);
  let order=[...own,...other.filter(x=>!own.includes(x))];
  if(by==='weekday')order=weekOrder().filter(d=>order.includes(d));
  else if(by==='on')order.sort();
  // The same items in another order: that is the difference, so each side keeps its own.
  else if(exactly(own.filter(x=>other.includes(x)))!==exactly(other.filter(x=>own.includes(x))))return [alone(mine),alone(theirs)];
  const said=order.flatMap(id=>{
    const x=mine[own.indexOf(id)],y=theirs[other.indexOf(id)],one=x||y;
    if(by==='weekday'&&'windows' in one){
      if(blank(x?.windows)&&blank(y?.windows))return [];
      const day=(v?:Item)=>dayName(id)+' · '+(blank(v?.windows)?'Closed':writtenOut('windows',v!.windows,name).replaceAll('\n',', '));
      return [[day(x),day(y)]];
    }
    if(x&&y)return [bothWritten(key,x,y,name)];
    const title=!by?'':by==='weekday'?dayName(id):by==='on'?recordText('on',id,name):String(one.name||one.label||`${words(by)}: ${recordText(by,id,name)}`);
    const none=[title,EMPTY_DASH].filter(Boolean).join(' · ');
    return [x?[writtenOut(key,x,name),none]:[none,writtenOut(key,y,name)]];
  });
  return [said.map(l=>l[0]).join('\n')||EMPTY_DASH,said.map(l=>l[1]).join('\n')||EMPTY_DASH];
}
const exactly=(v:unknown)=>JSON.stringify(v);
