import {ApiError,get} from './api.js';
import {el,button,note,readFailed,showDialog,table,dateUnits,formatDate,formatTime,spanLabel} from './dom.js';
import {renderPager} from './table_view.js';
import type {Row} from './types.js';
import {lastIncludedDate} from './date_picker.js';
import {EXCLUSION_WORDS} from './planning_context.js';

/** When a reason applies, as people read it: leave as day and time, a rotation as its days (its end date is exclusive). */
function reasonWhen(reason:Row,zone:string):string{
  if(reason.start&&reason.end)return `${formatDate(reason.start,zone)} ${formatTime(reason.start,zone)} – ${formatDate(reason.end,zone)} ${formatTime(reason.end,zone)}`;
  if(reason.starts_on)return `${formatDate(reason.starts_on)} – ${reason.ends_on?formatDate(lastIncludedDate(reason.ends_on)):'no end'}`;
  return '';
}

export function diagnosticContext(item:Row,name:(kind:string,id:string)=>string,zone:string){
  const content=el('section',{},el('strong',{},[item.requirement_name,item.capability_name,...(item.service_ids||[]).map((id:string)=>name('services',id))].filter(Boolean).join(' · ')||'Scheduling requirement'));
  if(item.start&&item.end)content.append(el('p',{},spanLabel(item.start,item.end,zone)));
  if(item.required!=null)content.append(el('p',{},`Needs ${item.required} · ${Number(item.available_upper_bound)===0?'nobody can work it':`at most ${item.available_upper_bound} can work it`}`));
  return content;
}

/** `bound`: the proposal the reviewer opened (its proposal_identity) and how to open the latest one. A page from any
 *  other result is never shown, even the first page; the old review is discarded rather than rebound. */
export function candidateReview(jobId:string,name:(kind:string,id:string)=>string,zone:string,diagnosticIndex?:number,phase?:string,diagnostic?:Row,
  bound:{proposal?:string;reviewLatest?:()=>void}={}){
  showDialog('Candidates considered','Evidence from this scheduling run. Eligibility and availability alone do not establish that every scheduling rule can be met.',body=>{
    if(diagnostic)body.append(diagnosticContext(diagnostic,name,zone));
    let offset=0,identity:string|undefined,sequence=0;
    const status=el('p',{role:'status','aria-live':'polite'}),summary=el('div'),rows=el('div'),nav=el('div',{class:'dt-pager'});
    body.append(summary,status,rows,nav);
    const labels:Record<string,string>=EXCLUSION_WORDS;
    // The run's result was replaced: none of the earlier counts or rows describe it any more, and this dialog's
    // proposal, phase and index belong to the old one, so it is closed rather than pointed at the new result.
    const stale=()=>{
      summary.replaceChildren();nav.replaceChildren();
      status.textContent='This proposal changed since it was opened.';
      rows.replaceChildren(bound.reviewLatest?button('Review latest proposal',()=>{body.closest('dialog')?.close();bound.reviewLatest!();},'secondary')
        :note('Close this and open the run again to review its current result.'));
    };
    const load=async()=>{
      const mine=++sequence;
      for(const control of nav.querySelectorAll('button'))control.disabled=true;
      try{
        const query=new URLSearchParams({offset:String(offset),limit:'50'});
        if(diagnosticIndex!==undefined)query.set('diagnostic_index',String(diagnosticIndex));
        if(phase)query.set('phase',phase);
        // Every later page must come from the result the first page showed.
        if(identity)query.set('identity',identity);
        const page=await get('/api/jobs/'+jobId+'/evidence?'+query);
        if(!body.isConnected||mine!==sequence)return;  // a later request or a closed review owns the view
        if(bound.proposal&&page.proposal_identity!==bound.proposal){stale();return;}
        identity??=page.identity;
        status.textContent=page.total?`${offset+1}–${Math.min(offset+50,page.total)} of ${page.total} ${diagnostic?'people checked':'person and session checks'}`:'No candidate evidence recorded.';
        // The reasons, counted over everyone checked, before the list.
        const reasons=Object.entries((page.reasons||{}) as Record<string,number>).sort((a,b)=>b[1]-a[1]);
        summary.replaceChildren(...(reasons.length||page.eligible?[el('ul',{class:'why-list'},
          ...(page.eligible?[el('li',{},el('strong',{},String(page.eligible)),' could work it (other rules still apply)')]:[]),
          ...reasons.map(([code,n])=>el('li',{},el('strong',{},String(n)),' '+(labels[code]||code.replaceAll('_',' ').toLowerCase()))))]:[]));
        // One shortage: its time is said once above, so the column shows only where a person was checked for another interval.
        // The whole run: every row is a different session, so each says its day and time.
        const own=(c:Row)=>!!diagnostic?.start&&(!c.start||(c.start===diagnostic.start&&c.end===diagnostic.end));
        const session=(candidate:Row):string|HTMLElement=>(candidate.start||diagnostic?.start)?dateUnits([formatDate(candidate.start||diagnostic!.start,zone),`${formatTime(candidate.start||diagnostic!.start,zone)}–${formatTime(candidate.end||diagnostic!.end,zone)}`]):'Interval not recorded';
        let showTime=false;
        const rowsWithTime:(string|HTMLElement)[][]=[],rowsWithoutTime:(string|HTMLElement)[][]=[];
        const pending:{candidate:Row;person:string;why:string|HTMLElement}[]=[];
        for(const candidate of page.candidates){
          const person=name('people',candidate.person_id);
          const why=candidate.exclusions.length?el('div',{},...candidate.exclusions.map((reason:Row)=>{
            // The reason, its rule or skill by name and when it applies, in one visible line (no ids or revisions).
            const label=(labels[reason.code]||reason.code.replaceAll('_',' ').toLowerCase())+(reason.rule_id?' · '+name('policies',reason.rule_id):'')+(reason.capability_id?' · '+name('capabilities',reason.capability_id):'');
            const when=reasonWhen(reason,zone);
            return el('div',{},label,when?el('span',{class:'muted'},' · ',dateUnits([when])):'');
          })):'Eligible and available; other rules still apply';
          if(!own(candidate)){
            showTime=true;
            for(const previous of pending)rowsWithTime.push([previous.person,session(previous.candidate),previous.why]);
            pending.length=0;
            rowsWithTime.push([person,session(candidate),why]);
          }else if(showTime)rowsWithTime.push([person,session(candidate),why]);
          else{
            pending.push({candidate,person,why});
            rowsWithoutTime.push([person,why]);
          }
        }
        rows.replaceChildren(table(['Person',...(showTime?['Session']:[]),'Why'],showTime?rowsWithTime:rowsWithoutTime));
        renderPager(nav,{show:true,style:'button',buttonClass:'secondary',status:'',
          prevLabel:'Previous candidates',nextLabel:'Next candidates',
          hasPrevious:offset>0,hasNext:!!page.has_more,
          onPrevious:async()=>{offset-=50;await load();},
          onNext:async()=>{offset+=50;await load();}});
      }catch(error){
        if(!body.isConnected||mine!==sequence)return;
        if(error instanceof ApiError&&error.code==='EVIDENCE_STALE'){stale();return;}
        status.textContent='';rows.replaceChildren(readFailed('the evidence',error,()=>void load()));nav.replaceChildren();
      }
    };
    void load();
  });
}
