/** Preview and save must agree on which sessions can change, including rows outside the visible page. */
type Fields=Record<string,unknown>;
const text=(v:unknown):v is string=>typeof v==='string'&&v.trim().length>0;
const count=(v:unknown)=>typeof v==='number'&&Number.isSafeInteger(v)&&v>=0;
const fields=(v:unknown):v is Fields=>!!v&&typeof v==='object'&&!Array.isArray(v);
const date=(v:unknown):v is string=>text(v)&&/^\d{4}-\d\d-\d\d$/.test(v)&&Number.isFinite(Date.parse(v))
  &&new Date(v).toISOString().slice(0,10)===v;

export function validOpeningPreview(result:Fields,opening:Fields,revision:number):boolean{
  if(!fields(result)||result.preview!==true||result.committed!==false||'error' in result
    ||result.source_revision!==revision||!text(result.source_fingerprint)||!fields(result.validation))return false;
  const {valid,error_count,warning_count}=result.validation;
  return count(error_count)&&count(warning_count)&&valid===(error_count===0)
    &&validImpact(result.opening_impact,result.counts,opening,true);
}

export function validOpeningResult(result:Fields,opening:Fields):boolean{
  return fields(result)&&result.preview!==true&&result.committed!==false&&!('error' in result)
    &&validImpact(result.opening_impact,result,opening,false);
}

function validImpact(rows:unknown,counts:unknown,opening:Fields,preview:boolean):boolean{
  const {calendar_id,date_set_id,from_on,until_on}=opening;
  if(!text(calendar_id)||!text(date_set_id)||!date(from_on)||!date(until_on)||from_on>=until_on
    ||!Array.isArray(rows)||!fields(counts))return false;
  const shifts=new Set<string>(),omitted=new Set<string>(),persisted=new Set<string>();
  let closed=0,reopened=0,review=0;
  for(const row of rows){
    if(row?.calendar_id!==calendar_id||row.date_set_id!==date_set_id)return false;
    const day=row.occurrence_on;
    if(day!==null&&(!date(day)||day<from_on||day>=until_on))return false;
    // A changed session can contain only unfixed recurring assignments (series_dates._protected).
    const changed=row.action==='close'||row.action==='reopen';
    if(row.series_id!==null&&!text(row.series_id)||!text(row.start)||!text(row.end)||!(Date.parse(row.start)<Date.parse(row.end))
      ||!Array.isArray(row.reasons)||!row.reasons.every(text)||!Array.isArray(row.participants)
      ||!row.participants.every((p:Fields)=>text(p?.person_id)&&typeof p.fixed==='boolean'
        &&(p.source===null||typeof p.source==='string')&&(!changed||!p.fixed&&p.source==='recurring')))return false;
    const occurrence=day&&row.series_id?day+'|'+row.series_id:null;
    // Restored sessions receive a shift ID only on save. An omitted review never has one.
    if(row.shift_id===null){
      if((row.action!=='review'&&!(preview&&row.action==='reopen'))||!occurrence||omitted.has(occurrence))return false;
      omitted.add(occurrence);
    }else{
      if(!text(row.shift_id)||shifts.has(row.shift_id))return false;
      shifts.add(row.shift_id);
    }
    if(row.action==='review'){
      if(!row.reasons.length)return false;
      review++;continue;
    }
    // A saved review may belong to an older series revision. Only non-review rows prove this occurrence exists.
    if(!occurrence)return false;
    if(row.shift_id!==null)persisted.add(occurrence);
    if(row.action==='unchanged'){
      if(row.reasons.length!==1||row.reasons[0]!=='CALENDAR_CLOSED')return false;
      continue;
    }
    if(row.reasons.length)return false;
    if(row.action==='close')closed++;
    else if(row.action==='reopen')reopened++;
    else return false;
  }
  for(const occurrence of omitted)if(persisted.has(occurrence))return false;
  return (preview||closed+reopened>0)&&counts.closed_count===closed&&counts.reopened_count===reopened&&counts.review_count===review;
}
