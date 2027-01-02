/** The one pager for lists and panels. It needs only dom.ts, so a form can page its rows without the collection view. */
import {button,el,iconButton,PAGE_WHY} from './dom.js';

export interface PagerSpec{
  /** Show the pager (omit to show whenever hasPrevious || hasNext). */
  show?:boolean;
  /** Range or page label shown between controls (e.g. "Page 2 of 5", "1–100 of 107", "1–50"). */
  status:string;
  hasPrevious:boolean;
  hasNext:boolean;
  onPrevious:()=>unknown;
  onNext:()=>unknown;
  /** Chevron icon buttons (default) or worded secondary buttons. */
  style?:'icon'|'button';
  /** Button variant class when style is 'button' (default 'secondary small'). */
  buttonClass?:string;
  prevLabel?:string;
  nextLabel?:string;
  /** Announce the status label as role="status" when true. */
  statusRole?:boolean;
  /** Disable both controls while a page read is in flight. */
  loading?:boolean;
}
/** Shared collection pager: renders one `.dt-pager` control bar for both client-paged and server-paged lists. */
export function renderPager(host:HTMLElement,spec:PagerSpec):HTMLElement{
  host.classList.add('dt-pager');
  const visible=spec.show??(spec.hasPrevious||spec.hasNext);
  if(!visible){host.replaceChildren();return host;}
  const prevLabel=spec.prevLabel||'Previous page',nextLabel=spec.nextLabel||'Next page';
  const prevDisabled=!!spec.loading||!spec.hasPrevious,nextDisabled=!!spec.loading||!spec.hasNext;
  const prev=spec.style==='button'
    ?button(prevLabel,spec.onPrevious,spec.buttonClass??'secondary small',{disabled:prevDisabled,why:PAGE_WHY.first})
    :iconButton(prevLabel,'chevronLeft',spec.onPrevious,{disabled:prevDisabled});
  const next=spec.style==='button'
    ?button(nextLabel,spec.onNext,spec.buttonClass??'secondary small',{disabled:nextDisabled,why:PAGE_WHY.last})
    :iconButton(nextLabel,'chevronRight',spec.onNext,{disabled:nextDisabled});
  const label=spec.status?el('span',{class:'muted',...(spec.statusRole?{role:'status'}:{})},spec.status):null;
  host.replaceChildren(prev,...(label?[label]:[]),next);
  return host;
}
export interface MorePagerSpec{
  show:boolean;
  /** Optional summary text before the button (e.g. "Showing 50 of 120"). */
  status?:string;
  label:string;
  onMore:()=>unknown;
  buttonClass?:string;
}
/** Shared progressive ("Show more") collection pager on the same `.dt-pager` container. */
export function renderMorePager(host:HTMLElement,spec:MorePagerSpec):HTMLElement{
  host.classList.add('dt-pager');
  if(!spec.show){host.hidden=true;host.replaceChildren();return host;}
  host.hidden=false;
  host.replaceChildren(...(spec.status?[el('span',{class:'muted'},spec.status)]:[]),button(spec.label,spec.onMore,spec.buttonClass??'secondary small'));
  return host;
}
