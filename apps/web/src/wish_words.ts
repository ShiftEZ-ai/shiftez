/** Lightweight wish wording helpers, split from wishes.ts so Home and Requests never load the full wish calendar
 *  and editor on cold render. */
import {CAPABILITY,formatDate,labelOf,weekdayNames} from './dom.js';
import {WISH_KIND_WORDS} from './settings_defs.js';
import {WISH_KINDS} from './generated.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';

type WishKind=typeof WISH_KINDS[number];
const MONTH_YEAR_LONG_FMT=new Intl.DateTimeFormat('en-GB',{month:'long',year:'numeric',timeZone:'UTC'});
const MONTH_YEAR_SHORT_FMT=new Intl.DateTimeFormat('en-GB',{month:'short',year:'numeric',timeZone:'UTC'});

export {WISH_KIND_WORDS};
export const wishKindLabel=(kind:string,short=false)=>WISH_KIND_WORDS[kind as WishKind]?.[short?1:0]||kind;
/** A wish in a few words for the planner: "day off (2 pts)", "wants Night (1 pt)", "at most 3 days in a row (1 pt)". */
export const wishWords=(w:Row,types:Row[])=>`${(WISH_KIND_WORDS[w.kind as WishKind]?.[2]||w.kind).replace('{limit}',String(w.limit??''))}${w.assignment_type_id?' '+(labelOf(types.find(t=>t.id===w.assignment_type_id))||'a duty type'):''} (${w.points} pt${w.points>1?'s':''})`;
/** Standing rows are definitions; their anchor is not a dated occurrence. */
export const wishWhenParts=(w:Row):string[]=>w.repeat?
  [`Every ${weekdayNames(w.repeat.weekdays)}`,'· from '+formatDate(w.repeat.starts_on),
    ...(w.repeat.ends_on?['through '+formatDate(w.repeat.ends_on)]:[]),...(w.repeat.number?['· up to '+w.repeat.number+' per budget period']:[])]:
  [formatDate(w.first_day),...(w.last_day!==w.first_day?['– '+formatDate(w.last_day)]:[])];
/** A budget period by name ("October", "the week of 5 Oct 2026", "the quarter from Oct 2026"), never just "this month":
 *  a wish for December spends December's points. */
export const periodName=(period:string,start?:string)=>!start?`this ${period}`:period==='month'?MONTH_YEAR_LONG_FMT.format(new Date(start+'T12:00:00Z'))
  :period==='week'?`the week of ${formatDate(start)}`:`the ${period} from ${MONTH_YEAR_SHORT_FMT.format(new Date(start+'T12:00:00Z'))}`;
export const ROTA_WISH='Change for one rota…';
/** A repeating wish a coordinator may leave out of one draft rota, or weigh differently there (wish.override). */
export const rotaWish=(ctx:Context,w:Row)=>!!w.repeat&&w.status!=='withdrawn'&&ctx.permits(CAPABILITY.COORDINATOR);
