/** Support access, both sides (apps/api/services/support_access.py): the platform operator asks to read one department,
 *  an administrator there answers, and the bar over a support session says so. The server enforces all of it. */
import {area,badge,button,confirmAction,el,field,formButton,formDialog,formatDate,formatTime,notify,plural,select,type BadgeTone} from './dom.js';
import {get,moveSession,request} from './api.js';
import {dataTable} from './table_view.js';
import {SUPPORT_HOURS,type PlatformSupport,type SupportGrantList,type SupportGrantView,type SupportRequest} from './generated.js';

const STATES:Record<SupportGrantView['state'],[string,BadgeTone]>={pending:['Waiting for an answer','warn'],lapsed:['Not answered',''],
  declined:['Declined',''],active:['Approved','ok'],expired:['Expired',''],ended:['Ended','']};
const when=(value:string,zone:string)=>`${formatDate(value,zone)} ${formatTime(value,zone)}`;
const length=(hours:number)=>plural(hours,'hour');
const stateBadge=(g:SupportGrantView)=>badge(...STATES[g.state]);
const requester=(g:SupportGrantView)=>g.requested_by||'Support team';
const reason=(g:SupportGrantView)=>g.reason||'Details hidden';
/** What the time says in each state: how long was asked for, until when it is open, or when it closed. */
const time=(g:SupportGrantView,zone:string)=>g.state==='active'?`Until ${when(g.expires_at!,zone)}`
  :g.ended_at?`Ended ${when(g.ended_at,zone)}`:g.state==='expired'?`Expired ${when(g.expires_at!,zone)}`:length(g.hours);
const ours='/api/support-access';
const send=<T,>(path:string,body?:unknown,signal?:AbortSignal)=>request<T>(path,{method:'POST',signal,...(body?{body:JSON.stringify(body)}:{})});
async function allPlatformSupport(path:string):Promise<PlatformSupport>{
  const grants:SupportGrantView[]=[],departments:PlatformSupport['departments']=[];
  // Each response contains both lists. Once one ends, ignore its repeated first page.
  let cursor:string|null|undefined,departmentCursor:string|null|undefined;
  do{
    const query=new URLSearchParams();
    if(cursor)query.set('cursor',cursor);
    if(departmentCursor)query.set('department_cursor',departmentCursor);
    const page=await request<PlatformSupport>(query.size?`${path}?${query}`:path,{method:'GET',cache:'no-store'});
    if(cursor!==null){grants.push(...page.grants);cursor=page.next_cursor??null;}
    if(departmentCursor!==null){departments.push(...page.departments);departmentCursor=page.departments_next_cursor??null;}
  }while(cursor||departmentCursor);
  return {grants,departments,next_cursor:null,departments_next_cursor:null};
}

/** The operator's side, in an organisation's panel. `moved`: the browser now holds another session. */
export async function platformSupport(organisation:{id:string;name:string},zone:string,moved:()=>void):Promise<HTMLElement>{
  const path=`/api/platform/organisations/${encodeURIComponent(organisation.id)}/support`;
  const root=el('section',{class:'support-access'});
  const load=async()=>draw(await allPlatformSupport(path));
  const ask=(data:PlatformSupport)=>formDialog('Request support access',`An administrator of ${organisation.name} must approve it. You can then read one department, and change nothing.`,form=>{
    const department=select('Department',data.departments.map(d=>({value:d.id,label:d.name})));
    const hours=select('For',SUPPORT_HOURS.map(n=>({value:String(n),label:length(n)})),'4'),reason=area('Reason');
    reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;
    form.append(department.wrap,hours.wrap,reason.wrap);
    return async()=>{const body:SupportRequest={department_id:department.input.value,hours:Number(hours.input.value),reason:reason.input.value.trim()};
      await send<SupportGrantList>(path,body);
      await load();notify('Request sent. It shows on their Access & approvals page.');};
  },'Send request');
  const draw=(data:PlatformSupport)=>root.replaceChildren(el('h3',{},'Support access'),
    ...(data.grants.length?[el('ul',{class:'history-list'},...data.grants.map(g=>{
      const open=g.state==='active'&&g.mine?button('Open',async()=>{await moveSession(signal=>send(`${path}/${encodeURIComponent(g.id)}/open`,undefined,signal));moved();},'primary'):null;
      const end=g.state==='active'||g.state==='pending'?formButton(g.state==='active'?'End access':'Withdraw',()=>confirmAction(g.state==='active'?'End this support access?':'Withdraw this request?',
        g.state==='active'?'It closes at once. Reading again needs a new request.':'',async reason=>{await send(`${path}/${encodeURIComponent(g.id)}/end`,{reason});await load();},g.state==='active'?'End access':'Withdraw'),'secondary'):null;
      return el('li',{},el('strong',{},g.department,' ',stateBadge(g)),el('span',{},reason(g)),el('small',{},requester(g),' · ',time(g,zone)),
        open||end?el('div',{class:'actions'},open,end):null);}))]:[]),
    el('div',{class:'form-footer'},formButton('Request access',()=>ask(data),'secondary')));
  await load();
  return root;
}

/** The organisation's side: Access & approvals › Support access. */
export async function supportAccessPage(target:HTMLElement,zone:string,refresh:()=>Promise<unknown>|unknown){
  const {grants}=await get<SupportGrantList>(ours);
  const decide=(g:SupportGrantView,step:'approve'|'decline'|'end',title:string,words:string,label:string,done:string)=>formButton(label,()=>confirmAction(title,words,async reason=>{
    await send(`${ours}/${encodeURIComponent(g.id)}/${step}`,{reason});await refresh();notify(done);},label),step==='approve'?'primary':'secondary');
  target.append(dataTable<SupportGrantView>({id:'support-access',noun:['request','requests'],rows:grants,rowId:g=>g.id,panel:true,
    empty:['No support requests','When the support team needs to look at a department, it asks here first.'],emptyIcon:'history',
    columns:[
      {key:'who',label:'Asked by',text:requester,cell:requester},
      {key:'department',label:'Department',text:g=>g.department,facet:g=>g.department,cell:g=>g.department},
      {key:'state',label:'Status',text:g=>STATES[g.state][0],facet:g=>STATES[g.state][0],cell:stateBadge},
      {key:'reason',label:'Reason',text:reason,cell:reason},
      {key:'time',label:'Time',sort:g=>g.expires_at||g.created_at,cell:g=>time(g,zone)},
      {key:'asked',label:'Asked on',sort:g=>g.created_at,cell:g=>when(g.created_at,zone)},
      {key:'decided',label:'Answered by',text:g=>g.decided_by||'',cell:g=>g.decided_by||''},
    ],
    rowButtons:g=>g.state==='active'?[decide(g,'end','End this support access?',`${requester(g)} loses access at once.`,'End access','Support access ended.')]
      :g.state==='pending'?[decide(g,'approve',`Let ${requester(g)} read ${g.department}?`,`For ${length(g.hours)}. They see names, rotas and drafts, wishes, rules, events, announcements, reports, feedback with its screenshots, and the audit log. They see that someone is away, not why: the kind of leave and the typed reasons stay hidden. Of an event for certain people they see the time and, if it blocks duties, its title and who is busy. They see nothing about your plan or billing. They can change nothing, and you can end it at any time.`,'Approve','Support access approved.'),
        decide(g,'decline','Decline this request?','They get no access.','Decline','Request declined.')]:[],
  }).root);
}

/** Over every page of a support session: whose data this is, that nothing saves, until when, and the way out. */
export const supportBar=(who:{organisation:string;department:string;until:string;zone:string},moved:()=>void)=>
  el('div',{class:'support-bar',role:'region','aria-label':'Support access'},el('strong',{},`Support access: ${who.organisation} · ${who.department}`),
    el('span',{},`Read only until ${when(who.until,who.zone)}`),button('Leave',async()=>{await moveSession(signal=>send(ours+'/leave',undefined,signal));moved();},'secondary'));
