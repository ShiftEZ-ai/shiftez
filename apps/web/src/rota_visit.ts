/** What is prepared from the rota on screen (an export) belongs to one visit: this reader, with this access, to the version
 *  shown. When one of them changes the visit ends, and what listens to its signal closes. */
import {onSessionReset} from './api.js';

let visit=new AbortController();
export const rotaVisit=():AbortSignal=>visit.signal;
export function endRotaVisit():void{const old=visit;visit=new AbortController();old.abort();}
onSessionReset(endRotaVisit);
