/** Configuration's side: the settings search, and the areas with the sections of the open ones. */
import {announce,button,el,icon,panelSearch,type IconName} from './dom.js';
import {AREA_ICONS,CONFIG_GROUPS,areaOf,kindLabel} from './config_kinds.js';
import type {Found} from './settings_search.js';

/** With this few sections there is nothing to fold: every area stays open. */
const FOLD_OVER=10;
/** The areas opened by hand; the shown section's area is always open. Kept while the app is open (a redraw keeps them). */
let openAreas=new Set<string>();
export const forgetAreas=()=>{openAreas=new Set();};
const showArea=(head:HTMLElement,body:HTMLElement)=>{const open=head.classList.contains('here')||openAreas.has(head.dataset.area!);head.setAttribute('aria-expanded',String(open));body.hidden=!open;};
/** The menu of an arriving section was built before its read: an area opened while it was read is open in it too. */
export const syncAreas=(scope:ParentNode)=>scope.querySelectorAll<HTMLElement>('.config-area').forEach(h=>showArea(h,h.nextElementSibling as HTMLElement));
/** One group per area, its sections under it. An area is a disclosure: opening one never leaves the page shown. */
export function areaList(kinds:readonly string[],shown:string,item:(kind:string)=>HTMLElement):HTMLElement[]{
  const folds=kinds.length>FOLD_OVER,here=areaOf(shown);
  return CONFIG_GROUPS.filter(([,list])=>list.some(k=>kinds.includes(k))).map(([label,list],i)=>{
    const items=list.filter(k=>kinds.includes(k)).map(item);
    if(label==='Start')return el('div',{class:'config-group config-start'},...items);
    const id=`config-area-${i}`,body=el('div',{class:'config-area-items',id},...items),glyph=()=>icon((AREA_ICONS as Record<string,IconName>)[label]||'settings');
    if(!folds)return el('div',{class:'config-group'},el('span',{class:'config-group-label'},label),body);
    const head=el('button',{type:'button',class:'config-area','aria-controls':id},glyph(),el('span',{},label),icon('chevronRight'));
    // The shown section stays in view, so its area does not fold away.
    head.addEventListener('click',()=>{if(label===here)return;if(!openAreas.delete(label))openAreas.add(label);showArea(head,body);});
    head.dataset.area=label;
    if(label===here)head.classList.add('here');
    showArea(head,body);return el('div',{class:'config-group'},head,body);
  });
}

/** The menu as one closed row, "Messages & alerts › Notifications", where the page is too narrow for it at the side (a
 *  side panel is open, app.css): a press opens the menu under it, and choosing a section closes it again. */
export function menuRow(shown:string,label=kindLabel(shown)):HTMLElement{
  const area=areaOf(shown),glyph=(AREA_ICONS as Record<string,IconName>)[area];
  const row=el('button',{type:'button',class:'config-here','aria-expanded':'false'},icon(glyph||'settings'),el('span',{class:'sr-only'},'Settings menu: '),
    el('span',{class:'config-here-words'},glyph?el('span',{class:'config-here-area'},area):null,glyph?el('span',{class:'config-here-step'},' › '):null,el('span',{class:'config-here-section'},label)),icon('chevronDown'));
  const open=(to:boolean)=>{row.setAttribute('aria-expanded',String(to));row.closest('.config-side')?.classList.toggle('menu-open',to);};
  row.addEventListener('click',()=>open(row.getAttribute('aria-expanded')!=='true'));
  row.addEventListener('keydown',e=>{if(e.key==='Escape'&&row.getAttribute('aria-expanded')==='true'){e.stopPropagation();open(false);}});
  return row;
}

/** The settings search: a combobox over the section menu. Typing lists settings by name with where they are and what
 *  they do; Enter or a click opens the section at the setting. `open`: goes there. */
let typed='';
/** A search being typed while its section was still loading goes on in the box that replaced it. */
export function resumeFinding(scope:ParentNode){
  const input=typed?scope.querySelector<HTMLInputElement>('.set-find-input'):null;if(!input||input.value)return;
  input.value=typed;input.focus({preventScroll:true});input.setSelectionRange(typed.length,typed.length);input.dispatchEvent(new Event('input'));
}
export function settingsFinder(find:(query:string)=>Found[],open:(found:Found)=>unknown):HTMLElement{
  const input=panelSearch('Search settings','Search settings',()=>show(),'set-find-input');  // its Esc clears what is typed, which closes the list
  for(const [k,v] of Object.entries({role:'combobox',spellcheck:'false',maxlength:'100','aria-expanded':'false','aria-controls':'set-find-list','aria-autocomplete':'list','data-focus-key':'settings-find'}))input.setAttribute(k,v);
  const list=el('ul',{class:'set-find-list',id:'set-find-list',role:'listbox','aria-label':'Settings found'}),panel=el('div',{class:'set-find-panel',hidden:true},list);
  const box=el('div',{class:'set-find',role:'search'},el('span',{class:'set-find-box'},icon('search'),input),panel);
  let found:Found[]=[],at=0;
  const close=()=>{panel.hidden=true;input.setAttribute('aria-expanded','false');input.removeAttribute('aria-activedescendant');};
  const mark=()=>{[...list.querySelectorAll('[role=option]')].forEach((n,i)=>n.setAttribute('aria-selected',String(i===at)));
    if(found.length)input.setAttribute('aria-activedescendant',`set-find-${at}`);list.querySelector(`#set-find-${at}`)?.scrollIntoView({block:'nearest'});};
  const go=(f:Found)=>{input.value=typed='';close();void open(f);};
  const show=()=>{
    typed=input.value;const q=typed.trim();if(!q){close();return;}
    found=find(q);at=0;panel.hidden=false;input.setAttribute('aria-expanded','true');
    list.replaceChildren(...found.map((f,i)=>{
      const place=f.key?[areaOf(f.kind),kindLabel(f.kind)]:[areaOf(f.kind)];
      const row=el('li',{role:'option',id:`set-find-${i}`,class:'set-find-item','aria-selected':'false'},el('span',{class:'set-find-name'},f.label),
        el('span',{class:'set-find-place'},place.filter(Boolean).join(' › ')),f.line?el('span',{class:'set-find-line'},f.line):null);
      row.addEventListener('mousemove',()=>{if(at!==i){at=i;mark();}});
      row.addEventListener('mousedown',e=>e.preventDefault());  // the box keeps focus until the choice is made
      row.addEventListener('click',()=>go(f));return row;}));
    if(!found.length){input.removeAttribute('aria-activedescendant');list.replaceChildren(el('li',{class:'set-find-none',role:'presentation'},`No setting matches “${q}”. Try another word for it.`));announce('No matching settings',true);return;}
    announce(`${found.length} found. ${found[0].label}`,true);mark();
  };
  input.addEventListener('focus',()=>{if(input.value.trim())show();});
  input.addEventListener('keydown',e=>{
    if(e.isComposing)return;
    if(e.key==='ArrowDown'&&found.length&&!panel.hidden){e.preventDefault();at=Math.min(at+1,found.length-1);mark();}
    else if(e.key==='ArrowUp'&&found.length&&!panel.hidden){e.preventDefault();at=Math.max(at-1,0);mark();}
    else if(e.key==='Enter'){e.preventDefault();if(!panel.hidden&&found[at])go(found[at]);}
  });
  // Taken off the page by the section arriving is not leaving: resumeFinding goes on with what was typed.
  box.addEventListener('focusout',e=>{if(box.contains(e.relatedTarget as Node|null))return;queueMicrotask(()=>{if(box.isConnected){typed='';close();}});});
  return box;
}

const words=(n:Element)=>(n.getAttribute('aria-label')||n.textContent||'').replace(/\s+/g,' ').trim();
/** Brings a setting on the shown page into view, marks it for a moment and puts focus on its control. False when the
 *  page does not show it (a feature that is off): the section is still the right place. */
export function revealSetting(pane:HTMLElement,f:Pick<Found,'key'|'label'|'tab'|'aim'>):boolean{
  if(f.tab)pane.querySelector<HTMLElement>(`[role=tab][id$="-${f.tab}-tab"]`)?.click();
  const shown=(n:Element)=>n.getClientRects().length>0,aim=f.aim||f.label;
  const spot=pane.querySelector(`[data-setting="${CSS.escape(f.key)}"]`)
    ||[...pane.querySelectorAll('label,legend,dt,figcaption,h3,h4,.set-name,input[aria-label],select[aria-label],[role=radiogroup][aria-label]')].find(n=>shown(n)&&words(n)===aim)
    ||[...pane.querySelectorAll('label .check-text>span')].find(n=>shown(n)&&words(n)===aim);
  if(!spot)return false;
  const row=spot.closest<HTMLElement>('.set-row,.field,.checkbox,tr,fieldset,figure,.panel')||spot as HTMLElement;
  const control=spot.matches('input,select')?spot as HTMLElement:spot instanceof HTMLLabelElement&&spot.control||row.querySelector<HTMLElement>('.set-control :is(input,select,button):not(:disabled)')||row.querySelector<HTMLElement>('input:not(:disabled,[type=hidden]),select:not(:disabled),button:not(:disabled,[data-help])');
  row.scrollIntoView({block:'center'});
  if(control&&!(control as HTMLInputElement).disabled)control.focus({preventScroll:true});else{row.tabIndex=-1;row.focus({preventScroll:true});}
  row.classList.remove('set-found');void row.offsetWidth;row.classList.add('set-found');
  row.addEventListener('animationend',()=>row.classList.remove('set-found'),{once:true});
  return true;
}
/** The menu marks this section as the chosen one, at once: what was pressed is told before anything is read. */
export const markSection=(scope:ParentNode,shown:string)=>scope.querySelectorAll<HTMLElement>('.config-nav [data-section]').forEach(b=>{const on=b.dataset.section===shown;
  b.classList.toggle('active',on);if(on)b.setAttribute('aria-current','page');else b.removeAttribute('aria-current');});
/** The side as the page's skeleton shows it: the search and every section, usable before any count is known. The pane
 *  waits, never the menu: `go` is not awaited, so the pressed button does not turn busy. */
export const waitingSide=(kinds:readonly string[],shown:string,go:(kind:string)=>unknown,finder?:HTMLElement)=>{
  const side=el('div',{class:'config-side'},finder||null,menuRow(shown),el('nav',{class:'tabs config-nav','aria-label':'Configuration sections'},
    ...areaList(kinds,shown,k=>button(kindLabel(k),()=>{markSection(side,k);go(k);},'secondary',{class:'button','data-section':k}))));
  markSection(side,shown);return side;};
