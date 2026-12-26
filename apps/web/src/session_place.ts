/** Where a session is, in words. */


const MISSING_PLACE_LABELS=new Set(['service not recorded','location not recorded']);
/** Canonical place label for a session across Home agenda, Schedule views and ICS feeds: service and location
 *  together, deduplicated when identical, contained or missing. */
export function sessionPlace(services:readonly (string|null|undefined)[],location?:string|null):string{
  const seen=new Set<string>(),kept:string[]=[];
  for(const raw of services||[]){
    const name=String(raw||'').trim(),low=name.toLowerCase();
    if(!name||MISSING_PLACE_LABELS.has(low)||seen.has(low))continue;
    seen.add(low);kept.push(name);
  }
  const service=kept.join(' + ');
  let loc=String(location||'').trim();
  if(MISSING_PLACE_LABELS.has(loc.toLowerCase()))loc='';
  if(!service)return loc;
  if(!loc)return service;
  const svcLow=service.toLowerCase(),locLow=loc.toLowerCase();
  if(locLow===svcLow)return service;
  const sep=' · ';
  if(locLow.endsWith(sep+svcLow))loc=loc.slice(0,-(service.length+sep.length)).trim();
  else if(locLow.startsWith(svcLow+sep))loc=loc.slice(service.length+sep.length).trim();
  if(!loc||loc.toLowerCase()===svcLow)return service;
  return `${service}${sep}${loc}`;
}
/** A person's own duty on Home: rooms that already carry the clinic's name ("Eye clinic", "Eye clinic rooms") say it for both. */
export function dutyPlaceWords(services:readonly (string|null|undefined)[],location?:string|null):string{
  const rooms=String(location||'').trim().toLowerCase();
  return sessionPlace(services.filter(s=>{const name=String(s||'').trim().toLowerCase();return !name||!rooms.startsWith(name+' ')||rooms.startsWith(name+' · ');}),location);
}
