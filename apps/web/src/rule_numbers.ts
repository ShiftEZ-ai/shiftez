// A rule line's numbers and level in words, without the panels that show and edit them (rule_view.ts).
import {STRENGTH_LABELS} from './generated.js';
import {ZERO_MAX_LABEL} from './terms.js';
import type {NumberPart} from './rule_view.js';

export const num=(v:unknown)=>v==null||v===''||Number.isNaN(Number(v))?null:Number(v);
export const isZero=(v:unknown)=>num(v)===0;
/** Plain-language label when a maximum is zero with no positive minimum or target (a prohibition, never "≤ 0"). */
export {ZERO_MAX_LABEL};
/** True when a rule or line sets a zero maximum with no positive minimum or target (a prohibition, not a numeric cap). */
export const isZeroMax=(min:unknown,max:unknown,target?:unknown):boolean=>
  isZero(max)&&(num(min)===null||isZero(min))&&(num(target)===null||isZero(target));
const partNum=(p:NumberPart|null)=>p?num(p.text.replace(/↰$/,'')):null;
const isZeroMaxPart=(p:NumberPart)=>p.text===ZERO_MAX_LABEL||p.text===`${ZERO_MAX_LABEL}↰`;
/** Turn a standalone zero-max part ("Not allowed") into "No" when followed by a unit ("No people", "No duties per week"). */
export function withUnitParts(parts:NumberPart[],unit:string):NumberPart[]{
  if(!unit||parts.length!==1||!isZeroMaxPart(parts[0]))return parts;
  return [{...parts[0],text:parts[0].text.replace(ZERO_MAX_LABEL,'No')}];
}
/** The person card's short form: "5 apply · 1 could not be worked out". */
export const appliesWords=(n:number,left:number)=>`${n} appl${n===1?'ies':'y'}${left?` · ${left} could not be worked out`:''}`;
/** A live number whose applied strength (the server's applied_strengths) differs across who and where it matches on the
 *  day (VARIES, with the levels that apply: `variesLevel`), or could not be read from the catalogue: words, never a level. */
export const VARIES='varies',UNRESOLVED='unresolved';
/** A varying strength and the levels that apply: "varies:mandatory,high". */
export const variesLevel=(levels:readonly string[])=>`${VARIES}:${levels.join(',')}`;
/** The levels a varying strength applies at (none: bare VARIES); null for any other strength. */
export const variesOf=(level:string|null|undefined)=>level===VARIES?[]:level?.startsWith(VARIES+':')?level.slice(VARIES.length+1).split(','):null;
export const variesWords=(levels:string[])=>levels.map(x=>levelWords(x)).join(', ');
/** A strength in words: "Mandatory", "Advisory · high", "Inherited strength", "Strength varies · Mandatory, Advisory ·
 *  high" (bare VARIES: "Strength varies", the Rules list's badge), "Strength couldn’t be read". */
export function levelWords(level:string|null|undefined):string{
  const varies=variesOf(level);
  if(varies)return ['Strength varies',...(varies.length?[variesWords(varies)]:[])].join(' · ');
  return level==='mandatory'?'Mandatory':level==='advisory'?'Advisory':level==='off'?'Off':level===UNRESOLVED?'Strength couldn’t be read'
    :level?`Advisory · ${(STRENGTH_LABELS[level as keyof typeof STRENGTH_LABELS]||level).toLowerCase()}`:'Inherited strength';
}
/** Rule numbers, one style everywhere: min – max → target as "1 – 2", "≥ 1", "≤ 5",
 *  "2 – 5 → 4" ("↰" inherited), or "Not allowed" for a zero maximum, in parts so an inherited number can be drawn muted;
 *  the strength is a labelled badge. */
export function rangeParts(min:NumberPart|null,max:NumberPart|null,target:NumberPart|null):NumberPart[]{
  const out:NumberPart[]=[],at=(x:NumberPart,before:string)=>({...x,text:before+x.text});
  if(max&&isZeroMax(partNum(min),partNum(max),partNum(target))){
    const inherited=!!max.from||max.text.endsWith('↰');
    return [{...max,text:inherited?`${ZERO_MAX_LABEL}↰`:ZERO_MAX_LABEL,reason:max.reason||min?.reason||target?.reason}];
  }
  const same=!!min&&!!max&&min.text===max.text&&(min.from??'')===(max.from??'')&&(min.level??null)===(max.level??null);
  if(same)out.push({...min!,reason:min!.reason||max!.reason});
  else if(min&&max)out.push(min,{text:' – '},max);else if(min)out.push(at(min,'≥ '));else if(max)out.push(at(max,'≤ '));
  if(target)out.push(...(out.length?[{text:' '}]:[]),at(target,'→ '));
  return out;
}
/** The strengths of numbered parts: one when they agree (shown once, after them), else null (shown after each). */
export const oneLevel=(parts:NumberPart[])=>{const ls=[...new Set(parts.filter(x=>x.level!=null).map(x=>x.level))];return ls.length===1?{level:ls[0],reason:parts.find(x=>x.reason)?.reason}:ls.length?null:undefined;};
/** "≥ 11 · Mandatory", "≤ 6 duties per week · Mandatory", "No people · Mandatory", "2 – 5 mandatory → 4 advisory · medium":
 *  numbers (then what they count, `unit`) with their strength in words (titles, search, sentences). */
export function partsText(parts:NumberPart[],unit=''):string{
  const shown=withUnitParts(parts,unit),one=oneLevel(shown),u=unit?' '+unit:'';
  if(one===undefined)return shown.map(x=>x.text).join('')+u;
  if(one)return shown.map(x=>x.text).join('')+u+' · '+levelWords(one.level);
  return shown.map((x,i)=>x.level==null||!runEnds(shown,i)?x.text:`${x.text} ${levelWords(x.level).toLowerCase()}`).join('')+u;
}
/** Numbers that differ in strength: a strength is said once after each run of numbers that share it ("2 – 5
 *  mandatory → 4 advisory · medium"). */
export const runEnds=(parts:NumberPart[],i:number)=>{const next=parts.slice(i+1).find(x=>x.level!=null);return !next||next.level!==parts[i].level;};
/** Any run of days. A limit counts real time, so a night across midnight counts whole. A quota (a line with a minimum or a
 *  target, its maximum too) counts calendar days, from midnight to midnight (quotas.applicable_policies). */
export const runWords=(days:number,quota:boolean)=>quota?(days===1?CALENDAR_DAY:`in any ${days} calendar days`):days===1?'in any 24 hours':`in any ${days} days`;
export const CALENDAR_DAY='per calendar day',NIGHT_ON_BOTH='a night counts on both days';
