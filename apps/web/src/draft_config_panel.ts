/** This rota's configuration (issues 195, 199, 2340): a draft's captured configuration against the department's current
 *  values, item by item (workspace.input.preview), with Keep and Use default per item, per group and for the whole
 *  rota. Desktop only (issue 195, condition 2). The facts, values and counts are the server's (draft_config.ts says them);
 *  this file draws them and sends the per-item commands. Edit waits for the draft store's own edits (issue 196). */
import type {InputUseAllDefaults} from './generated.js';
import {el,icon,badge,button,popover,field,notify,plural,readFailed,reportError,opens,alive} from './dom.js';
import {ApiError,ownErrors} from './api.js';
import {collectionToolbar,conditionFilter,holds,joinFilter,type FilterState} from './table_view.js';
import {dockPanel} from './side_panel.js';
import {skeleton} from './loading.js';
import {baselineSourceLabel} from './draft_baseline.js';
import {FACTS,DEFAULT_FILTER,rowFacts,matches,rowActions,emptyMessage,reviewNotice,type Fact,type ItemFacts} from './draft_config.js';
import {DRAFT_CONFIG_TITLE} from './draft_baseline.js';
export {DRAFT_CONFIG_TITLE};
// ponytail: the read's shape (workspace.input.preview, issue 195) has no generated type yet. Limit: nothing checks it
// against the server. Upgrade: take WorkspaceInputPreview from generated.ts once issue 195 adds its schema.
export type Item=ItemFacts&{item:string;family:string;groups:string[];name:string;captured:unknown;draft:unknown;
  department:unknown;safety:boolean;department_binds:boolean;comparison_hash:string};
type GroupCount={total:number;changed:number;default_changed:number;comparison_hash:string};
export type InputPreview={workspace_id:string;revision:number;read_only:boolean;baseline_hash:string;comparison_hash:string;
  items:Item[];groups:Record<string,GroupCount>};
export type DraftConfigHooks={read:()=>Promise<InputPreview>;
  command:(kind:string,payload:Record<string,unknown>,revision:number)=>Promise<unknown>;
  /** After a change or a stale refusal: forget the kept read and draw the page (and this panel) again. */
  changed:()=>Promise<unknown>;rules:()=>void};

const RULES='rules';
/** The groups listed item by item, in the panel's order; rules have one row that opens Rules (issue 199). */
const LISTED=['duties','calendars','score','auto','display'];
const LIVE='Not captured, follows the department: people, leave, requests, wishes, fairness history';
type Filter=Fact|'safety';
/** The one filterable property, State: each fact the row holds (the shared Filter, table_view.ts conditionFilter). */
const STATES:[Filter,string][]=[...FACTS.map(f=>[f.fact,f.label] as [Filter,string]),['safety','Safety']];
const statesOf=(i:Item)=>STATES.map(s=>s[0]).filter(f=>f==='safety'?i.safety:matches(i,[f]));
/** The approved default view (issue 199): changed in this rota or an unanswered department change. */
const defaultFilter=():FilterState=>({filters:{state:[...DEFAULT_FILTER]},conditions:null});
/** Asked first for a safety item (the contract default, DRAFT_CONFIG_DEFAULTS.reason_required 'safety_only'). The read
 *  does not carry the department's own setting: when it asks for more, the server refuses (REASON_REQUIRED) and the
 *  panel asks then, sending nothing until it has one. */
const needsReason=(items:readonly Item[])=>items.some(i=>i.safety);
const QUIET=new Set(['id','revision','created_at','updated_at','department_id','organisation_id']);
const human=(key:string)=>{const t=key.replace(/_id$/,'').replace(/_/g,' ').trim();return t.charAt(0).toUpperCase()+t.slice(1);};
const brief=(v:unknown):string=>v===null||v===undefined?'None':typeof v==='boolean'?(v?'Yes':'No')
  :Array.isArray(v)?plural(v.length,'entry','entries'):typeof v==='object'?plural(Object.keys(v as object).length,'setting'):String(v);
/** Where two values differ, leaf by leaf ("Scoring › Wish period"); lists compare whole. */
export function differences(a:unknown,b:unknown,path:string[]=[]):[string,unknown,unknown][]{
  const obj=(v:unknown):v is Record<string,unknown>=>!!v&&typeof v==='object'&&!Array.isArray(v);
  if(obj(a)&&obj(b))return [...new Set([...Object.keys(a),...Object.keys(b)])].filter(k=>!QUIET.has(k)).sort()
    .flatMap(k=>differences(a[k],b[k],[...path,k]));
  return JSON.stringify(a)===JSON.stringify(b)?[]:[[path.map(human).join(' › '),a,b]];
}
/** The row's two short values: this rota's and the department's, said only where they differ. */
export function shortValues(i:Item):{rota:string;department:string}{
  if(i.draft==null&&i.department!=null)return {rota:'Not in this rota',department:'Added'};
  if(i.department==null)return {rota:'',department:'Removed'};
  const d=differences(i.draft,i.department);
  if(!d.length)return {rota:'Same as the department',department:''};
  const say=(side:1|2)=>d.slice(0,2).map(x=>`${x[0]?x[0]+' ':''}${brief(x[side])}`).join(' · ')+(d.length>2?` · +${d.length-2}`:'');
  return {rota:say(1),department:say(2)};
}
type View={filter:FilterState;query:string};
const views=new Map<string,View>();
const viewOf=(id:string)=>{let v=views.get(id);if(!v)views.set(id,v={filter:defaultFilter(),query:''});return v;};
/** What the panel says after a refusal, kept across the redraw that reads the items again. */
const said=new Map<string,{text:string;rows:string[]}>();

/** Opens (or, `again`, draws afresh in place) the docked panel; a first opening shows it loading at once. */
export function draftConfigPanel(w:{id:string},h:DraftConfigHooks,again=false){
  if(again&&!document.querySelector(`[data-draft-config="${CSS.escape(w.id)}"]`))return;
  // A refresh replaces the old body immediately. A late read cannot reopen a closed panel or replace a newer read.
  const open=(refresh:boolean)=>dockPanel({key:'draft-config',title:DRAFT_CONFIG_TITLE,width:820,rota:w.id,
    refresh,className:'cfg-panel',build:({panel,body})=>{panel.dataset.draftConfig=w.id;
      body.append(skeleton('lines',`Loading ${DRAFT_CONFIG_TITLE}…`));
      h.read().then(next=>{if(alive(body))draw(body,next);},
        e=>{if(alive(body))body.replaceChildren(readFailed('this rota’s configuration',e,()=>open(true)));});}});
  open(again);

  function draw(body:HTMLElement,p:InputPreview){
    const view=viewOf(w.id),editable=!p.read_only,listed=p.items.filter(i=>!i.groups.includes(RULES));
    const notice=said.get(w.id);said.delete(w.id);
    // One action: the command (its refusal said here, never by the app's generic message), then the page and this panel
    // read again. A stale refusal reads the items again and says so; nothing is resent, the person chooses again.
    const act=async(kind:string,payload:Record<string,unknown>,done:string,rows:string[]=[])=>{
      try{await ownErrors(()=>h.command(kind,payload,p.revision));notify(done);}
      catch(e){
        if(!(e instanceof ApiError))return reportError(e);
        const refusal=reviewNotice(e,listed.map(i=>i.item),rows);
        if(refusal)said.set(w.id,refusal);
        else if(e.code==='REASON_REQUIRED')return askReason(null,'Confirm',kind,payload,done,rows);
        else return reportError(e);}
      await h.changed();};
    // A reason: a small form, one primary that acts at once (the approved confirmation for every bulk action).
    const askReason=(anchor:HTMLElement|null,label:string,kind:string,payload:Record<string,unknown>,done:string,rows:string[]=[])=>{
      const at=anchor||body.querySelector<HTMLElement>('.cfg-reason-anchor')||body;
      popover(at,(panel,close)=>{const reason=field('Reason','text','',{required:true,minlength:3,maxlength:500});
        const form=el('form',{class:'cfg-reason'},reason.wrap,button(label,()=>undefined,'primary small',{type:'submit'}));
        form.addEventListener('submit',ev=>{ev.preventDefault();if(!form.reportValidity())return;close();
          act(kind,{...payload,reason:reason.input.value.trim()},done,rows).catch(reportError);});
        panel.append(form);queueMicrotask(()=>reason.input.focus());},{label,placement:'below-end'});};
    const run=(at:HTMLElement,label:string,kind:string,payload:Record<string,unknown>,done:string,items:readonly Item[],always=false)=>
      always||needsReason(items)?askReason(at,label,kind,payload,done,items.map(i=>i.item)):act(kind,payload,done,items.map(i=>i.item));
    const rowButtons=(i:Item)=>{if(!editable)return [];const a=rowActions(i),out:HTMLElement[]=[];
      if(a.keep){const b:HTMLButtonElement=button('Keep',()=>run(b,'Keep','workspace.input.keep',{items:[i.item],comparison_hash:i.comparison_hash},`Kept ${i.name} for this rota.`,[i]),'secondary small',{'aria-label':`Keep ${i.name}`});out.push(b);}
      if(a.useDefault){const b:HTMLButtonElement=button('Use default',()=>run(b,'Use default','workspace.input.use_default',{items:[i.item],comparison_hash:i.comparison_hash},`${i.name} uses the department value.`,[i]),'secondary small',{'aria-label':`Use default for ${i.name}`});out.push(b);}
      return out;};
    const groupButtons=(g:string,label:string)=>{const count=p.groups[g],items=p.items.filter(i=>i.groups.includes(g));
      if(!editable||!count)return [];const out:HTMLElement[]=[];
      if(items.some(i=>i.default_changed)){const b:HTMLButtonElement=button('Keep all',()=>run(b,'Keep all','workspace.input.keep',{group:g,comparison_hash:count.comparison_hash},`Kept ${label} for this rota.`,items),'secondary small',{'aria-label':`Keep all ${label}`});out.push(b);}
      if(items.some(i=>i.differs_from_default)){const b:HTMLButtonElement=button('Use defaults',()=>run(b,'Use defaults','workspace.input.use_default',{group:g,comparison_hash:count.comparison_hash},`${label} use the department values.`,items),'secondary small',{'aria-label':`Use defaults for ${label}`});out.push(b);}
      return out;};
    const row=(i:Item)=>{const v=shortValues(i),refused=notice?.rows.includes(i.item);
      const facts=[...rowFacts(i).map(f=>badge(f.label,f.tone)),...(i.safety?[badge('Safety','neutral','fix-tag fix-safety',{icon:'lock'})]:[]),
        ...(i.department_binds?[badge('Department binds','warn')]:[])];
      return [el('tr',{'data-row':i.item,...(refused?{'aria-invalid':'true'}:{})},
        el('td',{class:'cfg-name'},el('div',{class:'cfg-item'},i.name),el('div',{class:'cfg-badges'},...facts)),
        el('td',{class:'cfg-val'},v.rota),el('td',{class:'cfg-dep'},v.department),
        ...(editable?[el('td',{class:'cfg-acts'},...rowButtons(i))]:[])),
        ...(refused?[el('tr',{class:'cfg-refused','data-for':i.item},el('td',{colspan:editable?4:3},
          el('div',{class:'cfg-refusal',role:'alert'},icon('alert'),el('p',{},notice!.text))))]:[])];};
    const cols=editable?4:3;
    const head=(g:string,label:string)=>el('tr',{class:'cfg-group'},el('th',{colspan:cols,scope:'rowgroup'},
      el('div',{class:'cfg-group-head'},el('h3',{},label),...groupButtons(g,label))));
    // Rules: department rule changes reach this rota by group (issue 2340); this rota's own adjustments stay and open in Rules.
    const rules=()=>{if(!p.groups[RULES])return null;const n=p.groups[RULES].default_changed,label=baselineSourceLabel(RULES);
      const open=button('Open in Rules',h.rules,'link-button',{'aria-label':'Open this rota’s rules'});
      return el('tbody',{},head(RULES,label),el('tr',{class:'cfg-rule'},el('td',{class:'cfg-name'},el('div',{class:'cfg-item'},'Rules and this rota’s adjustments'),
        el('div',{class:'cfg-badges'},...(n?[badge(plural(n,'department change'),'warn')]:[]))),el('td',{colspan:cols-1},open)));};
    const q=()=>view.query.trim().toLowerCase();
    const shown=()=>{const tree=joinFilter(view.filter.filters,view.filter.conditions);
      return listed.filter(i=>notice?.rows.includes(i.item)||(!tree||holds(tree,f=>f==='state'?statesOf(i):[]))
        &&(!q()||[i.name,...Object.values(shortValues(i))].join(' ').toLowerCase().includes(q())));};
    const isDefault=()=>JSON.stringify(view.filter)===JSON.stringify(defaultFilter());
    const status=el('p',{class:'cfg-status',role:'status'},notice&&!notice.rows.length?notice.text:'');
    const panelButtons=()=>{if(!editable)return [];const out:HTMLElement[]=[];
      if(p.items.some(i=>i.default_changed)){const b:HTMLButtonElement=button('Keep all',()=>run(b,'Keep all','workspace.input.keep',{all:true,comparison_hash:p.comparison_hash},'Kept this rota’s values.',p.items),'secondary small');out.push(b);}
      // Bound to the baseline and the department values shown here (issue 195): a newer one is refused as stale.
      const full:Omit<InputUseAllDefaults,'reason'>={baseline_hash:p.baseline_hash,comparison_hash:p.comparison_hash};
      if(p.items.length){const b:HTMLButtonElement=opens(button('Use all defaults',()=>run(b,'Use all defaults','workspace.input.use_all_defaults',full,
        'This rota uses the department’s values.',p.items,true),'secondary small cfg-reason-anchor'),'dialog');out.push(b);}
      return out;};
    let count=0;
    const bar=collectionToolbar({label:DRAFT_CONFIG_TITLE,key:'draft-config',
      search:{value:view.query,label:'Search items',placeholder:'Search',onInput:v=>{view.query=v;},apply:()=>paint(),wait:150},
      filter:conditionFilter({fields:()=>[{key:'state',label:'State',choices:STATES.map(([value,label])=>({value,label}))}],
        label:k=>k==='state'?'State':k,valueLabel:(_,v)=>STATES.find(x=>x[0]===v)?.[1]||v,
        get:()=>view.filter,set:next=>{view.filter=next;paint();},baseline:defaultFilter,
        result:()=>`${count} of ${plural(listed.length,'item')}`}),
      actions:panelButtons()});
    const list=el('div',{class:'cfg-scroll'}),foot=el('p',{class:'cfg-foot'});
    function paint(){
      const rows=shown();count=rows.length;
      const groups=[...LISTED,...new Set(rows.flatMap(i=>i.groups).filter(g=>!LISTED.includes(g)))]
        .map(g=>({g,label:baselineSourceLabel(g),items:rows.filter(i=>(i.groups.find(x=>LISTED.includes(x))||i.groups[0])===g)})).filter(s=>s.items.length);
      const ruleChanges=p.groups[RULES]?.default_changed||0;
      const defaultView=isDefault()&&!q(),words=emptyMessage(p.items,count,ruleChanges,defaultView,Object.values(p.groups).some(g=>!!g?.total));
      list.replaceChildren(...(words?[el('p',{class:'cfg-empty',role:'status'},words,...(defaultView&&listed.length?[' ',
          button(`Show all ${listed.length}`,()=>{view.filter={filters:{},conditions:null};paint();bar.sync();},'link-button')]:[]))]:[]),
        el('table',{class:'cfg-table'},el('caption',{class:'sr-only'},DRAFT_CONFIG_TITLE),
          rows.length?el('thead',{},el('tr',{},el('th',{scope:'col'},'Item'),el('th',{scope:'col'},'This rota'),el('th',{scope:'col'},'Department'),
            ...(editable?[el('th',{scope:'col'},el('span',{class:'sr-only'},'Actions'))]:[]))):null,
          ...groups.map(s=>el('tbody',{},head(s.g,s.label),...s.items.flatMap(row))),rules(),
          el('tbody',{},el('tr',{class:'cfg-live'},el('td',{colspan:cols},el('div',{class:'cfg-live-line'},icon('reset'),el('span',{},LIVE)))))));
      // The panel's own count (rows shown of items held); the department-changes count is the app footer's pill alone.
      foot.textContent=`${count} of ${plural(listed.length,'item')}`;
      bar.sync();bar.shown(count,listed.length,['item','items']);
    }
    body.replaceChildren(bar.root,status,list,foot);paint();
    if(notice)queueMicrotask(()=>body.querySelector<HTMLElement>('.cfg-refusal,.cfg-status')?.scrollIntoView({block:'nearest'}));
  }
}
