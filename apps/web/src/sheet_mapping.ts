import {sha256Text} from './api.js';
import {BULK_LIMITS,ROLE_NAMES,type PasteMapping} from './generated.js';
import type {SheetField} from './sheet.js';
import type {Me} from './types.js';
import type {SavedView} from './table_view.js';

export type MappingView=SavedView<{paste:PasteMapping}>;
export type Use='match'|'value'|'';
export type PasteScope={collection:string;me:Me;read:(key:string)=>Promise<MappingView[]>};

/** A layout is the complete set of unambiguous headings, independent of clipboard order. Fingerprint field
 * semantics but never choices (people, tags, etc. are looked up again in the current preview). */
export async function pasteLayout({collection,me}:PasteScope,adding:boolean,fields:SheetField[],header:string[],
  fold:(s:string)=>string,identity?:(key:string)=>boolean,named?:string){
  if(!header.length||header.length>BULK_LIMITS.paste_columns)return;
  const keys=header.map(h=>fold(h).trim());
  if(keys.includes('')||new Set(keys).size!==keys.length)return;
  const table_key='paste-'+(adding?'add-':'change-')+collection;
  const roles=ROLE_NAMES.filter(role=>me.roles.includes(role)).sort();
  if(!roles.length||roles.length!==me.roles.length)return;
  const schema=fields.map(f=>[f.key,f.label,f.kind,f.editable,f.related,f.required,f.creatable,f.maxLength,f.integer,f.lastDay,
    adding?f.key===named:!!identity?.(f.key)]);
  const headings=header.map(s=>s.normalize('NFC').trim().toLowerCase().replace(/\s+/g,' '));
  const indices=new Map(headings.map((h,i)=>[h,i]));
  if(indices.size!==header.length)return;
  const sorted=[...headings].sort(),order=sorted.map(h=>indices.get(h)!);
  const name=await sha256Text(JSON.stringify([me.organisation.id,me.department.id,me.identity_id,roles,table_key,schema,sorted]));
  const positions=new Map(fields.map((f,i)=>[f.key,i]));
  function encode(goes:string[],uses:Use[]):PasteMapping|undefined{
    const chosen=goes.filter(Boolean);
    if(!uses.includes('value')||(adding?uses.includes('match'):!uses.includes('match'))||new Set(chosen).size!==chosen.length)return;
    const columns=order.map(c=>{
      const use=uses[c],field=positions.get(goes[c]);
      return use&&field!==undefined?{field,use}:null;
    });
    return {roles,columns};
  }
  function restore(view:MappingView){
    const paste=view.definition.paste;
    if(view.scope!=='personal'||view.name!==name||!Array.isArray(paste?.columns)||paste.columns.length!==order.length)return;
    const goes=header.map(()=>''),uses:Use[]=header.map(()=>'');
    for(const [i,column] of paste.columns.entries()){
      if(!column)continue;
      const field=fields[column.field];
      if(!Number.isSafeInteger(column.field)||!field||column.use==='value'&&!field.editable||!['match','value'].includes(column.use))return;
      goes[order[i]]=field.key;uses[order[i]]=column.use;
    }
    if(!encode(goes,uses)||JSON.stringify(roles)!==JSON.stringify(paste.roles))return;
    return {goes,uses};
  }
  return {table_key,name,encode,restore};
}
