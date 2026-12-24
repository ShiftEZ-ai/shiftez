import {onSessionReset,SESSION_CHANGED_MESSAGE,sessionKey} from './api.js';
import {couldntLoad,NotLoaded,refused} from './dom.js';
import {busyAs,READ_TIMEOUT} from './loading.js';

/** A list a form needs before it can save: the people of a day, the earlier drafts. */
export interface NeededRead{
  /** As it is said: "the people list". */
  name:string;
  /** The reading on its way, if one is. */
  pending:()=>Promise<unknown>|undefined;
  /** Why it is not there although no reading is on its way; undefined once it is. */
  failed:()=>unknown;
  again:()=>Promise<unknown>;
  /** Everything Save would send, as chosen now. */
  chosen:()=>string;
  /** Throws, in words, when this form may no longer save. */
  allowed?:()=>void;
}

/** A press on Save that comes sooner than a list the form needs waits for it, and its button says so. Then the save goes on
 *  as always. It ends without one when anything chosen changes meanwhile, by the person or by the list itself (somebody who
 *  is not in it goes), when the form or the account goes, and when the list does not come. */
export async function untilLoaded(form:HTMLFormElement,read:NeededRead):Promise<void>{
  const missing=()=>{const why=read.failed();
    return refused(why)?why as Error:new NotLoaded(`${couldntLoad(read.name)} Nothing was saved.`,read.again);};
  if(!read.pending()){if(read.failed())throw missing();return;}
  const chosen=read.chosen(),account=sessionKey(),submit=form.querySelector<HTMLButtonElement>('button[type=submit][aria-busy]');
  let end!:(why:unknown)=>void;
  const ended=new Promise<never>((_,reject)=>{end=reject;});
  const look=()=>{
    if(!form.isConnected)throw new Error('');
    if(account!==sessionKey())throw new Error(SESSION_CHANGED_MESSAGE);
    read.allowed?.();
    if(chosen!==read.chosen())throw new Error(`This changed while ${read.name} loaded. Nothing was saved. Check it, then save again.`);
  };
  const looked=()=>{try{look();}catch(why){end(why);}};
  const signs=['input','change','supervisors-stale'],reset=onSessionReset(()=>queueMicrotask(looked));
  for(const sign of signs)form.addEventListener(sign,looked);
  const limit=window.setTimeout(()=>end(missing()),READ_TIMEOUT);
  busyAs(submit,`Waiting for ${read.name}…`);
  try{
    // A later reading takes the place of an earlier one: the newest counts.
    await Promise.race([ended,(async()=>{for(let on=read.pending();on;on=read.pending())await on;})()]);
    look();
    if(read.failed())throw missing();
  }finally{
    window.clearTimeout(limit);reset();busyAs(submit);
    for(const sign of signs)form.removeEventListener(sign,looked);
  }
}
