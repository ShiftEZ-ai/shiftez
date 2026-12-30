/** Read-only organisation compliance floors shown above department Rules. */
import {badge,byLabel,el,formatDate,helpButton,icon} from './dom.js';
import {get,sessionChanged} from './api.js';
import {lastIncludedDate} from './date_picker.js';
import {namer} from './rule_words.js';
import {ruleSentence} from './rule_view.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';

type OrganisationFloor=Row&{name?:string;status?:string;starts_on?:string;ends_on?:string|null;definition?:Row;kind?:string};
type FloorResponse={floors?:OrganisationFloor[];can_manage?:boolean};

const FLOOR_HELP='Mandatory across every department in this organisation. Local department rules and exceptions cannot relax these floors.';
const dateWords=(floor:OrganisationFloor)=>{
  const from=floor.starts_on?`from ${formatDate(floor.starts_on)}`:'';
  const until=floor.ends_on?`until ${formatDate(lastIncludedDate(floor.ends_on))}`:'';
  return [from,until].filter(Boolean).join(' · ')||'Effective now';
};

const summary=(ctx:Context,floor:OrganisationFloor)=>{
  const definition=(floor.definition||{}) as Row;
  const rule=(definition.rule||definition) as Row;
  try{return ruleSentence(rule,definition,namer(ctx).label,true);}
  catch{return String(floor.kind||rule.kind||'Compliance requirement').replaceAll('_',' ');}
};

const floorRow=(ctx:Context,floor:OrganisationFloor)=>el('li',{class:'org-floor-row'},
  el('div',{class:'org-floor-row-head'},el('strong',{},String(floor.name||'Organisation floor')),
    el('span',{class:'org-floor-row-badges'},badge('Org floor','ok','org-floor-badge',{icon:'lock'}),badge('Mandatory','neutral','org-floor-badge',{icon:'lock'}))),
  el('p',{class:'org-floor-summary'},summary(ctx,floor)),
  badge(dateWords(floor),'neutral','org-floor-date'));

export async function mountOrganisationFloors(ctx:Context,host:HTMLElement){
  try{
    const response=await get<FloorResponse>('/api/organisation/compliance-floors');
    if(!host.isConnected)return;
    const floors=(response.floors||[]).filter(floor=>floor.status==='active').map(floor=>({label:String(floor.name||floor.id),floor})).sort(byLabel).map(item=>item.floor);
    if(!floors.length)return;
    const group=el('details',{class:'org-floors-group'});
    (group as HTMLDetailsElement).open=true;
    const manage=response.can_manage===true?el('div',{class:'org-floors-manage'},el('button',{type:'button',class:'link-button'},'Manage in Organisation')):'';
    if(manage){(manage.firstElementChild as HTMLButtonElement).addEventListener('click',()=>ctx.navigate('configuration/organisation'));}
    const summaryHead=el('summary',{class:'org-floors-summary-head'},el('span',{class:'org-floors-lock','aria-hidden':'true'},icon('lock')),el('span',{class:'org-floors-title'},'Organisation compliance floors'),badge(`${floors.length} active`,'ok','org-floor-count'),helpButton('About organisation compliance floors',FLOOR_HELP));
    const list=el('ul',{class:'org-floors-list','aria-label':'Organisation compliance floors'},...floors.map(floor=>floorRow(ctx,floor)));
    group.append(summaryHead,el('div',{class:'org-floors-content'},manage,list));
    host.replaceChildren(group);
  }catch(error){
    if(sessionChanged(error))return;
    // This endpoint is intentionally quiet for roles without access or a transient failed read. Department rules remain
    // fully usable and do not show an empty or error panel for a feature that may be unavailable to this reader.
    if(host.isConnected)host.replaceChildren();
  }
}
