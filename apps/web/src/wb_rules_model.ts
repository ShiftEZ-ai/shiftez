/** What the parts of the new Rules page share: the open view, the rules it lists and small pieces drawn alike. */
import {el,button,plural,badge,formatDate,type Child} from './dom.js';
import {whenWords,daysText,numbersNode,sourceWords,appliesWord,unitText,unitWords,noLimitWords,effectiveOf,hasRunOut,linesOf,treeText,pills,replacedWords,setsSafety,safetyLock,valuesOf,settingsOf,
  type Entry,type Issue,type Namer,type RuleLines,type Settings} from './rule_catalogue.js';
import type {RuleList} from './rules_tree.js';
import type {RuleLine} from './generated.js';
import type {RulesView} from './wb_view.js';
import {wbIcon,type WbIcon} from './wb_icons.js';

/** The page as its parts read it. */
export interface RulesDesk{view:()=>RulesView;list:()=>RuleList;
  /** Lines a search or a line filter matched in a rule; null: all of them. */matched:(e:Entry)=>ReadonlySet<string>|null;
  /** The order a sort by lines gives a rule's lines; null: their own. */order:(e:Entry)=>ReadonlyMap<string,number>|null;
  /** The person asked about, and how each line fares for them (chosen in Which rule applies?). */asked:()=>{name:string;lines:ReadonlyMap<string,'wins'|'replaced'>}|null;
  open:(rule:string,line?:string)=>void;/** The open rule's id. */current:()=>string;/** A rule's findings, the same one at several clinics as one: the one count of them on this page. */findings:(e:Entry)=>Issue[][]}

/** Each catalogue rule's icon. A rule added later shows the list icon until it has its own. */
const RULE_ICONS:Record<string,WbIcon>={people_per_session:'users',team_leads:'crown',handover_overlap:'arrow-left-right',absence_closure:'door-closed',companion_cover:'user-plus',
  supervision:'graduation-cap',spread_evenly:'split',supervision_continuity:'repeat',days_off_together:'coffee',weekends_in_a_row:'calendar-range',weekend_shape:'calendar-check',
  shift_order:'list-ordered',consecutive_duty_days:'layers',rest_after_duty_run:'bed',rest_after_series:'moon-star',travel_between_places:'car',workload_limit:'gauge',days_in_a_row:'calendar-days',
  duty_spacing:'hourglass',duty_alternation:'shuffle',weekday_rotation:'calendar-days',slot_fairness:'shuffle',day_pairing_limit:'layers',together_apart:'link-2-off',allocation_order:'arrow-down-wide-narrow',preferences:'star',fair_share:'scale'};
export const ruleIcon=(id:string,size:14|16|18|20=16)=>wbIcon(RULE_ICONS[id]||'list',size);
/** A button with one of the new icons; named by its tooltip when it shows no words. */
export function wbButton(icon:WbIcon,label:string,run:(b:HTMLButtonElement)=>void,o:{words?:boolean;cls?:string;pressed?:boolean}={}):HTMLButtonElement{
  const b=el('button',{type:'button',class:`wr-tool ${o.cls||''}`.trim(),...(o.words?{}:{'aria-label':label,'data-tip':label}),...(o.pressed===undefined?{}:{'aria-pressed':String(o.pressed)})},wbIcon(icon,16),o.words?el('span',{},label):'') as HTMLButtonElement;
  b.addEventListener('click',()=>run(b));return b;}

const NO_DAYS='{}';
export const placeKey=(l:RuleLine)=>l.where?.conditions?.length?JSON.stringify(l.where):'';
/** What a line says apart from its place: two places are the same when all their lines say the same. */
export const sayKey=(l:RuleLine)=>JSON.stringify([l.who?.conditions?.length?l.who:null,l.numbers,l.weekdays,l.start_time,l.end_time,l.measure,l.period,l.settings||NO_DAYS,l.starts_on,l.ends_on,l.note||'']);
/** The one record a where names, or null when it names more, or another kind. */
export function only(l:Pick<RuleLine,'where'>,field:string):string|null{
  const c=l.where?.conditions;if(c?.length!==1||'conditions' in c[0])return null;const v=valuesOf(l.where);
  return v.length===1&&v[0].field===field&&v[0].op==='any'?v[0].value:null;}
/** The clinic and duty type a line is about, when it names just those two and nobody. */
export function cellOf(l:RuleLine):{clinic:string;duty:string}|null{
  if(l.who?.conditions?.length||l.where?.conditions?.some(c=>'conditions' in c)||l.where?.match==='any')return null;
  const v=valuesOf(l.where),of=(f:string)=>v.filter(x=>x.field===f&&x.op==='any').map(x=>x.value),clinic=of('service_ids'),duty=of('assignment_type_ids');
  return v.length===2&&clinic.length===1&&duty.length===1?{clinic:clinic[0],duty:duty[0]}:null;}
export const placeIcon=(l:RuleLine):WbIcon=>{const f=[...new Set(valuesOf(l.where).map(x=>x.field))];return !f.length?'globe':f.length>1?'map-pin':f[0]==='service_ids'?'service':f[0]==='assignment_type_ids'?'tag':'map-pin';};
export const placeName=(l:RuleLine,names:Namer)=>treeText(l.where,names,'All clinics',3);
export const wholeDay=(l:RuleLine)=>!(l.start_time&&l.start_time!=='00:00'||l.end_time&&l.end_time!=='24:00');
export const daysOf=(l:Pick<RuleLine,'weekdays'>):readonly number[]=>l.weekdays?.length?l.weekdays:[0,1,2,3,4,5,6];
/** Days and times, or nothing when a line holds all week. */
export const whenShort=(e:Entry,l:RuleLine,settings:Settings)=>{const said=whenWords(e,l,settings);return said===daysText({} as RuleLine)?'':said;};
export const isEnded=(l:RuleLine,day:string)=>effectiveOf(l,day)==='ended';

/** What a line asks, drawn large with its unit small, and its strengths apart. */
export function bigNumber(e:Entry,l:RuleLine,lines:()=>RuleLine[],names:Namer,settings:Settings,inherited?:ReturnType<RuleLines['inherited']>,applied?:ReturnType<RuleLines['applied']>):{number:HTMLElement;unit:string;levels:HTMLElement[]}{
  const mode=l.numbers.apply&&e.modes&&!e.measures?unitText(e,l,settings):'',word=mode||(appliesWord(e)==='no duties'?'No duties':appliesWord(e));
  const unit=l.numbers.apply?'':unitText(e,l,settings)||unitWords(e,l,inherited),none=noLimitWords(l);
  const n=none&&!Object.keys(inherited||{}).length?el('span',{class:'rule-num'},none):numbersNode(l,inherited,sourceWords(lines,names),word,undefined,applied);
  const levels=[...n.querySelectorAll<HTMLElement>('.rc-level')];
  for(const b of levels){if(b.previousSibling?.textContent===' ')b.previousSibling.remove();b.remove();}
  n.classList.toggle('is-words',!/\d/.test(n.textContent||''));
  return {number:n,unit,levels};
}
type BigNumber={number:HTMLElement;unit:string};
/** A line's number and unit as they stand in its button, and the same words for the button's name: the name holds what is
 *  shown, in one piece (WCAG 2.5.3), so the two are told apart by a space here too. */
export const numberShown=(b:BigNumber):Child[]=>[b.number,...(b.unit?[' ',el('small',{},b.unit)]:[])];
export const numberSaid=(b:BigNumber)=>[b.number.textContent,b.unit].filter(Boolean).join(' ');
/** The number a line replaces for its people, by the server's own answer; '' when it says none. */
export const replacedBy=(r:RuleLines,l:RuleLine)=>replacedWords(r.entry,l,r.draft.lines,r.replaces(),r.draft.settings);
export const lockOf=(e:Entry,l:RuleLine):Child=>e.mixed_safety&&setsSafety(e,l)?safetyLock():'';
export const whoPills=(r:RuleLines,l:RuleLine,shown=2)=>pills(r.ctx,l.who,r.names,'Everyone',r.openTag,'Who',shown,r.marks);
export const wherePills=(r:RuleLines,l:RuleLine,shown=2)=>pills(r.ctx,l.where,r.names,'All clinics',r.openTag,'Where',shown,r.marks);
export const reachMark=(n:number|null,holdsAgain?:string|null):Child=>n==null?'':n?el('span',{class:'wr-reach','data-tip':`Reaches ${plural(n,'person','people')} today`,'aria-label':plural(n,'person','people')},wbIcon('user',14),String(n)):holdsAgain!==undefined?(holdsAgain?el('span',{class:'muted wr-reach','data-tip':`Replaced today; holds again from ${formatDate(holdsAgain)}`},`Holds from ${formatDate(holdsAgain)}`):''):badge('No one','warn');
/** What a line outside its dates says in place of whom it reaches. */
export const lineState=(l:RuleLine,day:string):HTMLElement|null=>{const at=effectiveOf(l,day);return at==='active'||hasRunOut(l)?null:el('span',{class:'muted wr-reach'},at==='ended'?'Ended':'Starts later');};
/** A stored rule's lines and settings, for the parts that only read (week map, Which rule applies?). */
export const storedNumber=(list:RuleList,e:Entry,l:RuleLine)=>{const ls=linesOf(e);return bigNumber(e,l,()=>[...ls],list.names,settingsOf(e),e.inherited?.[l.id],e.applied_strengths?.[l.id]);};

/** Findings that say the same thing at several places are settled together. */
export function sameIssues(issues:readonly Issue[],lineOf:(id:string)=>RuleLine|undefined):Issue[][]{
  const m=new Map<string,Issue[]>();
  for(const x of issues){const said=x.line_ids.map(id=>{const l=lineOf(id);return l?sayKey(l):id;}),k=x.kind==='both'||x.kind==='duplicate'?JSON.stringify([x.kind,said]):x.id;m.set(k,[...(m.get(k)||[]),x]);}
  return [...m.values()];}
export const linkButton=(label:string,run:()=>void,attrs:Record<string,unknown>={})=>button(label,run,'',{class:'link-button',...attrs});
/** Lines of one rule that the server says apply together, each sentence once with its lines. A pair that is one of the
 *  rule's findings is left out: it is settled, or was accepted, there. */
export function ownClashes(list:RuleList,e:Entry):{sentence:string;lines:{id:string;n:number}[]}[]{
  const own=list.conflicts(e).filter(c=>!c.others.length);if(!own.length||list.changes(e))return [];
  const pair=(ids:string[])=>[...ids].sort().join(),named=list.data.attention.filter(x=>x.catalogue_id===e.id&&['both','duplicate','impossible','weaker'].includes(x.kind)).map(x=>x.line_ids);
  // Such a finding names one line, then each line it stands against.
  const told=new Set(named.flatMap(([one,...others])=>[pair([one,...others]),...others.map(o=>pair([one,o]))])),said=new Map<string,Map<string,number>>();
  for(const c of own)if(!told.has(pair(c.lines.map(l=>l.id)))){const ls=said.get(c.sentence)||new Map<string,number>();for(const l of c.lines)ls.set(l.id,l.n);said.set(c.sentence,ls);}
  return [...said].map(([sentence,ls])=>({sentence,lines:[...ls].map(([id,n])=>({id,n})).sort((a,b)=>a.n-b.n)}));}
