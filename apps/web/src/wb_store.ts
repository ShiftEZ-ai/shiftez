/** The open view of the new Schedule or Rules and its tabs. Screens read `store.view`, change it with `store.change` and
 *  draw again on `store.on`; where a view is kept is known here only. Views are today's saved views (table_view.*), so
 *  the server's permissions, limits, defaults, Undo and live changes are the same ones. */
import {notify,ownDefault,phoneQuery,CAPABILITY} from './dom.js';
import {command,onSessionReset} from './api.js';
import {bulkContext} from './bulk.js';
import {fetchViewList,keepPageState,keepShown,keptPageState,takeView,viewsNow,type SavedView} from './table_view.js';
import type {TableViewDefaults,TableViewDefinition} from './generated.js';
import {canonical,fromSaved,layoutIcon,rulesBuiltIns,rulesDefaults,scheduleBuiltIns,scheduleDefaults,toSaved,withDefaults,
  type BuiltIn,type RulesView,type ScheduleView,type ViewMeta,type WbExtra,type WbView} from './wb_view.js';
import type {WbIcon} from './wb_icons.js';

type Page='schedule'|'rules';
type Definition=Partial<TableViewDefinition>;
type Saved=SavedView<Definition>;
export type TabStyle='both'|'icon'|'text';
const KEY:Record<Page,string>={schedule:'planner',rules:'rule-tree'};
/** What this browser keeps for this account: the tabs as this person arranged them, unsaved changes, and what the
 *  server's fields cannot hold yet (WbExtra), each by view id. */
type Kept={open:string;order:string[];hidden:string[];style:TabStyle;extras:Record<string,WbExtra>;drafts:Record<string,WbView>;/** A built-in opened by default, which the server cannot name. */first:string};
const NOTHING:Kept={open:'',order:[],hidden:[],style:'both',extras:{},drafts:{},first:''};
type Tab<V>={meta:ViewMeta;view:V;row?:Saved};
export type StoreEvent='view'|'tabs';

export class ViewStore<V extends WbView=WbView>{
  readonly page:Page;readonly ready:Promise<void>;
  /** Why the saved views could not be read, for the page's Retry; the built-in ones still work. */
  error:unknown=null;
  #builtIns:BuiltIn<V>[];#rows:Saved[]=[];#defaults:TableViewDefaults={} as TableViewDefaults;#tabs:Tab<V>[]=[];#open='';#kept:Kept;#view:V;#busy=false;#ghost:Tab<V>|null=null;
  #listeners=new Set<(what:StoreEvent)=>void>();#stop:(()=>void)[]=[];
  constructor(page:Page,builtIns:BuiltIn<V>[],asked=''){
    this.page=page;this.#builtIns=builtIns;
    this.#kept={...structuredClone(NOTHING),...(keptPageState<Partial<Kept>>('wb-'+page)||{})};
    this.#build();this.#open=this.#tabs[0].meta.id;this.#view=this.#shown(this.#open);
    const heard=(e:Event)=>{if(String((e as CustomEvent).detail?.kind).startsWith('table_view.')&&!this.#busy)void this.refresh();};
    window.addEventListener('rota-saved',heard);this.#stop.push(()=>window.removeEventListener('rota-saved',heard),onSessionReset(()=>this.close()));
    this.ready=this.#load(asked);
  }
  /** The open view with its unsaved changes. Read only: change it with `change`. */
  get view():V{return this.#view;}
  get meta():ViewMeta{return this.#tab(this.#open)!.meta;}
  /** Every tab shown, in order. */
  get tabs():ViewMeta[]{const off=this.#kept.hidden;return this.#tabs.filter(t=>!off.includes(t.meta.id)||t.meta.id===this.#open).map(t=>t.meta);}
  /** The views without a tab. */
  get hiddenTabs():ViewMeta[]{return this.#tabs.map(t=>t.meta).filter(m=>this.#kept.hidden.includes(m.id)&&m.id!==this.#open);}
  get tabStyle():TabStyle{return this.#kept.style;}
  get dirty():boolean{return this.isDirty(this.#open)||!!this.meta.gone;}
  isDirty(id:string):boolean{return !!this.#kept.drafts[id];}
  /** Whether this person may share views with the department and set its default. */
  get canShare():boolean{return bulkContext().permits(CAPABILITY.COORDINATOR,CAPABILITY.ADMIN);}
  on(listener:(what:StoreEvent)=>void):()=>void{this.#listeners.add(listener);return ()=>this.#listeners.delete(listener);}
  /** Stops listening: the page is gone. */
  close(){this.#stop.forEach(f=>f());this.#stop=[];this.#listeners.clear();}

  /** Changes the open view on screen; it is saved only by `save`. A locked view stays as it is and says why. */
  change(edit:(view:V)=>void,o:{/** Only shows what the view hides: a locked view allows it too, and stays as saved. */showing?:boolean}={}):boolean{
    const next=structuredClone(this.#view);edit(next);if(canonical(next)===canonical(this.#view))return true;
    // Looking for something is not a change to the view.
    const {search,searchOptions}=this.#view;
    if(this.meta.locked&&!o.showing&&canonical({...next,search,searchOptions})!==canonical(this.#view)){notify(`“${this.meta.name}” is locked. Unlock it from its tab to change it.`,'warning');return false;}
    const was=this.dirty;this.#set(next);this.#keep();this.#say('view');if(this.dirty!==was)this.#say('tabs');return true;
  }
  /** The first tab whose view, as it is now, passes; empty when none does. */
  find(is:(view:V)=>boolean):string{return this.tabs.find(m=>is(this.#shown(m.id)))?.id||'';}
  open(id:string){
    // A built-in view saved as one's own is that one from then on: links to it open what replaced it.
    if(!this.#tab(id))id=this.#tabs.find(t=>this.#kept.extras[t.meta.id]?.replaces===id)?.meta.id||id;
    if(!this.#tab(id)||id===this.#open)return;
    // Chosen again: shown as it is now, whoever changed it (keepShown).
    this.#ghost=null;this.#rows=takeView(this.#rows,id);this.#build();this.#open=this.#kept.open=id;this.#view=this.#shown(id);this.#keep();this.#say('tabs');this.#say('view');}
  /** Back to the view as it was saved. */
  discard(){delete this.#kept.drafts[this.#open];this.#rows=takeView(this.#rows,this.#open);this.#build();this.#view=this.#shown(this.#open);this.#keep();this.#say('view');this.#say('tabs');}
  /** Back to how it came: a built-in view's own options, or a plain view with this layout. Not saved. */
  restore(){const t=this.#tab(this.#open)!,b=this.#builtIns.find(x=>x.id===(this.#kept.extras[t.meta.id]?.replaces||t.meta.id));
    this.change(v=>{const layout=v.layout;Object.assign(v,structuredClone(b?.view||this.#plain()));if(!b)v.layout=layout;});}

  /** Saves the open view over itself. A built-in one becomes a view of this person's own in its place. */
  async save():Promise<void>{
    const t=this.#tab(this.#open)!;if(t.meta.gone)return this.saveAs(t.meta.name);if(!this.dirty)return;
    if(!t.meta.canEdit)return notify(`Only a coordinator can change “${t.meta.name}”. Save it as a view of your own.`,'warning') as void;
    if(t.meta.builtin){await this.#create(t.meta.name,false,this.#view,{icon:t.meta.icon,replaces:t.meta.id});return notify(`${t.meta.name} saved for you.`) as void;}
    if(this.#changedByOthers(t))return;
    await this.#update(t,{},this.#view);delete this.#kept.drafts[t.meta.id];this.#keep();
    this.#say('view');this.#say('tabs');notify(t.meta.scope==='department'?`${t.meta.name} saved for everyone.`:`${t.meta.name} saved.`);
  }
  /** What is on screen as a new view, opened; the one it came from goes back to how it was saved. */
  async saveAs(name:string,shared=false):Promise<void>{const from=this.#open,icon=this.meta.icon,view=this.#view;
    await this.#create(name,shared,view,{icon},from);delete this.#kept.drafts[from];this.#keep();this.#say('tabs');notify(shared?`${name} saved for everyone.`:`${name} saved.`);}
  /** A new view with `part` of its options set, opened. */
  async add(name:string,icon:WbIcon,part:Record<string,unknown>):Promise<void>{await this.#create(this.#free(name),false,withDefaults(this.#plain(),part),{icon});}
  /** A copy of what is on screen, unsaved changes included. */
  async duplicate():Promise<void>{const m=this.meta;await this.#create(this.#free(`${m.name} copy`),false,this.#view,{icon:m.icon},m.id);}
  async rename(name:string):Promise<void>{const t=this.#tab(this.#open)!,to=name.trim();if(!to||to===t.meta.name||this.#changedByOthers(t))return;
    if(t.meta.builtin)await this.#create(to,false,t.view,{icon:t.meta.icon,replaces:t.meta.id});else await this.#update(t,{name:to});}
  setIcon(icon:WbIcon){this.#extra(this.#open,{icon});}
  lock(on:boolean){this.#extra(this.#open,{locked:on});}
  /** Whether everyone in the department sees it, or only this person. */
  async share(on:boolean):Promise<void>{const t=this.#tab(this.#open)!;if(this.#changedByOthers(t))return;
    if(t.meta.builtin)await this.#create(t.meta.name,on,t.view,{icon:t.meta.icon,replaces:t.meta.id});
    else await this.#update(t,{scope:on?'department':'personal'});
    notify(on?`Everyone can see ${t.meta.name}.`:`Only you can see ${t.meta.name}.`);}
  /** Deletes a saved view (Undo is the save's own); a built-in one only loses its tab. */
  async remove():Promise<void>{const t=this.#tab(this.#open)!,list=this.tabs,at=list.findIndex(m=>m.id===t.meta.id),next=(list[at-1]||list[at+1])?.id;
    if(!next)return;
    if(!t.row){this.open(next);this.hide(t.meta.id,true);return;}
    if(this.#changedByOthers(t))return;
    const back=this.#kept.extras[t.meta.id]?.replaces;
    await this.#sending(()=>command('table_view.delete',{},t.row!.id,t.row!.revision));
    // Its icon and options stay kept: Undo brings the view back with a new id, and nothing else reads them.
    delete this.#kept.drafts[t.meta.id];this.#rows=this.#rows.filter(r=>r.id!==t.row!.id);this.#build();
    this.#open='';this.open(back&&this.#tab(back)?back:next);}
  /** Takes a view's tab away, or brings it back. */
  hide(id:string,on:boolean){const l=this.#kept.hidden.filter(x=>x!==id);this.#kept.hidden=on?[...l,id]:l;this.#keep();this.#say('tabs');}
  /** Puts a tab before another (`''`: last). This person's own order. */
  move(id:string,before:string){const ids=this.#tabs.map(t=>t.meta.id).filter(x=>x!==id),at=before?ids.indexOf(before):ids.length;
    ids.splice(at<0?ids.length:at,0,id);this.#kept.order=ids;this.#build();this.#keep();this.#say('tabs');}
  setTabStyle(style:TabStyle){this.#kept.style=style;this.#keep();this.#say('tabs');}
  /** Which view this opens with, for this person or for the department. */
  isDefault(scope:'personal'|'department',id=this.#open):boolean{const d=this.#defaults,own=ownDefault(d),row=this.#tab(id)?.row;
    if(scope==='department')return !!d.department_set&&(row?d.department_view_id===row.id:!d.department_view_id&&id===this.#builtIns[0].id);
    return !!own.set&&(row?own.id===row.id:!own.id&&(this.#kept.first||this.#builtIns[0].id)===id);}
  async setDefault(scope:'personal'|'department',on=true):Promise<void>{
    const t=this.#tab(this.#open)!,phone=scope==='personal'&&phoneQuery.matches;
    if(on&&scope==='department'&&(t.row?t.meta.scope!=='department':t.meta.id!==this.#builtIns[0].id))return notify('Share this view with everyone first, then make it the department default.','warning') as void;
    const r=await this.#sending(()=>command<{defaults:TableViewDefaults}>('table_view.set_default',{table_key:KEY[this.page],scope,...(phone?{screen:'phone'}:{}),...(on?{view_id:t.row?.id??null}:{clear:true})}));
    this.#defaults=r.defaults;if(scope==='personal'){this.#kept.first=on&&!t.row?t.meta.id:'';this.#keep();}
    this.#say('tabs');notify(!on?'Default cleared.':scope==='personal'?`${t.meta.name} opens first for you.`:`${t.meta.name} opens first for everyone without a default of their own.`);}
  /** Whether this person has a default of their own for this screen size, which can be cleared for the department's. */
  get ownDefaultSet():boolean{return !!ownDefault(this.#defaults).set;}
  /** The view's address: its page with this view open. */
  link():string{const [base,route='']=location.href.split('#');return `${base}#${route.split('?')[0]}?view=${encodeURIComponent(this.#open)}`;}

  /** The saved views read again; the one on screen keeps what it shows until it is chosen again. */
  async refresh():Promise<void>{
    try{const list=await fetchViewList<Definition>(KEY[this.page]);this.#defaults=list.defaults;this.#take(list.views);this.error=null;}
    catch(e){this.error=e;}
    this.#say('tabs');}
  /** Asked again when the tabs are opened: a colleague may have shared or changed one. */
  async look():Promise<void>{try{this.#take(await viewsNow<Definition>(KEY[this.page]));this.#say('tabs');}catch{/* the list known stays */}}

  async #load(asked:string){await this.refresh();
    const own=ownDefault(this.#defaults),d=this.#defaults,has=(id:string|null|undefined)=>!!id&&!!this.#tab(id);
    const standard=own.set?own.id||this.#kept.first||this.#builtIns[0].id:d.department_set?d.department_view_id||this.#builtIns[0].id:'';
    // The address first, then what this visit left open, then the default, then the first tab.
    const id=[asked,visited.has(this.page)?this.#kept.open:'',standard,this.#kept.open].find(has)||this.#tabs[0].meta.id;
    visited.add(this.page);this.#open=this.#kept.open=id;this.#view=this.#shown(id);this.#keep();this.#say('tabs');this.#say('view');}
  #take(views:Saved[]){const was=canonical(this.#view),open=this.#tab(this.#open);
    // The open view was deleted elsewhere: what is on screen stays, under its name, until another is chosen.
    if(open?.row&&!views.some(v=>v.id===open.meta.id))this.#ghost={view:this.#view,meta:{...open.meta,gone:true,locked:false,canEdit:true}};
    this.#rows=keepShown(views,this.#rows,this.#open);this.#build();
    this.#view=this.#shown(this.#open);if(canonical(this.#view)!==was)this.#say('view');}
  #plain():V{return (this.page==='schedule'?scheduleDefaults():rulesDefaults()) as V;}
  #tab(id:string){return this.#tabs.find(t=>t.meta.id===id);}
  #shown(id:string):V{const d=this.#kept.drafts[id];return d?withDefaults(this.#plain(),d as unknown as Record<string,unknown>):structuredClone(this.#tab(id)!.view);}
  /** The tabs from the built-in and saved views, in this person's order. */
  #build(){const extras=this.#kept.extras,stood=new Set(this.#rows.map(r=>extras[r.id]?.replaces).filter(Boolean));
    const tabs:Tab<V>[]=this.#builtIns.filter(b=>!stood.has(b.id)).map(b=>({view:b.view,meta:{id:b.id,name:b.name,icon:extras[b.id]?.icon||b.icon,scope:'department',locked:!!extras[b.id]?.locked,canEdit:true,builtin:true}}));
    for(const r of this.#rows){const x=extras[r.id],view=fromSaved(this.page,r.definition,x) as V;
      const tab:Tab<V>={row:r,view,meta:{id:r.id,name:r.name,icon:x?.icon||layoutIcon(view),scope:r.scope==='department'?'department':'personal',locked:!!x?.locked,canEdit:r.can_edit!==false,builtin:false,revision:r.revision,changed:!!r.latest}};
      // In the place of the built-in view it stands for; the others follow, the department's first.
      const at=x?.replaces?this.#builtIns.findIndex(b=>b.id===x.replaces):-1;if(at>=0)tabs.splice(Math.min(at,tabs.length),0,tab);else tabs.push(tab);}
    if(this.#ghost){if(tabs.some(t=>t.meta.id===this.#ghost!.meta.id))this.#ghost=null;else tabs.push(this.#ghost);}
    const place=new Map(this.#kept.order.map((id,i)=>[id,i])),n=tabs.length;
    this.#tabs=tabs.map((t,i)=>({t,at:place.get(t.meta.id)??n+i})).sort((a,b)=>a.at-b.at).map(x=>x.t);
    for(const id of Object.keys(this.#kept.drafts)){const t=this.#tab(id);if(t&&canonical(this.#shown(id))===canonical(t.view))delete this.#kept.drafts[id];}}
  #set(view:V){this.#view=view;const t=this.#tab(this.#open)!;if(canonical(view)===canonical(t.view))delete this.#kept.drafts[this.#open];else this.#kept.drafts[this.#open]=view;}
  #keep(){keepPageState('wb-'+this.page,this.#kept);}
  #say(what:StoreEvent){for(const f of [...this.#listeners])f(what);}
  #extra(id:string,next:Partial<WbExtra>){this.#kept.extras[id]={...this.#kept.extras[id],...next};this.#build();this.#keep();this.#say('tabs');}
  #free(name:string){const names=new Set(this.#tabs.map(t=>t.meta.name));let out=name,n=2;while(names.has(out))out=`${name} ${n++}`;return out;}
  #changedByOthers(t:Tab<V>){if(!t.row?.latest)return false;notify(`“${t.meta.name}” was changed by someone else. Undo your changes to see it as it is now, or save what you see as a new view.`,'warning');return true;}
  /** One save at a time: its own reply updates the tabs, so the announcement of it does not read them again. */
  async #sending<T>(run:()=>Promise<T>):Promise<T>{this.#busy=true;try{return await run();}finally{this.#busy=false;}}
  async #create(name:string,shared:boolean,view:V,extra:WbExtra,after=''){
    const saved=toSaved(this.page,view),r=await this.#sending(()=>command<{view:Saved}>('table_view.create',{table_key:KEY[this.page],name,definition:saved.definition,...(shared?{scope:'department'}:{})}));
    this.#kept.extras[r.view.id]={...extra,...saved.extra};this.#rows=[...this.#rows.filter(x=>x.id!==r.view.id),r.view];
    if(extra.replaces){delete this.#kept.drafts[extra.replaces];this.#kept.order=this.#kept.order.map(x=>x===extra.replaces?r.view.id:x);}
    this.#build();if(after)this.#kept.order=this.#tabs.map(t=>t.meta.id).filter(x=>x!==r.view.id).flatMap(x=>x===after?[x,r.view.id]:[x]);
    this.#open='';this.open(r.view.id);}
  async #update(t:Tab<V>,change:{name?:string;scope?:'personal'|'department'},view=t.view){
    const saved=toSaved(this.page,view),was=t.row!.definition;
    // What no option of the new page holds stays as it was saved (print settings).
    const definition={...saved.definition,...(was.print?{print:was.print}:{})};
    const r=await this.#sending(()=>command<{view:Saved}>('table_view.update',{table_key:KEY[this.page],name:t.meta.name,...change,definition},t.row!.id,t.row!.revision));
    this.#kept.extras[r.view.id]={...this.#kept.extras[r.view.id],...saved.extra};this.#rows=this.#rows.map(x=>x.id===r.view.id?r.view:x);
    this.#build();this.#view=this.#shown(this.#open);this.#keep();this.#say('tabs');}
}
/** Pages opened in this visit: a return shows the view that was left open, a first visit the default. */
const visited=new Set<Page>();onSessionReset(()=>visited.clear());
/** `asked`: the view the address names. `planner`: whether this person plans drafts (some built-in views need it). */
export const scheduleStore=(o:{planner:boolean;asked?:string})=>new ViewStore<ScheduleView>('schedule',scheduleBuiltIns(o.planner),o.asked);
export const rulesStore=(o:{asked?:string}={})=>new ViewStore<RulesView>('rules',rulesBuiltIns(),o.asked);
