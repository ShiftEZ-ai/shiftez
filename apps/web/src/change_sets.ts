// The change lists read for published rotas: forgotten and counted from any page, shown by published_changes.ts.
import {outcomeData} from './api.js';
import type {ReadOutcome} from './api.js';
import type {Row} from './types.js';
import type {ChangeSet} from './published_changes_api.js';

// The change lists read this visit, per publication, with explicit loaded/empty/unavailable outcome.
export const sets=new Map<string,ReadOutcome<ChangeSet>>(),reading=new Set<string>();
// Lists somebody else may have changed since they were read.
export const stale=new Set<string>();
/** Whether changes waiting for approval are marked on the rota (planners read them; app.ts followAccess). */
export const holdsChanges=()=>[...sets.values()].some(s=>!!outcomeData(s)?.changes.length);
/** SW3-B-05: a decision on the amendment itself (resubmit, approve, return) changes its changes' state: read again. */
export const forgetChanges=(pub:string|null|undefined)=>{if(!pub)return;sets.delete(pub);if(reading.has(pub))stale.add(pub);};
/** Whether a coordinator may change this published session now (not ended, not cancelled, its rota not archived). */
export const changeable=(s:Row)=>!s.cancelled&&!s.rota_archived&&Date.parse(s.end)>Date.now();
