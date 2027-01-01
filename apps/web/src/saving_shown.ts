import {ApiError,committedCommand,ownUnconfirmedNow,onSessionReset} from './api.js';
import {notify} from './dom.js';
import {canonicalJson,changedFields,closedWords,rotaClosed} from './duty_now.js';
import type {Parked} from './side_panel.js';
import type {Row,WorkspaceData} from './types.js';

/** #4591: an edit of one session shows at once, marked "Saving…", while its form goes on saving out of sight.
 *
 *  Sending, receipts, the holds on Submit and the question before leaving are api.ts's and the form's own: the form is
 *  parked, not ended (side_panel.ts `park`). This module holds what is shown, and whose turn it is.
 *  The rota held stays what the server confirmed. The grid draws it with the open changes on top (`withSaving`), so a
 *  refusal takes exactly its own change away. Findings, open places and counts are never guessed.
 *
 *  Turns (`savingTurn`): a change is sent once the ones before it have their answer. One made on top of a change of the
 *  same session that was refused is never sent by itself, since its form holds the refused part too; and once the whole
 *  rota is closed to this person nothing that waits is sent. What is not sent is kept as typed (`held`) until the person
 *  opens it again: its message has no other way to close, and leaving the page asks. */
type Saving={rota:string;shift:string;payload:Row;sent:Row;/** The session with only this change's people and details. */fields:Partial<Row>;label:string;
  state:'saving'|'unconfirmed';form:HTMLFormElement|null;parked:Parked;/** The changes its form was opened on top of. */on:readonly Saving[];
  outcome?:'saved'|'refused';why:string;/** Its refusal holds for every session of the rota. */closes:boolean;/** The session as the server then had it. */stored?:Row;
  /** The rota's version it was made on, and, without an answer but found in the rota, the one it led to. */from?:number;led?:number;
  /** It has an answer, or is known to have none yet (not confirmed). */answered:Promise<void>;answer:()=>void;
  /** Saved or refused for certain. */ended:Promise<void>;end:()=>void;
  draw:(ids:string[])=>boolean;show:()=>Promise<unknown>;now:(id:string)=>Row|undefined;fresh?:(id:string)=>Promise<Row|undefined>;close?:()=>void};
type Held={covers:readonly Saving[];parked:Parked;close:()=>void};
const NOOP_PARKED:Parked={back:()=>{},end:()=>{}};
const NOOP_DRAW=()=>false,NOOP_SHOW=()=>Promise.resolve(),NOOP_NOW=()=>undefined;
let open:Saving[]=[],held:Held[]=[],version=0;
let drawn=new WeakMap<WorkspaceData,{version:number;data:WorkspaceData}>();
const set=(next:Saving[])=>{open=next;version++;drawn=new WeakMap();};
/** Detach and release DOM/closure retainers on a settled saving entry so old snapshots never pin closed forms. */
function releaseParked(o:Saving){
  const p=o.parked;o.parked=NOOP_PARKED;p.end();
  o.form=null;o.draw=NOOP_DRAW;o.show=NOOP_SHOW;o.now=NOOP_NOW;o.fresh=undefined;o.close=undefined;
}
/** What may differ for a change to be shown before its answer: the session stays where the grid has it. */
const SHOWN=new Set(['participants','attributes']);
/** On a session drawn with open changes: the session without them, and the changes. A copy of the row keeps it. */
const UNDER=Symbol('under');
type Under={row:Row;on:readonly Saving[]};
const under=(s:Row)=>(s as unknown as {[UNDER]?:Under})[UNDER];

/** The rota as held with the changes still being saved on top, in the order they were made. */
export function withSaving(data:WorkspaceData):WorkspaceData{
  const mine=open.filter(o=>o.rota===String(data.workspace.id));if(!mine.length)return data;
  const had=drawn.get(data);if(had?.version===version)return had.data;
  const byShift=new Map<string,Saving[]>();for(const o of mine)byShift.set(o.shift,[...byShift.get(o.shift)||[],o]);
  const next={...data,shifts:(data.shifts as unknown as Row[]).map(s=>onRow(s,byShift.get(String(s.id))))} as unknown as WorkspaceData;
  drawn.set(data,{version,data:next});return next;
}
const onRow=(s:Row,mine:readonly Saving[]=[]):Row=>{
  const base=under(s)?.row??s;
  return !mine.length?base:{...mine.reduce((row,o)=>({...row,...o.fields}),base),
    saving:mine.some(o=>o.state==='unconfirmed')?'unconfirmed':'saving',[UNDER]:{row:base,on:mine} satisfies Under} as Row;
};
/** The same for rows on their own (a view's filtered sessions). */
export const rowsWithSaving=(rows:readonly Row[],rota:string):Row[]=>{const mine=open.filter(o=>o.rota===rota);
  return !mine.length?[...rows]:rows.map(s=>onRow(s,mine.filter(o=>o.shift===String(s.id))));};
/** Changes that were not sent or not saved, waiting to be opened again: they live in this tab only. */
export const heldChanges=()=>held.length;
/** Whether this module already tracks an unconfirmed change (and therefore owns its specific lasting message). */
export const hasUnconfirmedSaving=(rota?:string)=>open.some(o=>o.state==='unconfirmed'&&(!rota||o.rota===rota));

/** Whether `now` is the session a form was opened with (`was`), where that one had own changes on top: with those saved
 *  since, without the refused ones, and with or without those still on their way. */
export function sameButOwn(was:Row,now:Row):boolean{
  const base=under(was);if(!base)return !changedFields(was,now).length;
  let row=base.row;
  for(const o of base.on)if(o.outcome==='saved')row=o.stored??{...row,...o.fields};
  if(!changedFields(row,now).length)return true;
  return base.on.some(o=>!o.outcome&&(row={...row,...o.fields},!changedFields(row,now).length));
}
/** Not sent: an earlier change was refused. Nothing of it reached the server. */
const heldBack=(why:string)=>new ApiError('HELD_BACK',why,0);
export type SavingTurn={/** An earlier change of this very session is still on its way. */waits:boolean;
  /** Resolves when this change may be sent: whether it had to wait, and the version a save without an answer proved to have
   *  `led` to; rejects when it is held back. */wait:()=>Promise<{waited:boolean;led?:number}>;
  /** The session is still the one the form was opened with, own changes aside. */still:()=>boolean};
const told=new WeakMap<HTMLFormElement,Set<Saving>>(),replaces=new WeakSet<HTMLFormElement>();
const toldOf=(form:HTMLFormElement)=>{let set=told.get(form);if(!set)told.set(form,set=new Set());return set;};
/** The turn of a session form's save, asked for at the press. Throws once when the form was opened on top of a change
 *  that was refused since: the person sees that it still holds that part, and saves again. */
export function savingTurn(form:HTMLFormElement,rota:string,shift:Row,now:(id:string)=>Row|undefined):SavingTurn{
  const id=String(shift.id),on=under(shift)?.on||[],known=toldOf(form),news=on.filter(o=>o.outcome==='refused'&&!known.has(o));
  // Saved after all with everything it holds: the message of the refused part has nothing left to offer.
  if(on.length&&!replaces.has(form)){replaces.add(form);
    form.addEventListener('rota-form-saved',()=>{for(const h of held.filter(h=>h.covers.some(o=>on.includes(o)))){h.parked.end();drop(h);}});}
  if(news.length){for(const o of news)known.add(o);
    throw heldBack(`An earlier change of this session was not saved: ${news[0].why} It is still in this form. Check it, then save again.`);}
  return {waits:on.some(o=>!o.outcome),still:()=>{const s=now(id);return !!s&&sameButOwn(shift,s);},wait:async()=>{
    const before=open.filter(o=>o.rota===rota&&o.form!==form);let led:number|undefined;
    for(const o of before){
      const same=o.shift===id;await (same?o.ended:o.answered);
      if(o.led!==undefined)led=o.led;
      if(o.outcome!=='refused'||!same&&!o.closes)continue;
      known.add(o);for(const x of on)known.add(x);
      throw heldBack(same?`An earlier change of this session was not saved: ${o.why} Nothing of this form was sent. It holds both changes: check them, then save again.`
        :`Nothing of this form was sent: ${o.why}`);
    }
    return {waited:before.length>0,led};}};
}

/** Shows `sent` (a shift.update's payload) on the grid and lets its form go on out of sight. False: the ordinary way, the
 *  form stays until the answer (the session moves, or the grid does not show it). `draw`: the cells of these sessions. */
export function showSaving(o:{form:HTMLFormElement;rota:string;shift:Row;sent:Row;/** The rota's version it was made on. */from?:number;label:string;park:()=>Parked|null;draw:(ids:string[])=>boolean;
  /** The rota's version as held now. */version:()=>number|undefined;
  /** Brings the rota on screen before the form comes back. */show:()=>Promise<unknown>;/** The session as held now. */now:(id:string)=>Row|undefined;
  /** Reads the fresh server state of the session after an unconfirmed receipt resolves. */fresh?:(id:string)=>Promise<Row|undefined>}):boolean{
  const id=String(o.shift.id),proposed={...o.shift,...o.sent};
  if(open.some(x=>x.form===o.form)||changedFields(o.shift,proposed).some(k=>!SHOWN.has(k)))return false;
  // Names not yet known to the server have no id of their own: their controls wait for it (planner_week.ts).
  const had=new Map(((o.shift.participants||[]) as Row[]).map(p=>[String(p.person_id),p]));
  const fields={attributes:o.sent.attributes??o.shift.attributes,
    participants:((o.sent.participants||[]) as Row[]).map(p=>({...had.get(String(p.person_id)),...p,id:had.get(String(p.person_id))?.id||`saving-${p.person_id}`,wish_effects:undefined}))};
  let answer=()=>{},end=()=>{};const answered=new Promise<void>(done=>{answer=done;}),ended=new Promise<void>(done=>{end=done;});
  const mine:Saving={rota:o.rota,shift:id,payload:o.sent,sent:proposed,fields,label:o.label,state:'saving',form:o.form,parked:{back:()=>{},end:()=>{}},
    on:under(o.shift)?.on||[],why:'',closes:false,answered,answer,ended,end,from:o.from,draw:o.draw,show:o.show,now:o.now,fresh:o.fresh};
  set([...open,mine]);
  if(!o.draw([id])){set(open.filter(x=>x!==mine));return false;}
  const parked=o.park();
  if(!parked){set(open.filter(x=>x!==mine));o.draw([id]);return false;}
  mine.parked=parked;
  // This sending ends once: the form can be brought back and saved again.
  const ends=new AbortController(),{signal}=ends;
  o.form.addEventListener('rota-form-saved',()=>{ends.abort();if(open.includes(mine)){settle(mine,'saved');o.draw([id]);}releaseParked(mine);},{signal});
  o.form.addEventListener('rota-form-refused',e=>{ends.abort();
    if(!open.includes(mine))return;  // held back with an earlier one: that message covers it
    const {error,said}=(e as CustomEvent<{error:unknown;said:string}>).detail;
    if((error as {code?:string}|null)?.code==='SAVE_UNCONFIRMED'){
      // It may be stored: the change stays, said as not confirmed, until the rota has been read again and its receipt, or the
      // rota itself, says which.
      const say=()=>{mine.close=notify(`Couldn’t confirm whether ${mine.label} was saved.`,'error',undefined,error,undefined,{stay:true})||undefined;};
      mine.state='unconfirmed';version++;o.draw([id]);mine.answer();say();
      let asking=false;
      const stop=()=>{window.removeEventListener('rota-unconfirmed-read',read);window.removeEventListener('rota-receipt-answered',read);};
      const read=async()=>{
        if(!open.includes(mine))return stop();
        if(asking||ownUnconfirmedNow(mine.rota))return;
        asking=true;
        let receipt:Awaited<ReturnType<typeof committedCommand<Row>>>|undefined;
        let freshNow:Row|undefined;
        try{
          receipt=await committedCommand<Row>(error).catch(()=>undefined);
          if(!open.includes(mine))return stop();
          freshNow=receipt&&o.fresh?await o.fresh(id).catch(()=>o.now(id)):o.now(id);
        }finally{asking=false;}
        if(!open.includes(mine))return stop();
        const now=freshNow??o.now(id);
        if(receipt||now&&!changedFields(mine.sent,now).length){
          stop();
          // The version it led to: from its receipt, or one version on with this change in it, so nobody else's is.
          const at=receipt?Number(receipt.result?.workspace?.revision):o.version();if(mine.from!==undefined&&at===mine.from+1)mine.led=at;
          confirmed(mine,now);o.draw([id]);return;}
        mine.close?.();
        // No receipt can be read, and the session is not as it was sent (somebody may have changed it since): still unknown.
        if(receipt===undefined)say();else{stop();refuse(mine,'It never reached the rota.');}};
      window.addEventListener('rota-unconfirmed-read',read);
      window.addEventListener('rota-receipt-answered',read);return;}
    if(rotaClosed(error)||closedWords(said)||(error as {status?:number}|null)?.status===401||(error as {status?:number}|null)?.status===403)mine.closes=true;
    refuse(mine,oneLine(said));
  },{signal});
  return true;
}
function settle(o:Saving,outcome:'saved'|'refused'){
  if(o.outcome)return;
  o.outcome=outcome;set(open.filter(x=>x!==o));o.answer();o.end();
}
function confirmed(o:Saving,now?:Row){
  // Known late, the session may hold somebody else's change by now: that is never taken for this one's.
  const late=o.state==='unconfirmed';o.stored=late&&now&&changedFields(o.sent,now).length?undefined:now;settle(o,'saved');
  if(late){o.close?.();releaseParked(o);}
}
/** `first` was refused: its change goes, and with it what was made on top of it, or everything that waits when the rota
 *  is closed to this person. One lasting message for each session, with everything typed for it. */
function refuse(first:Saving,why:string){
  const at=open.indexOf(first),gone=[first,...open.slice(at+1).filter(o=>o.state==='saving'&&o.rota===first.rota&&(first.closes||o.shift===first.shift))];
  for(const o of gone){o.why=why;o.closes||=first.closes;}
  for(const o of gone)settle(o,'refused');
  first.draw([...new Set(gone.map(o=>o.shift))]);
  // A later form of a session holds the changes it was opened on top of: it alone is offered again.
  const kept=gone.filter(o=>!gone.some(x=>x.on.includes(o)));
  for(const o of gone)if(!kept.includes(o))releaseParked(o);
  for(const o of kept){
    const covers=[...gone.filter(x=>o.on.includes(x)),o],sent=covers.includes(first);
    keep(o,covers,`${o.label} was not ${sent?'saved':'sent'}: ${why}${sent&&covers.length>1?' Your later change of this session was not sent either.':''}`);
  }
}
function keep(o:Saving,covers:readonly Saving[],words:string){
  const mine:Held={covers,parked:o.parked,close:()=>{}};held=[...held,mine];
  mine.close=notify(words,'error',{label:'Open again',run:()=>{void o.show().then(()=>o.parked.back(()=>drop(mine)));}},undefined,undefined,{stay:true,decides:true})||mine.close;
  tell();
}
function drop(h:Held){if(!held.includes(h))return;held=held.filter(x=>x!==h);h.close();tell();}
/** Whether leaving the page would lose something changed (app.ts guardTab). */
const tell=()=>window.dispatchEvent(new CustomEvent('rota-changes-held'));
/** The server confirmed this change (`payload`): the rota held has it now. */
export function confirmSaving(rota:string,payload:Row,now:(id:string)=>Row|undefined){
  const id=String(payload.shift_id||''),what=(p:Row)=>canonicalJson([p.participants,p.attributes]);
  const done=open.find(o=>o.rota===rota&&o.shift===id&&o.state==='saving'&&what(o.payload)===what(payload));
  if(done)confirmed(done,now(id));
}
// The form says a refusal in its own words. Whether the rota as a whole is closed is known from the answer itself.
if(typeof window!=='undefined')window.addEventListener('rota-save-failed',e=>{
  const {kind,payload,code}=(e as CustomEvent<{kind?:string;payload?:Row;code?:string}>).detail||{};
  if(kind!=='shift.update'||!['WORKFLOW_STATE','FORBIDDEN','SESSION_EXPIRED','SESSION_CHANGED'].includes(String(code)))return;
  const o=open.find(o=>o.shift===String(payload?.shift_id)&&o.state==='saving');if(o)o.closes=true;});
const oneLine=(text:string)=>{const line=text.replace(/\s+/g,' ').trim(),end=/[.!?](?=\s|$)/.exec(line);return end?line.slice(0,end.index+1):line?`${line}.`:'The server refused it.';};
// Another account never sees, nor brings back, what this one typed.
onSessionReset(()=>{const all=open,kept=held;held=[];set([]);for(const o of all){o.answer();o.end();o.close?.();releaseParked(o);}for(const h of kept){h.close();h.parked.end();for(const o of h.covers)releaseParked(o);}});
