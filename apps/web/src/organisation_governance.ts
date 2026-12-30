/** Desktop-first organisation governance. Reads the organisation hierarchy, mandatory floors, and policy blueprints from
 * their server contracts. The effective view labels the source of every value so inheritance is inspectable rather than
 * inferred from a duplicated client-side policy engine. */
import {area,badge,button,confirmAction,desktopNotice,el,emptyLine,field,formDialog,notify,phoneQuery,readFailed,reportError,select,statusBadge} from './dom.js';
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
  status:InheritanceStatus; value?:string; scope?:string; lifecycle?:string;
}
export type InheritanceStatus='inherited'|'overridden'|'locked'|'unresolved';

const INHERITANCE_BADGES:Record<InheritanceStatus,{label:string;tone:'info'|'warn'|'err';tip:string}>= {
  inherited:{label:'Inherited',tone:'info',tip:'Uses the effective value from the broader scope.'},
  overridden:{label:'Overridden',tone:'warn',tip:'A value is set at this scope and replaces the broader default.'},
  locked:{label:'Locked by floor',tone:'err',tip:'An active compliance floor is mandatory and cannot be overridden.'},
  unresolved:{label:'Unresolved',tone:'warn',tip:'The server did not return enough dated and scoped evidence to determine the effective state.'},
};
const inheritanceBadge=(status:InheritanceStatus)=>{const item=INHERITANCE_BADGES[status];
  return badge(item.label,item.tone,'inheritance-badge',{tip:item.tip,'data-inheritance':status});};

/** Pure projection used by the viewer and unit tests. It deliberately reports source rows, never reimplements policy rules. */
export function effectiveHierarchy(overview:OrganisationOverview,members:OrganisationMembers,
  floors:readonly OrganisationFloorRow[],blueprints:readonly OrganisationBlueprintRow[],
  resolved:readonly EffectiveHierarchyRow[]|undefined=undefined):EffectiveHierarchyRow[]{
  if(resolved&&resolved.length&&resolved.every(row=>effectiveEvidence(row.scope,row.lifecycle)))return [...resolved];
  const rows:EffectiveHierarchyRow[]=[{
    id:'organisation',label:'Organisation',level:'organisation',source:'Organisation',
    detail:'Effective hierarchy is unresolved because the server returned no effective rows. Scope: organisation. Lifecycle: see the source rows below.',
    status:'unresolved',scope:'organisation',lifecycle:'unresolved',
  }];
  const departmentIds=new Set(overview.departments.map(d=>d.id));
  for(const department of overview.departments){
    rows.push({id:`department:${department.id}`,label:department.name,level:'department',source:'Organisation',
      detail:`${department.people} people · Effective state unresolved. Scope: department ${department.name}. Lifecycle: unresolved.`,
      status:'unresolved',scope:`department:${department.id}`,lifecycle:'unresolved'});
  }
  for(const member of members.members){
    const roles=member.roles.filter(role=>departmentIds.has(role.department_id));
    if(!roles.length)continue;
    const departments=[...new Set(roles.map(role=>overview.departments.find(d=>d.id===role.department_id)?.name).filter(Boolean))];
    rows.push({id:`person:${member.id}`,label:member.name,level:'person',source:'Scope not resolved',
      detail:`${departments.join(', ')} · ${roles.length} role${roles.length===1?'':'s'} · Effective state unresolved. Scope: person. Lifecycle: unresolved.`,
      status:'unresolved',scope:`person:${member.id}`,lifecycle:'unresolved'});
  }
  for(const floor of floors)rows.push({id:`floor:${floor.id}`,label:floor.name,level:'organisation',source:'Compliance floor configuration',
    detail:`${floor.kind.replaceAll('_',' ')} · Effective state unresolved. Scope: organisation. Lifecycle: ${floor.status}; starts ${floor.starts_on}${floor.ends_on?`; ends ${floor.ends_on}`:'; no end date'}.`,
    status:'unresolved',scope:'organisation',lifecycle:`${floor.status}; ${floor.starts_on}${floor.ends_on?`–${floor.ends_on}`:''}`});
  return rows;
}

export interface EffectiveValueRow {id:string;label:string;value:string;source:string;status:InheritanceStatus;detail?:string;scope?:string;lifecycle?:string}

type EffectiveReply={effective_hierarchy?:unknown;effective_values?:unknown;effective?:{hierarchy?:unknown;values?:unknown}};
type GovernanceReply={floors:OrganisationFloorRow[]}&EffectiveReply;
const INHERITANCE_STATES=new Set<InheritanceStatus>(['inherited','overridden','locked','unresolved']);
const text=(value:unknown)=>typeof value==='string'?value:value==null?undefined:JSON.stringify(value);
const validIsoDate=(value:string)=>{
  if(!/^\d{4}-\d{2}-\d{2}$/.test(value))return false;
  const parsed=new Date(`${value}T00:00:00Z`);
  return !Number.isNaN(parsed.getTime())&&parsed.toISOString().slice(0,10)===value;
};
const scopeEvidence=(value:unknown)=>{
  if(typeof value!=='string')return undefined;
  const scope=value.trim();
  return /^(organisation|department|person)(?::[^\s:]+)?$/.test(scope)?scope:undefined;
};
const lifecycleEvidence=(value:unknown)=>{
  if(typeof value!=='string')return undefined;
  const lifecycle=value.trim(),dates=[...lifecycle.matchAll(/\b\d{4}-\d{2}-\d{2}\b/g)].map(match=>match[0]);
  if(!dates.length||dates.some(date=>!validIsoDate(date))
    ||! /^(proposed|active|retired|draft|published|archived|inherited|overridden|locked)\b/i.test(lifecycle))return undefined;
  if(dates.length>1&&dates[1]<=dates[0])return undefined;
  return lifecycle;
};
const effectiveEvidence=(scope:unknown,lifecycle:unknown)=>{
  const scoped=scopeEvidence(scope),dated=lifecycleEvidence(lifecycle);
  return scoped&&dated?{scope:scoped,lifecycle:dated}:undefined;
};
const resolvedHierarchy=(value:unknown):EffectiveHierarchyRow[]|undefined=>{
  if(!Array.isArray(value)||!value.length)return undefined;
  const rows=value.map(row=>{
    if(!row||typeof row!=='object')return undefined;
    const item=row as Record<string,unknown>,status=item.status;
    const evidence=effectiveEvidence(item.scope,item.lifecycle);
    if(typeof item.id!=='string'||typeof item.label!=='string'||!['organisation','department','person'].includes(String(item.level))
      ||typeof item.source!=='string'||typeof item.detail!=='string'||!INHERITANCE_STATES.has(status as InheritanceStatus)
      ||!evidence)return undefined;
    return {id:item.id,label:item.label,level:item.level as EffectiveHierarchyRow['level'],source:item.source,detail:item.detail,
      status:status as InheritanceStatus,scope:evidence.scope,lifecycle:evidence.lifecycle};
  });
  return rows.every(Boolean)?rows as EffectiveHierarchyRow[]:undefined;
};
const resolvedValues=(value:unknown):EffectiveValueRow[]|undefined=>{
  if(!Array.isArray(value)||!value.length)return undefined;
  const rows=value.map(row=>{
    if(!row||typeof row!=='object')return undefined;
    const item=row as Record<string,unknown>,status=item.status;
    const evidence=effectiveEvidence(item.scope,item.lifecycle);
    if(typeof item.id!=='string'||typeof item.label!=='string'||item.value==null||typeof item.source!=='string'
      ||!INHERITANCE_STATES.has(status as InheritanceStatus)||!evidence)return undefined;
    return {id:item.id,label:item.label,value:String(item.value),source:item.source,status:status as InheritanceStatus,
      detail:text(item.detail),scope:evidence.scope,lifecycle:evidence.lifecycle};
  });
  return rows.every(Boolean)?rows as EffectiveValueRow[]:undefined;
};
const firstResolved=<T>(values:unknown[],parse:(value:unknown)=>T|undefined)=>{
  for(const value of values){const parsed=parse(value);if(parsed!==undefined)return parsed;}
  return undefined;
};
const effectiveRows=(...replies:EffectiveReply[])=>{
  const hierarchy=firstResolved(replies.flatMap(reply=>[reply.effective_hierarchy,reply.effective?.hierarchy]),resolvedHierarchy);
  const values=firstResolved(replies.flatMap(reply=>[reply.effective_values,reply.effective?.values]),resolvedValues);
  return {hierarchy,values};
};

/** Displays server-resolved organisation values. Missing rows remain explicitly unresolved. */
export function effectiveValues(_overview:OrganisationOverview,floors:readonly OrganisationFloorRow[],
  resolved:readonly EffectiveValueRow[]|undefined=undefined):EffectiveValueRow[]{
  if(resolved&&resolved.length&&resolved.every(row=>effectiveEvidence(row.scope,row.lifecycle)))return [...resolved];
  return [{id:'effective-values-unresolved',label:'Effective values',value:'Unknown',source:'Server resolution unavailable',status:'unresolved',
    detail:`No dated and scoped effective rows were returned. ${floors.length?'Source floor lifecycle details are shown below.':'No source floor rows were returned.'}`,scope:'organisation',lifecycle:'unresolved'}];
}

const FLOOR_KINDS=[
  ['min_rest','Minimum rest'],['max_hours','Maximum hours'],['max_duties','Maximum duties'],
  ['max_consecutive_days','Maximum consecutive days'],['max_consecutive_weekends','Maximum consecutive weekends'],
  ['restriction','Restriction'],
] as const;
const FLOOR_LIFECYCLE_PATHS={activate:'/activate',retire:'/retire',restore:'/restore'} as const;
const FLOOR_DEFINITION_DEFAULTS:Record<string,Record<string,unknown>>={
  min_rest:{kind:'min_rest',hours:11},
  max_hours:{kind:'max_hours',hours:48,window:'week'},
  max_duties:{kind:'max_duties',maximum:5,window:'week'},
  max_consecutive_days:{kind:'max_consecutive_days',maximum:6},
  max_consecutive_weekends:{kind:'max_consecutive_weekends',maximum:1},
  restriction:{kind:'restriction'},
};
export const floorDefinitionForKind=(kind:string):Record<string,unknown>=>({severity:'mandatory',scope:{everyone:true},rule:{...(FLOOR_DEFINITION_DEFAULTS[kind]||FLOOR_DEFINITION_DEFAULTS.max_consecutive_days),kind}});
const FLOOR_DEFAULT=JSON.stringify(floorDefinitionForKind('max_consecutive_days'),null,2);
const BLUEPRINT_DEFAULT=JSON.stringify({rule:{kind:'rest_between_duties'}},null,2);
const jsonValue=(value:string,label:string)=>{try{return JSON.parse(value) as Record<string,unknown>;}catch{throw new Error(`${label} must be valid JSON.`);}};
const post=(path:string,body:Record<string,unknown>={})=>request<unknown>(path,{method:'POST',body:JSON.stringify(body)});

function hierarchyView(overview:OrganisationOverview,members:OrganisationMembers,floors:readonly OrganisationFloorRow[],blueprints:readonly OrganisationBlueprintRow[],resolved?:readonly EffectiveHierarchyRow[]):HTMLElement{
  const rows=effectiveHierarchy(overview,members,floors,blueprints,resolved),list=el('div',{class:'set-card','data-governance-hierarchy':'true','role':'tree','aria-label':'Effective organisation hierarchy'});
  for(const row of rows){
    const indent=row.level==='organisation'?'':row.level==='department'?' · ':'   · ';
    list.append(el('div',{class:'setting-row','role':'treeitem','data-level':row.level},
      el('div',{class:'setting-label'},el('strong',{},indent+row.label),el('small',{class:'muted'},row.source),inheritanceBadge(row.status)),
      el('div',{class:'setting-value'},row.detail, row.scope?el('small',{class:'muted'},`Scope: ${row.scope}`):null, row.lifecycle?el('small',{class:'muted'},`Lifecycle: ${row.lifecycle}`):null)));
  }
  return list;
}

function effectiveValuesView(overview:OrganisationOverview,floors:readonly OrganisationFloorRow[],resolved?:readonly EffectiveValueRow[]):HTMLElement{
  const rows=effectiveValues(overview,floors,resolved),list=el('div',{class:'set-card','data-effective-values':'true','role':'list','aria-label':'Effective organisation values'});
  if(!rows.length){list.append(emptyLine('No organisation values are configured.'));return list;}
  for(const row of rows)list.append(el('div',{class:'setting-row','role':'listitem','data-inheritance':row.status},
    el('div',{class:'setting-label'},el('strong',{},row.label),el('small',{class:'muted'},row.source)),
    el('div',{class:'setting-value'},el('span',{},row.value),inheritanceBadge(row.status),row.detail?el('small',{class:'muted'},row.detail):null,
      row.scope?el('small',{class:'muted'},`Scope: ${row.scope}`):null,row.lifecycle?el('small',{class:'muted'},`Lifecycle: ${row.lifecycle}`):null)));
  return list;
}

function floorDialog(onSaved:()=>Promise<void>){
  return formDialog('Propose a compliance floor','Every department inherits this mandatory rule after independent activation.',form=>{
    const name=field('Name','text','',{required:true,maxLength:160}),kind=select('Rule kind',FLOOR_KINDS.map(([value,label])=>({value,label}))),starts=field('Starts on','date','',{required:true}),ends=field('Ends on (optional)','date'),definition=area('Definition JSON',FLOOR_DEFAULT,8),reason=area('Reason','');
    kind.input.addEventListener('change',()=>{definition.input.value=JSON.stringify(floorDefinitionForKind(kind.input.value),null,2);});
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
    const change=(operation:'activate'|'retire'|'restore',label:string,description:string,tone:'primary'|'secondary')=>button(label,()=>confirmAction(`${label} ${floor.name}?`,description,async reason=>{
      try{await post(`/api/organisation/compliance-floors/${encodeURIComponent(floor.id)}${FLOOR_LIFECYCLE_PATHS[operation]}`,{reason});notify(`Compliance floor ${operation}d.`);await refresh();}
      catch(error){if(!sessionChanged(error))reportError(error);}
    },label),tone+' small');
    if(canManage&&floor.status==='proposed')actions.push(change('activate','Activate','The mandatory floor will apply to every department after independent approval.','primary'));
    if(canManage&&floor.status==='active')actions.push(change('retire','Retire','Retiring stops this floor from applying to future effective checks. Existing audit history remains.','secondary'));
    if(canManage&&floor.status==='retired')actions.push(change('restore','Restore','The floor will become mandatory again after independent approval.','secondary'));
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
    if(canManage&&blueprint.status==='draft')actions.push(button('Publish',()=>confirmAction(`Publish ${blueprint.name}?`,'Departments can adopt a published blueprint as a proposed rule. Publishing does not activate department rules.',async reason=>{
      try{await post(`/api/organisation/policy-blueprints/${encodeURIComponent(blueprint.id)}/publish`,{reason});notify('Blueprint published.');await refresh();}
      catch(error){if(!sessionChanged(error))reportError(error);}
    },'Publish'),'primary small'));
    if(canManage&&blueprint.status!=='archived')actions.push(button('Archive',()=>confirmAction(`Archive ${blueprint.name}?`,'Archiving stops new adoption while preserving existing provenance and audit history.',async reason=>{
      try{await post(`/api/organisation/policy-blueprints/${encodeURIComponent(blueprint.id)}/archive`,{reason});notify('Blueprint archived.');await refresh();}
      catch(error){if(!sessionChanged(error))reportError(error);}
    },'Archive'),'secondary small'));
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
        get<GovernanceReply>('/api/organisation/compliance-floors',{fresh:true}),
        get<GovernanceReply&{blueprints:OrganisationBlueprintRow[]}>('/api/organisation/policy-blueprints',{fresh:true}),
      ]);
      const floors=floorReply.floors||[],blueprints=blueprintReply.blueprints||[];
      const resolved=effectiveRows(floorReply,blueprintReply);
      const refresh=async()=>{await load();};
      body.replaceChildren(
        el('section',{class:'set-group','aria-labelledby':'organisation-effective-title'},el('h4',{id:'organisation-effective-title'},'Effective inheritance'),el('p',{class:'muted'},resolved.hierarchy?'Server-resolved rows include the scope and lifecycle evidence available for this organisation.':'Effective inheritance is unresolved because no server-resolved rows were returned.'),hierarchyView(overview,members,floors,blueprints,resolved.hierarchy)),
        el('section',{class:'set-group','aria-labelledby':'organisation-values-title'},el('h4',{id:'organisation-values-title'},'Effective values'),effectiveValuesView(overview,floors,resolved.values)),
        el('section',{class:'set-group','aria-labelledby':'organisation-floors-title'},el('h4',{id:'organisation-floors-title'},'Compliance floors'),el('div',{class:'actions'},canManage?button('Propose floor',()=>void floorDialog(refresh),'primary small'):null),floorList(floors,canManage,refresh)),
        el('section',{class:'set-group','aria-labelledby':'organisation-blueprints-title'},el('h4',{id:'organisation-blueprints-title'},'Policy blueprints'),el('div',{class:'actions'},canManage?button('Create blueprint',()=>void blueprintDialog(undefined,refresh),'primary small'):null),blueprintList(blueprints,canManage,refresh)),
      );
    }catch(error){if(sessionChanged(error))return;body.replaceChildren(readFailed('organisation governance',error,()=>void load()));}
  };
  void load();
  return root;
}
