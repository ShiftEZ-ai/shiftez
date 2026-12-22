/** What a feedback report says about where and how it happened: the pages visited just
 *  before, the last errors this page showed or threw, the server's reference for each recent request and the last steps
 *  taken (breadcrumbs). Kept in memory only, never stored; nothing here
 *  imports the app, so api.ts and dom.ts can record into it. */
import {APP_ROUTE_PARTS,BREADCRUMB_CONTROLS,BREADCRUMB_WORDS,CLIENT_ERROR_PATTERNS,CREDENTIAL_SEGMENTS,ERROR_NAMES,FEEDBACK_LIMITS,
  MAX_LABEL_WORDS,MAX_ROUTE_PARTS,type BREADCRUMB_DIALOGS,type FeedbackBreadcrumb,type FeedbackError} from './generated.js';

const MAX=20,errors:FeedbackError[]=[],requests:string[]=[],routes:string[]=[];
const clip=(text:string,n:number)=>text.length>n?text.slice(0,n-1)+'…':text;
/** The server's links whose last part is itself a credential: /invite/{token}, /reset/{token},
 *  /api/account-links/{token} and a calendar subscription's /calendar/{token}.ics. */
const CREDENTIAL_PATH=/(\/(?:invite|reset|calendar|api\/account-links)\/)[^\s/?#"'<>]+/gi;
/** The text with every credential in such a link replaced: what the page remembers, and what a feedback picture shows. */
export const redactCredentials=(text:string)=>text.replace(CREDENTIAL_PATH,'$1[redacted]');
/** The text without bidi isolate marks (U+2066–2069, dom.ts isolate): what is recorded, reported or compared is always
 *  the raw words (INN-043: isolates are render only). The one definition; dom.ts re-exports it. */
export const unisolated=(text:string)=>text.replace(/[\u2066-\u2069]/g,'');

// ---- Breadcrumbs: the last steps, in a closed vocabulary (packages/contracts/diagnostics.py; the server applies it again) ----
/** What is private wherever the page is recorded (pictures, breadcrumbs): fields marked private, passwords, and the
 *  reasons and notes people type. */
export const PRIVATE='[data-private],input[type=password],[autocomplete*=password],:is(input,textarea)[name*=reason i],:is(input,textarea)[name*=note i],:is(input,textarea)[name*=private i],:is(input,textarea)[aria-label*=reason i]';
const WORDS=new Set<string>(BREADCRUMB_WORDS),ROUTE_PARTS=new Set<string>(APP_ROUTE_PARTS),CONTROLS=new Set<string>(BREADCRUMB_CONTROLS),
  CREDENTIALS=new Set<string>(CREDENTIAL_SEGMENTS);
const ERROR_PREFIX=new RegExp(`^(?:Uncaught (?:\\(in promise\\) )?)?(?:(${ERROR_NAMES.join('|')})\\b:? ?)?`),
  KNOWN_ERROR=new RegExp(`^(?:${CLIENT_ERROR_PATTERNS.map(p=>`(?:${p})`).join('|')})$`);
const crumbs:FeedbackBreadcrumb[]=[];let routeAt='';const routeWatchers=new Set<(route:string)=>void>();
/** `#people/<id>?q=…` → `/people/[record]`: known page words only, without the query. */
export function routeTemplate(route:string):string{
  let path=route.replace(/^#/,'').split(/[?#]/)[0];try{path=decodeURIComponent(path).split(/[?#]/)[0];}catch{path='[record]';}
  return '/'+path.split('/').filter(Boolean).slice(0,MAX_ROUTE_PARTS).map(part=>ROUTE_PARTS.has(part)?part:'[record]').join('/');
}
/** The listed words of a label, others as one "…" (a name never survives); nothing when no listed word is left. */
export function staticLabel(text:string|null|undefined):string|undefined{
  const kept:string[]=[];
  for(const token of unisolated(text||'').split(/\s+/).filter(Boolean).slice(0,MAX_LABEL_WORDS)){
    const bare=token.replace(/^[^A-Za-z]+|[^A-Za-z]+$/g,''),word=WORDS.has(bare.toLowerCase())?bare:'…';
    if(word!=='…'||kept.at(-1)!=='…')kept.push(word);}
  return kept.some(word=>word!=='…')?kept.join(' '):undefined;
}
/** An error's class and, only for a browser engine's fixed sentence or an application code, its words. */
export function errorSummary(error:unknown):string{
  const code=(error as {code?:unknown}|null)?.code;
  const text=(error instanceof Error?typeof code==='string'?`ApiError: ${code}`:`${error.name}: ${error.message}`:String(error??'')).replace(/\s+/g,' ').trim();
  const prefix=ERROR_PREFIX.exec(text)!,said=text.slice(prefix[0].length);
  return `${prefix[1]||'Error'}: ${KNOWN_ERROR.test(said)?said:'[details redacted]'}`;
}
/** A request's path with every record, token and query replaced. */
function apiPath(path:string):string{
  let hidden=false;
  return path.split('?')[0].split('/').map((part,i)=>{const kept=!i||!hidden&&/^[a-z][a-z_-]{0,39}$/.test(part);hidden=CREDENTIALS.has(part);return kept?part:'[id]';}).join('/');
}
function leave(kind:FeedbackBreadcrumb['kind'],target:string,detail?:string){
  crumbs.push({at:new Date().toISOString(),kind,target,...(detail?{detail}:{})});if(crumbs.length>FEEDBACK_LIMITS.breadcrumbs)crumbs.shift();
}
export const recentBreadcrumbs=(limit:number=FEEDBACK_LIMITS.breadcrumbs):FeedbackBreadcrumb[]=>crumbs.slice(-limit).map(c=>({...c}));
export const recordDialog=(target:typeof BREADCRUMB_DIALOGS[number],title:unknown)=>leave('dialog',target,staticLabel(typeof title==='string'?title:''));
/** An answered request (`status` 0: no answer). The periodic pulse says nothing while it works. */
export function recordApi(method:string,path:string,status:number,id:string|null,started:number){
  if(path.startsWith('/api/pulse')&&status&&status<400)return;
  leave('api',`${method} ${apiPath(path)}`,[status||'no response',`${Math.max(0,Math.round(performance.now()-started))} ms`,...(id&&/^[0-9a-f]{16,64}$/.test(id)?[id]:[])].join(' · '));
}
const CONTROL='button,a[href],summary,input,textarea,select,[data-action],[data-view],'+['button','checkbox','link','option','radio','switch','tab'].map(role=>`[role=${role}]`).join(',')+',[role^=menuitem]';
/** Where a control's own words are about a record: a list's row or cell, or anything naming a person. */
const RECORD='td,th,[role=row],[role=gridcell],[data-row],[data-person]';
/** What was used and, for a control the app itself words, those words; never a value, a row's text or a name. */
export function controlUsed(from:Element):{target:string;detail?:string}|null{
  const node=from.closest(CONTROL);if(!node||node.closest(PRIVATE))return null;
  const role=(node.getAttribute('role')||'').replace(/^menuitem.*/,'menuitem'),tag=node.localName,type=node.getAttribute('type')||'';
  const target=CONTROLS.has(role)?role:tag==='a'?'link':tag==='summary'?tag:tag==='input'&&CONTROLS.has(type)?type:['input','textarea','select'].includes(tag)?'field':'button';
  if(target==='field'||target==='option'||node.closest(RECORD)||node.querySelector('bdi,[data-person],'+PRIVATE))return {target};
  const own=node.getAttribute('data-action')||node.getAttribute('data-view');
  return {target,detail:staticLabel(node.getAttribute('aria-label')||(tag==='input'?'':node.textContent))||staticLabel(own?.replace(/[-_.:/]+/g,' '))};
}
/** Told each time the page's route template changes. */
export const onRouteChange=(run:(route:string)=>void)=>{routeWatchers.add(run);};

/** An error this page showed (a toast, a failed save) or threw (console, an unhandled rejection). */
export function recordError(message:unknown,source:string){
  const text=clip(redactCredentials(unisolated(String((message as Error)?.message??message??''))).replace(/\s+/g,' ').trim(),300);if(!text)return;
  const last=errors.at(-1);if(last&&last.message===text&&last.source===source)return;  // a repeat says nothing new
  errors.push({at:new Date().toISOString(),message:text,source:clip(redactCredentials(source),100)});if(errors.length>MAX)errors.shift();
  if(source!=='network')leave('error',source,errorSummary(message));  // a failed request is already a step (recordApi)
}
/** The server's X-Correlation-ID of a request, so a report points at its log lines. */
export function recordRequest(id:string|null){if(!id||!/^[A-Za-z0-9_.:-]{1,100}$/.test(id))return;requests.push(id);if(requests.length>MAX)requests.shift();}
export const recentErrors=():FeedbackError[]=>errors.map(e=>({...e}));
export const recentRequests=():string[]=>[...requests];
/** A page visited (its hash route, as the report's own route is sent).
 *  The server removes queries and record identifiers before storing them. */
export function recordRoute(route:string){
  route=redactCredentials(route);
  if(route.length>FEEDBACK_LIMITS.route||!/^#(?:[A-Za-z0-9_-]|\/(?!\/))/.test(route)||/[\x00-\x1f\\]/.test(route)){return;}
  // A change of query alone (a filter, an opened row) stays the same visit.
  if(routes.at(-1)?.split('?')[0]===route.split('?')[0])routes.pop();
  routes.push(route);if(routes.length>FEEDBACK_LIMITS.recent_routes+1)routes.shift();
  const template=routeTemplate(route);if(template===routeAt)return;
  routeAt=template;leave('route',template);for(const run of routeWatchers)run(template);
}
export const recordCurrentRoute=()=>recordRoute(location.hash.length>1?location.hash:'#home');
export const recentRoutes=():string[]=>[...routes];
export function clearFeedbackContext(){errors.length=0;requests.length=0;routes.length=0;crumbs.length=0;routeAt='';}

if(typeof window!=='undefined'){
  window.addEventListener('hashchange',recordCurrentRoute);recordCurrentRoute();
  window.addEventListener('error',e=>recordError(e.message||e.error,'uncaught error'));
  window.addEventListener('unhandledrejection',e=>{const r=e.reason as {code?:string}|undefined;if(r?.code!=='PAGE_LEFT'&&r?.code!=='SESSION_CHANGED')recordError(e.reason,'unhandled rejection');});
  if(typeof document!=='undefined'&&typeof document.addEventListener==='function'){
    document.addEventListener('click',e=>{const used=e.target instanceof Element?controlUsed(e.target):null;if(used)leave('action',used.target,used.detail);},{capture:true,passive:true});
    document.addEventListener('submit',e=>{if(e.target instanceof Element&&!e.target.closest(PRIVATE))leave('action','form');},{capture:true,passive:true});
  }
  // console.error keeps working as before; it is only also remembered.
  const original=console.error.bind(console);
  console.error=(...args:unknown[])=>{recordError(args.map(a=>a instanceof Error?a.message:typeof a==='string'?a:'').filter(Boolean).join(' '),'console');original(...args);};
}
