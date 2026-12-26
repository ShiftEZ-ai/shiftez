/** The sign-in over a kept page (app.ts showResumeDialog). While it stands only the sign-in can be used: every key, copy,
 *  drop and step through the history is held here, before anything else hears it, so a shortcut added anywhere waits by
 *  itself. app.ts imports this module first: listeners on the window are heard in the order they were added. */
let cover:HTMLDialogElement|null=null,watch:MutationObserver|null=null;
let from:HTMLElement|null=null,place:Parameters<HTMLInputElement['setSelectionRange']>|null=null,title='',ours='',moved=false,later:(()=>unknown)|null=null;
export const covered=()=>!!cover;
/** Runs `run` now, or once the sign-in is finished (the last one asked for). */
export function onceUncovered(run:()=>unknown){if(cover)later=run;else run();}
/** Puts `dialog` over the page and hides the page (app.css). `name` sets the tab's title. */
export function coverPage(dialog:HTMLDialogElement,name:()=>void){
  document.querySelector('dialog.palette')?.dispatchEvent(new Event('cancel',{cancelable:true}));  // an open search closes itself
  from=document.activeElement as HTMLElement|null;
  const {selectionStart:start,selectionEnd:end,selectionDirection:way}=(from??{}) as HTMLInputElement;  // null in a number or a date
  place=typeof start==='number'?[start,end,way??undefined]:null;title=document.title;cover=dialog;
  // The keys of the sign-in form end with it. The browser may close a dialog by itself (a repeated Escape, Back on a phone).
  dialog.addEventListener('keydown',e=>{if(e.key==='Escape')e.preventDefault();e.stopPropagation();});
  dialog.addEventListener('cancel',e=>e.preventDefault());
  dialog.addEventListener('close',()=>{if(cover===dialog&&!dialog.open&&dialog.isConnected)dialog.showModal();});
  dialog.showModal();
  document.documentElement.toggleAttribute('data-signin-cover',true);
  document.getSelection?.()?.removeAllRanges();
  name();ours=document.title;
  watch??=new MutationObserver(seen=>{if(seen.some(r=>r.target!==cover&&(r.target as HTMLDialogElement).open))raise();});
  watch.observe(document.documentElement,{subtree:true,attributes:true,attributeFilter:['open']});
}
/** A window that opened late on the page behind goes under the cover. */
function raise(){
  if(!cover)return;
  const at=document.activeElement as HTMLElement|null,typing=cover.contains(at)?at:null;
  if(cover.open)cover.close();
  cover.showModal();typing?.focus({preventScroll:true});
}
/** Lifts the cover; the caller removes its dialog. `same`: for the same account the focus returns to where it was,
 *  and what was asked for meanwhile (an alert's link, else Back or Forward) follows. */
export function uncover(same=false){
  const dialog=cover,back=from,caret=place,run=later,went=moved;if(!dialog)return;
  cover=from=place=later=null;moved=false;watch?.disconnect();
  // Closed while the page is still hidden: a closing window hands the focus back without the caret, and then no key is typed.
  if(dialog.open)dialog.close();
  document.documentElement.removeAttribute('data-signin-cover');
  if(!same)return;
  if(document.title===ours)document.title=title;
  const at=document.activeElement;
  if((!at||at===document.body||dialog.contains(at))&&back?.isConnected)back.focus({preventScroll:true});
  if(caret&&back&&document.activeElement===back)(back as HTMLInputElement).setSelectionRange(...caret);
  setTimeout(()=>{if(run)run();else if(went)window.dispatchEvent(new HashChangeEvent('hashchange'));});
}
if(typeof window!=='undefined'&&typeof window.addEventListener==='function'){
  const hold=(types:string[],hear:(e:Event,inside:boolean)=>void)=>{for(const type of types)window.addEventListener(type,e=>{
    if(cover)hear(e,e.target instanceof Node&&cover.contains(e.target));},true);};
  // In the form a key types, and the browser's own keys (copy, paste, select all) still work: only the app hears no shortcut.
  hold(['keydown','keypress','keyup'],(e,inside)=>{const k=e as KeyboardEvent;
    if(!inside||k.ctrlKey||k.metaKey||k.altKey||/^F\d+$/.test(k.key))e.stopImmediatePropagation();});
  hold(['copy','cut','paste','dragstart','dragover','drop','contextmenu'],(e,inside)=>{if(!inside){e.stopImmediatePropagation();e.preventDefault();}});
  hold(['popstate','hashchange'],e=>{moved=true;e.stopImmediatePropagation();});
}
