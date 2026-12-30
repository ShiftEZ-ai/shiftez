/** Console (#console): the platform operator's read-only view of releases, organisations, jobs and incidents across the
 *  deployment. The server sends operational metadata alone (apps/api/services/operator_console.py), so organisations and
 *  departments show by id: no name, person, rota, rule or reason is available to draw here. */
import {
  alive,badge,button,duration,el,emptyLine,footerStatus,formatDate,formatTime,iconButton,notify,plural,popover,
  sectionHead,select,statusBadge,statusLabel,table,unavailableNote,type Child,
} from './dom.js';
import {background,get,newest,request,sessionChanged} from './api.js';
import {skeleton} from './loading.js';
import {routeHash} from './routes.js';
import {dockPanel,rowMark,type PanelPosition} from './side_panel.js';
import {dataTable,renderPager,type Column} from './table_view.js';
import {
  AUDIT_ACTION_CATALOGUE,CONSOLE_LIMITS,CONSOLE_JOB_KINDS,CONSOLE_JOB_STATES,type ConsoleIncident,type ConsoleIncidentPage,type ConsoleJob,
  type ConsoleJobPage,type ConsoleJobTrace,type ConsoleOrganisation,type ConsoleOverview,type ConsoleRevision,
  type ConsoleRevisionPage,type ConsoleTraceRevision,type ConsoleWorker,
} from './generated.js';

export interface ConsoleHooks{zone:string;query:URLSearchParams;navigate:(route:string)=>unknown;setQuery:(q:URLSearchParams)=>void}

const shortId=(id:string)=>id.slice(0,8);
const mono=(text:string)=>el('span',{class:'mono'},text);
const none=()=>el('span',{class:'muted'},'—');
const words=(code:string)=>statusLabel(code.toLowerCase());
const stamp=(value:string|null|undefined,zone:string):Child=>value?el('span',{class:'nowrap'},`${formatDate(value,zone)} ${formatTime(value,zone)}`):none();
const span=(ms:number|null)=>ms===null?none():duration(ms/1000);
const release=(value:string)=>value==='unknown'?el('span',{class:'muted'},'Not reported'):mono(value);
const jobTitle=(j:ConsoleJob)=>`${words(j.kind)} · ${shortId(j.id)}`;
/** A change in words from the shared audit catalogue; the server sends the action name alone. */
function revisionWords(r:ConsoleTraceRevision):string{
  const known=(AUDIT_ACTION_CATALOGUE as Record<string,{noun:string;verb:string}>)[r.action];
  return known?`${words(known.noun)} · ${known.verb}`:`${words(r.kind)} · changed`;
}
async function copyId(id:string,what:string){
  try{await navigator.clipboard.writeText(id);notify(`${what} ID copied.`);}
  catch{notify(`Copying is blocked here. The ID is ${id}`,'info');}
}
/** An id as its first eight characters, with the whole of it one click away. */
const idCell=(id:string,what:string)=>el('span',{class:'console-id'},mono(shortId(id)),
  iconButton(`Copy ${what.toLowerCase()} ID ${shortId(id)}`,'copy',()=>copyId(id,what),{class:'bare'}));
const help=(label:string,text:string)=>{const b:HTMLButtonElement=iconButton(label,'help',()=>popover(b,panel=>panel.append(
  el('div',{class:'popover-section'},el('p',{},text))),{label}),{class:'bare'});return b;};
const panel=(...children:Child[])=>el('section',{class:'panel'},...children);
const opsTile=(label:string,value:string,tone:'ok'|'warn'|'err',detail:string)=>el('div',{class:'ops-tile'},el('span',{},label),el('strong',{},value),el('small',{},detail),el('i',{class:tone}));

export async function consoleOverviewPage(target:HTMLElement,o:ConsoleHooks){
  const d=await get<ConsoleOverview>('/api/console/overview'),w=d.worker_state,running=w.worker_liveness==='running';
  const faults=Object.entries(d.operational_faults),faultCount=faults.reduce((n,[,count])=>n+count,0);
  const failed=d.organisations.reduce((n,x)=>n+x.failed_jobs_24h,0),due=d.organisations.reduce((n,x)=>n+x.outbox_due,0);
  const built=[d.build.commit?`Commit ${d.build.commit}`:'Not an image build',d.build.build_date,d.build.image_digest].filter(Boolean).join(' · ');
  const maintenance=button(d.maintenance_notice?'Turn off maintenance notice':'Turn on maintenance notice',async()=>{
    maintenance.disabled=true;
    try{
      const next=await request<{enabled:boolean}>('/api/console/maintenance-notice',{method:'PUT',body:JSON.stringify({enabled:!d.maintenance_notice})});
      d.maintenance_notice=next.enabled;
      maintenance.textContent=d.maintenance_notice?'Turn off maintenance notice':'Turn on maintenance notice';
      notify(d.maintenance_notice?'Maintenance notice enabled.':'Maintenance notice disabled.');
    }catch(e){if(!sessionChanged(e))notify('Maintenance notice could not be changed.','error');}
    finally{maintenance.disabled=false;}
  },'secondary small',{'aria-pressed':String(d.maintenance_notice)});
  target.append(panel(sectionHead('Maintenance notice','Only the deployment operator can change this setting.'),maintenance));
  target.append(el('div',{class:'ov-stats ops-stats'},
    opsTile('API release',d.build.release,'ok',built),
    opsTile('Workers',running?`${w.workers_running} running`:w.worker_liveness==='never_seen'?'Never started':'Not responding',running?'ok':'err',
      w.worker_last_seen_age_seconds===null?'No worker has reported':`Last seen ${duration(w.worker_last_seen_age_seconds)} ago`),
    opsTile('Operational faults',String(faultCount),faultCount?'err':'ok',faultCount?plural(faults.length,'kind')+' since the API started':'None since the API started'),
    opsTile('Organisations',String(d.organisations.length)+(d.organisations_truncated?'+':''),'ok',plural(d.organisations.reduce((n,x)=>n+x.department_count,0),'department')),
    opsTile('Jobs queued',String(d.job_states.queued),'ok',`${d.job_states.running} running`),
    opsTile('Jobs failed',String(failed),failed?'warn':'ok','Last 24 hours'),
    opsTile('Notifications due',String(due),due?'warn':'ok',`${d.outbox_states.failed} failed`),
    opsTile('Monitor incidents',String(d.incidents_24h.down),d.incidents_24h.down?'warn':'ok',`Down in 24 hours · ${d.incidents_24h.up} up`)));
  const columns:Column<ConsoleWorker>[]=[
    {key:'worker',label:'Worker',text:r=>r.worker_id,cell:r=>mono(r.worker_id)},
    {key:'status',label:'Status',text:r=>r.fresh?'Live':'Not responding',cell:r=>r.fresh?badge('Live','ok'):badge('Not responding','neutral')},
    // A worker left on another build is the first thing to know when jobs behave differently.
    {key:'release',label:'Release',text:r=>r.release,cell:r=>el('span',{},release(r.release),r.fresh&&r.release!==d.build.release?[' ',badge('Differs from API','warn')]:'')},
    {key:'started',label:'Started',text:r=>r.started_at,cell:r=>stamp(r.started_at,o.zone)},
    {key:'seen',label:'Last seen',text:r=>r.last_seen_at,cell:r=>stamp(r.last_seen_at,o.zone)},
    {key:'passes',label:'Passes',num:true,sort:r=>r.passes,cell:r=>r.passes},
  ];
  target.append(panel(sectionHead('Workers',''),dataTable<ConsoleWorker>({id:'console-workers',noun:['worker','workers'],rows:d.workers,rowId:r=>r.worker_id,
    columns,toolbar:false,scroll:'page',empty:['No worker has reported','Start the background worker to process jobs.']}).root));
  target.append(panel(sectionHead('Operational faults',''),faults.length?table(['Fault','Count'],faults.map(([code,count])=>[mono(code),count]))
    :emptyLine('No faults since the API started.')));
  const queue=(label:string,states:Record<string,number>)=>{const held=Object.entries(states).filter(([,count])=>count>0);
    return el('div',{class:'ops-queue'},el('h3',{},label),el('div',{class:'ops-states'},...(held.length?held.map(([state,count])=>
      el('span',{class:'ops-state'+(['failed','retry','cancelled'].includes(state)?' err':' busy')},el('b',{},String(count)),state.replaceAll('_',' '))):[el('span',{class:'muted'},'Nothing recorded')])));};
  target.append(panel(sectionHead('Queues','',help('How these are measured',`Totals cover ${d.organisations_truncated?`the first ${d.organisations.length} organisations`:'every organisation'}. Jobs on private drafts stay private, so they are not counted.`)),
    el('div',{class:'ops-queues'},queue('Jobs',d.job_states),queue('Notifications',d.outbox_states))),
    footerStatus(statusBadge(running?'current':'attention',running?'Worker running':'Worker not running'),
      el('span',{class:'muted'},`${words(d.environment)} · ${d.database_backend} · ${formatTime(d.observed_at,o.zone)}`)));
}

export async function consoleOrganisationsPage(target:HTMLElement,o:ConsoleHooks){
  const d=await get<ConsoleOverview>('/api/console/overview');
  const jobs=(r:ConsoleOrganisation)=>o.navigate(routeHash('console',['jobs'],{organisation:r.id}).slice(1));
  const count=(n:number,tone:'warn'|'err')=>n?badge(String(n),tone):'0';
  const columns:Column<ConsoleOrganisation>[]=[
    {key:'id',label:'Organisation',text:r=>r.id,cell:r=>idCell(r.id,'Organisation')},
    {key:'timezone',label:'Timezone',text:r=>r.timezone,cell:r=>r.timezone.replaceAll('_',' ')},
    {key:'departments',label:'Departments',num:true,sort:r=>r.department_count,cell:r=>r.department_count},
    {key:'active',label:'Active jobs',num:true,sort:r=>r.active_jobs,cell:r=>r.active_jobs},
    {key:'failed',label:'Failed jobs, 24 h',num:true,sort:r=>r.failed_jobs_24h,cell:r=>count(r.failed_jobs_24h,'err')},
    {key:'due',label:'Notifications due',num:true,sort:r=>r.outbox_due,cell:r=>count(r.outbox_due,'warn')},
    {key:'undelivered',label:'Notifications failed',num:true,sort:r=>r.outbox_failed,cell:r=>count(r.outbox_failed,'err')},
    {key:'slots',label:'Shared slot limits',sort:false,cell:r=>el('span',{class:'nowrap'},`Short ${r.worker_slot_limits.interactive_limit} · Long ${r.worker_slot_limits.long_solve_limit} · CPU ${r.worker_slot_limits.cpu_cap}`)},
  ];
  target.append(panel(dataTable<ConsoleOrganisation>({id:'console-organisations',noun:['organisation','organisations'],rows:d.organisations,rowId:r=>r.id,
      columns,toolbar:false,scroll:'page',onOpen:jobs,rowButtons:r=>[button('Jobs',()=>jobs(r),'secondary small',{'aria-label':`Jobs of organisation ${shortId(r.id)}`})]}).root),
    footerStatus(el('span',{class:'muted'},plural(d.organisations.length,'organisation')+(d.organisations_truncated?' · more exist':''))));
}

/** A list the server pages, with filters kept in the address: rows are replaced in place, and an older answer is dropped. */
function pagedList<P extends {offset:number;limit:number;has_more:boolean},T>(o:{name:string;first:P;read:(offset:number)=>Promise<P>;rows:(page:P)=>T[];
  build:(rows:T[],loading:()=>boolean)=>ReturnType<typeof dataTable<T>>}){
  const rows=[...o.rows(o.first)],pager=el('div',{class:'dt-pager'}),failed=el('div');
  let page=o.first,reading=0;
  const read=newest(o.read),list=o.build(rows,()=>reading>0);
  const paint=()=>{const n=rows.length;renderPager(pager,{status:n?`${page.offset+1}–${page.offset+n}`:'',hasPrevious:page.offset>0,hasNext:page.has_more&&page.offset+page.limit<=CONSOLE_LIMITS.max_offset,
    prevLabel:`Previous ${o.name}`,nextLabel:`Next ${o.name}`,onPrevious:()=>load(Math.max(0,page.offset-page.limit)),onNext:()=>load(page.offset+page.limit)});};
  const load=async(offset=0):Promise<void>=>{failed.replaceChildren();reading++;
    try{const next=await read(offset);if(!next||!alive(list.root))return;
      page=next;rows.splice(0,rows.length,...o.rows(next));paint();}
    catch(e){if(!sessionChanged(e)&&alive(list.root))failed.replaceChildren(unavailableNote(o.name,e,{what:o.name,stale:true,after:'The list has not been updated.',retry:()=>void load(offset)}));}
    finally{reading--;if(alive(list.root))list.refresh(true);}};
  paint();
  return {nodes:[list.root,pager,failed],load};
}
const picker=(label:string,all:string,choices:{value:string;label:string}[],value:string,changed:(value:string)=>void)=>{
  const f=select(label,choices,choices.some(c=>c.value===value)?value:'',false,all);
  f.input.addEventListener('change',()=>changed(f.input.value));return f.wrap;};
/** Organisations to filter by. The lists work without them, so a failed read leaves only the one already chosen. */
async function organisationChoices(current:string){
  const ids=await background<ConsoleOverview>('/api/console/overview').then(d=>d.organisations.map(x=>({value:x.id,label:`${shortId(x.id)} · ${x.timezone.replaceAll('_',' ')}`})),
    e=>{if(sessionChanged(e))throw e;return [];});
  return current&&!ids.some(x=>x.value===current)?[...ids,{value:current,label:shortId(current)}]:ids;
}
/** Filters named in the address (`organisation`) as the server's parameters (`organisation_id`). */
function filters(o:ConsoleHooks,names:Record<string,string>,changed:()=>void){
  const query=new URLSearchParams(o.query);
  return {value:(key:string)=>query.get(key)||'',
    set:(key:string)=>(value:string)=>{if(value)query.set(key,value);else query.delete(key);o.setQuery(new URLSearchParams(query));changed();},
    path:(route:string,offset:number,only=Object.keys(names))=>{const p=new URLSearchParams({offset:String(offset),limit:String(CONSOLE_LIMITS.page_size)});
      for(const key of only)if(query.get(key))p.set(names[key],query.get(key)!);return `${route}?${p}`;}};
}

export async function consoleJobsPage(target:HTMLElement,o:ConsoleHooks){
  const f=filters(o,{organisation:'organisation_id',status:'status',kind:'kind'},()=>void list.load());
  const read=(offset:number)=>get<ConsoleJobPage>(f.path('/api/console/jobs',offset));
  const [first,organisations]=await Promise.all([read(0),organisationChoices(f.value('organisation'))]);
  const open=(j:ConsoleJob,position?:PanelPosition)=>tracePanel(j,o,position);
  const columns:Column<ConsoleJob>[]=[
    {key:'job',label:'Job',sort:false,cell:j=>button(jobTitle(j),()=>open(j),'link-button')},
    {key:'organisation',label:'Organisation',sort:false,cell:j=>mono(shortId(j.organisation_id))},
    {key:'status',label:'Status',sort:false,cell:j=>statusBadge(j.status)},
    {key:'release',label:'Release',sort:false,cell:j=>release(j.release)},
    {key:'queue',label:'Queue delay',num:true,sort:false,cell:j=>span(j.queue_delay_ms)},
    {key:'run',label:'Run time',num:true,sort:false,cell:j=>span(j.run_duration_ms)},
    {key:'attempts',label:'Attempts',num:true,sort:false,cell:j=>j.attempts},
    {key:'error',label:'Error',sort:false,cell:j=>j.error_code?mono(j.error_code):none()},
    {key:'created',label:'Created',sort:false,cell:j=>stamp(j.created_at,o.zone)},
  ];
  const list=pagedList<ConsoleJobPage,ConsoleJob>({name:'jobs',first,read,rows:p=>p.jobs,build:(rows,loading)=>dataTable<ConsoleJob>({id:'console-jobs',noun:['job','jobs'],
    rows,rowId:j=>j.id,columns,toolbar:false,serverPaged:true,scroll:'page',loading,onOpen:open,empty:['No jobs match','']})});
  target.append(el('div',{class:'toolbar',role:'group','aria-label':'Job filters'},
      picker('Organisation','All organisations',organisations,f.value('organisation'),f.set('organisation')),
      picker('Status','All statuses',CONSOLE_JOB_STATES.map((x:string)=>({value:x,label:words(x)})),f.value('status'),f.set('status')),
      picker('Kind','All kinds',CONSOLE_JOB_KINDS.map((x:string)=>({value:x,label:words(x)})),f.value('kind'),f.set('kind'))),
    panel(...list.nodes),footerStatus(el('span',{class:'muted'},`Newest first · jobs on private drafts are not listed${first.organisations_truncated?` · first ${CONSOLE_LIMITS.organisations} organisations`:''}`)));
}

/** One job's trace: its release, how long it waited and ran, each attempt, and what was configured shortly before it. */
function tracePanel(j:ConsoleJob,o:ConsoleHooks,position?:PanelPosition){
  dockPanel({key:'console-job',title:jobTitle(j),position,mark:rowMark(j.id),build:d=>{
    const load=async()=>{d.body.replaceChildren(skeleton('line','Loading the job’s trace…'));
      try{const t=await get<ConsoleJobTrace>(`/api/console/jobs/${encodeURIComponent(j.id)}/trace?organisation_id=${encodeURIComponent(j.organisation_id)}`);if(alive(d.body))d.body.replaceChildren(...traceBody(t,o));}
      catch(e){if(!sessionChanged(e)&&alive(d.body))d.body.replaceChildren(unavailableNote('this job’s trace',e,{what:'the job’s trace',retry:()=>void load()}));}};
    void load();}});
}
function traceBody(t:ConsoleJobTrace,o:ConsoleHooks):HTMLElement[]{
  const j=t.job,facts=(rows:[string,Child][])=>el('dl',{class:'request-facts'},...rows.flatMap(([label,value])=>[el('dt',{},label),el('dd',{},value)]));
  const section=(title:string,...children:Child[])=>el('section',{class:'console-trace'},el('h3',{},title),...children);
  return [
    section('Timing',facts([['Queue delay',span(j.queue_delay_ms)],['Run time',span(j.run_duration_ms)],['Created',stamp(j.created_at,o.zone)],
      ['Started',stamp(j.started_at,o.zone)],['Completed',stamp(j.completed_at,o.zone)]]),
      j.attempts>1?emptyLine('The queue delay runs to the latest attempt, so it includes the earlier ones.'):''),
    section('Release',facts([['Status',statusBadge(j.status)],['Release',release(j.release)],['Worker',release(j.worker_id)],
      ...(j.error_code?[['Error',mono(j.error_code)] as [string,Child]]:[]),['Job',idCell(j.id,'Job')],['Organisation',idCell(j.organisation_id,'Organisation')],
      ['Department',idCell(j.department_id,'Department')]])),
    section('Attempts',j.attempt_history.length?table(['Attempt','Outcome','Release','Started'],j.attempt_history.map(a=>[
      String(a.attempt),el('span',{},statusBadge(a.status),a.error_code?[el('br'),el('small',{class:'muted'},a.error_code)]:''),release(a.release),stamp(a.started_at,o.zone)]))
      :emptyLine('No attempts recorded.')),
    section(`Configuration changes in the ${t.window_hours} hours before`,t.preceding_revisions.length?table(['When','Change','Reference'],t.preceding_revisions.map(r=>[
      stamp(r.created_at,o.zone),revisionWords(r),mono(r.correlation_id)])):emptyLine('No configuration changed in this department.'),
      t.revisions_truncated?emptyLine(`Only the latest ${t.preceding_revisions.length} are shown.`):''),
  ];
}

export async function consoleIncidentsPage(target:HTMLElement,o:ConsoleHooks){
  const f=filters(o,{organisation:'organisation_id',state:'state'},()=>{void incidents.load();void revisions.load();});
  const readIncidents=(offset:number)=>get<ConsoleIncidentPage>(f.path('/api/console/incidents',offset));
  const readRevisions=(offset:number)=>get<ConsoleRevisionPage>(f.path('/api/console/config-revisions',offset,['organisation']));
  const [found,changed,organisations]=await Promise.all([readIncidents(0),readRevisions(0),organisationChoices(f.value('organisation'))]);
  const incidents=pagedList<ConsoleIncidentPage,ConsoleIncident>({name:'incidents',first:found,read:readIncidents,rows:p=>p.incidents,build:(rows,loading)=>dataTable<ConsoleIncident>({
    id:'console-incidents',noun:['incident','incidents'],rows,rowId:r=>r.id,toolbar:false,serverPaged:true,scroll:'page',loading,empty:['No monitor incidents',''],columns:[
      {key:'source',label:'Source',sort:false,cell:r=>mono(r.source)},
      {key:'state',label:'State',sort:false,cell:r=>r.state==='up'?badge('Up','ok'):badge('Down','err')},
      {key:'organisation',label:'Organisation',sort:false,cell:r=>mono(shortId(r.organisation_id))},
      {key:'department',label:'Department',sort:false,cell:r=>mono(shortId(r.department_id))},
      {key:'received',label:'Received',sort:false,cell:r=>stamp(r.received_at,o.zone)}]})});
  const revisions=pagedList<ConsoleRevisionPage,ConsoleRevision>({name:'configuration changes',first:changed,read:readRevisions,rows:p=>p.revisions,build:(rows,loading)=>dataTable<ConsoleRevision>({
    id:'console-revisions',noun:['change','changes'],rows,rowId:r=>r.id,toolbar:false,serverPaged:true,scroll:'page',loading,empty:['No configuration changes',''],columns:[
      {key:'change',label:'Change',sort:false,cell:r=>revisionWords(r)},
      {key:'organisation',label:'Organisation',sort:false,cell:r=>mono(shortId(r.organisation_id))},
      {key:'department',label:'Department',sort:false,cell:r=>mono(shortId(r.department_id))},
      {key:'when',label:'When',sort:false,cell:r=>stamp(r.created_at,o.zone)},
      {key:'reference',label:'Reference',sort:false,cell:r=>mono(r.correlation_id)}]})});
  const signIns=found.sign_in_outcomes;
  target.append(el('div',{class:'toolbar',role:'group','aria-label':'Incident filters'},
      picker('Organisation','All organisations',organisations,f.value('organisation'),f.set('organisation')),
      picker('Monitor state','Up and down',[{value:'down',label:'Down'},{value:'up',label:'Up'}],f.value('state'),f.set('state'))),
    panel(sectionHead('Monitor incidents',''),...incidents.nodes),
    panel(sectionHead('Sign-in outcomes','',help('How sign-ins are counted','Every sign-in on this deployment, whichever organisation is chosen. A failure repeated within the throttling window is recorded once.')),
      Object.keys(signIns.last_7d).length?table(['Outcome','Last 24 hours',`Last ${CONSOLE_LIMITS.sign_in_days} days`],Object.entries(signIns.last_7d).map(([outcome,week])=>[words(outcome),signIns.last_24h[outcome]||0,week]))
        :emptyLine(`No sign-ins in the last ${CONSOLE_LIMITS.sign_in_days} days.`)),
    panel(sectionHead('Configuration changes',`Last ${changed.window_days} days`),...revisions.nodes));
}
