/** The one reader for text files a person chooses (CSV, iCalendar, JSON). Excel's ordinary "CSV" is Windows-1252, not
 *  UTF-8: read as UTF-8 it loses every accented letter. What was read is shown before anything is sent. */
import {bidi,check,el,field,moreWords,note,type Field} from './dom.js';

export type Encoding='UTF-8'|'UTF-16'|'Windows-1252';
export interface Reading{encoding:Encoding;text:string}

/** The replacement sign, and the control characters a byte without a letter turns into: never part of a name. */
const LOST=/[\ufffd\u0080-\u009f]/;
const BEYOND_ASCII=/[^\x00-\x7f]/;
export const lostLetters=(text:string)=>LOST.test(text);

/** The text of a file: one reading, or two when both look possible (the person then says which is right). */
export function readBytes(bytes:Uint8Array):Reading[]{
  const read=(label:string,fatal=false)=>new TextDecoder(label,{fatal}).decode(bytes);
  const starts=(...mark:number[])=>mark.every((b,i)=>bytes[i]===b);
  let found:Reading[];
  if(starts(0xff,0xfe))found=[{encoding:'UTF-16',text:read('utf-16le')}];
  else if(starts(0xfe,0xff))found=[{encoding:'UTF-16',text:read('utf-16be')}];
  else try{found=[{encoding:'UTF-8',text:read('utf-8',true)}];}
  catch{
    const utf8:Reading={encoding:'UTF-8',text:read('utf-8')},older:Reading={encoding:'Windows-1252',text:read('windows-1252')};
    // A mark says UTF-8. Without one, letters that do fit UTF-8 beside bytes that do not leave two possible readings.
    found=starts(0xef,0xbb,0xbf)?[utf8]:BEYOND_ASCII.test(utf8.text.replaceAll('\ufffd',''))?[older,utf8]:[older];
  }
  if(!found[0].text.trim())throw new Error('This file is empty.');
  if(found[0].text.includes('\0'))throw new Error(`This is not a text file. ${SAVE_UTF8}`);
  return found;
}

/** The values a wrong reading would change, unreadable ones first. */
export function telling(text:string):string[]{
  const values=[...new Set(text.split(/[\r\n;,\t"]+/).map(v=>v.trim()).filter(v=>BEYOND_ASCII.test(v)))];
  return [...values.filter(lostLetters),...values.filter(v=>!lostLetters(v))];
}
const SHOWN=6;
const samples=(values:string[])=>el('span',{class:'text-samples'},...values.slice(0,SHOWN).map(v=>bidi(v.length>60?v.slice(0,60)+'…':v)),
  values.length>SHOWN?el('span',{class:'muted'},moreWords(values.length-SHOWN)):'');

const SAVE_UTF8='In Excel, save the sheet as “CSV UTF-8” and choose it again.';
/** Which reading was used, only when it is not UTF-8. */
export const readAs=(encoding:Encoding)=>encoding==='UTF-8'?'':`Read as ${encoding}.`;

/** The question before text with unreadable letters is applied; null when every letter was read. Without `asks` it only
 *  shows them. */
export function lostQuestion(texts:string[],asks=true):Field|null{
  const values=telling(texts.filter(lostLetters).join('\n')).filter(lostLetters);
  if(!values.length)return null;
  const ok=check('Use them as they are');ok.input.required=asks;
  return {input:ok.input,wrap:el('div',{class:'span-2 text-reading'},note(`Some letters could not be read. ${SAVE_UTF8}`,'warning'),samples(values),asks?ok.wrap:'')};
}

/** How a file was read, with its names; '' for UTF-8. Nothing marks a file as Windows-1252: only its names show whether
 *  the reading is right. */
function shownAs(r:Reading):HTMLElement|''{
  const said=readAs(r.encoding),values=r.encoding==='Windows-1252'?telling(r.text):[];
  return said&&el('div',{class:'text-reading'},el('span',{},said+(values.length?' Are these names right?':'')),values.length?samples(values):'');
}
/** A table for the server, which reads UTF-8 only: the file as UTF-8 and how it was read. One with letters that cannot be
 *  read, or that fit two readings, is refused. Other kinds of file pass unchanged. */
export async function asUtf8(file:File):Promise<{file:File;shown:HTMLElement|''}>{
  if(!/\.(csv|tsv)$/i.test(file.name))return {file,shown:''};
  const readings=readBytes(new Uint8Array(await file.arrayBuffer())),r=readings[0];
  if(readings.length>1||lostLetters(r.text))throw new Error(`Some letters could not be read. ${SAVE_UTF8}`);
  return r.encoding==='UTF-8'?{file,shown:''}:{file:new File([r.text],file.name,{type:file.type}),shown:shownAs(r)};
}

export interface TextFile extends Field{
  /** The text as shown. Throws while the file, its reading or an open question is not settled. */
  text():Promise<string>;
  /** For live previews. A pending file or unanswered question invalidates an earlier result. */
  currentText():string;
  /** "Read as Windows-1252.", or '' for UTF-8: for the preview that follows. */
  said():string;
}
/** A file field that shows how the file was read. `later`: a preview with its own question follows, so unreadable
 *  letters are only shown here; otherwise they must be answered here. */
export function textFile(label:string,o:{accept:string;limit:number;tooLarge:string;later?:boolean}):TextFile{
  const f=field(label,'file','',{required:true,accept:o.accept}),status=el('div',{class:'text-reading',role:'status'});
  f.wrap.append(status);
  let turn=0,ready:Promise<void>|null=null,chosen:Reading|null=null,open:()=>string=()=>'';
  const show=(r:Reading):HTMLElement|''=>{
    chosen=r;open=()=>'';
    const said=readAs(r.encoding),ask=lostQuestion([r.text],!o.later);
    if(ask){
      if(!o.later)open=()=>ask.input.checked?'':'Check the names first.';
      if(said)ask.wrap.prepend(el('span',{},said));
      return ask.wrap;
    }
    return shownAs(r);
  };
  /** Two readings: both sets of names side by side, none chosen. */
  const choose=(readings:Reading[])=>{
    open=()=>'Choose the names that are right.';
    const after=el('div',{});
    const box=el('fieldset',{class:'sd-options'},el('legend',{},'Which names are right?'),...readings.map(r=>{
      const input=el('input',{type:'radio',name:f.input.id+'-reading',value:r.encoding,required:true});
      const option=el('label',{class:'sd-option'},input,el('span',{class:'sd-option-body'},samples(telling(r.text)),el('small',{},r.encoding)));
      input.addEventListener('change',()=>{for(const n of box.querySelectorAll('.sd-option'))n.classList.toggle('on',n===option);
        const more=show(r);after.replaceChildren(lostLetters(r.text)?more:'');});
      return option;}),after);
    return box;
  };
  const load=async()=>{
    const mine=++turn,picked=f.input.files?.[0];
    chosen=null;open=()=>'';status.replaceChildren();f.input.setCustomValidity('');
    if(!picked)return;
    try{
      if(picked.size>o.limit)throw new Error(o.tooLarge);
      const readings=readBytes(new Uint8Array(await picked.arrayBuffer()));
      if(mine!==turn)return;
      status.replaceChildren(readings.length>1?choose(readings):show(readings[0]));
    }catch(e){if(mine!==turn)return;const said=(e as Error).message;open=()=>said;f.input.setCustomValidity(said);f.input.reportValidity();}
  };
  f.input.addEventListener('change',()=>{const run=load();ready=run;void run.then(()=>{if(ready===run)ready=null;});});
  return {...f,said:()=>chosen?readAs(chosen.encoding):'',currentText:()=>!ready&&chosen&&!open()?chosen.text:'',async text(){
    // Pressed before the reading was on screen: what it shows has to be seen first.
    if(ready){await ready;if(status.children.length)throw new Error('Check the names, then press again.');}
    const problem=open();if(problem)throw new Error(problem);
    if(!chosen)throw new Error('Choose a file.');
    return chosen.text;
  }};
}
