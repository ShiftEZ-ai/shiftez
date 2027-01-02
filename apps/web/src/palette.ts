import {el,icon,button,takeAway,releaseToasts,openerOf,returnFocus,type IconName} from './dom.js';
import {announce,plural} from './dom.js';
import {couldntLoad} from './dom.js';  // a failed read's words (DL-045)

export interface PaletteItem {group:string;label:string;hint?:string;icon:IconName;keywords?:string;run:()=>unknown}
interface SearchText extends Pick<PaletteItem,'label'|'keywords'|'group'> {
  lower:string;labelKey:string;lowerText?:string;textKey?:string;
}
export const compactSearch=(text:string)=>text.normalize('NFKD').replace(/\p{M}/gu,'').toLowerCase().replace(/[^\p{L}\p{N}]/gu,'');

/** The caller supplies permitted sources. Remote searches replace results only while this query and menu are current. */
export function openPalette(items:PaletteItem[],load?:(query:string)=>Promise<PaletteItem[]>):(next:PaletteItem[])=>void{
  const stale=document.querySelector<HTMLDialogElement>('dialog.palette');if(stale){stale.close();releaseToasts(stale);stale.remove();}
  const previous=openerOf(document.activeElement as HTMLElement|null);
  const input=el('input',{type:'search','aria-label':'Search pages, people and actions',placeholder:'Search',autocomplete:'off',maxlength:'160',role:'combobox','aria-expanded':'true','aria-controls':'palette-list'});
  const list=el('ul',{class:'palette-list',id:'palette-list',role:'listbox','aria-label':'Results'});
  const status=el('div',{class:'palette-foot',role:'status','aria-live':'polite',hidden:true});
  const dialog=el('dialog',{class:'palette','aria-label':'Command menu'},
    // No key legend (N-19): the Esc chip says how to leave, on a desktop only (app.css).
    el('div',{class:'palette-search'},icon('search'),input,el('kbd',{},'Esc')),list,status);
  let active=0,shown:PaletteItem[]=[],drawn='',serial=0,saying=0,timer:ReturnType<typeof setTimeout>|undefined,loading=false;
  // A pending load can outlive its dialog. Release the rows on dismissal and on external close (e.g. another menu).
  const searchText:(SearchText|undefined)[]=[];
  const discard=()=>{serial++;clearTimeout(timer);window.clearTimeout(saying);searchText.length=0;items=[];shown=[];};
  dialog.addEventListener('close',discard);
  const close=()=>{discard();takeAway(dialog);returnFocus(previous);};
  const run=(item:PaletteItem)=>{
    close();
    // The existing dialog owner decides whether Cancel may close it. A dirty refusal must not run the action.
    for(const open of [...document.querySelectorAll<HTMLDialogElement>('dialog[open]')].reverse()){
      if(!open.classList.contains('dialog'))return;
      open.dispatchEvent(new Event('cancel',{cancelable:true}));if(open.isConnected)return;
    }
    item.run();
  };
  /** How many results there are, said once typing pauses and the answer is there. */
  const sayCount=(n:number)=>{window.clearTimeout(saying);if(loading||!input.value.trim())return;
    saying=window.setTimeout(()=>{if(dialog.isConnected)announce(n?plural(n,'result'):'No matches',true);},400);};
  const render=()=>{
    const q=input.value.trim().toLowerCase(),key=q&&compactSearch(q);
    if(searchText.length>items.length)searchText.length=items.length;
    // Several words match each on its own, at a word's start, in any order: "synthetic 4" finds "Synthetic clinician 4".
    const split=(s:string)=>s.split(/[^\p{L}\p{N}]+/u),words=split(q).filter(Boolean);
    const every=(parts:string[])=>words.every(w=>parts.some(x=>x.startsWith(w)));
    const score=(item:PaletteItem,i:number)=>{
      // Replies rebuild items and callers can edit them in place. Reuse only text, never an action or a score.
      const {label:original,keywords,group}=item;
      let entry=searchText[i];
      if(entry&&(entry.label!==original||entry.keywords!==keywords||entry.group!==group))entry=searchText[i]=undefined;
      if(!q)return 0;
      if(!entry){
        const lower=original.toLowerCase();
        entry=searchText[i]={label:original,keywords,group,lower,labelKey:compactSearch(lower)};
      }
      const {lower:label,labelKey}=entry;
      if(label===q||key&&labelKey===key)return 0;
      if(label.startsWith(q)||key&&labelKey.startsWith(key))return 1;
      // A word's start counts as the start. Only split possible matches or multiword queries.
      const contains=label.includes(q);
      if(words.length>1?every(split(label)):contains&&split(label).some(w=>w.startsWith(q)))return 1;
      if(contains||key&&labelKey.includes(key))return 2;
      // Only the substring checks ignore case. Word prefixes use the original keywords and group.
      const text=`${label} ${keywords||''} ${group}`;
      if((entry.lowerText??=text.toLowerCase()).includes(q)||key&&(entry.textKey??=compactSearch(text)).includes(key))return 3;
      return words.length>1&&every(split(text))?3:4;
    };
    // Groups stay together (one heading each), the group with the best match first, then in the order given.
    const scored=items.map((item,i)=>({item,i,score:score(item,i)})).filter(x=>x.score<4),best=new Map<string,[number,number]>();
    for(const x of scored){const b=best.get(x.item.group);if(!b||x.score<b[0])best.set(x.item.group,[x.score,b?b[1]:x.i]);}
    const rank=(x:typeof scored[number])=>best.get(x.item.group)!;
    // A search shows at most 8 of a group, so one long group (a rule's lines, many rotas) cannot hide the others.
    const per=new Map<string,number>(),fits=(g:string)=>!q||(per.set(g,(per.get(g)||0)+1).get(g)!<=8);
    shown=scored.sort((a,b)=>rank(a)[0]-rank(b)[0]||rank(a)[1]-rank(b)[1]||a.score-b.score||a.i-b.i).filter(x=>fits(x.item.group)).slice(0,40).map(x=>x.item);
    active=Math.min(active,Math.max(0,shown.length-1));sayCount(shown.length);
    if(!shown.length){drawn='';input.removeAttribute('aria-activedescendant');list.replaceChildren(el('li',{class:'palette-empty',role:'presentation'},loading?'Searching…':'No matches. Try a page name, a person or an action.'));return;}
    // The server's answer most often lists what is there already: rows that say the same stay, and take the new items.
    const said=JSON.stringify(shown.map(x=>[x.group,x.label,x.hint,x.icon]));
    if(said===drawn){mark();return;}
    drawn=said;let group='';const rows:HTMLElement[]=[];
    shown.forEach((item,i)=>{
      if(item.group!==group){group=item.group;rows.push(el('li',{class:'palette-group',role:'presentation'},group));}
      const row=el('li',{class:'palette-item',role:'option',id:`palette-${i}`,'aria-selected':String(i===active)},el('span',{class:'icon-chip','aria-hidden':'true'},icon(item.icon)),el('span',{class:'truncate'},item.label),item.hint?el('span',{class:'hint'},item.hint):null);
      row.addEventListener('mousemove',()=>{if(active!==i){active=i;sync();}});
      row.addEventListener('click',()=>run(shown[i]));rows.push(row);
    });
    list.replaceChildren(...rows);
    input.setAttribute('aria-activedescendant',`palette-${active}`);
  };
  const mark=()=>{list.querySelectorAll('.palette-item').forEach(n=>n.setAttribute('aria-selected',String(n.id===`palette-${active}`)));input.setAttribute('aria-activedescendant',`palette-${active}`);};
  const sync=()=>{if(!shown.length)return;mark();list.querySelector(`#palette-${active}`)?.scrollIntoView({block:'nearest'});};
  const search=()=>{
    if(!load){render();return;}clearTimeout(timer);const turn=++serial,query=input.value.trim();loading=true;
    list.setAttribute('aria-busy','true');status.hidden=false;status.replaceChildren('Searching…');render();
    timer=setTimeout(async()=>{
      if(!dialog.isConnected||turn!==serial)return;
      try{const next=await load(query);if(!dialog.isConnected||turn!==serial)return;items=next;status.hidden=true;}
      catch{if(!dialog.isConnected||turn!==serial)return;status.replaceChildren(couldntLoad('some results'),' ',button('Retry search',()=>{input.focus();search();},'ghost small'));}
      finally{if(dialog.isConnected&&turn===serial){loading=false;list.removeAttribute('aria-busy');render();}}
    },150);
  };
  input.addEventListener('input',()=>{active=0;search();});
  input.addEventListener('keydown',e=>{
    if(e.isComposing)return;
    if(e.key==='ArrowDown'){e.preventDefault();active=Math.min(active+1,Math.max(0,shown.length-1));sync();}
    else if(e.key==='ArrowUp'){e.preventDefault();active=Math.max(active-1,0);sync();}
    else if(e.key==='Enter'&&shown[active]){e.preventDefault();run(shown[active]);}
  });
  // Search inputs otherwise consume Escape to clear the query before the dialog receives a close request.
  dialog.addEventListener('keydown',e=>{if(e.key==='Escape'&&!e.defaultPrevented&&!e.isComposing){e.preventDefault();e.stopPropagation();close();}});
  dialog.addEventListener('cancel',e=>{e.preventDefault();close();});
  dialog.addEventListener('click',e=>{if(e.target===dialog)close();});
  search();document.body.append(dialog);dialog.showModal();input.focus();
  return next=>{if(dialog.isConnected){items=next;render();}};
}
