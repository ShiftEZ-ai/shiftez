/** The people a cohort, rotation type, skill or tag filtered the Schedule to (its details' Show on Schedule), so every
 *  place that lists the filters says them as one ("Cohort 1, 16 people") while exactly those people are the filter. */
import {onSessionReset} from './api.js';

let shown:{key:string;label:string}|null=null;
const keyOf=(ids:readonly string[])=>[...ids].sort().join();
export const setPeopleGroup=(ids:readonly string[],label:string)=>{shown={key:keyOf(ids),label};};
/** A filter's values in one phrase, or null where each value is said on its own (conditionFilter's `group`). */
export const peopleGroupWords=(field:string,ids:readonly string[]):string|null=>field==='person_ids'&&shown&&keyOf(ids)===shown.key?shown.label:null;
onSessionReset(()=>{shown=null;});
