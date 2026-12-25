/** Writes the interactive schedule page as one file that needs nothing else: its data (page_data.ts), the one program that
 *  draws it (schedule_page.ts with csv_text.ts), its stylesheet on the app's own tokens, and the font. The file's policy
 *  refuses every address and every script but that one, by its hash, so nothing in a name can ever run. */
import {embedded,type PageData} from './page_data.js';

export interface PageAssets{css:string;tokens:string;program:string;font:string}
/** Two modules joined as one script: what they import from each other is there already, and they export to no one. */
export const joined=(...modules:string[])=>modules.map(m=>m.replace(/^import\b[^;]*;[ \t]*$/gm,'').replace(/^export \{[^}]*\};?[ \t]*$/gm,'').replace(/^export (?=(?:const|let|function|async|class)\b)/gm,'')).join('\n');
const escaped=(v:string)=>v.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
const base64=(bytes:Uint8Array)=>{let s='';for(let i=0;i<bytes.length;i+=8192)s+=String.fromCharCode(...bytes.subarray(i,i+8192));return btoa(s);};

/** The app's tokens this stylesheet uses, as the app has them, light and dark; paper takes the light ones. */
export function pageTokens(css:string,sheets:Iterable<CSSStyleSheet>=document.styleSheets as unknown as Iterable<CSSStyleSheet>):string{
  const light=new Map<string,string>(),dark=new Map<string,string>(),read=(rules:CSSRuleList):void=>{for(const r of rules){
    const s=r as CSSStyleRule&{cssRules?:CSSRuleList};
    if(typeof s.selectorText==='string'){const to=/^:root(,|$)/.test(s.selectorText)?light:/^:root\[data-theme="?dark"?\]/.test(s.selectorText)?dark:null;if(to)for(const k of s.style)if(k.startsWith('--'))to.set(k,s.style.getPropertyValue(k).trim());}
    else if(s.cssRules&&r.constructor.name==='CSSLayerBlockRule')read(s.cssRules);}};
  for(const x of sheets){try{read(x.cssRules);}catch{/* a sheet of another origin holds no token */}}
  // A token may be written with another: both go in.
  const used=new Set<string>(),follow=(text:string):void=>{for(const [,k] of text.matchAll(/var\((--[\w-]+)/g))if(light.has(k)&&!used.has(k)){used.add(k);follow(light.get(k)!);follow(dark.get(k)||'');}};follow(css);
  const list=(m:Map<string,string>)=>[...used].filter(k=>m.has(k)).map(k=>`${k}:${m.get(k)}`).join(';');
  return `:root{color-scheme:light;${list(light)}}@media screen{:root[data-theme=dark]{color-scheme:dark;${list(dark)}}}@media screen and (prefers-color-scheme:dark){:root:not([data-theme=light]){color-scheme:dark;${list(dark)}}}`;}

const digest=async(text:string)=>new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(text)));
/** The file. `title` is its tab and nothing more; the data says the rest. `scope` (organisation and department) goes in
 *  only as a one-way mark: it keeps a reader's saved views apart between departments and says nothing else. */
export async function pageFile(data:PageData,title:string,a:PageAssets,scope=''):Promise<string>{
  const page=scope?{...data,store:base64((await digest('schedule-page '+scope)).subarray(0,9))}:data;
  // Nothing in the program ends the element it is in (tests hold it), so it is written as it is.
  const script='\n'+a.program+'\n',hash=base64(await digest(script));
  if(/<\/script|<!--/i.test(script))throw new Error('The page program cannot be written into a file.');
  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'sha256-${hash}'; style-src 'unsafe-inline'; font-src data:; base-uri 'none'; form-action 'none'">
<meta name="referrer" content="no-referrer">
<title>${escaped(title)}</title>
<style>@font-face{font-family:Geist;src:url(data:font/woff2;base64,${a.font}) format("woff2");font-weight:100 900}
${a.tokens}
${a.css}</style>
</head>
<body>
<noscript>This schedule needs JavaScript. Nothing is sent anywhere.</noscript>
<script type="application/json" id="page-data">${embedded(page)}</script>
<script type="module">${script}</script>
</body>
</html>
`;}
let held:Promise<PageAssets>|null=null;
/** The program, stylesheet and font, read once from the app itself; a failed read is tried again next time. */
export const pageAssets=():Promise<PageAssets>=>held??=(async()=>{
  const get=async(path:string)=>{const r=await fetch(new URL(path,import.meta.url));if(!r.ok)throw new Error('The page could not be prepared. Try again.');return r;};
  const [css,guard,program,font]=await Promise.all([get('./schedule_page.css').then(r=>r.text()),get('./csv_text.js').then(r=>r.text()),get('./schedule_page.js').then(r=>r.text()),get('./fonts/Geist-Variable.woff2').then(r=>r.arrayBuffer())]);
  return {css,tokens:pageTokens(css),program:joined(guard,program),font:base64(new Uint8Array(font))};
})().catch(e=>{held=null;throw e;});
