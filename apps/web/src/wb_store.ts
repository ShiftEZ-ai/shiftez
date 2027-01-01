/** The open view of the new Schedule or Rules and its tabs. Screens read `store.view`, change it with `store.change` and
 *  draw again on `store.on`; where a view is kept is known here only. Views are today's saved views (table_view.*), so
 *  the server's permissions, limits, defaults, Undo and live changes are the same ones. */
import {notify,ownDefault,phoneQuery,CAPABILITY} from './dom.js';
import {ApiError,command,ownErrors,onSessionReset,sessionChanged,sessionKey} from './api.js';
import {bulkContext} from './bulk.js';
import {fetchViewList,inTurn,keepPageState,keepShown,keptPageState,newestView,takeView,viewsNow,type SavedView} from './table_view.js';
import type {TableViewDefaults,TableViewDefinition,ViewTabs} from './generated.js';
import {canonical,extraOf,fromSaved,layoutIcon,rulesBuiltIns,rulesDefaults,scheduleBuiltIns,scheduleDefaults,toSaved,withDefaults,withExtra,
  type BuiltIn,type RulesView,type ScheduleView,type ViewMeta,type WbExtra,type WbView} from './wb_view.js';
import type {WbIcon} from './wb_icons.js';

type Page='schedule'|'rules';
type Definition=Partial<TableViewDefinition>;
type Saved=SavedView<Definition>;
export type TabStyle='both'|'icon'|'text';
const KEY:Record<Page,string>={schedule:'planner',rules:'rule-tree'};
/** What this browser keeps for this account: unsaved changes by view id, the view left open, and the icon and lock of a
 *  view this person cannot save (`extras`). The arrangement of the tabs is the account's (table_view.set_tabs); it is
 *  kept here too, so the tabs stand in place before the server has answered. */
type Kept={open:string;order:string[];hidden:string[];style:TabStyle;extras:Record<string,WbExtra>;drafts:Record<string,WbView>;/** A built-in opened by default. */first:string;/** What was arranged here and is still to be sent. */unsent:(keyof ViewTabs)[]};
const NOTHING:Kept={open:'',order:[],hidden:[],style:'both',extras:{},drafts:{},first:'',unsent:[]};
type Tab<V>={meta:ViewMeta;view:V;extra:WbExtra;row?:Saved};
export type StoreEvent='view'|'tabs';

const goneWords=(name:string)=>`“${name}” was deleted by someone else. Save it as a new view to keep it.`;
const changedWords=(name:string)=>`“${name}” was changed by someone else. Undo your changes to see it as it is now, or save what you see as a new view.`;
export class ViewStore<V extends WbView=WbView>{
  readonly page:Page;readonly ready:Promise<void>;
  /** Why the saved views could not be read, for the page's Retry; the built-in ones still work. */
  error:unknown=null;
  #builtIns:BuiltIn<V>[];#rows:Saved[]=[];#defaults:TableViewDefaults={} as TableViewDefaults;#tabs:Tab<V>[]=[];#open='';#kept:Kept;#view:V;/** Saves of its own whose announcement has not been heard yet. */#own:{kind:string}[]=[];#ghost:Tab<V>|null=null;#wait=0;/** The saved views have been read once. */#listed=false;/** Its tabs wait for an earlier save of them. */#queued=false;/** The session in which its tabs were last arranged. */#session=0;/** How many answers to saves it has taken: a list asked for before the newest is older than what is here. */#answers=0;
  #listeners=new Set<(what:StoreEvent)=>void>();#leaving=new Set<()=>void>();#stop:(()=>void)[]=[];
  constructor(page:Page,builtIns:BuiltIn<V>[],asked=''){
    this.page=page;this.#builtIns=builtIns;
    this.#kept={...structuredClone(NOTHING),...(keptPageState<Partial<Kept>>('wb-'+page)||{})};
    this.#build();this.#open=this.#tabs[0].meta.id;this.#view=this.#shown(this.#open);
    const heard=(e:Event)=>{const {kind='',result}=(e as CustomEvent).detail||{};if(!String(kind).startsWith('table_view.'))return;
      const own=this.#own.findIndex(x=>x.kind===kind);if(own>=0){this.#own.splice(own,1);return;}
      // An Undo, a save from today's menu, or print settings kept with the view: made here, so the view is shown as it is now, its
      // next save has the new revision, and nobody else changed it. Unless somebody did in between: the read then finds that.
      const saved=result?.view as Saved|undefined;
      if(saved&&this.#tab(saved.id)?.row?.revision===saved.revision-1){const was=canonical(this.#view);this.#answers++;
        this.#rows=this.#rows.map(x=>x.id===saved.id?saved:x);this.#build();this.#view=this.#shown(this.#open);if(canonical(this.#view)!==was)this.#say('view');}
      void this.refresh();};
    window.addEventListener('rota-saved',heard);this.#stop.push(()=>window.removeEventListener('rota-saved',heard),onSessionReset(()=>{clearTimeout(this.#wait);this.#wait=0;/* another account's from here */this.close();}));
    this.ready=this.#load(asked);
  }
  /** The open view with its unsaved changes. Read only: change it with `change`. */
  get view():V{return this.#view;}
  get meta():ViewMeta{return this.#tab(this.#open)!.meta;}
  /** The open view without its unsaved changes. */
  get saved():V{return this.#tab(this.#open)!.view;}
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
  /** Runs quiet work before a different existing view replaces the current one. */
  leaving(listener:()=>void):()=>void{this.#leaving.add(listener);return ()=>this.#leaving.delete(listener);}
  /** Stops listening: the page is gone. */
  close(){if(this.#wait){clearTimeout(this.#wait);void this.#sendTabs();}this.#stop.forEach(f=>f());this.#stop=[];this.#listeners.clear();this.#leaving.clear();}

  /** Changes the open view on screen; it is saved only by `save`. A locked view stays as it is and says why. */
  change(edit:(view:V)=>void,o:{/** Only shows what the view hides: a locked view allows it too, and stays as saved. */showing?:boolean}={}):boolean{
    const next=structuredClone(this.#view);edit(next);if(canonical(next)===canonical(this.#view))return true;
    // Looking for something is not a change to the view.
    const {search,searchOptions}=this.#view;
    if(this.meta.locked&&!o.showing&&canonical({...next,search,searchOptions})!==canonical(this.#view)){notify(`“${this.meta.name}” is locked. Unlock it from its tab to change it.`,'warning');return false;}
    const was=this.dirty;this.#set(next);this.#keep();this.#say('view');if(this.dirty!==was)this.#say('tabs');return true;
  }
  /** The first tab whose view, as it is now or as it was `saved`, passes; empty when none does. */
  find(is:(view:V)=>boolean,saved=false):string{return this.tabs.find(m=>is(saved?this.#tab(m.id)!.view:this.#shown(m.id)))?.id||'';}
  open(id:string){
    // A built-in view saved as one's own is that one from then on: links to it open what replaced it.
    id=this.#standing(id);
    if(!this.#tab(id)||id===this.#open)return;
    if(this.#tab(this.#open))for(const f of [...this.#leaving])f();
    // Chosen again: shown as it is now, whoever changed it (keepShown).
    this.#ghost=null;this.#rows=takeView(this.#rows,id);this.#build();this.#open=this.#kept.open=id;this.#view=this.#shown(id);this.#keep();this.#say('tabs');this.#say('view');}
  /** Opens the view a link names. One not known was perhaps shared since the views were read: they are read again. */
  async reach(id:string):Promise<void>{if(!this.#tab(this.#standing(id)))await this.refresh(true);this.open(id);}
  /** Back to the view as it was saved. */
  discard(){delete this.#kept.drafts[this.#open];this.#rows=takeView(this.#rows,this.#open);this.#build();this.#view=this.#shown(this.#open);this.#keep();this.#say('view');this.#say('tabs');}
  /** Back to how it came: a built-in view's own options, or a plain view with this layout. Not saved. */
  restore(){const t=this.#tab(this.#open)!,b=this.#builtIns.find(x=>x.id===(t.extra.replaces||t.meta.id));
    this.change(v=>{const layout=v.layout;Object.assign(v,structuredClone(b?.view||this.#plain()));if(!b)v.layout=layout;});}

  /** Saves the open view over itself. A built-in one becomes a view of this person's own in its place. */
  async save():Promise<void>{
    const t=this.#tab(this.#open)!;if(t.meta.gone)return this.saveAs(t.meta.name);if(!this.dirty)return;
    // What is on screen now is what is saved, whichever tab is opened before the server answers.
    const id=t.meta.id,view=(this.#kept.drafts[id]||this.#view) as V;
    if(t.meta.builtin&&await this.#replaced(id))return notify(`You saved “${t.meta.name}” in another window. Save again to replace that, or save this as a new view.`,'warning') as void;
    if(!t.meta.canEdit)return notify(`Only a coordinator can change “${t.meta.name}”. Save it as a view of your own.`,'warning') as void;
    if(t.meta.builtin){await this.#create(t.meta.name,false,view,{icon:t.meta.icon,replaces:id},'',id);return;}
    if(this.#changedByOthers(t))return;
    await this.#update(t,{},view);if(this.#kept.drafts[id]===view)delete this.#kept.drafts[id];this.#keep();
    this.#say('view');this.#say('tabs');
  }
  /** What is on screen as a new view, opened; the one it came from goes back to how it was saved. */
  async saveAs(name:string,shared=false):Promise<void>{const from=this.#open,icon=this.meta.icon,view=(this.#kept.drafts[from]||this.#view) as V;
    await this.#create(name,shared,view,{icon},from);if(this.#kept.drafts[from]===view)delete this.#kept.drafts[from];this.#keep();this.#say('tabs');notify(shared?`${name} saved for everyone.`:`${name} saved.`);}
  /** A new view with `part` of its options set, opened. */
  async add(name:string,icon:WbIcon,part:Record<string,unknown>):Promise<void>{await this.#create(this.#free(name),false,withDefaults(this.#plain(),part),{icon});}
  /** A copy of what is on screen, unsaved changes included. */
  async duplicate():Promise<void>{const m=this.meta;await this.#create(this.#free(`${m.name} copy`),false,this.#view,{icon:m.icon},m.id);}
  async rename(name:string):Promise<void>{const t=this.#tab(this.#open)!,to=name.trim();if(!to||to===t.meta.name||this.#changedByOthers(t))return;
    if(t.meta.builtin&&await this.#replaced(t.meta.id))return this.#update(this.#tab(this.#standing(t.meta.id))!,{name:to});
    if(t.meta.builtin)await this.#create(to,false,t.view,{icon:t.meta.icon,replaces:t.meta.id});else await this.#update(t,{name:to});}
  /** Whether a view of this person's own, saved in another window, now stands in a built-in one's place. */
  async #replaced(id:string):Promise<boolean>{await this.refresh(true);const e=this.error;if(e)throw sessionChanged(e)?e:new Error(`Not saved. ${(e as Error).message}`);return !this.#tab(id);}
  setIcon(icon:WbIcon):Promise<void>{return this.#mark({icon});}
  lock(on:boolean):Promise<void>{return this.#mark({locked:on});}
  /** The tab's icon or lock: saved with a view this person may change, else kept for them alone. */
  async #mark(next:Partial<WbExtra>){const t=this.#tab(this.#open)!;
    if(!t.row||t.row.can_edit===false)return this.#extra(this.#open,next);
    if(!this.#changedByOthers(t))await this.#update(t,{},undefined,next);}
  /** Whether everyone in the department sees it, or only this person. */
  async share(on:boolean):Promise<void>{const t=this.#tab(this.#open)!;if(this.#changedByOthers(t))return;if(t.meta.gone)return this.saveAs(t.meta.name,on);
    if(t.meta.builtin)await this.#create(t.meta.name,on,t.view,{icon:t.meta.icon,...(on?{}:{replaces:t.meta.id})});
    // What everyone sees stands beside the built-in view it came from, never in its place.
    else await this.#update(t,{scope:on?'department':'personal'},undefined,on?{replaces:undefined}:{});
    notify(on?`Everyone can see ${t.meta.name}.`:`Only you can see ${t.meta.name}.`);}
  /** Deletes a saved view (Undo is the save's own); a built-in one only loses its tab. */
  async remove():Promise<void>{const t=this.#tab(this.#open)!,list=this.tabs,at=list.findIndex(m=>m.id===t.meta.id),next=(list[at-1]||list[at+1])?.id;
    if(!next)return;
    if(!t.row){this.open(next);this.hide(t.meta.id,true);return;}
    if(this.#changedByOthers(t))return;
    const back=t.extra.replaces;
    await inTurn(t.row.id,()=>{const {id,revision}=this.#rowNow(t);return this.#sending('table_view.delete',{},id,revision);});
    delete this.#kept.drafts[t.meta.id];this.#rows=this.#rows.filter(r=>r.id!==t.row!.id);if(back)this.#swap(t.meta.id,back);this.#build();
    this.#open='';this.open(back&&this.#tab(back)?back:next);}
  /** One view in the place of another. */
  #swap(from:string,to:string){if(!this.#kept.order.includes(from))return;this.#kept.order=this.#kept.order.filter(x=>x!==to).map(x=>x===from?to:x);this.#arranged('order');}
  /** Takes a view's tab away, or brings it back. */
  hide(id:string,on:boolean){const l=this.#kept.hidden.filter(x=>x!==id);this.#kept.hidden=on?[...l,id]:l;this.#arranged('hidden');this.#say('tabs');}
  /** Puts a tab before another (`''`: last). This person's own order. */
  move(id:string,before:string){const ids=this.#tabs.map(t=>t.meta.id).filter(x=>x!==id),at=before?ids.indexOf(before):ids.length;
    ids.splice(at<0?ids.length:at,0,id);this.#kept.order=ids;this.#build();this.#arranged('order');this.#say('tabs');}
  setTabStyle(style:TabStyle){this.#kept.style=style;this.#arranged('style');this.#say('tabs');}
  /** Which view this opens with, for this person or for the department. */
  isDefault(scope:'personal'|'department',id=this.#open):boolean{const d=this.#defaults,own=ownDefault(d),row=this.#tab(id)?.row;
    if(scope==='department')return !!d.department_set&&(d.department_view_id?d.department_view_id===row?.id:id===this.#builtIns[0].id);
    return !!own.set&&(own.id?own.id===row?.id:this.#standing(this.#kept.first||this.#builtIns[0].id)===id);}
  async setDefault(scope:'personal'|'department',on=true):Promise<void>{
    const t=this.#tab(this.#open)!,phone=scope==='personal'&&phoneQuery.matches;
    if(on&&scope==='department'&&(t.row?t.meta.scope!=='department':t.meta.id!==this.#builtIns[0].id))return notify('Share this view with everyone first, then make it the department default.','warning') as void;
    const r=await this.#sending<{defaults:TableViewDefaults}>('table_view.set_default',{table_key:KEY[this.page],scope,...(phone?{screen:'phone'}:{}),...(on?{view_id:t.row?.id??null,...(scope==='personal'&&!t.row?{built_in_view:t.meta.id}:{})}:{clear:true})});
    this.#defaults=r.defaults;if(scope==='personal'){this.#kept.first=on&&!t.row?t.meta.id:'';this.#keep();}
    this.#say('tabs');notify(!on?'Default cleared.':scope==='personal'?`${t.meta.name} opens first for you.`:`${t.meta.name} opens first for everyone without a default of their own.`);}
  /** Whether this person has a default of their own for this screen size, which can be cleared for the department's. */
  get ownDefaultSet():boolean{return !!ownDefault(this.#defaults).set;}
  /** The view's address: its page with this view open, on the draft it shows now. */
  link():string{const [base,route='']=location.href.split('#'),[path,query='']=route.split('?'),asked=new URLSearchParams(query),draft=asked.get('edit');
    // The Schedule names its view in the path, with the day and the draft or published version it shows.
    if(this.page==='schedule'){const day=/\/(\d{4}-\d{2}-\d{2})$/.exec(path)?.[1],keep=new URLSearchParams();for(const k of ['edit','source'])if(asked.get(k))keep.set(k,asked.get(k)!);
      return `${base}#schedule/v.${encodeURIComponent(this.#open)}${day?'/'+day:''}${keep.size?'?'+keep:''}`;}
    return `${base}#${path}?${draft?`edit=${encodeURIComponent(draft)}&`:''}view=${encodeURIComponent(this.#open)}`;}

  /** The saved views read again; the one on screen keeps what it shows until it is chosen again. */
  async refresh(fresh=false):Promise<void>{
    try{let list,had:number;do{had=this.#answers;list=await fetchViewList<Definition>(KEY[this.page],fresh);}while(had!==this.#answers);
      this.#defaults=list.defaults;this.#arrange(list.defaults.tabs);this.#take(list.views);this.error=null;this.#listed=true;if(this.#kept.unsent.length&&!this.#wait)this.#arranged();}
    catch(e){this.error=e;}
    this.#say('tabs');}
  /** Asked again when the tabs are opened: a colleague may have shared or changed one. */
  async look():Promise<void>{const had=this.#answers;try{const views=await viewsNow<Definition>(KEY[this.page]);if(had!==this.#answers)return;this.#take(views);this.#say('tabs');}catch{/* the list known stays */}}

  async #load(asked:string){await this.refresh();if(asked&&!this.error&&!this.#tab(this.#standing(asked)))await this.refresh(true);
    const own=ownDefault(this.#defaults),d=this.#defaults,has=(id:string)=>!!id&&!!this.#tab(id);
    const standard=own.set?own.id||this.#kept.first||this.#builtIns[0].id:d.department_set?d.department_view_id||this.#builtIns[0].id:'';
    // The address first, then what this visit left open, then the default, then the first tab.
    const id=[asked,visited.has(this.page)?this.#kept.open:'',standard,this.#kept.open].map(x=>this.#standing(x)).find(has)||this.#tabs[0].meta.id;
    visited.add(this.page);this.#open=this.#kept.open=id;this.#view=this.#shown(id);this.#keep();this.#say('tabs');this.#say('view');}
  #take(views:Saved[]){const was=canonical(this.#view),open=this.#tab(this.#open);
    const gone=!!open?.row&&!views.some(v=>v.id===open.meta.id),back=gone&&!this.isDirty(open!.meta.id)?open!.extra.replaces:'';
    // One that stood in for a built-in view gives the place back to it (its save was undone).
    if(back&&this.#builtIns.some(b=>b.id===back)){this.#rows=keepShown(views,this.#rows,'');this.#swap(open!.meta.id,back);this.#build();this.#open='';this.open(back);return;}
    // The open view was deleted elsewhere: what is on screen stays, under its name, until another is chosen.
    if(open&&gone)this.#ghost={extra:open.extra,view:this.#view,meta:{...open.meta,gone:true,locked:false,canEdit:true}};
    for(const r of this.#rows)if(r!==open?.row&&!views.some(v=>v.id===r.id)){const from=this.#tab(r.id)?.extra.replaces;if(from)this.#swap(r.id,from);}
    this.#rows=keepShown(views,this.#rows,this.#open);this.#build();
    // Saved over in another window: the changes made here go to the view that now stands there, which is opened.
    for(const id of Object.keys(this.#kept.drafts)){const to=this.#standing(id);if(to!==id){this.#kept.drafts[to]??=this.#kept.drafts[id];delete this.#kept.drafts[id];}}
    if(!this.#tab(this.#open)){const to=this.#tab(this.#standing(this.#open))||this.#tabs[0];
      if(!this.#listed){this.#open=to.meta.id;this.#view=this.#shown(to.meta.id);return;}  // #load chooses the view
      this.#open='';this.open(to.meta.id);return;}
    // Changed by somebody else: it stays on screen as it was, until it is chosen again.
    if(this.#tab(this.#open)!.row?.latest)return;
    this.#view=this.#shown(this.#open);if(canonical(this.#view)!==was)this.#say('view');}
  #plain():V{return (this.page==='schedule'?scheduleDefaults():rulesDefaults()) as V;}
  /** The saved view that stands in a built-in one's place, for links and defaults that name the built-in. */
  #standing(id:string){return this.#tab(id)?id:this.#tabs.find(t=>t.extra.replaces===id)?.meta.id||id;}
  #tab(id:string){return this.#tabs.find(t=>t.meta.id===id);}
  #shown(id:string):V{const d=this.#kept.drafts[id];return d?withDefaults(this.#plain(),d as unknown as Record<string,unknown>):structuredClone(this.#tab(id)!.view);}
  /** The tabs from the built-in and saved views, in this person's order. */
  #build(){const extras=this.#kept.extras,read=new Map(this.#rows.map(r=>{const x=extraOf(this.page,r.definition);if(r.scope==='department')delete x.replaces;return [r.id,x];})),stood=new Set([...read.values()].map(x=>x.replaces).filter(Boolean));
    const tabs:Tab<V>[]=this.#builtIns.filter(b=>!stood.has(b.id)).map(b=>({view:b.view,extra:{},meta:{id:b.id,name:b.name,icon:extras[b.id]?.icon||b.icon,scope:'department',locked:!!extras[b.id]?.locked,canEdit:true,builtin:true}}));
    for(const r of this.#rows){const x=read.get(r.id)!,own=r.can_edit===false?extras[r.id]:undefined,view=fromSaved(this.page,r.definition,x) as V;
      const tab:Tab<V>={row:r,view,extra:x,meta:{id:r.id,name:r.name,icon:own?.icon||x.icon||layoutIcon(view),scope:r.scope==='department'?'department':'personal',locked:own?.locked??!!x.locked,canEdit:r.can_edit!==false,builtin:false,revision:r.revision,changed:!!r.latest}};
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
  /** What a save of this tab is laid over once its turn has come: as it was when asked for, or as saves made here left it since.
   *  A list read meanwhile may have brought somebody else's change, which nobody here has seen. */
  #rowNow(t:Tab<V>):Saved{const row=this.#tab(t.meta.id)?.row||t.row!;
    if(row.revision!==t.row!.revision&&newestView(row.id)?.revision!==row.revision)throw new ApiError('STALE_REVISION',changedWords(row.name),409);
    return row;}
  #changedByOthers(t:Tab<V>){if(!t.row?.latest)return false;notify(changedWords(t.meta.name),'warning');return true;}
  /** A save of its own: the reply updates the tabs, so its announcement does not read them again. Any other save's does, an
   *  Undo during this one included. */
  async #sending<T>(kind:string,payload:Record<string,unknown>,id?:string,revision?:number):Promise<T>{const own={kind};this.#own.push(own);
    try{const r=await ownErrors(()=>command<T>(kind,payload,id,revision));this.#answers++;return r;}
    // Changed or deleted elsewhere: the tabs say so, and offer what can still be done.
    catch(e){if(!(id&&e instanceof ApiError&&(e.status===404||e.status===409)))throw e;
      await this.refresh(true);const t=this.#tab(id);throw t?.meta.gone||t?.row?.latest?new ApiError(e.code,t.meta.gone?goneWords(t.meta.name):changedWords(t.meta.name),e.status,e.details):e;}
    finally{this.#own=this.#own.filter(x=>x!==own);}}
  async #create(name:string,shared:boolean,view:V,extra:WbExtra,after='',from=this.#open){
    const saved=toSaved(this.page,view),r=await this.#sending<{view:Saved}>('table_view.create',{table_key:KEY[this.page],name,definition:withExtra(this.page,saved.definition,{...extra,...saved.extra}),...(shared?{scope:'department'}:{})});
    this.#rows=[...this.#rows.filter(x=>x.id!==r.view.id),r.view];
    if(extra.replaces){const draft=this.#kept.drafts[extra.replaces];delete this.#kept.drafts[extra.replaces];this.#swap(extra.replaces,r.view.id);
      // Only renamed or shared: what was not saved stays so.
      if(draft&&draft!==view)this.#kept.drafts[r.view.id]=draft;}
    this.#build();if(after)this.#kept.order=this.#tabs.map(t=>t.meta.id).filter(x=>x!==r.view.id).flatMap(x=>x===after?[x,r.view.id]:[x]);
    // Another tab opened meanwhile stays open.
    if(this.#open===from){this.#open='';this.open(r.view.id);}else{this.#keep();this.#say('tabs');}
    if(after)this.#arranged('order');}
  /** `view`: what to save, else the view as it is saved when this save's turn comes. */
  #update(asked:Tab<V>,change:{name?:string;scope?:'personal'|'department'},view?:V,mark:Partial<WbExtra>={}):Promise<void>{return inTurn(asked.meta.id,async()=>{
    const t=this.#tab(asked.meta.id)||asked,row=this.#rowNow(asked),saved=toSaved(this.page,view||t.view),was=row.definition,definition=withExtra(this.page,saved.definition,{...t.extra,...mark,...saved.extra});
    // What no option of the new page holds stays as it was saved: print settings, and the sort of the layouts beside a List.
    const {planner}=definition,old=was.planner,list=planner?.mode==='list'&&old?.mode==='list'&&!((view||t.view) as unknown as {sort:unknown[]}).sort.length;
    const r=await this.#sending<{view:Saved}>('table_view.update',{table_key:KEY[this.page],name:row.name,...change,definition:{...definition,...(list?{planner:{...planner,sort_by:old.sort_by,group_sort:old.group_sort}}:{}),...(was.print?{print:was.print}:{})}},row.id,row.revision);
    this.#rows=this.#rows.map(x=>x.id===r.view.id?r.view:x);this.#build();this.#view=this.#shown(this.#open);this.#keep();this.#say('tabs');});}
  // ---- the arrangement of the tabs, one for this account
  /** What was arranged here alone is sent: another window's changes to the rest stay. */
  #tabsNow(sent:readonly (keyof ViewTabs)[]):ViewTabs{const k=this.#kept,known=new Set(this.#tabs.map(t=>t.meta.id)),ids=(l:string[])=>l.filter(x=>known.has(x)).slice(0,100);
    return {...(sent.includes('order')?{order:ids(k.order)}:{}),...(sent.includes('hidden')?{hidden:ids(k.hidden)}:{}),...(sent.includes('style')?{style:k.style}:{})};}
  /** Several moves in a row are saved once. Nothing is sent before the saved views are read: their tabs would be lost. */
  #arranged(...what:(keyof ViewTabs)[]){this.#kept.unsent=[...new Set([...this.#kept.unsent,...what])];this.#keep();if(!this.#listed)return;
    this.#session=sessionKey();clearTimeout(this.#wait);this.#wait=window.setTimeout(()=>void this.#sendTabs(),800);}
  /** One save at a time, each with the arrangement as it is when its turn comes: the server keeps what arrives last. */
  #sendTabs():Promise<void>{this.#wait=0;if(this.#queued)return Promise.resolve();
    this.#queued=true;const turn=(tabSaves.get(this.page)||Promise.resolve()).then(()=>this.#sendNow());tabSaves.set(this.page,turn);return turn;}
  async #sendNow():Promise<void>{this.#queued=false;const sent=this.#kept.unsent,tabs=this.#tabsNow(sent);if(this.#over()||!sent.length)return;
    // Arranged again meanwhile: that is sent by its own turn.
    const newer=()=>this.#over()||!!this.#wait||this.#queued;
    try{const r=await this.#sending<{defaults:TableViewDefaults}>('table_view.set_tabs',{table_key:KEY[this.page],tabs});this.#defaults=r.defaults;
      if(!newer()){this.#kept.unsent=[];this.#keep();}}
    catch(e){if(newer()||sessionChanged(e))return;
      // Refused for what it says, it would be refused on every visit: back to how the tabs were saved.
      if(e instanceof ApiError&&e.status>=400&&e.status<500&&!NOT_NOW.has(e.status)){this.#kept.unsent=[];this.#arrange(this.#defaults.tabs||{order:[],hidden:[],style:'both'});
        this.#build();this.#keep();this.#say('tabs');notify('Your tabs could not be saved, so they are back as they were.','warning');return;}
      // It stays arranged in this browser, and is sent again when the views are next read.
      notify('Your tabs are not saved yet. They stay as they are on this device, and are saved when you next open this page.','warning');}}
  /** Its session has ended, or somebody else may be signed in since: nothing is sent or said, whoever closed this store and in
   *  whatever order. The same person's tabs stay arranged and unsent: they go when the page is read again, or with the next move. */
  #over(){return this.#session!==sessionKey()||this.#session===ended;}
  /** The account's arrangement, except for what was arranged here and is still to be sent. */
  #arrange(tabs:ViewTabs|null|undefined){if(!tabs)return;const own=this.#kept.unsent,k=this.#kept;
    if(!own.includes('order'))k.order=[...tabs.order||[]];if(!own.includes('hidden'))k.hidden=[...tabs.hidden||[]];if(!own.includes('style'))k.style=tabs.style||'both';k.first=(phoneQuery.matches?tabs.phone_first:tabs.first)||'';}
}
/** Refused for the moment, whatever was sent: signed out, too slow, something else in the way, too many at once. */
const NOT_NOW=new Set([401,408,409,429]);
/** The newest save of each page's tabs: a page left and opened again waits for the save it left behind. */
const tabSaves=new Map<Page,Promise<void>>();onSessionReset(()=>tabSaves.clear());
/** The session the server has ended. Until somebody signs in again it is still the one the page has, and whoever that is gets another. */
let ended=-1;if(typeof window!=='undefined')window.addEventListener('session-expired',()=>{ended=sessionKey();});
/** Pages opened in this visit: a return shows the view that was left open, a first visit the default. */
const visited=new Set<Page>();onSessionReset(()=>visited.clear());
/** `asked`: the view the address names. `planner`: whether this person plans drafts (some built-in views need it). */
export const scheduleStore=(o:{planner:boolean;asked?:string;services?:readonly {id:string;name:string}[];overtime?:string})=>new ViewStore<ScheduleView>('schedule',scheduleBuiltIns(o.planner,o.services,o.overtime),o.asked);
export const rulesStore=(o:{asked?:string}={})=>new ViewStore<RulesView>('rules',rulesBuiltIns(),o.asked);
