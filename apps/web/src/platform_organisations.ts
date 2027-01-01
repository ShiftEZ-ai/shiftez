/** Console › Organisations (#console/organisations): the platform operator sets up, pauses and reactivates the
 *  organisations on this deployment, and records what they paid. The server sends each one's settings and counts, never its rotas or people beyond
 *  the administrator invited here (apps/api/services/platform_organisations.py). */
import {
  alive,badge,button,check,confirmAction,el,emptyLine,field,formatDate,formatTime,formButton,formDialog,area,CAPABILITY,note,notify,select,roleLabel,
  roleForCapability,timeZoneChoices,unavailableNote,weekdayOptions,WEEKDAYS,type Child,
} from './dom.js';
import {command,get,request,sessionChanged} from './api.js';
import {accountParts,recordPayment} from './billing_account.js';
import {linkDialog,signInNameField} from './accounts.js';
import {platformSupport} from './support_access.js';
import {skeleton} from './loading.js';
import {dockPanel,rowMark,type PanelPosition} from './side_panel.js';
import {dataTable,type Column} from './table_view.js';
import {DATA_REGION_LABEL,dataRegionText,dataRegionValue} from './data_region.js';
import {
  AUDIT_ACTION_CATALOGUE,type BillingAccount,type DepartmentCreatePreview,type PlatformDepartmentAdmin,type PlatformOrganisation,type PlatformOrganisationChanged,
  type PlatformOrganisationCreate,type PlatformOrganisationDetail,type PlatformOrganisationList,
} from './generated.js';

const PATH='/api/platform/organisations';
const PAGE_SIZE=50;
async function allOrganisations():Promise<PlatformOrganisationList>{
  const organisations:PlatformOrganisation[]=[];let cursor:string|undefined;let total=0;
  do{
    const query=new URLSearchParams({limit:String(PAGE_SIZE)});if(cursor)query.set('cursor',cursor);
    const page=await request<PlatformOrganisationList>(`${PATH}?${query}`,{method:'GET',cache:'no-store'});
    organisations.push(...page.organisations);total=page.total;cursor=page.next_cursor||undefined;
  }while(cursor);
  return {organisations,total,next_cursor:null};
}
/** `moved`: the browser now holds a session in another organisation, so the app starts afresh. */
export interface PlatformHooks{zone:string;refresh:()=>Promise<unknown>|unknown;moved:()=>void}

const post=(path:string,body:unknown)=>request<PlatformOrganisationChanged>(PATH+path,{method:'POST',body:JSON.stringify(body)});
const never=()=>el('span',{class:'muted'},'Never');
const day=(value:string|null,zone:string)=>value?el('span',{class:'nowrap'},formatDate(value,zone)):never();
const stamp=(value:string,zone:string)=>el('span',{class:'nowrap'},`${formatDate(value,zone)} ${formatTime(value,zone)}`);
const stateWord=(o:PlatformOrganisation)=>o.paused_at?'Paused':'Active';
const stateBadge=(o:PlatformOrganisation)=>badge(stateWord(o),o.paused_at?'warn':'ok');
const did=(action:string)=>{const known=(AUDIT_ACTION_CATALOGUE as Record<string,{noun:string;verb:string}>)[action];
  return known?.noun==='organisation'?known.verb[0].toUpperCase()+known.verb.slice(1):'New invitation link';};
/** The invitation link, shown this once. */
const showLink=(changed:PlatformOrganisationChanged)=>{const admin=changed.organisation.first_admin;
  linkDialog('Invitation link','the administrator',
    {one_time_link:changed.one_time_link||undefined,link:{expires_at:admin?.invite_expires_at||''}});};

function newOrganisation(o:PlatformHooks,open:(row:PlatformOrganisation)=>void){
  // Chosen once for this form: Create pressed again after a lost answer finds the organisation it already made.
  const id=crypto.randomUUID();
  formDialog('New organisation','It starts with one department and one administrator. You give the administrator a one-time link; they choose their own password.',form=>{
    const name=field('Organisation name','text','',{required:true,maxLength:160,autocomplete:'off'});
    const department=field('First department','text','',{required:true,maxLength:160,autocomplete:'off'});
    const zone=select('Time zone',timeZoneChoices(o.zone),o.zone),week=select('Week starts on',weekdayOptions(),'0');
    const admin=field('Administrator’s name','text','',{required:true,maxLength:160,autocomplete:'off'});
    const email=field('Administrator’s email','email','',{required:true,maxLength:254,autocomplete:'off'});
    const username=signInNameField(email.input),reason=area('Reason');reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;
    const region=el('dl',{class:'request-facts span-2'},el('dt',{},DATA_REGION_LABEL),
      el('dd',{},'Deployment default. Check the assigned region after creation.'));
    form.append(name.wrap,department.wrap,region,zone.wrap,week.wrap,admin.wrap,email.wrap,username.wrap,reason.wrap);
    return async()=>{
      const body:PlatformOrganisationCreate={id,name:name.input.value.trim(),department_name:department.input.value.trim(),timezone:zone.input.value,
        week_start:Number(week.input.value),first_admin:{display_name:admin.input.value.trim(),email:email.input.value.trim(),username:username.input.value},reason:reason.input.value.trim()};
      const made=await post('',body);
      await o.refresh();open(made.organisation);showLink(made);
    };
  },'Create organisation');
}

/** department.create, reviewed by the server before it is confirmed. Test deployments alone: the server refuses others. */
function newDepartment(people:readonly PlatformDepartmentAdmin[],o:PlatformHooks,done:()=>Promise<void>){
  formDialog('New department','It belongs to your organisation. Its name ends with “(test)”, and its administrator is someone else with a test account.',form=>{
    const name=field('Department name','text','',{required:true,maxLength:160,autocomplete:'off',pattern:'.*\\S.*\\(test\\)\\s*',title:'End the name with (test)'});
    const admin=select('First administrator',people.map(i=>({value:i.id,label:i.display_name}))),reason=area('Reason');
    reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;
    form.append(name.wrap,admin.wrap,reason.wrap);
    if(!people.length)form.append(note(`No test account can be its ${roleLabel(roleForCapability(CAPABILITY.ADMIN))} yet. Mark one in Access & approvals › People & roles.`,'info'));
    return async()=>{
      const payload={name:name.input.value.trim(),first_admin_identity_id:admin.input.value,reason:reason.input.value.trim()};
      const review=await request<DepartmentCreatePreview>('/api/commands/preview',{method:'POST',question:true,body:JSON.stringify({kind:'department.create',payload})});
      if(!review.would_create)throw new Error('A department with this name already exists.');
      await command('department.create',payload,undefined,undefined,review.expected_fingerprint);
      await o.refresh();await done();notify(`${review.name} created.`);
    };
  },'Create department');
}

function organisationPanel(row:PlatformOrganisation,o:PlatformHooks,position?:PanelPosition){
  dockPanel({key:'platform-organisation',title:row.name,position,mark:rowMark(row.id),build:d=>{
    const bills=el('div',{class:'billing'}),billing=`${PATH}/${encodeURIComponent(row.id)}`;
    const drawBills=(a:BillingAccount)=>bills.replaceChildren(...accountParts(a),
      ...a.invoices.length?[el('div',{class:'form-footer'},formButton('Record payment',()=>recordPayment(a,billing+'/payments',drawBills),'secondary'))]:[]);
    const loadBills=async()=>{
      try{const account=await get<BillingAccount>(billing+'/billing');if(alive(d.body))drawBills(account);}
      catch(e){if(!sessionChanged(e)&&alive(d.body))bills.replaceChildren(unavailableNote('its invoices',e,{what:'the invoices',retry:()=>void loadBills()}));}};
    const draw=(detail:PlatformOrganisationDetail,support:HTMLElement|null)=>{
      const x=detail.organisation,admin=x.first_admin,path='/'+encodeURIComponent(x.id);
      const change=async(step:string,reason:string,more={})=>{const changed=await post(path+step,{reason,...more});await o.refresh();await load();return changed;};
      const actions=[
        x.paused_at?formButton('Reactivate',()=>confirmAction(`Reactivate ${x.name}?`,'Everyone who had access has it again, and waiting work continues.',async reason=>{
            await change('/reactivate',reason);notify(`${x.name} is active again.`);},'Reactivate'),'primary')
          :x.own?null:formButton('Pause',()=>{const billed=check('Bill it for the days it is paused',detail.pause_billed,'If not, reactivating it takes the full days in between off its invoices. The day you pause it and the day you reactivate it count as used.');
            confirmAction(`Pause ${x.name}?`,'Nobody there can sign in or work until you reactivate it. Nothing is deleted.',async reason=>{
              await change('/pause',reason,{billed:(billed.input as HTMLInputElement).checked});notify(`${x.name} is paused.`);},'Pause',billed.wrap);},'secondary'),
        admin&&!admin.accepted_at?formButton('New invitation link',()=>confirmAction('Make a new invitation link?','The earlier link stops working.',async reason=>
            showLink(await change('/invitation',reason)),'Make link'),'secondary'):null,
        detail.department_admins?formButton('New department',()=>newDepartment(detail.department_admins!,o,load),'secondary'):null].filter(Boolean) as HTMLElement[];
      const facts:[string,Child][]=[['Status',stateBadge(x)],...(x.paused_at?[['Paused',stamp(x.paused_at,o.zone)],['Reason',x.paused_reason||''],['Paused days',detail.pause_billed?'Billed':'Not billed']] as [string,Child][]:[]),
        [DATA_REGION_LABEL,dataRegionValue(x,'console')],
        ['Departments',String(x.departments)],['People who can sign in',String(x.sign_ins)],['Last sign-in',day(x.last_sign_in_at,o.zone)],
        ['Time zone',x.timezone.replaceAll('_',' ')],['Week starts on',WEEKDAYS[x.week_start]],['Created',day(x.created_at,o.zone)],
        ...(admin?[['First administrator',admin.reference],['Invitation',admin.accepted_at?['Accepted ',day(admin.accepted_at,o.zone)]
          :admin.invite_expires_at?[Date.parse(admin.invite_expires_at)>Date.now()?'Open until ':'Expired ',day(admin.invite_expires_at,o.zone)]:'No open link']] as [string,Child][]:[])];
      d.body.replaceChildren(el('dl',{class:'request-facts'},...facts.flatMap(([label,value])=>[el('dt',{},label),el('dd',{},value)])),
        ...(actions.length?[el('div',{class:'form-footer'},...actions)]:[]),
        bills,...(support?[support]:[]),el('h3',{},'History'),detail.events.length?el('ul',{class:'history-list'},...detail.events.map(e=>el('li',{},el('strong',{},did(e.action)),
          el('span',{},e.reason||'Details hidden'),el('small',{},e.actor||'Platform operator',' · ',stamp(e.created_at,o.zone))))):emptyLine('Nothing was changed here.'));
    };
    const load=async()=>{
      try{const detail=await get<PlatformOrganisationDetail>(`${PATH}/${encodeURIComponent(row.id)}`);
        // Your own organisation needs no approval, and a paused one lets nobody in.
        const support=detail.organisation.own||detail.organisation.paused_at?null:await platformSupport(detail.organisation,o.zone,o.moved);
        if(alive(d.body))draw(detail,support);}
      catch(e){if(!sessionChanged(e)&&alive(d.body))d.body.replaceChildren(unavailableNote('this organisation',e,{what:'the organisation',retry:()=>void load()}));}};
    d.body.replaceChildren(skeleton('line','Loading the organisation…'));void load();void loadBills();}});
}

export async function platformOrganisationsPage(target:HTMLElement,o:PlatformHooks){
  const list=await allOrganisations();
  const open=(row:PlatformOrganisation,position?:PanelPosition)=>organisationPanel(row,o,position);
  const columns:Column<PlatformOrganisation>[]=[
    {key:'name',label:'Organisation',text:r=>r.name,cell:r=>el('span',{},button(r.name,()=>open(r),'link-button'),r.own?el('span',{class:'muted'},' · yours'):'')},
    {key:'status',label:'Status',text:stateWord,facet:stateWord,cell:stateBadge},
    {key:'data_region',label:DATA_REGION_LABEL,text:dataRegionText,cell:r=>dataRegionValue(r,'console')},
    {key:'departments',label:'Departments',num:true,sort:r=>r.departments,cell:r=>r.departments},
    {key:'sign_ins',label:'People who can sign in',num:true,sort:r=>r.sign_ins,cell:r=>r.sign_ins},
    {key:'last',label:'Last sign-in',sort:r=>r.last_sign_in_at||'',cell:r=>day(r.last_sign_in_at,o.zone)},
    {key:'created',label:'Created',sort:r=>r.created_at,cell:r=>day(r.created_at,o.zone)},
  ];
  target.append(dataTable<PlatformOrganisation>({id:'platform-organisations',noun:['organisation','organisations'],rows:list.organisations,rowId:r=>r.id,
    columns,panel:true,onOpen:open,actions:[formButton('New organisation',()=>newOrganisation(o,open),'primary')]}).root,
    ...(list.total>list.organisations.length?[note(`Showing the first ${list.organisations.length} of ${list.total}.`,'info')]:[]));
}
