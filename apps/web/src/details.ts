/** The details panel: anything named on a screen (a person, a session, a day, a clinic, a duty type, a place, a rank, a
 *  programme, a cohort, a rotation type, a skill, a tag, a rule or one of its lines) opens here, with what belongs to it
 *  in named tabs, and everything inside opens the same way. It is one docked panel (side_panel.ts dockPanel): one slot
 *  per page, the unsaved-changes guard, "‹ Back to <it>", ↑ ↓ through the list it came from, the shared width.
 *  This file is the frame and the way in; what each kind shows is registered by details_records.ts, and a kind with a
 *  panel of its own (a person, a session, a rule) by app.ts. A screen needs only openDetails, detailsChip and
 *  setDetailsSource, so it never imports what the panel draws. */
import {alive,keepFocus,keepSections,bidi,button,el,icon,iconButton,notify,plural,tabs,type Child,type IconName} from './dom.js';
import {dockPanel,dockItem,dockKey,type PanelPosition} from './side_panel.js';
import {describePerson,personName} from './person_label.js';
import {skeleton} from './loading.js';
import {onSessionReset} from './api.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';

/** Each kind's one word, its plural and its mark. */
export const DETAILS_KINDS={
  person:['Person','people','people'],session:['Session','sessions','calendar'],day:['Day','days','calendar'],
  clinic:['Clinic','clinics','home'],duty:['Duty type','duty types','clock'],place:['Location','locations','pin'],
  rank:['Rank','ranks','star'],programme:['Programme','programmes','book'],cohort:['Cohort','cohorts','team'],
  rotation:['Rotation type','rotation types','route'],skill:['Skill','skills','shield'],tag:['Tag','tags','bookmark'],
  rule:['Rule','rules','rules'],line:['Rule line','rule lines','rules'],
} as const satisfies Record<string,readonly [string,string,IconName]>;
export type DetailsKind=keyof typeof DETAILS_KINDS;
/** `id`: the record's id; a day is "YYYY-MM-DD"; a rule line is "ruleId/lineId". */
export type DetailsRef={kind:DetailsKind;id:string;tab?:string};
export type DetailsOptions={
  /** The ids of the list it was opened from, in the order the screen shows them: ↑ ↓ follow it. */siblings?:readonly string[];
  /** Drawn again with fresh data, not opened. */refresh?:boolean};

const peopleIndex=new WeakMap<Row[],Map<string,Row>>();
function personIn(ctx:Context,id:string):Row|undefined{
  const list=(ctx.catalogues.people||[]) as Row[];
  let byId=peopleIndex.get(list);
  if(!byId){byId=new Map<string,Row>();for(const p of list)byId.set(String(p.id),p);peopleIndex.set(list,byId);}
  return byId.get(id);
}
/** A person's name in a panel: from this reader's lists, else the name that came with the sessions it is about (staff hold
 *  no lists); nobody the page itself does not name. */
export const nameIn=(ctx:Context,id:string)=>personName(id,personIn(ctx,id)?.display_name);

/** The sessions a screen shows, registered once per draw: the panel's counts and lists are about these days. `ctx` also
 *  names people and places a reader without lists only knows from the schedule itself. */
export type DetailsSource={ctx:Context;shifts:readonly Row[];/** First and last day covered. */from:string;to:string;
  /** The whole draft (kept by the page, or read when asked): a record's own counts and calendar are about all of it, a day's about that day. */
  whole?:(()=>Promise<Pick<DetailsSource,'shifts'|'from'|'to'|'checks'>>)|null;
  /** The rota being planned, for what was asked for and edited on its days. */draft?:{id:string;wishes:readonly Row[]}|null;
  /** The rota's last check, where this reader may see it. */checks?:Row|{coverage?:readonly object[];findings?:readonly object[]}|null;
  /** The lists behind the availability read (scheduleLeave). */revisions?:{current_input_revision:number;current_availability_revision:number}};
let source:DetailsSource|null=null;
export const setDetailsSource=(next:DetailsSource|null)=>{source=next;if(next)loadStyle();};
export const detailsSource=()=>source;
onSessionReset(()=>{source=null;last=null;});

export type DetailsTab={key:string;label:string;/** 0 or absent: no number beside the name. */count?:number|Promise<number>;build:()=>Node};
export type DetailsBody={tabs:DetailsTab[];foot?:(HTMLElement|null|undefined|false)[]};
export type DetailsView={title:string;sub?:Child;lead?:{icon?:IconName;hue?:string};
  /** ↑ ↓ when the screen gave no list of its own. */siblings?:readonly string[];
  load:()=>DetailsBody|Promise<DetailsBody>};
type Provider={/** Null: this reader has no such record. */view:(id:string)=>DetailsView|null}|{/** A kind with its own panel. */open:(ref:DetailsRef,o:DetailsOptions)=>unknown}
  |{/** A kind whose module is read when the first one opens, and then registers itself (a page's start stays small). */later:()=>Promise<unknown>;can:(id:string)=>boolean};
const providers=new Map<DetailsKind,Provider>();
export const provideDetails=(kind:DetailsKind,provider:Provider)=>{providers.set(kind,provider);};
/** Whether this thing opens for this reader: a name that does not is plain text, never a dead button. */
export function canOpenDetails(ref:DetailsRef):boolean{const p=providers.get(ref.kind);return !!p&&('open' in p||('later' in p?p.can(ref.id):!!p.view(ref.id)));}

const KEY='details',keyOf=(ref:DetailsRef)=>`${ref.kind}:${ref.id}`;
const isKind=(k:string):k is DetailsKind=>Object.hasOwn(DETAILS_KINDS,k);
/** "clinic:<id>" or "clinic:<id>:people" (an address, a data-details mark); null when it names no kind. */
export function parseDetails(text:string|null|undefined):DetailsRef|null{
  const [kind,id,tab]=String(text||'').split(':');
  return id&&isKind(kind)?{kind,id,...(tab?{tab}:{})}:null;
}
/** The address that opens this page with this panel on it. */
export function detailsLink(ref:DetailsRef,at=location.href):string{
  const [page,hash='']=at.split('#'),[route,query='']=hash.split('?'),q=new URLSearchParams(query);
  q.set('details',keyOf(ref)+(ref.tab?':'+ref.tab:''));
  return `${page}#${route}?${q}`;
}

/** The panel's own stylesheet, beside this module in the versioned bundle: read once, with the first screen that can open it. */
function loadStyle(){
  const href=new URL('./details.css',import.meta.url).href;
  if(![...document.querySelectorAll<HTMLLinkElement>('link[rel=stylesheet]')].some(l=>l.href===href))document.head.append(el('link',{rel:'stylesheet',href}));
}
/** What the panel last showed, kept on screen while a live update reads again. */
let last:{key:string;content:DetailsBody}|null=null;
/** What is open now and how it was opened, for a redraw with fresh data. */
let shown:{ref:DetailsRef;o:DetailsOptions}|null=null;

/** Open one thing. Inside the panel it goes on top, with a way back; from the page it replaces what was open. */
export function openDetails(ref:DetailsRef,o:DetailsOptions={}):boolean{
  const provider=providers.get(ref.kind);if(!provider)return false;
  if('open' in provider){provider.open(ref,o);return true;}
  const gone=()=>{if(!o.refresh)notify('That is no longer available. Refresh to see what changed.','warning');return false;};
  if('later' in provider){
    if(!provider.can(ref.id))return gone();
    const page=()=>location.hash.split('?')[0],from=page();
    provider.later().then(()=>{if(page()===from)openDetails(ref,o);},()=>notify('This could not be opened. Check your connection and try again.','error'));
    return true;
  }
  const view=provider.view(ref.id);if(!view)return gone();
  loadStyle();
  const [word,,glyph]=DETAILS_KINDS[ref.kind],list=o.siblings?.includes(ref.id)?o.siblings:view.siblings||[],index=list.indexOf(ref.id);
  const position:PanelPosition|undefined=index>=0&&list.length>1?{index,total:list.length,noun:word.toLowerCase(),go:i=>openDetails({kind:ref.kind,id:list[i],tab:state.tab},{siblings:list})}:undefined;
  // The open tab outlives a redraw and Back, which build the same panel again.
  const state={tab:ref.tab||''},now={ref:{...ref},o};
  dockPanel({key:'details',item:keyOf(ref),className:'details-panel',width:440,title:view.title,position,refresh:o.refresh,
// "Clinic 2 of 7" above the title already says the kind.
    sub:position&&!view.sub?undefined:el('span',{class:'det-sub'},el('span',{class:`det-lead${view.lead?.hue?' duty-'+view.lead.hue:''}`,'aria-hidden':'true'},icon(view.lead?.icon||glyph)),position?null:el('span',{},word),view.sub?el('span',{},view.sub):null),
    mark:`[data-details="${CSS.escape(keyOf(ref))}"]:not(.dock-panel *)`,onClose:()=>{if(shown===now)shown=null;},
    build:({body})=>{
      shown=now;
      const draw=(content:DetailsBody)=>{
        last={key:keyOf(ref),content};
        const items=content.tabs.map(t=>[t.key,t.count?[t.label,' ',tabCount(t.count)]:t.label,t.build] as [string,Child,()=>Node]);
        const link=iconButton('Copy link','copy',async()=>{try{await navigator.clipboard.writeText(detailsLink({...ref,tab:state.tab}));notify('Link copied.');}
          catch{notify('Copying is blocked here.','warning');}},{class:'bare'});
        body.replaceChildren(tabs(`About ${view.title}`,items,state.tab,k=>{state.tab=now.ref.tab=k;},{panelsCls:'tab-panels det-panels'}),
          el('footer',{class:'det-foot'},...(content.foot||[]).filter((n):n is HTMLElement=>!!n),el('span',{class:'grow'}),link));
      };
      const run=()=>{
        const content=view.load();
        if(!(content instanceof Promise)){draw(content);return;}
        // A live update keeps what was there until the new read is in, and the focus on the same control.
        if(o.refresh&&last?.key===keyOf(ref))draw(last.content);else body.replaceChildren(skeleton('lines',`Loading ${view.title}…`));
        content.then(c=>{if(alive(body))keepFocus(body,()=>{const sections=keepSections(body);draw(c);sections(body);});},e=>{if(alive(body))body.replaceChildren(failed(e,run));});
      };
      run();
    }});
  return true;
}
/** A number beside a tab's name; one still being read appears when it is in (none, or a failed read: no number). */
function tabCount(n:number|Promise<number>):HTMLElement{
  const b=el('span',{class:'tab-count'});
  if(typeof n==='number')b.textContent=String(n);
  else{b.hidden=true;n.then(v=>{if(v){b.textContent=String(v);b.hidden=false;}},()=>{});}
  return b;
}
const failed=(e:unknown,retry:()=>void)=>el('div',{class:'det-section'},el('p',{role:'alert'},(e as Error).message),button('Try again',retry,'secondary small'));

/** The open panel again after the page drew fresh data; it closes nothing and moves no focus out of it. */
export function refreshDetails(){
  if(shown&&dockKey()===KEY&&dockItem(KEY)===keyOf(shown.ref))openDetails(shown.ref,{...shown.o,refresh:true});
}

/** A name that opens its details: a chip with its hue and mark, or plain text where there is nothing to open. */
export function detailsChip(ref:DetailsRef,label:string,o:{hue?:string;icon?:IconName|null;siblings?:readonly string[];class?:string;/** A person's name, where the label says more. */name?:string}={}):HTMLElement{
  const cls=['det-chip',o.hue?'duty-'+o.hue:'',o.class||''].filter(Boolean).join(' '),[word]=DETAILS_KINDS[ref.kind];
  const inside=[o.icon===null?null:icon(o.icon||DETAILS_KINDS[ref.kind][2]),bidi(label,{class:'det-name'})];
  if(!canOpenDetails(ref))return el('span',{class:cls,'data-lg-self':''},...inside);
  const b=el('button',{type:'button',class:cls,'data-lg-self':'','data-details':keyOf(ref),'aria-label':`${label}, ${word.toLowerCase()}`},...inside);
  b.addEventListener('click',e=>{e.stopPropagation();openDetails(ref,{siblings:o.siblings});});
  return ref.kind==='person'?describePerson(b,ref.id,personName(ref.id,o.name||label)):b;  // their main facts on hover and focus
}
/** Several chips on wrapped lines: all of them up to `limit`, then one button for the rest. */
export function detailsChips(items:HTMLElement[],noun:[string,string],limit=12):HTMLElement{
  const box=el('div',{class:'det-chips'},...items.slice(0,limit)),rest=items.slice(limit);
  if(rest.length){const more:HTMLElement=button(`Show ${plural(rest.length,...noun)} more`,()=>{more.replaceWith(...rest);rest[0].focus();},'link-button');box.append(more);}
  return box;
}
