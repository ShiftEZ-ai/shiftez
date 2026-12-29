/** The new Rules page: a side list of the rules, the open rule beside it and Which rule applies? on the right; or all of
 *  them as a table or on a week. Rules, drafts, checks, permissions and approvals are today's (rule_catalogue.ts and
 *  rules_tree.ts draw into this page through their `bench`); the open view is a saved view (wb_store.ts). */
import {whenPageMounts,untilLeft,el,button,note,plural,badge,emptyLine,keepFocus,type Child,shownName} from './dom.js';
import {onSessionReset,sessionChanged,sessionKey} from './api.js';
import {ruleCataloguePage,readRuleCatalogue,rulePage,moreActions,ruleHistory,namer,linesOf,draftOf,draftVersion,keepDraft,discardDraft,changedRules,editsRules,WAITING,type Entry,type Issue,type Options,type RuleBench,type RuleHead} from './rule_catalogue.js';
import {restoreRulesScroll,type RuleBenchList,type RuleGroup,type RuleList,type ShownRule,type State} from './rules_tree.js';
import {askFirst,closeDock} from './side_panel.js';
import {writeAddress} from './routes.js';
import {loadStyle} from './wb_switch.js';
import {rulesStore} from './wb_store.js';
import {wbIcon,type WbIcon} from './wb_icons.js';
import {ruleExceptions} from './wb_rules_exceptions.js';
import {ruleIcon,wbButton,linkButton,sameIssues,ownClashes,type RulesDesk} from './wb_rules_model.js';
import {ruleLines,isTable,forgetPlaces,type OpenLines} from './wb_rules_lines.js';
import {whichRule,askedNow,forgetAsked} from './wb_rules_check.js';
import {weekMap,forgetWeek} from './wb_rules_week.js';
import {viewTabs,viewTools,filteredStrip,showAll} from './wb_tabs.js';
import {openSettings,settingsPanel,type SettingsHost} from './wb_settings.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';
import {fetchViews,keepPageState,keptPageState,type SavedView} from './table_view.js';
import {canonical,extraOf,fromSaved,type RulesView} from './wb_view.js';
import type {TableViewDefinition} from './generated.js';

type Store=ReturnType<typeof rulesStore>;
const PRESETS:Partial<Record<RulesView['quick'][number],string>>={safety:'Mandatory safety rules',advisory:'Advisory and cover targets',recent:'Self-approved and recently changed'};
const GROUP={topic:'question',family:'family',strength:'level',state:'state',none:''} as const;
/** The rules with changes not yet proposed, each as its draft. */
type Steps=Map<string,string>;
const STEPS=50;
/** A view's list as this person left it in this browser; it is no part of the view, so nothing asks to be saved. */
type Place=Partial<Pick<State,'open'|'wrap'|'widths'>>&{top?:number};
const PLACES='wb-rules-places';
/** The page as it was left, while this account is signed in: the open view, the rule and what the right side shows. */
const kept:{store:Store|null;session:number;rule:string;side:'check'|'history'|'exceptions';wide:boolean;/** To settle shows every finding, not the first rule's. */every:boolean;/** How far the rule and the side list were scrolled. */top:Record<string,number>;/** Your changes before each step, for Undo, and as they are now. */past:Steps[];now:Steps|null;/** Groups folded or opened here; folding is not a change to the view. */folds:Map<string,boolean>;/** Each view's list, by the view's id. */places:Record<string,Place>;/** The address last read. */link:string}={store:null,session:-1,rule:'',side:'check',wide:false,every:false,top:{},past:[],now:null,folds:new Map(),places:{},link:''};
const forget=()=>{kept.store?.close();kept.store=null;kept.rule='';kept.side='check';kept.wide=false;kept.every=false;kept.top={};kept.past=[];kept.now=null;kept.folds=new Map();kept.places={};forgetPlaces();forgetAsked();forgetWeek();};
onSessionReset(forget);
let off=()=>{},watch:AbortController|undefined;
const narrow=matchMedia('(max-width: 1199px)');

const stateOf=(v:RulesView):State=>{const sort=v.sort.filter(x=>x.key!=='own').map(x=>[x.key,x.dir] as [string,'asc'|'desc']),c=structuredClone(v.columnsShown);
  return {mode:v.mode,q:v.search,search_options:v.searchOptions||undefined,filters:v.mode==='rules'&&v.quick.includes('waiting')?{state:[WAITING]}:{},conditions:structuredClone(v.filter),group:v.mode==='rules'?GROUP[v.group]:v.group==='none'?'':'kind',sort:sort[0]||null,then_sort:sort.slice(1),
    open:[...v.open],wrap:c.wrap||[],hidden:c.hidden||[],order:c.order||[],widths:{...(c.widths||{})},presets:v.quick.flatMap(q=>PRESETS[q]||[]),hiddenGroups:[...v.hiddenGroups]};};
/** The view with its list as it was left. */
const placed=(v:RulesView,id:string):State=>{const {top:_,...left}=kept.places[id]||{};return {...stateOf(v),...structuredClone(left)};};
/** What decides which rows are listed, and in what order: another answer starts at its first row. */
const asks=(v:RulesView)=>canonical([v.search,v.searchOptions,v.filter,v.quick,v.sort,v.group]);
const savePlaces=()=>{if(kept.store)keepPageState(PLACES,kept.places);};
addEventListener('pagehide',savePlaces);

/** Patch a container's children to match `desired` in order, keeping unchanged nodes attached in place. */
function patchChildren(parent:HTMLElement,desired:readonly Node[]){
  if(typeof parent.insertBefore!=='function'){parent.replaceChildren(...desired);return;}
  const keep=new Set(desired);
  for(let n=parent.firstChild;n;){const next=n.nextSibling;if(!keep.has(n))n.remove();n=next;}
  let cur=parent.firstChild;
  for(const node of desired){if(cur===node){cur=cur.nextSibling;continue;}parent.insertBefore(node,cur);}
}
export async function rulesPage(ctx:Context,target:HTMLElement,o:Options){
  const query=new URLSearchParams(location.hash.split('?')[1]||'');
  if(kept.session!==sessionKey()||!kept.store){forget();kept.session=sessionKey();kept.store=rulesStore({asked:query.get('view')||undefined});kept.places=keptPageState<Record<string,Place>>(PLACES)||{};}
  const store=kept.store;
  await Promise.all([loadStyle('workbench.css'),loadStyle('wb_rules.css'),store.ready]);
  // A link to a view opens it once; the page read again keeps the view chosen since.
  const linked=query.get('view');if(linked&&kept.link!==location.hash&&store.meta.id!==linked)store.open(linked);kept.link=location.hash;
  // Links from Home, notices and old bookmarks name a ready view.
  const asked=query.get('status');if(asked==='waiting')store.open('waiting');else if(asked==='attention')store.open('attention');
  off();
  let list:RuleList,state=placed(store.view,store.meta.id),shown:ShownRule[]=[],entry:Entry|null=null,lines:OpenLines|null=null,stamp='',strip:{refresh:()=>void}|null=null,sideBtn:HTMLButtonElement|null=null,groupsNow:RuleGroup[]=[],listener=()=>{},leftPage=()=>{},stopRule=()=>{};
  /** The rule named by the address or chosen here; empty: the first of the list (or, in a table or the findings, none). */
  if(o.parts[0])kept.rule=o.parts[0];else if(store.view.layout!=='ladder'||store.view.mode!=='rules')kept.rule='';
  const nav=el('nav',{class:'wr-nav','aria-label':'Rules'}),main=el('section',{class:'wr-main','aria-label':'Rule'}),side=el('aside',{class:'wr-side','aria-label':'Beside the rule'}),cols=el('div',{class:'wr-cols'}),root=el('div',{class:'wr'});
  const settle=el('button',{type:'button',class:'wr-settle-count'});settle.addEventListener('click',()=>store.open('attention'));

  let findingsVer=-1,settleTotal=-1;
  const findingsCache=new Map<string,Issue[][]>(),clashesCache=new Map<string,ReturnType<typeof ownClashes>>();
  const syncRuleCaches=()=>{const ver=draftVersion();if(ver!==findingsVer){findingsVer=ver;findingsCache.clear();clashesCache.clear();settleTotal=-1;}};
  const findingsFor=(e:Entry)=>{syncRuleCaches();let f=findingsCache.get(e.id);if(!f){const ls=list.lines(e);f=sameIssues(list.issues().filter(x=>x.catalogue_id===e.id),id=>ls.find(l=>l.id===id));findingsCache.set(e.id,f);}return f;};
  const clashesFor=(e:Entry)=>{syncRuleCaches();let c=clashesCache.get(e.id);if(!c)clashesCache.set(e.id,c=ownClashes(list,e));return c;};
  const desk:RulesDesk={view:()=>store.view,list:()=>list,open:(rule,line)=>pick(rule,line),
    matched:e=>{const x=shown.find(r=>r.e.id===e.id);return x?.hit?new Set(x.lines.map(l=>l.line.id)):null;},asked:()=>store.view.side.on?askedNow():null,
    order:e=>{const x=store.view.sort.some(k=>list.lineSorts.includes(k.key))?shown.find(r=>r.e.id===e.id):null;return x?new Map(x.lines.map((l,i)=>[l.line.id,i])):null;},current:()=>entry?.id||'',
    findings:findingsFor};
  /** What a rule has to settle: its findings, and that it does not do what it says. */
  const toSettle=(e:Entry)=>findingsFor(e).length+list.notices(e);
  const settling=()=>{syncRuleCaches();if(settleTotal<0)settleTotal=list.all.reduce((n,e)=>n+findingsFor(e).length,0)+list.notices();return settleTotal;};
  let printing=false;
  const listed=()=>list.captured||printing||!kept.rule&&(store.view.layout==='table'||store.view.layout==='ladder'&&store.view.mode!=='rules');
  const check=o.whichRule?whichRule(ctx,desk,(person,day)=>o.navigate(`schedule/week/${day}?person=${encodeURIComponent(person)}`),()=>{if(list&&store.view.side.on)lines?.refresh();}):null;

  let saved:SavedView<Partial<TableViewDefinition>>[]=[];
  const bench:RuleBenchList={state:()=>state,
    keep:()=>{if(printing||store.meta.id!==ticked)return;const own=stateOf(store.view),p:Place={top:kept.places[ticked]?.top};
      if(canonical(state.open)!==canonical(own.open))p.open=[...state.open];if(canonical(state.wrap)!==canonical(own.wrap))p.wrap=[...state.wrap];if(canonical(state.widths)!==canonical(own.widths))p.widths={...state.widths};
      if(canonical(p)===canonical(kept.places[ticked]||{}))return;
      kept.places[ticked]=p;savePlaces();},
    discarded:rules=>{if(rules.some(e=>e.id===o.parts[0]))dropLine();},
    views:async()=>{try{saved=await fetchViews<Partial<TableViewDefinition>>('rule-tree');}catch(e){if(sessionChanged(e))throw e;/* the open view can still be printed */}return saved.map(v=>({id:v.id,name:v.name}));},
    view:id=>{if(id===null)return {name:store.meta.name,state};const v=saved.find(x=>x.id===id);return v&&{name:v.name,state:stateOf(fromSaved('rules',v.definition,extraOf('rules',v.definition)))};},
    place:l=>{list=l;if(o.parts[0])kept.rule=o.parts[0];  // an old address has been turned into its rule by now
      if(!sideBtn&&check)sideBtn=wbButton('user-check','Which rule applies?',()=>store.change(v=>{v.side.on=!v.side.on;}),{pressed:false});
      const hidden=filteredStrip(store,host);strip=hidden as HTMLElement&{refresh:()=>void};
      root.replaceChildren(el('div',{class:'wr-bar'},viewTabs(store,{planner:list.canEdit}),viewTools(store,host),el('span',{class:'wr-source'},list.source()),sideBtn),hidden,cols);cols.replaceChildren(nav,splitter('nav'),main,splitter('side'),side,settingsPanel(store,host));root.append(list.bar);list.bar.addEventListener('click',()=>{boxVer++;});check?.start();untilLeft(root,leftPage);return root;},
    go:view=>{const [page,rule,line]=view.split('?')[0].split('/');if(page!=='rules')return false;if(!rule){leave();return true;}pick(decodeURIComponent(rule),line&&decodeURIComponent(line));return true;},
    open:(mode,filters)=>{if(filters.state?.includes(WAITING)){store.open('waiting');return;}if(filters.rule?.length){const e=list.all.find(x=>x.name===filters.rule[0]);if(e){pick(e.id);return;}}store.open(mode==='rules'?'rules':mode);},
    drawn:draw,listed:()=>!!list&&listed(),arrange,
    tally:found=>{const ids=new Set(found.map(x=>x.id));return list.all.reduce((n,e)=>n+desk.findings(e).filter(g=>g.some(x=>ids.has(x.id))).length,0)||found.length;},
    settle:e=>{const n=toSettle(e);return n?`${n} to settle`:'';},
    header:(n,mine)=>[...(list?.canEdit??editsRules(ctx)?[undoBtn]:[]),...(n?[(()=>{const b=wbButton('hourglass',`${n} ${mine?'to approve':'waiting'}`,()=>store.open('waiting'),{words:true});b.classList.add('button','secondary');return b;})()]:[])],footer:()=>[settle],
    propose:changed=>changed.length===1&&!!head&&changed[0].id===entry?.id?head.propose():null,
    held:()=>entry&&head?head.held():''};
  let head:RuleHead|null=null;
  /** What the shared tools and settings read from this page. */
  const host:SettingsHost={get planner(){return !!list?.canEdit;},
    search:{label:'Search rules, people, clinics and tags',options:{get can(){return list.search;}}},
    fields:()=>Object.entries(list.properties()).map(([key,[label,values,group]])=>({key,label,group,kind:'multiple_choice' as const,choices:values.filter(Boolean).map(x=>({value:x,label:x}))})),
    counts:()=>({shown:listing(),of:total(),noun:['rule','rules']}),
    groups:()=>groupsNow.map(g=>({key:g.id,name:g.name,icon:null,count:g.rows.length})),
    get sorts(){return store.view.mode==='rules'?['name','lines','reach','attention',...list.lineSorts]:[];}};
  // ---- Undo: one step back through your changes, on every rule, until they are proposed ----
  const undoBtn=wbButton('undo-2','Undo your last change',()=>askFirst(undo));undoBtn.disabled=!kept.past.length;
  const steps=():Steps=>new Map(changedRules(list.all).map(e=>[e.id,JSON.stringify(draftOf(e))]));
  /** Changes made in one go (a switch for every rule ticked) are one step. */
  let going=false,recordedVer=-1;
  function record(){
    if(!list?.canEdit)return;const ver=draftVersion();if(kept.now!==null&&ver===recordedVer)return;
    recordedVer=ver;const now=steps(),was=kept.now;if(!was){kept.now=now;return;}  // changes made before this page opened are where Undo starts
    if(now.size===was.size&&[...now].every(([id,d])=>was.get(id)===d))return;
    // A rule proposed, or changed by someone else meanwhile, is past undoing here: its own message undoes the proposal.
    if([...was].some(([id,d])=>!now.has(id)&&!current(id,d)))kept.past=[];else if(!going){kept.past=[...kept.past.slice(1-STEPS),was];going=true;setTimeout(()=>{going=false;});}
    kept.now=now;undoBtn.disabled=!kept.past.length;
  }
  const current=(id:string,draft:string)=>{const e=list.all.find(x=>x.id===id),d=JSON.parse(draft);return !!e&&!e.proposed&&d.base===(e.rule?.revision??null)&&d.baseId===(e.rule?.id??null);};
  function undo(){
    const back=kept.past.pop();if(!back)return;closeDock();dropLine();
    for(const e of list.all){const d=back.get(e.id);if(d===kept.now?.get(e.id))continue;if(d&&current(e.id,d))keepDraft(e,JSON.parse(d));else discardDraft(e.id);}
    kept.now=steps();stamp='';undoBtn.disabled=!kept.past.length;list.redraw();
  }
  const parts:RuleBench={list:bench,lines:(rule,table)=>lines=ruleLines(desk,rule,table),head:h=>{head=h;return heading(h);},
    changed:()=>{if(!entry)return;stamp=stampOf(entry);list.paint();drawNav();counts();oneDiscard();record();},opened:line=>lines?.reveal(line)};
  const stampOf=(e:Entry)=>list.canEdit?`${draftVersion()}:${e.id}:${e.rule?.revision??''}:${e.proposed?.revision??''}`:'';

  /** The line named by the address may be gone with a change taken back: the address names its rule again. */
  function dropLine(){if(!o.parts[1])return;o.parts.length=1;writeAddress(`#rules/${encodeURIComponent(o.parts[0])}`);}
  /** The list where this view left it. */
  const toPlace=()=>{if(listed())main.scrollTop=kept.places[ticked]?.top||0;};

  // ---- Which rule, and moving between rules without loading the page again ----
  let mainTimer=0;
  const cancelMain=()=>{if(mainTimer){window.clearTimeout(mainTimer);mainTimer=0;}};
  function pick(rule:string,line?:string){
    const e=list.all.find(x=>x.id===rule);if(!e||list.captured)return;
    const go=()=>{cancelMain();if(entry?.id!==rule||line)closeDock();if(store.view.layout==='week')store.open('rules');kept.rule=rule;o.parts.splice(0,o.parts.length,rule,...(line?[line]:[]));
      writeAddress(`#rules/${encodeURIComponent(rule)}${line?'/'+encodeURIComponent(line):''}`);stamp='';kept.top['rule:'+rule]=0;draw();main.scrollTop=0;refocus();lookAgain();};
    if(entry?.id===rule&&line&&lines){lines.rule.open(line);return;}
    askFirst(go);
  }
  function leave(){const go=()=>{cancelMain();kept.rule='';kept.every=true;o.parts.length=0;writeAddress('#rules');list.redraw();restoreRulesScroll(root);refocus();toPlace();lookAgain();};askFirst(go);}  // redraw draws this page too (bench.drawn)
  /** Unsent changes hold back live updates, so each step between rules and views asks whether a rule has changed since,
   *  as going to a page does: then it is all read again, and a change to that rule is set aside to compare. */
  let looking=false;
  function lookAgain(){
    if(looking||list.captured||!list.totalChanges())return;looking=true;
    const version=(data:RuleList['data'])=>canonical(data.entries.map(e=>[e.id,e.rule?.id,e.rule?.revision,e.proposed?.id,e.proposed?.revision])),was=version(list.data);
    readRuleCatalogue(ctx,{fresh:true}).then(async data=>{if(root.isConnected&&version(data)!==was)await ctx.refresh();}).catch(()=>undefined).finally(()=>{looking=false;});  // the next step, or Propose, says what is wrong
  }
  /** The pressed control went with what it opened: the keyboard goes on from the rule opened, or from the open view. */
  function refocus(){if(document.activeElement&&document.activeElement!==document.body)return;(nav.hidden?main.querySelector<HTMLElement>('.wr-back button')||root.querySelector<HTMLElement>('[role=tab][aria-selected=true]'):nav.querySelector<HTMLElement>('[aria-current]'))?.focus();}
  function arrange(groups:RuleGroup[]){const {ownOrder,hiddenGroups}=store.view,at=(id:string)=>{const i=ownOrder.indexOf(id);return i<0?ownOrder.length:i;};
    groupsNow=groups.map((g,i)=>({g,i})).sort((a,b)=>at(a.g.id)-at(b.g.id)||a.i-b.i).map(x=>x.g);return groupsNow.filter(g=>!hiddenGroups.includes(g.id));}
  const visible=(groups:RuleGroup[]=list.groups(shown))=>groups.flatMap(g=>g.rows);
  let lastGroups:RuleGroup[]|null=null;
  const total=()=>list.total(),listing=(groups:RuleGroup[]=lastGroups??list.groups(shown))=>visible(groups).length+(store.view.mode==='rules'?list.older().length+list.kept().length:0);

  /** Something of the view hides rules; without it, an empty list is an empty catalogue. */
  const filtered=()=>{const v=store.view;return !!(v.search||v.filter||v.quick.length||v.hiddenGroups.length);};

  // Delegated roving focus on the side list: avoids re-binding focus/keydown handlers on every draw.
  const navButtons=()=>[...nav.querySelectorAll<HTMLElement>('button')];
  const syncNavTabIndex=(active?:HTMLElement|null)=>{
    const items=navButtons();if(!items.length)return;
    const pick=active&&items.includes(active)?active:items.find(b=>b.getAttribute('aria-current')==='true')||items[0];
    for(const item of items){const want=item===pick?0:-1;if(item.tabIndex!==want)item.tabIndex=want;}
  };
  nav.addEventListener('focusin',e=>{const b=(e.target as HTMLElement|null)?.closest<HTMLElement>('button');if(b&&nav.contains(b))syncNavTabIndex(b);});
  nav.addEventListener('keydown',e=>{
    if(e.altKey||e.ctrlKey||e.metaKey||e.defaultPrevented)return;
    const item=(e.target as HTMLElement|null)?.closest<HTMLElement>('button');if(!item||!nav.contains(item))return;
    const items=navButtons(),index=items.indexOf(item);if(index<0)return;
    const next=e.key==='ArrowDown'?items[Math.min(index+1,items.length-1)]
      :e.key==='ArrowUp'?items[Math.max(index-1,0)]
      :e.key==='Home'?items[0]
      :e.key==='End'?items[items.length-1]:null;
    if(!next||next===item)return;
    e.preventDefault();syncNavTabIndex(next);next.focus();next.scrollIntoView({block:'nearest'});
  });

  // ---- Drawing ----
  /** The rules in the side list: what the view shows or, in To settle, those with something to settle. */
  function rowsNow():ShownRule[]{
    if(store.view.mode==='rules')return list.shown();
    return list.found().map(e=>({e,lines:linesOf(e).map((line,n)=>({line,n})),hit:false}));}
  /** What was last drawn: the search, the rest of the view, and the lines of the open rule that matched. */
  let searched='',drawnFor='',matching='',emptyShown='',lastSettle=-1,lastCountText='';
  const emptyKey=()=>filtered()?'match':total()?'choose':list.canEdit?'start':'none';
  function draw(){
    if(!list)return;cancelMain();const v=store.view;shown=rowsNow();
    const groups=list.groups(shown);lastGroups=groups;
    // To settle opens on the first rule that has something; All findings lists them all.
    if(v.mode==='attention'&&v.layout==='ladder'&&!kept.rule&&!kept.every&&!list.captured)kept.rule=groups[0]?.rows[0]?.e.id||'';
    if(root.dataset.layout!==v.layout)root.dataset.layout=v.layout;
    if(root.dataset.density!==v.size.density)root.dataset.density=v.size.density;
    const navW=`${v.nav.width}px`,sideW=`${v.side.width}px`,txt=v.size.text?`${v.size.text}px`:'';
    if(root.style.getPropertyValue('--wr-nav')!==navW)root.style.setProperty('--wr-nav',navW);
    if(root.style.getPropertyValue('--wr-side')!==sideW)root.style.setProperty('--wr-side',sideW);
    if(root.style.getPropertyValue('--wr-text')!==txt){if(txt)root.style.setProperty('--wr-text',txt);else root.style.removeProperty('--wr-text');}
    nav.classList.toggle('is-narrow',v.nav.width<110);
    // A letter typed in the search changes which rules and lines match and nothing beside them: the right side, with a choice of
    // everybody in it, is drawn again only for another rule, and the open rule only when other lines of it match.
    const was=entry,rest=canonical({...v,search:''}),typed=v.search!==searched&&rest===drawnFor;searched=v.search;drawnFor=rest;
    if(typed){
      const wanted=!listed()&&v.layout!=='week'?(list.all.find(e=>e.id===kept.rule)||shown[0]?.e||null):null;
      const activeId=wanted?.id||'';
      drawNav(0,true,groups,activeId);counts(groups);record();
      // Step 2: update the main rule pane on the next frame (cancelled if another letter arrives first), skipping no-ops.
      const mainNoOp=!listed()&&v.layout!=='week'&&(wanted
        ?entry?.id===wanted.id&&stamp===stampOf(wanted)&&canonical([...desk.matched(wanted)||['every line']])===matching
        :!entry&&emptyShown===emptyKey());
      if(listed())drawMain(true);
      else if(!mainNoOp){
        const finishMain=()=>{
          mainTimer=0;if(!root.isConnected)return;
          const prev=entry;drawMain(true);
          if(prev!==entry){drawSide();if(prev)list.paint();syncCurrentNav(entry?.id||'');}
        };
        if(typeof window!=='undefined'&&typeof window.setTimeout==='function')mainTimer=window.setTimeout(finishMain,0);else finishMain();
      }
    }else{
      const navTop=nav.scrollTop;  // read before the rules are drawn: after, it would lay all of them out
      drawMain(false);drawNav(navTop,false,groups,entry?.id||'');drawSide();counts(groups);record();
      if(was&&was!==entry)list.paint();  // what held the closed rule's changes back no longer shows
    }
    if(sideBtn){
      const pressed=String(v.side.on),hideSide=v.layout==='week'||list.captured;
      if(sideBtn.getAttribute('aria-pressed')!==pressed)sideBtn.setAttribute('aria-pressed',pressed);
      if(sideBtn.hidden!==hideSide)sideBtn.hidden=hideSide;
    }
  }
  function counts(groups:RuleGroup[]=lastGroups??list.groups(shown)){
    const n=settling(),all=total(),now=listing(groups);strip?.refresh();
    if(n!==lastSettle){
      lastSettle=n;
      settle.hidden=!n;settle.replaceChildren(wbIcon('triangle-alert',14),el('b',{},String(n)),' to settle');
    }
    if(!listed()){
      const text=now===all?plural(all,'rule'):`${now} of ${plural(all,'rule')}`;
      if(text!==lastCountText){lastCountText=text;list.count.textContent=text;}
    }
  }
  // Cached nav item/section elements so typing in search patches only changed visibility without rebuilding rows or icons.
  let navShape='',navBuilt=false,boxVer=0,currentNavBtn:HTMLElement|null=null;
  nav.addEventListener('change',()=>{boxVer++;});
  const ruleNodes=new Map<string,{row:HTMLElement;btn:HTMLButtonElement;boxWrap:HTMLElement|null;boxVer:number}>(),olderNodes=new Map<string,HTMLButtonElement>();
  const groupCache=new Map<string,{sec:HTMLElement;head:HTMLElement|null;btn:HTMLButtonElement|null;shut:boolean;shutCount:number;ruleKey:string;boxWrap:HTMLElement|null;boxVer:number}>();
  const emptyNav=emptyLine('No rule matches');
  function syncCurrentNav(activeId:string){
    const next=activeId?ruleNodes.get(activeId)?.btn??null:(!kept.rule&&store.view.mode!=='rules'?nav.querySelector<HTMLElement>('.wr-all'):null);
    if(currentNavBtn&&currentNavBtn!==next)currentNavBtn.removeAttribute('aria-current');
    if(next&&next.getAttribute('aria-current')!=='true')next.setAttribute('aria-current','true');
    currentNavBtn=next;
    syncNavTabIndex();
  }
  function drawNav(was=nav.scrollTop,typed=false,groups:RuleGroup[]=list.groups(shown),activeId=entry?.id||''){
    const v=store.view,narrow=v.nav.width<110,rows=shown;nav.hidden=v.layout!=='ladder'||list.captured;
    if(nav.hidden)return;
    const settle=v.mode!=='rules';
    const ticks=list.canEdit&&!settle&&!narrow;nav.classList.toggle('has-ticks',ticks);
    const shape=`${store.meta.id}|${draftVersion()}|${v.mode}|${narrow?1:0}|${ticks?1:0}|${v.nav.icon?1:0}|${v.nav.warn?1:0}|${v.nav.count?1:0}`;
    if(shape!==navShape){navShape=shape;navBuilt=false;ruleNodes.clear();olderNodes.clear();groupCache.clear();currentNavBtn=null;}
    const item=({e}:ShownRule)=>{
      const cached=ruleNodes.get(e.id);
      if(cached){
        if(cached.boxWrap&&!cached.row.isConnected&&cached.boxVer!==boxVer){
          const nextBox=list.box(`Select ${e.name}`,[e]);
          cached.boxWrap.replaceWith(nextBox);cached.boxWrap=nextBox;cached.boxVer=boxVer;
        }
        return cached.row;
      }
      const issues=toSettle(e),clash=!list.safe(e)&&!!clashesFor(e).length,settled=[issues?`${issues} to settle`:'',clash?'lines apply together':''].filter(Boolean).join(', '),changes=list.changes(e),fault=list.fault(e)||(list.unexplained(e)?'Cannot be put in words':''),on=list.on(e),count=list.lines(e).length;
      // The name begins with what is shown, in its order (WCAG 2.5.3): the rule, then its number or numbers here.
      const first=settle&&issues>0,said=[first?settled:'',on?'':'off',plural(count,'line'),e.proposed?'waiting for approval':'',changes?`${plural(changes,'change')} not proposed`:'',fault,first?'':settled].filter(Boolean).join(', ');
      const name=changes&&!narrow?shownName([e.name,changes,first?issues:on?count:'Off'],said):`${e.name}, ${said}`;
      const b=el('button',{type:'button',class:'wr-item'+(on?'':' is-off'),'data-key':'rule:'+e.id,'data-focus-key':'wr-rule:'+e.id,'data-rule':e.id,'aria-label':name,...(narrow?{'data-tip':name}:{})},
        v.nav.icon||narrow?ruleIcon(e.id):'',...(narrow?[]:[el('span',{class:'wr-item-name'},e.name),' ']),
        e.proposed?el('span',{class:'wr-mark','data-tip':narrow?undefined:WAITING},wbIcon('hourglass',14)):'',changes&&!narrow?badge(String(changes),'info','',{tip:`${plural(changes,'change')} not yet proposed`}):'',changes&&!narrow?' ':'',
        fault?el('span',{class:'wr-warn','data-tip':narrow?undefined:fault},wbIcon('circle-alert',14)):'',
        v.nav.warn&&settled?el('span',{class:'wr-warn wr-item-count','data-tip':narrow?undefined:settled},settle&&!narrow&&issues?String(issues):'',wbIcon('triangle-alert',12)):'',v.nav.count&&!narrow&&!(settle&&issues)?el('span',{class:'wr-item-count'},on?String(count):'Off'):'') as HTMLButtonElement;
      b.addEventListener('click',()=>pick(e.id));
      const boxWrap=ticks?list.box(`Select ${e.name}`,[e]):null;
      const row=boxWrap?el('div',{class:'wr-tick'},boxWrap,b):b;
      ruleNodes.set(e.id,{row,btn:b,boxWrap,boxVer});return row;};
    const section=(id:string,name:string,items:HTMLElement[],rules:Entry[]=[])=>{
      const fold=store.meta.id+'|'+id,shut=(kept.folds.get(fold)??v.shut.includes(id))&&!v.search,ruleKey=ticks&&rules.length?rules.map(r=>r.id).join(','):'';
      let cached=groupCache.get(id);
      if(!cached){
        const b=name&&!narrow?el('button',{type:'button',class:'wr-group','aria-expanded':String(!shut),'data-key':'group:'+id,'data-focus-key':'wr-group:'+id},wbIcon(shut?'chevron-right':'chevron-down',12),el('span',{},name),...(shut?[' ',el('span',{class:'wr-item-count'},String(items.length))]:[])) as HTMLButtonElement:null;
        b?.addEventListener('click',()=>{const f=store.meta.id+'|'+id,cur=(kept.folds.get(f)??store.view.shut.includes(id))&&!store.view.search;kept.folds.set(f,!cur);drawNav(nav.scrollTop,true);});
        const boxWrap=b&&ticks&&rules.length?list.box(`Select ${name}`,rules,true):null;
        const head=b?boxWrap?el('div',{class:'wr-tick'},boxWrap,b):b:null;
        cached={sec:el('section',{'aria-label':name||undefined}),head,btn:b,shut,shutCount:items.length,ruleKey,boxWrap,boxVer};
        groupCache.set(id,cached);
      }else{
        if(cached.btn&&(cached.shut!==shut||(shut&&cached.shutCount!==items.length))){
          cached.shut=shut;cached.shutCount=items.length;
          cached.btn.setAttribute('aria-expanded',String(!shut));
          cached.btn.replaceChildren(wbIcon(shut?'chevron-right':'chevron-down',12),el('span',{},name),...(shut?[' ',el('span',{class:'wr-item-count'},String(items.length))]:[]));
        }
        if(cached.boxWrap&&(cached.ruleKey!==ruleKey||(!cached.sec.isConnected&&cached.boxVer!==boxVer))){
          cached.ruleKey=ruleKey;cached.boxVer=boxVer;
          const nextBox=list.box(`Select ${name}`,rules,true);
          cached.boxWrap.replaceWith(nextBox);cached.boxWrap=nextBox;
        }
      }
      const desired:Node[]=[...(cached.head?[cached.head]:[]),...(shut&&!narrow?[]:items)];
      patchChildren(cached.sec,desired);
      return cached.sec;};
    const older=(kind:string,p:Row,run:()=>void)=>{const k=kind+':'+p.id,cached=olderNodes.get(k);if(cached)return cached;
      const b=el('button',{type:'button',class:'wr-item','data-key':'older:'+p.id,'data-tip':list.effect(p)},v.nav.icon||narrow?wbIcon('list',16):'',narrow?'':el('span',{class:'wr-item-name'},String(p.name||p.definition?.name||'Older rule'))) as HTMLButtonElement;
      b.addEventListener('click',run);olderNodes.set(k,b);return b;};
    const waiting=v.mode==='rules'?list.older():[],old=v.mode==='rules'?list.kept():[];
    const all=v.mode!=='rules'?(()=>{const n=v.mode==='acknowledged'?list.acknowledged():settling(),b=el('button',{type:'button',class:'wr-item wr-all','data-key':'all',...(!kept.rule?{'aria-current':'true'}:{})},wbIcon('list',16),narrow?'':el('span',{class:'wr-item-name'},v.mode==='acknowledged'?'All acknowledged':'All findings'),' ',el('span',{class:'wr-item-count'},String(n)));b.addEventListener('click',leave);return b;})():null;
    const desired:Node[]=[...(all?[all]:[]),...groups.map(g=>section(g.id,g.name,g.rows.map(item),g.rows.map(x=>x.e))),...(waiting.length?[section('older-waiting','Older rules waiting',waiting.map(p=>older('w',p,()=>list.openOlder(p))))]:[]),
      ...(old.length?[section('older','Older rules',old.map(p=>older('o',p,()=>list.openKept(p))))]:[]),...(rows.length||waiting.length||old.length||v.mode!=='rules'||!filtered()?[]:[emptyNav])];
    if(typed&&navBuilt){
      patchChildren(nav,desired);
    }else{
      const top=was||kept.top.nav||0,had=document.activeElement as HTMLElement|null,wasIn=!!had&&nav.contains(had);
      keepFocus(nav,()=>nav.replaceChildren(...desired));
      if(wasIn&&had!.isConnected&&document.activeElement!==had)had!.focus({preventScroll:true});
      if(top)nav.scrollTop=top;
      navBuilt=true;
    }
    syncCurrentNav(activeId);
  }
  function drawMain(typed=false){
    const v=store.view;
    if(listed()){emptyShown='';stopRule();stopRule=()=>{};entry=null;lines=null;head=null;if(list.body.parentElement!==main){main.className='wr-main is-list';main.replaceChildren(list.captured?note('These are the rules as a rota captured them. They cannot be changed here.','info'):'',list.body,list.key);}return;}
    if(v.layout==='week'&&!kept.rule){emptyShown='';stopRule();stopRule=()=>{};entry=null;lines=null;head=null;main.className='wr-main is-week';main.replaceChildren(weekMap(ctx,desk,shown));return;}
    const wanted=list.all.find(e=>e.id===kept.rule)||shown[0]?.e;
    if(!wanted){const ek=emptyKey();if(!entry&&emptyShown===ek)return;emptyShown=ek;stopRule();stopRule=()=>{};entry=null;lines=null;head=null;main.className='wr-main';main.replaceChildren(el('div',{class:'wr-empty'},wbIcon(filtered()?'search':'list',20),el('p',{},filtered()?'No rule matches':total()?'Choose a rule from the list.':list.canEdit?'No rules in use. Add rule starts one, from its first line.':'No rules in use'),filtered()?button('Clear search and filter',()=>showAll(store),'secondary small'):''));return;}
    emptyShown='';
    const match=canonical([...desk.matched(wanted)||['every line']]),same=typed&&match===matching;matching=match;
    if(entry?.id===wanted.id&&stamp===stampOf(wanted)){if(!same)lines?.refresh();return;}
    stopRule();
    const top=kept.top['rule:'+wanted.id]||0;entry=wanted;stamp=stampOf(wanted);head=null;
    const host=el('div',{class:'wr-rule'});main.className='wr-main';main.replaceChildren(v.layout!=='ladder'?el('div',{class:'wr-back'},wbButton('chevron-left','All rules',leave,{words:true})):'',host);
    // The page's own guard and address hold for the open rule; the rest is today's rule page.
    stopRule=rulePage(ctx,host,list.data,wanted,{...o,setLeave:undefined,bench:parts,navigate:view=>{if(!bench.go(view))o.navigate(view);}},list.canEdit,async()=>{await ctx.refresh();});
    if(top)main.scrollTop=top;oneDiscard();
  }
  /** The open rule's heading: what it is on the left, what can be done on the right. */
  function heading(h:RuleHead):(Node|string)[]{
    const e=h.entry,safe=e.safety&&!e.mixed_safety,rule=lines!.rule,tools:Child[]=[];
    const table=wbButton('table-2','As a table',b=>{const on=!isTable(e.id);lines?.setTable(on);b.setAttribute('aria-pressed',String(on));drawRail();},{pressed:isTable(e.id)});
    if(rule.editable)tools.push((()=>{const b:HTMLButtonElement=wbButton('plus','Line',()=>rule.add(b),{words:true,cls:'wr-add-line'});b.setAttribute('aria-label','Add a line');return b;})());
    const shownFacts=el('div',{class:'wr-facts'},h.facts);
    return [el('header',{class:'wr-head'},ruleIcon(e.id,20),el('h2',{},e.name),el('button',{type:'button',class:'wr-tool','aria-label':`About ${e.name}`,'data-help':'','data-tip':h.about},wbIcon('info',14)),
      safe?el('span',{class:'wr-lock','data-tip':'A safety rule: every line that matches counts, and the strictest binds. It cannot be waived for one person.'},wbIcon('lock',14),el('span',{},'Strictest counts')):'',shownFacts,el('span',{class:'wr-grow'}),
      el('span',{class:'wr-discard'},h.discard),table,...tools,h.settings,moreActions(`More for ${e.name}`,[h.history,h.impact,h.review,h.retire]),el('span',{class:'wr-on'},...h.state))];
  }
  /** The page's own Discard does the same while this is the only rule with changes. */
  function oneDiscard(){const own=main.querySelector<HTMLElement>('.wr-discard');if(own&&entry)own.hidden=list.changes(entry)===list.totalChanges();}
  function drawSide(){
    const v=store.view,on=v.side.on&&!!check&&v.layout!=='week'&&!list.captured;side.hidden=!on;cols.classList.toggle('no-side',!on);
    if(!on)return;
    const now=kept.side==='history'&&!entry||kept.side==='exceptions'&&!o.exceptions?'check':kept.side,tab=(key:typeof kept.side,icon:WbIcon,label:string)=>{const b=wbButton(icon,label,()=>{kept.side=key;kept.wide=true;drawSide();},{words:now===key,pressed:now===key});b.dataset.focusKey='wr-side:'+key;b.setAttribute('aria-label',label);if(key==='history'&&!entry)b.disabled=true;return b;};
    const tabs=el('div',{class:'wr-side-tabs'},tab('check','user-check','Which rule applies?'),tab('history','history','History'),o.exceptions?tab('exceptions','calendar-check','Exceptions'):'',el('span',{class:'wr-grow'}),wbButton('x','Close',()=>{if(sheetOpen()||narrow.matches){kept.wide=false;drawSide();}else store.change(x=>{x.side.on=false;});
      if(side.hidden)sideBtn?.focus();else if(document.activeElement===document.body)side.querySelector('button')?.focus();}));
    const body=el('div',{class:'wr-side-body'});
    if(now==='history'){const at=el('div',{});body.append(el('h3',{},entry!.name),at,el('p',{class:'wr-hint'},linkButton('Recently changed rules',()=>store.open('recent'))));ruleHistory(ctx,entry!,namer(ctx),at);}
    else if(now==='exceptions')body.append(ruleExceptions(ctx,desk,entry,o.exceptions!,o.earlierRules));else body.append(check!.root);
    check?.turned();keepFocus(side,()=>side.replaceChildren(tabs,body));drawRail();
  }
  const sheetOpen=()=>!!main.querySelector('.wr-sheet')||!!entry&&isTable(entry.id);
  /** A staffing table, or a rule as a table, needs the width, and a small screen has none to spare: the right side is a strip of icons until one is pressed. */
  function drawRail(){const rail=(sheetOpen()||narrow.matches)&&!kept.wide;side.classList.toggle('is-rail',rail);cols.classList.toggle('has-rail',!side.hidden&&rail);
    // The strip hides the words of the part that is open: they stay its name, and a tip says them.
    const open=side.querySelector<HTMLElement>('.wr-side-tabs>[aria-pressed=true]');if(open){if(rail)open.dataset.tip=open.getAttribute('aria-label')!;else delete open.dataset.tip;}}
  /** The edge between two columns: dragged, or moved with the arrow keys. */
  function splitter(which:'nav'|'side'):HTMLElement{
    const [low,high]=which==='nav'?[56,340]:[270,520],value=()=>store.view[which].width,label=which==='nav'?'Width of the side list':'Width of the right side';
    const s=el('div',{class:`wr-split is-${which}`,role:'separator',tabindex:0,'aria-orientation':'vertical','aria-label':label,'aria-valuemin':low,'aria-valuemax':high});
    const show=(w:number)=>{root.style.setProperty(which==='nav'?'--wr-nav':'--wr-side',`${w}px`);s.setAttribute('aria-valuenow',String(w));},clamp=(w:number)=>Math.min(high,Math.max(low,Math.round(w)));
    const keep=(w:number)=>{if(!store.change(v=>{v[which].width=w;}))show(value());};
    s.addEventListener('pointerdown',ev=>{if(ev.button)return;ev.preventDefault();s.setPointerCapture(ev.pointerId);const from=ev.clientX,start=value(),dir=(which==='nav'?1:-1)*(getComputedStyle(root).direction==='rtl'?-1:1);let w=start;
      const move=(m:PointerEvent)=>{w=clamp(start+(m.clientX-from)*dir);show(w);},done=()=>{s.removeEventListener('pointermove',move);s.removeEventListener('pointerup',done);s.removeEventListener('pointercancel',done);if(w!==start)keep(w);};
      s.addEventListener('pointermove',move);s.addEventListener('pointerup',done);s.addEventListener('pointercancel',done);});
    s.addEventListener('keydown',ev=>{if(ev.key==='Home'||ev.key==='End'){ev.preventDefault();keep(ev.key==='Home'?low:high);return;}const d=ev.key==='ArrowRight'?1:ev.key==='ArrowLeft'?-1:0;if(!d)return;ev.preventDefault();keep(clamp(value()+d*(which==='nav'?16:-16)));});
    s.setAttribute('aria-valuenow',String(value()));return s;
  }
  // Another view closes the open line. One with changes of its own asks first, as leaving it any other way does: until it
  // is answered the page stays at the view it was at. An open small panel is asked before the line (askFirst).
  let at={id:store.meta.id,layout:store.view.layout},turning=false;
  function heldBack():boolean{
    const to={id:store.meta.id,layout:store.view.layout};if(turning||to.id===at.id&&to.layout===at.layout){at=turning?at:to;return turning;}
    const turn=(x:typeof to)=>{if(store.meta.id!==x.id)store.open(x.id);if(store.view.layout!==x.layout)store.change(v=>{v.layout=x.layout;});};
    let now=true,free=false;askFirst(()=>{if(now)free=true;else turn(to);});now=false;
    if(free){at=to;return false;}
    turning=true;turn(at);turning=false;return true;
  }
  let ticked=store.meta.id,viewed=store.view;
  listener=store.on(what=>{
    if(!root.isConnected){return;}
    if(what==='tabs'||heldBack())return;
    const from=ticked,last=viewed;viewed=store.view;
    if(ticked!==store.meta.id){ticked=store.meta.id;list.unselect();  // ticks belong to the view they were made in
      if(kept.places[from]&&!kept.places[ticked]&&canonical(last)===canonical(viewed))kept.places[ticked]=structuredClone(kept.places[from]);}  // the same view, saved under another name
    const moved=from!==ticked||asks(last)!==asks(viewed);if(from===ticked&&moved)kept.places[ticked]={...kept.places[ticked],top:0};
    const was=state,next=placed(viewed,ticked);if(next.mode!==was.mode||store.view.layout!==root.dataset.layout){if(store.view.layout!=='ladder'||store.view.mode!=='rules'){kept.rule='';kept.every=false;o.parts.length=0;closeDock();writeAddress('#rules');}}
    Object.assign(state,next);list.redraw();if(moved)toPlace();if(from!==ticked)lookAgain();});
  off=listener;
  main.addEventListener('scroll',()=>{if(!main.isConnected||printing)return;if(entry)kept.top['rule:'+entry.id]=main.scrollTop;else if(listed())kept.places[ticked]={...kept.places[ticked],top:main.scrollTop};},{passive:true});
  nav.addEventListener('scroll',()=>{if(nav.isConnected)kept.top.nav=nav.scrollTop;},{passive:true});
  root.addEventListener('input',e=>{if((e.target as Element|null)?.closest('.wb-search'))cancelMain();});
  watch?.abort();const mine=watch=new AbortController(),{signal}=mine;leftPage=()=>{cancelMain();stopRule();stopRule=()=>{};listener();mine.abort();if(off===listener)off=()=>{};};
  narrow.addEventListener('change',()=>{if(root.isConnected)drawSide();},{signal});
  // Ctrl+P prints every rule as today's list, opened (rules_tree.ts printOpen, which hears this next), then the page returns.
  addEventListener('beforeprint',()=>{if(!root.isConnected||listed())return;cancelMain();printing=true;drawMain();},{signal});
  addEventListener('afterprint',()=>{if(printing){printing=false;stamp='';draw();}},{signal});
  await ruleCataloguePage(ctx,target,{...o,bench:parts,whichRule:o.whichRule?()=>{kept.side='check';kept.wide=true;if(store.view.side.on)drawSide();else store.change(v=>{v.side.on=true;});}:undefined});
  // A link to a rule far down the list shows where it is.
  whenPageMounts(target,()=>{if(!list)return;  // an address of no rule: the page only says so
    if(!kept.top.nav)nav.querySelector('[aria-current]')?.scrollIntoView({block:'nearest'});const at=kept.top['rule:'+entry?.id];if(at)main.scrollTop=at;toPlace();if(kept.top.nav)nav.scrollTop=kept.top.nav;});
}
