/** What is drawn, prepared or under way from a rota (panels, exports, changes) belongs to one visit: this reader, with
 *  this access. When either changes the visit ends: what listens to its signal closes, and a late reply goes nowhere. */
import {ApiError,onSessionReset} from './api.js';

let visit=new AbortController();
export const rotaVisit=():AbortSignal=>visit.signal;
export function endRotaVisit():void{const old=visit;visit=new AbortController();old.abort();}
onSessionReset(endRotaVisit);

/** `call` for as long as `signal` lasts: once it has ended nothing is sent, and a reply or refusal still on its way
 *  becomes PAGE_LEFT, which every caller already ignores (api.ts sessionChanged). */
export const within=<A extends unknown[],R>(signal:AbortSignal,call:(...args:A)=>Promise<R>)=>async(...args:A):Promise<R>=>{
  const left=()=>{if(signal.aborted)throw new ApiError('PAGE_LEFT','The page that asked for this was left.',0);};
  left();
  try{const reply=await call(...args);left();return reply;}catch(error){left();throw error;}
};
