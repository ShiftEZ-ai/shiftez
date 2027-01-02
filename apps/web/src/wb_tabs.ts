/** The row above the new Schedule and Rules: the views as tabs, then search, filter, group, sort and settings, and under
 *  it what the filter hides. */
import {el,menu,menuSource,openerOf,panelSearch,popover,popup,refreshMenu,returnFocus,tabStrip,untilLeft,type MenuEntry} from './dom.js';
import {searchOptionControls} from './table_view.js';
import {observeSize} from './loading.js';
import type {Conditions} from './generated.js';
import {wbIcon,type WbIcon} from './wb_icons.js';
import {attempt,iconPicker,segmentRow,tiles,toggleRow,wbButton,wbIconButton} from './wb_controls.js';
import {setLayout,scheduleDefaults,type ScheduleView,type ViewMeta} from './wb_view.js';
import {STATUS_FILTERS,WB_DIMS} from './wb_dim_defs.js';
import {copyLink,daysHidden,filterWords,layoutsFor,onSettings,openSettings,QUICK_RULES,rulesGroupName,saveAs,settingsPage,sortName,treeWords,type ToolsHost} from './wb_settings.js';
import type {TabStyle,ViewStore} from './wb_store.js';

/** What the tab bar's parts measure, and the width it last had. */
let parts:{key:string;tabs:number[];dots:boolean[];dotWidth:number;maxWidth:number;gap:number;more:number;beside:number;sure:boolean}|null=null,lastRoom=0;
/** The tabs. */
export function viewTabs(store:ViewStore<any>,o:{planner?:boolean}={}):HTMLElement{
  const bar=el('div',{class:'wb-tabs'}),list=tabStrip('Views','wb-tab-list','manual');
  const more=wbIconButton('All views','ellipsis',()=>allViews(),{attrs:popup('menu')}),add=wbIconButton('New view','plus',()=>newView(),{attrs:popup('dialog')});
  const failed=el('span',{class:'wb-failed',role:'status'});
  bar.append(list,more,add,failed);
  let held='',lastStruct='';const fonts=document.fonts,refit=()=>fit();
  const stateOf=(m:ViewMeta,dirty:boolean)=>[m.scope==='personal'&&!m.builtin?'only you':'',m.locked?'locked':'',m.changed?'changed by someone else':'',m.gone?'deleted by someone else':'',dirty&&!m.gone?'not saved':''].filter(Boolean).join(', ');
  const tabOf=(m:ViewMeta)=>{const on=m.id===store.meta.id,style:TabStyle=store.tabStyle,dirty=on?store.dirty:store.isDirty(m.id);
    const state=stateOf(m,dirty);
    // The open tab always shows its name; the others can be icons alone, named by their tip.
    const b=el('button',{type:'button',class:'wb-tab',role:'tab','aria-selected':String(on),'data-tab':m.id,'data-focus-key':'wb:tab:'+m.id,draggable:'true',...(style==='icon'&&!on?{'aria-label':m.name}:{}),...(style==='icon'&&!on||state?{'data-tip':[m.name,state].filter(Boolean).join(' · ')}:{}),...(on?popup('dialog'):{}),'aria-keyshortcuts':'Alt+ArrowLeft Alt+ArrowRight'},
      style!=='text'||on?wbIcon(m.icon):null,style==='icon'&&!on?null:el('span',{class:'truncate'},m.name),m.locked?wbIcon('lock',12):null,
      m.changed||m.gone?el('i',{class:'wb-dot warn','aria-hidden':'true'}):dirty?el('i',{class:'wb-dot','aria-hidden':'true'}):null,state?el('span',{class:'sr-only'},', '+state):null,on?wbIcon('chevron-down',12):null);
    b.addEventListener('click',()=>{if(m.id===store.meta.id)viewMenu(b);else store.open(m.id);});
    b.addEventListener('keydown',e=>{if(!e.altKey||e.key!=='ArrowLeft'&&e.key!=='ArrowRight')return;e.preventDefault();e.stopPropagation();shift(m.id,e.key==='ArrowLeft'?-1:1);});
    b.addEventListener('dragstart',e=>{held=m.id;e.dataTransfer?.setData('text/plain',m.name);});b.addEventListener('dragend',()=>{held='';list.querySelectorAll('.over').forEach(n=>n.classList.remove('over'));});
    b.addEventListener('dragover',e=>{if(!held||held===m.id)return;e.preventDefault();b.classList.add('over');});b.addEventListener('dragleave',()=>b.classList.remove('over'));
    b.addEventListener('drop',e=>{if(!held)return;e.preventDefault();const ids=store.tabs.map(t=>t.id),down=ids.indexOf(held)<ids.indexOf(m.id);store.move(held,down?ids[ids.indexOf(m.id)+1]||'':m.id);});
    return b;};
  /** Update only dirty dot, sr-only state and tip in place when the tab set and selection did not change. */
  const patchTabState=(b:HTMLElement,m:ViewMeta,on:boolean,style:TabStyle)=>{
    const dirty=on?store.dirty:store.isDirty(m.id),state=stateOf(m,dirty);
    const tip=style==='icon'&&!on||state?[m.name,state].filter(Boolean).join(' · '):'';
    if(tip){if(b.dataset.tip!==tip)b.dataset.tip=tip;}else if('tip' in b.dataset)delete b.dataset.tip;
    const wantWarn=!!(m.changed||m.gone),wantDot=wantWarn||dirty,dot=b.querySelector<HTMLElement>(':scope>.wb-dot');
    const sr=b.querySelector<HTMLElement>(':scope>.sr-only'),chev=on?b.lastElementChild:null;
    if(wantDot){
      if(!dot){const d=el('i',{class:wantWarn?'wb-dot warn':'wb-dot','aria-hidden':'true'});if(sr)sr.before(d);else if(chev&&chev.tagName==='svg')chev.before(d);else b.append(d);}
      else dot.classList.toggle('warn',wantWarn);
    }else dot?.remove();
    const wantSr=state?', '+state:'';
    if(wantSr){
      if(!sr){const s=el('span',{class:'sr-only'},wantSr);if(chev&&chev.tagName==='svg')chev.before(s);else b.append(s);}
      else if(sr.textContent!==wantSr)sr.textContent=wantSr;
    }else sr?.remove();
  };
  const shift=(id:string,by:-1|1)=>{const ids=store.tabs.map(t=>t.id),i=ids.indexOf(id),to=i+by;if(to<0||to>=ids.length)return;store.move(id,by<0?ids[to]:ids[to+1]||'');list.querySelector<HTMLElement>(`[data-tab="${CSS.escape(id)}"]`)?.focus();};
  const draw=()=>{
    const tabs=store.tabs,style=store.tabStyle,error=store.error;
    const struct=JSON.stringify([style,store.meta.id,!!error,tabs.map(m=>[m.id,m.name,m.icon,m.locked,m.changed,m.gone,m.scope,m.builtin])]);
    if(struct===lastStruct&&list.children.length===tabs.length){
      tabs.forEach((m,i)=>patchTabState(list.children[i] as HTMLElement,m,m.id===store.meta.id,style));
      fit();refreshMenu(bar);return;
    }
    lastStruct=struct;
    const had=(document.activeElement as HTMLElement|null)?.closest('.wb-tab')&&bar.contains(document.activeElement)?(document.activeElement as HTMLElement).dataset.tab:'';
    list.replaceChildren(...tabs.map(tabOf));
    failed.replaceChildren(...(error?[wbIcon('triangle-alert',14),'Saved views unavailable',wbButton('Retry',null,()=>attempt(()=>store.refresh()),{kind:'link'})]:[]));failed.hidden=!error;
    if(had)list.querySelector<HTMLElement>(`[data-tab="${CSS.escape(had)}"]`)?.focus();fit();refreshMenu(bar);};
  /** Tabs with no room are in All views: from the end, never the open one, which is cut only when it
   *  has no room on its own. All views is always there: a colleague may have shared one since. The page draws this bar again with each
   *  change, so what its parts measure is kept for as long as the same tabs are shown, or until the font they are drawn in
   *  has arrived. */
  function fit(room=lastRoom){const tabs=[...list.children] as HTMLElement[];
    const key=lastStruct;
    const dotsNow=tabs.map(t=>!!t.querySelector(':scope>.wb-dot'));
    if(parts?.key!==key||!parts.sure&&fonts?.status!=='loading'){
      if(!bar.isConnected)return;
      for(const t of tabs)t.hidden=false;list.classList.remove('tight');
      // Measure the CSS dot and gap with the tabs once. Changing the dirty state can then fit either direction
      // without reading geometry after the search has updated the list.
      const probe=el('i',{class:'wb-dot','aria-hidden':'true'});bar.append(probe);
      const css=getComputedStyle(tabs[0]||list),dotWidth=probe.getBoundingClientRect().width+(parseFloat(css.columnGap)||0);
      const maxWidth=parseFloat(css.maxWidth)||Infinity;
      const wide=(n:Element)=>n.getBoundingClientRect().width;
      const step=(a?:Element,b?:Element)=>{if(!a||!b)return 0;const x=a.getBoundingClientRect(),y=b.getBoundingClientRect();
        return Math.max(0,y.left-x.right,x.left-y.right);};
      const outer=step(list,more),beside=([...bar.children] as HTMLElement[]).filter(n=>n!==list&&n!==more&&n!==probe&&!n.hidden);
      parts={key,tabs:tabs.map(wide),dots:dotsNow,dotWidth,maxWidth,gap:step(tabs[0],tabs[1]),more:wide(more)+outer,beside:beside.reduce((n,x)=>n+wide(x)+outer,0),sure:fonts?.status!=='loading'};
      room=wide(bar);probe.remove();}
    if(!room)return;lastRoom=room;
    const {gap,dots}=parts!,free=room-parts!.beside;
    const widthOf=(i:number)=>{const {tabs:widths,dotWidth,maxWidth}=parts!;
      return widths[i]>=maxWidth?maxWidth:Math.min(maxWidth,widths[i]+(Number(dotsNow[i])-Number(dots[i]))*dotWidth);};
    let used=tabs.reduce((n,_,i)=>n+widthOf(i)+gap,-gap);
    const left=free-parts!.more;
    for(let i=tabs.length-1;i>=0;i--){const shut=used>left&&tabs[i].getAttribute('aria-selected')!=='true';if(tabs[i].hidden!==shut)tabs[i].hidden=shut;if(shut)used-=widthOf(i)+gap;}
    list.classList.toggle('tight',used>left);}

  /** The views as they are now: the open menu is read again with the tabs, and stays open when the page redraws the bar. */
  const entries=(_more:HTMLElement,close:()=>void):MenuEntry[]=>{
    const item=(m:ViewMeta,run:()=>void):MenuEntry=>{const b=el('button',{type:'button',role:'menuitemradio',class:'menu-item','aria-checked':String(m.id===store.meta.id)},wbIcon(m.icon),el('span',{},m.name),el('span',{class:'hint'},[store.isDefault('personal',m.id)?'Opens first for you':store.isDefault('department',m.id)?'Opens first for everyone':'',m.changed?'Changed by someone else':m.locked?'Locked':''].filter(Boolean).join(', ')));b.addEventListener('click',()=>{close();run();});return b;};
    const part=(group:string,list:ViewMeta[],run:(m:ViewMeta)=>void)=>list.length?[{group,items:list.map(m=>item(m,()=>run(m)) as HTMLElement)}]:[];
    const open=(m:ViewMeta)=>store.open(m.id),shown=store.tabs;
    return [...part('Ready-made',shown.filter(m=>m.builtin),open),...part('Department',shown.filter(m=>!m.builtin&&m.scope==='department'),open),...part('Only you',shown.filter(m=>!m.builtin&&m.scope==='personal'),open),
      ...part('Without a tab',store.hiddenTabs,m=>{store.hide(m.id,false);store.open(m.id);})];};
  menuSource(bar,entries);
  function allViews(){attempt(()=>store.look());menu(more,'All views',close=>entries(more,close),{keep:'.wb-tabs [data-focus-key="wb:All views"]'});}
  function newView(){popover(add,(panel,close)=>{panel.classList.add('wb-pop');
    const name=el('input',{type:'text',maxlength:160,'aria-label':'View name',placeholder:'Name','data-autofocus':''}) as HTMLInputElement;
    panel.append(el('h2',{class:'wb-pop-title'},'New view'),el('div',{class:'wb-name'},name),tiles('Layout',layoutsFor(store.page,!!o.planner).map(l=>({key:l.key as string,label:l.label,icon:l.icon,tip:l.tip})),null,k=>{
      const l=layoutsFor(store.page,!!o.planner).find(x=>x.key===k)!;let part:Record<string,unknown>={layout:k};
      if(store.page==='schedule'){const v=scheduleDefaults();setLayout(v,k as ScheduleView['layout']);v.axes={};part=v as unknown as Record<string,unknown>;}
      const said=name.value.trim()||l.label;close();attempt(()=>store.add(said,l.icon,part));},{action:true}));},{label:'New view',edits:true});}

  function viewMenu(anchor:HTMLElement){popover(anchor,(panel,close)=>{panel.classList.add('wb-pop','wb-view-menu');
    let picking=false;
    const act=(label:string,glyph:WbIcon,run:()=>unknown,x:{danger?:boolean;why?:string}={})=>{const b=el('button',{type:'button',class:'menu-item'+(x.danger?' danger':''),...(x.why?{'aria-disabled':'true','data-tip':x.why}:{})},wbIcon(glyph),el('span',{},label));
      b.addEventListener('click',()=>{if(x.why)return;close();attempt(run);});return b;};
    const draw=()=>{const m=store.meta,mine=m.builtin||m.canEdit,readOnly='Only a coordinator can change this view.',id=m.id;
      const name=el('input',{type:'text',value:m.name,maxlength:160,'aria-label':'View name',disabled:!mine||!!m.gone}) as HTMLInputElement;
      let asked='';const rename=()=>{const to=name.value.trim();if(to&&to!==store.meta.name&&to!==asked){asked=to;attempt(()=>store.rename(to).catch(e=>{asked='';throw e;}));}};
      name.addEventListener('change',rename);name.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();rename();close();}});
      const ids=store.tabs.map(t=>t.id),at=ids.indexOf(id),save=mine&&!m.changed&&!m.locked;
      panel.replaceChildren(el('div',{class:'wb-name'},wbIconButton('Change icon',m.icon,()=>{picking=!picking;draw();},{cls:'boxed',size:18,attrs:{'aria-expanded':String(picking)}}),name),
        ...(picking?[iconPicker('Icon',m.icon,i=>{attempt(()=>store.setIcon(i));picking=false;draw();})]:[]),
        ...(m.changed?[el('p',{class:'wb-note warn'},'Changed by someone else.'),act('Show it as it is now','history',()=>store.discard())]:[]),
        ...(m.gone?[el('p',{class:'wb-note warn'},'Deleted by someone else. Save it to keep it.')]:[]),
        ...(store.dirty?[...(save?[act(m.scope==='department'&&!m.builtin&&!m.gone?'Save for everyone':'Save','save',()=>store.save())]:[]),act('Save as a new view','plus',()=>saveAs(store)),...(m.gone?[]:[act('Undo changes','rotate-ccw',()=>store.discard())]),el('hr',{class:'menu-sep'})]:[]),
        act('View settings','sliders-horizontal',()=>openSettings(store,'main')),act('Duplicate','copy',()=>store.duplicate()),act('Copy link','link',()=>copyLink(store)),
        act(m.locked?'Unlock':'Lock',m.locked?'lock-open':'lock',()=>store.lock(!m.locked)),
        act('Move left','chevron-left',()=>shift(id,-1),{why:at===0?'Already first.':''}),act('Move right','chevron-right',()=>shift(id,1),{why:at===ids.length-1?'Already last.':''}),el('hr',{class:'menu-sep'}),
        toggleRow('Opens first for me','pin',store.isDefault('personal'),on=>attempt(async()=>{await store.setDefault('personal',on);draw();})),
        ...(store.canShare?[toggleRow('Opens first for everyone','flag',store.isDefault('department'),on=>attempt(async()=>{await store.setDefault('department',on);draw();}),{why:!store.isDefault('department')&&m.scope!=='department'?'Share it with everyone first.':''}),
          toggleRow('Everyone can see it','users',m.scope==='department',on=>attempt(async()=>{await store.share(on);draw();}),{why:m.builtin?'Ready-made views are already there for everyone. Duplicate it to share your own.':!m.canEdit?readOnly:''})]:[]),
        ...(store.ownDefaultSet&&!store.isDefault('personal')?[act('Use the department’s first view','undo-2',()=>store.setDefault('personal',false))]:[]),el('hr',{class:'menu-sep'}),
        el('div',{class:'wb-inline'},el('span',{},'Tabs show'),segmentRow<TabStyle>('Tabs show',[['both','Both'],['icon','Icon'],['text','Name']],store.tabStyle,s=>{store.setTabStyle(s);draw();})),
        ...(ids.length>1?[el('hr',{class:'menu-sep'}),act('Hide tab','eye-off',()=>{const next=ids[at-1]||ids[at+1];store.open(next);store.hide(id,true);}),
          ...(m.builtin||m.gone?[]:[act('Delete view','trash-2',()=>store.remove(),{danger:true,why:m.canEdit?'':readOnly})])]:[]));
    };
    draw();},{label:'View'});}
  let was=store.dirty;const off=store.on(what=>{if(what==='tabs'||store.dirty!==was)draw();was=store.dirty;}),stop=observeSize(bar,(_bar,size)=>fit(size.width));
  fonts?.addEventListener?.('loadingdone',refit);
  untilLeft(bar,()=>{off();stop();fonts?.removeEventListener?.('loadingdone',refit);});
  draw();return bar;
}
/** Everything that hides something, off. */
export const unhide=(v:any)=>{v.search='';v.searchOptions=null;v.filter=null;v.hiddenGroups=[];if('status' in v){v.status=[];v.weekdays=v.window=null;v.layers.mine=false;}else v.quick=[];};
export const showAll=(store:ViewStore<any>)=>store.change(unhide,{showing:true});

const pendingSearch=new WeakMap<ViewStore<any>,string>();
/** Search, Filter, Group, Sort and View settings, with Save and Undo changes while there are some. */
export function viewTools(store:ViewStore<any>,host:ToolsHost):HTMLElement{
  const bar=el('div',{class:'wb-tools',role:'group','aria-label':'View'}),save=el('div',{class:'wb-save'});
  const input=panelSearch(host.search.label,host.search.placeholder||'Search');input.maxLength=120;input.dataset.focusKey='wb:search';
  let wait=0,frame=0;
  const cancelPending=()=>{clearTimeout(wait);wait=0;if(frame){cancelAnimationFrame(frame);frame=0;}};
  const send=()=>{cancelPending();const value=pendingSearch.get(store);if(value===undefined)return;if(value===store.view.search||store.change((v:any)=>{v.search=value;}))pendingSearch.delete(store);};
  const sendAfterPaint=()=>{cancelPending();if(typeof requestAnimationFrame==='function'){frame=requestAnimationFrame(()=>{frame=0;wait=window.setTimeout(send,0);});}else wait=window.setTimeout(send,0);};
  input.addEventListener('input',()=>{pendingSearch.set(store,input.value.trim());cancelPending();wait=window.setTimeout(send,250);});input.addEventListener('keydown',e=>{if(e.key==='Enter')sendAfterPaint();});input.addEventListener('blur',()=>{if(wait||frame)send();});
  const options=host.search.options?searchOptionControls({...host.search.options,value:()=>store.view.searchOptions||undefined,set:next=>void store.change((v:any)=>{v.searchOptions=next||null;})},input,send,'wb-search-options'):null;
  const box=el('div',{class:'wb-search'},...(options?.nodes||[wbIcon('search')]),input);
  const tool=(page:string,label:string,glyph:WbIcon)=>{const words=el('span',{class:'truncate'}),b=el('button',{type:'button',class:'wb-ib wb-tool','data-page':page,'data-focus-key':'wb:tool:'+page},wbIcon(glyph),words);
    b.addEventListener('click',()=>openSettings(store,settingsPage(store)===page?'':page));
    let last='';
    return {b,say:(value:string,on:boolean)=>{const exp=String(settingsPage(store)===page),sig=`${on?1:0}|${exp}|${value}`;if(sig===last)return;last=sig;
      words.textContent=on?value:'';words.hidden=!on;b.classList.toggle('on',on);const name=value?`${label}: ${value}`:label;b.setAttribute('aria-label',name);b.dataset.tip=name;b.setAttribute('aria-expanded',exp);}};};
  const filter=tool('filter','Filter','filter'),group=tool('group','Group','layers'),sort=tool('sort','Sort','arrow-up-down'),main=tool('main','View settings','sliders-horizontal');
  // Staff have nothing to filter by.
  bar.append(save,box,...(store.page==='rules'||host.planner||host.fields().length?[filter.b]:[]),group.b,sort.b,main.b);
  let lastSaveSig='';
  const sync=()=>{const v=store.view,off=host.search.off?.()||'',m=store.meta,schedule='status' in v,search=pendingSearch.get(store)??v.search;
    if(document.activeElement!==input&&input.value!==search)input.value=search;
    const disabled=!!off,ph=off||host.search.placeholder||'Search';
    if(input.disabled!==disabled)input.disabled=disabled;if(input.placeholder!==ph)input.placeholder=ph;
    box.classList.toggle('on',!!search);options?.sync();
    // Only read collection filter fields when the view actually has condition rules to label.
    const hasFilter=!!v.filter?.conditions?.length;
    const said=filterWords(store,hasFilter?host.fields():[],host.groupWords);filter.say(said,!!said);
    const g=v.group==='none'?'':schedule?WB_DIMS.find(d=>d.key===v.group)?.label||'':rulesGroupName(v);
    group.say(g,false);sort.say(v.sort.length?sortName(v.sort[0].key):'',v.sort.length>0);main.say('',false);
    const hideSort=!schedule&&v.mode!=='rules';if(sort.b.hidden!==hideSort)sort.b.hidden=hideSort;  // what to settle has one order
    const saveSig=store.dirty?`${m.gone?1:0}|${m.canEdit?1:0}|${m.changed?1:0}|${m.locked?1:0}|${m.scope}|${m.builtin?1:0}`:'';
    if(saveSig!==lastSaveSig){
      lastSaveSig=saveSig;
      const at=save.contains(document.activeElement);
      save.replaceChildren(...(store.dirty?[...(m.gone?[]:[wbIconButton('Undo changes to this view','rotate-ccw',()=>store.discard())]),
        m.canEdit&&!m.changed&&!m.locked?wbButton(m.scope==='department'&&!m.builtin&&!m.gone?'Save for everyone':'Save',null,()=>store.save(),{kind:'primary'}):wbButton('Save as new',null,()=>saveAs(store),{kind:'primary'})]:[]));
      if(at&&!save.contains(document.activeElement))returnFocus(openerOf(save.querySelector('button')||main.b));
    }};
  const off=store.on(sync),offLeaving=store.leaving(send),offPanel=onSettings(store,sync);untilLeft(bar,()=>{off();offLeaving();offPanel();});
  sync();return bar;
}
/** What is hidden, in words, and the way to show it: never a list that only looks short. */
export function filteredStrip(store:ViewStore<any>,host:ToolsHost):HTMLElement{
  const strip=el('div',{class:'wb-strip',role:'status'});
  let searchCountNode:HTMLElement|null=null,searchChipBtn:HTMLElement|null=null,searchChipText:HTMLElement|null=null,lastMode='';
  const draw=()=>{const v=store.view,{shown,of,noun}=host.counts(),countWords=`${shown} of ${of} ${of===1?noun[0]:noun[1]}`;
    const hasFilter=!!v.filter?.conditions?.length;
    const onlySearch=!!v.search&&!(v.status?.length)&&!(v.quick?.length)&&!hasFilter&&!v.hiddenGroups.length&&!v.layers?.mine&&!v.weekdays&&!v.window;
    // Fast in-place update while typing in search with no other active filters: avoids tearing down and rebuilding the strip on every letter.
    if(onlySearch&&lastMode==='search-only'&&searchCountNode&&searchChipBtn&&searchChipText&&searchChipBtn.isConnected){
      const text=`Search: ${v.search}`;
      if(searchCountNode.textContent!==countWords)searchCountNode.textContent=countWords;
      if(searchChipText.textContent!==text){searchChipText.textContent=text;searchChipBtn.setAttribute('aria-label',`Remove ${text}`);searchChipBtn.dataset.focusKey='wb:strip:'+text;}
      if(strip.hidden)strip.hidden=false;
      return;
    }
    const fields=hasFilter?host.fields():[];
    // What was pressed is gone: the next one has the keyboard, or Filter when nothing is hidden any more.
    const show=(edit:(x:any)=>void)=>()=>{const at=[...strip.querySelectorAll('button')].indexOf(document.activeElement as HTMLButtonElement);store.change(edit,{showing:true});draw();
      if(at>=0)returnFocus(openerOf(strip.querySelectorAll('button')[Math.min(at,Math.max(strip.querySelectorAll('.wb-chip').length-1,0))]||document.querySelector<HTMLElement>('.wb-tools [data-page=filter]')));},chips:HTMLElement[]=[],chip=(text:string,remove:()=>void)=>{const span=el('span',{class:'truncate'},text),b=el('button',{type:'button',class:'wb-chip on','aria-label':`Remove ${text}`,'data-focus-key':'wb:strip:'+text},span,wbIcon('x',12));b.addEventListener('click',remove);chips.push(b);return {b,span};};
    searchCountNode=null;searchChipBtn=null;searchChipText=null;
    if(v.search){const c=chip(`Search: ${v.search}`,show(x=>{x.search='';x.searchOptions=null;}));if(onlySearch){searchChipBtn=c.b;searchChipText=c.span;}}
    for(const s of v.status||[])chip(STATUS_FILTERS.find(x=>x.key===s)!.name,show(x=>{x.status=x.status.filter((y:string)=>y!==s);}));
    for(const s of v.quick||[])chip(QUICK_RULES.find(x=>x.key===s)!.name,show(x=>{x.quick=x.quick.filter((y:string)=>y!==s);}));
    const all=v.filter?.conditions||[],each=v.filter?.match!=='any'||all.length<2,words=(tree:Conditions)=>treeWords(tree,fields,host.groupWords);
    if(each)all.forEach((c:any,i:number)=>chip(words({match:'all',conditions:[c]}),show(x=>{x.filter.conditions.splice(i,1);if(!x.filter.conditions.length)x.filter=null;})));
    else if(all.length)chip(words(v.filter),show(x=>{x.filter=null;}));
    if(v.hiddenGroups.length)chip(v.hiddenGroups.length===1?'1 group hidden':`${v.hiddenGroups.length} groups hidden`,show(x=>{x.hiddenGroups=[];}));
    if(v.layers?.mine)chip('Only my duties',show(x=>{x.layers.mine=false;}));
    if(v.weekdays)chip(`Without ${daysHidden(v)}`,show(x=>{x.weekdays=null;}));if(v.window)chip(`${v.window.start}–${v.window.end}`,show(x=>{x.window=null;}));
    const nextMode=!chips.length?'empty':onlySearch?'search-only':'other';
    if(nextMode==='empty'&&lastMode==='empty'){if(!strip.hidden)strip.hidden=true;return;}
    lastMode=nextMode;
    strip.hidden=!chips.length;
    if(!chips.length){strip.replaceChildren();return;}
    searchCountNode=el('span',{class:'wb-strip-count'},countWords);
    strip.replaceChildren(searchCountNode,...chips,wbButton('Show all',null,show(unhide),{kind:'link'}));};
  draw();return Object.assign(strip,{refresh:draw});
}
