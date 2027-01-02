/** The ways in to Send feedback: the reporter on error messages, Ctrl Shift F, and openFeedback. The form, the picture and
 *  the My feedback page load with the first press, or while the browser is idle. */
import {setProblemReporter} from './dom.js';
import {lazy,loadStyle} from './lazy.js';
import {snapshot,type Snapshot} from './feedback_capture.js';
import type {Me} from './types.js';

/** The shell's side of feedback: who is signed in and how to move around (set once by app.ts). */
export interface FeedbackHost{me:()=>Me|null;navigate:(target:string)=>void;zone:()=>string;pageLabel:(route:string)=>string}
export let host:FeedbackHost|null=null;
export const SHORTCUT='Ctrl Shift F';
export const feedbackForm=lazy(async()=>{const [m]=await Promise.all([import('./feedback.js'),loadStyle('feedback.css')]);return m;});
export const openFeedback=feedbackForm.opens('openFeedback');
export const feedbackPage=feedbackForm.call('feedbackPage');
/** For lazy.ts warm: the form, then what its picture needs. */
export const feedbackAhead={ahead:()=>feedbackForm.ahead().then(m=>m.warmPicture())};
/** Sets up every way in: the error reporter on toasts and notices, and the keyboard shortcut. */
export function installFeedback(h:FeedbackHost){
  host=h;
  setProblemReporter({available:()=>!!host?.me()&&!document.querySelector('.fb-dialog'),report:error=>{
    // The message goes with this press: the page is copied now, while it is still on it, not when the form has come.
    let shot:Snapshot|undefined;try{shot=snapshot();}catch{/* the form tries again and says why it cannot */}
    openFeedback({kind:'problem',error,shot});}});
  document.addEventListener('keydown',e=>{
    if(!host?.me()||!(e.ctrlKey||e.metaKey)||!e.shiftKey||e.altKey||e.key.toLowerCase()!=='f')return;
    e.preventDefault();openFeedback();
  });
}
