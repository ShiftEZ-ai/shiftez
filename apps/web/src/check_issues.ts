import {el,button,note,sectionHead,badge,segmented,select,table,spanLabel,download,formatDate,formatTime} from './dom.js';
import {LEVEL_WORDS,SEVERITY_WORDS} from './issue_marker.js';
import {causeText,issueKey} from './findings.js';
import {renderPager} from './table_view.js';
import {recordExport} from './api.js';
import {csvText} from './export_data.js';
import {quotaPanel} from './quotas.js';
import {currency} from './planning_context.js';
import {CHECK_AGAIN} from './rule_check_api.js';
import {TERMS} from './terms.js';
import type {Evaluation,Finding,Row} from './types.js';

/** Every issue of one check, a page at a time (issue 4639): must fix first, then by strength, in the same order each
 *  time the check is read. Only the page on screen is drawn; the numbers are always the whole check's. */
export const CHECK_PAGE_SIZE=40;
export type CheckLevel='all'|'must'|'could'|'note';
/** `code`: an issue's kind by its code, for one that names no rule (never its own message: a list of kinds stays short). */
export interface CheckHooks{person:(id:string)=>string;rule:(id:string)=>string|undefined;code:(f:Finding)=>string;zone:()=>string}
/** What the file says it is of: the rota, its revision where the check names one, and the check's own fingerprint.
 *  `age`: said when the check is not known to be of the rota as it stands (checkAge). */
export interface CheckSource{workspaceId?:string;age?:string;rota?:string;revision?:number|null;fingerprint?:string|null;checkedAt?:string|null}

const levelOf=(f:Finding):Exclude<CheckLevel,'all'>=>f.severity==='error'?'must':f.severity==='warning'?'could':'note';
const LEVELS=['must','could','note'] as const,LEVEL_NAMES={must:LEVEL_WORDS.must,could:LEVEL_WORDS.could,note:'Note'};
// An advisory issue's strength, as the check recorded it; one that names none counts as medium, as on the server.
const STRENGTH=['critical','high','medium','low'];
const strength=(f:Finding)=>{const i=STRENGTH.indexOf(String(f.detail?.rule_strength||'medium'));return i<0?2:i;};
const plain=(a:string,b:string)=>a<b?-1:a>b?1:0;  // never the reader's locale: two readers see one order

/** Must fix, then by strength, then by day. Only the issue's own facts decide, so no two reads differ. */
export function orderedFindings(findings:readonly Finding[]):Finding[]{
  return findings.map(f=>({f,level:LEVELS.indexOf(levelOf(f)),weight:levelOf(f)==='could'?strength(f):0,start:String(f.start||''),key:issueKey(f as unknown as Row)}))
    .sort((a,b)=>a.level-b.level||a.weight-b.weight||plain(a.start,b.start)||plain(a.key,b.key)||plain(a.f.message,b.f.message)
      ||plain(JSON.stringify(a.f.detail??null),JSON.stringify(b.f.detail??null))).map(x=>x.f);
}

const whenOf=(f:Finding,zone:string)=>f.start?spanLabel(f.start,f.end,zone):'';
const kindOf=(f:Finding,h:CheckHooks)=>f.rule_id&&h.rule(f.rule_id)||h.code(f);

/** The whole check as CSV: what it is of, its totals and the filter on screen, then every issue once. A filter never
 *  leaves an issue out of the file; it is named, and "On screen" says which rows it shows. */
export function checkCsv(ordered:readonly Finding[],h:CheckHooks,source:CheckSource,filter:{words:string;shows:(f:Finding)=>boolean}|null):string{
  const zone=h.zone(),count=(l:CheckLevel)=>ordered.filter(f=>levelOf(f)===l).length;
  const at=(iso?:string|null)=>iso?`${formatDate(iso,zone)} ${formatTime(iso,zone)}`:'';
  const head:[string,string][]=[['Rota',source.rota||''],['Rota revision',source.revision==null?'':String(source.revision)],['Checked',at(source.checkedAt)],['Check',source.fingerprint||''],['Note',source.age||'']];
  return '\uFEFF'+csvText([...head.filter(([,v])=>v),['Issues',String(ordered.length)],[SEVERITY_WORDS.error,String(count('must'))],[SEVERITY_WORDS.warning,String(count('could'))],
    ...(count('note')?[['Note',String(count('note'))]]:[]),['Filter on screen',filter?`${filter.words} · ${ordered.filter(filter.shows).length} of ${ordered.length}`:'None'],[],
    ['No.','Level','Issue','Cause','Person','When','Rule','Code',...(filter?['On screen']:[])],
    ...ordered.map((f,i)=>[String(i+1),LEVEL_NAMES[levelOf(f)],f.message,causeText(f),f.person_id?h.person(f.person_id):'',whenOf(f,zone),
      f.rule_id?h.rule(f.rule_id)||'':'',f.code,...(filter?[filter.shows(f)?'Yes':'No']:[])])]);
}

/** The issues with their filters, pages and Export. `root` holds the filters, the table and the pager; `exportButton`
 *  goes where the section's actions are. */
export function checkIssues(findings:readonly Finding[],h:CheckHooks,source:CheckSource={}):{root:HTMLElement;exportButton:HTMLButtonElement}{
  const all=orderedFindings(findings),totals={must:0,could:0,note:0},kinds=new Map<string,number>(),kind=new Map<Finding,string>();
  for(const f of all){const k=kindOf(f,h);kind.set(f,k);kinds.set(k,(kinds.get(k)||0)+1);totals[levelOf(f)]++;}
  let level:CheckLevel='all',only='',page=0;
  const shows=(f:Finding)=>(level==='all'||levelOf(f)===level)&&(!only||kind.get(f)===only);
  const words=()=>[level==='all'?'':LEVEL_NAMES[level],only].filter(Boolean).join(' · ');
  const body=el('div',{}),pager=el('div',{});
  const row=(f:Finding)=>{const l=levelOf(f),cause=causeText(f);
    return [badge(LEVEL_NAMES[l],l==='must'?'err':l==='could'?'warn':'info'),cause?el('span',{},f.message,el('br'),el('small',{class:'muted'},cause)):f.message,
      f.person_id?h.person(f.person_id):'',whenOf(f,h.zone())];};
  const draw=()=>{
    const rows=words()?all.filter(shows):all,pages=Math.max(1,Math.ceil(rows.length/CHECK_PAGE_SIZE));page=Math.min(page,pages-1);
    const from=page*CHECK_PAGE_SIZE,to=Math.min(rows.length,from+CHECK_PAGE_SIZE);
    body.replaceChildren(table(['Level','Issue','Person','When'],rows.slice(from,to).map(row),'No issue of this kind at this level.'));
    renderPager(pager,{show:pages>1,status:`${from+1}–${to} of ${rows.length}`,statusRole:true,hasPrevious:page>0,hasNext:page<pages-1,onPrevious:()=>turn(-1),onNext:()=>turn(1)});
  };
  // The pager is drawn again with the page: the keyboard stays on the same button, or on the other one at an end.
  const turn=(by:number)=>{page+=by;draw();
    const [previous,next]=[...pager.querySelectorAll<HTMLButtonElement>('button')],same=by>0?next:previous;
    (same.disabled?by>0?previous:next:same).focus({preventScroll:true});
    root.scrollIntoView?.({block:'start'});};  // a new page is read from its first row
  const refine=()=>{page=0;draw();},tools:HTMLElement[]=[];
  if(all.length>CHECK_PAGE_SIZE){
    const levels=LEVELS.filter(l=>totals[l]);
    if(levels.length>1)tools.push(segmented<CheckLevel>('Level',[['all',`All ${all.length}`],...levels.map(l=>[l,`${LEVEL_NAMES[l]} ${totals[l]}`] as [CheckLevel,string])],level,v=>{level=v;refine();}));
    if(kinds.size>1){const pick=select('Kind',[...kinds].map(([k,n])=>({value:k,label:`${k} · ${n}`})),'',false,`All kinds · ${kinds.size}`);
      pick.input.addEventListener('change',()=>{only=pick.input.value;refine();});tools.push(pick.wrap);}
  }
  const root=el('div',{class:'check-issues'},tools.length?el('div',{class:'check-issues-tools','data-list-filters':''},...tools):'',body,pager);
  const exportButton=button('Export',async()=>{
    const filter=words(),csv=checkCsv(all,h,source,filter?{words:filter,shows}:null);
    await recordExport({collection:'rota_check',workspace_id:source.workspaceId,format:'csv',row_count:all.length,truncated:false},
      {workspace:source.workspaceId,revision:source.revision,check:source.fingerprint,checkedAt:source.checkedAt,filter});
    download(new Blob([csv],{type:'text/csv'}),
      ['rota-check',source.rota,source.revision==null?'':`r${source.revision}`].filter(Boolean).join('-')+'.csv');
  },'secondary small',{'data-tip':`Every issue of this check (${all.length}), as a CSV file`}) as HTMLButtonElement;
  draw();
  return {root,exportButton};
}
export const checkCounts=(e:Evaluation)=>{const notes=e.findings.filter(f=>levelOf(f)==='note').length;
  return `${e.error_count} must fix · ${e.warning_count} could improve${notes?` · ${notes} ${notes===1?'note':'notes'}`:''}`;};
/** Whether a stored check is still of the rota as it stands, by the server's fingerprints: '' when it is; else what to
 *  say. One that cannot be compared never claims that the rota changed. */
export const checkAge=(job:Row,fingerprint:string|null|undefined):string=>{const fits=fingerprint?currency(job,fingerprint):'unknown';
  return !fits?'':fits==='rota'?'Changed since this check.':'This check could not be compared with the rota as it is now.';};
/** A check as one section: its totals, whether it is out of date with the way to a new one (`again`, for who may ask),
 *  every issue, and the workload targets. */
export function checkSection(evaluation:Evaluation|null|undefined,h:CheckHooks,source:CheckSource={},again?:()=>unknown):HTMLElement{
  if(!evaluation)return note('Check the rota to see open places and issues.','warning');
  const issues=evaluation.findings.length?checkIssues(evaluation.findings,h,{fingerprint:evaluation.fingerprint,...source}):null;
  const section=el('section',{class:'panel'},sectionHead(TERMS.rotaCheck,checkCounts(evaluation),...(issues?[issues.exportButton]:[])));
  if(source.age){const old=note(source.age,'warning');old.classList.add('actions');if(again)old.append(button(CHECK_AGAIN,again,'secondary small'));section.append(old);}
  section.append(issues?issues.root:note('No scheduling issues found.','success'));
  if(evaluation.quota_report)section.append(quotaPanel(evaluation.quota_report,!source.age,'quotas-check'));
  return section;
}
