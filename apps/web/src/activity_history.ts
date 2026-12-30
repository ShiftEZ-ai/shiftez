/** Desktop Activity History explorer.  It keeps filters in the URL request and asks the server
 * for one immutable page at a time.  Details stay in a docked drawer until requested. */
import {badge,button,el,empty,field,formatDate,formatTime,select,type Child} from './dom.js';
import {get,request} from './api.js';
import {dockPanel} from './side_panel.js';
import {AUDIT_ACTION_CATALOGUE,type AuditRow} from './generated.js';

type Department={id:string;name:string};
type Page={events:AuditRow[];has_more:boolean;next_cursor:string|null;limit:number;departments?:Department[];people?:{id:string;display_name:string}[]};
export interface ActivityHistoryHooks{platform?:boolean;zone:string}

const safe=(value:string)=>value.trim().slice(0,128);
const stamp=(value:string,zone:string)=>`${formatDate(value,zone)} ${formatTime(value,zone)}`;
const words=(row:AuditRow)=>{
  const meta=(AUDIT_ACTION_CATALOGUE as Record<string,{verb:string;noun:string;colour:string}>)[row.action];
  return {verb:meta?.verb||row.action, noun:meta?.noun||row.kind||'activity', tone:(meta?.colour||'neutral') as any};
};

function detail(row:AuditRow, zone:string){
  dockPanel({key:'activity-history-entry',title:'Activity detail',width:500,build:({body})=>{
    const detail=row.detail||{};
    const facts:[string,Child][]=[['When',stamp(row.created_at,zone)],['Actor',row.actor_display_name||'Account not available'],
      ['Action',row.action],['Target type',row.kind||'Activity'],['Department',row.department||'Current department'],
      ['Outcome',String((detail as any).outcome||'Recorded')],['Request or trace ID',row.correlation_id]];
    body.append(el('dl',{class:'request-facts'},...facts.flatMap(([label,value])=>[el('dt',{},label),el('dd',{},value)])),
      row.reason?el('p',{class:'audit-said'},row.reason):'',
      el('details',{},el('summary',{},'Technical evidence'),el('pre',{class:'mono activity-json'},JSON.stringify(detail,null,2))));
  }});
}

function query(filters:Record<string,string>, cursor:string, platform:boolean){
  const p=new URLSearchParams();for(const [key,value] of Object.entries(filters))if(value)p.set(key,value);
  if(cursor)p.set('cursor',cursor);
  p.set('limit','50');
  return `${platform?'/api/platform/audit':'/api/audit'}?${p}`;
}

export async function activityHistoryPage(target:HTMLElement,hooks:ActivityHistoryHooks){
  const platform=!!hooks.platform;
  const root=el('section',{class:'panel activity-history'}), filters:Record<string,string>={};
  let cursor='', page:Page;
  const search=field('Search request or trace ID','search','',{autocomplete:'off'});
  const actor=field('Actor ID','text','',{autocomplete:'off'});
  const impersonator=field('Impersonator ID','text','',{autocomplete:'off'});
  const support=field('Support grant ID','text','',{autocomplete:'off'});
  const action=field('Action','text','',{placeholder:'e.g. support.open'});
  const targetType=field('Target type','text','',{placeholder:'e.g. organisation'});
  const outcome=select('Outcome',[{value:'',label:'Any outcome'},{value:'success',label:'Success'},{value:'refused',label:'Refused'},{value:'error',label:'Error'}],'',false);
  const department=select('Department',[{value:'',label:'Every department'}],'',false);
  const from=field('From date','date',''),to=field('To date','date','');
  const form=el('form',{class:'activity-filters',role:'search'},search.wrap,actor.wrap,impersonator.wrap,support.wrap,action.wrap,targetType.wrap,
    outcome.wrap,department.wrap,el('div',{class:'activity-date-range'},from.wrap,to.wrap),button('Apply filters',()=>{void load(true)},'primary'));
  const list=el('div',{class:'audit-feed'}), status=el('span',{class:'muted'}), next=button('Next page',()=>void load(false),'secondary small');
  const exportCsv=el('a',{class:'link-button secondary small',href:'#',download:''},'Export CSV') as HTMLAnchorElement;
  const exportJsonl=el('a',{class:'link-button secondary small',href:'#',download:''},'Export JSONL (SIEM)') as HTMLAnchorElement;
  const forwarding=platform?button('SIEM forwarding',()=>void forwardingPanel(),'secondary small'):null;
  const toolbar=el('div',{class:'form-footer'},exportCsv,exportJsonl,forwarding||'');
  form.addEventListener('submit',event=>{event.preventDefault();void load(true);});
  const current=()=>({q:safe(search.input.value),actor_id:safe(actor.input.value),impersonator_id:safe(impersonator.input.value),
    support_grant_id:safe(support.input.value),action:safe(action.input.value),target_type:safe(targetType.input.value),
    outcome:outcome.input.value,department_id:department.input.value,from:from.input.value,to:to.input.value,correlation_id:safe(search.input.value)});
  const draw=()=>{
    list.replaceChildren(...(page.events.length?page.events.map(row=>{
      const w=words(row),who=row.actor_display_name||'Account not available';
      return el('button',{type:'button',class:'activity-row',onClick:()=>detail(row,hooks.zone)},
        el('span',{class:'audit-time mono'},stamp(row.created_at,hooks.zone)),badge(w.noun,w.tone,'audit-kind'),
        el('span',{class:'activity-summary'},el('strong',{},who),` ${w.verb} `,row.target_label||w.noun),
        (row.detail as any)?.outcome?badge(String((row.detail as any).outcome),String((row.detail as any).outcome)==='success'?'ok':'warn'):'');
    }):[empty('No activity matches','Try a broader date range or clear a filter.',null,'history')]));
    status.textContent=page.events.length?`${page.events.length} activities`:'No activities';
    next.hidden=!page.has_more;next.disabled=!page.has_more;
    const base=platform?'/api/platform/audit.jsonl':'/api/audit.jsonl';const qs=new URLSearchParams(current() as Record<string,string>);
    exportJsonl.href=`${base}?${qs}`;exportCsv.href=`${platform?'/api/platform/audit.csv':'/api/audit.csv'}?${qs}`;
  };
  const load=async(reset:boolean)=>{
    if(reset){cursor='';Object.assign(filters,current());}
    page=await get<Page>(query(filters,cursor,platform));cursor=page.next_cursor||'';draw();
    if(page.departments?.length){const old=department.input.value;department.input.replaceChildren(el('option',{value:''},'Every department'),...page.departments.map(d=>el('option',{value:d.id},d.name)));department.input.value=old;}
  };
  const forwardingPanel=async()=>{
    const config=await get<{enabled:boolean;endpoint:string}>('/api/platform/audit/forwarding');
    dockPanel({key:'activity-forwarding',title:'SIEM forwarding',width:460,build:({body})=>{
      const endpoint=field('HTTPS endpoint','url',config.endpoint,{placeholder:'https://siem.example.test/audit'}), enabled=el('input',{type:'checkbox',checked:config.enabled}) as HTMLInputElement;
      const save=button('Save forwarding',async()=>{await request('/api/platform/audit/forwarding',{method:'PUT',body:JSON.stringify({enabled:enabled.checked,endpoint:endpoint.input.value.trim()})});body.replaceChildren(el('p',{},'Forwarding settings saved.'));},'primary');
      body.append(el('p',{class:'hint'},'Activity History can be forwarded as JSONL. The endpoint must use HTTPS.'),endpoint.wrap,el('label',{class:'check'},enabled,'Enable forwarding'),el('div',{class:'form-footer'},save));
    }});
  };
  root.append(el('header',{class:'panel-head'},el('div',{},el('h2',{},'Activity History'),el('p',{class:'muted'},platform?'Operator activity across this organisation':'Recorded activity in this department')),toolbar),form,list,el('div',{class:'dt-pager'},status,next));target.append(root);await load(true);
}
