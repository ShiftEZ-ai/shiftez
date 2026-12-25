/** The open view of the new Schedule's tabs and the page's own state, kept as one. The page's renderers, menus and saves
 *  read and change its state as they always did; before each draw whichever side changed is carried to the other. */
import {canonical,fromSaved,toSaved,type ScheduleView} from './wb_view.js';
import {collapsed} from './planner_week.js';
import type {ViewStore} from './wb_store.js';
import type {TableViewDefinition} from './generated.js';

type Definition=Partial<TableViewDefinition>;
export interface PageState{
  /** The page's state as a saved view's. */read:()=>Definition;
  /** Shows a view. `id`: the saved view it is ('' for one that came with the product). `first`: the page's address wins. */
  show:(definition:Definition,id:string,first:boolean)=>void}

type Values=Record<string,unknown>;
/** `view` with each option that differs between two readings of the page; what the page cannot say stays as it is. */
export function carry(view:ScheduleView,before:ScheduleView,after:ScheduleView):ScheduleView{
  const out=structuredClone(view) as unknown as Values,a=before as unknown as Values,b=after as unknown as Values;
  for(const k of Object.keys(b)){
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
export class PageView{
  #page:PageState;#store:ViewStore<ScheduleView>;#read='';#shown='';#busy=false;
  constructor(store:ViewStore<ScheduleView>,page:PageState,redraw:()=>void){this.#store=store;this.#page=page;
    store.on(what=>{if(what==='view'&&!this.#busy)redraw();});}
  get store(){return this.#store;}
  get view(){return this.#store.view;}
  /** Before a draw. `address`: what the page's address asks for beside the view, on its first draw. */
  settle(first=false,address?:()=>void){
    if(first){this.#show(true);if(address){address();this.keep();}return;}
    this.keep();if(canonical(this.view)!==this.#shown)this.#show(false);
  }
  /** What the page's own controls changed goes to the view (a tab then shows its unsaved change). */
  keep(){
    const now=canonical(this.#page.read());if(!this.#read||now===this.#read)return;
    const before=fromSaved('schedule',JSON.parse(this.#read) as Definition),after=fromSaved('schedule',JSON.parse(now) as Definition),next=carry(this.view,before,after);
    // An address or a link that asks for another layout opens the tab that has it, and leaves the one open as it is.
    const tab=next.layout!==this.view.layout?this.#store.find(v=>v.layout===next.layout):'';
    if(tab){this.#busy=true;
      // What the link shows beside the layout (a comparison with another draft, only one's own duties) comes along.
      try{this.#store.open(tab);const view=carry(this.view,{...before,layout:after.layout},after);this.#store.change(v=>{v.layers=view.layers;},{showing:true});}finally{this.#busy=false;}
      this.#show(false);return;}
    // A group opened or closed by hand changes nothing the view decides: a locked one allows it.
    const showing=canonical({...next,flipped:this.view.flipped})===canonical(this.view);
    this.#busy=true;let kept=false;try{kept=this.#store.change(v=>{Object.assign(v,next);},{showing});}finally{this.#busy=false;}
    // A locked view stays as it is: the page goes back to it.
    if(kept){this.#read=now;this.#shown=canonical(this.view);}else this.#show(false);
  }
  /** A change that is on screen already (an edge that was dragged): kept with the view, nothing drawn again. */
  quietly(edit:(view:ScheduleView)=>void){const shown=canonical(this.view)===this.#shown;
    this.#busy=true;try{this.#store.change(edit,{showing:true});}finally{this.#busy=false;}if(shown)this.#shown=canonical(this.view);}
  /** The groups drawn closed, by the view's rule; opened or closed from here on, each is a change by hand. */
  fold(shut:readonly string[]){collapsed.clear();for(const g of shut)collapsed.add(g);this.#read=canonical(this.#page.read());}
  #show(first:boolean){const m=this.#store.meta;this.#page.show(toSaved('schedule',this.view).definition,m.builtin?'':m.id,first);
    this.#read=canonical(this.#page.read());this.#shown=canonical(this.view);}
}
