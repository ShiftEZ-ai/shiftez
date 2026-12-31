/** Who a person is, in chips: the one small card every person name shows on hover or keyboard focus, and the same chips
 *  for the Schedule's name card and the person card. The lists this reader holds answer at once; today's duty and leave
 *  (and rank and programme for a reader without lists) come from GET /api/people/{id}/card, asked only once the pointer
 *  rests on a name, kept until something changes. What a reader may see is the server's.
 *  The card draws what this reader's lists and person card already show. */
import {bidi,el,icon,departmentToday,formatDate,formatDutySpan,refreshHoverCard,openCardTarget,holdsLists,type IconName} from './dom.js';
import {get,forgetInflight,keptRead,keptAnswers,onSessionReset,type KeptReadOptions} from './api.js';
import {skeleton} from './loading.js';
import {sessionPlace} from './session_place.js';
import {onPersonHover} from './person_label.js';
import {listFacts,named,tagChips,whoChips,type MainFacts} from './person_chips.js';
import type {Context} from './forms.js';
import type {PersonCard,PersonCardDuty} from './generated.js';
import type {Catalogues} from './types.js';
import type {Row} from './types.js';

/** From the card's answer: rank and programme for everyone; rotation and cohort for the person themself; all of them and
 *  the tags for a reader who holds the department's lists (`lists`), where People shows them already. */
export function cardFacts(card:PersonCard,own:boolean,lists=false):MainFacts{
  const p=card.person as Row,shown=own||lists;
  return {ranks:named(p.categorys),programmes:named(p.programmes),rotations:shown?named(p.rotation_types):[],cohorts:shown?named(p.cohorts):[],tags:lists?[...((p.tags||[]) as string[])]:[]};
}
/** A duty in words: "Clinic · Main site", "draft" while it is not published. */
export const dutyWords=(d:PersonCardDuty)=>{const where=sessionPlace(d.services||[],d.location);
  return [d.duty_type,where&&where!==d.duty_type?where:'',d.status!=='published'?'draft':''].filter(Boolean).join(' · ');};
/** Leave that has not ended, the nearest first, with its first and last day. */
export function awayLines(card:PersonCard,zone:string,now=Date.now()):{dates:string;label:string}[]{
  return ((card.availability?.availability||[]) as unknown as Row[]).filter(r=>Date.parse(String(r.end))>now).sort((a,b)=>Date.parse(String(a.start))-Date.parse(String(b.start)))
    .map(r=>{const first=formatDate(String(r.start),zone),last=formatDate(new Date(Date.parse(String(r.end))-1).toISOString(),zone);
      return {dates:first===last?first:`${first} – ${last}`,label:String(r.label||'')};});
}

/** A card's answer is kept until any live change but the inbox's, a save, another day or sign-out (api.ts keptRead). A read
 *  on its way when that happens may be older than the change: whoever asks then waits for it and reads once more. */
const KEPT:KeptReadOptions={keepScopes:['inbox','feedback'],cap:30,queueBehindInFlight:true};
/** A name must be rested on this much longer than the card takes to open before anything is asked. */
const REST=220;
let rest=0;const failed=new Map<string,number>();
onSessionReset(()=>{window.clearTimeout(rest);failed.clear();});
const cardKey=(id:string)=>`${id}|${departmentToday()}`;
/** One person's card, read once for whoever draws it: pointing at the name, then opening it, also while it is on its way.
 *  `partial`: rather some of the rules, with how many are left open, than a refusal of the whole card. */
export const cardRead=(id:string,quiet=false):Promise<PersonCard>=>{const path=`/api/people/${encodeURIComponent(id)}/card?partial=true`;
  // A read of yesterday may still be on its way, from before a change: the new day's never joins it (its key is another).
  return keptRead<PersonCard>(cardKey(id),()=>{forgetInflight(path);return get<PersonCard>(path,{quiet});},KEPT).p;};
/** Whether this is still the answer kept for the person today: a change, a save or a new day has it read again. */
export const cardCurrent=(id:string,card:PersonCard)=>keptAnswers(KEPT).get(cardKey(id))?.data===card;

/** The signed-in person's private catalogue answer, shared by the profile's records and its live reader. */
export type OwnProfile={person_id:string;catalogues:Catalogues};
const PROFILE_KEPT:KeptReadOptions={keepScopes:['inbox','feedback'],cap:4,queueBehindInFlight:true};
const profileKey=(id:string)=>`profile|${id}`;
export const profileRead=(id:string,quiet=false):Promise<OwnProfile>=>{
  const path='/api/me/profile';
  return keptRead<OwnProfile>(profileKey(id),()=>{forgetInflight(path);return get<OwnProfile>(path,{quiet});},PROFILE_KEPT).p;
};
export const profileCurrent=(id:string,profile:OwnProfile)=>keptAnswers(PROFILE_KEPT).get(profileKey(id))?.data===profile;

/** The hover card's content for a name: drawn at once, and again in place when the card's answer lands. */
export function personHover(ctx:Context,target:HTMLElement,id:string,full:string):Node[]{
  const own=!!ctx.me.person_id&&ctx.me.person_id===id,zone=ctx.me.organisation.timezone,key=cardKey(id);
  const entry=keptAnswers(KEPT).get(key),card=entry?.done?entry.data as PersonCard:null,held=listFacts(ctx.catalogues,id),facts=held||(card?cardFacts(card,own,holdsLists(ctx.catalogues)):null);
  const gone=Date.now()-(failed.get(key)??-Infinity)<30_000;
  if(!card&&!gone){
    window.clearTimeout(rest);
    const still=()=>openCardTarget()===target;
    rest=window.setTimeout(()=>{if(!still())return;
      cardRead(id,true).then(()=>{if(still())refreshHoverCard();},
        ()=>{failed.set(key,Date.now());if(still())refreshHoverCard();});},REST);  // a click says what went wrong
  }
  const line=(mark:IconName,word:string,when:string,what:string)=>el('li',{},icon(mark),el('span',{class:'sr-only'},word+': '),el('b',{class:'mono'},when),what?el('span',{},what):null);
  const lines=card?[...card.today.map(d=>line('clock','Today',formatDutySpan(d.start,d.end,zone,{omitSameDayDate:true}),dutyWords(d))),
    ...awayLines(card,zone).slice(0,1).map(a=>line('leave','Leave',a.dates,a.label))]:[];
  // The name it describes says the full name already: read out once, not again with the description.
  return [el('strong',{class:'who-name','aria-hidden':'true'},bidi(full)),...[facts&&whoChips(facts,false),facts&&tagChips(facts.tags,true),lines.length?el('ul',{class:'who-lines'},...lines):null,
    !facts&&!card&&!gone?skeleton('line','Loading…'):null].filter((n):n is HTMLElement=>!!n)];
}
/** Registered once by app.ts: from then on every name the app draws (person_label.ts) shows this card. */
export const showPersonHover=(ctx:()=>Context)=>onPersonHover((target,id,full)=>personHover(ctx(),target,id,full));
