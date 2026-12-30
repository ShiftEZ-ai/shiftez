/** Desktop-first organisation governance. Reads the organisation hierarchy, mandatory floors, and policy blueprints from
 * their server contracts. The effective view labels the source of every value so inheritance is inspectable rather than
 * inferred from a duplicated client-side policy engine. */
import {area,badge,button,desktopNotice,el,emptyLine,field,formDialog,notify,phoneQuery,readFailed,reportError,select,statusBadge} from './dom.js';
import {get,request,sessionChanged} from './api.js';
import type {OrganisationMembers,OrganisationOverview} from './generated.js';
import type {Me} from './types.js';

export interface OrganisationFloorRow {
  id:string; name:string; kind:string; status:'proposed'|'active'|'retired'; starts_on:string; ends_on:string|null;
  revision:number; definition?:Record<string,unknown>;
}
export interface OrganisationBlueprintRow {
  id:string; name:string; description:string; rule_kind:string; status:'draft'|'published'|'archived'; revision:number;
  published_revision:number|null; content_hash:string; published_content_hash:string|null;
}
export interface EffectiveHierarchyRow {
  id:string; label:string; level:'organisation'|'department'|'person'; source:string; detail:string;
}

/** Pure projection used by the viewer and unit tests. It deliberately reports source rows, never reimplements policy rules. */
export function effectiveHierarchy(overview:OrganisationOverview,members:OrganisationMembers,
  floors:readonly OrganisationFloorRow[],blueprints:readonly OrganisationBlueprintRow[]):EffectiveHierarchyRow[]{
  const activeFloors=floors.filter(f=>f.status==='active').length;
  const published=blueprints.filter(b=>b.status==='published').length;
  const rows:EffectiveHierarchyRow[]=[{
    id:'organisation',label:'Organisation',level:'organisation',source:'Organisation',
    detail:`${activeFloors} active compliance floor${activeFloors===1?'':'s'} · ${published} published blueprint${published===1?'':'s'}`,
  }];
  const departmentIds=new Set(overview.departments.map(d=>d.id));
  for(const department of overview.departments){
    rows.push({id:`department:${department.id}`,label:department.name,level:'department',source:'Organisation',
      detail:`Inherits ${activeFloors} active compliance floor${activeFloors===1?'':'s'} · ${department.people} people`});
  }
  for(const member of members.members){
    const roles=member.roles.filter(role=>departmentIds.has(role.department_id));
    if(!roles.length)continue;
    const departments=[...new Set(roles.map(role=>overview.departments.find(d=>d.id===role.department_id)?.name).filter(Boolean))];
    rows.push({id:`person:${member.id}`,label:member.name,level:'person',source:'Department → Organisation',
      detail:`${departments.join(', ')} · ${roles.length} role${roles.length===1?'':'s'}`});
  }
  return rows;
}

const FLOOR_KINDS=[
  ['min_rest','Minimum rest'],['max_hours','Maximum hours'],['max_duties','Maximum duties'],
  ['max_consecutive_days','Maximum consecutive days'],['max_consecutive_weekends','Maximum consecutive weekends'],
  ['restriction','Restriction'],
] as const;
const FLOOR_DEFAULT=JSON.stringify({severity:'mandatory',scope:{everyone:true},rule:{kind:'max_consecutive_days'}},null,2);
const BLUEPRINT_DEFAULT=JSON.stringify({rule:{kind:'rest_between_duties'}},null,2);
const jsonValue=(value:string,label:string)=>{try{return JSON.parse(value) as Record<string,unknown>;}catch{throw new Error(`${label} must be valid JSON.`);}};
const post=(path:string)=>request<unknown>(path,{method:'POST',body:JSON.stringify({})});

function hierarchyView(overview:OrganisationOverview,members:OrganisationMembers,floors:readonly OrganisationFloorRow[],blueprints:readonly OrganisationBlueprintRow[]):HTMLElement{
  const rows=effectiveHierarchy(overview,members,floors,blueprints),list=el('div',{class:'set-card','data-governance-hierarchy':'true','role':'tree','aria-label':'Effective organisation hierarchy'});
  for(const row of rows){
    const indent=row.level==='organisation'?'':row.level==='department'?' · ':'   · ';
    list.append(el('div',{class:'setting-row','role':'treeitem','data-level':row.level},
      el('div',{class:'setting-label'},el('strong',{},indent+row.label),el('small',{class:'muted'},row.source)),
      el('div',{class:'setting-value'},row.detail)));
  }
  return list;
}

function floorDialog(onSaved:()=>Promise<void>){
  return formDialog('Propose a compliance floor','Every department inherits this mandatory rule after independent activation.',form=>{
    const name=field('Name','text','',{required:true,maxLength:160}),kind=select('Rule kind',FLOOR_KINDS.map(([value,label])=>({value,label}))),starts=field('Starts on','date','',{required:true}),ends=field('Ends on (optional)','date'),definition=area('Definition JSON',FLOOR_DEFAULT,8),reason=area('Reason','');
    form.append(name.wrap,kind.wrap,starts.wrap,ends.wrap,definition.wrap,reason.wrap);
    return async()=>{const definitionJson=jsonValue(definition.input.value,'Definition JSON');await request('/api/organisation/compliance-floors',{method:'POST',body:JSON.stringify({name:name.input.value,kind:kind.input.value,starts_on:starts.input.value,ends_on:ends.input.value||null,definition:definitionJson,reason:reason.input.value})});notify('Compliance floor proposed.');await onSaved();};
  },'Propose');
}

function blueprintDialog(existing:OrganisationBlueprintRow|undefined,onSaved:()=>Promise<void>){
  const title=existing?'Edit policy blueprint':'Create policy blueprint';
  return formDialog(title,'Use the canonical policy definition JSON. Saving a published blueprint creates a new draft revision.',form=>{
    const name=field('Name','text',existing?.name||'',{required:true,maxLength:160}),description=area('Description',existing?.description||'',3),kind=field('Rule kind','text',existing?.rule_kind||'',{required:true}),definition=area('Definition JSON',existing?JSON.stringify((existing as OrganisationBlueprintRow&{definition_json?:unknown}).definition_json||{},null,2):BLUEPRINT_DEFAULT,10),reason=area('Reason','');
    form.append(name.wrap,description.wrap,kind.wrap,definition.wrap,reason.wrap);
    return async()=>{const value={name:name.input.value,description:description.input.value,rule_kind:kind.input.value,definition_json:jsonValue(definition.input.value,'Definition JSON'),reason:reason.input.value};
      await request(existing?`/api/organisation/policy-blueprints/${encodeURIComponent(existing.id)}`:'/api/organisation/policy-blueprints',{method:existing?'PUT':'POST',body:JSON.stringify(existing?{...value,expected_revision:existing.revision}:value)});notify(existing?'Blueprint draft saved.':'Blueprint created.');await onSaved();};
  },existing?'Save draft':'Create');
}

function floorList(rows:OrganisationFloorRow[],canManage:boolean,refresh:()=>Promise<void>):HTMLElement{
  const root=el('div',{class:'bp-list','data-governance-floors':'true'});
  if(!rows.length){root.append(emptyLine('No compliance floors have been proposed.'));return root;}
  for(const floor of rows){
    const actions:HTMLElement[]=[];
    if(canManage&&floor.status==='proposed')actions.push(button('Activate',()=>void post(`/api/organisation/compliance-floors/${encodeURIComponent(floor.id)}/activate`).then(refresh).catch(reportError),'primary small'));
    if(canManage&&floor.status==='active')actions.push(button('Retire',()=>void post(`/api/organisation/compliance-floors/${encodeURIComponent(floor.id)}/retire`).then(refresh).catch(reportError),'secondary small'));
    if(canManage&&floor.status==='retired')actions.push(button('Restore',()=>void post(`/api/organisation/compliance-floors/${encodeURIComponent(floor.id)}/restore`).then(refresh).catch(reportError),'secondary small'));
    root.append(el('article',{class:'bp-row','data-floor-id':floor.id},el('div',{class:'bp-head'},el('div',{class:'bp-title'},el('strong',{},floor.name),badge(floor.kind,'neutral'),statusBadge(floor.status)),el('div',{class:'bp-actions'},...actions)),el('div',{class:'bp-desc muted'},`Effective ${floor.starts_on}${floor.ends_on?` until ${floor.ends_on}`:' · no end date'} · revision ${floor.revision}`)));
  }
  return root;
}

function blueprintList(rows:OrganisationBlueprintRow[],canManage:boolean,refresh:()=>Promise<void>):HTMLElement{
  const root=el('div',{class:'bp-list','data-governance-blueprints':'true'});
  if(!rows.length){root.append(emptyLine('No policy blueprints yet.'));return root;}
  for(const blueprint of rows){
    const actions:HTMLElement[]=[];
    if(canManage&&blueprint.status!=='archived')actions.push(button('Edit',()=>void blueprintDialog(blueprint,refresh),'secondary small'));
    if(canManage&&blueprint.status==='draft')actions.push(button('Publish',()=>void post(`/api/organisation/policy-blueprints/${encodeURIComponent(blueprint.id)}/publish`).then(refresh).catch(reportError),'primary small'));
    if(canManage&&blueprint.status!=='archived')actions.push(button('Archive',()=>void post(`/api/organisation/policy-blueprints/${encodeURIComponent(blueprint.id)}/archive`).then(refresh).catch(reportError),'secondary small'));
    if(blueprint.status==='archived')actions.push(el('span',{class:'muted','data-restore-blocked':'true'},'Restore requires an API endpoint'));
    root.append(el('article',{class:'bp-row','data-blueprint-id':blueprint.id},el('div',{class:'bp-head'},el('div',{class:'bp-title'},el('strong',{},blueprint.name),badge(`v${blueprint.revision}`,'neutral'),statusBadge(blueprint.status)),el('div',{class:'bp-actions'},...actions)),blueprint.description?el('div',{class:'bp-desc muted'},blueprint.description):null));
  }
  return root;
}

/** Draws the lazy governance area under Organisation settings. */
export function renderOrganisationGovernance(me:Me,overview:OrganisationOverview,members:OrganisationMembers):HTMLElement{
  const root=el('section',{class:'set-group','aria-labelledby':'organisation-governance-title'}),title=el('h3',{id:'organisation-governance-title'},'Hierarchy & governance'),body=el('div',{class:'set-groups'});
  root.append(title,body);
  if(phoneQuery.matches){body.append(desktopNotice('Organisation hierarchy and governance'));return root;}
  const canManage=me.can_edit_organisation_settings;
  const load=async()=>{
    body.replaceChildren(el('div',{class:'set-card'},'Loading hierarchy and governance…'));
    try{
      const [floorReply,blueprintReply]=await Promise.all([
        get<{floors:OrganisationFloorRow[]}>('/api/organisation/compliance-floors',{fresh:true}),
        get<{blueprints:OrganisationBlueprintRow[]}>('/api/organisation/policy-blueprints',{fresh:true}),
      ]);
      const floors=floorReply.floors||[],blueprints=blueprintReply.blueprints||[];
      const refresh=async()=>{await load();};
      body.replaceChildren(
        el('section',{class:'set-group','aria-labelledby':'organisation-effective-title'},el('h4',{id:'organisation-effective-title'},'Effective inheritance'),el('p',{class:'muted'},'Values are shown with their owning scope. Organisation floors are mandatory for every department and person.'),hierarchyView(overview,members,floors,blueprints)),
        el('section',{class:'set-group','aria-labelledby':'organisation-floors-title'},el('h4',{id:'organisation-floors-title'},'Compliance floors'),el('div',{class:'actions'},canManage?button('Propose floor',()=>void floorDialog(refresh),'primary small'):null),floorList(floors,canManage,refresh)),
        el('section',{class:'set-group','aria-labelledby':'organisation-blueprints-title'},el('h4',{id:'organisation-blueprints-title'},'Policy blueprints'),el('div',{class:'actions'},canManage?button('Create blueprint',()=>void blueprintDialog(undefined,refresh),'primary small'):null),blueprintList(blueprints,canManage,refresh)),
      );
    }catch(error){if(sessionChanged(error))return;body.replaceChildren(readFailed('organisation governance',error,()=>void load()));}
  };
  void load();
  return root;
}
