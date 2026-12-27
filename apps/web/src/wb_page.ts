/** The open view of the new Schedule's tabs and the page's own state, kept as one. The page's renderers, menus and saves
 *  read and change its state as they always did; before each draw whichever side changed is carried to the other. */
import {canonical,extraOf,fromSaved,ownLayout,toSaved,type ScheduleView} from './wb_view.js';
import {collapsed} from './planner_week.js';
import type {ViewStore} from './wb_store.js';
import {unhide} from './wb_tabs.js';
import type {TableViewDefinition} from './generated.js';

type Definition=Partial<TableViewDefinition>;
export interface PageState{
  /** The page's state as a saved view's. */read:()=>Definition;
  /** Shows a view. `id`: the saved view it is ('' for one that came with the product). `first`: the page's address wins. */
  show:(definition:Definition,id:string,first:boolean)=>void;
  /** The saved view that is open, when what is shown stays as it is: its address and print settings are that view's. */
  opened:(id:string)=>void}

type Values=Record<string,unknown>;
/** `view` with each option that differs between two readings of the page; what the page cannot say stays as it is. */
export function carry(view:ScheduleView,before:ScheduleView,after:ScheduleView):ScheduleView{
  const out=structuredClone(view) as unknown as Values,a=before as unknown as Values,b=after as unknown as Values;
  for(const k of Object.keys(b)){
    if(k==='search'||k==='searchOptions')continue;  // the tab's own: a draw begun before it was typed must not take it back
    if(canonical(a[k])===canonical(b[k]))continue;
    // Groups opened or closed by hand are the ones that differ from the view's own rule, whichever that is.
    if(k==='flipped'){const was=new Set(before.flipped),now=new Set(after.flipped),own=new Set(view.flipped);
      for(const g of new Set([...was,...now]))if(was.has(g)!==now.has(g)){if(own.has(g))own.delete(g);else own.add(g);}
      out[k]=[...own];continue;}
    // One part of an option (a width, a layer) never takes its others along.
    const x=a[k],y=b[k],plain=(v:unknown):v is Values=>!!v&&typeof v==='object'&&!Array.isArray(v);
    if(plain(x)&&plain(y)&&plain(out[k])){const own=out[k] as Values;for(const p of new Set([...Object.keys(x),...Object.keys(y)]))if(canonical(x[p])!==canonical(y[p]))own[p]=structuredClone(y[p]);}
    else out[k]=structuredClone(y);
  }
  return out as unknown as ScheduleView;
}
/** What an export draws: `start`, the view it was made from, with what the page changed since (`before` to `after`). */
export function paperView(start:ScheduleView,before:ScheduleView,after:ScheduleView):ScheduleView{
  const out=carry(start,before,after);out.flipped=[...start.flipped];
  // Group images clear the search for themselves (app.ts): the paper follows the page there.
  if(before.search!==after.search)Object.assign(out,{search:after.search,searchOptions:after.searchOptions});
  // Another layout has the page's own rows, columns and cells; those the view was left with belong to the one before.
  if(after.layout!==before.layout)Object.assign(out,{rows:after.rows,columns:after.columns,cells:after.cells});
  if(start.hiddenGroups.length&&out.group!==start.group){
    // The List draws no groups: those the view hides stay out of it. Groups of another kind have none hidden.
    if(out.layout==='list')Object.assign(out,{group:start.group,then:start.then});else out.hiddenGroups=[];}
  return out;
}
export class PageView{
  // Busy until its first draw settles it: that draw waits for the view to open, and shows it.
  #page:PageState;readonly redraw:()=>void;#store:ViewStore<ScheduleView>;#read='';#shown='';#busy=true;#paper:{start:ScheduleView;read:ScheduleView;view:ScheduleView}|null=null;
  constructor(store:ViewStore<ScheduleView>,page:PageState,redraw:()=>void){this.#store=store;this.#page=page;this.redraw=redraw;
    store.on(what=>{if(what==='view'&&!this.#busy)redraw();});}
  get store(){return this.#store;}
  /** The view that is drawn: the open tab's, or an export's own. */
  get view(){return this.#paper?.view||this.#store.view;}
  /** An export draws from here on, never the tab: from the open view, or a saved one (`saved`, on the page already), and
   *  what the page's state then becomes. `whole`: nothing hidden or closed. The tab keeps its view, changes and range. */
  lend(saved?:Definition|null,whole=false){const start=structuredClone(saved?fromSaved('schedule',saved,extraOf('schedule',saved)):this.#store.view);
    if(whole)Object.assign(start,{status:[],hiddenGroups:[],open:'all',flipped:[]});
    this.#paper={start,read:this.#now(),view:start};}
  /** The export is over, and the page's state is the tab's again. */
  giveBack(){this.#paper=null;this.#read=canonical(this.#page.read());}
  #now(){return fromSaved('schedule',structuredClone(this.#page.read()));}
  /** The drawn view as one line for each person, which is what a data file holds; null when it has no people by day. */
  people():Definition|null{const v=this.view;return v.layout==='people'&&v.columns==='day'&&v.cells!=='counts'?toSaved('schedule',{...v,cells:'names'}).definition:null;}
  /** Before a draw. `address`: what the page's address asks for beside the view, on its first draw. `link`: the address
   *  names a person, a clinic, a place, a duty type or a session; `reveal`: nothing else the view hides may hide it. */
  settle(first=false,address?:()=>void,link:{reveal:boolean}|null=null,cleared=false){
    const p=this.#paper;if(p){p.view=paperView(p.start,p.read,this.#now());return;}
    if(first){this.#busy=false;this.#show(true);address?.();}
    this.keep(!!link);
    // The search belongs to the tab (carry): an address that names no saved view clears it here.
    if(cleared)this.quietly(v=>{v.search='';v.searchOptions=null;});
    if(link?.reveal)this.quietly(v=>{const {filter}=v;unhide(v);v.filter=filter;},true);
    // Two views may look the same: which of them is open is said also when nothing has to be drawn.
    if(canonical(this.view)!==this.#shown)this.#show(first||!!link);else this.#page.opened(this.#id());
  }
  /** Opens the view an address names, with what else the address asks for; what the page held for the address before is
   *  no change to either view. */
  async visit(id:string,address:()=>void,link:{reveal:boolean}|null){
    this.#busy=true;try{await this.#store.reach(id);}finally{this.#busy=false;}
    this.settle(true,address,link);
  }
  /** A change the page has kept and drawn itself (a dragged width, a List column): the view has it at once. A locked view
   *  stays as it is, and is drawn so. */
  note(){const now=canonical(this.#page.read());this.keep();if(canonical(this.#page.read())!==now)this.redraw();}
  /** What the page's own controls changed goes to the view (a tab then shows its unsaved change). */
  keep(link=false){
    if(this.#paper)return;
    const now=canonical(this.#page.read());if(!this.#read||now===this.#read)return;
    const before=fromSaved('schedule',JSON.parse(this.#read) as Definition),after=fromSaved('schedule',JSON.parse(now) as Definition),next=carry(this.view,before,after);
    // An address or a link that asks for another layout opens the tab that was saved with it, or one that shows it now,
    // and leaves the one open as it is. A tab turned to another layout since goes back to its own.
    const has=(v:ScheduleView)=>v.layout===next.layout,tab=has(this.view)?'':this.#store.find(has,true)||this.#store.find(has);
    if(tab){this.#busy=true;
      // What the link shows beside the layout (a comparison with another draft, only one's own duties) comes along.
      try{this.#store.open(tab);const view=carry(this.view,{...before,layout:after.layout},after);
        this.#store.change(v=>{if(!has(v))ownLayout(v,this.#store.saved);v.layers=view.layers;if(link)v.filter=after.filter;},{showing:true});}finally{this.#busy=false;}
      this.#show(false);return;}
    // A group opened or closed by hand changes nothing the view decides: a locked one allows it.
    const showing=link||canonical({...next,flipped:this.view.flipped})===canonical(this.view);
    this.#busy=true;let kept=false;try{kept=this.#store.change(v=>{Object.assign(v,next);},{showing});}finally{this.#busy=false;}
    // A locked view stays as it is: the page goes back to it.
    // The page may have lost the search the tab still has: then the tab is shown again, never a full list under a typed word.
    const same=canonical([after.search,after.searchOptions])===canonical([this.view.search,this.view.searchOptions]);
    if(kept){this.#read=now;this.#shown=same?canonical(this.view):'';}else this.#show(false);
  }
  /** A change that is on screen already (an edge that was dragged): kept with the view, nothing drawn again. `redrawn`:
   *  not yet on screen, and the draw under way shows it. */
  quietly(edit:(view:ScheduleView)=>void,redrawn=false){const shown=canonical(this.view)===this.#shown;
    this.#busy=true;try{this.#store.change(edit,{showing:true});}finally{this.#busy=false;}if(shown&&!redrawn)this.#shown=canonical(this.view);}
  /** The groups drawn closed, by the view's rule; opened or closed from here on, each is a change by hand. */
  fold(shut:readonly string[]){collapsed.clear();for(const g of shut)collapsed.add(g);this.#read=canonical(this.#page.read());}
  /** A view deleted elsewhere stays on screen, but has no address and keeps nothing any more. */
  #id(){const m=this.#store.meta;return m.builtin||m.gone?'':m.id;}
  #show(first:boolean){this.#page.show(toSaved('schedule',this.view).definition,this.#id(),first);
    this.#read=canonical(this.#page.read());this.#shown=canonical(this.view);}
}
