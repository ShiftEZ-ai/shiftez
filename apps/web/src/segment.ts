/** The labelled row of buttons in every view menu. */
import {el} from './dom.js';

export type Options=[string,string][];
/** A labelled single-choice row of buttons that marks the choice in place (the popover stays open across the redraw).
 *  Each choice redraws the schedule, so arrow keys only move focus; Enter or Space chooses. */
export function segment(label:string,options:Options,value:string,pick:(key:string)=>void,after?:()=>void):HTMLElement[]{
  const g=el('div',{class:'segmented dt-layouts',role:'radiogroup',activation:'manual','aria-label':label},...options.map(([k,t])=>{
    const b=el('button',{type:'button',role:'radio','aria-checked':String(k===value)},t);
    b.addEventListener('click',()=>{if(b.getAttribute('aria-checked')==='true')return;g.querySelectorAll('[role=radio]').forEach(n=>n.setAttribute('aria-checked',String(n===b)));pick(k);after?.();});return b;}));
  return [el('div',{class:'dt-pop-label'},label),g];
}
