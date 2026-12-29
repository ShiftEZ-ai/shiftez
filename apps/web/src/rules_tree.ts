/** The Rules page as one database (mockups R9, R9b, R10; docs/design/rule-catalogue.md §6, §8): families as group rows,
 *  each catalogue rule a row that opens to its numbered lines, tri-state boxes rolling up line › rule › family ›
 *  select-all, one selection bar, and the Needs attention view. A rule row is its name and one count line. Every change goes into
 *  the rules' drafts and is proposed together ("Propose N changes"): one version per rule, each approved by another
 *  person. */
import {mayDecide} from './independence.js';
import {CAPABILITY,collator,el,orHeld,checkTarget,badge,helpButton,statusTone,disabledWhy,type BadgeTone,button,formButton,segmented,check,compact,confirmAction,empty,footerStatus,formatDate,icon,labelOf,moreWords,notify,plural,relabel,routineReason,sectionHead,armed,closeOrphanPopover,keepFocus,type Child,popup} from './dom.js';
import {type Conditions} from './generated.js';
import {ApiError,command,holdUndo,maybeSavedKind,sessionKey,sessionChanged,type Undone} from './api.js';
import {TABLE_CONDITION_DEFINITIONS} from './generated_tables.js';
import {savingMark,failedMark,conflict,observeSize} from './loading.js';
import {collectionToolbar,conditionFilter,holds,joinFilter,mentions,savedViewItems,fetchViews,readViews,openingView,type SavedView,type SortKey} from './table_view.js';
import {selectionBar,type SelectionAction} from './selection_bar.js';
import {setTriState,triStateOf} from './check_tree.js';
import {columnHeader,wrapAllColumns,columnGrip,sized,sizeColumn} from './table_menu.js';
import {ruleMark,proposalPanel,movedNotes,groupings,specificFirst,exceptionTree,ruleCounts,capturedRuleLevels,reachNode,levelOf,validFacets,effectiveOf,proposeTip,proposeButton,replacedWords,whenWords,unitWords,setsSafety,safetyLock,endsIn,tickGates,isNegatedTree,displayLineNote,staysListed,hasRunOut,learnRunOut,renewedLine,splitMaximum} from './rule_catalogue.js';
import {ruleLevels,whoWins,unitText,allowedRanksApply,appliesWord,numberLabel,measureText,periodText,countingEndText} from './rule_words.js';
import {openPicker} from './picker.js';
import {unexplainedLine,type DepartmentRules,type RuleSummary} from './rules_explained.js';
import {levelBadge} from './rule_view.js';
import {levelWords} from './rule_numbers.js';
import {issueGlyph,levelCounts} from './issue_marker.js';
import {tagsFor} from './tags.js';
import {ruleProposing,ruleKey,redrawWhenSettled} from './bulk.js';
import {simplifyButton} from './rule_simplify.js';
import {AMBIGUOUS_COUNT,ambiguousCountText,RULE_ENDING_DAYS,TERMS} from './terms.js';
import {normalSearch,recordMatcher,searchWords,serverCapability,type SearchOptions,type SearchRecord} from './search.js';
import type {Context} from './forms.js';
import {conditionsText,operands} from './conditions.js';
import {lazy} from './lazy.js';
import type {RuleScope} from './rules_pack.js';
const rulesExportCode=lazy(async()=>{const [exp,pack]=await Promise.all([import('./schedule_export.js'),import('./rules_pack.js')]);return {exportRules:(o:Parameters<typeof pack.rulesPackHost>[0])=>exp.exportDialog(pack.rulesPackHost(o))};});
const exportRules=rulesExportCode.here('exportRules');
import type {RuleLine,RulesViewSettings} from './generated.js';
import type {Row} from './types.js';
import {WAITING,isOn,draftOf,draftView,keepDraft,discardDraft,rememberProposed,restoreProposedDrafts,changesOf,draftVersion,changesIn,changedRules,pills,numbersNode,sourceWords,newLinePicker,propose,moreActions,checkBeforeProposing,checkWords,leaving,missingNeeds,numbersPopover,datesDialog,barButton,keptRules,otherRulesContext,capturedRulesContext,ruleViewKey,validNode,olderPending,olderEffect,mayReviewOlder,reviewOlder,unlistedRules,unlistedName,unlistedNote,type Catalogue,type Entry,type Issue,type Fix,type Options,type Chosen,type Namer,type Draft} from './rule_catalogue.js';
import {linesOf,numberText,noLimitWords,namer,treeText,numbersText,daysText,validText,newLine,changeList,settingsOf} from './rule_words.js';
import {lastIncludedDate} from './date_picker.js';
import {ruleNotice,writeAddress} from './routes.js';
import {ruleProblemMark,ruleProblemWords,runsOut} from './rule_notices.js';

type Mode=NonNullable<RulesViewSettings['mode']>;
/** `order`: the columns after Rule / who, as moved (Move left / right). `filters` + `conditions`: the shared Filter's
 *  tree (table_view.ts conditionFilter); `then_sort`: sort keys after `sort`. */
/** `widths`: columns the person resized (px); a named view keeps the contract's columns (TABLE_CONDITION_DEFINITIONS
 *  `rule-tree`), the others (Reach, the issue columns) stay on this device. */
export type State={search_options?:SearchOptions;
  /** Set once a kept state has moved to the Question default (Why panel v2); a grouping chosen after that stays. */question_default?:boolean;mode:Mode;q:string;filters:Record<string,string[]>;conditions:Conditions|null;group:string;sort:SortKey|null;then_sort:SortKey[];open:string[];wrap:string[];hidden:string[];order:string[];widths:Record<string,number>;/** The new page only: its built-in choices beside the filter, and the groups it hides. */presets?:string[];hiddenGroups?:string[]};
/** How many of the lines that replace another one its finding names; from the next on it counts the rest. */
const WINNERS_NAMED=3;
export function winnersSaid(names:string[]):string{
  const named=names.slice(0,names.length>WINNERS_NAMED?WINNERS_NAMED-1:names.length),rest=names.length-named.length;
  return rest?`${named.join(', ')} ${moreWords(rest)}`:named.join(' and ')||'more specific lines';
}
/** What a rule's row says of the rule as a whole, by the effect of its notice. */
const RULE_FAULT:Record<string,string>={unreadable:'Cannot be read',damaged:'Damaged',no_number:'Limits nothing, number missing',advice_only:'Only recommends'};
const DEFAULT:State={mode:'rules',q:'',search_options:undefined,filters:{},conditions:null,group:'question',sort:null,then_sort:[],open:[],wrap:[],hidden:[],order:[],widths:{}};
type Saved=Omit<State,'mode'|'open'|'conditions'|'then_sort'|'widths'>&{conditions?:Conditions;then_sort?:SortKey[];widths?:Record<string,number>|null;rules:RulesViewSettings};
const savedWidths=(w:Record<string,number>)=>{const kept=Object.entries(w).filter(([k,n])=>n>0&&Object.hasOwn(TABLE_CONDITION_DEFINITIONS['rule-tree'],k));return kept.length?Object.fromEntries(kept):null;};
const definitionOf=(s:State):Saved=>({q:s.q,...(normalSearch(s.search_options)?{search_options:normalSearch(s.search_options)}:{}),filters:s.filters,...(s.conditions?{conditions:s.conditions}:{}),group:s.group,sort:s.sort,...(s.then_sort.length?{then_sort:s.then_sort}:{}),
  wrap:s.wrap,hidden:s.hidden,order:s.order,...(savedWidths(s.widths)?{widths:savedWidths(s.widths)}:{}),rules:{mode:s.mode,open:s.open}});
const stateOf=(d:Partial<Saved>):State=>structuredClone({mode:d.rules?.mode??DEFAULT.mode,q:d.q??'',search_options:normalSearch(d.search_options),filters:d.filters||{},conditions:d.conditions||null,group:d.group??DEFAULT.group,sort:d.sort??null,
  then_sort:d.then_sort||[],open:d.rules?.open||[],wrap:d.wrap||[],hidden:d.hidden||[],order:d.order||[],widths:{...(d.widths||{})}});
const STORE='rota.rules.tree';
/** The Rules collection's properties as the contract lists them (TABLE_CONDITION_DEFINITIONS['rule-tree']). */
const RULE_TREE=TABLE_CONDITION_DEFINITIONS['rule-tree'];
/** What Rules search can tell apart: the rule lines' own text and the records their who and where name (the server's
 *  policy_lines registry; the table key rule-tree is a view, not a collection). */
const LINE_SEARCH=serverCapability('policy_lines')!;
const fieldsOf=(t:Conditions):string[]=>t.conditions.flatMap(n=>'conditions' in n?fieldsOf(n):[n.field]);
const read=<T>(key:string,fallback:T):T=>{try{return {...fallback,...JSON.parse(localStorage.getItem(key)||'null')};}catch{return fallback;}};
const write=(key:string,value:unknown)=>{try{localStorage.setItem(key,JSON.stringify(value));}catch{/* this browser keeps nothing: the defaults apply */}};
let state:State|null=null,viewId='',preset='',treeSession=-1,treeStore='';
let treePosition:{scope:string;layout:'rules'|'issues';left:number;top:number}|null=null;
/** An opened rule's lines past this many wait (`rt-far`: the browser skips their style and layout) until they are near
 *  the view: a rule can hold a thousand. Find and Tab reach them all. A screen reader has every line in its list, but in
 *  Chrome a line's words only once it is near. */
const NEAR_LINES=40;
const nearView=()=>{const seen=new IntersectionObserver(rows=>{for(const r of rows)if(r.isIntersecting){r.target.classList.remove('rt-far');seen.unobserve(r.target);}},
  {rootMargin:'800px 0px',scrollMargin:'800px 0px'} as IntersectionObserverInit);return seen;};
// The open Rules page's print watch; a new render replaces it.
let printWatch:AbortController|null=null;
/** How tall each finding was last, by its id: a finding out of view is not laid out (app.css .rt-issue), and the room held
 *  for it in the next draw is this, so the list does not move under the reader. */
const issueHeights=new Map<string,number>();
const keepIssueHeight=(row:HTMLElement)=>{const {height}=row.getBoundingClientRect();if(height)issueHeights.set(row.dataset.issue!,height);};
/** Page renderers prepare detached content; native coordinates are restored only after the page is mounted. */
export function restoreRulesScroll(root:HTMLElement){
  if(treeSession!==sessionKey()||!treePosition)return;
  // A newly drawn scroller is already at the origin. Touching its native coordinates here would force a layout of
  // the entire table after every search, even when there is no position to restore.
  if(!treePosition.left&&!treePosition.top)return;
  const scroll=root.querySelector<HTMLElement>('.rt-body>.rt-scroll');
  if(!scroll?.isConnected)return;
  scroll.scrollLeft=treePosition.left;scroll.scrollTop=treePosition.top;
  treePosition={...treePosition,left:scroll.scrollLeft,top:scroll.scrollTop};
}
/** Undo restores the Rules collection's own state before the page is drawn again. */
export function restoreRulesViews(done:Undone){
  restoreProposedDrafts(done);
  if(treeSession!==sessionKey()||!treeStore)return;
  for(const item of done){
    const restored=item.kind.startsWith('table_view.')&&item.result?.view;
    if(!restored||restored.table_key!=='rule-tree')continue;
    state=stateOf(restored.definition);viewId=restored.id;preset='';
    write(treeStore,{...state,viewId});
  }
}
const ISSUE_COLS=[{key:'issue-rule',label:'Rule'},{key:'issue-lines',label:'Lines'},{key:'issue-what',label:'What happens'},{key:'issue-recommendation',label:'Recommendation'}];
/** Issue kinds, in the order the server sorts them, with their words. */
/** `level`: the Fix list level each kind counts as (the footer's words). An issue carries facts only, no level of its own
 *  (rule_lines.attention), so this map is its one source; the tone only colours the badge. */
export const KINDS:Record<string,{label:string;tone:BadgeTone;about:string;level:'must'|'could'}>={
  impossible:{label:'Cannot be met',tone:'err',level:'must',about:'one line needs more people in a session than another allows'},
  inherits:{label:'Inherits a conflict',tone:'err',level:'must',about:'a blank number taken from a broader line contradicts the line’s own'},
  ambiguous_count:{label:'Counts two ways',tone:'err',level:'must',about:AMBIGUOUS_COUNT},
  uncounted_elsewhere:{label:'Misses work elsewhere',tone:'err',level:'must',about:'a maximum replaces a broader limit, but no longer counts work elsewhere'},
  shadowed:{label:'Applies to no one',tone:'warn',level:'could',about:'more specific lines replace every number it sets, for all its people today'},
  both:{label:'Both apply',tone:'warn',level:'could',about:'equally specific lines both count; the stricter number binds'},
  weaker:{label:'Weaker than another line',tone:'warn',level:'could',about:'a broader safety line allows less, for all or some of its people; the stricter one holds there'},
  duplicate:{label:'Duplicate',tone:'err',level:'must',about:'the same who, where and days twice'},
  ended:{label:'Ended',tone:'warn',level:'could',about:'a mandatory limit that is no longer checked'},
  ending:{label:'Ending soon',tone:'info',level:'could',about:`valid dates end within ${RULE_ENDING_DAYS} days`},
  counting_ends:{label:'Counting ends early',tone:'warn',level:'could',about:'a counting period ends before the line stops applying'},
  calendar_day:{label:'Counts by calendar day',tone:'warn',level:'could',about:'a daily maximum beside a minimum or target is counted from midnight to midnight'},
  nobody:{label:'Reaches nobody',tone:'',level:'could',about:'no active person matches today'},
  blocks:{label:'Blocks a draft',tone:'err',level:'must',about:'a mandatory line causes schedule issues'}};
/** What a staffing line asks for: a minimum must hold, a target is wished for. */
const wants=(number?:string)=>number==='target'?'prefers':'at least';
/** "line 4", "lines 12, 40, 41"; past six "… and 27 more" (rule_conflicts.py says it the same way). */
export const lineList=(lines:string[]):string=>lines.length<2?lines.join():`lines ${lines.slice(0,6).map(x=>x.replace('line ','')).join(', ')}${lines.length>6?` and ${lines.length-6} more`:''}`;
/** "line 1 at least 3" or "line 1 at least 2 and line 2 at least 2 need 4" (rule_conflicts.py says it the same way). */
export const impossibleNeeds=(f:Row,lineIds:string[],L:(id:string)=>string):string=>{
  const needs=Array.isArray(f.needs)?f.needs as {number:string;need:number}[]:null;
  if(!needs)return `${L(lineIds[0])} ${wants(f.number)} ${f.need}`;
  const parts=[...needs.slice(0,6).map((m,i)=>`${L(lineIds[i])} ${wants(m.number)} ${m.need}`),...(needs.length>6?[`${needs.length-6} more`]:[])];
  return `${parts.slice(0,-1).join(', ')} and ${parts[parts.length-1]} need ${f.need}`;
};
/** A kind's words; one the server adds before this client knows it still shows, under its own name (never dropped). */
const kindOf=(k:string)=>KINDS[k]||{label:k.charAt(0).toUpperCase()+k.slice(1).replace(/_/g,' '),tone:'' as BadgeTone,about:'',level:'could' as const};
/** The kind an issue is shown as: one whose last day has passed is no longer "ending soon". */
const shownKind=(x:Issue)=>x.kind==='ending'&&x.facts.days<0?'ended':x.kind;
/** Older-kind proposals are rows of Waiting for approval: their one property is that they wait, so they show when the
 *  Filter asks for waiting rules and nothing else in it excludes them; a search matches their name. */
export const olderShown=(older:Row[],t:Conditions|null,name?:(text:string)=>boolean):Row[]=>
  t&&mentions(t,'state',[WAITING])&&holds(t,k=>k==='state'?[WAITING]:[],()=>'multiple_choice')?older.filter(p=>!name||name(labelOf(p))):[];
/** Waiting for approval's count: catalogue rules with a proposal and older-kind proposals, each once. */
export const waitingCount=(entries:Entry[],older:Row[])=>entries.filter(e=>e.proposed).length+older.length;
// Acknowledged issues are shared by the department (rule.acknowledge): they leave Needs attention for everyone, show under
// Acknowledged with who and when, and come back when their lines change. Fixes applied to a draft stay hidden until it
// is proposed or discarded.
const applied=new Set<string>();

/** The department's rules as plain text: each question in order, its rules with level, safety and revision, the
 *  server's sentence (or why there is none) and the rule's lines, then the conflicts. Rules under a question the reply
 *  does not list come last. `pack` (Print or export, rules_pack.ts): its title block in place of the date, each rule's
 *  strength from its lines, and what follows the conflicts. */
export function rulesText(d:DepartmentRules,name:(r:RuleSummary)=>string,lines:(r:RuleSummary)=>string[],pack?:{head:string[];tail:string[];level:(r:RuleSummary)=>string}):string{
  const rules=d.rules??[],groups=[...d.groups??[]].sort((a,b)=>a.order-b.order),known=new Set(groups.map(g=>g.key));
  const rule=(r:RuleSummary)=>[`${name(r)} · ${pack?pack.level(r):levelWords(r.level)}${r.safety?' · Safety':''}${r.revision!=null?` · rev ${r.revision}`:''}`,r.unexplained?TERMS.ruleUnexplained:r.summary_sentence,...lines(r).map(l=>`- ${l}`),''];
  const out=pack?[...pack.head]:[`Rules on ${formatDate(d.at,'UTC')}`,''];
  for(const g of groups){const asked=rules.filter(r=>r.question_group===g.key);if(asked.length)out.push(`${g.letter}. ${g.label}`,'',...asked.flatMap(rule));}
  out.push(...rules.filter(r=>!known.has(r.question_group)).flatMap(rule));
  const conflicts=d.conflicts??[];
  if(conflicts.length)out.push('Conflicts','',...conflicts.map(c=>`- ${c.sentence}${c.kind!=='cannot_be_met'&&c.line_refs.length===2?` Lines #${c.line_refs[0]} and #${c.line_refs[1]}.`:''}`),'');
  out.push(...pack?.tail??[]);
  return out.join('\n');
}

/** Pure safety overlaps apply strictly (strictest binds, never relaxed) and are not counted as attention. */
export function isPureSafetyOverlap(e:Entry|undefined,x:Pick<Issue,'kind'|'safety'|'line_ids'>,live:ReadonlyMap<string,RuleLine>):boolean{
  if(x.kind!=='both')return false;
  if(e?.safety&&!e.mixed_safety)return true;
  if(!e?.mixed_safety&&x.safety)return true;
  if(e?.mixed_safety&&(x.line_ids||[]).length>0)return x.line_ids.every(id=>{const l=live.get(id);return !!l&&setsSafety(e,l);});
  return false;
}
const lineMap=(e:Entry)=>new Map(linesOf(e).map(l=>[l.id,l]));
/** Whether a catalogue attention item is actionable from the Rules list (excludes pure safety overlaps and unreachable items). */
export function isActionableIssue(x:Issue,byId:ReadonlyMap<string,Entry>,day:string,effective:(l:RuleLine)=>string=l=>effectiveOf(l,day),linesById:(e:Entry)=>ReadonlyMap<string,RuleLine>=lineMap):boolean{
  const e=byId.get(x.catalogue_id);
  if(!e||!e.rule||!isOn(e))return false;
  if(x.rule_id&&String(e.rule.id)!==String(x.rule_id))return false;
  const live=linesById(e);
  const ids=x.line_ids||[];
  if(ids.length&&ids.some(id=>!live.has(id)))return false;
  if(x.kind==='both'){
    if(isPureSafetyOverlap(e,x,live))return false;
    if(x.people===0)return false;
    if(ids.some(id=>effective(live.get(id)!)!=='active'||e.reach?.[id]===0))return false;
  }
  return true;
}
/** Filter catalogue attention items down to actionable unacknowledged items usable from the Rules list. */
export function actionableIssues(data:Pick<Catalogue,'entries'|'attention'|'day'>,opts:{includeAcknowledged?:boolean;applied?:ReadonlySet<string>;effective?:(l:RuleLine)=>string}={}):Issue[]{
  const byId=new Map(data.entries.map(e=>[e.id,e]));
  const eff=opts.effective??((l:RuleLine)=>effectiveOf(l,data.day));
  // Each rule's lines by id once, however many issues name them.
  const maps=new Map<Entry,ReadonlyMap<string,RuleLine>>(),lines=(e:Entry)=>{let m=maps.get(e);if(!m)maps.set(e,m=lineMap(e));return m;};
  return (data.attention||[]).filter(x=>(opts.includeAcknowledged||!x.acknowledged)&&(!opts.applied||!opts.applied.has(x.id))&&isActionableIssue(x,byId,data.day,eff,lines));
}
/** Unique lines across actionable attention issues (an issue with no line ids counts as one). */
export const attentionLineCount=(list:readonly Issue[]):number=>new Set(list.flatMap(x=>x.line_ids||[])).size+list.filter(x=>!(x.line_ids||[]).length).length;
/** Whether one line overlap record represents an actionable overlap for the Rules list. */
export function isActionableOverlap(e:Entry,line:RuleLine,overlap:{line_id:string;people:number;winner:string|null},live:ReadonlyMap<string,RuleLine>,day:string,effective:(l:RuleLine)=>string=l=>effectiveOf(l,day)):boolean{
  if(overlap.winner!=null||overlap.people<=0)return false;
  if(e.safety&&!e.mixed_safety)return false;
  const other=live.get(overlap.line_id);
  if(!other)return false;
  if(effective(line)!=='active'||effective(other)!=='active')return false;
  if(e.mixed_safety&&setsSafety(e,line)&&setsSafety(e,other))return false;
  return true;
}

type Shown={e:Entry;lines:{line:RuleLine;n:number}[];hit:boolean};
/** A rule with the lines the view lists; `hit`: only lines a search or filter matched. */
export type ShownRule=Shown;
export type RuleGroup={id:string;name:string;letter?:string;rows:Shown[]};
/** One choice an issue offers, in words; `recommended`: the server's own advice. */
export type IssueChoice={label:string;recommended:boolean;/** It stages a change (else it opens or acknowledges). */stages:boolean;run:()=>void};
/** The Rules collection as the new Rules page (wb_rules.ts) reads it: what the view lists and every action on it. */
export interface RuleList{data:Catalogue;all:Entry[];names:Namer;canEdit:boolean;captured:boolean;
  shown:()=>Shown[];groups:(rows:Shown[])=>RuleGroup[];lines:(e:Entry)=>readonly RuleLine[];levels:(e:Entry)=>(string|null)[];older:()=>Row[];kept:()=>Row[];effect:(p:Row)=>string;openOlder:(p:Row)=>void;openKept:(p:Row)=>void;
  on:(e:Entry)=>boolean;safe:(e:Entry)=>boolean;fault:(e:Entry)=>string;unexplained:(e:Entry)=>boolean;sentence:(e:Entry)=>string;changes:(e:Entry)=>number;totalChanges:()=>number;
  issues:()=>Issue[];kindOf:(x:Issue)=>typeof KINDS[string];what:(x:Issue)=>string;choices:(x:Issue)=>IssueChoice[];acknowledge:(list:Issue[])=>void;attention:()=>number;acknowledged:()=>number;waiting:()=>number;
  /** Rules (of one entry, or all) that do not do what they say, which is no finding of a line. */notices:(e?:Entry)=>number;/** The rules the open findings view lists, after its search and filter. */found:()=>Entry[];
  conflicts:(e:Entry)=>{sentence:string;others:Entry[];/** The server's line numbers. */lines:{id:string;n:number}[]}[];turn:(e:Entry,on:boolean)=>boolean;held:(e:Entry)=>string;properties:()=>Record<string,[string,string[],string]>;/** What the search can look in, and what lines may be sorted by. */search:typeof LINE_SEARCH;lineSorts:string[];
  /** A box that ticks rules for the selection bar; the ticks are one set wherever they are made. */box:(label:string,rules:Entry[],/** A group's box: it picks lines only, never a rule without any. */group?:boolean)=>HTMLElement;unselect:()=>void;/** Every rule the page lists before its search and filter, older kinds included. */total:()=>number;
  /** Today's list and its parts (the Table layout and the issue list), its counts, and the captured-rules choice. */
  body:HTMLElement;key:HTMLElement;bar:HTMLElement;count:HTMLElement;source:()=>HTMLElement|'';redraw:()=>void;/** The header's and footer's counts, after a change to a draft. */paint:()=>void}
export interface RuleBenchList{/** The open view as the list reads it; the page owns and keeps it. */state:()=>State;/** Its open rules, wrapped columns or widths may have changed. */keep:()=>void;/** The rules whose changes were just discarded. */discarded:(rules:Entry[])=>void;
  /** The saved views, for Print or export, and one of them (null: the open one). */views:()=>Promise<{id:string;name:string}[]>;view:(id:string|null)=>{name:string;state:State}|undefined;
  /** The list is ready: the page's content. */place:(list:RuleList)=>HTMLElement;/** Opens a rule in place; false: the address is another page's. */go:(view:string)=>boolean;open:(mode:Mode,filters:Record<string,string[]>)=>void;
  /** The list, or a rule's draft, changed outside the open rule. */drawn:()=>void;/** Whether today's list or issue table is on screen. */listed:()=>boolean;/** How many findings these issues are on the page. */tally:(list:Issue[])=>number;/** What a rule has to settle, in words. */settle:(e:Entry)=>string;/** The view's own order and hidden groups. */arrange:(groups:RuleGroup[])=>RuleGroup[];/** Why the open rule's changes cannot be proposed yet; '' when they can. */held:()=>string;/** Beside the page's actions, and in its footer. */header:(waiting:number,/** Some of them wait for this person. */mine:boolean)=>(Node|string)[];footer:()=>(Node|string)[];/** The rules that changed, about to be proposed; the open rule proposes itself, or null. */propose:(changed:Entry[])=>Promise<void>|null}

/** The Rules list's saved views (one shared read per session, table_view.ts fetchViews). */
export const ruleTreeViews=()=>fetchViews<Saved>('rule-tree');
/** `byQuestion`: the server's department projection (GET /api/rules-explained?group_by=question): the questions A–F in
 *  its order, one sentence per rule and the conflicts; null while that route is not served. */
export function rulesDatabase(ctx:Context,target:HTMLElement,data:Catalogue,o:Options,canEdit:boolean,refresh:()=>Promise<void>,byQuestion:DepartmentRules|null=null,
    sourceControl?:()=>HTMLElement|'',sourceLabel?:string){
  const captured=data.source?.kind==='snapshot';
  const openTag=captured?undefined:o.openTag;
  const ruleView=(e:Entry)=>captured?{on:isOn(e),lines:linesOf(e)}:draftView(e);
  // Asked for every line (its strength), so counted once per rule until a draft changes.
  const counted=new Map<Entry,number>();let countedAt=-1;
  const ruleChanges=(e:Entry)=>{if(captured)return 0;if(countedAt!==draftVersion()){counted.clear();countedAt=draftVersion();}
    let n=counted.get(e);if(n===undefined)counted.set(e,n=changesOf(e));return n;};
  const appliedOf=(e:Entry)=>captured||ruleChanges(e)?undefined:e.applied_strengths;
  const store=`${STORE}.${ctx.me.identity_id}.${ctx.me.department.id}`;
  if(treeSession!==sessionKey()||treeStore!==store){state=null;viewId='';preset='';treePosition=null;issueHeights.clear();applied.clear();treeSession=sessionKey();treeStore=store;}
  if(!state){const {viewId:id='',...kept}=read<State&{viewId?:string}>(store,{...DEFAULT,filters:{}});
    // Question became the default grouping (Why panel v2): a device that kept the old default (Family) moves to it once
    // (a missing grouping already reads the new default); widths, wraps and the rest stay, and a grouping chosen since is kept.
    if(!kept.question_default){if(kept.group==='family')kept.group='question';kept.question_default=true;write(store,{...kept,viewId:id});}state={...kept,conditions:kept.conditions||null,then_sort:kept.then_sort||[],widths:kept.widths||{}};viewId=id;}
  const bench=o.bench?.list,s=bench?bench.state():state as State;
  const linked=bench?null:new URLSearchParams(location.hash.split('?')[1]||'').get('status'),openWaiting=linked==='waiting';
  if(openWaiting){viewId='';preset='';s.mode='rules';s.filters={state:[WAITING]};s.conditions=null;write(store,{...s,viewId});}
  const openAttention=linked==='attention';
  if(openAttention){viewId='';preset='';s.mode='attention';s.filters={};s.conditions=null;s.group='kind';write(store,{...s,viewId});}
  const clearWaitingQuery=()=>{if(['waiting','attention'].includes(new URLSearchParams(location.hash.split('?')[1]||'').get('status')||''))writeAddress('#rules');};
  // By question needs the projection; when its read failed (rule_catalogue.ts says so) the list groups by family.
  const grouping=(v:State=s)=>v.group==='question'&&!byQuestion?'family':v.group;
  // A rule's summary by its catalogue entry: the first the server lists (its order), never a wording of our own.
  const summaries=new Map<string,RuleSummary>();for(const r of byQuestion?.rules??[])if(r.catalogue_id&&(!summaries.has(r.catalogue_id)||r.unexplained))summaries.set(r.catalogue_id,r);  // an unexplained row is never hidden by an explained twin (DL-037)
  const questionOf=(e:Entry,v:State=s)=>grouping(v)==='question'?summaries.get(e.id):undefined;
  // The catalogue entry says it; only a rule mixing safety and other kinds needs the server's line-aware answer.
  const safe=(e:Entry)=>e.mixed_safety?!!summaries.get(e.id)?.safety:!!e.safety;
  // DL-037: a fact about the rules, said in every grouping.
  const unexplainedCount=()=>[...summaries.values()].filter(r=>r.unexplained).length;
  // An empty row would read Off below the sentence that names the rule of that name.
  const unlisted=unlistedRules(ctx,data),unlistedNames=new Set(unlisted.map(unlistedName));
  const names=namer(ctx),all=unlisted.length?data.entries.filter(e=>e.rule||e.proposed||!unlistedNames.has(e.name)):data.entries,byId=new Map(all.map(e=>[e.id,e])),families=new Map(data.families.map(f=>[f.id,f.name]));
  // Catalogue v2 defaults to current lines; retained empty/off/ended data is available in the collection filter.
  const validity=new Map(captured?all.flatMap(e=>Object.entries(e.line_validity||{})):[]);
  if(!captured)learnRunOut(data.rule_notices,data.entries);
  const effective=(l:RuleLine)=>validity.get(l.id)?.effective??effectiveOf(l,data.day);
  const v2=data.catalogue_version===2,ended=(l:RuleLine)=>v2&&effective(l)==='ended'&&!staysListed(l);
  // Read through draftView (no copy of every line per question): the list asks these several times per rule per draw.
  const availability=(e:Entry)=>!ruleView(e).lines.length?'Empty':!isOn(e)?'Off':ruleView(e).lines.every(ended)?'Ended only':'In use';
  const current=(e:Entry)=>!v2||!!e.proposed||ruleChanges(e)>0||isOn(e)&&ruleView(e).lines.some(l=>!ended(l));
  // the list has no columns; a saved view's column settings (wrap, hidden, order, widths) load and are ignored.
  // Line facets stay in Filter and line sorts in Sort.
  const everyDay=daysText({numbers:{}} as unknown as RuleLine);  // a line on every day, all day: no When words
  const g=groupings(ctx,names,data.day);
  const LINE_FACETS:Record<string,[string,(l:RuleLine,e:Entry)=>string|string[]]>={who:['Who',l=>g.kind(l)],
    where:['Where',l=>g.of(l.where,['service_ids','location_ids','assignment_type_ids'],'All clinics')],numbers:['Numbers',(l,e)=>levelOf(l,appliedOf(e)?.[l.id])],
    days:['Days',l=>daysText(l)],valid:['Valid',l=>validFacets(l,data.day,effective(l))],
    ...(v2?{measure:['Measure',l=>measureText(l)||'No measure'],period:['Period',l=>periodText(l)||'No period']} as Record<string,[string,(l:RuleLine)=>string]>:{})};
  const LINE_SORT_LABELS:[string,string][]=[['where','Where'],...(v2?[['measure','Measure'],['period','Period']] as [string,string][]:[]),['numbers','Numbers'],['days','Days'],['valid','Valid']];
  const LINE_SORT:Record<string,(e:Entry,l:RuleLine)=>string>={name:(_,l)=>treeText(l.who,names,'Everyone'),where:(_,l)=>treeText(l.where,names,'All clinics'),
    numbers:(e,l)=>numbersText(l,e.inherited?.[l.id],appliesWord(e),'',appliedOf(e)?.[l.id]),days:(_,l)=>(l.weekdays||[0,1,2,3,4,5,6]).join(),valid:(_,l)=>l.ends_on||'9999',measure:(_,l)=>measureText(l),period:(_,l)=>periodText(l)};
  const facetValues=(k:string)=>[...new Set(all.flatMap(e=>lines(e).flatMap(l=>[LINE_FACETS[k][1](l,e)].flat())))].sort((a,b)=>a.localeCompare(b,undefined,{numeric:true}));
  /** The Rules collection's properties, defined once (keys: the contract's `rule-tree` table): [name, values, group].
   *  The Filter offers them, and `shown()` evaluates the tree over them: a rule's
   *  own values, and each line's for the Lines ones (a rule shows with the lines that match). */
  let propsVer=-1;
  const propsCache:Partial<Record<'rules'|'attention',Record<string,[string,string[],string]>>>={};
  const properties=(attention:boolean):Record<string,[string,string[],string]>=>{
    const ver=draftVersion();
    if(ver!==propsVer){propsVer=ver;delete propsCache.rules;delete propsCache.attention;}
    const slot=attention?'attention':'rules';
    const cached=propsCache[slot];if(cached)return cached;
    const all:Record<string,[string,string[],string]>=attention?{kind:['Issue',Object.keys(KINDS).map(k=>KINDS[k].label),'Issue'],rule:['Rule',[...new Set([...actionableAll.map(x=>byId.get(x.catalogue_id)?.name||''),...(bench?[...byId.values()].filter(e=>noticeCount(e)).map(e=>e.name):[])])],'Issue']}
      :{state:['Rule state',['On','Off',WAITING,'Changed'],'Rule'],family:['Family',data.families.map(f=>f.name),'Rule'],issue:['Checks',['Overlaps',`Ends within ${RULE_ENDING_DAYS} days`,'Needs attention'],'Rule'],
        ...(v2?{availability:['Availability',['In use','Empty','Off','Ended only'],'Rule'] as [string,string[],string]}:{}),
        ...Object.fromEntries(Object.entries(LINE_FACETS).map(([k,[label]])=>[k,[`Lines: ${label}`,facetValues(k),'Lines']]))};
    return propsCache[slot]=Object.fromEntries(Object.entries(all).filter(([k])=>k in RULE_TREE));};
  const tree=(v:State=s)=>joinFilter(v.filters,v.conditions);
  const choice=()=>'multiple_choice' as const;
  const save=()=>{if(bench)bench.keep();else write(store,{...s,viewId});};
  if(!captured)for(const id of [...applied]){const e=all.find(x=>x.rule?.id===id.split(':')[1]);if(!e||!changesOf(e))applied.delete(id);}
  const liveByRule=new Map(all.map(e=>[e.id,new Map(linesOf(e).map(l=>[l.id,l]))]));
  const actionableAll=actionableIssues(data,{includeAcknowledged:true,effective});
  const issues=()=>actionableAll.filter(x=>!x.acknowledged&&(captured||!applied.has(x.id))),acked=actionableAll.filter(x=>x.acknowledged);
  const attentionCount=attentionLineCount;
  /** Stored rules that do not do what they say (rule_notices.ts), of one entry or all; a limit the app ends is an issue of its own. */
  const noticesOf=(e?:Entry)=>{const own=e&&new Set([e.rule,e.proposed,...e.also_in_force||[]].map(r=>r?.id));return (data.rule_notices||[]).filter(n=>!runsOut(n)&&(!own||own.has(n.rule_id)));};
  const noticeCount=(e?:Entry)=>new Set(noticesOf(e).map(n=>n.rule_id)).size;
  /** One number for actionable items needing attention, matching the Needs attention view. */
  const attentionTotal=()=>attentionCount(issues())+noticeCount();
  /** How many issues these are to the reader: on the new page the same one at several clinics is one. */
  const countOf=(list:Issue[])=>bench?bench.tally(list):list.length;
  /** Acknowledge issues for everyone (or take that back), with Undo; the page reads them again from the server. */
  async function ack(list:Issue[],on:boolean,note=''){
    if(!list.length)return false;
    // Optimistic: the rows read as saving at once; a refusal puts them back with "Couldn't save · Retry" (a changed
    // issue, 409: the page reads what stands now, no Retry).
    const cells=()=>list.map(x=>document.querySelector(`tr[data-issue="${x.id}"] td:last-child`)).filter((c):c is Element=>!!c);
    const send=async(acknowledging:boolean,text:string,restoreNotes=false)=>{
      cells().forEach(c=>c.replaceChildren(savingMark(acknowledging?'Acknowledging':'Taking back')));
      let failed:unknown=null,done=0;
      const groups=new Map<string,Issue[]>();
      for(const x of list){const note=restoreNotes?x.acknowledged?.note||'':text;groups.set(note,[...(groups.get(note)||[]),x]);}
      try{for(const [note,items] of groups){await command(acknowledging?'rule.acknowledge':'rule.unacknowledge',{fingerprints:items.map(x=>x.fingerprint),note});done+=items.length;}return true;}
      catch(err){failed=err;notify(`${done?`${done} of ${list.length} restored. `:''}${(err as Error).message}`,'error',undefined,err);return false;}
      finally{picked.clear();await refresh();
        if(failed)cells().forEach(c=>c.replaceChildren(failedMark(conflict(failed)?undefined:()=>void send(acknowledging,text,restoreNotes))));}};
    if(!await send(on,note))return false;
    notify(on?`${plural(countOf(list),'issue')} acknowledged for everyone.`:`${plural(countOf(list),'acknowledgement')} taken back.`,'success',{label:'Undo',run:()=>void send(!on,'',!on)});
    return true;
  }
  /** Ask for a note (required when keeping overlapping lines), then acknowledge. */
  const acknowledge=(list:Issue[])=>{
    const hasOverlap=list.some(x=>x.kind==='both'||x.kind==='duplicate');
    if(hasOverlap&&list.length===1&&list[0].kind==='both'){
      confirmAction('Keep both lines','Give a reason to keep both overlapping lines. Everyone who opens Rules sees it, with your name and reason, until their lines change. The rules and rota checks do not change.',
        async reason=>{await ack(list,true,reason);},'Keep both',undefined,false);
      return;
    }
    confirmAction(`Acknowledge ${plural(countOf(list),'issue')}`,hasOverlap
      ?'Give a reason to keep overlapping lines. Everyone who opens Rules sees them as acknowledged, with your name and reason, until their lines change. The rules and rota checks do not change.'
      :'Everyone who opens Rules sees them as acknowledged, with your name and note, until their lines change. The rules and rota checks do not change.',
      async reason=>{await ack(list,true,!hasOverlap&&reason===routineReason('')?'':reason);},'Acknowledge',undefined,!hasOverlap);
  };
  const selected=new Set<string>(),picked=new Set<string>();  // rules mode: 'l:'+line / 'r:'+rule; attention mode: issue ids
  // A rule with a bulk proposal on its way reads only until it is in (rule_catalogue.ts rulePage does the same).
  const editable=(e:Entry)=>canEdit&&!e.proposed&&!ruleProposing(ruleKey(e));
  const ruleSelectWhy=(e:Entry)=>!canEdit||editable(e)?'':ruleProposing(ruleKey(e))?`A change to ${e.name} is being proposed.`:`${e.name} already has a change waiting for approval.`;
  const linesSelectWhy=(rows:Shown[],keys=lineLeaves(rows))=>{
    if(keys.length)return '';
    if(rows.length&&rows.every(x=>!!x.e.proposed))return 'Every rule here already has a change waiting for approval.';
    if(rows.length&&rows.every(x=>ruleProposing(ruleKey(x.e))))return 'Every rule here has a change being proposed.';
    if(rows.length&&rows.every(x=>!editable(x.e)))return 'Every rule here already has a pending change.';
    return 'No editable lines to select.';
  };
  if(!captured&&all.some(e=>ruleProposing(ruleKey(e))))redrawWhenSettled(target,refresh);
  // A search or filter hides a tick without losing it: what it hides is neither counted nor changed until it shows again.
  let visible=new Set<string>();
  const leavesOf=(groups:RuleGroup[])=>new Set(groups.flatMap(g=>g.rows.flatMap(shownLeaves)));
  const isPicked=(k:string)=>selected.has(k)&&visible.has(k);
  const lines=(e:Entry)=>ruleView(e).lines;
  const leaves=(e:Entry)=>{const l=lines(e);return l.length?l.map(x=>'l:'+x.id):['r:'+e.id];};
  const totalChanges=()=>all.reduce((n,e)=>n+ruleChanges(e),0);
  if(!captured)o.setLeave?.(()=>{const n=totalChanges();return n>0&&`${plural(n,'change')} not yet proposed. Propose ${n===1?'it':'them'}, or leave again (they are kept here until you discard them).`;});
  const go=(view:string)=>{if(bench?.go(view))return;o.setLeave?.(null);o.navigate(view);};

  // ---- Header: Which rule applies?, Discard and Propose N changes ----
  // The button waits for the work (busy while the check runs) and reports what stops it: never a silent press.
  const proposeBtn=proposeButton(()=>proposeAll());proposeBtn.dataset.busy='Checking…';
  const discardBtn=armed(button('Discard changes',()=>{const gone=changedRules(all);for(const e of gone)discardDraft(e.id);applied.clear();bench?.discarded(gone);redraw();},'secondary'),'Discard all?');
  const context=captured?capturedRulesContext(ctx,data):otherRulesContext(ctx,keptRules(ctx),o,refresh);
  const pendingExceptions=(ctx.catalogues.exceptions||[]).filter(r=>r.status==='proposed').length;
  // How many are shown (E13: one place, the footer, as on every list); the totals follow it.
  const status=el('span',{class:'footer-total'}),count=el('span',{class:'dt-count muted',role:'status'});
  const body=el('div',{class:'rt-body'}),bar=selectionBar({label:'Selected rules and lines'});
  const holder=el('div',{class:'rt'}),marks=ruleViewKey(true),keyRoot=marks.watch(body);  // the key after the list it explains
  const wrapKeys=()=>ISSUE_COLS.map(c=>c.key);  // only Needs attention is a table
  const allWrapped=()=>wrapKeys().every(key=>s.wrap.includes(key));
  const setWrapped=(key:string,on:boolean)=>{s.wrap=s.wrap.filter(k=>k!==key);if(on)s.wrap.push(key);changed();};
  const setWrapAll=(on:boolean)=>{const keys=wrapKeys();s.wrap=s.wrap.filter(k=>!keys.includes(k));if(on)s.wrap.push(...keys);changed();};
  const simplify=captured?null:simplifyButton(ctx,refresh,o);
  const print=(views:{id:string;name:string}[])=>exportRules({ctx,data,names,byQuestion,views,scope,sourceLabel});
  // Add, Discard and Propose stay buttons; the rest is one ⋯ menu that says what waits (RUL-02). Older department rules
  // and their pending proposals keep their own panels there (legacy compatibility until a governed conversion); the
  // proposals are rows of Waiting for approval too, counted from the same list.
  const older=captured?[]:olderPending(ctx),otherPending=older.length;
  target.append(sectionHead('Rules','',
    moreActions('More rule actions',[...(!captured&&o.whichRule?[compact(formButton('Which rule applies?',o.whichRule,'secondary'),'directory')]:[]),
      // Print or export (rules_pack.ts): the rules this view (or a saved one) lists, as in force, on paper or in plain words.
      compact(button('Print or export…',()=>bench?void bench.views().then(print):print(saved.map(v=>({id:v.id,name:v.name}))),'secondary'),'printer'),
      context,
      ...(!captured&&o.staffing?[compact(button('Duty staffing approvals',o.staffing,'secondary'),'clock')]:[]),
      ...(!captured&&o.exceptions?[compact(button(pendingExceptions?`Exceptions (${pendingExceptions} pending)`:'Exceptions',o.exceptions,'secondary'),'shield')]:[]),
      simplify||''],(!captured&&o.exceptions?pendingExceptions:0)+(context?otherPending:0)),
    ...(bench?.header(captured?0:waitingCount(all,older),ctx.permits(CAPABILITY.APPROVER)&&[...all.flatMap(e=>e.proposed?[e.proposed as Row]:[]),...older].some(p=>mayDecide(ctx.me,'rule.activate',p.created_by===ctx.me.identity_id)))||[]),...(canEdit&&v2?[addRule()]:[]),...(canEdit?[discardBtn,proposeBtn]:[])),
    ...(captured?[]:[...movedNotes(all,names,()=>void refresh()),unlistedNote(ctx,unlisted,o),bench&&simplify?.line()||'']),holder,footerStatus(...(bench?.footer()||[]),bench&&unexplainedCount()?el('span',{class:'muted'},TERMS.rulesUnexplained(unexplainedCount())):'',count,status));
  /** + Add rule: a type not in use opens on its own page, starting from its first line. Names only (a description cut to
   *  "How many people …" in the narrow picker said nothing); the description still finds it in the search. */
  function addRule(){const b:HTMLButtonElement=formButton('Add rule',()=>openPicker(b,b.parentElement!,{label:'Add rule',multiple:false,selected:new Set(),
    choices:all.filter(e=>!current(e)).map(e=>({value:e.id,label:e.name,group:COMMON.includes(e.id)?'Common first rules':families.get(e.family)||e.family,keywords:e.description}))
      .sort((a,b)=>Number(b.group==='Common first rules')-Number(a.group==='Common first rules')),onPick:id=>go('rules/'+id)}),'secondary');return b;}
  let saved:SavedView<Saved>[]=[],viewsError:unknown=null;
  const loadSaved=()=>{void readViews<Saved>('rule-tree',saved).then(outcome=>{
    if(outcome.status==='unavailable'){viewsError=outcome.error;toolbar.sync();return;}
    viewsError=null;saved=outcome.data;const open=openWaiting||openAttention?undefined:openingView('rule-tree',saved);
    if(open!==undefined&&((open?.id||'')!==viewId||!open&&!!preset)){viewId=open?.id||'';preset='';Object.assign(s,open?stateOf(open.definition):{...DEFAULT,filters:{},then_sort:[]});save();rebuild();return;}
    if(viewId&&!saved.some(x=>x.id===viewId)){viewId='';save();}toolbar.sync();
  }).catch(e=>{if(!sessionChanged(e))throw e;});};
  if(!bench)loadSaved();
  // Built once every helper below it is defined (its warn reads attentionNow at once): see the end of this function.
  let toolbar:{root:HTMLElement;sync:()=>void;shown:(count:number,of:number,noun:[string,string])=>void};
  function redraw(){draw();paint();bench?.drawn();}
  const RECENT_DAYS=30;
  const recentCutoff=new Date(Date.parse(data.day+'T12:00:00Z')-RECENT_DAYS*86400000).toISOString().slice(0,10);
  const isAdvisoryOrTargetLine=(e:Entry,l:RuleLine)=>{const lvl=levelOf(l,appliedOf(e)?.[l.id]);
    return lvl.startsWith('Advisory')||l.numbers?.target?.value!=null;};
  const isSelfApprovedOrRecent=(r:Row|null|undefined)=>!!r&&(r.self_approved===true||(!!r.approved_by&&r.approved_by===r.created_by)||String(r.updated_at||r.created_at||'').slice(0,10)>=recentCutoff);
  const presetMatch=(e:Entry,p:string):boolean=>{
    if(!isOn(e)||!current(e))return false;
    if(p==='Mandatory safety rules')return safe(e);
    if(p==='Advisory and cover targets')return lines(e).some(l=>!ended(l)&&isAdvisoryOrTargetLine(e,l));
    if(p==='Self-approved and recently changed')return isSelfApprovedOrRecent(e.rule);
    return true;
  };
  const openPreset=(name:string)=>{clearWaitingQuery();viewId='';preset=name;s.mode='rules';s.filters={};s.conditions=null;s.group=DEFAULT.group;selected.clear();picked.clear();rebuild();};
  const presetsOf=(v:State):string[]=>bench?v.presets||[]:v===s&&!viewId&&preset?[preset]:[],presetOf=(v:State)=>presetsOf(v).join(', ');
  /** The toolbar for the view shown (Rules or Needs attention have their own filters, groups and sorts). */
  function build(){
    if(bench){holder.replaceChildren(bench.place(list()));return {root:holder,sync:()=>undefined,shown:()=>undefined};}
    const attention=s.mode!=='rules';
    // The counts are read only when the list of views opens; which view is on is asked several times per draw.
    const builtins=()=>[{label:'All rules',get count(){return all.filter(current).length;},on:!viewId&&!preset&&!attention&&!s.filters.state?.length,apply:()=>open('rules',{})},
      {label:'Needs attention',get count(){return attentionTotal();},on:!viewId&&!preset&&s.mode==='attention',apply:()=>open('attention',{})},
      {label:'Acknowledged',get count(){return acked.length;},on:!viewId&&!preset&&s.mode==='acknowledged',apply:()=>open('acknowledged',{})},
      {label:WAITING,get count(){return waitingCount(all,older);},on:!viewId&&!preset&&!attention&&s.filters.state?.join()===WAITING,apply:()=>open('rules',{state:[WAITING]})},
      ...(['Mandatory safety rules','Advisory and cover targets','Self-approved and recently changed'] as const).map(label=>({
        label,get count(){return all.filter(e=>presetMatch(e,label)).length;},on:!viewId&&preset===label,apply:()=>openPreset(label)}))];
    const on=()=>builtins().find(b=>b.on);
    const facets=properties(attention);
    const t=collectionToolbar({label:'Rules',key:'rule-tree',
      saved:{name:()=>saved.find(x=>x.id===viewId)?.name||(on()&&on()!.label!=='All rules'?on()!.label:''),defaultName:()=>on()?.label||'Custom view',
        // What needs attention stays on the button in any view, one click from its list (DESIGN: built-in views).
        // In lines, as the rule's own badge and the footer say (attentionWords): one unit for one list.
        // DL-037: rules the explainer could not word are said once here too, beside what needs attention.
        warn:()=>[!attention&&issues().length?attentionNow():'',unexplainedCount()?TERMS.rulesUnexplained(unexplainedCount()):''].filter(Boolean).join(' · '),dirty:()=>{const a=saved.find(x=>x.id===viewId);return !!a&&dirty(a.definition);},
        unavailable:()=>viewsError?{error:viewsError,retry:loadSaved}:null,
        items:close=>savedViewItems<Saved>({key:'rule-tree',noun:'rules',saved,activeId:viewId,current:definition,dirty,
          builtins:builtins(),close,apply:v=>{clearWaitingQuery();viewId=v?.id||'';preset='';Object.assign(s,v?stateOf(v.definition):{...DEFAULT,filters:{},then_sort:[]});rebuild();},done:(next,id)=>{saved=next;viewsError=null;viewId=id;if(id)preset='';save();t.sync();},reset:()=>{clearWaitingQuery();preset='';Object.assign(s,{...DEFAULT,filters:{},then_sort:[],mode:s.mode});rebuild();}})},
      // Drawn once typing pauses (one letter used to draw nearly every line); Enter searches at once.
      search:{value:s.q,label:attention?'Search issues':'Search rules',placeholder:'Rule, clinic or #tag',wait:200,onInput:q=>{cancelHydrate();s.q=q;},apply:()=>{draw();toolbar.sync();},
        // Own text: a rule's name and its lines' numbers, days and notes; related: the people, programmes, tags and
        // clinics its lines name (a picked one by id). Never who a rule binds: Which rule applies answers that.
        options:{value:()=>s.search_options,set:o=>{s.search_options=o;save();},can:LINE_SEARCH}},
      // The shared Filter (+ Add filter rule, And / Or, groups) over the Rules collection's properties.
      filter:conditionFilter({label:k=>facets[k]?.[0]||k,
        fields:()=>Object.entries(facets).map(([key,[label,values,group]])=>({key,label,group,kind:'multiple_choice' as const,choices:values.filter(Boolean).map(x=>({value:x,label:x}))})),
        get:()=>({filters:s.filters,conditions:s.conditions}),set:n=>{s.filters=n.filters;s.conditions=n.conditions;changed();},
        // The view's own filter (a saved view's, or Waiting for approval's): not counted, and Show all keeps it.
        baseline:()=>{const a=saved.find(x=>x.id===viewId);return a?{filters:a.definition.filters||{},conditions:a.definition.conditions||null}:{filters:on()?.label===WAITING?{state:[WAITING]}:{},conditions:null};}}),
      group:{options:attention?[{key:'kind',label:'Issue'}]:[...(byQuestion?[{key:'question',label:'Question'}]:[]),{key:'family',label:'Family'}],value:()=>attention?(s.group===''?'':'kind'):grouping(),set:k=>{s.group=k||'';changed();}},  // in use = a grouping applied (the shared default), so the phone's Group dot shows it
      sort:attention?undefined:{options:[{key:'name',label:'Name'},{key:'reach',label:'Reach'},{key:'lines',label:'Lines'},
        ...LINE_SORT_LABELS.map(([key,label])=>({key,label:`Lines by ${label.toLowerCase()}`}))],value:()=>s.sort,set:v=>{s.sort=v;s.then_sort=[];changed();},defaultLabel:'Catalogue order',active:()=>!!s.sort,
        then:{value:()=>s.then_sort,set:k=>{s.sort=k[0]||null;s.then_sort=k.slice(1);changed();}}},
      view:{active:()=>attention&&(wrapKeys().some(key=>s.wrap.includes(key))||Object.keys(s.widths).length>0),build:(panel,done)=>{
        const source=sourceControl?.();
        if(source)panel.append(el('div',{class:'dt-pop-label'},'Rules'),source);
        // Rules: one setting, every rule shown open or collapsed, kept as the view's open rules.
        if(!attention){const ids=shown().map(x=>x.e.id),openAll=ids.length>0&&ids.every(id=>s.open.includes(id));
          panel.append(el('div',{class:'dt-pop-label'},'Layout'),segmented<'open'|'collapsed'>('Layout',[['open','Open all rules'],['collapsed','Collapsed']],openAll?'open':'collapsed',v=>{setOpen(ids,v==='open');done();}));return;}
        panel.append(wrapAllColumns(allWrapped(),on=>{setWrapAll(on);done();}));
        if(Object.keys(s.widths).length)panel.append(button('Reset column widths',()=>{s.widths={};save();redraw();toolbar.sync();done();},'ghost small',{class:'dt-reset-widths'}));}}});
    keepFocus(holder,()=>{holder.replaceChildren(t.root,body,keyRoot,bar.root);});
    if(holder.isConnected)closeOrphanPopover();
    return t;
  }
  function definition():Saved{return definitionOf(s);}
  function dirty(d:Saved){return JSON.stringify(definitionOf(stateOf(d)))!==JSON.stringify(definition());}
  function open(mode:Mode,filters:Record<string,string[]>){if(bench){bench.open(mode,filters);return;}clearWaitingQuery();viewId='';preset='';s.mode=mode;s.filters=filters;s.conditions=null;s.group=mode==='rules'?DEFAULT.group:'kind';selected.clear();picked.clear();rebuild();}
  function rebuild(){toolbar=build();redraw();}
  // A printed rule set shows every rule shown opened to its lines, whatever is open on screen: from Print and from the
  // browser's own print (Ctrl+P). The screen's open rules come back afterwards.
  let openOnScreen:string[]|null=null;
  function printOpen(){if(openOnScreen||s.mode!=='rules'||!body.isConnected)return;openOnScreen=s.open;s.open=shown().map(x=>x.e.id);draw();}
  function printDone(){if(!openOnScreen)return;s.open=openOnScreen;openOnScreen=null;draw();}
  printWatch?.abort();printWatch=new AbortController();
  window.addEventListener('beforeprint',printOpen,{signal:printWatch.signal});window.addEventListener('afterprint',printDone,{signal:printWatch.signal});
  /** A view's scope for Print or export (null: the view on screen), read without changing the page: its name, the
   *  rules it lists (Needs attention and Acknowledged: the rules of the issues listed) and its filter and search in words. */
  function scope(id:string|null):RuleScope{
    const own=bench?.view(id),view=own||saved.find(x=>x.id===(id??viewId));
    if(id!==null&&!view)throw new Error('This saved view is no longer available. Choose another view.');
    const v=own?own.state:id===null?s:stateOf((view as SavedView<Saved>).definition),attention=v.mode!=='rules',activePreset=presetOf(v);
    const listed=attention?[]:shown(v),hidden=v.hiddenGroups?.length?everyGroup(listed,v).filter(g=>v.hiddenGroups!.includes(g.id)):[],out=new Set(hidden.flatMap(g=>g.rows));
    const entries=attention?[...new Set(issuesShown(v).list.map(x=>byId.get(x.catalogue_id)!))]:listed.filter(x=>!out.has(x)).map(x=>x.e);
    const name=view?.name||activePreset||(v.mode==='attention'?'Needs attention':v.mode==='acknowledged'?'Acknowledged':v.filters.state?.join()===WAITING?WAITING:v.filters.state?.length?'Custom view':'All rules');
    const facets=properties(attention),condition=tree(v),words=conditionsText(condition,(_,x)=>x,f=>facets[f]?.[0]||f);
    const {ruleSorts,compareLines}=sorting(v);
    return {name,entries,filters:[...(own?presetsOf(v):[]),...(words?[words]:[]),...(v.q.trim()?[`Search: ${v.q.trim()}`]:[]),...(hidden.length?[`Without ${hidden.map(g=>g.name).join(', ')}`]:[])],
      all:!attention&&!activePreset&&!hidden.length&&!condition&&!searching(v),sortRules:!attention&&!!ruleSorts.length,compareLines};
  }
  function changed(){save();draw();toolbar.sync();}

  // ---- Rules: families › rules › lines ----
  /** A line's own words (numbers, days, dates, note) and, apart, each record its who and where name (a person,
   *  programme, #tag, clinic, by name and by id; "except" ones too): never the joined sentence, never who it binds. */
  const ownText=(e:Entry,l:RuleLine)=>[numbersText(l,e.inherited?.[l.id],appliesWord(e)),unitText(e,l,settingsOf(e)),daysText(l),validText(l),displayLineNote(l.note,e.name)];
  const tagIds=new Map((ctx.catalogues.tags||[]).map(t=>[String(t.name).toLowerCase(),String(t.id)]));
  // The rule's own tags (Configuration › Tags, kind policies) relate each of its lines, as the server's policy_lines search
  // does (search.projected_matches _tagged_policies): the version shown (e.rule), never a proposal's or an older one's.
  // The Rules route holds tag_members (app.ts awaits ensureCatalogues, complete or an error), so none is no membership.
  const ruleTags=(e:Entry):Row[]=>e.rule?tagsFor(ctx,'policies',String(e.rule.id)):[];
  const lower=(x:string)=>x.toLocaleLowerCase();
  // Precomputed per-revision search & sort caches: typing in Search never re-runs treeText/numbersText/JSON.stringify/ruleSentence per line.
  let cacheVer=-1;
  const lineOwnCache=new Map<RuleLine,string[]>(),lineLowerCache=new Map<RuleLine,string>(),lineRelCache=new Map<RuleLine,{related:string[];refs:string[]}>(),rankCache=new Map<RuleLine,number>();
  const syncCaches=()=>{const v=draftVersion();if(v!==cacheVer){cacheVer=v;lineOwnCache.clear();lineLowerCache.clear();lineRelCache.clear();rankCache.clear();shownCache=null;}};
  const cachedOwn=(e:Entry,l:RuleLine)=>{syncCaches();let t=lineOwnCache.get(l);if(!t)lineOwnCache.set(l,t=ownText(e,l));return t;};
  const cachedRel=(l:RuleLine)=>{syncCaches();let r=lineRelCache.get(l);if(!r){const named=[...operands(l.who),...operands(l.where)];
    r={related:named.map(x=>names.tag(x.value)?.name??(x.field==='tags'?x.value.replace(/^#/,''):names.label(x.field,x.value))),
      // A tag is named by its id or (older lines) its name: either finds a picked tag.
      refs:named.flatMap(x=>x.field==='tags'?[x.value,tagIds.get(x.value.replace(/^#/,'').toLowerCase())||'']:[x.value])};
    lineRelCache.set(l,r);}return r;};
  const lineRecord=(e:Entry,l:RuleLine,tagged:()=>Row[]):SearchRecord=>({
    own:()=>cachedOwn(e,l),id:l.id,
    related:()=>[...cachedRel(l).related,...tagged().map(t=>t.name)],
    refs:()=>[...cachedRel(l).refs,...tagged().map(t=>t.id)]});
  // Without options the older search: the line's words and who/where as one text, as before.
  const lineText=(e:Entry,l:RuleLine)=>{syncCaches();let s=lineLowerCache.get(l);if(s===undefined)lineLowerCache.set(l,s=lower([treeText(l.who,names,'Everyone'),treeText(l.where,names,'All clinics'),...cachedOwn(e,l)].join(' ')));return s;};
  const entryNameLower=new Map(all.map(e=>[e.id,lower(e.name)]));
  const summaryLower=new Map([...summaries].map(([id,r])=>[id,lower(r.summary_sentence||'')]));
  const keptAll=captured?[]:keptRules(ctx);
  const olderEffectCache=new Map<string,string>(),olderNameLower=new Map<string,string>(),olderEffectLower=new Map<string,string>();
  const effectOfOlder=(p:Row)=>{const id=String(p.id);let s=olderEffectCache.get(id);if(s===undefined)olderEffectCache.set(id,s=olderEffect(ctx,p));return s;};
  const keptSearchText=(p:Row)=>{const id=String(p.id);let n=olderNameLower.get(id);if(n===undefined)olderNameLower.set(id,n=lower(labelOf(p)));
    let e=olderEffectLower.get(id);if(e===undefined)olderEffectLower.set(id,e=lower(effectOfOlder(p)));return [n,e] as const;};
  /** One test of a rule (by its name) or its lines against the search and its options; null when nothing is searched. */
  const searching=(v:State=s)=>{const o=normalSearch(v.search_options);
    if(!o){const q=lower(v.q.trim());return q?{plain:q,name:(text:string|undefined)=>!!text&&lower(text).includes(q),line:(e:Entry,l:RuleLine)=>lineText(e,l).includes(q)}:null;}
    // Each rule's tags are read once per search pass, not once per line.
    const m=recordMatcher(v.q,o),tags=new Map<string,Row[]>(),tagged=(e:Entry)=>()=>{let t=tags.get(e.id);if(!t)tags.set(e.id,t=ruleTags(e));return t;};
    return m?{plain:'',name:(text:string|undefined)=>!!text&&m({own:()=>[text]}),line:(e:Entry,l:RuleLine)=>m(lineRecord(e,l,tagged(e)))}:null;};
  const issuesOf=(e:Entry)=>issues().filter(x=>x.catalogue_id===e.id);
  // What needs attention, counted in lines (RU-02): an overlap is one issue per pair of lines, so 150 person lines read
  // as "146"; the lines involved are what someone acts on. An issue with no line counts as one.
  const attentionWords=(list:Issue[])=>{if(!list.length)return '';const n=attentionCount(list);return `${plural(n,'line')} need${n===1?'s':''} attention`;};
  // The whole catalogue's count strictly reflects the actionable issues shown in Needs attention.
  const attentionNow=()=>attentionWords(issues());
  const hasActionableOverlap=(e:Entry)=>{
    if(e.safety&&!e.mixed_safety)return false;
    const live=liveByRule.get(e.id)||new Map<string,RuleLine>();
    if(e.line_overlaps)return lines(e).some(l=>(e.line_overlaps?.[l.id]||[]).some(ov=>isActionableOverlap(e,l,ov,live,data.day,effective)));
    return e.overlaps>0;
  };
  const facetsOf=(e:Entry)=>({state:[isOn(e)||ruleView(e).on&&lines(e).length?'On':'Off',...(e.proposed?[WAITING]:[]),...(ruleChanges(e)?['Changed']:[])],family:[families.get(e.family)||e.family],availability:[availability(e)],
    issue:[...(hasActionableOverlap(e)?['Overlaps']:[]),...(lines(e).some(l=>{const d=endsIn(l,data.day);return d!==null&&d>=0&&d<=RULE_ENDING_DAYS;})?[`Ends within ${RULE_ENDING_DAYS} days`]:[]),...(issuesOf(e).length||bench&&noticeCount(e)?['Needs attention']:[])]});
  const shownLeaves=(x:Shown)=>!editable(x.e)?[]:x.lines.length?x.lines.map(({line})=>'l:'+line.id):leaves(x.e);
  function sorting(v:State){
    syncCaches();
    const sorts=v.sort?[v.sort,...v.then_sort]:[],lineSorts=sorts.filter(([k])=>k in LINE_SORT),ruleSorts=sorts.filter(([k])=>['name','reach','lines','attention'].includes(k));
    // What a line sorts by, once per line and sort: read per comparison it was most of a long rule's draw.
    const texts=new Map<RuleLine,string[]>();
    const textsOf=(e:Entry,l:RuleLine)=>{let t=texts.get(l);if(!t)texts.set(l,t=lineSorts.map(([k])=>LINE_SORT[k](e,l)));return t;};
    const rankOf=(l:RuleLine)=>{let n=rankCache.get(l);if(n===undefined)rankCache.set(l,n=specificFirst(l));return n;};
    const compareLines=(e:Entry,a:RuleLine,b:RuleLine)=>{
      if(!lineSorts.length)return rankOf(a)-rankOf(b);
      const x=textsOf(e,a),y=textsOf(e,b);
      for(let i=0;i<lineSorts.length;i++){const n=collator.compare(x[i],y[i])*(lineSorts[i][1]==='desc'?-1:1);if(n)return n;}
      return 0;
    };
    return {ruleSorts,compareLines};
  }
  let shownCache:{key:string;rows:Shown[]}|null=null;
  const shownKey=(v:State)=>JSON.stringify([draftVersion(),v.mode,v.q,v.search_options||null,v.filters,v.conditions,v.group,v.sort,v.then_sort,v.presets||null,v===s?preset:'',v===s?viewId:'']);
  function shown(v:State=s):Shown[]{
    syncCaches();
    const cacheKey=v===s?shownKey(v):'';
    if(cacheKey&&shownCache?.key===cacheKey)return shownCache.rows;
    const q=searching(v),out:Shown[]=[],t=tree(v),keys=t?[...new Set(fieldsOf(t))].filter(k=>k in LINE_FACETS):[];
    // Retired data (empty, off, ended) shows once the Filter asks for it.
    const widen=mentions(t,'availability')||mentions(t,'state',['Off'])||mentions(t,'valid',['Ended']),endedToo=mentions(t,'valid',['Ended'])||mentions(t,'availability',['Ended only']);
    // Each sort key in turn: the rule keys order the rules, the line keys the lines within their rule.
    const {ruleSorts,compareLines}=sorting(v),active=presetsOf(v),byQ=grouping(v)==='question';
    for(const e of all){
      if(!active.every(p=>presetMatch(e,p)))continue;
      if(!current(e)&&!widen)continue;
      let f:Record<string,string[]>|undefined;const have=(l?:RuleLine)=>(k:string)=>k in LINE_FACETS?l?[LINE_FACETS[k][1](l,e)].flat():[]:(f??=facetsOf(e) as Record<string,string[]>)[k]||[];  // only a filter asks
      // Filtered by a line's values: the rule shows (open) with its matching lines.
      let ls=lines(e).map((line,n)=>({line,n})).filter(x=>!ended(x.line)||endedToo);
      if(active.includes('Advisory and cover targets'))ls=ls.filter(x=>isAdvisoryOrTargetLine(e,x.line));
      if(active.includes('Mandatory safety rules')&&e.mixed_safety)ls=ls.filter(x=>levelOf(x.line,appliedOf(e)?.[x.line.id])==='Mandatory');
      if(t&&keys.length){ls=ls.filter(x=>holds(t,have(x.line),choice));if(!ls.length&&(lines(e).length||!holds(t,have(),choice)))continue;}
      else if(t&&!holds(t,have(),choice))continue;
      // Unsorted, a rule's lines read most specific first (as on its page): the line that wins comes first.
      ls.sort((a,b)=>compareLines(e,a.line,b.line));
      if(!q){out.push({e,lines:ls,hit:keys.length>0});continue;}
      // A rule's name or, grouped by question, the server's sentence for it (LEAD-UIUX: search matches both).
      const byName=q.plain?(entryNameLower.get(e.id)?.includes(q.plain)||false)||(byQ&&!!summaryLower.get(e.id)?.includes(q.plain)):q.name(e.name)||q.name(questionOf(e,v)?.summary_sentence);
      const hits=byName?ls:ls.filter(x=>q.line(e,x.line));
      if(byName||hits.length)out.push({e,lines:hits,hit:!byName});
    }
    if(ruleSorts.length)out.sort((a,b)=>{for(const [by,dir] of ruleSorts){
      const n=(by==='attention'?issuesOf(a.e).length-issuesOf(b.e).length:by==='name'?a.e.name.localeCompare(b.e.name):by==='reach'?a.e.people-b.e.people:lines(a.e).length-lines(b.e).length)*(dir==='desc'?-1:1);if(n)return n;}return 0;});
    if(cacheKey)shownCache={key:cacheKey,rows:out};
    return out;
  }
  const isOpen=(x:Shown)=>s.open.includes(x.e.id)||x.hit;
  const wrapped=(key:string)=>s.wrap.includes(key)?' dt-wrap':'';
  /** What select-all and a group's box pick: the lines shown (an empty rule is picked by its own box, never by
   *  select-all, so "Rule on" cannot switch on rules with no lines). */
  const lineLeaves=(rows:Shown[])=>rows.flatMap(shownLeaves).filter(k=>k.startsWith('l:'));
  /** The list's head: select every line shown, and open or close every rule (no column headings). */
  function header(every:Shown[]){
    const rows=groupsOf(every).flatMap(g=>g.rows);  // without the groups a view hides
    const keys=lineLeaves(rows),allOpen=rows.length>0&&rows.every(isOpen);
    const toggleAll=el('button',{type:'button',class:'icon-button bare rt-toggle','data-key':'toggle-all','aria-label':'All rules','aria-expanded':String(allOpen),'data-tip':allOpen?'Collapse all':'Expand all'},icon(allOpen?'chevronDown':'chevronRight'));
    toggleAll.addEventListener('click',()=>setOpen(rows.map(x=>x.e.id),!allOpen));
    return el('div',{class:'rt-lhead'},canEdit?box('Select all lines shown',keys,linesSelectWhy(rows,keys)):el('span',{}),toggleAll,el('span',{},'Rule'));
  }
  /** A column's width (Needs attention), kept with the view; undefined: back to its content's. */
  function setWidth(key:string,w:number|undefined){if(w)s.widths={...s.widths,[key]:w};else{const {[key]:_,...rest}=s.widths;s.widths=rest;}save();toolbar.sync();}
  function grip(key:string,label:string){return columnGrip({label:`${label} column`,width:()=>s.widths[key],keep:w=>setWidth(key,w),size:(w,g)=>sizeColumn(g.closest('table')!,key,w)});}
  /** A tri-state box over some leaves (lines, or a rule without lines). */
  // Every box drawn, with the leaves it stands for: a tick updates them in place (a redraw of the whole table per tick
  // cost a second at department scale).
  let boxes:[HTMLInputElement,string[]][]=[],picks:[HTMLElement,Entry][]=[],lastTicked='';
  /** The row a box belongs to: its line, else its rule ('' for a group's box or select-all). */
  const rowOfBox=(b:HTMLElement)=>{const line=b.closest<HTMLElement>('[data-line]'),rule=b.closest<HTMLElement>('[data-rule]');
    return line?'l:'+line.dataset.line:rule?'r:'+rule.dataset.rule:'';};
  /** Shift-click: every line between the last box ticked and this one takes this one's state. A closed rule in between
   *  counts whole, an open one by its own lines (also from its own box to one of them); a box that cannot be ticked is passed over. */
  function tickRange(to:HTMLInputElement){
    const all=[...body.querySelectorAll<HTMLInputElement>('input.bulk-check')],a=all.findIndex(b=>!!lastTicked&&rowOfBox(b)===lastTicked),z=all.indexOf(to);
    if(a<0||z<0)return;
    const keysOf=new Map(boxes),ends=[all[a],to],within=(b:HTMLElement)=>ends.every(x=>b.closest('[data-rule]')!.contains(x));
    for(const b of all.slice(Math.min(a,z),Math.max(a,z)+1)){
      const row=rowOfBox(b);
      if(b.disabled||!row||row.startsWith('r:')&&(!ends.includes(b)||within(b))&&b.closest('[data-rule]')!.querySelector('[data-line]'))continue;
      for(const k of keysOf.get(b)||[])to.checked?selected.add(k):selected.delete(k);
    }
  }
  function box(label:string,keys:string[],why=''){
    const b=el('input',{type:'checkbox',class:'bulk-check','aria-label':label}) as HTMLInputElement;
    setTriState(b,triStateOf(keys.filter(k=>selected.has(k)).length,keys.length));
    b.addEventListener('click',ev=>{if(ev.shiftKey)tickRange(b);lastTicked=rowOfBox(b);});
    b.addEventListener('change',()=>{for(const k of keys)b.checked?selected.add(k):selected.delete(k);syncSelection();});
    boxes.push([b,keys]);
    const wrap=checkTarget(b);
    if(why)disabledWhy(b,why,[],undefined,true);
    return wrap;
  }
  /** The selection changed: each box's tri-state, each rule's "N of M selected" and the bar, without a redraw. */
  function syncSelection(){
    boxes=boxes.filter(([b])=>b.isConnected);picks=picks.filter(([n])=>n.isConnected);
    for(const [b,keys] of boxes)setTriState(b,triStateOf(keys.filter(k=>selected.has(k)).length,keys.length));
    for(const [n,e] of picks){const all=lines(e).length,mine=leaves(e).filter(isPicked).length;n.textContent=mine&&all?`${mine} of ${all} selected`:'';}
    selectionShown();
  }
  function setOpen(ids:string[],on:boolean){s.open=on?[...new Set([...s.open,...ids])]:s.open.filter(id=>!ids.includes(id));
    if(ids.length===1){save();patchRule(ids[0]);toolbar.sync();}else changed();}
  /** One rule drawn again in place (opened, closed, switched): the rest of the list is left as it is. */
  function patchRule(id:string){
    const old=body.querySelector<HTMLElement>(`li.rt-item[data-rule="${CSS.escape(id)}"]`);
    const rows=shown(),x=rows.find(r=>r.e.id===id);
    if(!old||!x||s.mode!=='rules'){draw();return;}
    nearBudget=NEAR_LINES;drawObserver=null;deferLines=false;syncLineBudget=NEAR_LINES;
    visible=leavesOf(groupsOf(rows));
    const focused=document.activeElement as HTMLElement|null,key=focused&&old.contains(focused)?focused.dataset.key||focused.getAttribute('aria-label'):null;
    const next=ruleItem(x,rows);old.replaceWith(next);
    body.querySelector('.rt-lhead')?.replaceWith(header(rows));
    syncSelection();
    if(key)next.querySelector<HTMLElement>(`[data-key="${CSS.escape(key)}"],[aria-label="${CSS.escape(key)}"]`)?.focus({preventScroll:true});
  }
  /** Two rules that can't both hold: the server's sentence, its two line numbers, and Open both (their lines open). */
  function conflictItem(c:NonNullable<DepartmentRules['conflicts']>[number],rows:Shown[]):HTMLElement{
    const ids=rows.filter(r=>r.e.rule?.id&&c.rule_ids.includes(String(r.e.rule.id))).map(r=>r.e.id);
    const refs=c.line_refs;
    return el('li',{class:'rt-conflict','data-conflict':c.conflict_id},
      el('span',{class:'rt-conflict-in'},issueGlyph('error'),el('span',{},c.sentence,c.kind!=='cannot_be_met'&&refs.length===2?` Lines #${refs[0]} and #${refs[1]}.`:''),
        ids.length?button('Open both',()=>setOpen(ids,true),'secondary small'):''));
  }
  // Reach is today's: only an active line matching no one today ("No one") hides its blank-strength candidates.
  // Lines that start later or have ended still have a known strength from applied_strengths; the rule summary uses
  // the exact same condition so rule and line badges always agree.
  const reachesNoOne=(e:Entry,l:RuleLine)=>e.reach[l.id]===0&&effective(l)==='active';
  const lineApplied=(e:Entry,l:RuleLine)=>reachesNoOne(e,l)?undefined:appliedOf(e)?.[l.id];
  // The live read's applied strengths describe the rule in force: a changed draft reads as before until it is checked.
  const levels=(e:Entry,lines:RuleLine[])=>captured?capturedRuleLevels(lines):ruleLevels(e,lines,appliedOf(e),false,l=>reachesNoOne(e,l));
  /** One rule: its catalogue name with what changes what happens (safety, strength, Off, waiting, changes,
   *  attention), over one count line; its lines only when it is opened. Never a sentence about one of its lines. */
  function ruleItem(x:Shown,rows:Shown[]):HTMLElement{
    const e=x.e,d=ruleView(e),ls=d.lines,openNow=isOpen(x),region=`rt-lines-${e.id}`;
    const mine=leaves(e).filter(isPicked).length;
    const toggle=el('button',{type:'button',class:'icon-button bare rt-toggle','data-key':'toggle:'+e.id,'aria-expanded':String(openNow),'aria-controls':region,'aria-label':`${e.name} lines`,'data-tip':'Alt+click: all rules'},icon(openNow?'chevronDown':'chevronRight'));
    toggle.addEventListener('click',ev=>setOpen(ev.altKey?rows.map(r=>r.e.id):[e.id],!openNow));
    const on=d.on&&(!!e.rule||ls.length>0);
    // A reader who cannot change rules reads the fact (On / Off), not a switch they cannot use.
    // A switch that cannot turn says why on hover (a rule waiting for approval, or one with nothing to switch on yet).
    const why=!editable(e)?WAITING:on?'':cannotStart(e);
    const sw=!canEdit?(()=>{const b=badge(on?'On':'Off',on?'ok':'neutral');b.classList.add('rt-state');return b;})():el('input',{type:'checkbox',role:'switch',class:'switch','aria-label':`${e.name} on or off`,checked:on,disabled:!!why,'data-tip':why||undefined}) as HTMLInputElement;
    if(!on)ruleMark(sw,'off');
    if(sw instanceof HTMLInputElement)sw.addEventListener('change',()=>{if(!turn(e,sw.checked))sw.checked=!sw.checked;});
    const picked=el('span',{class:'rt-picked'},mine&&ls.length?`${mine} of ${ls.length} selected`:'');picks.push([picked,e]);
    const changes=ruleChanges(e),att=bench?bench.settle(e):attentionWords(issuesOf(e)),shownLines=x.lines.map(i=>i.line);
    const fault=(data.rule_notices||[]).find(n=>n.rule_id===e.rule?.id&&n.effect in RULE_FAULT);  // the server says one of these at most
    const title=el('div',{class:'rt-title'},
      // The safety lock in every grouping: drawn here, once per rule row, never per grouping path.
      safe(e)?ruleMark(el('span',{class:'rk-lockmark',role:'img','aria-label':TERMS.safetyRuleProtection,'data-tip':TERMS.safetyRuleProtection},icon('lock')),'safety'):'',
      captured?el('strong',{},e.name):button(e.name,()=>go('rules/'+e.id),'',{class:'link-button rt-rule-link'}),
      // Its strength once (one badge when every number agrees, else Mandatory and Advisory): the shared level badges.
      marks.numbers(el('span',{class:'rt-levels'},...levels(e,shownLines).map(v=>levelBadge(v))),false),
      // a rule the explainer can't word says so beside its name, in every grouping; by question in full (its check still applies).
      summaries.get(e.id)?.unexplained?unexplainedLine(questionOf(e)?TERMS.ruleUnexplained:TERMS.ruleUnexplainedShort):'',
      // Off in words too (the switch's colour is never the only signal); a reader's On / Off badge already says it.
      canEdit&&!on?badge('Off','neutral','rt-off'):'',
      // Waiting on someone else is information, not a call to act: info with a clock.
      e.proposed?badge(WAITING,'info','rt-waiting-chip',{icon:'clock','data-rule-mark':'waiting'}):'',changes?badge(plural(changes,'change'),'info'):'',
      fault?badge(`⚠ ${RULE_FAULT[fault.effect]}`,statusTone('attention'),'rt-bare'):'',
      att?badge(`⚠ ${att}`,statusTone('attention'),'rt-att',{as:'button',onclick:()=>{open('attention',{rule:[e.name]});},'data-rule-mark':'attention'}):'',picked);
    const meta=el('div',{class:'rt-meta'},ruleCounts(shownLines,names,data.day,on,effective));
    const item=el('li',{class:'rt-item'+(d.on?'':' is-off'),'data-rule':e.id},
      el('div',{class:'rt-row'},canEdit?box(`Select ${e.name}`,shownLeaves(x),ruleSelectWhy(e)):el('span',{}),toggle,sw,el('div',{class:'rt-main'},title,meta)));
    if(openNow)item.append(linesRegion(x,region,deferLines));
    return marks.stamp(item);
  }
  /** An opened rule's lines: grouped by where (lines with a different where all apply), all clinics first; in each
   *  group the most specific who first (`shown` orders them, or a chosen line sort). Each line: who › when › numbers. */
  function linesRegion(x:Shown,id:string,chunked=false):HTMLElement{
    const e=x.e,ls=ruleView(e).lines,hasChanges=ruleChanges(e)>0,live=hasChanges?new Map(linesOf(e).map(l=>[l.id,JSON.stringify(l)])):null;
    // Inherited labels read this render's snapshot, not a fresh clone of the whole rule for every number.
    const from=sourceWords(()=>ls as RuleLine[],names);  // read only: the label reader never edits
    const one=levels(e,x.lines.map(i=>i.line)).length<=1,sorted=[s.sort,...s.then_sort].some(k=>!!k&&k[0] in LINE_SORT);
    const region=el('div',{class:'rt-lines',id,role:'region','aria-label':`${e.name} lines`});
    const set=(l:RuleLine)=>!!l.where?.conditions?.length,groups=new Map<string,Shown['lines']>();
    for(const it of x.lines){const k=set(it.line)?JSON.stringify(it.line.where):'';const at=groups.get(k);if(at)at.push(it);else groups.set(k,[it]);}
    const markFar=(container:Element)=>{
      const rows=[...container.querySelectorAll('.rt-ln')];
      const far=rows.slice(nearBudget);
      nearBudget=Math.max(0,nearBudget-rows.length);
      if(far.length){const seen=drawObserver??=nearView();for(const row of far){row.classList.add('rt-far');seen.observe(row);}}
    };
    const appendGroup=(g:Shown['lines'],i:number,into:HTMLElement)=>{
      const where=g[0].line.where;
      const head=el('div',{class:'rt-wh'},el('span',{class:'rt-wh-label'},'Where'),pills(ctx,where,names,'All clinics',openTag,'Where',isNegatedTree(where)?2:3,marks),el('span',{class:'dt-group-count'},String(g.length)),
        // How lines combine is a rule of reading: contextual help on the first where, never a line of text.
        i===0?helpButton(`How ${e.name}'s lines combine`,whoWins(e),'rt-help'):'');
      const listEl=el('ol',{class:'rt-lns','aria-label':`${plural(g.length,'line')} at ${treeText(where,names,'all clinics')}`},...shaped(g));
      markFar(listEl);
      into.append(head,listEl);
      // an anchor line with its exceptions nested under it (exceptionTree, as on the rule's page); a chosen line sort
      // keeps its own flat order.
      function shaped(g:Shown['lines']):HTMLElement[]{
        const shape=sorted?g.map(item=>({item,under:false,always:false})):exceptionTree(e,g,it=>it.line),subs=shape.filter(x=>x.under),always=shape.filter(x=>x.always);
        const item=(x:typeof shape[number])=>lineItem(e,x.item.line,x.item.n,live,from,one,!live||live.get(x.item.line.id)===JSON.stringify(x.item.line)?replacedWords(e,x.item.line,linesOf(e),e.line_replaces,settingsOf(e)):'');
        // C1: a mixed rule's safety lines after the anchor and its exceptions, under their own word, so they never read as
        // more exceptions (every matching one applies).
        return [...shape.filter(x=>!x.under&&!x.always).map(item),...(subs.length?[el('li',{class:'rt-sub'},el('ol',{class:'rt-lns rt-exc','aria-label':plural(subs.length,'exception')},...subs.map(item)))]:[]),
          ...(always.length?[el('li',{class:'rt-sub'},el('span',{class:'rt-always-word','aria-hidden':'true'},'Always applies'),el('ol',{class:'rt-lns rt-always','aria-label':`Always applies: ${plural(always.length,'line')}`},...always.map(item)))]:[])];
      }
    };
    const sortedGroups=[...groups.values()].sort((a,b)=>Number(set(a[0].line))-Number(set(b[0].line)));
    sortedGroups.forEach((g,i)=>{
      if(chunked&&syncLineBudget<=0){
        deferredSteps.push(()=>{if(region.isConnected){const frag=el('div',{});appendGroup(g,i,frag);region.append(...[...frag.childNodes].map(n=>n instanceof HTMLElement?marks.stamp(n):n));}});
      }else{
        syncLineBudget-=g.length;
        appendGroup(g,i,region);
      }
    });
    if(editable(e)&&!s.q){const add:HTMLButtonElement=button(`+ New line in ${e.name}`,()=>{const d=draftOf(e);newLinePicker(ctx,e,add,d,()=>{keepDraft(e,d);if(!d.on&&!e.rule)d.on=true;s.open=[...new Set([...s.open,e.id])];redraw();},lid=>o.navigate(`rules/${e.id}/${lid}`));},'',{class:'link-button rt-add'});
      region.append(el('div',{class:'rt-new'},add));}
    else if(canEdit&&e.proposed&&!s.q)region.append(el('div',{class:'rt-new'},disabledWhy(button(`+ New line in ${e.name}`,()=>undefined,'',{class:'link-button rt-add'}),`${e.name} already has a change waiting for approval`,
      [' · ',button('Open it',()=>proposalPanel(ctx,e,names,()=>refresh()),'',{class:'link-button',...popup('dialog')})])));
    return region;
  }
  /** `one`: the rule says its one strength on its row, so the line does not repeat it. `instead`: what the server says this line replaces (replacedWords), in words; the anchor's numbers
   *  this exception replaces, only when certain. */
  function lineItem(e:Entry,l:RuleLine,n:number,live:Map<string,string>|null,from:(id:string)=>string,one:boolean,instead=''){
    // Overlaps only where two lines both apply (equal tiers, no winner); a winning exception and its anchor are not a warning.
    const ov=e.line_overlaps?.[l.id]||[],days=endsIn(l,data.day),state=!live?'':!live.has(l.id)?'New':live.get(l.id)!==JSON.stringify(l)?'Changed':'';
    // An Applies number reads as its mode alone ("next day combination", "no duties"), never "applies · …".
    const mode=l.numbers.apply&&e.modes&&!e.measures?unitText(e,l,settingsOf(e)):'';
    const noDuties='apply' in (l.numbers||{})&&appliesWord(e)==='no duties';
    const ranksOnly=allowedRanksApply(e)&&'apply' in (l.numbers||{})&&l.numbers.max?.value==null&&e.inherited?.[l.id]?.max?.value==null;
    const reached=e.reach[l.id],applied=lineApplied(e,l);
    // Measure and period read in the unit words ("duties per calendar week"), not columns of their own.
    // shortcut: the unit shown is the in-force rule's, so a draft that changes the unit shows the old unit here (its page shows the new); upgrade when the catalogue sends each line's effective unit (a server field).
    const unit=e.measures&&l.numbers.apply||mode||allowedRanksApply(e)&&l.numbers.apply?'':unitText(e,l,settingsOf(e))||unitWords(e,l,e.inherited?.[l.id]);
    const bare=!numbersText(l,e.inherited?.[l.id],appliesWord(e));
    const num=bare?el('span',{class:'muted'},noLimitWords(l)||'—'):numbersNode(l,e.inherited?.[l.id],from,mode||(noDuties?'No duties':ranksOnly?numberLabel(e,'apply'):appliesWord(e)),undefined,applied,unit);
    // Put strength after the measure in a mixed-strength rule. Blank-strength candidates for an active line that
    // reaches no one today stay available on its rule page and in the pack, and are skipped from the rule's summary too.
    const levels=[...num.querySelectorAll<HTMLElement>('.rc-level')];for(const b of levels){if(b.previousSibling?.textContent===' ')b.previousSibling.remove();b.remove();}
    if(unit&&!bare)num.append(el('small',{class:'muted'},' '+unit));
    // 12 + C1: a safety line (no duties, …) carries its lock.
    const lock=noDuties||e.mixed_safety&&setsSafety(e,l)?[safetyLock(),' ']:[];
    marks.numbers(num);
    const lineLevels=captured?capturedRuleLevels([l]).map(level=>levelBadge(level)):levels.filter(b=>b.dataset.level!=='inherit');
    const after=[...(one?[]:lineLevels),...(instead?[el('small',{class:'muted rt-instead'},`(instead of ${instead})`)]:[])];
    const tail=after.length?marks.numbers(el('span',{class:'rt-ln-after'},...after.flatMap(x=>[' ',x])),false):'';
    // When: its days (only when not every day) and valid dates (only when set); blank otherwise.
    // every condition the resolver applies (a restriction's days, hours, window around leave) reads here.
    const dayWords=whenWords(e,l,settingsOf(e)),when:Child[]=[dayWords!==everyDay?dayWords:'',validText(l)!=='Always'?validNode(l):''].filter(Boolean);
    // Reach only when it is not a plain count: No one, Starts later, Ended.
    const slotKinds=Object.keys(l.numbers||{}).filter(k=>k!=='apply').map(k=>k==='min'?'Minimum':k==='max'?'Maximum':k==='target'?'Target':k).join(' / ');
    return el('li',{class:'rt-ln'+(state?' rc-changed':''),'data-line':l.id},
      canEdit?box(`Select line ${n+1} of ${e.name}`,['l:'+l.id],ruleSelectWhy(e)):el('span',{}),
      el('span',{class:'rt-n','aria-label':`${e.name} · Line ${n+1}${slotKinds?` (${slotKinds})`:''}`},String(n+1)),
      el('span',{class:'rt-ln-who'},pills(ctx,l.who,names,'Everyone',openTag,'Who',2,marks)),
      el('span',{class:'rt-ln-what'},el('span',{class:'rt-ln-when'},...when.flatMap((w,i)=>i?[' · ',w]:[w])),el('span',{class:'rt-ln-num'},...lock,num,tail),
        el('span',{class:'rt-ln-flags'},state?badge(state,'info'):'',ov.some(o=>isActionableOverlap(e,l,o,liveByRule.get(e.id)||new Map(),data.day,effective))?badge('⚠ Overlaps','warn'):'',days!==null&&days>=0&&days<=RULE_ENDING_DAYS?badge(`⚠ Ends in ${plural(days,'day')}`,'warn'):hasRunOut(l)&&l.ends_on?badge(`⚠ Ended ${formatDate(lastIncludedDate(l.ends_on))}`,'warn'):'',
          reached===0?reachNode(reached,l,data.day):'')),
      el('span',{class:'rt-ln-open'},captured?'':button('↗',()=>go(`rules/${e.id}/${l.id}`),'',{class:'icon-button bare','aria-label':`Open line ${n+1} of ${e.name}`,'data-tip':'Open in the rule'})));
  }
  /** On or off from the switch or the selection bar: a draft change, proposed with the rest. A rule not in force gets
   *  its first line; one whose settings only the department can choose opens its page. */
  function turn(e:Entry,on:boolean):boolean{
    if(!editable(e)){if(e.proposed)notify(`A change to ${e.name} is already waiting for approval; approve or decline it first.`,'warning');return false;}
    const d=draftOf(e),lineCount=d.lines.length;
    if(on&&!e.rule){
      // Its switch is disabled with the same words; here only from the selection bar's Rule on.
      const why=cannotStart(e);if(why){notify(`${e.name}: ${why.toLowerCase()}.`,'info');return false;}
      if(!d.lines.length)d.lines=[newLine(e)];
    }
    if(!on&&!e.rule){discardDraft(e.id);redraw();return true;}
    d.on=on;keepDraft(e,d);
    // Only this rule's row changes, unless a search or filter may now hide or show it, a sort may move it, or its lines
    // changed (its first line: the family's box must pick it too).
    if(!s.q.trim()&&!tree()&&!s.sort&&d.lines.length===lineCount&&!bench){patchRule(e.id);paint();}else redraw();return true;
  }
  const turnedOn=(e:Entry)=>{const d=ruleView(e);return d.on&&(!!e.rule||d.lines.length>0);};
  /** The rules shown, in the view's groups. */
  const groupsOf=(rows:Shown[]):RuleGroup[]=>{const g=everyGroup(rows);return bench?bench.arrange(g):g;};
  function everyGroup(rows:Shown[],v:State=s):RuleGroup[]{
    const by=grouping(v);
    // By question: the server's groups A–F in its order, with its letters and labels as sent; a rule it does not explain
    // (not in force) after them. By family: the catalogue's families.
    const asked=by==='question'?[...byQuestion?.groups??[]].sort((a,b)=>a.order-b.order):[];
    return by==='question'
      ?[...asked.map(g=>({id:g.key,name:g.label,letter:g.letter,rows:rows.filter(x=>summaries.get(x.e.id)?.question_group===g.key)})),
        {id:'not-in-force',name:'Not in force',rows:rows.filter(x=>!asked.some(g=>g.key===summaries.get(x.e.id)?.question_group))}].filter(g=>g.rows.length)
      :by==='level'?['Mandatory','Advisory'].map(name=>({id:name.toLowerCase(),name,rows:rows.filter(x=>levels(x.e,x.lines.map(l=>l.line)).includes('mandatory')===(name==='Mandatory'))})).filter(g=>g.rows.length)
      :by==='state'?(['To settle','In order','Off'] as const).map(name=>({id:name.toLowerCase().replace(' ','-'),name,rows:rows.filter(x=>(!turnedOn(x.e)?'Off':issuesOf(x.e).length||noticeCount(x.e)?'To settle':'In order')===name)})).filter(g=>g.rows.length)
      :by==='family'?data.families.map(f=>({id:f.id,name:f.name,rows:rows.filter(x=>x.e.family===f.id)})).filter(g=>g.rows.length):[{id:'',name:'',rows}];
  }
  let nearBudget=NEAR_LINES,drawObserver:IntersectionObserver|null=null;
  let deferLines=false,syncLineBudget=NEAR_LINES,hydrateTimer=0;
  let deferredSteps:(()=>void)[]=[];
  const cancelHydrate=()=>{if(hydrateTimer){window.clearTimeout(hydrateTimer);hydrateTimer=0;}deferredSteps=[];};
  function scheduleHydrate(){
    if(!deferredSteps.length||typeof window==='undefined'||typeof window.setTimeout!=='function'){
      for(const run of deferredSteps)run();
      deferredSteps=[];return;
    }
    const step=()=>{
      hydrateTimer=0;if(!body.isConnected){deferredSteps=[];return;}
      const start=performance.now();
      while(deferredSteps.length){
        deferredSteps.shift()!();
        if(performance.now()-start>14)break;
      }
      if(deferredSteps.length)hydrateTimer=window.setTimeout(step,0);
    };
    hydrateTimer=window.setTimeout(step,0);
  }
  const olderListed=()=>olderShown(older,tree(),searching()?.name);
  const keptListed=()=>{const q=searching();if(captured||tree())return [];if(!q)return keptAll;
    return q.plain?keptAll.filter(p=>{const [n,ef]=keptSearchText(p);return n.includes(q.plain)||ef.includes(q.plain);}):keptAll.filter(p=>q.name(labelOf(p))||q.name(effectOfOlder(p)));};
  const openOlder=(p:Row)=>mayReviewOlder(ctx)?void reviewOlder(ctx,p,refresh).catch(err=>notify((err as Error).message,'error',undefined,err)):o.openRule?.(p);
  /** What the new Rules page reads and does (RuleList). */
  function list():RuleList{
    return {data,all,names,canEdit,captured,shown:()=>shown(),groups:groupsOf,lines,levels:e=>levels(e,lines(e).filter(l=>!ended(l))),older:olderListed,kept:keptListed,effect:effectOfOlder,openOlder,openKept:p=>o.openRule?.(p),
      on:turnedOn,safe,fault:e=>{const n=(data.rule_notices||[]).find(n=>n.rule_id===e.rule?.id&&n.effect in RULE_FAULT);return n?RULE_FAULT[n.effect]:'';},
      unexplained:e=>!!summaries.get(e.id)?.unexplained,sentence:e=>summaries.get(e.id)?.summary_sentence||'',changes:ruleChanges,totalChanges,
      issues,kindOf:x=>kindOf(shownKind(x)),what,choices:issueChoices,acknowledge,attention:attentionTotal,acknowledged:()=>acked.length,waiting:()=>waitingCount(all,older),notices:noticeCount,
      found:()=>{const {list,notices}=issuesShown(),on=new Set(list.map(x=>x.catalogue_id)),ids=new Set(notices.map(n=>n.rule_id));return all.filter(e=>on.has(e.id)||noticesOf(e).some(n=>ids.has(n.rule_id)));},
      conflicts:e=>(byQuestion?.conflicts||[]).filter(c=>!!e.rule?.id&&c.rule_ids.includes(String(e.rule.id))).map(c=>({sentence:c.sentence,lines:c.line_refs.map((n,i)=>({id:c.line_ids[i],n})),others:all.filter(x=>x!==e&&!!x.rule?.id&&c.rule_ids.includes(String(x.rule.id)))})),
      turn,held:e=>!canEdit?'':!editable(e)?ruleSelectWhy(e):turnedOn(e)?'':cannotStart(e),properties:()=>properties(s.mode!=='rules'),search:LINE_SEARCH,lineSorts:LINE_SORT_LABELS.map(([k])=>k),
      box:(label,es,group)=>{const keys=es.filter(editable).flatMap(leaves).filter(k=>!group||k.startsWith('l:'));return box(label,keys,group?linesSelectWhy(es.map(e=>({e,lines:[],hit:false})),keys):es.length===1?ruleSelectWhy(es[0]):es.some(editable)?'':'No rule here can change now.');},unselect:()=>{selected.clear();picked.clear();syncSelection();bar.show(null);},
      total:()=>all.filter(current).length+olderShown(older,tree()).length+(captured||tree()?0:keptAll.length),
      body,key:keyRoot,bar:bar.root,count,source:()=>sourceControl?.()||'',redraw,
      // a line added or removed in the open rule can be ticked, or no longer
      paint:()=>{if(s.mode==='rules')visible=leavesOf(groupsOf(shown()));paint();selectionShown();}};
  }
  /** Everything an issue offers someone who may change its rule; the server's recommendation first. */
  function issueChoices(x:Issue):IssueChoice[]{
    const e=byId.get(x.catalogue_id);
    return x.fixes.filter(f=>canEdit&&!!e&&(f.kind==='resolve'||editable(e))).map(f=>({label:fixWords(x,f,true),recommended:!!f.recommended,stages:f.ops.length>0,run:()=>{fix(x,f);}}));
  }
  function drawRules(){
    cancelHydrate();
    boxes=boxes.filter(([b])=>b.isConnected&&!body.contains(b));picks=[];  // the new page's side list has boxes of its own
    nearBudget=NEAR_LINES;drawObserver=null;
    deferLines=!!s.q.trim()&&!openOnScreen&&typeof window!=='undefined'&&typeof window.setTimeout==='function';
    syncLineBudget=20;
    const rows=shown();
    const groups=groupsOf(rows);visible=leavesOf(groups);
    // A conflict shows once, under the first of its two rules drawn (CONTRACT §6): the server's sentence and line numbers.
    const told=new Set<string>();
    const sections=groups.map(g=>{
      const list=el('ul',{class:'rt-list'});
      for(const x of g.rows){list.append(ruleItem(x,rows));
        for(const c of byQuestion?.conflicts||[])if(!told.has(c.conflict_id)&&x.e.rule?.id&&c.rule_ids.includes(String(x.e.rule.id))){told.add(c.conflict_id);list.append(conflictItem(c,rows));}}
      if(!g.id)return el('section',{class:'rt-q'},list);
      // The group's tri-state box says how much of it is selected.
      const keys=lineLeaves(g.rows),head=`rt-q-${g.id}`;
      return el('section',{class:'rt-q','aria-labelledby':head},el('div',{class:'rt-qhead'},canEdit?box(`Select ${g.name}`,keys,linesSelectWhy(g.rows,keys)):el('span',{}),
        el('h3',{id:head},...(g.letter?[el('span',{class:'rt-letter'},g.letter),' ']:[]),g.name),el('span',{class:'dt-group-count'},String(g.rows.length))),list);
    });
    // Older-kind proposals after the catalogue's groups, in a section of their own with no heading: each row names its kind.
    const olders=olderListed();
    if(olders.length)sections.push(el('section',{class:'rt-q'},el('ul',{class:'rt-list','aria-label':plural(olders.length,'older rule')+' waiting for approval'},...olders.map(olderItem))));
    // Active non-catalogue rules (e.g. legacy / combined rules still in force) are shown inline and searchable on Rules.
    const kept=keptAll,keptVisible=keptListed();
    if(keptVisible.length){
      const keptHead='rt-q-other-in-force';
      sections.push(el('section',{class:'rt-q','aria-labelledby':keptHead},
        el('div',{class:'rt-qhead'},el('span',{}),el('h3',{id:keptHead},'Also in force (not in catalogue)'),el('span',{class:'dt-group-count'},String(keptVisible.length))),
        el('ul',{class:'rt-list','aria-label':plural(keptVisible.length,'other rule')+' in force'},...keptVisible.map(keptItem))));
    }
    const n=rows.reduce((a,x)=>a+x.lines.length,0);
    const listed=all.filter(current).length+olderShown(older,tree()).length+(tree()?0:kept.length),shownCount=rows.length+olders.length+keptVisible.length;
    const nextCount=(shownCount===listed?plural(listed,'rule'):`${shownCount} of ${listed} rules`)+(s.q?` · ${plural(n,'line')}`:'')
      +(sourceLabel?` · ${sourceLabel}`:'');
    if(count.textContent!==nextCount)count.textContent=nextCount;
    toolbar.shown(shownCount,listed,['rule','rules']);
    const filtered=!!s.q.trim()||!!normalSearch(s.search_options)?.reference||Object.values(s.filters).some(v=>v.length)||!!s.conditions;
    // One list, no table and no columns: nothing is empty and nothing scrolls sideways.
    body.replaceChildren(shownCount?el('div',{class:'table-scroll rt-scroll',tabindex:0,'aria-label':'Rules and their lines'},header(rows),...sections)
      :v2&&!filtered?empty('No rules in use',canEdit?'Add rule starts one, from its first line.':'',null,'rules')
      :empty(all.length?'No matching rules':'No rules',all.length?searchWords(s.search_options)||'Clear the search or a filter.':'',null,'search'));
    selectionShown();
    if(deferredSteps.length)scheduleHydrate();
  }
  const keptItemCache=new Map<string,HTMLElement>();
  function keptItem(p:Row):HTMLElement{
    const id=String(p.id),cached=keptItemCache.get(id);if(cached)return cached;
    const run=()=>o.openRule?.(p);
    const title=el('div',{class:'rt-title'},button(labelOf(p),run,'',{class:'link-button rt-rule-link'}),
      levelBadge(String(p.effective_severity??p.definition?.severity??'mandatory'),p.severity_reason),
      badge('In force · non-catalogue','neutral','rt-older'));
    const node=marks.stamp(el('li',{class:'rt-item','data-kept-rule':p.id},el('div',{class:'rt-row'},el('span',{}),el('span',{}),el('span',{}),
      el('div',{class:'rt-main'},title,el('div',{class:'rt-meta'},effectOfOlder(p))))));
    keptItemCache.set(id,node);return node;
  }
  /** An older-kind proposal: its name opens the decision panel Other pending rules' Review opens (check, Activate,
   *  Decline), with the same permissions; one who cannot check reads its rule sheet, as that panel's name link does. */
  function olderItem(p:Row):HTMLElement{
    const run=()=>openOlder(p);
    const title=el('div',{class:'rt-title'},button(labelOf(p),run,'',{class:'link-button rt-rule-link',...(mayReviewOlder(ctx)?popup('dialog'):{})}),
      badge('Older rule','neutral','rt-older'),badge(WAITING,'info','rt-waiting-chip',{icon:'clock','data-rule-mark':'waiting'}));
    // The row's columns (box, toggle, switch) stay empty: it has no lines and changes only through its decision.
    return marks.stamp(el('li',{class:'rt-item','data-older-rule':p.id},el('div',{class:'rt-row'},el('span',{}),el('span',{}),el('span',{}),
      el('div',{class:'rt-main'},title,el('div',{class:'rt-meta'},effectOfOlder(p))))));
  }
  /** The rules and lines picked, per rule (only rules that can change). */
  function chosen():Chosen{
    return all.filter(e=>editable(e)).flatMap(e=>{const ids=new Set(lines(e).filter(l=>isPicked('l:'+l.id)).map(l=>l.id));return ids.size?[{e,draft:draftOf(e),ids}]:[];});
  }
  const pickedRules=()=>all.filter(e=>editable(e)&&leaves(e).some(isPicked));
  function selectionShown(){
    if(s.mode!=='rules')return;
    if(!selected.size){bar.show(null);return;}
    const rules=pickedRules(),lineCount=chosen().reduce((a,g)=>a+g.ids.size,0),count=[...selected].filter(isPicked).length;
    const hidden=count<selected.size?all.filter(editable).flatMap(leaves).filter(k=>selected.has(k)&&!visible.has(k)).length:0;
    const after=()=>{for(const g of chosen())keepDraft(g.e,g.draft);redraw();};
    const actions:SelectionAction[]=[
      {label:'Rule on',icon:'check',tip:'Turn the selected rules on',run:()=>{for(const e of rules)turn(e,true);}},
      {label:'Rule off',icon:'close',tip:'Turn the selected rules off (their lines are kept)',run:()=>{for(const e of rules)turn(e,false);}},
      ...(lineCount?[{label:'Numbers…',icon:'edit' as const,primary:true,run:()=>numbersPopover(barButton('Numbers…'),chosen(),after)},
        {label:'Valid dates…',icon:'calendar' as const,run:()=>datesDialog(chosen(),after)},
        {label:'Duplicate…',icon:'copy' as const,more:true,run:()=>datesDialog(chosen(),after,true)},
        {label:'Remove lines',icon:'trash' as const,danger:true,armed:true,run:()=>{for(const g of chosen()){g.draft.lines=g.draft.lines.filter(l=>!g.ids.has(l.id));keepDraft(g.e,g.draft);for(const id of g.ids)selected.delete('l:'+id);}redraw();}}]:[])];
    bar.show(count?{count,noun:['item','items'],key:[...selected].filter(isPicked).sort().join(),detail:[plural(rules.length,'rule'),lineCount?plural(lineCount,'line'):'',hidden?`${hidden} more hidden, left out`:''].filter(Boolean).join(' · '),actions,clear:()=>{selected.clear();syncSelection();}}:null);
  }

  // ---- Needs attention ----
  /** The issues and rule notices a view lists (`shown`: before its search and filter; today's page searches no notice). */
  function issuesShown(v:State=s){
    const shown=v.mode==='acknowledged'?acked:issues(),q=searching(v),t=tree(v);
    const notices=v.mode!=='attention'?[]:noticesOf().filter(n=>{if(!bench)return true;const e=all.find(e=>noticesOf(e).includes(n)),name=e?.name||n.name||'';
      return (!q||[name,ruleProblemWords([n])].some(q.name)||!!e&&linesOf(e).some(l=>l.id===n.line_id&&q.line(e,l)))&&(!t||holds(t,k=>k==='rule'?[name]:[],choice));});
    return {shown,notices,list:shown.filter(x=>{const e=byId.get(x.catalogue_id);
      const f:Record<string,string[]>={kind:[KINDS[shownKind(x)]?.label||x.kind],rule:[e?.name||'']};
      const hit=!q||(normalSearch(v.search_options)?[e?.name,KINDS[shownKind(x)]?.label,what(x)].some(q.name):q.name([e?.name,KINDS[shownKind(x)]?.label,what(x)].join(' ')))||!!e&&linesOf(e).some(l=>x.line_ids.includes(l.id)&&q.line(e,l));
      return hit&&(!t||holds(t,k=>f[k]||[],choice));})};
  }
  function drawAttention(){
    const {shown,list,notices:told}=issuesShown();
    const tbody=el('tbody',{role:'rowgroup'});
    const kinds=s.group===''?[{kind:'',items:list}]:[...Object.keys(KINDS),...new Set(list.map(shownKind).filter(k=>!KINDS[k]))].map(kind=>({kind,items:list.filter(x=>shownKind(x)===kind)})).filter(g=>g.items.length);
    const pick=(label:string,ids:string[])=>{const b=el('input',{type:'checkbox',class:'bulk-check','aria-label':label}) as HTMLInputElement;
      setTriState(b,triStateOf(ids.filter(i=>picked.has(i)).length,ids.length));b.addEventListener('change',()=>{for(const i of ids)b.checked?picked.add(i):picked.delete(i);draw();});return checkTarget(b);};
    for(const g of kinds){
      if(g.kind)tbody.append(el('tr',{class:'dt-group rt-kind',role:'row'},el('td',{class:'dt-check',role:'cell'},canEdit?pick(`Select every ${kindOf(g.kind).label} issue`,g.items.map(x=>x.id)):''),
        el('td',{colspan:'4',role:'cell'},badge(`${kindOf(g.kind).label} ${countOf(g.items)}`,kindOf(g.kind).tone,'',{tip:cap(kindOf(g.kind).about)}))));  // each row says what happens
      for(const x of g.items)tbody.append(issueRow(x,pick));
    }
    // The Fix list's level words (DESIGN.md), from each kind's level (KINDS), never its badge tone.
    const must=countOf(list.filter(x=>kindOf(shownKind(x)).level==='must'));
    count.textContent=[levelCounts(must,countOf(list)-must),bench?ruleProblemWords(told,true):'',sourceLabel].filter(Boolean).join(' · ');toolbar.shown(list.length,shown.length,['issue','issues']);
    const notices=ruleProblemMark(told,o.openNotice);
    body.replaceChildren(...notices,list.length?el('div',{class:'table-scroll rt-scroll',tabindex:0,'aria-label':'Issues'},el('table',{class:'dt-table rt-table rt-issues',role:'table'},
      el('thead',{role:'rowgroup'},el('tr',{role:'row'},el('th',{class:'dt-check',role:canEdit?'columnheader':'cell',...(canEdit?{'aria-label':'Select'}:{})},canEdit?pick('Select every issue shown',list.map(x=>x.id)):''),...ISSUE_COLS.map(c=>{
        const button=columnHeader({label:c.label,wrap:{on:s.wrap.includes(c.key),set:on=>setWrapped(c.key,on)},wrapAll:{on:allWrapped(),set:setWrapAll},
          get resetWidth(){return s.widths[c.key]?()=>{setWidth(c.key,undefined);draw();}:undefined;},
          keep:`.rt-body thead [data-key="column:${CSS.escape(c.key)}"]`});
        button.dataset.key='column:'+c.key;
        button.dataset.focusKey='rule-tree:col:'+c.key;
        const h=el('th',{scope:'col','aria-label':c.label,'data-col':c.key,role:'columnheader',class:wrapped(c.key).trim()},button,grip(c.key,c.label));sized(h,s.widths[c.key]);return h;
      }))),tbody))
      :bench&&told.length?'':shown.length||s.mode==='attention'&&noticeCount()&&!told.length?empty('No matching issues','Clear the search or a filter.',null,'check')
      :s.mode==='acknowledged'?empty('Nothing acknowledged','Issues someone acknowledged show here for everyone, with who and when, until their lines change.',null,'check')
      :notices.length?'':empty('Nothing needs attention',applied.size?'The remaining fixes are staged locally. Propose them for approval; the rules in force have not changed.':'No outstanding issues. Acknowledged issues remain in the Acknowledged view.',null,'check'));
    if(body.isConnected)closeOrphanPopover();
    // Every issue picked, also one a search or filter hides now: the bar's count and its actions agree.
    const chosenIssues=()=>shown.filter(x=>picked.has(x.id)),tally=()=>countOf(chosenIssues()),key=chosenIssues().map(x=>x.id).sort().join();
    const detail=[...new Set(chosenIssues().map(x=>KINDS[shownKind(x)]?.label))].join(' · ');
    if(s.mode==='acknowledged'){bar.show(picked.size&&canEdit?{count:tally(),noun:['issue','issues'],key,detail,clear:()=>{picked.clear();draw();},actions:[
      {label:'Take back',icon:'reset',run:()=>void ack(chosenIssues(),false)}]}:null);return;}
    bar.show(picked.size&&canEdit?{count:tally(),noun:['issue','issues'],key,detail,clear:()=>{picked.clear();draw();},actions:[
      {label:'Apply recommended',icon:'check',primary:true,run:()=>applyRecommended(chosenIssues())},
      {label:'Acknowledge',icon:'shield',run:()=>acknowledge(chosenIssues())}]}:null);
  }
  /** Draft fixes and shared acknowledgements have different effects; confirm their actual union before changing either. */
  function applyRecommended(chosen:Issue[]){
    const ready=chosen.filter(x=>{const e=byId.get(x.catalogue_id);return e&&editable(e)&&x.fixes[0].kind!=='resolve'&&x.fixes[0].recommended;});
    const keep=ready.filter(x=>!x.fixes[0].ops.length),edits=ready.filter(x=>x.fixes[0].ops.length),skipped=countOf(chosen.filter(x=>!ready.includes(x)));
    const left=skipped?`${plural(skipped,'issue')} must be opened individually (a draft rota, a rule awaiting approval, or a choice only you can make).`:'';
    if(!ready.length){notify(left||'No recommended fixes selected.','info');return;}
    const run=async(note='')=>{
      let staged=0;for(const x of edits)if(fix(x,x.fixes[0],false))staged++;
      picked.clear();redraw();
      if(keep.length)await ack(keep,true,note);
      const unchanged=edits.length-staged;
      if(staged||unchanged||left)notify([staged?`${plural(staged,'fix')} staged locally; propose for approval.`:'',unchanged?`${plural(unchanged,'fix')} could not be staged; review the unsent edits.`:'',left].filter(Boolean).join(' '),unchanged?'warning':'info');
    };
    const overlapKeep=keep.some(x=>x.kind==='both'||x.kind==='duplicate');
    if(keep.length)confirmAction('Apply recommended fixes',[
      `${plural(countOf(keep),'issue')} will be acknowledged for everyone now, with your name and ${overlapKeep?'required reason':'optional note'}.`,
      edits.length?`${plural(edits.length,'fix')} will be staged locally and must be proposed for independent approval.`:'No rule change will be proposed.',left].filter(Boolean).join(' '),
      reason=>run(!overlapKeep&&reason===routineReason('')?'':reason),'Apply',undefined,!overlapKeep);
    else void run();
  }
  /** "Line 1 gives way to line 3 for 12 people: they lose its min 2 → target 4" — an issue in words (one place). */
  function what(x:Issue):string{
    const L=(id:string)=>`line ${(byId.get(x.catalogue_id)?linesOf(byId.get(x.catalogue_id)!):[]).findIndex(l=>l.id===id)+1}`,f=x.facts,p=plural(x.people||0,'person','people');
    if(x.kind==='impossible'){const maxIds=x.line_ids.slice(Array.isArray(f.needs)?f.needs.length:1);
      return `Cannot be met${f.from?` from ${formatDate(f.from)}`:''}: ${impossibleNeeds(f,x.line_ids,L)}; ${[...new Set(f.limits as number[])].map(n=>`${lineList(maxIds.filter((_,at)=>f.limits[at]===n).map(L))} at most ${n}`).join(', ')}`;}
    if(x.kind==='inherits')return `${cap(L(f.line))} inherits ${Object.entries(f.inherited as Record<string,{value:number;from:string}>).map(([k,v])=>`${k} ${numberText(v)} from ${L(v.from)}`).join(' and ')}, which contradicts its own numbers`;
    if(x.kind==='both')return `${cap(L(x.line_ids[0]))} and ${L(x.line_ids[1])} both apply to ${p}: the stricter number binds`;
    if(x.kind==='weaker'){
      type Cover={number:string;value:number;line_id:string;starts_on?:string;ends_on?:string};
      const last=(c:Cover)=>formatDate(lastIncludedDate(c.ends_on!)),limit=(c:Cover)=>`${c.number==='min'?'at least':'at most'} ${numberText(c)} in ${L(c.line_id)}`;
      if(f.always)return `${cap(L(x.line_ids[0]))} is covered by ${(f.covers as Cover[]).map(limit).join(' and ')} for ${p}`;
      // Not on every day or not for everybody: each limit says when and for how many, so nobody takes the line for useless.
      const when=(c:Cover)=>c.starts_on&&c.ends_on?` from ${formatDate(c.starts_on)} to ${last(c)}`:c.starts_on?` from ${formatDate(c.starts_on)}`:c.ends_on?` until ${last(c)}`:'';
      return `${cap(L(x.line_ids[0]))} is covered in part: ${(f.covers as Cover[]).map((c,i)=>`${limit(c)}${when(c)}, today for ${f.today.reach[i]} of ${plural(f.today.of,'person','people')}`).join(' and ')}`;
    }
    if(x.kind==='duplicate')return `${cap(L(x.line_ids[0]))} and ${L(x.line_ids[1])} are the same line (who, where, days and what they count)`;
    if(x.kind==='ending'&&f.days<0)return `Ended ${formatDate(f.last_day)}. No longer checked`;
    if(x.kind==='ending')return `Ends ${formatDate(f.last_day)} (${plural(f.days,'day')})`;
    if(x.kind==='counting_ends')return countingEndText(f as unknown as {counting_end:string;validity_end:string|null});
    if(x.kind==='calendar_day')return `${cap(L(x.line_ids[0]))}: at most ${f.max} counts per calendar day${f.metric==='scheduled_hours'?', and a night counts on both days':''}. Did you mean any 24 hours?`;
    if(x.kind==='ambiguous_count')return ambiguousCountText(cap(L(x.line_ids[0])));
    if(x.kind==='uncounted_elsewhere')return `${cap(L(x.line_ids[0]))} replaces the limit of ${L(x.line_ids[1])} for ${p}, but no longer counts work elsewhere`;
    if(x.kind==='nobody')return 'No active person matches this scope today';
    // Every number it sets is replaced, for all its people today, by more specific lines: it holds for no one.
    if(x.kind==='shadowed'){const w=(f.winners as string[]|undefined)||[],ks=(f.numbers as string[]|undefined)||[];
      return `${cap(L(x.line_ids[0]))} applies to no one today: ${winnersSaid(w.map(L))} replace${w.length===1?'s':''} every number it sets${ks.length?` (${ks.join(' and ')})`:''}, for all ${p}`;}
    const drafts=Array.isArray(f.drafts)?f.drafts as {workspace:string;count:number;message:string}[]:[];
    if(x.kind==='blocks'&&drafts.length)return `${plural(f.count,'issue')} in ${drafts.map(d=>d.workspace).join(', ')}: ${drafts[0].message}`;
    // A kind without its own words here says what its kind means, never nothing and never an error.
    return cap(kindOf(x.kind).about||kindOf(x.kind).label);
  }
  /** A fix in words: "Give line 3 min 2 → 4 too", "Remove line 2", "Let it end". */
  function fixWords(x:Issue,f:Fix,action=false):string{
    const e=byId.get(x.catalogue_id),L=(id:string)=>`line ${(e?linesOf(e):[]).findIndex(l=>l.id===id)+1}`;
    if(f.kind==='inherit')return `Let ${L(f.line_id!)} inherit its ${(f.numbers||[]).join(' and ')}`;
    if(f.kind==='raise'){const to=new Set(f.lines!.map(l=>l.to)),at=lineList(f.lines!.map(l=>L(l.line_id)));
      return to.size===1?`Raise ${at} to at most ${[...to][0]}`:`Raise ${at} to make room for ${x.facts.need}`;}
    if(f.kind==='lower')return `Lower ${L(f.lines![0].line_id)} to ${f.lines![0].number==='target'?'a target of':'at least'} ${f.lines![0].to}`;
    if(f.kind==='change')return 'Change a number…';
    if(f.kind==='none')return `Give ${L(f.ops[0].line_id)} no ${(f.numbers||[]).join(' and ')}`;
    // The line a removal targets: its own id, else its one op's (a fix may carry only the op).
    if(f.kind==='remove')return `Remove ${L(f.line_id??f.ops[0]?.line_id??x.line_ids[0])}`+(f.recommended&&x.kind==='both'?` (${L(x.line_ids.find(i=>i!==f.line_id)!)} already covers it)`:'');
    if(f.kind==='own_line')return 'Yes: put the maximum on a line of its own';
    if(f.kind==='extend')return `Extend to ${formatDate(lastIncludedDate(f.ops[0].ends_on!))}`;
    if(f.kind==='renew')return `Renew for a year from ${formatDate(f.ops[0].renew!.starts_on)}`;
    if(f.kind==='advisory')return `Make ${f.ops.map(op=>L(op.line_id)).join(', ')} advisory`;
    if(f.kind==='resolve')return `Open Fix list (${f.workspace})`;
    const outcome={both:'Keep both',ending:'Let it end',ended:'Leave it ended',nobody:'Keep',duplicate:'Keep both',calendar_day:'No: keep the calendar day'}[shownKind(x)]||'Keep';
    return action?`${outcome} · acknowledge…`:outcome;
  }
  function issueRow(x:Issue,pick:(label:string,ids:string[])=>HTMLElement){
    const e=byId.get(x.catalogue_id),live=e?linesOf(e):[],[best,...rest]=x.fixes;
    const isOverlap=(x.kind==='both'||x.kind==='duplicate')&&x.lines.length>=2;
    const lineCell=el('div',{class:isOverlap?'rt-ilines rt-ilines-side':'rt-ilines',...(isOverlap?{'data-overlap-layout':'side-by-side'}:{})},...x.lines.map(n=>live[n]?el('div',{class:isOverlap?'rt-iline rt-iline-card':'rt-iline'},el('span',{class:'rt-n'},String(n+1)),pills(ctx,live[n].who,names,'Everyone',openTag,'Who',1,marks),pills(ctx,live[n].where,names,'All clinics',openTag,'Where',1,marks),
      numbersNode(live[n],e?.inherited?.[live[n].id],sourceWords(()=>live,names),e?appliesWord(e):undefined,marks)):''));
    const can=canEdit&&!!e&&(best.kind==='resolve'||editable(e)),a=x.acknowledged,description=what(x);
    const cell=(key:string,cls:string,...children:Child[])=>{const td=el('td',{'data-col':key,role:'cell',class:cls},...children);sized(td,s.widths[key]);return td;};
    const hardSafety=!!e&&(!!(e.safety&&!e.mixed_safety)||!!(e.mixed_safety&&x.line_ids.some(id=>{const l=live.find(y=>y.id===id);return !!l&&setsSafety(e,l);})));
    const overlapChoices=():Child[]=>{
      if(!can||a||!isOverlap||!e||captured)return [];
      const firstId=x.line_ids[0]||live[x.lines[0]]?.id,secondId=x.line_ids[1]||live[x.lines[1]]?.id||firstId;
      const out:Child[]=[];
      if(!hardSafety&&secondId)out.push(button('Make it an exception',()=>go(`rules/${e.id}/${secondId}`),'',{class:'link-button'}));
      if(firstId)out.push(button('Change the existing rule',()=>go(`rules/${e.id}/${firstId}`),'',{class:'link-button'}));
      if(x.kind==='both'&&best.ops.length)out.push(button('Keep both',()=>acknowledge([x]),'',{class:'link-button'}));
      for(const f of rest){
        if(!f.ops.length&&x.kind==='both')continue;
        out.push(button(fixWords(x,f,true),()=>fix(x,f),'',{class:'link-button'}));
      }
      return out;
    };
    const bestLabel=isOverlap&&!best.ops.length&&x.kind==='both'?'Keep both':fixWords(x,best,true);
    const extraFixes=isOverlap?overlapChoices():can&&rest.length?rest.map(f=>button(fixWords(x,f,true),()=>fix(x,f),'',{class:'link-button'})):[];
    const row=el('tr',{class:'rt-issue',role:'row','data-issue':x.id},el('td',{class:'dt-check',role:'cell'},canEdit?pick(`Select ${KINDS[shownKind(x)]?.label} in ${e?.name}`,[x.id]):''),
      cell('issue-rule',wrapped('issue-rule').trim(),e?
        captured?el('strong',{},e.name):button(e.name,()=>go('rules/'+e.id),'',{class:'link-button rt-rule-link'}):''),
      cell('issue-lines',wrapped('issue-lines').trim(),x.lines.length?lineCell:el('span',{class:'muted'},'The rule')),
      cell('issue-what',wrapped('issue-what').trim(),el('span',{class:'rt-what-text'},description)),
      cell('issue-recommendation',(a?'rt-acked':'rt-recommendation')+wrapped('issue-recommendation'),el('div',{class:'rt-rec'},
        el('div',{class:'rt-best'},best.recommended?el('small',{class:'rt-star'},'★ Recommended'):'',
          !a&&can?button(bestLabel,()=>fix(x,best),'secondary small rt-recommended-action'):el('span',{class:'rt-choice'},fixWords(x,best))),
        a?el('div',{class:'rt-ack-detail'},el('div',{},`Acknowledged · ${a.by||'Someone'} · ${formatDate(a.at)}`),a.note?el('small',{class:'muted'},a.note):'',
          canEdit?button('Take back',()=>void ack([x],false),'',{class:'link-button','aria-label':`Take back the acknowledgement of ${KINDS[shownKind(x)]?.label} in ${e?.name}`}):'')
        :extraFixes.length?el('div',{class:'rt-fixes'},...extraFixes):'')));
    const height=issueHeights.get(x.id);if(height)row.style.setProperty('--rt-issue-height',`${height}px`);
    observeSize(row,()=>{},()=>keepIssueHeight(row));return row;
  }
  /** A fix goes into the rule's draft (the same proposal as every other change); keeping is an acknowledgement. */
  function fix(x:Issue,f:Fix,say=true){
    if(f.kind==='resolve'){go('schedule/issues?draft='+encodeURIComponent(f.workspace_id||''));return false;}  // Schedule › Fix list
    if(f.kind==='change'){go(`rules/${x.catalogue_id}/${f.line_id}`);return false;}
    if(!f.ops.length){acknowledge([x]);return false;}
    const e=byId.get(x.catalogue_id);if(!e||!editable(e)){notify(`A change to ${e?.name||'this rule'} is already waiting for approval; approve or decline it first.`,'warning');return false;}
    const before=draftOf(e),d:Draft=JSON.parse(JSON.stringify(before)),same=(a:unknown,b:unknown)=>JSON.stringify(a)===JSON.stringify(b);
    const blocked=()=>{notify(`${e.name}: this fix conflicts with unsent edits. Review the line before applying it.`,'warning');return false;};
    // A recommendation was computed from the stored line. Apply only its changed fields to the local draft.
    // Conflicting local edits require review; unrelated numbers and notes must survive.
    for(const op of f.ops){const i=d.lines.findIndex(l=>l.id===op.line_id),stored=linesOf(e).find(l=>l.id===op.line_id);
      if(i<0){if(op.remove)continue;return blocked();}if(!stored)return blocked();
      const line=d.lines[i];
      if(op.split){if(!same(line,stored))return blocked();const two=splitMaximum(line);if(!two){go(`rules/${e.id}/${op.line_id}`);return false;}
        d.lines.splice(i,1,two.rest,two.own);continue;}
      if(op.renew){d.lines.splice(i+1,0,renewedLine(stored,op.renew));continue;}
      if(op.remove){if(!same(line,stored))return blocked();d.lines.splice(i,1);continue;}
      if(op.numbers)for(const key of new Set([...Object.keys(stored.numbers),...Object.keys(op.numbers)])){
        const was=stored.numbers[key],want=op.numbers[key];if(same(was,want))continue;
        if(!same(line.numbers[key],was)&&!same(line.numbers[key],want))return blocked();
        if(want===undefined)delete line.numbers[key];else line.numbers[key]=JSON.parse(JSON.stringify(want));}
      if(op.ends_on!==undefined){if(!same(line.ends_on,stored.ends_on)&&!same(line.ends_on,op.ends_on))return blocked();line.ends_on=op.ends_on;}}
    keepDraft(e,d);applied.add(x.id);
    if(say){redraw();notify(`${fixWords(x,f)}: added to the proposal.`,'success',{label:'Undo',run:()=>{keepDraft(e,before);applied.delete(x.id);redraw();}});}
    return true;
  }

  // ---- Proposing every changed rule together ----
  async function proposeAll(){
    const rules=changedRules(all);if(!rules.length)return;const alone=bench?.propose(rules);if(alone)return alone;
    for(const e of rules){const d=draftOf(e);
      if(d.on&&!d.lines.length){notify(`${e.name}: a rule that is on needs at least one line.`,'warning');return;}
      if(d.lines.some(l=>!Object.keys(l.numbers||{}).length)){notify(`${e.name}: every line needs a number (or Applies).`,'warning');return;}
      const missing=missingNeeds(e,d.settings,d.lines);if(d.on&&missing.length){notify(`${e.name}: choose ${missing.join(', ')} in its Settings first.`,'warning');return;}}
    const checks=await checkBeforeProposing(rules.map(e=>({e,body:{...draftOf(e),day:data.day}})),proposeAll);if(!checks)return;
    const said=(e:Entry)=>checkWords(e,()=>draftOf(e).lines,names);
    const stop=checks.flatMap((c,i)=>[...c.duplicates.map(d=>`${rules[i].name}: ${said(rules[i]).same(d)}.`),...c.issues.map(x=>`${rules[i].name}: ${x.message}`)]);
    if(stop.length){notify(stop.join(' '),'error');return;}
    const total=totalChanges();
    const intro=el('div',{class:'span-2 rt-propose'},...rules.flatMap((e,i)=>{const d=draftOf(e);return [el('h4',{},`${e.name} · ${plural(changesIn(e,d),'change')}`),
      (e.rule?d.on!==isOn(e):d.on)?el('p',{},d.on?'Turns the rule on.':'Turns the rule off; its lines are kept.'):'',leaving(e,checks[i]?.leavers,d.lines,d.settings,names)||'',changeList(e,linesOf(e),d.lines,names,d.settings,undefined,settingsOf(e),checks[i]?.applied_strengths,e.applied_strengths,checks[i]?.strength_changes)];}));
    // Kept across a retry in the same dialog: what was sent is not sent again, unless its Undo brought the change back.
    const sent=new Set<string>();
    confirmAction(`Propose ${plural(total,'change')}`,'',async reason=>{
      // This press alone: an earlier one said what it sent, with its own Undo.
      const refused:string[]=[],left=rules.filter(e=>!sent.has(e.id)||changesOf(e)),done:Entry[]=[];let proposedId='';
      // One Undo for all that was sent, however slow one of them is.
      await holdUndo(async()=>{for(const e of left){
        try{const d=draftOf(e),record=await propose(e,d,reason);proposedId=String(record.id||'');rememberProposed(proposedId,e,d);discardDraft(e.id);sent.add(e.id);done.push(e);}
        catch(err){
          if(sessionChanged(err))throw err;
          const why=`${e.name}: ${(err as Error).message}`;
          // A refusal is about this rule alone: its change stays unsent and the others are still sent. Without a clear
          // answer (the connection, a server fault), or when nobody's would be taken (signed out, too many), nothing more is sent.
          if(err instanceof ApiError&&[400,404,409,422].includes(err.status)&&!maybeSavedKind(err)){refused.push(why);continue;}
          await orHeld(refresh());
          throw new Error([`${done.length} of ${left.length} proposed.`,...(refused.length?[`Not sent: ${refused.join(' ')}`]:[]),`Stopped at ${why}`].join(' '));
        }
      }});
      const n=done.length;
      if(!n){await orHeld(refresh());throw new Error(`Nothing was proposed. ${refused.join(' ')}`);}
      if(!refused.length)applied.clear();o.setLeave?.(null);  // a kept change keeps its fixes staged
      if(refused.length)notify(`${n} of ${left.length} proposed. Not sent, and kept as unsent changes: ${refused.join(' ')}`,'warning',undefined,undefined,undefined,{undoOnWarning:true,stay:true});
      else notify(n===1?`Proposed 1 rule (${done[0].name}); it applies once another authorised person approves it.`:`Proposed ${plural(n,'rule')}; each applies once another authorised person approves it.`,
        'success',undefined,undefined,n===1&&proposedId?{label:'Open proposal',run:()=>go(ruleNotice(proposedId,()=>done[0],done[0].name).hash)}:undefined);
      await refresh();},'Propose',intro);
  }

  // ---- Drawing ----
  /** Redraw the table; a box, toggle or button that had keyboard focus hands it to the same control in the new table
   *  (by its key, else its name), so ticking with Space or opening a rule with Enter does not drop focus to the page. */
  function draw(){
    save();if(bench&&!bench.listed()){if(s.mode==='rules')visible=leavesOf(groupsOf(shown()));selectionShown();return;}
    // Selection, expansion and wrapping keep the place being read; a different result set starts at its first row.
    const scope=JSON.stringify([s.mode,s.q,s.filters,s.conditions,s.group,s.sort,s.then_sort]),keepPosition=scope===treePosition?.scope,layout=s.mode==='rules'?'rules':'issues';
    // Native scroll events already keep the horizontal position for a new result set. Reading the old viewport here
    // would lay out a preceding search's whole table just before replacing it. Same-scope actions still capture
    // native coordinates directly, including a programmatic scroll immediately followed by a row action.
    // Rules and issues have different columns: entering the other layout starts with its identifying facts visible.
    const previous=keepPosition?body.querySelector<HTMLElement>('.rt-scroll'):null,left=treePosition?.layout===layout?(previous?.isConnected?previous.scrollLeft:treePosition.left):0,top=previous?.isConnected?previous.scrollTop:treePosition?.top??0;
    const a=document.activeElement as HTMLElement|null,key=a&&body.contains(a)?a.dataset.key||a.getAttribute('aria-label'):null;
    if(s.mode==='rules')drawRules();else drawAttention();
    const scroll=body.querySelector<HTMLElement>('.rt-scroll');
    if(scroll){
      treePosition={scope,layout,left,top:keepPosition?top:0};
      if(scroll.isConnected)restoreRulesScroll(target);
      // Native coordinates also survive a server refresh (acknowledge/Undo), scoped to this account and result set.
      scroll.addEventListener('scroll',()=>{if(scroll.isConnected&&treeStore===store&&treeSession===sessionKey()&&treePosition?.scope===scope)
        treePosition={scope,layout,left:scroll.scrollLeft,top:scroll.scrollTop};});
    }else treePosition={scope,layout,left,top:0};
    // On the next frame, when the table is laid out anyway (focusing now would force a layout of a 1,000-line table).
    if(key&&!a!.isConnected)requestAnimationFrame(()=>{if(document.activeElement&&document.activeElement!==document.body)return;
      body.querySelector<HTMLElement>(`[data-key="${CSS.escape(key)}"],[aria-label="${CSS.escape(key)}"]`)?.focus({preventScroll:true});});
  }
  let lastPaint='';
  function paint(){
    const n=totalChanges(),held=n?bench?.held()||'':'';
    const paintKey=`${draftVersion()}|${n}|${held}`;
    if(paintKey!==lastPaint){
      lastPaint=paintKey;
      const on=all.filter(e=>isOn(e)).length,activeLine=(l:RuleLine)=>!v2||effective(l)==='active',inUse=all.filter(e=>isOn(e)&&linesOf(e).some(activeLine)),lineCount=all.filter(isOn).reduce((a,e)=>a+linesOf(e).filter(activeLine).length,0);
      relabel(proposeBtn,n?`Propose ${plural(n,'change')}`:'Propose');disabledWhy(proposeBtn,n?'':TERMS.nothingToPropose);if(held)disabledWhy(proposeBtn,held);proposeTip(proposeBtn,n);discardBtn.hidden=!n;simplify?.drafting(n>0);
      // The same count as the Rules view button (one predicate); how many of them are in force only when that differs.
      // What needs attention is said once, on the saved-view button (F-R1), not again here.
      const listed=all.filter(current).length;
      const nextStatus=[...(v2?[inUse.length!==listed?`${inUse.length} in force`:'']:[`${on} on`]),plural(lineCount,'line'),n?`${plural(n,'change')} not yet proposed`:''].filter(Boolean).join(' · ');
      if(status.textContent!==nextStatus)status.textContent=nextStatus;
    }
    toolbar.sync();
  }
  toolbar=build();
  redraw();
}
const cap=(t:string)=>t.charAt(0).toUpperCase()+t.slice(1);

/** Why a rule not in force cannot be switched on from the list yet ('' = it can): it needs a line, or a setting only the
 *  department can choose (on its page). */
const cannotStart=(e:Entry)=>{if(e.rule)return '';const missing=missingNeeds(e,settingsOf(e));
  return missing.length?`Choose ${missing.join(', ')} in Settings first`:draftView(e).lines.length||Object.keys(e.default_line?.numbers||{}).length?'':'Add a line first';};
/** Add rule's first group, before the families: what a department starting out sets first (rest, workload, people per
 *  session, days in a row). */
const COMMON=['duty_spacing','workload_limit','people_per_session','days_in_a_row'];
