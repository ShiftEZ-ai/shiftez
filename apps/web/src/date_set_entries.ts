import type {DateSetEntry} from './generated.js';

export type Repeat=NonNullable<DateSetEntry['repeat']>;
export const REPEATS:Record<Repeat,string>={once:'Once',yearly_gregorian:'Every year (Gregorian)',yearly_hijri:'Every year (Hijri, Umm al-Qura)'};
export const HIJRI_PATTERN='\\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|30)';

const hijriDay=new RegExp('^'+HIJRI_PATTERN+'$');
const year=(n:number)=>Number.isInteger(n)&&n>=1&&n<=9999;
const text=(s:unknown)=>typeof s==='string'&&!!s.trim();
function day(s:string,hijri=false,monthEnd=false){
  if(typeof s!=='string'||s.startsWith('0000'))return false;
  if(hijri)return hijriDay.test(s);
  if(!/^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$/.test(s))return false;
  // Month-end entries name a month. The server resolves its actual last day.
  return monthEnd||new Date(s).toISOString().slice(0,10)===s;
}

/** The server returns normalized entries, including generated IDs and all defaults. */
export function completeDateEntries(entries:unknown,copying:boolean){
  if(!Array.isArray(entries))return false;
  const ids=new Set<string>();
  for(const e of entries){
    if(!text(e?.id)||ids.has(e.id)||!text(e.name)||typeof e.repeat!=='string'||!Object.hasOwn(REPEATS,e.repeat)||
       typeof e.last_day_of_month!=='boolean'||typeof e.fixed_duration!=='boolean'||
       (e.start_year!==null&&!year(e.start_year))||!Array.isArray(e.overrides))return false;
    ids.add(e.id);
    if(copying&&(e.repeat!=='once'||e.last_day_of_month||e.fixed_duration||e.start_year!==null||e.overrides.length))return false;
    const hijri=e.repeat==='yearly_hijri';
    if(!day(e.first_day,hijri)||!day(e.last_day,hijri,e.last_day_of_month)||
       e.first_day>(e.last_day_of_month?e.last_day.slice(0,8)+'31':e.last_day))return false;
    const years=new Set<number>();
    for(const o of e.overrides){
      if(!year(o?.year)||years.has(o.year))return false;
      years.add(o.year);
      if('cancelled' in o){
        if(e.repeat==='once'||o.cancelled!==true||Object.keys(o).length!==2)return false;
      }else if(!day(o.first_day)||!day(o.last_day)||o.first_day>o.last_day)return false;
    }
  }
  return true;
}
