/** Console › Organisations › Scheduling jobs. Only the operator's redacted reads belong here. */
import {ApiError,onSessionChange,request,sessionChanged} from './api.js';
import {
  button,dateFormatter,dateUnits,duration,el,emptyLine,formatDate,jobKindWords,pageListFailed,plural,ruleFacts,segmented,statusBadge,statusLabel,
  table,unavailableNote,viewOnlyBadge,
} from './dom.js';
import {AUDIT_ACTION_CATALOGUE,type ConsoleJobPage,type ConsoleJobTrace} from './generated.js';
import {skeleton} from './loading.js';
import {dockPanel,rowMark} from './side_panel.js';
import {renderPager} from './table_view.js';

const stamp=(value:string,zone:string)=>el('time',{datetime:value},
  dateUnits([formatDate(value,zone),dateFormatter('time',zone,{timeStyle:'medium',hour12:false},'en-GB').format(new Date(value))]));
const seconds=(value:number|null)=>value===null?'Unavailable':`${value} s`;

function traceBody(trace:ConsoleJobTrace,zone:string){
  const job=trace.job;
  const changes=trace.preceding_revisions.map(event=>{
    const action=AUDIT_ACTION_CATALOGUE[event.action];
    return el('li',{},el('strong',{},statusLabel(action.verb),' ',action.noun),
      el('small',{},stamp(event.created_at,zone),' · Department revision ',event.department_revision??'unknown'));
  });
  return [
    ruleFacts([
      ['Job',jobKindWords(job)],['Status',statusBadge(job.status)],['Created',stamp(job.created_at,zone)],['Attempts',job.attempts],
      ['Worker build',trace.worker_release??'Unavailable'],['Job ID',job.id],
    ]),
    el('h3',{},'Recorded timings'),
    ruleFacts([
      ['Queue delay',seconds(trace.queue_delay_seconds)],['Request preparation',seconds(trace.request_preparation_seconds)],
      ['Solver preparation',seconds(trace.preparation_seconds)],['Search',seconds(trace.search_seconds)],
      ['Elapsed',seconds(job.elapsed_seconds)],
    ]),
    el('h3',{},`Configuration · ${plural(trace.window_hours,'hour')} before the job`),
    changes.length?el('ul',{class:'history-list'},...changes):emptyLine('No changes recorded in this period.'),
    ...(trace.revisions_truncated?[el('p',{class:'muted'},'Earlier changes in this period are omitted.')]:[]),
  ];
}

export function consoleJobsPanel(from:HTMLElement,organisationId:string,name:string,zone:string){
  // The lazy module can arrive after a different organisation has taken the slot.
  if(!from.isConnected)return;
  const path=`/api/console/organisations/${encodeURIComponent(organisationId)}/jobs`;
  let sort:'newest'|'slowest'='newest';
  // Back re-reads the same page, never a saved response. Cursors belong to one organisation and order.
  const cursors:string[]=[];
  function open(id?:string){
    let dispose:()=>void;
    dockPanel({key:'console-jobs',item:id,title:id?'Job timings':'Scheduling jobs',
      sub:el('span',{},name,' · ',zone,' ',viewOnlyBadge()),
      mark:rowMark(organisationId),onClose:()=>dispose(),build:({body,close})=>{
        let pending:AbortController|undefined;
        const forget=onSessionChange(()=>close());
        dispose=()=>{pending?.abort();forget();};
        const rows=el('div'),pager=el('div');
        const order=segmented<typeof sort>('Job order',[
          ['newest','Newest'],['slowest','Slowest',{tip:'Completed jobs by elapsed time'}],
        ],sort,value=>{sort=value;cursors.length=0;void load();},{activation:'manual'});
        if(!id)body.append(el('div',{class:'toolbar','data-lookup':''},order,pager));
        body.append(rows);

        function turn(cursor:string|null){
          if(cursor===null)cursors.pop();else cursors.push(cursor);
          order.querySelector<HTMLElement>('[aria-checked=true]')?.focus();
          body.scrollTop=0;
          void load();
        }
        function list({jobs,next_cursor}:ConsoleJobPage){
          renderPager(pager,{status:`Page ${cursors.length+1}`,statusRole:true,hasPrevious:!!cursors.length,hasNext:!!next_cursor,
            onPrevious:()=>turn(null),onNext:()=>turn(next_cursor)});
          if(!jobs.length){
            const empty=cursors.length?'No more jobs.':sort==='slowest'?'No completed jobs with a recorded duration.':'No scheduling jobs here yet.';
            rows.replaceChildren(emptyLine(empty,
              button('Refresh',()=>void load(),'link-button')));
            return;
          }
          rows.replaceChildren(table(['Job','Created','Status','Elapsed'],jobs.map(job=>[
            button(`${jobKindWords(job)} · ${job.id.slice(0,8)}`,()=>open(job.id),'link-button',{'aria-label':`${jobKindWords(job)} · ${job.id}`}),
            stamp(job.created_at,zone),statusBadge(job.status),job.elapsed_seconds===null?'Unavailable':duration(job.elapsed_seconds),
          ])));
        }
        async function load(){
          pending?.abort();
          pending=new AbortController();
          const options={method:'GET',cache:'no-store',signal:pending.signal} as const;
          const current=()=>body.isConnected&&!options.signal.aborted;
          pager.replaceChildren();
          rows.replaceChildren(skeleton(id?'panel':'table',id?'Loading job timings…':'Loading scheduling jobs…'));
          try{
            if(id){
              const trace=await request<ConsoleJobTrace>(`${path}/${encodeURIComponent(id)}`,options);
              if(!current())return;
              if(trace.job.id!==id)throw new ApiError('UNEXPECTED_RESPONSE','The job reference changed.',0);
              rows.replaceChildren(...traceBody(trace,zone));
            }else{
              const query=new URLSearchParams({sort}),cursor=cursors.at(-1);
              if(cursor)query.set('cursor',cursor);
              const page=await request<ConsoleJobPage>(`${path}?${query}`,options);
              if(current())list(page);
            }
          }catch(e){
            if(!current()||sessionChanged(e))return;
            const what=id?'job timings':'scheduling jobs';
            if(e instanceof ApiError&&(e.status===401||e.status===403)){
              cursors.length=0;
              // A refused operator read invalidates the Console underneath the panel too.
              const main=document.getElementById('main');
              if(main&&e.status===403&&pageListFailed(e,main)){close();return;}
              body.replaceChildren(unavailableNote(what,e));
              return;
            }
            rows.replaceChildren(unavailableNote(what,e,{what,retry:()=>void load()}));
            if(!id&&cursors.length)rows.append(button('First page',()=>{cursors.length=0;void load();},'link-button'));
          }
        }
        void load();
      }});
  }
  open();
}
