// What pages other than the export dialog read of an export: CSV text, who is away, the published source and what a check is worth.
import type {FilterName} from './export_filtered.js';
import type {PublishedScheduleSource,ScheduleExportPublished} from './generated.js';

/** Convert a generated PublishedScheduleSource (carrying `sequence` and `in_force_until`) into the export source contract. */
export function publishedExportSource(src:Pick<PublishedScheduleSource,'id'|'sequence'|'in_force_until'>,current=true):ScheduleExportPublished{
  return {kind:'published',id:src.id,sequence:src.sequence,current,in_force_until:src.in_force_until};
}
export {csvCell,csvText} from './csv_text.js';
/** Blocking leave on the days asked: person → the days away (a group image says Away alone, never the type). */
export function awayMap(entries:{person_id:string;first:string;last:string}[],days:string[]):Map<string,Set<string>>{
  const out=new Map<string,Set<string>>(),on=[...days].sort();if(!on.length)return out;
  for(const a of entries){if(a.last<on[0]||a.first>on.at(-1)!)continue;
    let m=out.get(a.person_id);if(!m)out.set(a.person_id,m=new Set());
    for(const d of on)if(d>=a.first&&d<=a.last)m.add(d);}
  return out;
}
/** What a draft's check is worth, said beside the mark: '' while it is of the draft as it is now. */
export const checkWorth=(checked:boolean,current:boolean):string=>!checked?'Not checked':current?'':'Check out of date';
/** Said of published days whose live cover could not be read, on screen and on paper: their open places are the stored check's. */
export const PUBLICATION_CHECK='Showing the check from publication';
const KIND:Record<string,string>={person_ids:'by person',tags:'by tag'},only=(kind:string):FilterName=>({text:kind,full:kind});
/** The page's own filters (`key`: a name's field; `mentions`: whether the nameless one, of several conditions, asks for a field) and its search. */
export function filterNames(active:readonly {name:string;value:string}[],key:(name:string)=>string|undefined,mentions:(key:string)=>boolean,search:string):FilterName[]{
  const named=active.flatMap(({name,value}):FilterName[]=>{
    const kinds=name?[KIND[key(name)||'']].filter(Boolean):Object.keys(KIND).filter(mentions).map(k=>KIND[k]);
    return kinds.length?kinds.map(only):[{text:value,full:name?`${name}: ${value}`:value}];});
  return search?[...named,only('by search')]:named;
}
