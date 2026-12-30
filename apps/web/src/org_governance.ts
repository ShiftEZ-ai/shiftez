/** Organisation-admin governance authoring. The API remains the source of truth for lifecycle and validation. */
import {RULE_KINDS,RULE_NUMBER_FIELD} from './generated.js';
import {badge,byLabel,button,departmentToday,el,emptyLine,formDialog,notify,readFailed,showDialog,statusBadge} from './dom.js';
import {get,request,sessionChanged} from './api.js';
import {skeleton,working} from './loading.js';

type Floor={id:string;name:string;kind:string;definition:Record<string,any>;status:'proposed'|'active'|'retired';starts_on:string;ends_on?:string|null;proposed_by?:string;approved_by?:string;revision:number};
type Blueprint={id:string;name:string;description:string;rule_kind:string;definition_json:Record<string,any>;status:'draft'|'published'|'archived';revision:number;published_revision:number|null;content_hash:string;published_content_hash?:string|null};
const FLOOR_KINDS=['min_rest','max_hours','max_duties','max_consecutive_days','max_consecutive_weekends','restriction'];
const labelFor=(kind:string)=>RULE_KINDS.find(row=>row[0]===kind)?.[1]||kind;
const fieldFor=(kind:string)=>(RULE_NUMBER_FIELD as Record<string,readonly [string,string]>)[kind]?.[0]||'';
const summary=(kind:string,definition:Record<string,any>)=>{
  const rule=(definition.rule||definition) as Record<string,any>, field=fieldFor(kind), value=rule[field];
  if(value===undefined||value===null||value==='')return labelFor(kind);
  const unit=field==='hours'?' h':field.includes('days')||field==='maximum'?'':field==='minutes'?' min':'';
  return `${labelFor(kind)} · ${value}${unit}`;
};
const field=(label:string,name:string,type='text',value='',required=false)=>{
  const input=el('input',{name,type,value,required,class:'gov-input'});
  return el('label',{class:'gov-field'},el('span',{},label),input);
};
const selectField=(label:string,name:string,choices:readonly [string,string][],value='')=>{
  const select=el('select',{name,class:'gov-input'},...choices.map(([v,t])=>el('option',{value:v,selected:v===value},t)));
  return el('label',{class:'gov-field'},el('span',{},label),select);
};
const values=(form:HTMLFormElement)=>Object.fromEntries([...new FormData(form)].map(([k,v])=>[k,String(v)]));
const ruleDefinition=(kind:string,v:Record<string,string>)=>({schema_version:1,scope:{},severity:'mandatory',strength:'medium',balance_between_people:true,exception_allowed:false,rule:{kind,...(fieldFor(kind)?{[fieldFor(kind)]:Number(v.amount)}:{})}});
const tabs=(labels:string[],active:string,onChange:(value:string)=>void)=>el('div',{class:'gov-tabs',role:'tablist'},...labels.map(label=>button(label,()=>onChange(label),'ghost',{role:'tab','aria-selected':label===active})));
const kpis=(rows:{status:string}[],words:ReadonlyArray<readonly [string,string,string]>)=>el('div',{class:'gov-kpis'},...words.map(([label,status,tone])=>badge(`${rows.filter(r=>r.status===status).length} ${label}`,tone as any)));

function floorEditor(identity:string,refresh:()=>Promise<void>){
  formDialog('Propose compliance floor','Mandatory across every department. A second org admin activates it.',form=>{
    const kind=selectField('Rule kind','kind',FLOOR_KINDS.map(k=>[k,labelFor(k)] as [string,string]),FLOOR_KINDS[0]);
    const amount=field('Value','amount','number','',true);
    const details=el('div',{class:'gov-form-grid'},field('Name','name','text','',true),kind,amount,field('Effective from','starts_on','date',departmentToday(),true),field('Effective until (optional)','ends_on','date'),field('Rationale (optional)','reason','text'));
    form.append(details);const update=()=>{const k=(kind.querySelector('select') as HTMLSelectElement).value;(amount.querySelector('span')||amount.firstElementChild)!.textContent=(RULE_NUMBER_FIELD as Record<string,readonly [string,string]>)[k]?.[1]||'Value';amount.querySelector('input')!.required=k!=='restriction';};kind.addEventListener('change',update);update();
    return async()=>{const wait=working('Proposing compliance floor…');form.append(wait);try{const v=values(form);await request('/api/organisation/compliance-floors',{method:'POST',body:JSON.stringify({name:v.name,kind:v.kind,definition:ruleDefinition(v.kind,v),starts_on:v.starts_on,ends_on:v.ends_on||null,reason:v.reason||''})});notify('Compliance floor proposed','success');await refresh();}finally{wait.remove();}};
  },'Propose');
}

function blueprintEditor(row:Blueprint|undefined,refresh:()=>Promise<void>){
  formDialog(row?'Revise policy blueprint':'New policy blueprint','Published revisions notify departments. Existing rotas stay unchanged.',form=>{
    const selected=row?.rule_kind||'min_rest',kind=selectField('Rule kind','rule_kind',RULE_KINDS.map(r=>[r[0],r[1]] as [string,string]),selected);
    const number=field('Primary value','amount','number',String(row?.definition_json?.rule?.[fieldFor(selected)]??''));
    const advanced=el('details',{class:'gov-advanced'},el('summary',{},'Advanced definition (JSON)'),el('textarea',{name:'advanced',class:'gov-json',rows:5},row?JSON.stringify(row.definition_json,null,2):''));
    form.append(el('div',{class:'gov-form-grid'},field('Name','name','text',row?.name||'',true),field('Description','description','text',row?.description||''),kind,number,advanced));
    kind.addEventListener('change',()=>{const k=(kind.querySelector('select') as HTMLSelectElement).value;number.querySelector('input')!.value=String(row?.definition_json?.rule?.[fieldFor(k)]??'');});
    return async()=>{const wait=working(row?'Saving blueprint revision…':'Creating blueprint draft…');form.append(wait);try{const v=values(form),raw=v.advanced?.trim();let definition:Record<string,any>;try{definition=raw?JSON.parse(raw):ruleDefinition(v.rule_kind,v);}catch{throw new Error('Advanced definition must be valid JSON');}
      const payload={name:v.name,description:v.description||'',rule_kind:v.rule_kind,definition_json:definition,reason:'',...(row?{expected_revision:row.revision}:{})};
      await request(row?`/api/organisation/policy-blueprints/${encodeURIComponent(row.id)}`:'/api/organisation/policy-blueprints',{method:row?'PUT':'POST',body:JSON.stringify(payload)});notify(row?'Blueprint revision saved':'Blueprint draft created','success');await refresh();}finally{wait.remove();}};
  },'Save');
}

function floorsPanel(identity:string){
  const root=el('section',{class:'gov-panel','aria-labelledby':'gov-floors-title'}),list=el('div',{class:'gov-list'});let rows:Floor[]=[],active='Active';
  const draw=()=>{root.querySelector('.gov-kpis')?.replaceWith(kpis(rows,[['Active','active','ok'],['Awaiting 2nd approval','proposed','warn'],['Retired','retired','neutral']] as const));list.replaceChildren();const shown=rows.filter(r=>active==='All'||r.status===active.toLowerCase()||active==='Proposed'&&r.status==='proposed').sort((a,b)=>byLabel({label:a.name},{label:b.name}));if(!shown.length){list.append(emptyLine('No compliance floors in this view.'));return;}for(const row of shown){const actions:HTMLElement[]=[];if(row.status==='proposed')actions.push(row.proposed_by===identity?badge('Awaiting another org admin','warn'):button('Approve & activate',async()=>{await request(`/api/organisation/compliance-floors/${row.id}/activate`,{method:'POST'});notify('Compliance floor active','success');await load();},'primary'));if(row.status==='active')actions.push(button('Retire',async()=>{await request(`/api/organisation/compliance-floors/${row.id}/retire`,{method:'POST'});notify('Compliance floor retired','success');await load();},'secondary'));if(row.status==='retired')actions.push(button('Restore',async()=>{await request(`/api/organisation/compliance-floors/${row.id}/restore`,{method:'POST'});notify('Compliance floor restored','success');await load();},'secondary'));list.append(el('article',{class:'gov-row'},el('div',{class:'gov-row-main'},el('div',{class:'gov-row-title'},el('strong',{},row.name),badge('Mandatory floor','neutral'),row.status==='proposed'?badge('Needs 2nd approval','warn'):statusBadge(row.status)),el('div',{class:'gov-summary'},summary(row.kind,row.definition)),el('div',{class:'gov-meta'},`Effective ${row.starts_on}${row.ends_on?` · until ${row.ends_on}`:''}`)),el('div',{class:'gov-actions'},...actions)));}};
  const load=async()=>{list.replaceChildren(skeleton('lines','Loading compliance floors…'));try{const reply=await get<{floors:Floor[]}>('/api/organisation/compliance-floors',{fresh:true});rows=reply.floors;draw();}catch(e){if(!sessionChanged(e))list.replaceChildren(readFailed('compliance floors',e,()=>void load()));}};
  root.append(el('div',{class:'gov-head'},el('div',{},el('h2',{id:'gov-floors-title'},'Compliance floors'),button('?',()=>{},'ghost',{'aria-label':'About compliance floors','data-tip':'Mandatory across all departments; requires independent second-admin approval and cannot be relaxed locally.'})),button('+ Propose floor',()=>floorEditor(identity,load),'primary')),kpis([], [['Active','active','ok'],['Awaiting 2nd approval','proposed','warn'],['Retired','retired','neutral']] as const),tabs(['Active','Proposed','Retired','All'],active,v=>{active=v;draw();}),list);void load();return root;
}

function blueprintsPanel(){
  const root=el('section',{class:'gov-panel','aria-labelledby':'gov-blueprints-title'}),list=el('div',{class:'gov-list'});let rows:Blueprint[]=[],active='Published';
  const load=async()=>{list.replaceChildren(skeleton('lines','Loading policy blueprints…'));try{const reply=await get<{blueprints:Blueprint[]}>('/api/organisation/policy-blueprints',{fresh:true});rows=reply.blueprints;draw();}catch(e){if(!sessionChanged(e))list.replaceChildren(readFailed('policy blueprints',e,()=>void load()));}};
  const draw=()=>{root.querySelector('.gov-kpis')?.replaceWith(kpis(rows,[['Published','published','ok'],['Draft','draft','draft'],['Archived','archived','neutral']] as const));list.replaceChildren();const shown=rows.filter(r=>active==='All'||r.status===active.toLowerCase()).sort((a,b)=>byLabel({label:a.name},{label:b.name}));if(!shown.length){list.append(emptyLine('No policy blueprints in this view.'));return;}for(const row of shown){const actions:HTMLElement[]=[];if(row.status==='draft')actions.push(button('Edit',()=>blueprintEditor(row,load),'secondary'),button('Publish',async()=>{await request(`/api/organisation/policy-blueprints/${row.id}/publish`,{method:'POST'});notify('Blueprint published','success');await load();},'primary'));if(row.status!=='archived')actions.push(button('Archive',async()=>{await request(`/api/organisation/policy-blueprints/${row.id}/archive`,{method:'POST'});notify('Blueprint archived','success');await load();},'secondary'));if(row.status==='published')actions.unshift(button('New revision',()=>blueprintEditor(row,load),'secondary'));const rev=row.published_revision||row.revision,hash=(row.published_content_hash||row.content_hash||'').slice(0,8);list.append(el('article',{class:'gov-row'},el('div',{class:'gov-row-main'},el('div',{class:'gov-row-title'},el('strong',{},row.name),badge(labelFor(row.rule_kind),'neutral'),statusBadge(row.status),badge(`v${rev} · #${hash}`,'neutral','gov-hash',{'data-tip':row.content_hash})),row.description?el('div',{class:'gov-summary'},row.description):el('div',{class:'gov-summary'},summary(row.rule_kind,row.definition_json))),el('div',{class:'gov-actions'},...actions)));}};
  root.append(el('div',{class:'gov-head'},el('div',{},el('h2',{id:'gov-blueprints-title'},'Policy blueprints'),button('?',()=>{},'ghost',{'aria-label':'About policy blueprints','data-tip':'Copy-on-adopt templates for departments; publishing updates notifies departments without mutating existing rotas or baselines.'})),button('+ New blueprint',()=>blueprintEditor(undefined,load),'primary')),kpis([], [['Published','published','ok'],['Draft','draft','draft'],['Archived','archived','neutral']] as const),tabs(['Published','Draft','Archived','All'],active,v=>{active=v;draw();}),list);void load();return root;
}

export function organisationGovernance(identity:string,refresh:()=>void){
  const root=el('div',{class:'org-governance'},floorsPanel(identity),blueprintsPanel());return root;
}
