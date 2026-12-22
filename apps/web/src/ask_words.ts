/** A search that reads as it is asked, and the words of a sentence set apart: "what are our rules about nights?" finds
 *  every line that says night or nights and marks the word; an edited line marks what differs from the line in force.
 *  Text only: what a rule means is never read here. */
import {el,type Child} from './dom.js';

// ---- Words asked for ----
/** Words of a question that name nothing ("what are our rules about …"): dropped while another word is left. */
const FILLER=new Set(['what','whats','which','are','is','our','the','any','rule','rules','about','for','do','does','we','have','show','me','please']);
/** What a search asks for: its words, a question's filler left out, end marks and case ignored. */
export function askWords(q:string):string[]{
  const all=q.trim().toLocaleLowerCase().split(/\s+/).map(w=>w.replace(/[?!.,;:]+$/,'').replace(/^["“”']+|["“”']+$/g,'')).filter(Boolean);
  const said=all.filter(w=>!FILLER.has(w));
  return said.length?said:all;
}
/** One word as it may be written: singular and plural are one word (night, nights; duty, duties), at the start of a word
 *  (ENT is not in "patient"); one or two letters, and numbers, are whole words. */
function wordPattern(w:string):string{
  const esc=(x:string)=>x.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'),letters=/^\p{L}+$/u.test(w);
  const base=letters&&w.length>4&&w.endsWith('ies')?esc(w.slice(0,-3))+'(?:y|ies)'
    :letters&&w.length>3&&/[^aeiou]y$/.test(w)?esc(w.slice(0,-1))+'(?:y|ies)'
    :letters&&w.length>3&&/[^su]s$/.test(w)?esc(w.slice(0,-1)):esc(w);
  return (/^[\p{L}\p{N}]/u.test(w)?'(?<![\\p{L}\\p{N}])':'')+base+(/^\d+$/.test(w)?'(?!\\d)':/^\p{L}{1,2}$/u.test(w)?'(?![\\p{L}\\p{N}])':'');
}
export type Asked={/** The words, as asked. */words:string[];/** Every word is in the text (or its parts together). */all:(...texts:(string|undefined)[])=>boolean;
  /** Some word is in it. */some:(text:string|undefined)=>boolean;/** Where each word is. */marks:(text:string)=>[number,number][]};
/** `loose`: the text as typed, anywhere in a word: what a search falls back to when no whole word matches. */
export function askMatcher(q:string,loose=false):Asked|null{
  const words=loose?[q.trim().toLocaleLowerCase()].filter(Boolean):askWords(q);
  if(!words.length)return null;
  const each=words.map(w=>loose?w.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'):wordPattern(w)),tests=each.map(p=>new RegExp(p,'iu'));
  return {words,all:(...texts)=>tests.every(t=>texts.some(x=>!!x&&t.test(x))),some:text=>!!text&&tests.some(t=>t.test(text)),
    marks:text=>{const out:[number,number][]=[];
      for(const p of each)for(const m of text.matchAll(new RegExp(p,'giu')))if(m[0])out.push([m.index!,m.index!+m[0].length]);
      return out.sort((a,b)=>a[0]-b[0]).filter(([a],i,l)=>!i||a>=Math.max(...l.slice(0,i).map(x=>x[1])));}};
}
/** Marks the words asked for in what is drawn; false when none of them is there to see. */
export function markMatches(root:HTMLElement,asked:Asked):boolean{
  const walk=document.createTreeWalker(root,NodeFilter.SHOW_TEXT),texts:Text[]=[];
  while(walk.nextNode())texts.push(walk.currentNode as Text);
  let any=false;
  for(const t of texts){const text=t.data,at=asked.marks(text);if(!at.length)continue;any=true;
    const parts:Child[]=[];let from=0;
    for(const [a,b] of at){parts.push(text.slice(from,a),el('mark',{class:'rs-hit'},text.slice(a,b)));from=b;}
    t.replaceWith(...[...parts,text.slice(from)].filter(x=>x!=='') as (Node|string)[]);}
  return any;
}

/** The words two sentences differ by, as [start, end) in each: what stands between the same beginning and the same end. */
export function changedWords(before:string,after:string):[[number,number],[number,number]]|null{
  if(before===after)return null;
  const a=before.split(/(?<=\s)/),b=after.split(/(?<=\s)/),same=(x:string,y:string)=>x.trim()===y.trim();
  let i=0;while(i<a.length&&i<b.length&&same(a[i],b[i]))i++;
  let j=0;while(j<a.length-i&&j<b.length-i&&same(a[a.length-1-j],b[b.length-1-j]))j++;
  const range=(x:string[]):[number,number]=>{const at=x.slice(0,i).join('').length;return [at,at+x.slice(i,x.length-j).join('').trimEnd().length];};
  return [range(a),range(b)];
}
/** Sets one stretch of what is drawn apart (its text from `start` to `end`), across the nodes it runs through. */
export function markRange(root:HTMLElement,[start,end]:[number,number],cls:string):void{
  const walk=document.createTreeWalker(root,NodeFilter.SHOW_TEXT),texts:Text[]=[];
  while(walk.nextNode())texts.push(walk.currentNode as Text);
  let at=0;
  for(const t of texts){const from=Math.max(0,start-at),to=Math.min(t.data.length,end-at),text=t.data;at+=text.length;
    if(to<=from||!text.slice(from,to).trim())continue;
    t.replaceWith(...[text.slice(0,from),el('mark',{class:cls},text.slice(from,to)),text.slice(to)].filter(x=>x!==''));}
}
