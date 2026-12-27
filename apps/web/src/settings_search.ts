/** Finding a setting by plain words. The index is read from the definitions the pages draw from (settings_defs.ts, the
 *  section registry, the auto-schedule fields themselves, the notification events of the contract), never a second
 *  list, so a new setting is found the day it is added. */
import {CONFIG_KINDS,areaOf,kindLabel,purposeOf} from './config_kinds.js';
import {PWA_NOTIFICATION_EVENTS} from './generated.js';
import {settingsOf} from './settings_defs.js';

/** `aim`: the words on the control itself, when they are not its label; `tab`: the page tab that holds it. */
export interface Found{kind:string;key:string;label:string;line?:string;words?:string;group?:string;tab?:string;aim?:string}

/** A panel's own labelled fields: their label, the help beside it, its heading. For fields built by their page. */
export function fieldsIn(kind:string,panels:Record<string,Element>):Found[]{
  const out:Found[]=[],text=(n:Element|null|undefined)=>(n?.textContent||'').replace(/\s+/g,' ').trim();
  for(const [tab,panel] of Object.entries(panels)){
    const seen=new Set<string>();
    const add=(label:string,at:Element)=>{if(!label||seen.has(label))return;seen.add(label);
      const set=at.closest('fieldset'),group=text(set?.querySelector('legend')),help=(n:Element|null|undefined)=>n?.querySelector<HTMLElement>('[data-help]')?.dataset.tip||'';
      // Its own help explains it; the heading's help covers several fields, so it is searched but not shown.
      const line=help(at.closest('.field-head'));
      out.push({kind,key:`${tab}:${label}`,label,tab,...(line?{line}:{}),...(group&&group!==label?{group}:{}),words:help(set?.querySelector('legend'))});};
    for(const at of panel.querySelectorAll('label'))add(text(at.querySelector('.check-text>span'))||text(at),at);
    for(const at of panel.querySelectorAll('input[aria-label],select[aria-label]'))if(!at.closest('.field,label'))add(at.getAttribute('aria-label')!,at);
  }
  return out;
}
/** Every setting of `kinds` (the sections this person may open), each section itself first. */
export function settingsIndex(kinds:readonly string[],built:readonly Found[]=[]):Found[]{
  return kinds.flatMap(kind=>[{kind,key:'',label:kindLabel(kind),line:purposeOf(kind),words:CONFIG_KINDS[kind]?.finds},
    ...settingsOf(kind).map(([key,d]):Found=>({kind,key,label:d.label,line:d.line??d.more,words:[d.words,d.line?d.more:''].filter(Boolean).join(' '),group:d.group,...(d.tab?{tab:d.tab}:{})})),
    ...(kind==='notifications'?PWA_NOTIFICATION_EVENTS.map((e):Found=>({kind,key:'event:'+e.id,label:e.label,line:e.audience,words:'alert email urgent',group:'Events',aim:`Alert for ${e.label}`})):[]),
    ...built.filter(f=>f.kind===kind)]);
}

const split=(s:string)=>s.normalize('NFKD').replace(/\p{M}/gu,'').toLowerCase().split(/[^\p{L}\p{N}]+/u).filter(Boolean);
/** Words of a question that name nothing ("how do I change the …"). */
const FILLER=new Set('a an the to of for in on at by and or my our we i me it is are be do does did how what when where who which can could should would want need change changes set setting settings configure adjust edit turn make get'.split(' '));
const stem=(w:string)=>w.length>4?w.replace(/(?:ies|ing|ed|es|s|y)$/,''):w.length>3?w.replace(/s$/,''):w;
/** 3 the word itself, 2 its beginning ("remind" for "reminders"), 0 not it. */
const hit=(want:string,words:readonly string[])=>{const root=stem(want);let best=0;
  for(const w of words){if(w===want||stem(w)===root)return 3;if(w.startsWith(want)||root.length>3&&w.startsWith(root))best=2;}return best;};
interface Read{label:string[];words:string[];place:string[];line:string[]}
const reads=new WeakMap<Found,Read>();
const readOf=(f:Found)=>{let r=reads.get(f);if(!r)reads.set(f,r={label:split(f.label),words:split(f.words||''),place:split([f.group||'',f.key?kindLabel(f.kind):'',areaOf(f.kind)].join(' ')),line:split(f.line||'')});return r;};
/** The settings that answer `query`, best first: a word in the name counts most, then the other words people use, where
 *  it is, and what it does. Every word should be found; a longer question may miss a few of its words. */
export function searchSettings(index:readonly Found[],query:string,most=12):Found[]{
  const all=split(query),meant=all.filter(w=>!FILLER.has(w)),want=meant.length?meant:all;if(!want.length)return [];
  const needed=want.length<3?want.length:Math.ceil(want.length*.6);
  const hits=index.map((f,i)=>{const r=readOf(f);let score=0,found=0,near=false;
    for(const w of want){
      // One letter would match almost anything by its beginning: only names count then.
      const by=[hit(w,r.label)*4,...(w.length>1?[hit(w,r.words)*2.5,hit(w,r.place)*1.5,hit(w,r.line)]:[])],best=Math.max(...by);
      if(best){found++;score+=best;if(by[0]||by[1])near=true;}
    }
    // A name said as it is written wins, its small words included ("who approves"), over one that only shares a word.
    if(r.label.join(' ').startsWith(all.join(' ')))score+=12;
    return {f,i,found,score:score-r.label.length*.1,near};
  }).filter(x=>x.found>=needed&&(x.near||x.found===want.length)).sort((a,b)=>b.found-a.found||b.score-a.score||a.i-b.i);
  // Far behind the best answer is noise ("logo" also begins "logout").
  return hits.filter(x=>x.score>=hits[0].score*.4).slice(0,most).map(x=>x.f);
}
