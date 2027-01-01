import {el,icon,button,formButton,popup,whenPageMounts,desktopNotice,withIcon,armed,field,area,select,check,multiPick,popover,menuItem,empty,note,notify,announce,plural,formatDate,departmentDateTime,footerStatus,liftFooterStatus,alive,phoneQuery,labelOf,departmentToday,EMPTY_DASH,type Choice} from './dom.js';
import type {Catalogues} from './types.js';
import {dateValue,lastDayIncluded,lastIncludedDate} from './date_picker.js';
import {request,instant,onSessionReset,sessionChanged} from './api.js';
import {dataTable,type SheetLayout,tableAsOf,tableAsOfReady,tableFilters,tableFiltered,tableSearch,tableSort,tableServerConditions,type Column} from './table_view.js';
import {type Context} from './forms.js';
import {skeleton} from './loading.js';
import {PERMISSIONS,type Conditions} from './generated.js';
import {BULK_COLLECTIONS,TABLE_CONDITION_DEFINITIONS} from './generated_tables.js';
import {pasteDialog,readValue,LEAVE_IMPORT_NOTE,type AddRows} from './sheet_paste.js';
import {leaveChanges} from './leave_return.js';
import {parseTable,toTable,joinValues} from './table_text.js';
import {bulkContext,bulkSettings,bulkRows,canRead,nounOf,lineSelection,LAST_DAY,editAction} from './bulk.js';
import {runBulk,openChange,switchesOff,type BulkBody} from './bulk_change.js';
import {recordText,isStructured} from './record_text.js';
import {openPicker} from './picker.js';
import {sessionKey} from './api.js';

// ---- The registry (design §3.2a): record types, their fields and related columns, from generated contracts ----
type Spec={label:string;kind:'date'|'multi'|'scalar';how:readonly string[];required:boolean;nullable:boolean;schema:any};
type Entry={label:string;catalogue:string|null;fields:Record<string,Spec>;columns:Record<string,{label:string;read_only:boolean}>;
  related_columns:Record<string,{label:string;collection:string;field:string;read_only:boolean}>;
  actions:Record<string,{kind:string;destructive:boolean;governed:boolean;roles:readonly string[]}>;parent_of:Record<string,string>;
  status?:{options:{value:string;label:string}[];defaults:string[]}};
const REGISTRY=BULK_COLLECTIONS as unknown as Record<string,Entry>;

/** A column of the Sheet: a field of the record type (editable when the registry marks it bulk) or a related record's
 *  field (Person › Rank, Clinic › Tags), shown as read-only context. Ids are shown by the name of their record. */
export type SheetField={key:string;label:string;kind:'text'|'number'|'date'|'datetime'|'select'|'multi'|'toggle'|'other';editable:boolean;
  related?:boolean;choices?:Choice[];required?:boolean;creatable?:boolean;maxLength?:number;integer?:boolean;
  /** An end stored as the day after the last day (ends_on): shown, typed and pasted as the last day included. */lastDay?:boolean};
export type SheetRow={id:string;revision:number;[key:string]:unknown};
/** Edits not saved yet, by record: the row they were made on (its revision binds the change) and the new values. */
/** `rebase`: the record was just saved with some of its cells; the cells staged since keep waiting, on the record as
 *  the Sheet next reads it (its new revision). */
export type Staged=Map<string,{row:SheetRow;cells:Map<string,unknown>;pasted?:Set<string>;rebase?:boolean}>;

/** Types the Sheet can edit: a registry entry with bulk fields and an update command. */
// Only types this person may read (the registry's `readers`, the roles the rows endpoint itself allows).
export const sheetTypes=()=>Object.entries(REGISTRY).filter(([k,e])=>Object.keys(e.fields).length&&editAction(k)&&canRead(k)).map(([key,e])=>({key,label:e.label}));
// shortcut: the record type groups are read from the registry's shape (governed → Rules, catalogue → Configuration,
// a person's records → People & permissions, the rest → Rota); a `group` in BULK_COLLECTIONS would replace this.
const groupOf=(key:string)=>{const e=REGISTRY[key],a=editAction(key);
  return a?.governed?'Rules':key==='people'||e.parent_of.people&&!/^(recurring|availability|wishes|sessions)/.test(key)?'People & permissions':e.catalogue&&!e.parent_of.people?'Configuration':'Rota';};

let context:Context|null=null;
/** The app's context (catalogues for names and choices, roles): set as this module comes (openers.ts sheetCode) and by the Bulk editor. */
export const setSheetContext=(ctx:Context)=>{context=ctx;};
const catalogues=():Catalogues=>context?.catalogues||{people:[]};
const cap=(s:string)=>s.replace(/^./,c=>c.toUpperCase());
// Any record id reads as its record's name, whichever list it is in (dynamic: nothing names a catalogue per field).
let names:Map<string,string>|null=null,namesFrom:unknown=null;
const nameOf=(id:string)=>{const c=catalogues();if(namesFrom!==c||!names){names=new Map();namesFrom=c;for(const rows of Object.values(c))if(Array.isArray(rows))for(const r of rows)if(r?.id)names.set(r.id,labelOf(r));}return names.get(id);};
/** The list an id field picks from: <name>_id(s) → the catalogue of that name (person/mentor → people, parent → its
 *  own type), else the catalogue that holds the values already in the column. */
function idChoices(collection:string,key:string,values:unknown[],spec?:Spec):Choice[]{
  const given=spec&&bulkContext().choices(spec as never,key,collection);if(given?.length)return given;
  const c=catalogues(),base=key.replace(/_ids?$/,''),guess=[base==='person'||base==='mentor'?'people':base==='parent'?collection:'',base+'s',base.replace(/y$/,'ies'),'operating_'+base+'s'].filter(Boolean);
  const held=new Set(values.flat().filter(Boolean) as string[]);
  const kind=guess.find(k=>Array.isArray(c[k])&&c[k].length)||Object.keys(c).find(k=>Array.isArray(c[k])&&c[k].some(r=>held.has(r.id)));
  return kind?(c[kind]||[]).filter(r=>r.active!==false||held.has(r.id)).map(r=>({value:r.id,label:labelOf(r)})):[];
}
const isId=(schema:any)=>/0-9a-f\]\{8\}/.test(JSON.stringify(schema||{}).slice(0,200));
const plain=(schema:any)=>(schema?.anyOf||[schema]).find((p:any)=>p?.type!=='null')||schema||{};
const roleOk=(roles:readonly string[]|undefined)=>!!roles?.length&&bulkContext().permits(...roles);

/** The Sheet's columns for a type: its own fields (editable when bulk) and its related columns (read-only). */
export function sheetFields(collection:string,rows:SheetRow[]=[]):SheetField[]{
  const e=REGISTRY[collection];if(!e)return [];
  const editable=roleOk(editAction(collection)?.roles);
  const own=Object.entries({...e.columns,...Object.fromEntries(Object.keys(e.fields).map(k=>[k,{label:e.fields[k].label,read_only:false}]))})
    .filter(([k])=>k!=='id'&&k!=='revision').map(([key,c])=>fieldOf(collection,key,c.label,e.fields[key],rows.map(r=>r[key]),editable));
  const related=Object.entries(e.related_columns).map(([key,c]):SheetField=>({key,label:c.label,related:true,editable:false,
    kind:/_ids$|^tags$/.test(c.field)?'multi':'text'}));
  const status:SheetField[]=collection==='eligibilities'&&e.status?.options?.length
    ?[{key:'status',label:'Status',kind:'select',editable:false,choices:e.status.options.map(o=>({value:o.value,label:o.label}))}]:[];
  return [...own,...related,...status];
}

/** The server-side sort key used before the table has drawn a row. */
function defaultSortKey(fs:SheetField[]):string{
  for(const key of ['person.display_name','display_name','name'])if(fs.some(f=>f.key===key))return key;
  return fs.find(f=>f.key!=='definition'&&!f.related&&['text','number','date','datetime','select','toggle'].includes(f.kind))?.key||'id';
}

/** One field of a type as the Sheet reads, types and pastes it (`values`: the column's values, for its choices). */
function fieldOf(collection:string,key:string,name:string,spec:Spec|undefined,values:unknown[],editable:boolean):SheetField{
  const p=plain(spec?.schema),items=plain(p.items);
  const lastDay=LAST_DAY.has(key);
  const label=lastDay?'Until (included)':cap(name.toLowerCase());
  let kind:SheetField['kind']='text',choices:Choice[]|undefined,creatable=false;
  if(spec?.kind==='date')kind=p.format==='date-time'?'datetime':'date';
  else if(spec?.kind==='multi'){kind='multi';choices=items.enum?items.enum.map((v:string)=>({value:v,label:cap(v.replaceAll('_',' '))})):isId(items)?idChoices(collection,key,values,spec)
    :key==='tags'?(catalogues().tags||[]).map(t=>({value:t.name,label:'#'+t.name})):undefined;creatable=key==='tags';if(!choices&&!creatable)kind='other';}
  else if(p.type==='boolean')kind='toggle';
  else if(p.type==='integer'||p.type==='number')kind='number';
  else if(p.enum){kind='select';choices=p.enum.map((v:string)=>({value:v,label:cap(v.replaceAll('_',' '))}));}
  else if(isId(p)||/_id$/.test(key)){kind='select';choices=idChoices(collection,key,values,spec);}
  else if(spec&&p.type!=='string')kind='other';   // definitions, conditions, numbers: the Change form edits them
  // A read-only structure (an audience, a repeat): shown in words, never typed or pasted.
  if(kind==='text'&&values.some(v=>isStructured(key,v)))kind='other';
  return {key,label,kind,choices,creatable,lastDay,editable:editable&&!!spec&&kind!=='other'&&kind!=='datetime',required:!!spec?.required&&!spec.nullable,maxLength:p.maxLength,integer:p.type==='integer'};
}

// shortcut: the types whose pasted lines may be added as new records are listed here with their create command; an
// `add` action in BULK_COLLECTIONS replaces this list once a third type needs it.
const ADDS:Record<string,{action?:string;kind:string}>={availability:{action:'record',kind:'availability.record'},programme_calendar_entries:{kind:'catalogue.create'}};
/** Add rows for a type (Paste from Excel): the fields a new record is created with, when this person may create one.
 *  From and Until of a leave are pasted as days (Until: the last day included); `dates` are those sent as instants. */
function addFields(key:string){
  const a=ADDS[key],e=REGISTRY[key];if(!a||!e)return null;
  const act=(a.action?e.actions[a.action]:editAction(key)) as unknown as {roles:readonly string[];fields?:Record<string,Spec>}|undefined;
  if(!roleOk(act?.roles))return null;
  const specs=a.action?act?.fields||{}:e.fields,dates=new Set<string>();
  const fields=Object.entries(specs).map(([k,spec])=>{const f=fieldOf(key,k,spec.label,spec,[],true);if(f.kind!=='datetime')return f;
    dates.add(k);return {...f,kind:'date',editable:true,...(k==='end'?{lastDay:true,label:'Until (included)'}:{})} as SheetField;}).filter(f=>f.kind!=='other');
  return {kind:a.kind,catalogue:!a.action,fields,dates,named:'person_id' in specs?'person_id':undefined};
}

/** What a value reads as in a cell, the cell bar and a copy: dates "1 Sep 2026", ids by their record's name. */
export function shownValue(f:SheetField,v:unknown):string{
  if(f.key==='who'||f.key==='where')return recordText(f.key,v,nameOf);
  if(isBlank(v))return EMPTY_DASH;
  const name=(x:unknown)=>f.choices?.find(c=>c.value===x)?.label||(typeof x==='string'&&nameOf(x))||String(x);
  if(f.kind==='date'){const d=String(v).slice(0,10);return formatDate(f.lastDay?lastIncludedDate(d):d,'UTC')||EMPTY_DASH;}
  if(f.kind==='datetime')return departmentDateTime(String(v))||EMPTY_DASH;
  if(f.kind==='toggle')return v?'Yes':'No';
  if(isStructured(f.key,v))return recordText(f.key,v,nameOf);
  if(Array.isArray(v))return joinValues(v.map(name))||EMPTY_DASH;
  return (f.kind==='select'||f.related?name(v):String(v))||EMPTY_DASH;
}
const same=(a:unknown,b:unknown)=>JSON.stringify(a??null)===JSON.stringify(b??null)||isBlank(a)&&isBlank(b);
/** A text field long enough for paragraphs (a description, a note): edited in a text area, never a one-line box. */
const isMultiline=(f:SheetField)=>f.kind==='text'&&(f.maxLength??0)>160;
const isBlank=(v:unknown)=>v==null||v===''||Array.isArray(v)&&!v.length;
/** The row's own title (the record a line is about): its people, else the record's name; a session nobody works is
 *  Unstaffed and a rule line names whom it is for — never an id. */
const titleOf=(r:SheetRow)=>{const p=r['person.display_name'];
  if(Array.isArray(p)?p.length:p!=null&&p!=='')return Array.isArray(p)?joinValues(p.map(String)):String(p);
  const own=r.display_name??r.name??r.title??nameOf(String(r.person_id||''));if(own!=null&&own!=='')return String(own);
  return Array.isArray(r.participants)?'Unstaffed':'who' in r?recordText('who',r.who??{conditions:[]},nameOf):'Record';};

// ---- Staged edits, kept per type across redraws (the list redraws on every filter change) ----
const stagedByType=new Map<string,Staged>(),changedCells=new Set<string>(),shownRows=new Map<string,number>();
/** How many cells are staged in any Sheet (the page's unload guard asks before they would be lost). */
export const sheetStagedCount=()=>[...stagedByType.values()].reduce((a,t)=>a+[...t.values()].reduce((b,s)=>b+s.cells.size,0),0);
const stagedOf=(collection:string)=>{if(!stagedByType.has(collection))stagedByType.set(collection,new Map());return stagedByType.get(collection)!;};
/** Stage values, from a cell edit, fill or paste alike (a value back to what is saved un-stages it). `pasted` is kept with
 *  the cell: see stageReview. */
function stageCells(collection:string,list:{row:SheetRow;key:string;value:unknown}[],pasted=false){
  const staged=stagedOf(collection);
  for(const {row,key,value:v} of list){const e=staged.get(row.id);
    if(same(v,row[key])){e?.cells.delete(key);if(e&&!e.cells.size)staged.delete(row.id);}
    else{const x=e||{row,cells:new Map()};x.cells.set(key,v);staged.set(row.id,x);}
    const now=staged.get(row.id);if(now&&pasted&&now.cells.has(key))(now.pasted??=new Set()).add(key);else now?.pasted?.delete(key);
    changedCells.delete(`${collection}|${row.id}|${key}`);}
}
const pastedStaged=(s:{cells:Map<string,unknown>;pasted?:Set<string>})=>[...s.pasted||[]].filter(k=>s.cells.has(k));
type Outside={lines:number;columns:number;clashes?:number};
/** What pastes left out while their other cells are staged, per type: the bar and Preview name it. */
const outsideOf=new Map<string,Outside>();
function leaveOut(collection:string,x:Outside){
  if(!x.lines&&!x.columns&&!x.clashes)return;const had=outsideOf.get(collection);
  outsideOf.set(collection,{lines:(had?.lines||0)+x.lines,columns:(had?.columns||0)+x.columns,clashes:(had?.clashes||0)+(x.clashes||0)});
}
/** A paste opens Preview, however small, when it did something the person cannot see in the grid: a saved value replaced or
 *  cleared, a value on a row that is not `drawn`, or something left out. Values pasted into empty, drawn cells save at once. */
export const stageReview=(staged:Staged,drawn:ReadonlySet<string>,left?:Outside)=>!!left||[...staged].some(([id,s])=>{
  const keys=pastedStaged(s);return keys.length>0&&(!drawn.has(id)||keys.some(k=>!isBlank(s.row[k])));});
/** Where a block pasted at a cell lands, in a list of `rows` rows (drawn or not) and `cols` columns; `outside` counts the
 *  lines and columns that hold something but have no place there. */
export function landing(block:string[][],at:{r:number;c:number},rows:number,cols:number){
  const cells:{r:number;c:number;text:string}[]=[],wide=new Set<number>();let lines=0;
  block.forEach((line,i)=>{const r=at.r+i;if(r>=rows){if(line.some(s=>s.trim()))lines++;return;}
    line.forEach((text,j)=>{const c=at.c+j;if(c<cols)cells.push({r,c,text});else if(text.trim())wide.add(c);});});
  return {cells,outside:{lines,columns:wide.size}};
}
const outsideWords=(x?:Outside)=>[x?.lines?`${plural(x.lines,'line')} ${x.lines===1?'has':'have'} no row here`:'',
  x?.columns?`${plural(x.columns,'column')} ${x.columns===1?'is':'are'} outside this table`:'',
  x?.clashes?`${plural(x.clashes,'line')} give one record different values`:''].filter(Boolean).join(' · ');
/** A cell's value as the Sheet shows it: the staged one when staged (a staged clear included), else the record's. */
/** The cell editor open in a Sheet: a redraw that replaces the grid (Search, Filter) stages its valid text first. */
let openEdit:(()=>void)|null=null;
const stagedValue=(collection:string,row:SheetRow,key:string)=>{const c=stagedOf(collection).get(row.id)?.cells;return c?.has(key)?c.get(key):row[key];};
/** The staged edits of a type as `bulk.apply` items of the universal change model (one item per record, one change per
 *  cell): the same items the Change form builds (design §2.9 SSOT). */
export function stagedItems(collection:string){
  const a=editAction(collection);
  return {item_kind:a?.kind,governed:!!a?.governed,common:a?.kind==='catalogue.update'?{catalogue:collection}:{},
    items:[...stagedOf(collection).entries()].map(([id,s])=>({target_id:id,expected_revision:s.row.revision,
      changes:[...s.cells].map(([field,value])=>({field,how:isBlank(value)?'clear':'set',...(isBlank(value)?{}:{value})}))}))};
}

/** Preview N changes: the shared Preview → Apply → Results flow (bulk_change.ts) with the staged edits as its items;
 *  applied rows leave the stage and their cells are marked changed. */
function previewStaged(collection:string,table:string,refresh:()=>void,review:boolean){
  const p=stagedItems(collection),staged=stagedOf(collection);
  // Lines of a rule propose one new version per rule from a selection of lines, as Propose a change… does: one set of
  // changes for every line sent.
  // shortcut: lines staged with different changes preview one change at a time; per-line items on the server would lift it.
  // Only rule lines go as lines of their rule version; a rule's own fields (the Rules sheet) are items of that rule.
  const lines=collection==='policy_lines'&&p.item_kind==='rule.propose',changes=p.items[0]?.changes||[];
  if(lines&&p.items.some(i=>JSON.stringify(i.changes)!==JSON.stringify(changes))){notify('Rule lines propose one change for all of them at a time: discard the others, preview this one, then stage the rest.','warning');return;}
  const body={item_kind:p.item_kind,common:p.common,reason:'Edited in the Bulk editor',
    ...(lines?{selection:lineSelection(p.items.map(i=>String(staged.get(i.target_id)?.row.policy_id||'')).filter(Boolean),p.items.map(i=>i.target_id)),changes}:{items:p.items})} as unknown as BulkBody;
  // Switching records off is destructive, as in the Change form: never the light path, Apply is the armed confirm.
  const off=switchesOff(p.items.flatMap(i=>i.changes));
  return runBulk({collection,noun:nounOf(collection),ids:p.items.map(i=>i.target_id),revision:id=>staged.get(id)?.row.revision,rowOf:id=>staged.get(id)?.row,body,governed:p.governed,table,
    ...(off?{destructive:true,verb:'Switch off'}:{}),review,
    ...(outsideOf.has(collection)?{reviewNote:`Not pasted: ${outsideWords(outsideOf.get(collection))}`}:{}),
    title:`Preview ${plural(p.items.reduce((a,i)=>a+i.changes.length,0),'staged change')}`,
    // Applied rows (the stable outcome "changed"), proposals sent for approval ("waiting") and rows that needed no change
    // ("unchanged"): the cells sent leave the stage, unless a newer value was staged in one since (it stays, on the record's
    // new revision). Only applied cells are marked changed (a proposal changes nothing until approved); refused and
    // skipped rows (kept to resolve) stay staged.
    onDone:reply=>{const sent=new Map(p.items.map(i=>[i.target_id,i.changes])),parents=Object.values(REGISTRY[collection]?.parent_of||{});
      for(const r of reply.items as {result:string;target_id?:string|null;after?:Record<string,unknown>}[]){
      const applied=['changed','ready','fixed'].includes(r.result);if(!applied&&r.result!=='waiting'&&r.result!=='unchanged')continue;
      const target=String(r.target_id||'');
      if(applied){const keys=Object.keys(r.after||{});(keys.length?keys:(sent.get(target)||[]).map(c=>c.field)).forEach(k=>changedCells.add(`${collection}|${target}|${k}`));}
      // A proposal's row names the rule its lines belong to: those lines' sent cells leave the stage too.
      for(const id of [target,...[...staged.keys()].filter(x=>x!==target&&parents.some(f=>staged.get(x)!.row[f]===target))]){const s=staged.get(id);
        if(!s)continue;for(const c of sent.get(id)||[])if(same(s.cells.get(c.field),'value' in c?c.value:null))s.cells.delete(c.field);
        if(s.cells.size)s.rebase=true;else staged.delete(id);}}
      refresh();}});
}

const PAGE=100;
const SHEET_KEYS='Arrows move · Shift or Select range extends · Enter or F2 edits · Esc cancels · Ctrl C / Ctrl V copy and paste · drag the corner, Fill down or Ctrl D fills down';

/**
 * The Sheet layout (design §2.9, artboards B2/B4): a collection's rows as a grid (role=grid, one cell in the tab order,
 * arrows move, Shift, drag or Select range extends a range, Enter/F2 edit with the field's standard input in the cell
 * bar, Esc cancels, Ctrl C/V copy and paste, Ctrl D, Fill down or the corner handle fills down). Edits are staged
 * (marked cell, struck "was" value, "changed, not saved" for screen readers) until Preview; Discard is a same-button
 * confirm.
 */
export function sheetGrid(o:{collection:string;table:string;rows:unknown[];refresh:()=>void;columns?:string[];group?:string;sort?:[string,'asc'|'desc']|null;total?:number;offset?:number;onStatus?:(text:string)=>void}):HTMLElement{
  openEdit?.();openEdit=null;
  const rows=o.rows as SheetRow[],fields=sheetFields(o.collection,rows),entry=REGISTRY[o.collection];
  // Without the list's own column choice: the type's fields and the related records' names (the clinic of a permission).
  const titleCol=titleKey();
  const shown=(o.columns||fields.filter(f=>!f.related&&f.key!=='status'||/\.(name|display_name)$/.test(f.key)).map(f=>f.key)).map(k=>fields.find(f=>f.key===k)).filter((f):f is SheetField=>!!f&&f.key!==titleCol);
  function titleKey(){return rows.some(r=>r['person.display_name']!=null)?'person.display_name':fields.some(f=>f.key==='display_name')?'display_name':'name';}
  const cols:(SheetField|null)[]=[null,...shown];   // column 0 is the record, never edited
  // On clinic permissions ordered by person, visually group consecutive rows for the same person while keeping full sr-only names.
  const groupPeople=o.collection==='eligibilities'&&titleCol==='person.display_name'&&(o.group==='person.display_name'||!o.group&&(o.sort===undefined||o.sort?.[0]==='person.display_name'));
  const personKey=(row:SheetRow)=>`${row.person_id??''}\0${titleOf(row)}`;
  const isRepeat=(r:number)=>groupPeople&&r>0&&personKey(rows[r])===personKey(rows[r-1]);
  const isGroupStart=(r:number)=>groupPeople&&r>0&&personKey(rows[r])!==personKey(rows[r-1]);
  const staged=stagedOf(o.collection),canEdit=roleOk(editAction(o.collection)?.roles);
  // Cells staged after an Apply of their record continue from the record as read now (its new revision).
  for(const r of rows){const s=staged.get(r.id);if(s?.rebase){s.row=r;s.rebase=false;}}
  const root=el('div',{class:'sheet'}),cellbar=el('div',{class:'cellbar'}),stageBar=el('div',{class:'stage-bar',role:'status','aria-live':'polite'});
  cellbar.addEventListener('keydown',e=>{if(e.key!=='Escape'||editing)return;
    if(rangePick){e.preventDefault();e.stopPropagation();toggleRange();}
    else if(fillPick){e.preventDefault();e.stopPropagation();toggleFill();}});
  const limit=()=>o.total!==undefined?rows.length:(shownRows.get(o.table)||PAGE);
  const value=(row:SheetRow,f:SheetField)=>stagedValue(o.collection,row,f.key);
  const textOf=(row:SheetRow,f:SheetField|null)=>f?shownValue(f,value(row,f)):titleOf(row);
  const editable=(c:number)=>{const f=cols[c];return canEdit&&f?.editable?f:null;};
  let marked=new Set<HTMLTableCellElement>();const handle=el('span',{class:'fill-handle','aria-hidden':'true'});
  let cells:HTMLTableCellElement[][]=[],cur={r:0,c:0},anchor={r:0,c:0},editing:((keep:boolean)=>void)|null=null;
  /** Fill down by single clicks or taps (WCAG 2.2 SC 2.5.7): where the pattern starts and, once chosen, the pattern. */
  let fillPick:{start:{r:number;c:number};pattern?:{r0:number;r1:number;c0:number;c1:number}}|null=null;
  /** Range selection by single clicks or taps (WCAG 2.2 SC 2.5.7): where the range starts while waiting for its far corner. */
  let rangePick:{r:number;c:number}|null=null;

  const footer=el('span',{class:'footer-total muted'}),ownFooter=o.onStatus?null:footerStatus(footer);
  function draw(){
    const n=Math.min(rows.length,limit()),list=rows.slice(0,n);
    const head=el('tr',{role:'row'},...cols.map((f,i)=>el('th',{scope:'col',role:'columnheader','aria-colindex':String(i+1),class:f?.related?'rel':''},f?f.label:fields.find(x=>x.key===titleKey())?.label||'Record')));
    cells=[];
    const body=el('tbody',{},...list.map((row,r)=>{const tds=cols.map((f,c)=>cell(row,f,r,c));cells.push(tds);
      const nextCont=r+1<list.length&&isRepeat(r+1),nextStart=r+1<list.length&&isGroupStart(r+1);
      const cls=[staged.has(row.id)?'row-staged':'',isGroupStart(r)?'sheet-group-start':'',isRepeat(r)?'sheet-group-cont':'',nextCont?'sheet-before-cont':'',nextStart?'sheet-before-start':''].filter(Boolean).join(' ');
      return el('tr',{role:'row','aria-rowindex':String((o.offset||0)+r+2),'data-row':row.id,class:cls},...tds);}));
    const grid=el('table',{class:'dt-table sheet-grid',role:'grid','aria-label':`${entry?.label||'Records'} sheet`,'aria-multiselectable':'true',
      'aria-rowcount':String((o.total??rows.length)+1),'aria-colcount':String(cols.length),...(canEdit?{}:{'aria-readonly':'true'})},el('thead',{},head),body);
    events(grid);
    const rest=rows.length-n;
    // The focus ring of an edge cell stays inside the scroll box (CSP: a property set, not a style attribute).
    const scroll=el('div',{class:'table-scroll sheet-scroll'},grid);
    root.replaceChildren(cellbar,scroll,
      ...(rest>0?[el('div',{class:'dt-more-row'},button(`Show ${Math.min(rest,PAGE)} more`,()=>{shownRows.set(o.table,limit()+PAGE);const at={...cur};draw();move(at.r,at.c);},'',{class:'link-button'}),
        el('span',{class:'muted'},` · ${rest.toLocaleString()} more ${rest===1?'row':'rows'}`))]:[]),stageBar,
      ...(ownFooter&&!ownFooter.closest('.app-footer')?[ownFooter]:[]));
    cur={r:Math.min(cur.r,n-1),c:Math.min(cur.c,cols.length-1)};anchor={...cur};fillPick=null;rangePick=null;marked=new Set();
    paint(false);paintStage();
  }
  function cell(row:SheetRow,f:SheetField|null,r:number,c:number){
    const tone=f&&(f.kind==='date'||f.kind==='datetime'||f.kind==='number')?' tabular':'';
    const td=el('td',{role:'gridcell',tabindex:'-1','aria-colindex':String(c+1),'aria-selected':'false',class:'cell'+(f?.related?' rel':'')+tone}) as HTMLTableCellElement;
    td.dataset.r=String(r);td.dataset.c=String(c);fill(td,row,f,r);return td;
  }
  function fill(td:HTMLTableCellElement,row:SheetRow,f:SheetField|null,r:number){
    td.classList.remove('is-staged','is-changed','cell-repeat');
    if(!f){const repeat=isRepeat(r);td.classList.toggle('cell-repeat',repeat);
      td.replaceChildren(repeat?el('span',{class:'sr-only'},titleOf(row)):el('strong',{},titleOf(row)));return;}
    if(!canEdit||!f.editable)td.setAttribute('aria-readonly','true');
    const s=staged.get(row.id)?.cells;
    if(s?.has(f.key)){td.classList.add('is-staged');
      td.replaceChildren(el('span',{class:'was'},shownValue(f,row[f.key])),shownValue(f,s.get(f.key)),el('span',{class:'sr-only'},', changed, not saved'));return;}
    const done=changedCells.has(`${o.collection}|${row.id}|${f.key}`);if(done)td.classList.add('is-changed');
    td.replaceChildren(shownValue(f,row[f.key]),...(done?[el('span',{class:'sr-only'},', changed')]:[]));
  }
  /** The cells of these records drawn again (one column of each, or all). */
  const refill=(list:{id:string;key?:string}[])=>{const at=new Map(list.length?cells.map((_,r)=>[rows[r].id,r]):[]);
    for(const {id,key} of list){const r=at.get(id);if(r===undefined)continue;
      cells[r].forEach((td,c)=>{if(key===undefined||cols[c]?.key===key)fill(td,rows[r],cols[c],r);});cells[r][0].parentElement!.classList.toggle('row-staged',staged.has(id));}
    paint(false);paintStage();};
  const range=()=>({r0:Math.min(cur.r,anchor.r),r1:Math.max(cur.r,anchor.r),c0:Math.min(cur.c,anchor.c),c1:Math.max(cur.c,anchor.c)});
  function paint(focus=true){
    if(!cells.length)return;
    const {r0,r1,c0,c1}=range(),multi=r0!==r1||c0!==c1,now=new Set<HTMLTableCellElement>();
    for(let r=r0;r<=r1;r++)for(let c=c0;c<=c1;c++){const td=cells[r]?.[c];if(td)now.add(td);}
    // Only the cells that leave or join the selection are touched: a key press does not write to every cell of the grid.
    for(const td of marked)if(!now.has(td)){td.tabIndex=-1;td.classList.remove('sel','sel-range');td.setAttribute('aria-selected','false');}
    for(const td of now){const here=td===cells[cur.r][cur.c];td.tabIndex=here?0:-1;td.classList.toggle('sel',here);td.classList.toggle('sel-range',multi);td.setAttribute('aria-selected','true');}
    marked=now;
    const corner=editable(c1)?cells[r1]?.[c1]:undefined;
    if(!corner)handle.remove();else if(handle.parentElement!==corner)corner.append(handle);
    if(focus)cells[cur.r]?.[cur.c]?.focus();
    bar();
  }
  /** The cell bar (artboard B2): record · field, its value, the keys, and "Change N cells…" for a range. */
  function bar(){
    if(editing)return;
    const f=cols[cur.c],row=rows[cur.r],{r0,r1,c0,c1}=range(),n=(r1-r0+1)*(c1-c0+1);if(!row)return cellbar.replaceChildren();
    const many=cells.length*cols.length>1;
    // Record · field and its value; the keys are behind one help mark, not spelled out on every cell.
    cellbar.replaceChildren(el('span',{class:'ref'},f?`${titleOf(row)} · ${f.label}`:titleOf(row)),...(f?[el('span',{class:'cellbar-value','data-tip':textOf(row,f)},textOf(row,f))]:[]),
      ...(fillPick?[el('span',{class:'muted'},fillStep())]:rangePick?[el('span',{class:'muted'},RANGE_STEP)]:!canEdit?[el('span',{class:'muted'},n>1?`Read only · ${n} cells selected`:'Read only')]:n>1?[el('span',{class:'muted'},`${n} cells selected`)]:[]),
      ...(canEdit?[el('button',{type:'button',class:'icon-button bare','aria-label':'Sheet keys','data-help':'','data-tip':SHEET_KEYS},icon('help'))]:[]),
      el('span',{class:'grow'}),
      ...(many?[button('Select range',toggleRange,'secondary small',{'aria-pressed':String(!!rangePick)})]:[]),
      ...(canEdit&&cells.length>1?[button('Fill down',toggleFill,'secondary small',{'aria-pressed':String(!!fillPick)})]:[]),
      ...(n>1?[button('Copy',copyRange,'secondary small')]:[]),
      ...(canEdit&&n>1?[button(`Change ${n} cells…`,()=>changeRange(r0,r1,c0,c1),'secondary small')]:[]));
  }
  /** "Change N cells…": the universal Change form for the range's records, its editable fields chosen (SSOT). */
  function changeRange(r0:number,r1:number,c0:number,c1:number){
    fillPick=null;rangePick=null;
    const list=rows.slice(r0,r1+1),keys=cols.slice(c0,c1+1).filter((f):f is SheetField=>!!f?.editable).map(f=>f.key);
    // Change… saves from the records as read: their staged cells would be left on an old revision.
    if(list.some(r=>staged.has(r.id)))return notify('Some of these rows have staged changes: preview or discard them first.','warning');
    openChange({collection:o.collection,noun:nounOf(o.collection),ids:list.map(r=>r.id),revision:id=>list.find(r=>r.id===id)?.revision,rowOf:id=>list.find(r=>r.id===id),table:o.table,
      preset:(keys.length?keys:[undefined]).map(k=>k?{field:k,how:'set'}:{}),onDone:()=>o.refresh()});
  }
  function move(r:number,c:number,extend=false){cur={r:Math.max(0,Math.min(cells.length-1,r)),c:Math.max(0,Math.min(cols.length-1,c))};if(!extend)anchor={...cur};paint();}
  function stage(list:{row:SheetRow;key:string;value:unknown}[],pasted=false){stageCells(o.collection,list,pasted);refill(list.map(x=>({id:x.row.id,key:x.key})));}
  /** Ctrl D / the corner handle: the first `from` rows of the range repeat down the rest of it (editable columns). */
  function fillDown(from:number,to:{r0:number;r1:number;c0:number;c1:number}){
    const out:{row:SheetRow;key:string;value:unknown}[]=[];
    for(let c=to.c0;c<=to.c1;c++){const f=editable(c);if(!f)continue;for(let r=to.r0+from;r<=to.r1;r++)out.push({row:rows[r],key:f.key,value:value(rows[to.r0+(r-to.r0)%from],f)});}
    if(!out.length)return announce('Nothing to fill: these columns are read-only.');
    stage(out);announce(`${plural(out.length,'cell')} filled down · not saved yet`);
  }
  /** Fill down without dragging: Fill down, then the pattern's last cell, then the last row to fill (a click, a tap or
   *  Enter each). The pattern starts at the selection; the fill is the corner handle's own. */
  const fillStep=()=>fillPick?.pattern?'Choose the last row to fill.':'Choose the last cell of the pattern.';
  function toggleFill(){const {r0,c0}=range();rangePick=null;fillPick=fillPick?null:{start:{r:r0,c:c0}};paint();announce(fillPick?fillStep():'Fill down cancelled.');}
  function pick(p:{r:number;c:number}){
    const from=fillPick?.pattern;if(!fillPick)return;
    if(!from){anchor={...fillPick.start};cur=p;fillPick.pattern=range();paint();return announce(fillStep());}
    if(p.r<=from.r1)return announce('Choose a row below the pattern.');
    fillPick=null;anchor={r:from.r0,c:from.c0};cur={r:p.r,c:from.c1};paint();fillDown(from.r1-from.r0+1,range());
  }
  /** Range selection without dragging or Shift: Select range, then the far corner cell (a click, a tap or Enter). */
  const RANGE_STEP='Choose the last cell of the range.';
  function toggleRange(){fillPick=null;rangePick=rangePick?null:{...anchor};paint();announce(rangePick?RANGE_STEP:'Range selection cancelled.');}
  function pickRange(p:{r:number;c:number}){
    if(!rangePick)return;
    anchor={...rangePick};cur=p;rangePick=null;paint();
    const {r0,r1,c0,c1}=range();announce(`${plural((r1-r0+1)*(c1-c0+1),'cell')} selected.`);
  }
  async function copyRange(){
    try{const {text,said}=copied();await navigator.clipboard.writeText(text);notify(said);}
    catch{notify('Copying is blocked here; press Ctrl C to copy the selected cells.','info');}
  }
  /** Ctrl V: cells from the cursor; one value pasted over a range fills the whole range. A blank cell changes nothing
   *  (Delete clears), as in Paste from Excel. Rows of the list that are not drawn yet take their values too. */
  function pasteText(text:string){
    const block=parseTable(text,true);if(!block.length)return;  // by position: blank rows keep their place, commas stay in cells
    const {r0,r1,c0,c1}=range(),one=block.length===1&&block[0].length===1,out:{row:SheetRow;key:string;value:unknown}[]=[];let bad=0,locked=0,blank=0,left='';
    const put=(r:number,c:number,s:string)=>{const f=editable(c);if(!f){locked++;return;}if(!s.trim()){if(!isBlank(stagedValue(o.collection,rows[r],f.key)))blank++;return;}const v=readValue(f,s);if(!v){bad++;return;}out.push({row:rows[r],key:f.key,value:v.value});};
    if(one){for(let r=r0;r<=r1;r++)for(let c=c0;c<=c1;c++)put(r,c,block[0][0]);}else{const x=landing(block,cur,rows.length,cols.length);
      x.cells.forEach(p=>put(p.r,p.c,p.text));left=outsideWords(x.outside);
      leaveOut(o.collection,x.outside);}
    stage(out,true);
    const said=[`${plural(out.length,'cell')} pasted · not saved yet`,left,bad?`${bad} not recognised`:'',blank?`${blank} blank, left as they were`:'',locked?`${locked} read-only, left as they were`:''].filter(Boolean).join(' · ');
    if(left||bad||locked)notify(said,'error');else if(blank)notify(said,'info');else announce(said);
  }
  // Copied as Excel does (quoted where a cell holds a tab, line break or quote): pasting it back gives the same cells.
  // Everything drawn is selected (Ctrl A): the whole list is copied, as it is filtered and sorted, drawn or not.
  const copied=()=>{const {r0,r1,c0,c1}=range(),lines:string[][]=[],all=!r0&&r1===cells.length-1&&!c0&&c1===cols.length-1;
    for(let r=r0;r<=(all?rows.length-1:r1);r++)lines.push(cols.slice(c0,c1+1).map(f=>{const t=textOf(rows[r],f);return t===EMPTY_DASH?'':t;}));
    return {text:toTable(lines),rows:lines.length,said:lines.length>1?`${plural(lines.length,'row')} copied.`:'Copied.'};};
  function clearRange(){const {r0,r1,c0,c1}=range(),out:{row:SheetRow;key:string;value:unknown}[]=[];
    for(let c=c0;c<=c1;c++){const f=editable(c);if(!f||f.required)continue;for(let r=r0;r<=r1;r++)out.push({row:rows[r],key:f.key,value:f.kind==='multi'?[]:f.kind==='toggle'?false:null});}
    if(out.length){stage(out);announce(`${plural(out.length,'cell')} cleared · not saved yet`);}}

  /** Enter / F2: the field's standard shared input in the cell bar. Enter keeps and moves down, Tab right, Esc cancels. */
  function edit(seed?:string){
    const f=editable(cur.c),row=rows[cur.r];if(!row)return;
    if(!f)return announce(!canEdit?'Read only: you can look and copy, not change.':cols[cur.c]?.related?'Related columns are changed in their own record type.':'This column is changed with Change… (it is not a single value).');
    fillPick=null;rangePick=null;
    const label=`${f.label} for ${titleOf(row)}`,v=value(row,f);let read:()=>unknown,wrap:HTMLElement,focus:HTMLElement,onChange=false;
    if(f.kind==='select'){const s=select(label,f.choices||[],isBlank(v)?'':String(v),!!f.required,'None');wrap=s.wrap;focus=s.input;read=()=>s.input.value||null;onChange=true;}
    else if(f.kind==='multi'){const p=multiPick(label,[...(f.choices||[])],(v as string[])||[],undefined,'None',!!f.creatable);wrap=el('div',{class:'field'},el('span',{class:'sr-only'},label),p.wrap);focus=p.wrap.querySelector('button')!;read=p.values;}
    else if(f.kind==='toggle'){const x=check(label,!!v);wrap=x.wrap;focus=x.input;read=()=>x.input.checked;onChange=true;}
    // Long text (a description, a note) or a value with line breaks is the shared text area: its lines are kept exactly.
    else if(f.kind==='text'&&(isMultiline(f)||/[\r\n]/.test(String(v??'')))){const x=area(label,isBlank(v)?'':String(v),3);
      if(f.maxLength)x.input.maxLength=f.maxLength;if(f.required)x.input.required=true;
      wrap=x.wrap;focus=x.input;read=()=>x.input.value===''?null:x.input.value;
      if(seed!==undefined)x.input.value=seed;}
    // A native number input sanitises an invalid first key to '', indistinguishable from a deliberate clear.
    else{const x=field(label,f.kind==='date'?'date':'text',isBlank(v)?'':String(v),{
        ...(f.kind==='number'?{inputmode:'decimal'}:{}),...(f.maxLength?{maxlength:f.maxLength}:{}),...(f.required?{required:true}:{})});
      if(f.lastDay)lastDayIncluded(x.input);
      wrap=x.wrap;focus=x.input;
      read=f.kind==='number'?()=>readValue(f,x.input.value)?.value:()=>dateValue(x.input)||null;
      if(seed!==undefined&&f.kind!=='date')x.input.value=seed;}
    wrap.querySelector('label')?.classList.add('sr-only');
    const at={...cur};
    const valid=(x:unknown)=>!(f.required&&isBlank(x)||f.kind==='number'&&x!==null&&!Number.isFinite(x as number)||(focus as HTMLInputElement).validity?.valid===false);
    const finish=(keep:boolean,dr=0,dc=0)=>{if(editing!==finish)return;
      if(keep){const x=read();
        if(!valid(x)){notify(`${f.label}: enter a valid value.`,'error');focus.focus();return;}
        editing=null;stage([{row,key:f.key,value:x}]);}
      editing=null;bar();move(at.r+dr,at.c+dc);};
    editing=finish;
    // Replaced by a redraw: keep valid text staged without moving focus (it stays in the Search box).
    openEdit=()=>{if(editing!==finish)return;const x=read();editing=null;if(valid(x))stageCells(o.collection,[{row,key:f.key,value:x}]);};
    cellbar.replaceChildren(el('span',{class:'ref'},`${titleOf(row)} · ${f.label}`),wrap,el('span',{class:'muted'},'Enter keeps · Tab keeps and moves right · Esc cancels'),el('span',{class:'grow'}));
    // An input method's Enter confirms the composed text, never the cell.
    wrap.addEventListener('keydown',e=>{if(e.defaultPrevented||e.isComposing||e.keyCode===229)return;
      if(e.key==='Escape'){e.preventDefault();e.stopPropagation();finish(false);}
      // In a text area Alt+Enter is a new line (as in Excel); Enter keeps, as in every cell.
      else if(e.key==='Enter'&&e.altKey&&e.target instanceof HTMLTextAreaElement){e.preventDefault();e.target.setRangeText('\n',e.target.selectionStart,e.target.selectionEnd,'end');}
      else if(e.key==='Enter'&&!(e.target as HTMLElement).closest('.pick')){e.preventDefault();finish(true,e.shiftKey?-1:1);}
      else if(e.key==='Tab'){e.preventDefault();finish(true,0,e.shiftKey?-1:1);}});
    if(onChange)wrap.addEventListener('change',()=>finish(true));
    focus.focus();
  }
  function events(t:HTMLTableElement){
    const at=(e:Event)=>{const td=(e.target as HTMLElement).closest<HTMLTableCellElement>('td[role=gridcell]');return td?{r:+td.dataset.r!,c:+td.dataset.c!}:null;};
    let drag:''|'range'|'fill'='',from:ReturnType<typeof range>|null=null,down:{x:number;y:number}|null=null,picking=false,touch=false;
    const stop=(commit:boolean)=>{window.removeEventListener('pointerup',up);window.removeEventListener('pointercancel',cancel);
      if(commit&&drag==='fill'&&from){const to=range();if(to.r1>from.r1)fillDown(from.r1-from.r0+1,to);}drag='';from=null;down=null;};
    const up=()=>stop(true),cancel=()=>stop(false);
    // Bound for one drag at a time: a redrawn grid leaves no listener behind on the window.
    const bindDrag=()=>{window.addEventListener('pointerup',up);window.addEventListener('pointercancel',cancel);};
    t.addEventListener('pointerdown',e=>{if(e.button!==0)return;
      touch=e.pointerType==='touch';picking=!!(fillPick||rangePick);
      // Touch pointers stay free to pan/scroll the grid; single-pointer taps act on click (never on a scroll).
      if(picking||touch)return;
      if((e.target as HTMLElement).classList.contains('fill-handle')){drag='fill';from=range();down={x:e.clientX,y:e.clientY};e.preventDefault();bindDrag();return;}
      const p=at(e);if(!p)return;editing?.(true);if(editing){e.preventDefault();return;}move(p.r,p.c,e.shiftKey);drag='range';down={x:e.clientX,y:e.clientY};bindDrag();});
    t.addEventListener('pointercancel',()=>{touch=false;});
    t.addEventListener('click',e=>{const wasTouch=touch;touch=false;const p=at(e);if(!p)return;
      if(rangePick){editing?.(true);if(!editing)pickRange(p);return;}
      if(fillPick){editing?.(true);if(!editing)pick(p);return;}
      if(wasTouch){editing?.(true);if(!editing)move(p.r,p.c,e.shiftKey);}});
    t.addEventListener('pointerover',e=>{const p=at(e);if(!drag||!p)return;
      // A layout shift after pointerdown (for example, the cell bar wrapping) can slide another row under a stationary
      // pointer: only extend a drag when the pointer actually moved (synthetic test events have isTrusted=false).
      if(e.isTrusted&&down&&e.clientX===down.x&&e.clientY===down.y)return;
      if(drag==='range')move(p.r,p.c,true);else if(from){anchor={r:from.r0,c:from.c0};cur={r:Math.max(p.r,from.r1),c:from.c1};paint(false);}});
    t.addEventListener('dblclick',e=>{if(at(e)&&!picking&&!editing)edit();});
    // Focus put on a cell (Tab back into the grid, a click, a test) makes it the cursor.
    t.addEventListener('focusin',e=>{const p=at(e);if(p&&!editing&&!rangePick&&!fillPick&&(p.r!==cur.r||p.c!==cur.c)){cur=p;anchor={...p};paint(false);}});
    t.addEventListener('keydown',e=>{
      if(e.isComposing||e.keyCode===229||!(e.target as HTMLElement).matches('td[role=gridcell]'))return;
      const k=e.key,ctrl=e.ctrlKey||e.metaKey,last=cells.length-1,end=cols.length-1;
      const go=(r:number,c:number)=>{e.preventDefault();move(r,c,e.shiftKey);};
      if(k==='ArrowDown')go(ctrl?last:cur.r+1,cur.c);else if(k==='ArrowUp')go(ctrl?0:cur.r-1,cur.c);
      else if(k==='ArrowRight')go(cur.r,ctrl?end:cur.c+1);else if(k==='ArrowLeft')go(cur.r,ctrl?0:cur.c-1);
      else if(k==='Home')go(ctrl?0:cur.r,0);else if(k==='End')go(ctrl?last:cur.r,end);
      else if(k==='PageDown')go(cur.r+10,cur.c);else if(k==='PageUp')go(cur.r-10,cur.c);
      else if(rangePick&&k==='Enter'){e.preventDefault();pickRange(cur);}
      else if(fillPick&&k==='Enter'){e.preventDefault();pick(cur);}
      else if(k==='Enter'||k==='F2'){e.preventDefault();edit();}
      else if(k==='Escape'&&rangePick){e.preventDefault();e.stopPropagation();toggleRange();}
      else if(k==='Escape'&&fillPick){e.preventDefault();e.stopPropagation();toggleFill();}
      else if(k==='Escape'&&(anchor.r!==cur.r||anchor.c!==cur.c)){e.preventDefault();e.stopPropagation();anchor={...cur};paint();}
      else if(ctrl&&k.toLowerCase()==='d'){e.preventDefault();const r=range();if(canEdit&&r.r1>r.r0)fillDown(1,r);}
      else if(ctrl&&k.toLowerCase()==='a'){e.preventDefault();anchor={r:0,c:0};cur={r:last,c:end};paint();}
      else if((k==='Delete'||k==='Backspace')&&canEdit){e.preventDefault();clearRange();}
      else if(k.length===1&&!ctrl&&!e.altKey&&canEdit){const f=editable(cur.c);if(f&&(f.kind==='text'||f.kind==='number')){e.preventDefault();edit(k);}}
    });
    t.addEventListener('copy',e=>{e.preventDefault();const c=copied();e.clipboardData?.setData('text/plain',c.text);if(c.rows>1)notify(c.said,'info');else announce(c.said);});
    t.addEventListener('paste',e=>{e.preventDefault();if(canEdit)pasteText(e.clipboardData?.getData('text/plain')||'');});
  }
  /** "N changes in N rows · not saved yet · Discard… · Preview N changes" (artboard B2). */
  function paintStage(){
    const n=[...staged.values()].reduce((a,s)=>a+s.cells.size,0);
    const msg=n?`${plural(n,'staged change')} · not saved`:'';
    if(o.onStatus)o.onStatus(msg);else footer.textContent=msg;
    if(![...staged.values()].some(s=>pastedStaged(s).length))outsideOf.delete(o.collection);  // nothing pasted is staged any more
    stageBar.hidden=!n;if(!n)return stageBar.replaceChildren();
    const out=outsideOf.get(o.collection),left=outsideWords(out),review=stageReview(staged,new Set(rows.slice(0,cells.length).map(r=>r.id)),out);
    const discard=armed(button('Discard…',()=>{const ids=[...staged.keys()];staged.clear();refill(ids.map(id=>({id})));announce('Staged changes discarded.');},'ghost small',{'aria-label':`Discard ${plural(n,'staged change')}`}),'Discard all?');
    // A clean change saves at once (the light path); one with problems opens Preview first.
    stageBar.replaceChildren(icon('edit'),el('span',{},el('strong',{},`${plural(n,'change')} in ${plural(staged.size,'row')}`),' · not saved yet · marked cells',left?` · ${left}`:''),el('span',{class:'grow'}),discard,
      button(`${review?'Preview':'Save'} ${plural(n,'change')}`,()=>previewStaged(o.collection,o.table,o.refresh,review),'primary small'));
  }
  // Operator screens are desktop-only (mobile-scope decision 2026-10-09): on a phone width, also after a resize, the
  // Sheet is the desktop notice (staged edits stay staged for the desktop).
  const fit=()=>{if(phoneQuery.matches)root.replaceChildren(desktopNotice('Sheet view'));else draw();};
  watchWidth(root,fit);fit();
  return Object.assign(root,{stage,paste:(list:{row:SheetRow;key:string;value:unknown}[])=>stage(list,true)});
}

// One width listener for every Sheet drawn; Sheets no longer on the page are dropped as others are drawn.
const sheets=new Map<HTMLElement,()=>void>();let widthWatched=false;
function watchWidth(root:HTMLElement,fit:()=>void){
  for(const r of sheets.keys())if(!r.isConnected)sheets.delete(r);
  sheets.set(root,fit);
  if(!widthWatched){widthWatched=true;phoneQuery.addEventListener('change',()=>{for(const [r,f] of sheets)if(r.isConnected)f();else sheets.delete(r);});}
}

/** The Sheet layout of a list (table_view.ts). */
export const sheetLayout:SheetLayout=o=>sheetGrid({collection:o.collection,table:o.table,rows:o.rows,refresh:o.refresh,columns:(o as {columns?:string[]}).columns,group:o.group,sort:o.sort,total:o.total,offset:(o as {offset?:number}).offset,onStatus:o.onStatus});

// ---- System › Bulk editor ----
async function sheetRows(collection:string,as_of:string,offset=0,limit=200,o:{q?:string;sort_by?:string;sort_dir?:'asc'|'desc';filters?:Record<string,string[]>;conditions?:Conditions|null}={}){
  // No column list: the server sends each whole record with its related columns (the registry's columns include
  // schema-only names the rows endpoint refuses).
  const filters=Object.fromEntries(Object.entries(o.filters||{}).filter(([,v])=>!(Array.isArray(v)&&v.length===0)));
  const where={as_of,...(o.q?{q:o.q}:{}),...(Object.keys(filters).length?{filters}:{}),...(o.conditions?{conditions:o.conditions}:{})};
  return request<{rows:SheetRow[];count:number;total?:number;has_more?:boolean}>('/api/bulk/rows',{method:'POST',body:JSON.stringify({selection:{collection,where},offset,limit,...(o.q?{q:o.q}:{}),...(o.sort_by?{sort_by:o.sort_by,sort_dir:o.sort_dir||'asc'}:{})})});
}
let editorType='';
const LAST_TYPE='rota.bulk.type';
// Another account in this tab starts with nothing staged, marked or chosen by the one before.
onSessionReset(()=>{openEdit=null;stagedByType.clear();outsideOf.clear();changedCells.clear();shownRows.clear();editorType='';names=null;namesFrom=null;});
// Another bulk change of a record (an Undo above all) leaves its cells as the server has them: their "changed" marks go
// (a Save from the Sheet marks its cells again once its reply is in).
window.addEventListener('rota-saved',e=>{const {kind,payload}=(e as CustomEvent).detail||{};if(kind!=='bulk.apply')return;
  const ids=new Set(((payload?.items||[]) as {target_id?:string}[]).map(i=>String(i.target_id||'')));
  for(const key of [...changedCells])if(ids.has(key.split('|')[1]))changedCells.delete(key);});
/** The fields the server's name matcher reads (staff import's matcher: name, short code, staff number). */
const NAMED=new Set(['display_name','name','short_code','staff_number']);
const fitted=new WeakSet<HTMLElement>();
/**
 * System › Bulk editor (design §2.9, artboard B1): pick a record type from the registry (grouped, with counts), then
 * it is the shared collection (`dataTable`: saved views, search, Filter with As of, Group, Sort, View with the columns)
 * shown as a Sheet, plus Paste from Excel.
 */
export function bulkEditorPage(target:HTMLElement,ctx:Context,excel:'availability'|'rotations'|null=null){
  setSheetContext(ctx);
  // Operator screens are desktop-only (mobile-scope decision 2026-10-09): a phone-sized window shows the notice, also
  // when the window narrows after the page was drawn.
  // The page follows the window between phone and desktop size; a page left removes its listener.
  const fit=()=>{if(!target.isConnected){phoneQuery.removeEventListener('change',fit);fitted.delete(target);return;}target.replaceChildren();bulkEditorPage(target,ctx);};
  if(!fitted.has(target)){fitted.add(target);phoneQuery.addEventListener('change',fit);}
  if(phoneQuery.matches){target.append(desktopNotice('Bulk editor'));if(target.isConnected)liftFooterStatus(target);return;}
  const types=sheetTypes();
  if(!types.length){target.append(empty('No record types to edit','Record types appear here once the department has some to change.',null,'grid'));if(target.isConnected)liftFooterStatus(target);return;}
  // A link opens one permitted list without changing the remembered record type.
  const session=sessionKey(),address=location.hash;
  const canAmendLeave=(key:string)=>key==='availability'&&roleOk(PERMISSIONS['availability.import']);
  let requested=excel&&!ctx.me.support&&types.some(t=>t.key===excel)&&
    (excel==='availability'?canAmendLeave(excel):roleOk(editAction(excel)?.roles))?excel:null;
  if(requested)editorType=requested;
  // Opens on the type used last (this browser), else People, else the first one this person may change (SY-02).
  if(!types.some(t=>t.key===editorType)){let last='';try{last=localStorage.getItem(LAST_TYPE)||'';}catch{/* not kept */}
    // A read-only role opens on People (a list with rows), not on the first type (often empty).
    editorType=(types.find(t=>t.key===last)||types.find(t=>t.key==='people'&&roleOk(editAction(t.key)?.roles))||types.find(t=>roleOk(editAction(t.key)?.roles))||types.find(t=>t.key==='people')||types[0]).key;}
  const host=el('section',{class:'panel sheet-page'});target.append(host);
  const counts=new Map<string,number>();
  let countsRead:Promise<{collections:Record<string,{count:number}>}>|null=null;
  // Each type's list keeps its As of day in the shared View: the rows read start from it, also on re-entry.
  const collectionDefaults=(key:string)=>{const fs=sheetFields(key,[]),e=REGISTRY[key],defaultStatuses=key==='eligibilities'?[...(e.status?.defaults||[])]:[];return {sort:[defaultSortKey(fs),'asc'] as [string,'asc'|'desc'],filters:defaultStatuses.length?{status:defaultStatuses}:{} as Record<string,string[]>};};
  const initialDefaults=collectionDefaults(editorType);
  let asOf=tableAsOf('bulk-editor-'+editorType),rows:SheetRow[]=[],displayRows:SheetRow[]=[],read=0,total=0,unfilteredTotal=0,page=0,loaded=false,showAllPermissions=false,pageSize=200,q=tableSearch('bulk-editor-'+editorType).trim(),sort:[string,'asc'|'desc']|null=(tableSort('bulk-editor-'+editorType) as [string,'asc'|'desc']|null)||initialDefaults.sort,filters:Record<string,string[]>=tableFiltered('bulk-editor-'+editorType)?tableFilters('bulk-editor-'+editorType):{...initialDefaults.filters},hasMore=false,table:ReturnType<typeof dataTable<SheetRow>>|null=null;
  let loading=false;
  async function load(nextPage=0){
    const n=++read,key=editorType;
    if(!table)host.replaceChildren(skeleton('table',`Loading ${REGISTRY[key].label.toLowerCase()}…`));
    if(host.isConnected)liftFooterStatus(host);
    loading=true;
    // A remembered named view's day first (a reload): the list then draws once, for it.
    try{await ctx.ready();asOf=await tableAsOfReady('bulk-editor-'+key);if(n!==read||!alive(host))return;
      const cfg=await bulkSettings().catch(()=>null);
      pageSize=Math.max(25,Math.min(1000,cfg?.settings.bulk_page_size||200));
      const statusMap=Object.fromEntries((REGISTRY[key].status?.options||[]).map(o=>[o.label,o.value]));
      const requestFilters=filters.status?{...filters,status:filters.status.map(x=>statusMap[x]||x)}:filters;
      const r=await sheetRows(key,asOf||departmentToday(),nextPage*pageSize,pageSize,{q,sort_by:sort?.[0],sort_dir:sort?.[1],filters:requestFilters,conditions:tableServerConditions('bulk-editor-'+key)});
      if(n!==read||!alive(host))return;if(!q&&!Object.keys(requestFilters).length&&!tableServerConditions('bulk-editor-'+key))unfilteredTotal=r.total??r.count;rows.splice(0,rows.length,...r.rows);page=nextPage;counts.set(key,r.count);total=r.total??r.count;hasMore=r.has_more??((nextPage+1)*pageSize<total);loaded=true;loading=false;draw();}
    catch(e){if(n!==read||!alive(host)||sessionChanged(e))return;table=null;host.replaceChildren(note((e as Error).message,'error',e),button('Try again',load));if(host.isConnected)liftFooterStatus(host);}
    finally{loading=false;}
  }
  function draw(){
    const key=editorType,e=REGISTRY[key],fields=sheetFields(key,rows),noun=nounOf(key);
    const changes=!!rows.length&&roleOk(editAction(key)?.roles)&&fields.some(f=>f.editable);
    const canPaste=changes||!!addFields(key);
    const openPaste=()=>paste(key,changes?fields.filter(f=>f.kind!=='other'):[]);
    const amendLeave=canAmendLeave(key)?()=>leaveChanges(stagedOf(key),run=>runBulk({
      ...run,collection:key,noun,review:true,title:'Review leave changes',verb:'apply',onDone:()=>load()})):null;
    const definitions=(TABLE_CONDITION_DEFINITIONS as unknown as Record<string,Record<string,{value_kind:string;operand_field?:string}>>)[key]||{};
    const isPermissions=key==='eligibilities'&&!!e.status?.options?.length;
    const statusOptions=isPermissions?e.status!.options:[],statusLabels=statusOptions.map(o=>o.label);
    const statusWord=(v:unknown)=>{const raw=typeof v==='string'?v:'';return statusOptions.find(o=>o.value===raw)?.label||raw;};
    const activeDay=asOf||departmentToday();
    const statusValue=(r:SheetRow)=>{
      if(typeof r.status==='string'&&r.status)return r.status;
      const start=typeof r.starts_on==='string'?r.starts_on.slice(0,10):'',end=typeof r.ends_on==='string'?r.ends_on.slice(0,10):'';
      if(start&&start>activeDay)return 'future';
      if(end&&end<=activeDay)return 'ended';
      return 'current';
    };
    const statusOf=(r:SheetRow)=>statusWord(statusValue(r));
    const defaultStatuses=isPermissions?(e.status!.defaults||[]).map(statusWord).filter(Boolean):[];
    const columns:Column<SheetRow>[]=fields.map(f=>{
      if(isPermissions&&f.key==='status'){
        return {key:'status',label:'Status',options:statusLabels,ordered:statusLabels,text:statusOf,facet:statusOf,
          cell:r=>statusOf(r)||EMPTY_DASH,sort:r=>{const i=statusLabels.indexOf(statusOf(r));return i<0?statusLabels.length:i;}};
      }
      const d=definitions[f.key],kind=!f.related&&d&&['date','text','number'].includes(d.value_kind)?d.value_kind as 'date'|'text'|'number':null;
      const related=e.related_columns[f.key],id=related?related.field===d?.operand_field?f.key:e.parent_of[related.collection]:f.key;
      return {key:f.key,label:f.label,cell:r=>shownValue(f,r[f.key]),text:r=>shownValue(f,r[f.key]),
        ...(f.kind==='date'||f.kind==='datetime'||f.kind==='number'?{class:'tabular'}:{}),
        ...(kind?{filter:{kind,value:(r:SheetRow)=>r[f.key]}}:{}),
        ...(f.kind==='select'||f.kind==='multi'||f.kind==='toggle'||f.related?{facet:(r:SheetRow)=>{const v=r[f.key];return isBlank(v)?[]:Array.isArray(v)?v.map(x=>shownValue({...f,kind:'text'},x)):shownValue(f,v);}}:{}),
        ...(d?.operand_field&&id?{ids:(r:SheetRow)=>isBlank(r[id])?[]:Array.isArray(r[id])?(r[id] as unknown[]).map(String):String(r[id])}:{}),
        ...(f.kind==='date'||f.kind==='number'?{sort:(r:SheetRow)=>r[f.key] as string|number??''}:{})};});
    const shownByDefault=new Set([...fields.filter(f=>!f.related&&f.key!=='status').map(f=>f.key),'person.display_name','service.name']);
    const defaultSort=defaultSortKey(fields);
    // Current permissions first within each person (then upcoming, then ended when shown), without mutating caller rows.
    const statusRank=(r:SheetRow)=>{const i=statusLabels.indexOf(statusOf(r));return i<0?statusLabels.length:i;};
    const permissionRows=isPermissions?[...rows].map(r=>typeof r.status==='string'&&r.status?r:{...r,status:statusValue(r)}):rows;
    const visibleStatuses=isPermissions?(showAllPermissions?[]:(filters.status?.length?filters.status.map(statusWord):defaultStatuses)):[];
    const hideEndedDefault=isPermissions&&!showAllPermissions&&!visibleStatuses.some(x=>/ended/i.test(x));
    const nextRows=isPermissions?permissionRows.filter(r=>(hideEndedDefault&&r.status==='ended')?false:(!visibleStatuses.length||visibleStatuses.includes(statusWord(r.status))))
      .sort((a,b)=>String(a['person.display_name']||'').localeCompare(String(b['person.display_name']||''))||statusRank(a)-statusRank(b)||String(a['service.name']||'').localeCompare(String(b['service.name']||''))||String(a.starts_on||'').localeCompare(String(b.starts_on||''))):rows;
    displayRows.splice(0,displayRows.length,...nextRows);
    const views=isPermissions?()=>[
      {label:'Current & upcoming',filters:{status:[...(e.status!.defaults||[])]},empty:['No current clinic permissions','Ended clinic permissions are hidden in this view.'] as [string,string]},
      {label:statusWord('current'),filters:{status:['current']},empty:['No current clinic permissions',''] as [string,string]},
      {label:statusWord('ended'),filters:{status:['ended']},empty:['No ended clinic permissions',''] as [string,string]},
      {label:'All permissions',filters:{status:[]}},
    ]:undefined;
    if(table){table.refresh(true);if(host.isConnected)liftFooterStatus(host);return;}
    table=dataTable<SheetRow>({id:'bulk-editor-'+key,collection:key,noun,rows:displayRows,rowId:r=>r.id,columns,
      rowLabel:titleOf,searchLabel:'Search rows',searchPlaceholder:'Search rows',
      ...(views?{views}:{}),
      defaults:{layout:'sheet',sort:[defaultSort,'asc'],
        hidden:fields.filter(f=>!shownByDefault.has(f.key)).map(f=>f.key),
        ...(defaultStatuses.length?{filters:{status:defaultStatuses}}:{})},
      ...(isPermissions?{filterAliases:{status:Object.fromEntries(statusOptions.map(o=>[o.label,o.value]))},serverFilters:['status']}:{}) ,
      asOf:day=>{asOf=day;void load(0);return true;},afterChange:()=>load(0),
      serverPaged:true,serverTotal:()=>total===rows.length?displayRows.length:total,serverPage:()=>({page,total,pageSize,hasMore,loading,onPage:(next:number)=>load(next)}),
      countWords:rs=>{const n=unfilteredTotal||total;return rs.length===n?`${n} ${n===1?noun[0]:noun[1]}`:`${rs.length} of ${n} ${noun[1]}`},
      onSearch:(text)=>{q=text.trim();return load(0);},
      onSort:(value)=>{sort=value?value as [string,'asc'|'desc']:null;return load(0);},
      onFilter:(next)=>{if(isPermissions&&!next.status?.length)showAllPermissions=true;else if(next.status?.length)showAllPermissions=false;filters={...next};return load(0);},
      controls:[typeButton()],
      // Structured columns (who / where, rule lines, details) are neither typed nor pasted: their own editors change them.
      // Changing rows matches them, so it needs some; adding rows does not.
      actions:canPaste?[withIcon(formButton('Paste from Excel',openPaste,'secondary small'),'clipboard'),
        ...(amendLeave?[formButton('Leave changes from Excel',amendLeave,'secondary small')]:[])]:[],
      empty:[`No ${noun[1]} yet`,'']});
    host.replaceChildren(table!.root);
    if(host.isConnected)liftFooterStatus(host);
    if(requested===key&&canPaste){
      const open=requested==='availability'?amendLeave:openPaste;
      requested=null;
      whenPageMounts(table!.root,()=>{
        if(session===sessionKey()&&location.hash===address&&editorType===key&&!phoneQuery.matches)open?.();
      });
    }
  }
  /** Record type (artboard B1): the registry's types grouped, each with its count, in the shared picker (picker.ts). */
  function typeButton(){
    const b=el('button',{type:'button',class:'dt-tool on',...popup('dialog'),'aria-label':'Record type: '+REGISTRY[editorType].label},icon('layers'),el('span',{class:'dt-tool-label'},REGISTRY[editorType].label),icon('chevronDown'));
    const groups=['People & permissions','Rota','Rules','Configuration'];
    b.addEventListener('click',async()=>{
      // One count read per visit (switching types keeps counts refreshed by their row reads); the list opens once it is
      // in, or without counts when it fails.
      countsRead??=request<{collections:Record<string,{count:number}>}>('/api/bulk/collections');
      try{const r=await countsRead;
        for(const t of types)if(r.collections[t.key]&&!counts.has(t.key))counts.set(t.key,r.collections[t.key].count);
        for(let i=types.length-1;i>=0;i--)if(!r.collections[types[i].key]&&types[i].key!==editorType)types.splice(i,1);}
      catch(e){countsRead=null;if(sessionChanged(e))return;}
      if(!b.isConnected)return;
      const choices=groups.flatMap(g=>types.filter(t=>groupOf(t.key)===g).map(t=>({value:t.key,label:t.label,group:g,hint:counts.get(t.key)?.toLocaleString()})));
      openPicker(b,b.parentElement!,{label:'Record types',choices,multiple:false,selected:new Set([editorType]),recentKey:'bulk-editor-types',
        footer:'From the shared record definitions — new types appear here on their own.',
        onPick:key=>{if(key===editorType)return;editorType=key;try{localStorage.setItem(LAST_TYPE,key);}catch{/* not kept */}const defaults=collectionDefaults(key);asOf=tableAsOf('bulk-editor-'+key);q=tableSearch('bulk-editor-'+key).trim();sort=(tableSort('bulk-editor-'+key) as [string,'asc'|'desc']|null)||defaults.sort;filters=tableFiltered('bulk-editor-'+key)?tableFilters('bulk-editor-'+key):{...defaults.filters};rows=[];displayRows=[];page=0;total=0;unfilteredTotal=0;loaded=false;showAllPermissions=false;hasMore=false;table=null;void load(0);}});});
    return b;
  }
  /** Paste from Excel (artboard B3): identifiers are matched by the server and fetched in bounded pages. */
  function paste(key:string,fields:SheetField[]){
    pasteDialog({noun:nounOf(key),fields,title:titleOf,candidates:async()=>rows,
      // What the server's matcher reads (a record's or its person's name, short code, staff number) goes to it.
      identity:k=>NAMED.has(k.replace(/^person\./,'')),
      resolve:async names=>(await request<{matches?:{line:string;ids:string[]}[]}>('/api/bulk/resolve',{method:'POST',body:JSON.stringify({collection:key,names,where:{as_of:asOf||departmentToday()}})})).matches||[],
      resolveRows:async ids=>{const out:SheetRow[]=[];for(let i=0;i<ids.length;i+=500){const r=await bulkRows({collection:key,where:{as_of:asOf||departmentToday()},include_ids:ids.slice(i,i+500)},{limit:500});out.push(...r.rows as SheetRow[]);}return out;},
      text:(r,k)=>{const f=fields.find(x=>x.key===k);const v=r[k];if(!f)return '';if(Array.isArray(v))return v.map(x=>shownValue({...f,kind:'text'},x)).join(', ');const t=shownValue(f,v);return t===EMPTY_DASH?'':t;},
      differs:(r,k,v)=>!same(v,stagedValue(key,r,k)),
      stage:(list,clashes)=>{leaveOut(key,{lines:0,columns:0,clashes});stageCells(key,list,true);draw();},add:adding(key)});
  }
  /** Add rows: each line a new record, sent as one bulk change that always opens its review (New rows), with one Undo and
   *  one audit entry; a person is named as the server's name matcher reads people. */
  function adding(key:string):AddRows|undefined{
    const a=addFields(key);if(!a)return undefined;
    const leaveFile=key==='availability'&&roleOk(PERMISSIONS['availability.import'])?{types:(catalogues().leave_types||[])
      .filter(t=>t.active!==false).map(t=>({id:t.id,name:String(t.name),short_code:String(t.short_code||'')}))}:undefined;
    return {fields:a.fields,named:a.named,leaveFile,
      resolve:async names=>(await request<{matches?:{line:string;ids:string[]}[]}>('/api/bulk/resolve',{method:'POST',body:JSON.stringify({collection:'people',names,where:{as_of:asOf||departmentToday()}})})).matches||[],
      create:async (records,retractions)=>{
        // A day is sent as the department's start of that day (Until: the start of the day after the last one).
        const at=new Map<string,Promise<string>>(),when=(d:string)=>{if(!at.has(d))at.set(d,instant(`${d}T00:00`,true));return at.get(d)!;};
        const items=await Promise.all(records.map(async r=>{const v={...r};if(!retractions)for(const k of a.dates)if(typeof v[k]==='string')v[k]=await when(v[k] as string);
          return {payload:a.catalogue?{value:v}:v};}));
        const body={item_kind:a.kind,...(a.catalogue?{common:{catalogue:key}}:{}),items,
          ...(retractions?{leave_import_retractions:retractions}:{}),reason:retractions?'Leave spreadsheet import':'Added in the Bulk editor'} as unknown as BulkBody;
        // The paste dialog closes first; its review opens next.
        window.setTimeout(()=>void runBulk({collection:key,noun:nounOf(key),body,review:true,title:`Review ${plural(items.length,'new row')}`,
          ...(retractions?{reviewNote:LEAVE_IMPORT_NOTE}:{}),
          message:'Rows added: {n}',onDone:()=>load()}));}};
  }
  void load();
}
