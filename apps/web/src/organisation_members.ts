/** Organisation details › Departments and Members: every department with who administers it, and everyone who can sign in to
 *  the organisation with the roles they hold in each. A role is given and removed here by the commands of Access & approvals
 *  (role.grant, role.revoke), for whichever department is named; Undo is theirs too. */
import {INSTALLATION_ADMIN_ROLE,ROLE_NAMES,type OrganisationMember,type OrganisationMemberRole,type OrganisationMembers,type OrganisationOverview} from './generated.js';
import {CAPABILITY,alive,area,departmentToday,el,field,formDialog,formatDate,notify,roleForCapability,roleLabel,select} from './dom.js';
import {command,get,type Undone} from './api.js';
import {dateRange,dateValue,lastDayIncluded,lastIncludedDate} from './date_picker.js';
import {grantOverlap} from './planner_logic.js';
import {grantRefusal} from './role_grants.js';
import {dataTable} from './table_view.js';
import {DATA_REGION_LABEL,dataRegionValue} from './data_region.js';
import type {Me} from './types.js';

/** What an organisation-wide admin is in another department (organisation_settings.acting_in): never its Developer. */
const ELSEWHERE:readonly string[]=[roleForCapability(CAPABILITY.ADMIN),INSTALLATION_ADMIN_ROLE];

export async function readOrganisation():Promise<[OrganisationOverview,OrganisationMembers]>{
  return Promise.all([get<OrganisationOverview>('/api/organisation',{fresh:true}),get<OrganisationMembers>('/api/organisation/members',{fresh:true})]);
}

export function organisationPanels(me:Me,first:[OrganisationOverview,OrganisationMembers]):{root:HTMLElement;undone:(done:Undone)=>Promise<boolean>}{
  const today=departmentToday(),root=el('div',{class:'set-groups'}),here=String(me.department.id),rolesAt=(department:string)=>department===here?me.roles:ELSEWHERE;
  // Only these lists are read and drawn again after a change: unsaved settings above them stay.
  const refresh=async()=>{const next=await readOrganisation();if(alive(root))draw(next);};
  const section=(id:string,title:string,list:HTMLElement)=>el('section',{class:'set-group','aria-labelledby':id},el('h3',{id},title),list);
  function draw([overview,{members}]:[OrganisationOverview,OrganisationMembers]){
    const names=new Map(overview.departments.map(d=>[d.id,d.name])),nameOf=(r:OrganisationMemberRole)=>names.get(r.department_id)||'';
    const give=(who:OrganisationMember)=>formDialog('Give a role to '+who.name,'A department keeps access to this person’s record, even after the role is removed.',form=>{
      const place=select('Department',overview.departments.map(d=>({value:d.id,label:d.name})),here);
      const choices=()=>ROLE_NAMES.map(r=>{const why=grantRefusal(r,rolesAt(place.input.value));return {value:r,label:roleLabel(r),...(why?{disabled:true,hint:why}:{})};});
      const slot=el('div',{class:'span-2'});let role=select('Role',choices());slot.append(role.wrap);
      place.input.addEventListener('change',()=>{role=select('Role',choices());slot.replaceChildren(role.wrap);});
      const start=field('From','date',today,{required:true}),end=field('Until (included, optional)','date'),reason=area('Reason');
      reason.input.required=true;lastDayIncluded(end.input);place.wrap.classList.add('span-2');form.append(place.wrap,slot,dateRange('Dates',start,end),reason.wrap);
      return async()=>{const department=place.input.value,chosen=role.input.value,from=dateValue(start.input),until=dateValue(end.input)||null;
        if(grantOverlap(who.roles.filter(r=>r.department_id===department&&r.role===chosen),from,until))
          throw new Error(`${who.name} already has the ${roleLabel(chosen)} role in ${names.get(department)} for some of these dates.`);
        await command('role.grant',{identity_id:who.id,department_id:department,role:chosen,starts_on:from,ends_on:until,reason:reason.input.value});
        notify(`${roleLabel(chosen)} role in ${names.get(department)} given to ${who.name}.`);await refresh();};
    },'Give role');
    const remove=(who:OrganisationMember,r:OrganisationMemberRole)=>({label:`Remove ${roleLabel(r.role)} role in ${nameOf(r)}`,icon:'close' as const,danger:true,armed:who.id===me.identity_id,
      run:async()=>{await command('role.revoke',{reason:'Role removed in Organisation details'},r.id,r.revision);
        notify(`${roleLabel(r.role)} role in ${nameOf(r)} removed from ${who.name}. It ends on their next request.`);await refresh();}});
    const chip=(r:OrganisationMemberRole)=>el('span',{class:'role-chip duty-slate','data-tip':`From ${formatDate(r.starts_on)}${r.ends_on?' until '+formatDate(lastIncludedDate(r.ends_on))+' (included)':' · no end date'}`},
      roleLabel(r.role),el('small',{},' · '+nameOf(r)),r.starts_on>today?el('small',{},' · Scheduled from '+formatDate(r.starts_on)):null);
    root.replaceChildren(
      section('org-data-region',DATA_REGION_LABEL,dataRegionValue(overview,'settings')),
      section('org-departments','Departments',dataTable<OrganisationOverview['departments'][number]>({id:'organisation-departments',noun:['department','departments'],rows:overview.departments,rowId:r=>r.id,
        searchLabel:'Search departments',searchPlaceholder:'Department or admin',empty:['No departments yet',''],columns:[
          {key:'name',label:'Department',text:r=>r.name,sort:r=>r.name,cell:r=>el('span',{},el('strong',{},r.name),r.id===here?el('small',{class:'muted'},' · You are here'):null)},
          {key:'people',label:'People',sort:r=>r.people,cell:r=>String(r.people)},
          {key:'admins',label:'Admins',text:r=>r.admins.join(' '),cell:r=>r.admins.length?r.admins.join(', '):el('span',{class:'ct-warn'},'No active admin')}]}).root),
      section('org-members','Members',dataTable<OrganisationMember>({id:'organisation-members',noun:['member','members'],rows:members,rowId:r=>r.id,
        searchLabel:'Search members',searchPlaceholder:'Name, role or department',empty:['No members yet',''],columns:[
          {key:'name',label:'Person',text:r=>r.name,sort:r=>r.name,cell:r=>el('strong',{},r.name)},
          {key:'roles',label:'Roles',text:r=>r.roles.map(b=>roleLabel(b.role)+' '+nameOf(b)).join(' '),facet:r=>r.roles.length?[...new Set(r.roles.map(b=>roleLabel(b.role)))]:['No current role'],sort:r=>r.roles.length,
            cell:r=>r.roles.length?el('div',{class:'tag-row'},...r.roles.map(chip)):el('span',{class:'muted'},'No current role')},
          {key:'department',label:'Department',facet:r=>[...new Set(r.roles.map(nameOf))],text:()=>'',cell:r=>[...new Set(r.roles.map(nameOf))].join(', ')},
          {key:'status',label:'Sign-in',text:r=>r.disabled?'Disabled':'Enabled',facet:r=>r.disabled?'Disabled':'Enabled',cell:r=>el('span',{class:'status-dot '+(r.disabled?'off':'on')},r.disabled?'Disabled':'Enabled')}],
        rowActions:r=>[...(r.disabled||r.id===me.identity_id?[]:[{label:'Give a role',icon:'plus' as const,form:true,run:()=>give(r)}]),
          ...r.roles.filter(b=>!grantRefusal(b.role,rolesAt(b.department_id))).map(b=>remove(r,b))]}).root));
  }
  draw(first);
  return {root,undone:async done=>{if(!done.every(d=>d.kind.startsWith('role.')))return false;await refresh();return true;}};
}
