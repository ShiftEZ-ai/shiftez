/** The Rules page: what needs attention first, then every rule as plain sentences built from its own lines
 *  (rule_catalogue.ts lineStatement), exceptions under the line they change. A rule opens to all its numbered lines with
 *  their tools: tri-state boxes rolling up line › rule › group › select-all, one selection bar. Every change goes into the
 *  rules' drafts and is proposed together ("Propose N changes"): one version per rule, each approved by another person. */
import {el,overflowMore,checkTarget,badge,CAPABILITY,iconButton,emptyLine,statusTone,disabledWhy,type BadgeTone,button,segmented,check,compact,confirmAction,empty,footerStatus,formatDate,icon,labelOf,notify,plural,relabel,routineReason,sectionHead,armed,closeOrphanPopover,keepFocus,type Child,type IconName,popup} from './dom.js';
import {TABLE_CONDITION_DEFINITIONS,type Conditions} from './generated.js';
import {command,sessionKey,sessionChanged,ApiError,type Undone} from './api.js';
import {savingMark,failedMark,conflict} from './loading.js';
import {collectionToolbar,conditionFilter,holds,joinFilter,mentions,savedViewItems,fetchViews,readViews,openingView,type SavedView,type SortKey} from './table_view.js';
import {selectionBar,type SelectionAction} from './selection_bar.js';
import {markOpen} from './side_panel.js';
import {setTriState,triStateOf} from './check_tree.js';
import {columnHeader,wrapAllColumns,columnGrip,sized,sizeColumn} from './table_menu.js';
import {ruleMark,safetyWords,proposalPanel,movedNotes,groupings,specificFirst,ruleLevels,capturedRuleLevels,whoWins,lineStatement,statementNodes,statementText,factsNode,inheritedNow,sameLead,besideLine,repeatedLines,ruleSettingFacts,placedLines,lockedLine,lockedRule,startLine,type Statement,type Placed,reachNode,levelOf,validFacets,effectiveOf,proposeTip,proposeButton,setsSafety,tickGates,unitText,appliesWord,numberLabel,measureText,periodText,countingEndText,displayLineNote,scopeWords,slotOf,measureWords,choiceWords} from './rule_catalogue.js';
import {unexplainedLine,type DepartmentRules,type RuleSummary} from './rules_explained.js';
import {levelBadge,levelWords} from './rule_view.js';
import {issueGlyph,levelCounts} from './issue_marker.js';
import {tagsFor} from './tags.js';
import {fullNameOf} from './person_label.js';
import {ruleProposing,ruleKey,redrawWhenSettled} from './bulk.js';
import {maySimplify,simplifyButton,simplifyPanel} from './rule_simplify.js';
import {RULE_ENDING_DAYS,TERMS} from './terms.js';
import {normalSearch,recordMatcher,searchWords,serverCapability,type SearchOptions,type SearchRecord} from './search.js';
import type {Context} from './forms.js';
import {conditionsText} from './conditions.js';
import {exportDialog} from './schedule_export.js';
import {rulesPackHost,type RuleScope} from './rules_pack.js';
import type {RuleLine,RulesViewSettings} from './generated.js';
import type {Row} from './types.js';
import {WAITING,linesOf,isOn,numberText,draftOf,draftView,keepDraft,discardDraft,rememberProposed,restoreProposedDrafts,changesOf,changesIn,changedRules,namer,treeText,numbersText,daysText,validText,
  newLine,newLinePicker,propose,moreActions,checkBeforeProposing,checkWords,changeList,missingNeeds,settingsOf,numbersPopover,datesDialog,barButton,outsideRules,outsideKind,retireOutside,safetyRetirement,otherPendingRules,retiredRules,capturedRulesContext,ruleViewKey,validNode,olderPending,olderEffect,mayReviewOlder,reviewOlder,
  type Catalogue,type Entry,type Issue,type Fix,type Options,type Chosen,type Namer,type Draft,type Outside} from './rule_catalogue.js';
import {lastIncludedDate} from './date_picker.js';
import {ruleNotice,writeAddress} from './routes.js';
import {mayDecide} from './independence.js';
import {chooseRule} from './rule_start.js';
import {impossibleRules,otherConflicts,refusedAt,holdRefusal,IMPOSSIBLE} from './rule_warnings.js';
import {glanceIcon,glanceLine,glanceNodes,glanceOf,glanceSays,plainLine,type GlanceLine} from './rule_glance.js';
import {askMatcher,markMatches,type Asked} from './ask_words.js';

// Made when used: the catalogue and this list import each other, so its words are not there while this file loads.
const words=()=>({ruleMark,statementText,scopeWords,daysText,validText,slotOf,measureWords,choiceWords});
type Mode=NonNullable<RulesViewSettings['mode']>;
/** `order`: the columns after Rule / who, as moved (Move left / right). `filters` + `conditions`: the shared Filter's
 *  tree (table_view.ts conditionFilter); `then_sort`: sort keys after `sort`. */
/** `widths`: columns the person resized (px); a named view keeps the contract's columns (TABLE_CONDITION_DEFINITIONS
 *  `rule-tree`), the others (Reach, the issue columns) stay on this device. */
type State={search_options?:SearchOptions;
  /** Set once a kept state has moved to the Question default (Why panel v2); a grouping chosen after that stays. */question_default?:boolean;mode:Mode;q:string;filters:Record<string,string[]>;conditions:Conditions|null;group:string;sort:SortKey|null;then_sort:SortKey[];open:string[];wrap:string[];hidden:string[];order:string[];widths:Record<string,number>};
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
// The open Rules page's print watch; a new render replaces it.
let printWatch:AbortController|null=null;
// Which kinds of rules outside the catalogue are open, and whose names are all shown, for this visit.
const outsideOpen=new Map<string,boolean>(),outsideNames=new Set<string>();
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
/** An issue with no stored record behind it: it is fixed by changing a line, never picked or acknowledged. */
const FIXED_ID='cannot:';
const pickable=(x:Pick<Issue,'id'>)=>!x.id.startsWith(FIXED_ID);
/** Issue kinds, in the order the server sorts them, with their words. */
/** `level`: the Fix list level each kind counts as (the footer's words). An issue carries facts only, no level of its own
 *  (rule_lines.attention), so this map is its one source; the tone only colours the badge. */
export const KINDS:Record<string,{label:string;tone:BadgeTone;about:string;level:'must'|'could'}>={
  inherits:{label:'Inherits a conflict',tone:'err',level:'must',about:'a blank number taken from a broader line contradicts the line’s own'},
  shadowed:{label:'Applies to no one',tone:'warn',level:'could',about:'more specific lines replace every number it sets, for all its people today'},
  both:{label:'Both apply',tone:'warn',level:'could',about:'equally specific lines both count; the stricter number binds'},
  duplicate:{label:'Duplicate',tone:'err',level:'must',about:'the same who, where and days twice'},
  ending:{label:'Ending soon',tone:'info',level:'could',about:`valid dates end within ${RULE_ENDING_DAYS} days`},
  counting_ends:{label:'Counting ends early',tone:'warn',level:'could',about:'a counting period ends before the line stops applying'},
  cannot_be_met:{label:IMPOSSIBLE.cannot_be_met.mark,tone:'warn',level:'could',about:'no session can meet both mandatory lines; both still apply'},
  never_matches:{label:IMPOSSIBLE.never_matches.mark,tone:'warn',level:'could',about:'no session can match this line'},
  nobody:{label:'Reaches nobody',tone:'',level:'could',about:'no active person matches today'},
  blocks:{label:'Blocks a draft',tone:'err',level:'must',about:'a mandatory line causes schedule issues'}};
/** A kind's words; one the server adds before this client knows it still shows, under its own name (never dropped). */
const kindOf=(k:string)=>KINDS[k]||{label:k.charAt(0).toUpperCase()+k.slice(1).replace(/_/g,' '),tone:'' as BadgeTone,about:'',level:'could' as const};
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
  const never=(d as {never_matches?:{sentence:string}[]}).never_matches??[];
  if(never.length)out.push('Lines that can never apply','',...never.map(x=>`- ${x.sentence}`),'');
  if(conflicts.length)out.push('Conflicts','',...conflicts.map(c=>`- ${c.sentence}${c.line_refs.length===2?` Lines #${c.line_refs[0]} and #${c.line_refs[1]}.`:''}`),'');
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
/** Whether a catalogue attention item is actionable from the Rules list (excludes pure safety overlaps and unreachable items). */
export function isActionableIssue(x:Issue,byId:ReadonlyMap<string,Entry>,day:string,effective:(l:RuleLine)=>string=l=>effectiveOf(l,day)):boolean{
  const e=byId.get(x.catalogue_id);
  if(!e||!e.rule||!isOn(e))return false;
  if(x.rule_id&&String(e.rule.id)!==String(x.rule_id))return false;
  const live=new Map(linesOf(e).map(l=>[l.id,l]));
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
  return (data.attention||[]).filter(x=>(opts.includeAcknowledged||!x.acknowledged)&&(!opts.applied||!opts.applied.has(x.id))&&isActionableIssue(x,byId,data.day,eff));
}
/** Whether a "reaches nobody" issue is only about today: the line names its own dates (a date or a date list), so nobody
 *  matching it before they come is what was asked for, not a fault. Read from the line's own conditions, never counted here. */
export function onlyOtherDates(x:Pick<Issue,'kind'|'line_ids'>,ls:readonly RuleLine[]):boolean{
  const dated=(node:unknown):boolean=>!!node&&typeof node==='object'&&(Array.isArray(node)?node.some(dated):
    'conditions' in node?dated((node as {conditions:unknown}).conditions):
      ['date','date_set_ids'].includes(String((node as {field?:unknown}).field))&&!['none','is_not','empty'].includes(String((node as {op?:unknown}).op)));
  return x.kind==='nobody'&&x.line_ids.length>0&&x.line_ids.every(id=>{const l=ls.find(y=>y.id===id);return !!l&&(dated(l.where)||dated(l.who));});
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

/** The Rules list's saved views (one shared read per session, table_view.ts fetchViews). */
export const ruleTreeViews=()=>fetchViews<Saved>('rule-tree');
/** `byQuestion`: the server's department projection (GET /api/rules-explained?group_by=question): the questions A–F in
 *  its order, one sentence per rule and the conflicts; null while that route is not served. */
export function rulesDatabase(ctx:Context,target:HTMLElement,data:Catalogue,o:Options,canEdit:boolean,refresh:()=>Promise<void>,byQuestion:DepartmentRules|null=null,
    sourceControl?:()=>HTMLElement|'',sourceLabel?:string){
  const captured=data.source?.kind==='snapshot';
  const openTag=captured?undefined:o.openTag;
  const ruleView=(e:Entry)=>captured?{on:isOn(e),lines:linesOf(e),settings:settingsOf(e)}:draftView(e);
  const ruleChanges=(e:Entry)=>captured?0:changesOf(e);
  const appliedOf=(e:Entry)=>captured||ruleChanges(e)?undefined:e.applied_strengths;
  const store=`${STORE}.${ctx.me.identity_id}.${ctx.me.department.id}`;
  if(treeSession!==sessionKey()||treeStore!==store){state=null;viewId='';preset='';treePosition=null;applied.clear();outsideOpen.clear();outsideNames.clear();treeSession=sessionKey();treeStore=store;}
  if(!state){const {viewId:id='',...kept}=read<State&{viewId?:string}>(store,{...DEFAULT,filters:{}});
    // Question became the default grouping (Why panel v2): a device that kept the old default (Family) moves to it once
    // (a missing grouping already reads the new default); widths, wraps and the rest stay, and a grouping chosen since is kept.
    if(!kept.question_default){if(kept.group==='family')kept.group='question';kept.question_default=true;write(store,{...kept,viewId:id});}state={...kept,conditions:kept.conditions||null,then_sort:kept.then_sort||[],widths:kept.widths||{}};viewId=id;}
  const s=state;
  const openWaiting=new URLSearchParams(location.hash.split('?')[1]||'').get('status')==='waiting';
  if(openWaiting){viewId='';preset='';s.mode='rules';s.filters={state:[WAITING]};s.conditions=null;write(store,{...s,viewId});}
  const clearWaitingQuery=()=>{if(new URLSearchParams(location.hash.split('?')[1]||'').get('status')==='waiting')writeAddress('#rules');};
  // By question needs the projection; when its read failed (rule_catalogue.ts says so) the list groups by family.
  const grouping=(v:State=s)=>v.group==='question'&&!byQuestion?'family':v.group;
  // A rule's summary by its catalogue entry: the first the server lists (its order), never a wording of our own.
  const summaries=new Map<string,RuleSummary>();for(const r of byQuestion?.rules??[])if(r.catalogue_id&&(!summaries.has(r.catalogue_id)||r.unexplained))summaries.set(r.catalogue_id,r);  // an unexplained row is never hidden by an explained twin (DL-037)
  const questionOf=(e:Entry,v:State=s)=>grouping(v)==='question'?summaries.get(e.id):undefined;
  // The catalogue entry says it; only a rule mixing safety and other kinds needs the server's line-aware answer.
  // A lock shows from the lines themselves too: it never waits for, or goes missing with, the question headings' read.
  const safe=(e:Entry)=>e.mixed_safety?!!summaries.get(e.id)?.safety||linesOf(e).some(l=>lockedLine(e,l)):!!e.safety;
  // DL-037: a fact about the rules, said in every grouping.
  const unexplainedCount=()=>[...summaries.values()].filter(r=>r.unexplained).length;
  const names=namer(ctx),all=data.entries,byId=new Map(all.map(e=>[e.id,e])),families=new Map(data.families.map(f=>[f.id,f.name]));
  // Catalogue v2 defaults to current lines; retained empty/off/ended data is available in the collection filter.
  const validity=new Map(captured?all.flatMap(e=>Object.entries(e.line_validity||{})):[]);
  const effective=(l:RuleLine)=>validity.get(l.id)?.effective??effectiveOf(l,data.day);
  const v2=data.catalogue_version===2,ended=(l:RuleLine)=>v2&&effective(l)==='ended';
  // Read through draftView (no copy of every line per question): the list asks these several times per rule per draw.
  const availability=(e:Entry)=>!ruleView(e).lines.length?'Empty':!isOn(e)?'Off':ruleView(e).lines.every(ended)?'Ended only':'In use';
  const current=(e:Entry)=>!!e.proposed||ruleChanges(e)>0||isOn(e)&&ruleView(e).lines.some(l=>!ended(l));
  // the list has no columns; a saved view's column settings (wrap, hidden, order, widths) load and are ignored.
  // Line facets stay in Filter and line sorts in Sort.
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
  const properties=(attention:boolean):Record<string,[string,string[],string]>=>{
    const all:Record<string,[string,string[],string]>=attention?{kind:['Issue',Object.keys(KINDS).map(k=>KINDS[k].label),'Issue'],rule:['Rule',[...new Set(actionableAll.map(x=>byId.get(x.catalogue_id)?.name||''))],'Issue']}
      :{state:['Rule state',['On','Off',WAITING,'Changed'],'Rule'],family:['Family',data.families.map(f=>f.name),'Rule'],issue:['Checks',['Overlaps',`Ends within ${RULE_ENDING_DAYS} days`,'Needs attention'],'Rule'],
        availability:['Availability',['In use','Empty','Off','Ended only'],'Rule'],
        ...Object.fromEntries(Object.entries(LINE_FACETS).map(([k,[label]])=>[k,[`Lines: ${label}`,facetValues(k),'Lines']]))};
    return Object.fromEntries(Object.entries(all).filter(([k])=>k in RULE_TREE));};
  const tree=(v:State=s)=>joinFilter(v.filters,v.conditions);
  const choice=()=>'multiple_choice' as const;
  const save=()=>write(store,{...s,viewId});
  if(!captured)for(const id of [...applied]){const e=all.find(x=>x.rule?.id===id.split(':')[1]);if(!e||!changesOf(e))applied.delete(id);}
  const liveByRule=new Map(all.map(e=>[e.id,new Map(linesOf(e).map(l=>[l.id,l]))]));
  // The server's warnings that no session can meet two lines, or match one: shown with the other issues and beside each line.
  // They block nothing, and nobody can wave them away: only changing a line ends them.
  const cannot=captured?[]:impossibleRules(data,byQuestion,id=>all.find(e=>String(e.rule?.id)===id)?.id);
  const actionableAll=[...actionableIssues({...data,attention:cannot.map((x):Issue=>({id:`${FIXED_ID}${x.catalogue_id}:${x.line_ids.join(':')}`,kind:x.kind,rule_id:String(x.rule_id||''),catalogue_id:x.catalogue_id!,lines:x.lines,line_ids:x.line_ids,
    people:null,facts:{message:x.message} as unknown as Row,fixes:[],fingerprint:'',acknowledged:null}))},{effective}),...actionableIssues(data,{includeAcknowledged:true,effective})];
  const laterOnly=new Set(actionableAll.filter(x=>onlyOtherDates(x,linesOf(byId.get(x.catalogue_id)!))));  // said apart, never as faults
  const issues=()=>actionableAll.filter(x=>!x.acknowledged&&!laterOnly.has(x)&&(captured||!applied.has(x.id))),acked=actionableAll.filter(x=>x.acknowledged);
  const attentionCount=attentionLineCount;
  /** One number for actionable items needing attention, matching the Needs attention view. */
  const attentionTotal=()=>attentionCount(issues())+overtimeOff.length;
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
    notify(on?`${plural(list.length,'issue')} acknowledged for everyone.`:`${plural(list.length,'acknowledgement')} taken back.`,'success',{label:'Undo',run:()=>void send(!on,'',!on)});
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
    confirmAction(`Acknowledge ${plural(list.length,'issue')}`,hasOverlap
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
  const lines=(e:Entry)=>ruleView(e).lines;
  const leaves=(e:Entry)=>{const l=lines(e);return l.length?l.map(x=>'l:'+x.id):['r:'+e.id];};
  const totalChanges=()=>all.reduce((n,e)=>n+ruleChanges(e),0);
  if(!captured)o.setLeave?.(()=>{const n=totalChanges();return n>0&&`${plural(n,'change')} not yet proposed. Propose ${n===1?'it':'them'}, or leave again (they are kept here until you discard them).`;});
  const go=(view:string)=>{o.setLeave?.(null);o.navigate(view);};

  // ---- Header: Which rule applies?, Discard and Propose N changes ----
  // The button waits for the work (busy while the check runs) and reports what stops it: never a silent press.
  const proposeBtn=proposeButton(()=>proposeAll());
  const discardBtn=armed(button('Discard changes',()=>{for(const e of changedRules(all))discardDraft(e.id);applied.clear();redraw();},'secondary'),'Discard all?');
  // Rules in force the list has no row for: their own group, never left out (outsideRules).
  const outside=captured?[]:outsideRules(ctx,data).sort((a,b)=>a.name.localeCompare(b.name,undefined,{numeric:true}));
  const overtimeOff=o.overtimeOff?outside.filter(x=>x.policy&&o.overtimeOff!.of(x.policy).length):[],offIds=new Set(overtimeOff.map(x=>x.id));
  const context=captured?capturedRulesContext(ctx,data):otherPendingRules(ctx,all,o,refresh);
  const pendingExceptions=(ctx.catalogues.exceptions||[]).filter(r=>r.status==='proposed').length;
  // How many are shown (E13: one place, the footer, as on every list); the totals follow it.
  const status=el('span',{class:'footer-total'}),count=el('span',{class:'dt-count muted',role:'status'});
  const body=el('div',{class:'rt-body'}),bar=selectionBar({label:'Selected rules and lines'});
  const views=el('div',{class:'rs-views',role:'group','aria-label':'Show'});
  const holder=el('div',{class:'rt'}),marks=ruleViewKey(),keyRoot=marks.watch(body);  // the key after the list it explains
  const wrapKeys=()=>ISSUE_COLS.map(c=>c.key);  // only Needs attention is a table
  const allWrapped=()=>wrapKeys().every(key=>s.wrap.includes(key));
  const setWrapped=(key:string,on:boolean)=>{s.wrap=s.wrap.filter(k=>k!==key);if(on)s.wrap.push(key);changed();};
  const setWrapAll=(on:boolean)=>{const keys=wrapKeys();s.wrap=s.wrap.filter(k=>!keys.includes(k));if(on)s.wrap.push(...keys);changed();};
  const simplify=captured?null:simplifyButton(ctx,refresh,o);
  // One primary action: Add rule, or Propose while there are changes to send. Which rule applies? answers the page's other
  // question; the rest is one ⋯ menu that says what waits (RUL-02). Pending proposals without a row keep their own panel
  // there; they are rows of Waiting for approval too, counted from the same list.
  const older=captured?[]:olderPending(ctx,all),otherPending=older.length;
  const add=canEdit?addRule():'';
  target.append(sectionHead('Rules','',
    ...(!captured&&o.whichRule?[compact(button('Which rule applies?',()=>o.whichRule!('',all),'secondary'),'search')]:[]),
    moreActions('More rule actions',[
      ...(!captured&&o.exceptions?[compact(button(pendingExceptions?`Exceptions (${pendingExceptions} pending)`:'Exceptions',()=>o.exceptions!(),'secondary'),'shield')]:[]),
      ...(!captured&&o.staffing?[compact(button('Duty staffing approvals',()=>o.staffing!(),'secondary'),'clock')]:[]),
      // Print or export (rules_pack.ts): the rules this view (or a saved one) lists, as in force, on paper or in plain words.
      compact(button('Print or export…',()=>exportDialog(rulesPackHost({ctx,data,names,byQuestion,views:saved.map(v=>({id:v.id,name:v.name})),scope,sourceLabel})),'secondary'),'printer'),
      context,simplify||'',captured?null:retiredRules(ctx,all,o)],(!captured&&o.exceptions?pendingExceptions:0)+(context?otherPending:0)),
    ...(canEdit?[discardBtn,proposeBtn]:[]),add),
    ...(captured?[]:movedNotes(all,names,()=>void refresh())),holder,footerStatus(count,status));
  /** Add rule: what to control, in plain words, each kind with its own first sentence; the rule opens on a new line. */
  function addRule(){const b:HTMLButtonElement=button('Add rule',()=>chooseRule({choices:all.filter(e=>e.authorable!==false).map(e=>({id:e.id,name:e.name,about:e.description,group:families.get(e.family)||e.family,common:COMMON.includes(e.id),
      safety:!!e.safety,inUse:current(e)?lines(e).filter(l=>!ended(l)).length:0,example:starter(e),blocked:e.proposed?'A change is waiting for approval':ruleProposing(ruleKey(e))?'A change is being proposed':''})),
      pick:id=>{const e=byId.get(id)!;go(e.proposed||ruleProposing(ruleKey(e))?`rules/${id}`:`rules/${id}/${startLine(e)}`);}}),'primary');return b;}
  /** A kind's usual first line as its sentence ("Everyone: at least 11 hours’ rest between duties"); '' when only the
   *  department can say it (its settings come first). */
  function starter(e:Entry):string{const l=newLine(e);if(!Object.values(l.numbers||{}).length||missingNeeds(e,settingsOf(e)).length||Object.entries(l.numbers).some(([k,n])=>k!=='apply'&&n.value==null))return '';
    return statementText(lineStatement(ctx,e,l,names,settingsOf(e)),l,names,3);}
  let saved:SavedView<Saved>[]=[],viewsError:unknown=null;
  const loadSaved=()=>{void readViews<Saved>('rule-tree',saved).then(outcome=>{
    if(outcome.status==='unavailable'){viewsError=outcome.error;toolbar.sync();return;}
    viewsError=null;saved=outcome.data;const open=openWaiting?undefined:openingView('rule-tree',saved);
    if(open!==undefined&&((open?.id||'')!==viewId||!open&&!!preset)){viewId=open?.id||'';preset='';Object.assign(s,open?stateOf(open.definition):{...DEFAULT,filters:{},then_sort:[]});save();rebuild();return;}
    if(viewId&&!saved.some(x=>x.id===viewId)){viewId='';save();}toolbar.sync();
  }).catch(e=>{if(!sessionChanged(e))throw e;});};
  loadSaved();
  // Built once every helper below it is defined (its warn reads attentionNow at once): see the end of this function.
  let toolbar:ReturnType<typeof build>;
  function redraw(){said=new WeakMap();draw();paint();}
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
  const outsideSafe=(x:Outside)=>!!x.info?.safety||!!x.policy&&safetyRetirement(x.policy);
  const outsideLevel=(x:Outside)=>x.policy?String(x.policy.effective_severity??x.policy.definition.severity??'mandatory'):'';
  const outsideMatch=(x:Outside,p:string):boolean=>p==='Mandatory safety rules'?outsideSafe(x)
    :p==='Advisory and cover targets'?outsideLevel(x)==='advisory'||x.policy?.definition.rule.kind==='minimum_cover'||x.policy?.definition.rule.comparison==='target'
    :p==='Self-approved and recently changed'?isSelfApprovedOrRecent(x.policy):true;
  const openPreset=(name:string)=>{clearWaitingQuery();viewId='';preset=name;s.mode='rules';s.filters={};s.conditions=null;s.group=DEFAULT.group;selected.clear();picked.clear();rebuild();};
  const presetOf=(v:State)=>v===s&&!viewId?preset:'';
  /** The built-in views, each with its count: the four a reader asks for are the page's own tabs, all are in Saved views. */
  const builtins=()=>{const attention=s.mode!=='rules';return [{label:'All rules',count:all.filter(current).length+outside.length,on:!viewId&&!preset&&!attention&&!s.filters.state?.length,apply:()=>open('rules',{})},
      {label:'Needs attention',count:attentionTotal(),on:!viewId&&!preset&&s.mode==='attention',apply:()=>open('attention',{})},
      {label:'Acknowledged',count:acked.length,on:!viewId&&!preset&&s.mode==='acknowledged',apply:()=>open('acknowledged',{})},
      {label:WAITING,count:waitingCount(all,older),on:!viewId&&!preset&&!attention&&s.filters.state?.join()===WAITING,apply:()=>open('rules',{state:[WAITING]})},
      ...(['Mandatory safety rules','Advisory and cover targets','Self-approved and recently changed'] as const).map(label=>({
        label,count:all.filter(e=>presetMatch(e,label)).length+outside.filter(x=>outsideMatch(x,label)).length,on:!viewId&&preset===label,apply:()=>openPreset(label)}))];};
  const VIEW_WORDS:[string,string][]=[['All rules','All rules'],['Mandatory safety rules','Safety'],['Needs attention','Needs attention'],[WAITING,WAITING]];
  function drawViews(){const list=builtins();
    keepFocus(views,()=>views.replaceChildren(...VIEW_WORDS.map(([label,words])=>{const v=list.find(x=>x.label===label)!;
      const b=el('button',{type:'button',class:'rs-view','data-key':'view:'+label,'aria-pressed':String(v.on)},label==='Mandatory safety rules'?icon('lock'):label==='Needs attention'&&v.count?icon('alert'):label===WAITING&&v.count?icon('clock'):'',words,' ',el('span',{class:'rs-view-n'},String(v.count)));
      b.addEventListener('click',()=>v.apply());return b;})));}
  /** The toolbar for the view shown (Rules or Needs attention have their own filters, groups and sorts). */
  function build(){
    const attention=s.mode!=='rules';
    const on=()=>builtins().find(b=>b.on);
    const facets=properties(attention);
    drawViews();
    const t=collectionToolbar({label:'Rules',key:'rule-tree',
      saved:{name:()=>saved.find(x=>x.id===viewId)?.name||(on()&&on()!.label!=='All rules'?on()!.label:''),defaultName:()=>on()?.label||'Custom view',
        // DL-037: rules the explainer could not word are said once here too, beside what needs attention.
        warn:()=>[unexplainedCount()?TERMS.rulesUnexplained(unexplainedCount()):''].filter(Boolean).join(' · '),dirty:()=>{const a=saved.find(x=>x.id===viewId);return !!a&&dirty(a.definition);},
        unavailable:()=>viewsError?{error:viewsError,retry:loadSaved}:null,
        items:close=>savedViewItems<Saved>({key:'rule-tree',noun:'rules',saved,activeId:viewId,current:definition,dirty,
          builtins:builtins(),close,apply:v=>{clearWaitingQuery();viewId=v?.id||'';preset='';Object.assign(s,v?stateOf(v.definition):{...DEFAULT,filters:{},then_sort:[]});rebuild();},done:(next,id)=>{saved=next;viewsError=null;viewId=id;if(id)preset='';save();t.sync();},reset:()=>{clearWaitingQuery();preset='';Object.assign(s,{...DEFAULT,filters:{},then_sort:[],mode:s.mode});rebuild();}})},
      // Drawn once typing pauses (one letter used to draw nearly every line); Enter searches at once.
      search:{value:s.q,label:attention?'Search issues':'Search rules',placeholder:'Duty, clinic, person, rule or #tag',wait:200,onInput:q=>{s.q=q;},apply:()=>{draw();toolbar.sync();},
        // Own text: a rule's name and its lines' numbers, days and notes; related: the people, programmes, tags and
        // clinics its lines name (a picked one by id). Never who a rule binds: Which rule applies answers that.
        options:{value:()=>s.search_options,set:o=>{s.search_options=o;save();},can:LINE_SEARCH}},
      // The shared Filter (+ Add filter rule, And / Or, groups) over the Rules collection's properties.
      filter:conditionFilter({label:k=>facets[k]?.[0]||k,
        fields:()=>Object.entries(facets).map(([key,[label,values,group]])=>({key,label,group,kind:'multiple_choice' as const,choices:values.filter(Boolean).map(x=>({value:x,label:x}))})),
        get:()=>({filters:s.filters,conditions:s.conditions}),set:n=>{s.filters=n.filters;s.conditions=n.conditions;changed();},
        // The view's own filter (a saved view's, or Waiting for approval's): not counted, and Show all keeps it.
        baseline:()=>{const a=saved.find(x=>x.id===viewId);return a?{filters:a.definition.filters||{},conditions:a.definition.conditions||null}:{filters:on()?.label===WAITING?{state:[WAITING]}:{},conditions:null};}}),
      group:{options:attention?[{key:'kind',label:'Issue'}]:[...(byQuestion?[{key:'question',label:'Question'}]:[]),{key:'family',label:'Family'}],value:()=>attention?(s.group===''?'':'kind'):grouping(),active:()=>!attention&&(s.group!==DEFAULT.group||globalThis.innerWidth<=720&&!!grouping()),set:k=>{s.group=k||'';changed();}},  // the default grouping is no change; a phone's icon shows it (issue 798)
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
    keepFocus(holder,()=>{holder.replaceChildren(views,t.root,body,keyRoot,bar.root);});
    if(holder.isConnected)closeOrphanPopover();
    return t;
  }
  function definition():Saved{return definitionOf(s);}
  function dirty(d:Saved){return JSON.stringify(definitionOf(stateOf(d)))!==JSON.stringify(definition());}
  function open(mode:Mode,filters:Record<string,string[]>){clearWaitingQuery();viewId='';preset='';s.mode=mode;s.filters=filters;s.conditions=null;s.group=mode==='rules'?DEFAULT.group:'kind';selected.clear();picked.clear();rebuild();}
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
    const view=saved.find(x=>x.id===(id??viewId));
    if(id!==null&&!view)throw new Error('This saved view is no longer available. Choose another view.');
    const v=id===null?s:stateOf(view!.definition),attention=v.mode!=='rules',activePreset=presetOf(v);
    const entries=attention?[...new Set(issuesShown(v).list.map(x=>byId.get(x.catalogue_id)!))]:shown(v).map(x=>x.e);
    const name=view?.name||activePreset||(v.mode==='attention'?'Needs attention':v.mode==='acknowledged'?'Acknowledged':v.filters.state?.join()===WAITING?WAITING:v.filters.state?.length?'Custom view':'All rules');
    const facets=properties(attention),condition=tree(v),words=conditionsText(condition,(_,x)=>x,f=>facets[f]?.[0]||f);
    const {ruleSorts,compareLines}=sorting(v);
    return {name,entries,filters:[...(words?[words]:[]),...(v.q.trim()?[`Search: ${v.q.trim()}`]:[])],
      all:!attention&&!activePreset&&!condition&&!searching(v),sortRules:!attention&&!!ruleSorts.length,compareLines};
  }
  function changed(){save();draw();toolbar.sync();}

  // ---- Rules: families › rules › lines ----
  /** A line's own words (numbers, days, dates, note) and, apart, each record its who and where name (a person,
   *  programme, #tag, clinic, by name and by id; "except" ones too): never the joined sentence, never who it binds. */
  /** Each line's sentence, worked out once per draw (a draft edit draws again). */
  let said=new WeakMap<RuleLine,Statement>();
  const inhOf=(e:Entry)=>ruleChanges(e)?inheritedNow(e.inherited,ruleView(e).lines):e.inherited;
  const sayOf=(e:Entry,l:RuleLine):Statement=>{let x=said.get(l);if(!x)said.set(l,x=lineStatement(ctx,e,l,names,ruleView(e).settings,inhOf(e)?.[l.id],lineApplied(e,l)));return x;};
  const ownText=(e:Entry,l:RuleLine)=>[sayOf(e,l).what+sayOf(e,l).tail,numbersText(l,e.inherited?.[l.id],appliesWord(e)),unitText(e,l,settingsOf(e)),daysText(l),validText(l),displayLineNote(l.note,e.name)];
  const tagIds=new Map((ctx.catalogues.tags||[]).map(t=>[String(t.name).toLowerCase(),String(t.id)]));
  const operands=(t:Conditions|null|undefined):{field:string;value:string}[]=>(t?.conditions||[]).flatMap(c=>'conditions' in c?operands(c):(c.values||[]).map(v=>({field:c.field,value:String(v)})));
  // The rule's own tags (Configuration › Tags, kind policies) relate each of its lines, as the server's policy_lines search
  // does (search.projected_matches _tagged_policies): the version shown (e.rule), never a proposal's or an older one's.
  // The Rules route holds tag_members (app.ts awaits ensureCatalogues, complete or an error), so none is no membership.
  const ruleTags=(e:Entry):Row[]=>e.rule?tagsFor(ctx,'policies',String(e.rule.id)):[];
  const lineRecord=(e:Entry,l:RuleLine,tagged:()=>Row[]):SearchRecord=>{const named=()=>[...operands(l.who),...operands(l.where)];
    return {own:()=>ownText(e,l),id:l.id,related:()=>[...named().map(x=>names.tag(x.value)?.name??(x.field==='tags'?x.value.replace(/^#/,''):names.label(x.field,x.value))),...tagged().map(t=>t.name)],
      // A tag is named by its id or (older lines) its name: either finds a picked tag.
      refs:()=>[...named().flatMap(x=>x.field==='tags'?[x.value,tagIds.get(x.value.replace(/^#/,'').toLowerCase())||'']:[x.value]),...tagged().map(t=>t.id)]};};
  /** A line's words as read, its rule's name and tags apart (`note`: only the note says it). */
  const textOf=(e:Entry,l:RuleLine):{text:string;note:string}=>{const own=ownText(e,l),note=own.pop()||'';
    return {text:[treeText(l.who,names,'Everyone'),treeText(l.where,names,'All clinics'),...ruleTags(e).map(t=>'#'+t.name),...own].join(' · '),note};};
  type Search={name:(text:string|undefined)=>boolean;line:(e:Entry,l:RuleLine)=>boolean;/** Only the line's note says it. */noteOnly?:(e:Entry,l:RuleLine)=>boolean;asked:Asked|null};
  let lastSearch:{q:string;said:unknown;found:Search}|null=null;
  /** One test of a rule (by its name) or its lines against the search and its options; null when nothing is searched. */
  const searching=(v:State=s):Search|null=>{const o=normalSearch(v.search_options);
    if(o){// Each rule's tags are read once per search pass, not once per line.
      const m=recordMatcher(v.q,o),tags=new Map<string,Row[]>(),tagged=(e:Entry)=>()=>{let t=tags.get(e.id);if(!t)tags.set(e.id,t=ruleTags(e));return t;};
      return m?{name:text=>!!text&&m({own:()=>[text]}),line:(e,l)=>m(lineRecord(e,l,tagged(e))),asked:askMatcher(v.q,true)}:null;}
    if(!v.q.trim())return null;
    if(lastSearch?.q===v.q&&lastSearch.said===said)return lastSearch.found;
    // Every word asked for, in the line or its rule's name together; nothing says so: the text as typed, inside words too.
    const texts=new Map<RuleLine,{text:string;note:string}>(),of=(e:Entry,l:RuleLine)=>{let t=texts.get(l);if(!t)texts.set(l,t=textOf(e,l));return t;};
    const by=(asked:Asked):Search=>({asked,name:text=>!!text&&asked.all(text),line:(e,l)=>{const t=of(e,l);return (asked.some(t.text)||asked.some(t.note))&&asked.all(t.text,t.note,e.name);},
      noteOnly:(e,l)=>!asked.all(of(e,l).text,e.name)});
    const whole=by(askMatcher(v.q)!),found=all.some(e=>whole.name(e.name)||lines(e).some(l=>whole.line(e,l)))?whole:by(askMatcher(v.q,true)!);
    lastSearch={q:v.q,said,found};return found;};
  const endsIn=(l:RuleLine)=>l.ends_on?Math.round((Date.parse(l.ends_on+'T12:00:00Z')-Date.parse(data.day+'T12:00:00Z'))/86400000)-1:null;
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
    issue:[...(hasActionableOverlap(e)?['Overlaps']:[]),...(lines(e).some(l=>{const d=endsIn(l);return d!==null&&d>=0&&d<=RULE_ENDING_DAYS;})?[`Ends within ${RULE_ENDING_DAYS} days`]:[]),...(issuesOf(e).length?['Needs attention']:[])]});
  type Shown={e:Entry;lines:{line:RuleLine;n:number}[];hit:boolean};
  const shownLeaves=(x:Shown)=>!editable(x.e)?[]:x.lines.length?x.lines.map(({line})=>'l:'+line.id):leaves(x.e);
  function sorting(v:State){
    const sorts=v.sort?[v.sort,...v.then_sort]:[],lineSorts=sorts.filter(([k])=>k in LINE_SORT),ruleSorts=sorts.filter(([k])=>['name','reach','lines'].includes(k));
    const compareLines=(e:Entry,a:RuleLine,b:RuleLine)=>{
      if(!lineSorts.length)return specificFirst(a)-specificFirst(b);
      for(const [k,dir] of lineSorts){const n=LINE_SORT[k](e,a).localeCompare(LINE_SORT[k](e,b),undefined,{numeric:true})*(dir==='desc'?-1:1);if(n)return n;}
      return 0;
    };
    return {ruleSorts,compareLines};
  }
  function shown(v:State=s):Shown[]{
    const q=searching(v),out:Shown[]=[],t=tree(v),keys=t?[...new Set(fieldsOf(t))].filter(k=>k in LINE_FACETS):[];
    // Retired data (empty, off, ended) shows once the Filter asks for it.
    const widen=mentions(t,'availability')||mentions(t,'state',['Off'])||mentions(t,'valid',['Ended']),endedToo=mentions(t,'valid',['Ended'])||mentions(t,'availability',['Ended only']);
    // Each sort key in turn: the rule keys order the rules, the line keys the lines within their rule.
    const {ruleSorts,compareLines}=sorting(v),activePreset=presetOf(v);
    for(const e of all){
      if(activePreset&&!presetMatch(e,activePreset))continue;
      if(!current(e)&&!widen)continue;
      const f=facetsOf(e) as Record<string,string[]>,have=(l?:RuleLine)=>(k:string)=>k in LINE_FACETS?l?[LINE_FACETS[k][1](l,e)].flat():[]:f[k]||[];
      // Filtered by a line's values: the rule shows (open) with its matching lines.
      let ls=lines(e).map((line,n)=>({line,n})).filter(x=>!ended(x.line)||endedToo);
      if(activePreset==='Advisory and cover targets')ls=ls.filter(x=>isAdvisoryOrTargetLine(e,x.line));
      if(activePreset==='Mandatory safety rules'&&e.mixed_safety)ls=ls.filter(x=>levelOf(x.line,appliedOf(e)?.[x.line.id])==='Mandatory');
      if(t&&keys.length){ls=ls.filter(x=>holds(t,have(x.line),choice));if(!ls.length&&(lines(e).length||!holds(t,have(),choice)))continue;}
      else if(t&&!holds(t,have(),choice))continue;
      // Unsorted, a rule's lines read most specific first (as on its page): the line that wins comes first.
      ls.sort((a,b)=>compareLines(e,a.line,b.line));
      if(!q){out.push({e,lines:ls,hit:keys.length>0});continue;}
      // A rule's name or, grouped by question, the server's sentence for it (LEAD-UIUX: search matches both).
      const hits=ls.filter(x=>q.line(e,x.line)),byName=q.name(e.name)||!hits.length&&q.name(questionOf(e,v)?.summary_sentence);
      if(byName||hits.length)out.push({e,lines:byName?ls:hits,hit:!byName});
    }
    if(ruleSorts.length)out.sort((a,b)=>{for(const [by,dir] of ruleSorts){
      const n=(by==='name'?a.e.name.localeCompare(b.e.name):by==='reach'?a.e.people-b.e.people:lines(a.e).length-lines(b.e).length)*(dir==='desc'?-1:1);if(n)return n;}return 0;});
    return out;
  }
  /** A search that finds one rule opens it; several stay short, each a press from its matching lines. */
  let onlyHit='';
  const isOpen=(x:Shown)=>s.open.includes(x.e.id)||x.hit&&onlyHit===x.e.id;
  const wrapped=(key:string)=>s.wrap.includes(key)?' dt-wrap':'';
  /** What select-all and a group's box pick: the lines shown (an empty rule is picked by its own box, never by
   *  select-all, so "Rule on" cannot switch on rules with no lines). */
  const lineLeaves=(rows:Shown[])=>rows.flatMap(shownLeaves).filter(k=>k.startsWith('l:'));
  /** The list's head: select every line shown, and open or close every rule (no column headings). */
  function header(rows:Shown[]){
    const keys=lineLeaves(rows),allOpen=rows.length>0&&rows.every(isOpen),asked=!!searching()?.asked;
    const toggleAll=iconButton('All rules',allOpen?'narrow':'widen',()=>setOpen(rows.map(x=>x.e.id),!allOpen),{class:'bare rt-toggle-all','data-tip':allOpen?'Close every rule':'Open every rule','data-key':'toggle-all','aria-expanded':String(allOpen)});
    // The heads carry the words the rows then leave out.
    return el('div',{class:'rt-lhead rg-grid'},canEdit?box('Select all lines shown',keys,linesSelectWhy(rows,keys)):el('span',{}),el('span',{},'Rule'),el('span',{class:'rg-say'},el('span',{},'Limits'),el('span',{class:'rg-count'},asked?'Lines':'')),el('span',{class:'rg-marks'},toggleAll));
  }
  /** A column's width (Needs attention), kept with the view; undefined: back to its content's. */
  function setWidth(key:string,w:number|undefined){if(w)s.widths={...s.widths,[key]:w};else{const {[key]:_,...rest}=s.widths;s.widths=rest;}save();toolbar.sync();}
  function grip(key:string,label:string){return columnGrip({label:`${label} column`,width:()=>s.widths[key],keep:w=>setWidth(key,w),size:(w,g)=>sizeColumn(g.closest('table')!,key,w)});}
  /** A tri-state box over some leaves (lines, or a rule without lines). */
  // Every box drawn, with the leaves it stands for: a tick updates them in place (a redraw of the whole table per tick
  // cost a second at department scale).
  let boxes:[HTMLInputElement,string[]][]=[],picks:[HTMLElement,Entry][]=[];
  function box(label:string,keys:string[],why=''){
    const b=el('input',{type:'checkbox',class:'bulk-check','aria-label':label}) as HTMLInputElement;
    setTriState(b,triStateOf(keys.filter(k=>selected.has(k)).length,keys.length));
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
    for(const [n,e] of picks){const all=lines(e).length,mine=leaves(e).filter(k=>selected.has(k)).length;n.textContent=mine&&all?`${mine} of ${all} selected`:'';}
    selectionShown();
  }
  function setOpen(ids:string[],on:boolean){s.open=on?[...new Set([...s.open,...ids])]:s.open.filter(id=>!ids.includes(id));
    if(ids.length===1){save();patchRule(ids[0]);toolbar.sync();}else changed();}
  /** One rule drawn again in place (opened, closed, switched): the rest of the list is left as it is. */
  function patchRule(id:string){
    const old=body.querySelector<HTMLElement>(`li.rt-item[data-rule="${CSS.escape(id)}"]`);
    const rows=shown(),x=rows.find(r=>r.e.id===id);
    if(!old||!x||s.mode!=='rules'){draw();return;}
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
      el('span',{class:'rt-conflict-in'},issueGlyph('error'),el('span',{},c.sentence,refs.length===2?` Lines #${refs[0]} and #${refs[1]}.`:''),
        ids.length?button('Open both',()=>setOpen(ids,true),'secondary small'):''));
  }
  // Reach is today's: only an active line matching no one today ("No one") hides its blank-strength candidates.
  // Lines that start later or have ended still have a known strength from applied_strengths; the rule summary uses
  // the exact same condition so rule and line badges always agree.
  const reachesNoOne=(e:Entry,l:RuleLine)=>e.reach[l.id]===0&&effective(l)==='active';
  const lineApplied=(e:Entry,l:RuleLine)=>reachesNoOne(e,l)?undefined:appliedOf(e)?.[l.id];
  // The live read's applied strengths describe the rule in force: a changed draft reads as before until it is checked.
  const levels=(e:Entry,lines:RuleLine[])=>captured?capturedRuleLevels(lines):ruleLevels(e,lines,appliedOf(e),false,l=>reachesNoOne(e,l));
  /** One rule: its name with what changes what happens (safety, strength, Off, waiting, changes, attention), over what it
   *  says: closed, its first sentences and how many more there are; open, every line with its tools. */
  const MATCHES=6;
  let allMatches=new Set<string>(),alsoShown=false,laterShown=false,askedFor='';
  /** What a rule's row shows of its lines: the usual limit and the groups that differ. A line that is not in force today, or
   *  is switched off, is only counted. */
  const glances=(x:Shown):GlanceLine[]=>{const rule=ruleView(x.e).settings,all=ruleSettingFacts(ctx,x.e,rule,names);
    // A setting for every line that no number says makes each of them more than a number too.
    return placed(x).map(p=>{const st=sayOf(x.e,p.line);return glanceLine(words(),x.e,p.line,all.length?{...st,facts:[...st.facts,...all]}:st,lineStatement(ctx,x.e,plainLine(p.line),names),names,rule,data.day);});};
  // For everyone everywhere, no one today only means narrower lines cover all of them: it is still the usual limit.
  const holdsToday=(e:Entry)=>(l:RuleLine)=>effective(l)==='active'&&(!l.who?.conditions?.length&&!l.where?.conditions?.length||!reachesNoOne(e,l))&&!Object.values(l.numbers||{}).every(n=>n.level==='off');
  const conflictsOf=(e:Entry)=>captured||!e.rule?.id?[]:otherConflicts(byQuestion?.conflicts||[],cannot).filter(c=>c.rule_ids.includes(String(e.rule!.id)));
  function ruleItem(x:Shown,rows:Shown[]):HTMLElement{
    const e=x.e,d=ruleView(e),ls=d.lines,openNow=isOpen(x),region=`rt-lines-${e.id}`;
    const mine=leaves(e).filter(k=>selected.has(k)).length,on=d.on&&(!!e.rule||ls.length>0);
    const picked=el('span',{class:'rt-picked'},mine&&ls.length?`${mine} of ${ls.length} selected`:'');picks.push([picked,e]);
    const changes=ruleChanges(e),problems=issuesOf(e),att=attentionWords(problems),kept=ls.filter(l=>!ended(l)),asked=searching()?.asked;
    // What it says, once: a lock for safety, a number for its limit, a chip for each group that differs.
    const g=glanceOf(glances(x),holdsToday(e),l=>e.reach[l.id]||0),said=glanceSays(g,x.lines.length,openNow),n=x.lines.length;
    const title=el('div',{class:'rt-title'},
      captured?el('strong',{},e.name):button(e.name,()=>go('rules/'+e.id),'',{class:'link-button rt-rule-link'}),
      safe(e)&&kept.some(l=>lockedLine(e,l,inhOf(e)?.[l.id]))?lockMark(e,kept):'',
      // Off in words, for every reader; a rule that is on says nothing.
      on?'':ruleMark(badge('Off','neutral','rt-off'),'off'),
      summaries.get(e.id)?.unexplained?unexplainedLine(TERMS.ruleUnexplainedShort):'');
    // The limit and its groups are one button: the row opens where it is read. Its name is the sentences.
    const nodes=ls.length?glanceNodes(words(),g,n,asked):[el('span',{class:'rg-chips muted'},'No lines yet')];
    const count=el('span',{class:'rg-count'+(asked&&n!==ls.length?' is-part':'')},n===ls.length?plural(n,'line'):`${n} of ${ls.length}`);
    const toggle=!ls.length?el('div',{class:'rg-say'},...nodes,count):rowToggle(e.id,openNow,region,`${e.name} lines: ${said}`,...nodes,count);
    if(ls.length)toggle.addEventListener('click',ev=>{if(x.hit&&onlyHit===e.id&&openNow){onlyHit='';setOpen([e.id],false);}else setOpen((ev as MouseEvent).altKey?rows.map(r=>r.e.id):[e.id],!openNow);});
    const decide=e.proposed&&ctx.permits(CAPABILITY.APPROVER)&&mayDecide(ctx.me,'rule.activate',e.proposed.created_by===ctx.me.identity_id);
    const mark=(cls:string,glyph:IconName,text:string,label:string,run:()=>void,key:string,attrs:Record<string,string>={})=>{const b=badge('','',cls+' rg-mark',{as:'button',icon:glyph,tip:label,...(key?{'data-rule-mark':key}:{}),...attrs});b.append(...(text?[el('span',{'aria-hidden':'true'},text)]:[]),el('span',{class:'sr-only'},`${e.name}: ${label}`));b.addEventListener('click',run);return b;};
    const conflicts=conflictsOf(e);
    const marksHere=el('div',{class:'rg-marks'},picked,
      changes?(()=>{const b=badge('','info','rg-mark',{icon:'edit',tip:`${plural(changes,'change')} not proposed`});b.append(el('span',{'aria-hidden':'true'},String(changes)),el('span',{class:'sr-only'},`${plural(changes,'change')} not proposed`));return b;})():'',
      conflicts.length?mark('err rt-conflict-mark','alert',String(conflicts.length),conflicts.map(c=>c.sentence).join(' '),()=>setOpen(rows.filter(r=>r.e.rule?.id&&conflicts.some(c=>c.rule_ids.includes(String(r.e.rule!.id)))).map(r=>r.e.id),true),''):'',
      att?mark(`${statusTone('attention')} rt-att`,'alert',String(attentionCount(problems)),att,()=>open('attention',{rule:[e.name]}),''):'',
      e.proposed?mark('info rt-waiting-chip','clock','',decide?`${WAITING}: review the change`:WAITING,()=>proposalPanel(ctx,e,names,()=>refresh()),'waiting',popup('dialog')):'');
    const row=el('div',{class:'rt-row rg-grid'},canEdit?box(`Select ${e.name}`,shownLeaves(x),ruleSelectWhy(e)):el('span',{}),el('div',{class:'rg-rule'},glanceIcon(e.id),title),toggle,marksHere);
    const item=el('li',{class:'rt-item'+(d.on?'':' is-off'),'data-rule':e.id},row);
    if(openNow){const facts=factsNode(ruleSettingFacts(ctx,e,d.settings,names)),lines=linesRegion(x,region);
      if(facts)lines.prepend(el('p',{class:'rt-all-lines muted'},'Every line: ',facts));
      if(ls.length>1&&!asked)lines.append(el('p',{class:'rs-how muted'},icon('help'),whoWins(e)));
      if(conflicts.length)lines.prepend(el('ul',{class:'rt-conflicts'},...conflicts.map(c=>conflictItem(c,rows))));
      item.append(lines);}
    if(asked)markMatches(title.querySelector<HTMLElement>('.rt-rule-link')||title,asked);
    return marks.stamp(item);
  }
  /** The lock on a rule's row. One that covers only some of its lines says how many: it never looks like all of them. */
  function lockMark(e:Entry,kept:RuleLine[]):HTMLElement{
    const {text,tip,n}=safetyWords(e,kept,inhOf(e));
    return ruleMark(el('span',{class:'rg-lock rk-lockmark',role:'img','aria-label':`${text}. ${tip}`,'data-tip':`${text}. ${tip}`},icon('lock'),n<kept.length?el('small',{'aria-hidden':'true'},`${n}/${kept.length}`):''),'safety');
  }
  const placed=(x:Shown,only?:Shown['lines']):Placed[]=>{const flat=[s.sort,...s.then_sort].some(k=>!!k&&k[0] in LINE_SORT),items=only||x.lines;
    if(flat)return items.map(i=>({line:i.line,n:i.n,depth:0,except:false}));
    // What a line changes is the resolver's word for the rule in force: a line this draft changed or added stands alone.
    const live=ruleChanges(x.e)?new Map(linesOf(x.e).map(l=>[l.id,JSON.stringify(l)])):null,same=(id:string)=>{const l=ruleView(x.e).lines.find(y=>y.id===id);return !!l&&live!.get(id)===JSON.stringify(l);};
    const replaces=!live?x.e.line_replaces:Object.fromEntries(Object.entries(x.e.line_replaces||{}).filter(([id])=>same(id)).map(([id,r])=>[id,r.filter(y=>same(y.replaced_line_id))]));
    return placedLines(ruleView(x.e).lines,replaces,new Set(items.map(i=>i.line.id)),l=>treeText(l.who,names,'',2),l=>effective(l)!=='active'||x.e.reach[l.id]===0);};
  /** The one sentence of a line, wherever this page shows it: subject first, then what its Settings say apart. */
  const sentence=(e:Entry,p:Placed):HTMLElement=>el('span',{class:'rs-text'},...statementNodes(sayOf(e,p.line),p.line,names,p.except));
  /** Its strength where the rule's lines differ: the one level its numbers share, else each number's in words; a locked
   *  safety line says it is always mandatory, a cover target that it is a preference. */
  function strengthOf(e:Entry,l:RuleLine,every=false):Child[]{
    if(captured)return capturedRuleLevels([l]).map(v=>levelBadge(v));
    if(reachesNoOne(e,l)&&Object.values(l.numbers||{}).every(n=>n.level==null))return [];
    const all=sayOf(e,l).levels.filter(x=>x.level!==null&&(every||x.level!=='mandatory')),one=new Set(all.map(x=>x.level)).size<=1;
    return one&&all.length===sayOf(e,l).levels.filter(x=>x.level!==null).length?all.slice(0,1).map(x=>levelBadge(x.level)):all.flatMap(x=>[' ',el('span',{class:'rs-of'},numberLabel(e,x.key,true)),' ',levelBadge(x.level)]);
  }
  /** What is not plain about a line today: not started, ended, ending, new, changed, reaching no one, applying twice (only
   *  in the opened rule: closed, its row counts those lines once as needing attention). */
  function stateFlags(e:Entry,l:RuleLine,live?:Map<string,string>,own=false):Child[]{
    // In an opened rule they have a place of their own, so they stay plain; after a sentence they are set apart from it.
    const quiet=(words:string)=>own?el('span',{class:'muted'},words):badge(words,'neutral');
    const days=endsIn(l),at=effective(l),reached=e.reach[l.id],saved=live?live.get(l.id):linesOf(e).find(x=>x.id===l.id)&&(ruleChanges(e)?JSON.stringify(linesOf(e).find(x=>x.id===l.id)):JSON.stringify(l));
    const state=saved===undefined?'New':saved!==JSON.stringify(l)?'Changed':'';
    return [state?badge(state,'info'):'',at==='future'?ruleMark(quiet('Starts later'),'starts_later'):at==='ended'?ruleMark(quiet('Ended'),'ended'):'',
      ...(own?issues().filter(x=>x.line_ids.includes(l.id)&&!['both','ending','nobody'].includes(x.kind)):[]).map(x=>badge(kindOf(x.kind).label,kindOf(x.kind).level==='must'?'err':'warn','rt-problem',{icon:'alert',tip:what(x)})),
      own&&(e.line_overlaps?.[l.id]||[]).some(ov=>isActionableOverlap(e,l,ov,liveByRule.get(e.id)||new Map(),data.day,effective))?badge('Overlaps','warn','',{icon:'alert'}):'',
      days!==null&&days>=0&&days<=RULE_ENDING_DAYS?badge(`Ends in ${plural(days,'day')}`,'warn','',{icon:'alert'}):'',at==='active'&&reached===0?reachNode(reached,l,data.day):''].filter(Boolean);
  }
  /** An opened rule's lines: each sentence, an exception under the line it changes (placedLines); a chosen line sort keeps
   *  its own flat order. */
  function linesRegion(x:Shown,id:string):HTMLElement{
    const e=x.e,ls=ruleView(e).lines,live=new Map(linesOf(e).map(l=>[l.id,JSON.stringify(l)]));
    const region=el('div',{class:'rt-lines',id,role:'region','aria-label':`${e.name} lines`}),every=placed(x),asked=!!s.q.trim()&&x.hit,again=repeatedLines(ls);
    // What was asked for: the first matches of each rule, so every rule that has one is near the top.
    const cut=asked&&!openOnScreen&&!allMatches.has(e.id)&&every.length>MATCHES+1,order=cut?every.slice(0,MATCHES):every;
    const at=(i:number,depth:number):[HTMLElement[],number]=>{const out:HTMLElement[]=[];
      while(i<order.length&&order[i].depth===depth){const p=order[i];out.push(lineItem(e,p,live,again));i++;
        if(i<order.length&&order[i].depth>depth){const [kids,next]=at(i,order[i].depth);i=next;out.push(el('li',{class:'rt-sub'},el('ol',{class:'rt-lns rt-exc','aria-label':`${plural(kids.filter(k=>k.matches('.rt-ln')).length,'exception')} to line ${p.n+1}`},...kids)));}}
      sameLead(out);return [out,i];};
    if(order.length)region.append(el('ol',{class:'rt-lns','aria-label':`${e.name}: ${plural(order.length,'line')}`},...at(0,0)[0]));
    if(cut)region.append(el('div',{class:'rt-new'},button(`Show ${plural(every.length-MATCHES,'more line')}`,()=>{allMatches.add(e.id);patchRule(e.id);},'',{class:'link-button','data-key':'matches:'+e.id,'aria-label':`Show ${plural(every.length-MATCHES,'more line')} of ${e.name}`})));
    if(editable(e)&&!s.q){const add:HTMLButtonElement=button('+ Add a line or an exception',()=>{const d=draftOf(e);newLinePicker(ctx,e,add,d,()=>{keepDraft(e,d);if(!d.on&&!e.rule)d.on=true;s.open=[...new Set([...s.open,e.id])];redraw();},lid=>o.navigate(`rules/${e.id}/${lid}`));},'',{class:'link-button rt-add','aria-label':`+ New line in ${e.name}`});
      region.append(el('div',{class:'rt-new'},add));}
    else if(canEdit&&e.proposed&&!s.q)region.append(el('div',{class:'rt-new'},disabledWhy(button('+ Add a line or an exception',()=>undefined,'',{class:'link-button rt-add','aria-label':`+ New line in ${e.name}`}),`${e.name} already has a change waiting for approval`,
      [' · ',button('Open it',()=>proposalPanel(ctx,e,names,()=>refresh()),'',{class:'link-button',...popup('dialog')})])));
    return region;
  }
  function lineItem(e:Entry,p:Placed,live:Map<string,string>,again:Map<string,number>){
    const l=p.line,n=p.n,reached=e.reach[l.id],flags=stateFlags(e,l,live,true);
    const inh=inhOf(e),lock=safe(e)&&lockedLine(e,l,inh?.[l.id])&&!lines(e).every(x=>ended(x)||lockedLine(e,x,inh?.[x.id]))?[ruleMark(el('span',{class:'rk-lockmark',role:'img','aria-label':TERMS.safetyLineProtection,'data-tip':TERMS.safetyLineProtection},icon('lock')),'safety'),' ']:[];
    const strength=marks.numbers(el('span',{class:'rt-ln-after'},...strengthOf(e,l)),false);
    const run=()=>go(`rules/${e.id}/${l.id}`);
    const sayNode=el('span',{class:'rt-ln-say'},...lock,sentence(e,p),besideLine(sayOf(e,l).facts,again.get(l.id),displayLineNote(l.note,e.name))),asked=searching()?.asked;
    // The words asked for are marked where they are read; a name behind "+N" or a tag of the rule is said, so no line is
    // listed without its reason.
    if(asked&&!markMatches(sayNode,asked)){const why=[...operands(l.who),...operands(l.where)].map(x=>names.label(x.field,x.value)).concat(ruleTags(e).map(t=>'#'+t.name)).filter(t=>asked.some(t));
      if(why.length){const said=el('span',{class:'rs-facts'},`Includes ${why.slice(0,3).join(', ')}${why.length>3?` and ${why.length-3} more`:''}`);markMatches(said,asked);sayNode.append(said);}}
    const item=el('li',{class:'rt-ln'+(flags.some(f=>f instanceof HTMLElement&&/^(New|Changed)$/.test(f.textContent||''))?' rc-changed':''),'data-line':l.id},
      canEdit?box(`Select line ${n+1} of ${e.name}`,['l:'+l.id],ruleSelectWhy(e)):el('span',{}),
      el('span',{class:'rt-n','aria-label':`${e.name} · Line ${n+1}`},String(n+1)),
      sayNode,
      el('span',{class:'rt-ln-flags'},strength,...flags),
      // How many people it reaches today, where that is not simply everyone.
      el('span',{class:'rt-ln-reach muted'},l.who?.conditions?.length&&reached?plural(reached,'person','people'):''),
      el('span',{class:'rt-ln-open'},captured?'':iconButton(`Open line ${n+1} of ${e.name}`,editable(e)?'edit':'chevronRight',run,{class:'bare','data-tip':editable(e)?'Edit this line':'Open this line'})));
    return item;
  }
  const needRow=(glyph:'clock'|'alert'|'calendar',rule:string,text:string,action:HTMLElement,line='')=>el('li',{class:'rs-need','data-glyph':glyph},el('span',{class:'rs-need-mark','aria-hidden':'true'},icon(glyph)),
    el('div',{class:'rs-need-text'},el('span',{},el('strong',{},rule),' · ',line?`${line}. `:'',text)),action);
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
    // A safety rule in force is never switched off here (from the bar neither): retiring it is the governed way to end it.
    if(!on&&lockedRule(e)){notify(`${e.name} is a safety rule: it stays on. An approver can retire it, with a second approval.`,'info');return false;}
    d.on=on;keepDraft(e,d);
    // Only this rule's row changes, unless a search or filter may now hide or show it, a sort may move it, or its lines
    // changed (its first line: the family's box must pick it too).
    if(!s.q.trim()&&!tree()&&!s.sort&&d.lines.length===lineCount){patchRule(e.id);paint();}else redraw();return true;
  }
  /** What the search asks about, where it names a duty or place, or a kind of people: the lines in force that name none
   *  hold there too. Read from the lines as they stand (an empty where is every session, an empty who everyone); which
   *  line wins for one person is the server's to say (Which rule applies?). */
  function alsoFor(asked:Asked,rows:Shown[]):{side:'where'|'who';rows:Shown[];also:number;other:number}|null{
    const named=(kinds:string[])=>kinds.some(k=>(ctx.catalogues[k]||[]).some(r=>asked.all(labelOf(r))));
    const side=named(['assignment_types','services','locations'])?'where':named(['categories','capabilities','programmes'])?'who':null;
    if(!side)return null;
    const listed=new Set(rows.flatMap(x=>x.lines.map(i=>i.line.id))),out:Shown[]=[];let other=0;
    for(const e of all.filter(x=>isOn(x)&&current(x))){
      const mine=ruleView(e).lines.map((line,n)=>({line,n})).filter(x=>!listed.has(x.line.id)&&effective(x.line)==='active');
      const wide=mine.filter(x=>!x.line[side]?.conditions?.length&&!sayOf(e,x.line).subject&&!(side==='where'&&namesPlace(e,x.line)));
      other+=mine.length-wide.length;if(wide.length)out.push({e,lines:wide,hit:true});}
    return {side,rows:out,also:out.reduce((n,x)=>n+x.lines.length,0),other};
  }
  /** A line (or its rule) whose settings name duty types or places is about those, though its where is open. */
  const namesPlace=(e:Entry,l:RuleLine)=>/"[a-z_]*(?:type|service|location)_ids?":(?:"[^"]|\["[^"])/.test(JSON.stringify([ruleView(e).settings,l.settings||{}]));
  /** The answer to a search in a few words, before its lines: how many say it, what else holds there, and the people it
   *  names (their own answer is one press away). */
  function answer(found:Search,rows:Shown[],also:ReturnType<typeof alsoFor>):HTMLElement|''{
    const q=s.q.trim(),asked=found.asked;if(!asked||captured&&!rows.length)return '';
    const n=rows.reduce((a,x)=>a+x.lines.length,0),said=`“${asked.words.join(' ')}”`;
    const people=o.whichRule&&!captured&&q.length>1?(ctx.catalogues.people||[]).filter(p=>asked.all(fullNameOf(p))):[];
    const parts:Child[]=[];
    const bits:Child[]=[];
    if(rows.length)bits.push(el('span',{},el('strong',{},plural(n,'line')),` in ${plural(rows.length,'rule')} ${n===1?'says':'say'} ${said}`));
    if(also?.also){const b=button(alsoShown?'Hide':'Show',()=>{alsoShown=!alsoShown;draw();},'',{class:'link-button','data-key':'also','aria-expanded':String(alsoShown),'aria-label':`${alsoShown?'Hide':'Show'} the ${plural(also.also,'line')} for ${also.side==='where'?'every clinic and duty':'everyone'}`});
      bits.push(el('span',{'data-tip':also.side==='where'?`They name no clinic or duty, so they cover ${said} too unless a narrower line changes that`:`They apply to everyone, so to ${said} too unless a narrower line changes that`},el('strong',{},String(also.also)),also.side==='where'?' for every clinic ':' for everyone ',b));}
    if(also?.other)bits.push(el('span',{class:'muted'},`${also.other} about something else`));
    if(bits.length)parts.push(el('p',{class:'rs-counts'},...bits));
    if(people.length)parts.push(el('p',{class:'rs-people'},el('span',{class:'muted'},'What applies to:'),...people.slice(0,4).map(p=>button(fullNameOf(p),()=>o.whichRule!(String(p.id),all),'secondary small')),people.length>4?el('span',{class:'muted'},`and ${plural(people.length-4,'other person','other people')}: type more of the name`):''));
    return parts.length?el('div',{class:'rs-answer',role:'group','aria-label':'Answer'},...parts):'';
  }
  function drawRules(){
    boxes=[];picks=[];
    const question=searching();if(s.q!==askedFor){askedFor=s.q;allMatches=new Set();alsoShown=false;}
    const rows=shown();onlyHit=rows.length===1&&rows[0].hit?rows[0].e.id:'';
    const also=question?.asked&&!tree()&&!presetOf(s)?alsoFor(question.asked,rows):null,said=question?answer(question,rows,also):'';
    // By question: the server's groups A–F in its order, with its letters and labels as sent; a rule it does not explain
    // (not in force) after them. By family: the catalogue's families.
    const asked=grouping()==='question'?[...byQuestion?.groups??[]].sort((a,b)=>a.order-b.order):[];
    // A rule only a line's own note answers comes last, under its own heading.
    const inNote=question?.noteOnly?rows.filter(x=>x.hit&&x.lines.every(i=>question.noteOnly!(x.e,i.line))):[],noted=new Set(inNote);
    const main=noted.size?rows.filter(x=>!noted.has(x)):rows;
    const groups:{id:string;name:string;rows:Shown[]}[]=grouping()==='question'
      ?[...asked.map(g=>({id:g.key,name:g.label,rows:main.filter(x=>summaries.get(x.e.id)?.question_group===g.key)})),
        {id:'not-in-force',name:'Not in force',rows:main.filter(x=>!asked.some(g=>g.key===summaries.get(x.e.id)?.question_group))}].filter(g=>g.rows.length)
      :grouping()==='family'?data.families.map(f=>({id:f.id,name:f.name,rows:main.filter(x=>x.e.family===f.id)})).filter(g=>g.rows.length):[{id:'',name:'',rows:main}];
    if(inNote.length)groups.push({id:'in-a-note',name:'Only in a note',rows:inNote});
    if(also&&alsoShown)groups.push({id:'also',name:also.side==='where'?'Every clinic and duty':'Everyone',rows:also.rows});
    const sections=groups.map(g=>{
      const list=el('ul',{class:'rt-list'});
      for(const x of g.rows)list.append(ruleItem(x,rows));
      if(!g.id)return el('section',{class:'rt-q'},list);
      // The group's tri-state box says how much of it is selected.
      const keys=lineLeaves(g.rows),head=`rt-q-${g.id}`;
      return el('section',{class:'rt-q','aria-labelledby':head},el('div',{class:'rt-qhead'},canEdit?box(`Select ${g.name}`,keys,linesSelectWhy(g.rows,keys)):el('span',{}),
        el('h3',{id:head},g.name),el('span',{class:'dt-group-count'},String(g.rows.length))),list);
    });
    // Older-kind proposals after the catalogue's groups, in a section of their own with no heading: each row names its kind.
    const olders=olderShown(older,tree(),searching()?.name);
    if(olders.length)sections.push(el('section',{class:'rt-q'},el('ul',{class:'rt-list','aria-label':plural(olders.length,'older rule')+' waiting for approval'},...olders.map(olderItem))));
    // Rules in force without a row of their own: every view and search reads them too. A filter on what only the
    // catalogue's lines have cannot answer for them, so it says how many it left out.
    const filter=tree(),preset=presetOf(s),asks=outside.filter(x=>(!preset||outsideMatch(x,preset))&&(!question||[x.name,outsideKind(x).name,outsideSay(x)].some(question.name)));
    const kept=!filter?asks:asks.filter(()=>holds(filter,k=>k==='state'?['On']:k==='availability'?['In use']:[],choice));
    if(kept.length)sections[v2?'push':'unshift'](outsideSection(kept));
    const unread=filter&&!kept.length&&asks.length&&fieldsOf(filter).some(k=>k!=='state'&&k!=='availability')?el('p',{class:'rt-out-left muted'},`${plural(asks.length,'rule')} in force outside the catalogue ${asks.length===1?'is':'are'} not covered by this filter. `,
      button('Show all rules',()=>open('rules',{}),'',{class:'link-button','data-key':'outside-all'})):'';
    const n=rows.reduce((a,x)=>a+x.lines.length,0);
    const listed=all.filter(current).length+olderShown(older,tree()).length+outside.length,shownCount=rows.length+olders.length+kept.length;
    count.textContent=(shownCount===listed?plural(listed,'rule'):`${shownCount} of ${listed} rules`)+(s.q?` · ${plural(n,'line')}`:'')
      +(sourceLabel?` · ${sourceLabel}`:'');
    // A search answers in its own words above the lines; the filtered strip is for filters.
    toolbar.shown(said&&!tree()?listed:shownCount,listed,['rule','rules']);
    const filtered=!!s.q.trim()||!!normalSearch(s.search_options)?.reference||Object.values(s.filters).some(v=>v.length)||!!s.conditions;
    // One list, no table and no columns: nothing is empty and nothing scrolls sideways.
    body.replaceChildren(shownCount||alsoShown?el('div',{class:'table-scroll rt-scroll',tabindex:0,'aria-label':'Rules and their lines'},said,rows.length?header(rows):'',...sections,unread)
      :!filtered&&!preset?firstRules()
      :el('div',{class:'table-scroll rt-scroll',tabindex:0,'aria-label':'Rules and their lines'},said,unread,empty(all.length?'No matching rules':'No rules',all.length?searchWords(s.search_options)||'Clear the search or a filter.':'',null,'search')));
    if(kept.length)markOpen(body);
    selectionShown();
  }
  /** No rules yet: what a department usually sets first, each as the sentence it would start with. */
  function firstRules():HTMLElement{
    if(!canEdit)return empty('No rules yet','',null,'rules');
    const first=COMMON.flatMap(id=>byId.get(id)||[]);
    if(!first.length)return empty('No rules yet','Add rule starts one.',null,'rules');
    return el('section',{class:'rs-first'},el('h3',{},'Start with a common rule'),el('p',{class:'muted'},'Overlap and basic staffing checks always apply. Each rule you add applies once another person approves it.'),
      el('ul',{},...first.map(e=>{const b=el('button',{type:'button',class:'rs-first-rule'},el('strong',{},e.name),el('span',{},starter(e)||e.description));
        b.addEventListener('click',()=>go(`rules/${e.id}/${startLine(e)}`));return el('li',{},b);})));
  }
  /** What a rule without a row asks, in words ('' when only the server's facts about it are here). */
  const outsideSays=new Map<string,string>();
  function outsideSay(x:Outside):string{let t=outsideSays.get(x.id);if(t===undefined)outsideSays.set(x.id,t=x.policy?olderEffect(ctx,x.policy):'');return t;}
  /** Rules in force outside the catalogue: one row for each kind, opened to what they say. Rules that say the same are told
   *  once with their names; each name opens the rule's details, where it is changed, approved and retired as before. */
  const FEW=6,NAMES=8;
  /** The proposal that would replace this rule, when one waits. */
  const changeOf=(x:Outside)=>older.find(p=>p.definition?.replaces_id===x.id||(p.definition?.merged_ids||[]).includes(x.id));
  function outsideSection(list:Outside[]):HTMLElement{
    const kinds=new Map<string,Outside[]>();for(const x of list){const k=outsideKind(x).key,of=kinds.get(k);if(of)of.push(x);else kinds.set(k,[x]);}
    const head='rt-q-outside',off=list.filter(x=>offIds.has(x.id));
    return el('section',{class:'rt-q rt-out','aria-labelledby':head},el('div',{class:'rt-qhead'},el('span',{}),el('h3',{id:head},'Also in force, outside the catalogue'),el('span',{class:'dt-group-count'},String(list.length)),el('span',{class:'grow'}),
      off.length>1&&canEdit&&o.overtimeOff?.fix?button('Switch overtime back on…',()=>o.overtimeOff!.fix!(off.map(x=>x.policy!)),'secondary small',{'data-key':'overtime-on'}):'',
      maySimplify(ctx)?button('Move into the catalogue…',()=>simplifyPanel(ctx,refresh),'secondary small',{'data-key':'move'}):''),
      el('ul',{class:'rt-list'},...[...kinds.values()].sort((a,b)=>outsideKind(a[0]).name.localeCompare(outsideKind(b[0]).name)).map(of=>outsideKindRow(of,list.length<=FEW||!!searching()))));
  }
  /** A row that opens where it is read: its words are the button. */
  function rowToggle(key:string,openNow:boolean,region:string,label:string,...parts:Child[]):HTMLElement{
    return el('button',{type:'button',class:'rg-say rt-toggle','data-key':'toggle:'+key,'aria-expanded':String(openNow),'aria-controls':region,'aria-label':label},...parts);
  }
  function outsideKindRow(of:Outside[],few:boolean):HTMLElement{
    const {key,name,icon:glyph}=outsideKind(of[0]),region=`rt-out-${key.replace(/[^\w-]/g,'-')}`,openNow=outsideOpen.get(key)??few,asked=searching()?.asked;
    const told=new Map<string,Outside[]>();for(const x of of){const d=x.policy?.definition,k=JSON.stringify([outsideSay(x)||x.id,d&&[d.rule,d.scope,d.per_person,d.listed_only,d.overrides],outsideLevel(x),x.policy?.starts_on??x.info?.starts_on,x.policy?.ends_on??x.info?.ends_on,!!x.policy?.definition.workspace_id,offIds.has(x.id),changeOf(x)?.id]),same=told.get(k);if(same)same.push(x);else told.set(k,[x]);}
    const safeOnes=of.filter(outsideSafe).length,first=outsideSay(of[0])||of[0].name,off=of.filter(x=>offIds.has(x.id)).length;
    const lock=safeOnes?el('span',{class:'rg-lock rk-lockmark',role:'img','aria-label':TERMS.safetyLineProtection,'data-tip':TERMS.safetyLineProtection},icon('lock'),safeOnes<of.length?el('small',{'aria-hidden':'true'},`${safeOnes}/${of.length}`):''):'';
    const toggle=rowToggle('outside:'+key,openNow,region,`${name}: ${plural(of.length,'rule')}. ${first}${told.size>1?` · ${told.size-1} more`:''}`,
      el('span',{class:'rt-out-first'},openNow?'':el('span',{},first),!openNow&&told.size>1?el('span',{class:'rg-more'},`+${told.size-1}`):''),el('span',{class:'rg-count is-part'},plural(of.length,'rule')));
    toggle.addEventListener('click',()=>{outsideOpen.set(key,!openNow);draw();});
    const item=el('li',{class:'rt-item','data-outside':key},el('div',{class:'rt-row rg-grid'},el('span',{}),el('div',{class:'rg-rule'},el('span',{class:'rg-icon','aria-hidden':'true'},icon(glyph)),el('div',{class:'rt-title'},el('strong',{},name),lock)),toggle,
      el('div',{class:'rg-marks'},off?badge('','err','rg-mark',{icon:'alert',tip:`Overtime switched off: ${plural(off,'offer')}`}):'')));
    if(openNow)item.append(el('div',{class:'rt-lines',id:region,role:'region','aria-label':`${name} rules`},el('ul',{class:'rt-lns'},...[...told.values()].map(same=>outsideTold(same,safeOnes>0&&safeOnes<of.length)))));
    if(asked)markMatches(item,asked);
    return item;
  }
  /** Rules that say the same: the sentence once, what sets them apart from a rule simply in force, then their names. */
  function outsideTold(same:Outside[],lockHere:boolean):HTMLElement{
    const x=same[0],p=x.policy,starts=p?.starts_on??x.info?.starts_on,ends=p?.ends_on??x.info?.ends_on,left=ends?Math.round((Date.parse(ends+'T12:00:00Z')-Date.parse(data.day+'T12:00:00Z'))/86400000)-1:null;
    const id=same.map(y=>y.id).join(' '),more=same.length>NAMES&&!outsideNames.has(x.id);
    const retire=retireOutside(ctx,same.flatMap(y=>y.policy||[]),refresh),fix=offIds.has(x.id)&&canEdit?o.overtimeOff?.fix:undefined;
    const change=changeOf(x),openChange=(c:Row)=>{const b=badge('','info','rg-mark rt-waiting-chip',{as:'button',icon:'clock','data-rule-mark':'waiting',...(mayReviewOlder(ctx)?popup('dialog'):{})});
      b.append(WAITING,el('span',{class:'sr-only'},`: a change to ${x.name}`));b.addEventListener('click',()=>openOlder(c));return b;};
    const name=(y:Outside)=>o.openRule?button(y.name,()=>o.openRule!(y.policy||{id:y.id,name:y.name,revision:0},true),'',{class:'link-button rt-rule-link'}):el('span',{},y.name);
    return el('li',{class:'rt-out-one','data-kept-rule':id},
      el('div',{class:'rt-out-say'},lockHere&&outsideSafe(x)?el('span',{class:'rk-lockmark',role:'img','aria-label':TERMS.safetyLineProtection,'data-tip':TERMS.safetyLineProtection},icon('lock')):'',
        el('span',{},outsideSay(x)||`${plural(x.info?.lines||1,'line')}: open the rule to read ${x.info?.lines===1?'it':'them'}`),
        outsideLevel(x)==='advisory'?levelBadge('advisory',p?.severity_reason):'',
        p?.definition.workspace_id?badge('One rota only','neutral'):'',
        offIds.has(x.id)?badge('Overtime switched off','err','',{icon:'alert',tip:o.overtimeOff!.of(p!).join(' ')}):'',
        change?openChange(change):'',
        starts&&starts>data.day?badge(`Starts ${formatDate(starts)}`,'neutral'):'',
        left===null?'':left<0?badge('Ended','neutral'):left<=RULE_ENDING_DAYS?badge(`Ends in ${plural(left,'day')}`,'warn','',{icon:'alert'}):el('span',{class:'muted'},`Until ${formatDate(lastIncludedDate(ends!))}`)),
      el('div',{class:'rt-out-names'},...(more?same.slice(0,NAMES):same).map(name),
        more?overflowMore(same.length-NAMES,['rule','rules'],{open:()=>{outsideNames.add(x.id);draw();},attrs:{'data-key':'names:'+x.id}}):'',
        fix?button('Switch back on…',()=>fix(same.map(y=>y.policy!)),'secondary small'):'',
        retire?button(`Retire these ${same.length}…`,retire,'ghost small'):''));
  }
  const openOlder=(p:Row)=>mayReviewOlder(ctx)?void reviewOlder(ctx,p,refresh).catch(err=>notify((err as Error).message,'error',undefined,err)):o.openRule?.(p,true);
  /** An older-kind proposal: its name opens the decision panel Other pending rules' Review opens (check, Activate,
   *  Decline), with the same permissions; one who cannot check reads its rule sheet, as that panel's name link does. */
  function olderItem(p:Row):HTMLElement{
    const run=()=>openOlder(p);
    const title=el('div',{class:'rt-title'},button(labelOf(p),run,'',{class:'link-button rt-rule-link',...(mayReviewOlder(ctx)?popup('dialog'):{})}),
      badge('Older rule','neutral','rt-older'),badge(WAITING,'info','rt-waiting-chip',{icon:'clock','data-rule-mark':'waiting'}));
    // The row's columns (box, toggle, switch) stay empty: it has no lines and changes only through its decision.
    return marks.stamp(el('li',{class:'rt-item','data-older-rule':p.id},el('div',{class:'rt-row'},el('span',{}),
      el('div',{class:'rt-main'},title,el('div',{class:'rt-meta'},olderEffect(ctx,p))))));
  }
  /** The rules and lines picked, per rule (only rules that can change). */
  function chosen():Chosen{
    return all.filter(e=>editable(e)).flatMap(e=>{const ids=new Set(lines(e).filter(l=>selected.has('l:'+l.id)).map(l=>l.id));return ids.size?[{e,draft:draftOf(e),ids}]:[];});
  }
  const pickedRules=()=>all.filter(e=>editable(e)&&leaves(e).some(k=>selected.has(k)));
  function selectionShown(){
    if(s.mode!=='rules')return;
    const rules=pickedRules(),lineCount=chosen().reduce((a,g)=>a+g.ids.size,0),count=selected.size;
    const after=()=>{for(const g of chosen())keepDraft(g.e,g.draft);redraw();};
    const actions:SelectionAction[]=[
      {label:'Rule on',icon:'check',tip:'Turn the selected rules on',run:()=>{for(const e of rules)turn(e,true);}},
      {label:'Rule off',icon:'close',tip:'Turn the selected rules off (their lines are kept; safety rules stay on)',run:()=>{for(const e of rules)turn(e,false);}},
      ...(lineCount?[{label:'Numbers…',icon:'edit' as const,primary:true,run:()=>numbersPopover(barButton('Numbers…'),chosen(),after)},
        {label:'Valid dates…',icon:'calendar' as const,run:()=>datesDialog(chosen(),after)},
        {label:'Duplicate…',icon:'copy' as const,more:true,run:()=>datesDialog(chosen(),after,true)},
        {label:'Remove lines',icon:'trash' as const,danger:true,armed:true,run:()=>{for(const g of chosen()){g.draft.lines=g.draft.lines.filter(l=>!g.ids.has(l.id));keepDraft(g.e,g.draft);}selected.clear();redraw();}}]:[])];
    bar.show(count?{count,noun:['item','items'],detail:[plural(rules.length,'rule'),lineCount?plural(lineCount,'line'):''].filter(Boolean).join(' · '),actions,clear:()=>{selected.clear();syncSelection();}}:null);
  }

  // ---- Needs attention ----
  /** The issues a view lists (`shown`: before its search and filter). */
  function issuesShown(v:State=s){
    const shown=v.mode==='acknowledged'?acked:issues(),q=searching(v),t=tree(v);
    return {shown,list:shown.filter(x=>{const e=byId.get(x.catalogue_id);
      const f:Record<string,string[]>={kind:[KINDS[x.kind]?.label||x.kind],rule:[e?.name||'']};
      const hit=!q||(normalSearch(v.search_options)?[e?.name,KINDS[x.kind]?.label,what(x)].some(q.name):q.name([e?.name,KINDS[x.kind]?.label,what(x)].join(' ')))||!!e&&linesOf(e).some(l=>x.line_ids.includes(l.id)&&q.line(e,l));
      return hit&&(!t||holds(t,k=>f[k]||[],choice));})};
  }
  function drawAttention(){
    const {shown,list}=issuesShown();
    const tbody=el('tbody',{role:'rowgroup'});
    const kinds=s.group===''?[{kind:'',items:list}]:[...Object.keys(KINDS),...new Set(list.map(x=>x.kind).filter(k=>!KINDS[k]))].map(kind=>({kind,items:list.filter(x=>x.kind===kind)})).filter(g=>g.items.length);
    const pick=(label:string,ids:string[])=>{const b=el('input',{type:'checkbox',class:'bulk-check','aria-label':label}) as HTMLInputElement;
      setTriState(b,triStateOf(ids.filter(i=>picked.has(i)).length,ids.length));b.addEventListener('change',()=>{for(const i of ids)b.checked?picked.add(i):picked.delete(i);draw();});return checkTarget(b);};
    for(const g of kinds){
      if(g.kind)tbody.append(el('tr',{class:'dt-group rt-kind',role:'row'},el('td',{class:'dt-check',role:'cell'},canEdit?pick(`Select every ${kindOf(g.kind).label} issue`,g.items.filter(pickable).map(x=>x.id)):''),
        el('td',{colspan:'4',role:'cell'},badge(`${kindOf(g.kind).label} ${g.items.length}`,kindOf(g.kind).tone,'',{tip:cap(kindOf(g.kind).about)}))));  // each row says what happens
      for(const x of g.items)tbody.append(issueRow(x,pick));
    }
    // The Fix list's level words (DESIGN.md), from each kind's level (KINDS), never its badge tone.
    const must=list.filter(x=>kindOf(x.kind).level==='must').length;
    count.textContent=[levelCounts(must,list.length-must),sourceLabel].filter(Boolean).join(' · ');toolbar.shown(list.length,shown.length,['issue','issues']);
    const later=s.mode==='attention'&&!searching(s)&&!tree()?[...laterOnly].filter(x=>!x.acknowledged):[],laterLines=attentionCount(later);
    // Overtime offers outside the catalogue that a retired limit switched off: they have no line to fix here.
    const q=searching(s),offers=s.mode==='attention'&&!tree()?overtimeOff.filter(x=>!q||q.name(x.name)):[];
    body.replaceChildren(offers.length?el('ul',{class:'rs-needs','aria-label':'Overtime switched off'},...offers.map(x=>needRow('alert',x.name,o.overtimeOff!.of(x.policy!).join(' '),canEdit&&o.overtimeOff!.fix
        ?button('Switch back on…',()=>o.overtimeOff!.fix!([x.policy!]),'secondary small',{'aria-label':`Switch ${x.name} back on`}):button('Open',()=>o.openRule?.(x.policy!,true),'secondary small',{'aria-label':`Open ${x.name}`})))):'',
      list.length?el('div',{class:'table-scroll rt-scroll',tabindex:0,'aria-label':'Issues'},el('table',{class:'dt-table rt-table rt-issues',role:'table'},
      el('thead',{role:'rowgroup'},el('tr',{role:'row'},el('th',{class:'dt-check',role:canEdit?'columnheader':'cell',...(canEdit?{'aria-label':'Select'}:{})},canEdit?pick('Select every issue shown',list.filter(pickable).map(x=>x.id)):''),...ISSUE_COLS.map(c=>{
        const button=columnHeader({label:c.label,wrap:{on:s.wrap.includes(c.key),set:on=>setWrapped(c.key,on)},wrapAll:{on:allWrapped(),set:setWrapAll},
          get resetWidth(){return s.widths[c.key]?()=>{setWidth(c.key,undefined);draw();}:undefined;},
          keep:`.rt-body thead [data-key="column:${CSS.escape(c.key)}"]`});
        button.dataset.key='column:'+c.key;
        button.dataset.focusKey='rule-tree:col:'+c.key;
        const h=el('th',{scope:'col','aria-label':c.label,'data-col':c.key,role:'columnheader',class:wrapped(c.key).trim()},button,grip(c.key,c.label));sized(h,s.widths[c.key]);return h;
      }))),tbody))
      :shown.length?empty('No matching issues','Clear the search or a filter.',null,'check')
      :offers.length?''
      :s.mode==='acknowledged'?empty('Nothing acknowledged','Issues someone acknowledged show here for everyone, with who and when, until their lines change.',null,'check')
      :empty('Nothing needs attention',applied.size?'The remaining fixes are staged locally. Propose them for approval; the rules in force have not changed.':'No outstanding issues. Acknowledged issues remain in the Acknowledged view.',null,'check'),
      later.length?el('section',{class:'rs-later','aria-label':'Lines for other dates'},el('p',{},el('strong',{},plural(laterLines,'line')),` ${laterLines===1?'is':'are'} for other dates, so ${laterLines===1?'it matches':'they match'} no one today. Who ${laterLines===1?'it matches':'they match'} then is not checked here. `,
        button(laterShown?'Hide them':'Show them',()=>{laterShown=!laterShown;draw();},'',{class:'link-button','data-key':'later','aria-expanded':String(laterShown)})),
        laterShown?el('ul',{},...later.map(x=>{const e=byId.get(x.catalogue_id)!,l=linesOf(e).find(y=>y.id===x.line_ids[0])!;
          return needRow('calendar',e.name,'',button('Open',()=>go(`rules/${e.id}/${l.id}`),'secondary small',{'aria-label':`Open ${e.name}: line ${linesOf(e).indexOf(l)+1}`}),statementText(sayOf(e,l),l,names,3));})):''):'');
    if(body.isConnected)closeOrphanPopover();
    // Every issue picked, also one a search or filter hides now: the bar's count and its actions agree.
    const chosenIssues=()=>shown.filter(x=>picked.has(x.id));
    const detail=[...new Set(chosenIssues().map(x=>KINDS[x.kind]?.label))].join(' · ');
    if(s.mode==='acknowledged'){bar.show(picked.size&&canEdit?{count:picked.size,noun:['issue','issues'],detail,clear:()=>{picked.clear();draw();},actions:[
      {label:'Take back',icon:'reset',run:()=>void ack(chosenIssues(),false)}]}:null);return;}
    bar.show(picked.size&&canEdit?{count:picked.size,noun:['issue','issues'],detail,clear:()=>{picked.clear();draw();},actions:[
      {label:'Apply recommended',icon:'check',primary:true,run:()=>applyRecommended(chosenIssues())},
      {label:'Acknowledge',icon:'shield',run:()=>acknowledge(chosenIssues())}]}:null);
  }
  /** Draft fixes and shared acknowledgements have different effects; confirm their actual union before changing either. */
  function applyRecommended(chosen:Issue[]){
    const ready=chosen.filter(x=>{const e=byId.get(x.catalogue_id);return e&&editable(e)&&x.fixes[0].kind!=='resolve';});
    const keep=ready.filter(x=>!x.fixes[0].ops.length),edits=ready.filter(x=>x.fixes[0].ops.length),skipped=chosen.length-ready.length;
    const left=skipped?`${plural(skipped,'issue')} must be opened individually (a draft rota or a rule awaiting approval).`:'';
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
      `${plural(keep.length,'issue')} will be acknowledged for everyone now, with your name and ${overlapKeep?'required reason':'optional note'}.`,
      edits.length?`${plural(edits.length,'fix')} will be staged locally and must be proposed for independent approval.`:'No rule change will be proposed.',left].filter(Boolean).join(' '),
      reason=>run(!overlapKeep&&reason===routineReason('')?'':reason),'Apply',undefined,!overlapKeep);
    else void run();
  }
  /** "Line 1 gives way to line 3 for 12 people: they lose its min 2 → target 4" — an issue in words (one place). */
  function what(x:Issue):string{
    const L=(id:string)=>`line ${(byId.get(x.catalogue_id)?linesOf(byId.get(x.catalogue_id)!):[]).findIndex(l=>l.id===id)+1}`,f=x.facts,p=plural(x.people||0,'person','people');
    // The server's own words, whenever it sends them.
    const own=(x as Issue&{message?:string}).message||x.facts?.message;if(typeof own==='string'&&own.trim())return own.trim().replace(/\.$/,'');
    if(x.kind==='inherits')return `${cap(L(f.line))} inherits ${Object.entries(f.inherited as Record<string,{value:number;from:string}>).map(([k,v])=>`${k} ${numberText(v)} from ${L(v.from)}`).join(' and ')}, which contradicts its own numbers`;
    if(x.kind==='both')return `${cap(L(x.line_ids[0]))} and ${L(x.line_ids[1])} both apply to ${p}: the stricter number binds`;
    if(x.kind==='duplicate')return `${cap(L(x.line_ids[0]))} and ${L(x.line_ids[1])} are the same line (who, where, days and what they count)`;
    if(x.kind==='ending')return `Ends ${formatDate(f.last_day)} (${plural(f.days,'day')})`;
    if(x.kind==='counting_ends')return countingEndText(f as unknown as {counting_end:string;validity_end:string|null});
    if(x.kind==='nobody')return 'No one matches this line today';
    // Every number it sets is replaced, for all its people today, by more specific lines: it holds for no one.
    if(x.kind==='shadowed'){const w=(f.winners as string[]|undefined)||[],ks=(f.numbers as string[]|undefined)||[];
      return `${cap(L(x.line_ids[0]))} applies to no one today: ${w.length?w.map(L).join(' and '):'more specific lines'} replace${w.length===1?'s':''} every number it sets${ks.length?` (${ks.join(' and ')})`:''}, for all ${p}`;}
    const drafts=Array.isArray(f.drafts)?f.drafts as {workspace:string;count:number;message:string}[]:[];
    if(x.kind==='blocks'&&drafts.length)return `${plural(f.count,'issue')} in ${drafts.map(d=>d.workspace).join(', ')}: ${drafts[0].message}`;
    // A kind without its own words here says what its kind means, never nothing and never an error.
    return cap(kindOf(x.kind).about||kindOf(x.kind).label);
  }
  /** A fix in words: "Give line 3 min 2 → 4 too", "Remove line 2", "Let it end". */
  function fixWords(x:Issue,f:Fix,action=false):string{
    const e=byId.get(x.catalogue_id),L=(id:string)=>`line ${(e?linesOf(e):[]).findIndex(l=>l.id===id)+1}`;
    if(f.kind==='inherit')return `Let ${L(f.line_id!)} inherit its ${(f.numbers||[]).join(' and ')}`;
    if(f.kind==='none')return `Give ${L(f.ops[0].line_id)} no ${(f.numbers||[]).join(' and ')}`;
    // The line a removal targets: its own id, else its one op's (a fix may carry only the op).
    if(f.kind==='remove')return `Remove ${L(f.line_id??f.ops[0]?.line_id??x.line_ids[0])}`+(f.recommended&&x.kind==='both'?` (${L(x.line_ids.find(i=>i!==f.line_id)!)} already covers it)`:'');
    if(f.kind==='extend')return `Extend to ${formatDate(lastIncludedDate(f.ops[0].ends_on!))}`;
    if(f.kind==='advisory')return `Make ${f.ops.map(op=>L(op.line_id)).join(', ')} advisory`;
    if(f.kind==='resolve')return `Open Fix list (${f.workspace})`;
    const outcome={both:'Keep both',ending:'Let it end',nobody:'Keep',duplicate:'Keep both'}[x.kind]||'Keep';
    return action?`${outcome} · acknowledge…`:outcome;
  }
  function issueRow(x:Issue,pick:(label:string,ids:string[])=>HTMLElement){
    const e=byId.get(x.catalogue_id),live=e?linesOf(e):[],[best={kind:'keep',ops:[],recommended:true} as unknown as Fix,...rest]=x.fixes;
    const isOverlap=(x.kind==='both'||x.kind==='duplicate'||x.kind==='cannot_be_met')&&x.lines.length>=2,fixed=!pickable(x);
    const lineCell=el('div',{class:isOverlap?'rt-ilines rt-ilines-side':'rt-ilines',...(isOverlap?{'data-overlap-layout':'side-by-side'}:{})},...x.lines.map(n=>live[n]&&e?el('div',{class:isOverlap?'rt-iline rt-iline-card':'rt-iline'},el('span',{class:'rt-n'},String(n+1)),
      el('div',{class:'rt-iline-say'},sentence(e,{line:live[n],n,depth:0,except:false}),marks.numbers(el('span',{class:'rt-ln-after'},...strengthOf(e,live[n],true)),false))):''));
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
    return el('tr',{class:'rt-issue',role:'row','data-issue':x.id},el('td',{class:'dt-check',role:'cell'},canEdit&&!fixed?pick(`Select ${KINDS[x.kind]?.label} in ${e?.name}`,[x.id]):''),
      cell('issue-rule',wrapped('issue-rule').trim(),e?
        captured?el('strong',{},e.name):button(e.name,()=>go('rules/'+e.id),'',{class:'link-button rt-rule-link'}):''),
      cell('issue-lines',wrapped('issue-lines').trim(),x.lines.length?lineCell:el('span',{class:'muted'},'The rule')),
      cell('issue-what',wrapped('issue-what').trim(),el('span',{class:'rt-what-text'},description)),
      cell('issue-recommendation',(a?'rt-acked':'rt-recommendation')+wrapped('issue-recommendation'),fixed?el('div',{class:'rt-rec rt-fixes'},...(captured||!e?[]:x.line_ids.map((id,i)=>button(`Open line ${(x.lines[i]??live.findIndex(l=>l.id===id))+1}`,()=>go(`rules/${e.id}/${id}`),'secondary small',{'aria-label':`Open ${e.name}, line ${(x.lines[i]??live.findIndex(l=>l.id===id))+1}`})))):el('div',{class:'rt-rec'},
        el('div',{class:'rt-best'},el('small',{class:'rt-star'},'★ Recommended'),
          !a&&can?button(bestLabel,()=>fix(x,best),'secondary small rt-recommended-action'):el('span',{class:'rt-choice'},fixWords(x,best))),
        a?el('div',{class:'rt-ack-detail'},el('div',{},`Acknowledged · ${a.by||'Someone'} · ${formatDate(a.at)}`),a.note?el('small',{class:'muted'},a.note):'',
          canEdit?button('Take back',()=>void ack([x],false),'',{class:'link-button','aria-label':`Take back the acknowledgement of ${KINDS[x.kind]?.label} in ${e?.name}`}):'')
        :extraFixes.length?el('div',{class:'rt-fixes'},...extraFixes):'')));
  }
  /** A fix goes into the rule's draft (the same proposal as every other change); keeping is an acknowledgement. */
  function fix(x:Issue,f:Fix,say=true){
    if(f.kind==='resolve'){go('schedule/issues?draft='+encodeURIComponent(f.workspace_id||''));return false;}  // Schedule › Fix list
    if(!f.ops.length){acknowledge([x]);return false;}
    const e=byId.get(x.catalogue_id);if(!e||!editable(e)){notify(`A change to ${e?.name||'this rule'} is already waiting for approval; approve or decline it first.`,'warning');return false;}
    const before=draftOf(e),d:Draft=JSON.parse(JSON.stringify(before)),same=(a:unknown,b:unknown)=>JSON.stringify(a)===JSON.stringify(b);
    const blocked=()=>{notify(`${e.name}: this fix conflicts with unsent edits. Review the line before applying it.`,'warning');return false;};
    // A recommendation was computed from the stored line. Apply only its changed fields to the local draft.
    // Conflicting local edits require review; unrelated numbers and notes must survive.
    for(const op of f.ops){const i=d.lines.findIndex(l=>l.id===op.line_id),stored=linesOf(e).find(l=>l.id===op.line_id);
      if(i<0){if(op.remove)continue;return blocked();}if(!stored)return blocked();
      const line=d.lines[i];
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
    const rules=changedRules(all);if(!rules.length)return;
    for(const e of rules){const d=draftOf(e);
      if(d.on&&!d.lines.length){notify(`${e.name}: a rule that is on needs at least one line.`,'warning');return;}
      if(d.lines.some(l=>!Object.keys(l.numbers||{}).length)){notify(`${e.name}: every line needs a number (or Applies).`,'warning');return;}
      const missing=missingNeeds(e,d.settings,d.lines);if(d.on&&missing.length){notify(`${e.name}: choose ${missing.join(', ')} in its Settings first.`,'warning');return;}}
    const checks=await checkBeforeProposing(rules.map(e=>({e,body:{...draftOf(e),day:data.day}})),proposeAll);if(!checks)return;
    const said=(e:Entry)=>checkWords(e,()=>draftOf(e).lines,names);
    const stop=checks.flatMap((c,i)=>[...c.duplicates.map(d=>`${rules[i].name}: ${said(rules[i]).same(d)}.`),...c.issues.map(x=>`${rules[i].name}: ${x.message}`)]);
    if(stop.length){notify(stop.join(' '),'error');return;}
    const total=totalChanges();
    const intro=el('div',{class:'span-2 rt-propose'},...rules.flatMap(e=>{const d=draftOf(e);return [el('h4',{},`${e.name} · ${plural(changesIn(e,d),'change')}`),
      (e.rule?d.on!==isOn(e):d.on)?el('p',{},d.on?'Turns the rule on.':'Turns the rule off; its lines are kept.'):'',changeList(e,linesOf(e),d.lines,names,d.settings,undefined,settingsOf(e))];}));
    confirmAction(`Propose ${plural(total,'change')}`,'',async reason=>{
      let n=0,proposedId='';
      for(const [i,e] of rules.entries()){
        try{const d=draftOf(e),record=await propose(e,d,reason);proposedId=String(record.id||'');rememberProposed(proposedId,e,d);discardDraft(e.id);n++;}
        catch(err){
          // The server names the line: its rule opens there, with the server's own words at the field; the draft is kept.
          const at=err instanceof ApiError?refusedAt(err.details,draftOf(e).lines):null;
          if(at){holdRefusal(e.id,at);o.setLeave?.(null);notify(`${n?`${n} of ${rules.length} proposed. `:''}${e.name}: ${at.message||(err as Error).message}`,'error',undefined,err);go(`rules/${e.id}/${at.lineId}`);return;}
          await refresh();throw new Error(`${n} of ${rules.length} proposed. Stopped at ${e.name}: ${(err as Error).message}`);}
      }
      applied.clear();o.setLeave?.(null);
      notify(n===1?`Proposed 1 rule (${rules[0].name}); it applies once another authorised person approves it.`:`Proposed ${plural(n,'rule')}; each applies once another authorised person approves it.`,
        'success',undefined,undefined,n===1&&proposedId?{label:'Open proposal',run:()=>go(ruleNotice(proposedId,()=>rules[0],rules[0].name).hash)}:undefined);
      await refresh();},'Propose',intro);
  }

  // ---- Drawing ----
  /** Redraw the table; a box, toggle or button that had keyboard focus hands it to the same control in the new table
   *  (by its key, else its name), so ticking with Space or opening a rule with Enter does not drop focus to the page. */
  function draw(){
    save();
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
  function paint(){
    const n=totalChanges(),on=all.filter(e=>isOn(e)).length,activeLine=(l:RuleLine)=>!v2||effective(l)==='active',inUse=all.filter(e=>isOn(e)&&linesOf(e).some(activeLine)),lineCount=all.filter(isOn).reduce((a,e)=>a+linesOf(e).filter(activeLine).length,0);
    relabel(proposeBtn,n?`Propose ${plural(n,'change')}`:'Propose');disabledWhy(proposeBtn,'');proposeTip(proposeBtn,n);proposeBtn.disabled=proposeBtn.hidden=discardBtn.hidden=!n;if(add){add.classList.toggle('primary',!n);add.classList.toggle('secondary',!!n);}simplify?.drafting(n>0);
    // The same count as the Rules view button (one predicate); how many of them are in force only when that differs.
    // What needs attention is said once, on the saved-view button (F-R1), not again here.
    const listed=all.filter(current).length;
    status.textContent=[...(v2?[inUse.length!==listed?`${inUse.length} in force`:'']:[`${on} on`]),plural(lineCount,'line')+(v2&&all.some(e=>linesOf(e).length&&(!isOn(e)||!linesOf(e).every(activeLine)))?' in force':''),n?`${plural(n,'change')} not yet proposed`:''].filter(Boolean).join(' · ');
    toolbar.sync();drawViews();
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
