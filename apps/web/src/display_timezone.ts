/** The viewer's preference is separate from the timezone used to schedule duties. */
import {ApiError,command,get,onSessionChange,request,requireSession,sessionChanged,sessionKey} from './api.js';
import {badge,button,byLabel,confirmAction,departmentToday,el,formatDate,formatTime,grants,notify,phoneQuery,
  readFailed,ruleFacts,select,showDialog,timeZoneChoices,type Child} from './dom.js';
import {activeOn} from './dated_facts.js';
import type {DisplayTimezoneChange,DisplayTimezoneInput,EffectiveDisplayTimezone as Setting} from './generated.js';
import type {Me,Row} from './types.js';
import {checkSetting,readableScopes,scopeNames,timezoneActions,timezoneInput,type Scope} from './timezone_setting.js';

const names={...scopeNames,system:'System'};
const states={override:'Override',inherit:'Inherit',locked:'Locked'};

function provenance(row:Setting,viewerZone:string,editable:boolean,schedulingZone:string){
  const {floor,overridden_at:at}=row;
  const facts:[string,Child][]=[
    ['At this level',row.requested_state===null?'Not set':states[row.requested_state]],
    [row.inherited_from?'Inherited from':'Source',names[row.scope_type]],
  ];
  if(row.legacy_fallback)facts.push(['Fallback','Legacy organisation timezone']);
  if(row.locked_by)facts.push(['Locked by',row.locked_by===row.source?names[row.scope_type]:row.locked_by]);
  if(floor)facts.push(['Compliance floor',floor.active?'Active':'Inactive'],['From',floor.starts_on],
    ['Until',floor.ends_on?floor.ends_on+' (exclusive)':'No end date']);
  const details:[string,Child][]=[['Requested scope',row.requested_scope_type+':'+row.requested_scope_id],
    ['Revision',row.revision],['Source',row.source]];
  if(row.state)details.push(['Source state',states[row.state]]);
  if(row.inherited_from)details.push(['Inherited from',row.inherited_from]);
  if(at)details.push(['Overridden at',el('time',{datetime:at},formatDate(at,viewerZone)+' '+formatTime(at,viewerZone)+' '+viewerZone)]);
  if(row.locked_by)details.push(['Lock source',row.locked_by]);
  if(floor)details.push(['Floor ID',floor.id]);
  return el('div',{},el('div',{class:'actions'},el('strong',{},row.value),
    !editable&&badge(row.locked_by||row.state==='locked'?'Locked':'Read only')),
    ruleFacts(facts),el('p',{class:'muted'},'Scheduling times stay in '+schedulingZone+'.'),
    el('details',{},el('summary',{},'Source details'),ruleFacts(details)));
}

export function displayTimezone(me:Me,preferred:Scope='user'){
  const scopes=readableScopes(me);
  if(phoneQuery.matches||!scopes?.length)return;
  const session=sessionKey(),dept=me.department.id;
  const ids={user:me.identity_id,organisation:me.organisation.id,department:dept};
  const level=select('Applies to',scopes.map(value=>({value,label:scopeNames[value]})),
    scopes.includes(preferred)?preferred:scopes[0]);
  const location=el('div',{}),output=el('div',{'aria-live':'polite'});
  showDialog('Display timezone','',(body,close,_,onClose)=>{
    body.append(el('div',{'data-lookup':''},level.wrap,location),output);
    let sequence=0,site:HTMLSelectElement|undefined,viewerZone=me.display_timezone;
    const here=()=>body.isConnected&&session===sessionKey();
    const load=async()=>{
      const ticket=++sequence,scope=level.input.value as Scope;
      const current=()=>here()&&ticket===sequence;
      output.replaceChildren('Loading timezone…');
      if(!scopes.includes(scope)){output.replaceChildren();return;}
      try{
        if(scope==='location'&&!site){
          const {locations}=await get<{locations:Row[]}>('/api/catalogues?include=locations&active_only=true',{fresh:true});
          if(!current())return;
          const day=departmentToday();
          const options=locations.filter(r=>activeOn(r,day)).map(r=>({value:r.id,label:r.name||r.id})).sort(byLabel);
          if(!options.length){output.replaceChildren('No active locations.');return;}
          const field=select('Location',options,'',true,undefined,false);
          site=field.input;
          site.addEventListener('change',load);
          location.replaceChildren(field.wrap);
        }
        const id=scope==='location'?site?.value:ids[scope];
        if(!id){output.replaceChildren();return;}
        const query=new URLSearchParams({scope_type:scope,scope_id:id});
        const result=await request<Setting>('/api/settings/timezone?'+query);
        if(!current())return;
        const row=checkSetting(result,scope,id);
        const edit=(state:DisplayTimezoneInput['state'])=>{
          const zone=state==='override'?select('Timezone',timeZoneChoices(row.value),row.value):null;
          const label=state==='override'?'Override':'Inherit';
          const subject=scope==='location'?site!.selectedOptions[0].text:scopeNames[scope];
          confirmAction(label+' display timezone',subject,async reason=>{
            requireSession(session);
            if(!current())throw new Error('The setting changed. Reopen it to try again.');
            const payload=timezoneInput(row,state,reason,zone?.input.value);
            try{
              await command<DisplayTimezoneChange>('settings.override',payload,dept,row.revision);
              requireSession(session);
              notify('Display timezone saved.');
            }catch(error){
              if(current()&&error instanceof ApiError&&[403,404,409].includes(error.status))void load();
              throw error;
            }
          },label,zone?.wrap);
        };
        const actions=grants(me.roles,'settings.override')?timezoneActions(row):[];
        if(scope==='user')viewerZone=row.value;
        output.replaceChildren(provenance(row,viewerZone||'UTC',actions.length>0,me.organisation.timezone),el('div',{class:'actions'},
          actions.includes('override')&&button('Override',()=>edit('override'),'primary'),
          actions.includes('inherit')&&button('Inherit',()=>edit('inherit'),'secondary')));
      }catch(error){
        if(current()&&!sessionChanged(error))output.replaceChildren(readFailed('display timezone',error,load));
      }
    };
    level.input.addEventListener('change',()=>{site=undefined;location.replaceChildren();void load();});
    // Includes receipt Undo. A parent change can affect whichever level is open now.
    const saved=(event:Event)=>{
      const {kind,target_id}=(event as CustomEvent).detail;
      if(here()&&kind==='settings.override'&&target_id===dept){
        // A parent may have changed the viewer's clock too. Label instants in UTC until it is read.
        viewerZone=undefined;
        void load();
      }
    };
    const forget=onSessionChange(close);
    window.addEventListener('rota-saved',saved);
    onClose(()=>{forget();window.removeEventListener('rota-saved',saved);});
    void load();
  });
}
