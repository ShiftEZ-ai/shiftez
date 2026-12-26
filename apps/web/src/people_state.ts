// How the People grid is drawn, as the person or a saved view chose it: read from an address before the grid
// (planner_people.ts) has loaded.
import {LAYER_DEFAULTS} from './planner_logic.js';

type Group='rank'|'tag'|'team'|'none';
type Sort='hours-desc'|'hours-asc'|'name'|'name-desc';
// Viewer choices for this page visit (not saved). The planner's collection toolbar sets find, group and sort.
export const state={find:'',group:'rank' as Group,sort:'hours-desc' as Sort,collapsed:new Set<string>(),/** Schedule's Leave & wishes layer. */leave:LAYER_DEFAULTS.leave,/** Its Rotations layer. */rotations:LAYER_DEFAULTS.rotations};
export const peopleView=state;
export const PEOPLE_GROUPS=[{key:'rank',label:'Rank'},{key:'tag',label:'Tag'},{key:'team',label:'Supervision team'}];
export const PEOPLE_SORTS=[{key:'hours',label:'Hours'},{key:'name',label:'Name'}];
