/** The same evidence and labels for the live comparison and the offline file. */
import {brand} from './brand.js';
import {el,formatDay,formatTime,departmentTimeZone,type Child} from './dom.js';
import {wbIcon} from './wb_icons.js';
import {lastIncludedDate} from './date_picker.js';
import type * as api from './scoreCheckApi.js';

const day=(iso:string,o:Intl.DateTimeFormatOptions)=>new Date(iso.slice(0,10)+'T12:00:00Z').toLocaleDateString('en-GB',{...o,timeZone:'UTC'});
export const monthLabel=(iso:string)=>day(iso,{month:'long',year:'numeric'});
export const firstOfNext=(iso:string)=>new Date(Date.UTC(+iso.slice(0,4),+iso.slice(5,7),1)).toISOString().slice(0,10);
/** A period in words: a whole month by its name, else its first and last day. Rota periods end exclusively, so the day
 *  shown last is the one before `end` (November is 2026-11-01 → 2026-12-01). */
export function periodLabel(start:string|null,end:string|null){
  if(!start||!end)return 'Dates unknown';
  start=start.slice(0,10);end=end.slice(0,10);
  const last=lastIncludedDate(end);
  if(start.endsWith('-01')&&end===firstOfNext(start))return monthLabel(start);
  return start===last?day(start,{day:'numeric',month:'short',year:'numeric'}):`${day(start,{day:'numeric',month:'short'})} – ${day(last,{day:'numeric',month:'short',year:'numeric'})}`;
}
/** A side in words: the department's own rota and Rota's, never their draft names. */
export const sideName=(s:Pick<api.BenchmarkSide,'origin'|'name'>)=>s.origin==='import'?'Your rota':s.origin==='auto'?brand().short_name:s.name;
/** The answer first, without overclaiming: a winner only when both scores are known, they differ, and the higher one
 *  has no more blocking issues than the other. Otherwise a tie, an unknown, or no clear winner. */
export function verdict(theirs:api.BenchmarkSide,ours:api.BenchmarkSide):{winner:0|1|null;text:string}{
  if(theirs.score===null||ours.score===null)return {winner:null,text:'The scores are not available yet'};
  if(theirs.score===ours.score)return {winner:null,text:'Both rotas score the same'};
  const w:0|1=ours.score>theirs.score?1:0,win=w?ours:theirs,lose=w?theirs:ours;
  if(win.blocking>lose.blocking)return {winner:null,text:'No clear winner: the higher score has more to fix'};
  const who=win.origin==='auto'?`${brand().short_name}’s rota`:sideName(win);
  return {winner:w,text:win.blocking===0?`${who} scores higher, with nothing to fix`:`${who} scores higher`};
}

type Report=api.BenchmarkReport;
type Side=api.BenchmarkSideReport;
type Finding=api.BenchmarkFindingDetail;
const text=(value:Child)=>value??'—';
const level=(mandatory:boolean)=>mandatory?'Mandatory':'Advisory';
const severity=(mandatory:boolean)=>mandatory?'must':'warn';
export function assessment(b:Report){
  const [a,o]=b.sides;
  if(b.sides.length===2)return verdict(a,o);
  return {winner:null,text:o?`${b.sides.length} rotas compared`:a.score===null?'Score unavailable':a.publishable?'Ready to submit':'Not publishable'};
}
export const coverage=(b:Report)=>(b.coverage_basis??b.provenance?.coverage_basis)==='complete_sessions'
  ?status('ok','Complete sessions'):status('warn','Assignments only — omitted demand is unknown');
export function status(kind:'ok'|'must'|'warn'|'gap',label:string){
  const icons={ok:'circle-check',must:'circle-alert',warn:'triangle-alert',gap:'users'} as const;
  return el('span',{class:'bma-status '+kind},wbIcon(icons[kind]),label);
}
export function solverBadge(s:Side){
  const e=s.solver_evidence;
  return e?.status?el('span',{class:'bma-solver'},status(e.status==='OPTIMAL'?'ok':'warn',e.status),e.stop_reason?' · '+e.stop_reason:null):null;
}
export const readiness=(s:Side)=>s.score===null?'Score unavailable':(s.publishable?'Ready to submit':'Not publishable')+
  (s.before_cap!==null?` · Capped (${s.before_cap} before the cap)`:'');
const line=(...items:Child[])=>el('span',{class:'bma-line'},...items);
const muted=(words:string)=>el('small',{class:'bma-muted'},words);
export const sideLabels=(b:Report)=>b.sides.map(s=>b.sides.some(t=>t!==s&&sideName(t)===sideName(s))?s.name:sideName(s));
function grid(headings:string[],rows:HTMLElement[],empty:string){
  return el('div',{class:'bma-scroll'},el('table',{class:'bma-grid'},
    el('thead',{},el('tr',{},headings.map(name=>el('th',{scope:'col'},name)))),
    el('tbody',{},rows.length?rows:el('tr',{},el('td',{colspan:headings.length},empty)))));
}
const cell=(...values:Child[])=>el('td',{},values);
const filters=(name:string,title:string,items:string[])=>{
  const box=el('fieldset',{class:'bma-filter '+name,'aria-label':title},
    items.map((label,i)=>{
      const input=el('input',{type:'radio',name:'audit-'+name,checked:i===0});
      input.addEventListener('change',()=>{const root=box.closest('.bma');if(root)root.setAttribute('data-'+name,String(i));});
      return el('label',{},input,label);
    }));
  return box;
};
const levels=(name:string)=>filters(name,'Filter '+name,['All',level(true),level(false)]);
const finding=(f:Finding,side?:string)=>el('div',{class:'bma-finding '+severity(f.mandatory)},
  line(status(severity(f.mandatory),level(f.mandatory)),el('strong',{},[f.rule_number,f.rule_name].filter(Boolean).join(' ')),
    muted([side,f.date,f.session_label,f.person_names?.join(', ')].filter(Boolean).join(' · '))),el('div',{},f.message));
const truncated=(s:Side)=>s.findings_truncated?muted(`Findings truncated · showing ${s.finding_details?.length??0} of ${s.findings_total??'unknown total'}`):null;
export function findingsAudit(b:Report){
  return el('div',{class:'bma'},levels('findings'),sideLabels(b).map((label,i)=>{
    const s=b.sides[i],entries=s.finding_details;
    return el('section',{},el('h3',{},label),truncated(s),entries?.length?entries.map(f=>finding(f)):
      muted(entries&&!s.findings_total?'No findings':'Finding details unavailable'));
  }));
}
export function rulesAudit(b:Report){
  const labels=sideLabels(b);
  // Index once per side, preserving the server order and missing values. Never sum or apportion points here.
  const evidence=b.sides.map(s=>{
    const issues=new Map<string,Finding[]>(),losses=new Map<string,number[]>();
    for(const f of s.finding_details??[])if(f.rule_id){
      if(!issues.has(f.rule_id))issues.set(f.rule_id,[]);
      issues.get(f.rule_id)!.push(f);
    }
    for(const l of s.score_review_lines??[]){
      if(!losses.has(l.rule_id))losses.set(l.rule_id,[]);
      losses.get(l.rule_id)!.push(l.lost_points);
    }
    return {issues,losses};
  });
  return el('div',{class:'bma'},levels('rules'),b.sides.map((s,i)=>s.findings_truncated?line(labels[i],truncated(s)):null),
    grid(['Rule','Kind',...labels.flatMap(label=>[label+' · Count',label+' · Lost points'])],b.rules.map(r=>{
      const title=[r.number,r.name].filter(Boolean).join(' '),broken=r.counts.some(n=>n>0);
      const details=broken?el('details',{},el('summary',{},title),evidence.flatMap(({issues},i)=>{
        const rows=issues.get(r.rule_id);
        return rows?.length?rows.map(f=>finding(f,labels[i])):r.counts[i]?[muted(labels[i]+' · Finding details unavailable')]:[];
      })):title;
      return el('tr',{class:severity(r.mandatory)},cell(details),cell(status(broken?severity(r.mandatory):'ok',level(r.mandatory))),
        evidence.flatMap(({losses},i)=>[cell(text(r.counts[i])),cell(text(r.lost_points?r.lost_points[i]:losses.get(r.rule_id)?.join(' / ')))]));
    }),'No rule counts recorded'));
}
function sessionRow(x:api.BenchmarkSession,s:Side){
  const links=(x.finding_indices??[]).flatMap(i=>s.finding_details?.[i]?[finding(s.finding_details[i])]:[]);
  const must=x.mandatory_count??0,advice=x.advisory_count??0,gap=x.open_places??0,issue=must||advice||gap;
  const clock=(value:string)=>value.includes('T')?formatTime(value,departmentTimeZone()):value;
  return el('details',{class:['bma-session',issue?'issue':'',must?'mandatory':'',gap?'open':''].join(' ')},
    el('summary',{},el('strong',{},clock(x.start)+'–'+clock(x.end)+' · '+x.label),
      line([...new Set([x.duty_type,x.location,...x.services??[]].filter(Boolean))].join(' · ')),line(x.people?.join(', ')||'Unassigned'),
      line(x.cancelled?'Cancelled':null,must?status('must',must+' mandatory'):null,advice?status('warn',advice+' advisory'):null,
        gap?status('gap',gap+' open'):null,!issue&&!x.cancelled?status('ok','Clear'):null)),
    links.length?links:muted(must||advice?'Finding details unavailable':'No linked findings'));
}
export function scheduleAudit(b:Report){
  const labels=sideLabels(b);
  return el('div',{class:'bma'},filters('sessions','Filter sessions',['All sessions','Issues only','Mandatory only','Open gaps']),
    labels.length===2?filters('sides','Show rotas',['Side-by-side',...b.sides.map((s,i)=>s.origin==='auto'?'Auto-schedule':labels[i])]):null,
    el('div',{class:'bma-sides'},b.sides.map((s,i)=>{
      const days=new Map<string,api.BenchmarkSession[]>();
      for(const x of s.schedule_sessions??[]){
        if(!days.has(x.date))days.set(x.date,[]);
        days.get(x.date)!.push(x);
      }
      return el('section',{},el('h3',{},labels[i]),s.sessions_truncated?muted('Schedule truncated · some sessions are omitted'):null,truncated(s),
        days.size?[...days.keys()].sort().map(date=>{
          const list=days.get(date)!;
          const must=list.some(x=>(x.mandatory_count??0)>0),gap=list.some(x=>(x.open_places??0)>0);
          const issue=must||gap||list.some(x=>(x.advisory_count??0)>0);
          return el('div',{class:['bma-day',issue?'issue':'',must?'mandatory':'',gap?'open':''].filter(Boolean).join(' ')},
            el('h4',{},formatDay(date)),list.map(x=>sessionRow(x,s)));
        }):
          muted(s.schedule_sessions?'No sessions':'Session details unavailable for this assessment'));
    })));
}
export const fairnessAudit=(b:Report)=>grid(['Person','Fair share'+(b.fairness_unit?' · '+b.fairness_unit:''),...sideLabels(b)],
  b.fairness.map(f=>el('tr',{},cell(f.name),cell(text(f.fair_share)),f.counts.map((n,i)=>{
    const within=f.within?.[i];
    return cell(text(n),' ',within==null?null:within?status('ok','Within'):status('warn','Outside'));
  }))),'No fairness data');
export const gapsAudit=(b:Report)=>grid(['Session','Day',...sideLabels(b)],b.gaps.map(g=>el('tr',{},cell(g.name),cell(formatDay(g.start)),
  g.open.map(n=>cell(n?status('gap',n+' open'):status('ok','Covered'))))),'No open places recorded');
export function provenance(b:Report){
  const p=b.provenance,x=b.import_summary;
  const fact=(label:string,value?:string|null)=>el('div',{},el('dt',{},label),el('dd',{},value||'—'));
  return el('section',{class:'bma'},el('h3',{},'Assessment basis'),p?.assessment_basis,el('dl',{class:'bma-facts'},
    fact('Period',periodLabel(b.period_start,b.period_end)),fact('Evaluated',p?.evaluated_at),
    fact('Baseline publication',p?.baseline_publication_id===null?'None':p?.baseline_publication_id),
    fact('Common inputs fingerprint',p?.common_inputs_fingerprint),fact('Input manifests',p?.input_manifest_tokens?.join(', ')),
    x?fact('Import',`${x.added} added · ${x.left_out} left out · ${x.acknowledged} acknowledged`):null,
    sideLabels(b).flatMap((label,i)=>{
      const e=b.sides[i].solver_evidence;
      return [fact(label+' · Workspace fingerprint',p?.workspace_fingerprints?.[i]),
        e?.algorithm_version?fact(label+' · Algorithm',e.algorithm_version):null,
        e?.toolchain_fingerprint?fact(label+' · Toolchain fingerprint',e.toolchain_fingerprint):null,
        e?.weighted_status?fact(label+' · Weighted status',e.weighted_status):null,e?.job_id?fact(label+' · Job',e.job_id):null];
    })));
}
